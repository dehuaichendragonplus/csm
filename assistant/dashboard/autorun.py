"""AI 自主执行引擎（由 server.py 调用）

流程：派活（手动按钮 / 自动接单）→ 排队 → 在独立 git worktree 的新分支里跑 `claude -p` 动手改并提交
     → 产出待审卡片（总结、diff、待确认问题、回群草稿）→ 按授权级别执行后续动作：
       合并到本地基线分支 → 推送 → Jira 评论并流转「已解决」/ 回群引用原消息 @ 提需求的人
     打回：带意见 `claude -p --resume` 在同一 worktree 接着改；放弃：删 worktree 和分支。

授权（权属、三道关、优先级见 authz.py；提审、正式发版、证书不在引擎能力范围内，始终人工）：
  L1 自动执行：Claude 干完（结论 done 且有提交）就自动执行，事后通知
  L2 我确认后执行：点「通过」才执行（L1 先自动合并 / 推送后，剩下的 L2 动作仍停在待审核等你确认）
  L3 禁止：引擎永远不做
  回群只有 L2 / L3，要单独点「通过并回群」。每次授权（谁、从哪里、批了什么）记在 S["auth_log"] 和流水里。

安全边界：
  - Claude 只能编辑 worktree 内的文件（Edit/Write 规则限定为 worktree 绝对路径），
    Bash 只放行只读命令和本地 git 提交，push / reset --hard / 发消息 / 写 Jira 一律不给；
  - 外部动作（合并、推送、Jira、回群）全部由引擎在授权后执行，并写入审计流水 autorun_ledger.jsonl；
  - 总开关 paused；每日预算 daily_budget（美元，按 claude 返回的 total_cost_usd 累计）。
"""
import hashlib
import json
import os
import re
import shutil
import signal
import subprocess
import threading
import time
import urllib.parse
import urllib.request
from datetime import datetime

import agent
import authz
import jenkins
import resrelay
import rules
import compilecheck
import platform_compat
import repo_policy
import workday

HERE = os.path.dirname(os.path.abspath(__file__))
DATA_DIR = platform_compat.default_data_dir()
os.makedirs(DATA_DIR, exist_ok=True)
STATE_FILE = os.path.join(DATA_DIR, "autorun.json")
LEDGER = os.path.join(DATA_DIR, "autorun_ledger.jsonl")
DIFF_DIR = os.path.join(DATA_DIR, "autorun_diffs")
WT_ROOT = os.environ.get("CSM_WORKTREE_ROOT") or os.path.join(DATA_DIR, "worktrees")
BRANCH_PREFIX = "claude/auto-"
TASK_MODEL = agent.TASK_MODEL   # 自主完成需求任务的出厂模型；实际取值见 agent.model_for("task")

ACTIONS, ACTION_NAMES = authz.ACTIONS, authz.ACTION_NAMES
DEFAULT_SETTINGS = {
    "paused": False,
    "auto_req": False,          # AI 确认的新需求自动派活
    "auto_jira": False,         # 新的待我处理 Jira 自动派活
    "projects": [],             # 自动派活的项目白名单（手动派活不受限）
    "levels": {"merge": "L2", "push": "L2", "jira": "L2", "reply": "L2", "rebuild": "L2"},
    "auto_build": False,        # 新的构建失败自动诊断（环境问题出重试卡片，代码问题派修复任务）
    "build_only_mine": True,    # 只处理我触发的构建
    "auto_reopen": True,
    "start_confirm": {"req": True, "jira": True, "build": True, "res": True, "reopen": True},   # 自动派的活开工前要我在钉钉确认        # QA 打回（Jira 重开 / 已完成需求群里说没改好）自动续做（仍受项目白名单限制）
    "res_settle_min": 10,
    "card_approve": True,       # 进入待审时往我的钉钉单聊发审批卡片，手机上点通过 / 打回 / 放弃
    "quiet_on": False,          # 免打扰：时段内不往钉钉单聊发审批卡片（待审核、确认开工），时段结束后自动补发
    "quiet_work": "window",     # 工作日：window 按时段 / all 全天 / off 不免打扰
    "quiet_start": "22:00",     # 开始晚于结束 = 当天结束时间之前和开始时间之后
    "quiet_end": "09:00",
    "quiet_rest": "window",     # 节假日（周末和法定假日，调休上班日算工作日），取值同上
    "quiet_rest_start": "22:00",
    "quiet_rest_end": "09:00",
    "inplace": True,            # 需求 / Jira / 手动任务直接在项目主仓库开任务分支修改、验证（关掉则退回独立 worktree）
    "compile_check": True,      # 改完先编译（Roslyn 重编改动的程序集），失败自动让 Claude 修
    "compile_fix_rounds": 2,    # 编译失败时最多自动修几轮       # 美术库这么多分钟没有新提交，才认为这一波推完了
    "daily_budget": 20.0,
    "timeout_min": 40,
    "model": "",                # 旧字段，兼容：等价于 ai_models.task
    "ai_models": {},            # {用途: 模型}，用途见 agent.AI_PURPOSES；留空跟随默认
    "settle_min": 15,           # 自动派活前，需求所在会话需安静这么久（分钟）
    "ready_check": True,        # 安静后再让 AI 判断需求是否已定稿、信息是否足够
    "follow_updates": True,     # 派活后同一需求有追加消息时，自动带上新消息让 Claude 续改
}
AUTH_LOG_KEPT = 200
ACTIVE = ("diagnosing", "awaiting", "queued", "running", "desktop", "review", "applying")
# 正在动手做的状态：同一个项目同一时间只允许一个（待审不算；主仓库模式待审时仍由 repo_holder 占着仓库）
WORKING = ("running", "desktop", "applying")
CATS = authz.CATS


def cat_of(t):
    return "reopen" if (t.get("meta") or {}).get("reopen") else t["source"]


def needs_confirm(t):
    """自动派的活：该类别授权为「需确认」时，先发钉钉卡片，你点确认后才开工"""
    return bool(t.get("auto")) and S["settings"].get("start_confirm", {}).get(cat_of(t), True)


def enqueue(t):
    """进入排队；需确认的先挂起为 awaiting 并发确认卡片（调用方持有 lock）"""
    if needs_confirm(t) and not t.get("start_ok"):
        t["status"] = "awaiting"
        t["await_since"] = now()
        threading.Thread(target=_ask_start, args=(t["id"],), daemon=True).start()
    else:
        t["status"] = "queued"
        if t.get("start_ok"):
            pass            # 点「确认开工」时已经记过
        elif t.get("auto"):
            grant("start", "auto", f"{CATS.get(cat_of(t), cat_of(t))}已预先授权自动开工", t)
        else:
            grant("start", "panel", "手动派活", t)


def grant(gate, via, what, t=None):
    """记一次授权：谁、从哪里、批了什么。via=auto 表示按设置里的预先授权执行，不是本人当场点的"""
    try:
        by = HOOKS["me_name"]() if HOOKS.get("me_name") else "我"
    except Exception:
        by = "我"
    rec = {"at": now(), "by": by, "via": via, "gate": gate, "what": what[:400],
           "task": (t or {}).get("id"), "title": ((t or {}).get("title") or "")[:60]}
    with lock:
        log = S.setdefault("auth_log", [])
        log.append(rec)
        del log[:-AUTH_LOG_KEPT]
    ledger(rec["task"] or "-", "authorize", True, f"{authz.GATES[gate]}授权｜{by}｜{authz.VIAS[via]}｜{what}")


def _ask_start(tid):
    time.sleep(0.5)
    t = S["tasks"].get(tid)
    ledger(tid, "await_confirm", True, f"{CATS.get(cat_of(t), cat_of(t))}：等你在钉钉确认开工")
    where = "免打扰时段，钉钉卡片稍后补发；急的话在面板里确认开工" if in_quiet() else "钉钉里点「确认开工」后才执行"
    agent.notify("Claude - 等你确认开工", t["title"][:40], f"{CATS.get(cat_of(t), '')} · {t.get('project') or ''}，{where}",
                 f"Claude 请确认：{t.get('project') or ''}有一个{CATS.get(cat_of(t), '自主任务')}等你确认开工")
    if HOOKS.get("send_start_card"):
        HOOKS["send_start_card"](t)


def confirm_start(tid, go, note="", via="panel"):
    """note：你的意见。确认时追加进上下文（优先级最高），不做时记为理由并提炼项目规则"""
    note = (note or "").strip()
    with lock:
        t = S["tasks"].get(tid)
        if not t or t["status"] != "awaiting":
            return False, "这条已经不在等待确认了"
        if go:
            t["start_ok"] = now()
            if note:
                t["start_note"] = note
                t["context"] += f"\n\n## 开工前我的补充意见（以此为准，和上面冲突时听这里的）\n{note}\n"
            t["status"] = "queued"
            grant("start", via, "确认开工" + (f"，附意见：{note[:100]}" if note else ""), t)
        else:
            t.update(status="cancelled", finished=now(), error="你没有同意开工" + (f"：{note}" if note else ""), start_note=note)
        save()
    ledger(tid, "start_confirm" if go else "start_reject", True, t["title"][:60] + (f"｜意见：{note[:100]}" if note else ""))
    if note and not go and t.get("project"):
        learn_from(t, "不做（拒绝开工）的理由", note)
    if go:
        return True, "已确认，开始排队执行" + ("，你的意见已带给 Claude" if note else "")
    return True, "已取消，不会执行" + ("，理由已记下" if note else "")


def start_handled(tid):
    """等确认开工的单子你已经自己处理完了：不再开工，需求移到「已处理」。和「不做」不同，不当成否定意见"""
    with lock:
        t = S["tasks"].get(tid)
        if not t or t["status"] != "awaiting":
            return False, "这条已经不在等待确认了"
        t.update(status="cancelled", finished=now(), error="你已自行处理，没有开工")
        save()
    ledger(tid, "start_handled", True, t["title"][:60])
    _mark_req_handled(t)
    if t["source"] == "jira":
        return True, "已关闭，不会执行；Jira 状态没有改动，需要的话在「我的 Jira」里点「已解决」"
    return True, "已标记为已处理，不会执行"

lock = threading.RLock()
S = {"settings": dict(DEFAULT_SETTINGS), "tasks": {}, "baseline": {}, "waiting": {}}
procs = {}       # task id -> Popen
HOOKS = {}       # server 注入：snapshot, repo_path_of, me_name, jira_token, jira_base, reply_send, root


# ---------- 存取 ----------

def load():
    global S
    try:
        with open(STATE_FILE, encoding="utf-8") as f:
            S = json.load(f)
    except Exception:
        pass
    st = dict(DEFAULT_SETTINGS)
    st.update(S.get("settings") or {})
    st["levels"] = authz.normalize_levels(st.get("levels"))
    st["start_confirm"] = {**DEFAULT_SETTINGS["start_confirm"], **(st.get("start_confirm") or {})}
    S["settings"] = st
    S.setdefault("tasks", {})
    S.setdefault("baseline", {})
    S.setdefault("waiting", {})
    S.setdefault("auth_log", [])
    for t in S["tasks"].values():
        if isinstance(t.get("final"), dict):
            normalize_final(t["final"])         # 旧版本存下来的结论可能类型不对
        if t.get("status") in ("running", "applying"):
            t["status"], t["error"] = "error", "后台重启，执行被中断（worktree 保留，可打回让它继续）"
        elif t.get("status") == "diagnosing":
            # 诊断线程随进程没了，没人会再推进它；留在「诊断中」会一直占着活跃名额，挡住同项目后续的资源接力 / 同一构建
            t["status"], t["error"] = "error", "后台重启，诊断被中断：请放弃这条后重新派一次"


def save():
    with lock:
        tmp = STATE_FILE + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(S, f, ensure_ascii=False, indent=2)
        os.replace(tmp, STATE_FILE)


def ledger(task_id, action, ok, detail=""):
    rec = {"t": datetime.now().strftime("%Y-%m-%d %H:%M:%S"), "task": task_id, "action": action, "ok": ok,
           "detail": str(detail)[:500]}
    with open(LEDGER, "a", encoding="utf-8") as f:
        f.write(json.dumps(rec, ensure_ascii=False) + "\n")
    with lock:
        t = S["tasks"].get(task_id)
        if t is not None:
            t.setdefault("log", []).append(rec)


def minutes_since(ts):
    """ts: 'YYYY-mm-dd HH:MM:SS' → 距今分钟数；空返回 None"""
    try:
        return (datetime.now() - datetime.strptime(ts[:19], "%Y-%m-%d %H:%M:%S")).total_seconds() / 60
    except Exception:
        return None


def now():
    return datetime.now().strftime("%m-%d %H:%M:%S")


def empty_tokens():
    return {"input": 0, "output": 0, "cache_create": 0, "cache_read": 0, "total": 0}


def extract_tokens(res):
    """从 claude -p --output-format json 结果提取 Token 统计（优先 usage，回退 modelUsage）。"""
    if not isinstance(res, dict):
        return empty_tokens()
    u = res.get("usage")
    inp = out_t = cc = cr = 0
    if isinstance(u, dict):
        inp = int(u.get("input_tokens") or 0)
        out_t = int(u.get("output_tokens") or 0)
        cc = int(u.get("cache_creation_input_tokens") or 0)
        cr = int(u.get("cache_read_input_tokens") or 0)
    mu = res.get("modelUsage")
    if (inp + out_t + cc + cr) == 0 and isinstance(mu, dict):
        for v in mu.values():
            if not isinstance(v, dict):
                continue
            inp += int(v.get("inputTokens") or v.get("input_tokens") or 0)
            out_t += int(v.get("outputTokens") or v.get("output_tokens") or 0)
            cc += int(v.get("cacheCreationInputTokens") or v.get("cache_creation_input_tokens") or 0)
            cr += int(v.get("cacheReadInputTokens") or v.get("cache_read_input_tokens") or 0)
    return {
        "input": inp,
        "output": out_t,
        "cache_create": cc,
        "cache_read": cr,
        "total": inp + out_t + cc + cr,
    }


def add_tokens(dst, src):
    if not isinstance(src, dict):
        return dst
    for k in ("input", "output", "cache_create", "cache_read"):
        dst[k] = int(dst.get(k) or 0) + int(src.get(k) or 0)
    dst["total"] = dst["input"] + dst["output"] + dst["cache_create"] + dst["cache_read"]
    return dst


def today_cost():
    d = datetime.now().strftime("%Y-%m-%d")
    with lock:
        return sum(c for t in S["tasks"].values() for (day, c) in t.get("costs", []) if day == d)


def today_tokens():
    d = datetime.now().strftime("%Y-%m-%d")
    tot = empty_tokens()
    with lock:
        for t in S["tasks"].values():
            for entry in t.get("tokens", []):
                if isinstance(entry, (list, tuple)) and len(entry) >= 2 and entry[0] == d:
                    add_tokens(tot, entry[1])
    return tot


def payload():
    with lock:
        tasks = sorted(S["tasks"].values(), key=lambda t: t.get("created_ts", 0), reverse=True)[:60]
        today = datetime.now().strftime("%Y-%m-%d")
        led = []
        try:
            with open(LEDGER, encoding="utf-8") as f:
                for line in f.readlines()[-300:]:
                    r = json.loads(line)
                    if r["t"].startswith(today):
                        led.append(r)
        except Exception:
            pass
        tasks = [{k: v for k, v in t.items() if k not in ("context", "pre_dirty")} for t in tasks]
        for t in tasks:
            if t["status"] == "review":
                t["plan"] = approval_plan(t)       # 页面和钉钉卡片用同一份：点「通过」会执行什么
        waiting = sorted(S["waiting"].values(), key=lambda w: w.get("first_seen", ""), reverse=True)
        return {"settings": S["settings"], "tasks": json.loads(json.dumps(tasks)), "waiting": json.loads(json.dumps(waiting)), "today_cost": round(today_cost(), 3),
                "today_tokens": today_tokens(), "ledger_today": led[-80:], "action_names": ACTION_NAMES,
                "today": workday.describe(datetime.now().date()),
                "authz": describe_authz(), "auth_log": json.loads(json.dumps(S.get("auth_log", [])[-60:])),
                "ai_purposes": [{"key": k, "name": n, "builtin": b or "", "model": agent.model_for(k)} for k, n, b in agent.AI_PURPOSES],
                "ai_model_hints": agent.MODEL_HINTS}


def describe_authz(settings=None):
    try:
        repos = HOOKS["auth_repos"]() if HOOKS.get("auth_repos") else []
    except Exception:
        repos = []
    return authz.describe(settings or S["settings"], HOOKS["me_name"]() if HOOKS.get("me_name") else "我", repos)


def preview_authz(patch):
    """设置页改了还没保存：算出叠加后的实际效果，不写任何东西"""
    with lock:
        st = json.loads(json.dumps(S["settings"]))
    _merge_authz(st, patch)
    return describe_authz(st)


def _merge_authz(st, patch):
    """把 patch 里授权相关的项并进 st（就地修改）"""
    if isinstance(patch.get("levels"), dict):
        st["levels"] = authz.normalize_levels({**(st.get("levels") or {}),
                                               **{a: lv for a, lv in patch["levels"].items() if lv in authz.LEVEL_NAMES}})
    if isinstance(patch.get("start_confirm"), dict):
        st["start_confirm"] = {**(st.get("start_confirm") or {}),
                               **{c: bool(on) for c, on in patch["start_confirm"].items() if c in CATS}}
    for k in authz.CAT_SWITCH.values():
        if k in patch:
            st[k] = bool(patch[k])
    if "projects" in patch:
        st["projects"] = list(dict.fromkeys(str(x).strip() for x in (patch["projects"] or []) if str(x).strip()))


def in_quiet(at=None):
    """现在是否免打扰：只看当天算工作日还是节假日，用对应那套设置（周五深夜按工作日，过了零点按周六）。
    时段含开始、不含结束；开始晚于结束表示跨夜；两者相同视为没有设置"""
    at = at or datetime.now()
    st = S["settings"]
    if not st.get("quiet_on"):
        return False
    work = workday.is_workday(at.date())
    mode = st.get("quiet_work" if work else "quiet_rest") or "window"
    if mode != "window":
        return mode == "all"
    pre = "quiet_" if work else "quiet_rest_"
    a, b = st.get(pre + "start") or "", st.get(pre + "end") or ""
    cur = at.strftime("%H:%M")
    return a <= cur < b if a <= b else cur >= a or cur < b


def update_settings(patch):
    with lock:
        st = S["settings"]
        before = json.loads(json.dumps(st))
        _merge_authz(st, patch)
        for k in ("auto_req", "auto_jira", "auto_build"):
            if st.get(k) and not before.get(k):   # 仅在从未开启切到开启时建立新基线
                S["baseline"][k] = None
        for k, v in patch.items():
            if k == "compile_fix_rounds":
                st[k] = max(0, min(5, int(v)))
            elif k in ("ready_check", "follow_updates", "build_only_mine", "compile_check", "card_approve", "inplace", "quiet_on"):
                st[k] = bool(v)
            elif k in ("quiet_work", "quiet_rest"):
                if v in ("window", "all", "off"):
                    st[k] = v
            elif k in ("quiet_start", "quiet_end", "quiet_rest_start", "quiet_rest_end"):
                if re.fullmatch(r"([01]\d|2[0-3]):[0-5]\d", str(v)):
                    st[k] = str(v)
            elif k == "res_settle_min":
                st[k] = max(0, min(240, int(v)))
            elif k == "settle_min":
                st[k] = max(0, min(240, int(v)))
            elif k == "paused":
                st[k] = bool(v)
            elif k in ("daily_budget",):
                st[k] = max(0.0, float(v))
            elif k == "timeout_min":
                st[k] = max(5, min(180, int(v)))
            elif k == "model":
                st[k] = str(v or "")
            elif k == "ai_models":
                keys = {p[0] for p in agent.AI_PURPOSES}
                cur = dict(st.get("ai_models") or {})
                for pk, pv in (v or {}).items():
                    if pk not in keys:
                        continue
                    pv = re.sub(r"[^\w.\-\[\]:]", "", str(pv or "").strip())[:64]
                    if pv:
                        cur[pk] = pv
                    else:
                        cur.pop(pk, None)
                st[k] = cur
                if "task" in (v or {}):
                    st["model"] = cur.get("task", "")      # 保持旧字段同步
            elif k == "worktree_root":
                st[k] = str(v or "").strip()
        changed = authz.diff(before, st)
        if changed:
            grant("settings", "panel", "；".join(changed))
        save()
    ledger("-", "settings", True, json.dumps(patch, ensure_ascii=False))
    return S["settings"]


# ---------- git ----------

def git(args, cwd, timeout=120, env=None):
    p = subprocess.run(["git", *args], cwd=cwd, capture_output=True, text=True, timeout=timeout,
                       env={**os.environ, **(env or {})}, stdin=subprocess.DEVNULL)
    return p.returncode == 0, (p.stdout + p.stderr).strip()


def is_git_repo(path):
    return bool(path) and os.path.isdir(path) and git(["rev-parse", "--git-dir"], path)[0]


def same_path(a, b):
    return bool(a and b) and os.path.normcase(os.path.normpath(a)) == os.path.normcase(os.path.normpath(b))


def cleanup_worktree(t, discard=False):
    """任务收尾。worktree 模式：删 worktree 和任务分支。主仓库模式：主仓库切回基线分支、删任务分支
    （discard：放弃 / 停止时，任务期间新出现的未提交改动先存进 stash）。返回要告诉用户的说明，没有就是空串。"""
    repo, wt, br = t.get("repo"), t.get("worktree"), t.get("branch")
    if is_inplace(t):
        return inplace_cleanup(t, discard)
    if same_path(repo, wt):
        return ""          # worktree 字段指着主仓库本身（旧数据）：绝不能当 worktree 删掉
    if repo and wt and os.path.isdir(wt):
        git(["worktree", "remove", "--force", wt], repo)
        if os.path.isdir(wt):
            shutil.rmtree(wt, ignore_errors=True)
        git(["worktree", "prune"], repo)
    if repo and br:
        git(["branch", "-D", br], repo)
    return ""


# ---------- 主仓库模式 ----------
# 需求 / Jira / 手动任务：直接在项目主仓库当前分支上开任务分支修改、验证（Unity 编辑器和项目 MCP 连的就是这份工程），
# 审核期间主仓库停在任务分支，通过后合并回原来的分支并切回去；放弃则切回去、删任务分支。
# 同一份主仓库同一时间只给一个这样的任务用，其余的排队。构建修复 / 资源接力基于远端构建分支，仍用独立 worktree。

INPLACE_SOURCES = ("req", "jira", "manual")
STATUS_CN = {"diagnosing": "诊断中", "awaiting": "待确认开工", "queued": "排队中", "running": "执行中", "desktop": "桌面处理中", "review": "待审核",
             "applying": "执行动作中", "done": "已完成", "rejected": "已放弃", "cancelled": "已停止", "error": "出错"}
ENDED = ("done", "rejected", "cancelled")


class RepoBusy(RuntimeError):
    """主仓库暂时不能开任务分支（别的任务占着、有没做完的合并 / 变基）：任务回到排队，空闲了自动开工"""


def use_inplace(t):
    """新任务要不要走主仓库模式"""
    return (t.get("source") in INPLACE_SOURCES and bool(S["settings"].get("inplace", True))
            and not (t.get("meta") or {}).get("remote_branch"))


def is_inplace(t):
    return bool(t.get("inplace"))


def where(t):
    """提示词里「在哪儿接着改」的说法"""
    return f"主仓库的任务分支 {t.get('branch')} 上" if is_inplace(t) else "当前 worktree 里"


def cur_branch(repo):
    ok, out = git(["rev-parse", "--abbrev-ref", "HEAD"], repo)
    return out.strip() if ok else ""


def branch_exists(repo, br):
    return bool(repo and br) and git(["rev-parse", "--verify", "--quiet", f"refs/heads/{br}"], repo)[0]


def wt_alive(t):
    """任务的工作副本还在不在：worktree 模式看目录，主仓库模式看任务分支"""
    if is_inplace(t):
        return bool(t.get("repo")) and os.path.isdir(t["repo"]) and branch_exists(t["repo"], t.get("branch"))
    return bool(t.get("worktree")) and os.path.isdir(t["worktree"])


def repo_op_in_progress(repo):
    ok, gd = git(["rev-parse", "--absolute-git-dir"], repo)
    if not ok:
        return ""
    for f, name in (("MERGE_HEAD", "合并"), ("rebase-merge", "变基"), ("rebase-apply", "变基"),
                    ("CHERRY_PICK_HEAD", "拣选"), ("REVERT_HEAD", "回滚")):
        if os.path.exists(os.path.join(gd.strip(), f)):
            return name
    return ""


def repo_holder(repo, except_tid=None):
    """正占着这份主仓库的主仓库模式任务。已结束的任务还占着，说明收尾时没能切回基线分支；
    仓库已经不在它的任务分支上（用户手动切回了）就自动放掉。"""
    for o in list(S["tasks"].values()):
        if o.get("id") == except_tid or not (o.get("inplace") and o.get("holds_repo")) or not same_path(o.get("repo"), repo):
            continue
        if o.get("status") in ENDED and cur_branch(repo) != o.get("branch"):
            safe = keep_unmerged(o)[0] if o.get("cleanup_pending") else True      # 收尾还没做过：先把没合并的提交存好
            with lock:
                o["holds_repo"] = False
                o.pop("cleanup_error", None)
                o.pop("cleanup_pending", None)
                save()
            if safe:
                git(["branch", "-D", o["branch"]], repo)
            continue
        return o
    return None


def same_project(a, b):
    """两个任务算不算同一个项目：项目名相同，或用的是同一份仓库"""
    return bool(a.get("project") and a.get("project") == b.get("project")) or \
        bool(a.get("repo") and b.get("repo") and same_path(a["repo"], b["repo"]))


def wait_reason(t):
    """排队中的任务现在为什么还不能开工；能开工返回空串。同一个项目一次只做一个，不同项目互不等待"""
    why = (HOOKS["desk_hold"](t) if HOOKS.get("desk_hold") else "") or repo_wait_reason(t)
    if why:
        return why
    for o in list(S["tasks"].values()):
        if o.get("id") != t.get("id") and o.get("status") in WORKING and same_project(o, t):
            return f"等同项目的任务「{o['title'][:30]}」（{STATUS_CN[o['status']]}）做完，同一个项目依次处理"
    return ""


def repo_wait_reason(t):
    """主仓库模式任务要用的那份主仓库现在为什么还不能开任务分支；能开（或不用主仓库）返回空串"""
    if t.get("worktree") or not use_inplace(t) or not t.get("repo"):
        return ""
    repo = t["repo"]
    o = repo_holder(repo, t.get("id"))
    if o:
        if o.get("cleanup_pending"):
            return f"等主仓库空闲：任务「{o['title'][:30]}」已关闭，有桌面会话正在用这份仓库，等它空闲后自动切回 {o.get('base_branch')}"
        if o.get("status") in ENDED:
            return (f"等主仓库空闲：任务「{o['title'][:30]}」已结束，但主仓库还停在它的分支 {o['branch']} 上"
                    f"（{(o.get('cleanup_error') or '没能切回')[:120]}），手动切回后自动开工")
        return (f"等主仓库空闲：任务「{o['title'][:30]}」（{STATUS_CN.get(o.get('status'), o.get('status'))}）"
                f"正用着这份仓库（分支 {o['branch']}），它通过或放弃后自动开工")
    cur = cur_branch(repo)
    if cur.startswith(BRANCH_PREFIX):
        return f"等主仓库空闲：主仓库停在任务分支 {cur} 上，切回主干后自动开工"
    op = repo_op_in_progress(repo)
    if op:
        return f"等主仓库空闲：主仓库里有没做完的{op}，处理完后自动开工"
    return ""


def _git_out(args, cwd, timeout=120):
    """原样返回 stdout（git() 会 strip 并混进 stderr，解析 -z 输出会丢首列空格）"""
    p = subprocess.run(["git", *args], cwd=cwd, capture_output=True, timeout=timeout, stdin=subprocess.DEVNULL)
    return p.returncode == 0, p.stdout.decode("utf-8", "replace")


def _fingerprint(repo, rel):
    full = os.path.join(repo, rel)
    try:
        if os.path.islink(full):
            return "link:" + os.readlink(full)
        if os.path.isdir(full):          # 子模块 / 嵌套仓库：看它自己的 HEAD
            ok, head = git(["rev-parse", "HEAD"], full) if os.path.exists(os.path.join(full, ".git")) else (False, "")
            return "dir:" + (head if ok else "")
        if not os.path.exists(full):
            return "gone"
        size = os.path.getsize(full)
        if size > 32 * 1024 * 1024:
            return f"big:{size}:{os.stat(full).st_mtime_ns}"
        h = hashlib.sha1()
        with open(full, "rb") as f:
            for chunk in iter(lambda: f.read(1 << 20), b""):
                h.update(chunk)
        return h.hexdigest()
    except OSError:
        return "?"


def dirty_map(repo):
    """主仓库里现在没提交的文件 {路径: 内容指纹}（含未跟踪的，不含被忽略的和工具目录）；读不到返回 None"""
    ok, out = _git_out(["status", "--porcelain", "-z", "--untracked-files=all"], repo, timeout=300)
    if not ok:
        return None
    res, parts, i = {}, out.split("\0"), 0
    while i < len(parts):
        e = parts[i]
        i += 1
        if len(e) < 4:
            continue
        xy, path = e[:2], e[3:].rstrip("/")
        if "R" in xy or "C" in xy:
            i += 1                       # -z 下重命名 / 复制的原路径单独占一段
        if path.startswith(JUNK) or path.endswith(".DS_Store"):
            continue
        res[path] = _fingerprint(repo, path)
    return res


def inplace_report(t):
    """主仓库模式：对照开工时记下的「你没提交的改动」，看任务期间工作区发生了什么。
    new 开工后新出现、没进任务提交的改动；changed 你开工前没提交的文件内容又变了；
    committed 任务提交里带上了你开工前没提交的文件；lost 你开工前没提交的改动不见了。"""
    repo, pre = t["repo"], t.get("pre_dirty") or {}
    cur = dirty_map(repo)
    if cur is None:
        raise RuntimeError("读取主仓库状态失败（git status）：" + repo)
    ok, out = _git_out(["diff", "--name-only", "-z", f"{t.get('base_sha')}..{t.get('branch')}"], repo)
    in_commits = {x for x in out.split("\0") if x} if ok else set()
    return {"new": sorted(p for p in cur if p not in pre),
            "changed": sorted(p for p in cur if p in pre and cur[p] != pre[p]),
            "committed": sorted(p for p in pre if p in in_commits),
            "lost": sorted(p for p in pre if p not in cur and p not in in_commits)}


def _names(xs, n=8):
    return "、".join(xs[:n]) + (f" 等 {len(xs)} 个" if len(xs) > n else "")


def inplace_checks(t):
    """主仓库模式的专项核对，格式同 repo_policy 的校验项（有一项不通过，L1 自动动作就不执行）"""
    rep = inplace_report(t)
    out = []
    if rep["committed"]:
        out.append({"check": "main_repo_your_files", "ok": False,
                    "detail": f"任务提交里带上了你开工前没提交的文件：{_names(rep['committed'])}。请核对提交里有没有混进你自己的改动"})
    if rep["lost"]:
        out.append({"check": "main_repo_lost", "ok": False,
                    "detail": f"你开工前没提交的改动不见了（被还原或删除）：{_names(rep['lost'])}。请核对"})
    if rep["changed"]:
        out.append({"check": "main_repo_touched", "ok": False,
                    "detail": f"你开工前没提交的文件在任务期间内容又变了：{_names(rep['changed'])}。不是你改的话就是 Claude 动了它（没有提交）"})
    if rep["new"]:
        out.append({"check": "main_repo_uncommitted", "ok": False,
                    "detail": f"任务开工后主仓库里新出现、没有进任务提交的改动：{_names(rep['new'])}。引擎不替你提交："
                              "它们不在审核的 diff 里、也不会被合并；是 Claude 漏提交的就打回让它提交"})
    if not out:
        n = len(t.get("pre_dirty") or {})
        out.append({"check": "main_repo", "ok": True,
                    "detail": "任务只提交了自己的改动" + (f"，你开工前没提交的 {n} 个文件原样保留" if n else "")})
    return out


def inplace_begin(t):
    """主仓库模式开工：在主仓库当前分支上直接开任务分支。没提交的改动原样留在工作区，不产生任何文件变化。
    返回 (基线分支, 基线提交)。"""
    repo, tid = t["repo"], t["id"]
    br = BRANCH_PREFIX + tid
    pre = dirty_map(repo)
    if pre is None:
        raise RuntimeError("读取主仓库状态失败（git status）：" + repo)
    with lock:
        o = repo_holder(repo, tid)
        if o:
            raise RepoBusy(f"等主仓库空闲：任务「{o['title'][:30]}」正用着这份仓库")
        op = repo_op_in_progress(repo)
        if op:
            raise RepoBusy(f"等主仓库空闲：主仓库里有没做完的{op}")
        base, sha = task_base(t)
        if base == "HEAD":
            raise RuntimeError("主仓库处于游离 HEAD 状态（没有停在任何分支上），没法在它上面开任务分支：请先切到要改的分支再派活")
        if base.startswith(BRANCH_PREFIX):
            raise RepoBusy(f"等主仓库空闲：主仓库停在任务分支 {base} 上")
        git(["branch", "-D", br], repo)          # 同名旧分支（上次已合并 / 已放弃的结果）
        ok, out = git(["checkout", "-b", br], repo)
        if not ok:
            raise RuntimeError("在主仓库开任务分支失败：" + out[-500:])
        t.update(inplace=True, holds_repo=True, worktree=repo, branch=br, base_branch=base, base_sha=sha, pre_dirty=pre)
        t["claude_cwd"] = resolve_claude_cwd(t)
        t.pop("cleanup_error", None)
        save()
    return base, sha


def inplace_enter(t):
    """开跑一轮之前：确认主仓库停在本任务的分支上。合并之后又被打回时仓库已经回到基线分支，自动切回任务分支。"""
    repo, br, base = t["repo"], t["branch"], t.get("base_branch")
    cur = cur_branch(repo)
    if cur == br:
        if not t.get("holds_repo"):
            with lock:
                t["holds_repo"] = True
                save()
        return
    has = branch_exists(repo, br)
    if cur != base or not has:
        raise RuntimeError(f"主仓库当前在 {cur or '未知分支'}，不在任务分支 {br} 上" + ("" if has else "（任务分支已不存在）")
                           + f"：请先切回 {br if has else base}" + ("" if has else "，再用「打回重做」") + " 再继续")
    pre = dirty_map(repo)
    with lock:
        o = repo_holder(repo, t["id"])
        if o:
            raise RuntimeError(f"主仓库正被任务「{o['title'][:30]}」用着（分支 {o['branch']}），等它通过或放弃后再继续这条")
        ok, out = git(["checkout", br], repo)
        if not ok:
            raise RuntimeError(f"切到任务分支 {br} 失败：" + out[-400:])
        t["holds_repo"] = True
        if pre is not None:
            t["pre_dirty"] = pre
        save()


def inplace_merge(t):
    """把任务分支合并回基线分支，并让主仓库回到基线分支。返回 (ok, 说明)。
    基线分支没动过（最常见）：直接把基线分支指到任务分支的提交再切过去——两边内容完全一样，工作区一个文件都不重写，
    Unity 不会重新导入，你没提交的改动也原样留着。基线分支有了新提交：切回去做一次真正的合并。"""
    repo, br, base = t["repo"], t["branch"], t.get("base_branch")
    msg = f"合并 Claude 自主任务：{t['title'][:50]}"
    with lock:
        cur = cur_branch(repo)
        if cur not in (br, base):
            return False, f"主仓库当前在 {cur or '未知分支'}，不是任务分支 {br} 也不是基线分支 {base}，请先切回再合并"
        if cur == br:
            ok_o, old = git(["rev-parse", f"refs/heads/{base}"], repo)
            ok_n, new = git(["rev-parse", f"refs/heads/{br}"], repo)
            if not (ok_o and ok_n):
                return False, "读取分支失败：" + (old if not ok_o else new)[-300:]
            _, wts = git(["worktree", "list", "--porcelain"], repo)
            elsewhere = f"branch refs/heads/{base}" in wts.splitlines()      # 基线分支被别的 worktree 检出着：不能直接挪指针
            if not elsewhere and git(["merge-base", "--is-ancestor", old, new], repo)[0]:
                ok, out = git(["update-ref", "-m", f"claude: 快进到 {br}", f"refs/heads/{base}", new, old], repo)
                if ok:
                    ok, out = git(["symbolic-ref", "-m", f"claude: 切回 {base}", "HEAD", f"refs/heads/{base}"], repo)
                if not ok:
                    return False, "快进合并失败：" + out[-400:]
                note = f"快进 {base} → {new[:8]}，主仓库已回到 {base}（工作区文件没有重写）"
            else:
                ok, out = git(["checkout", base], repo)
                if not ok:
                    return False, f"切回 {base} 失败（任务分支没动，主仓库还在 {br}）：" + out[-400:]
                ok, out = merge_task_branch(repo, br, msg)
                if not ok:
                    git(["checkout", br], repo)          # 合并不了：回到任务分支，保持审核时的样子
                    return False, "合并失败（已回滚，主仓库回到任务分支）：" + out[-400:]
                note = f"主仓库已回到 {base}：" + out[-200:]
        else:
            ok, out = merge_task_branch(repo, br, msg)
            if not ok:
                return False, "合并失败（已回滚）：" + out[-400:]
            note = out[-200:]
        t["holds_repo"] = False
        save()
    return True, note


def inplace_cleanup(t, discard=False):
    """主仓库模式收尾：主仓库切回基线分支、删任务分支。discard（放弃 / 停止）时，任务期间新出现的未提交改动
    先存进 git stash，不留在主干的工作区里。返回要告诉用户的说明。"""
    repo, br, base = t.get("repo"), t.get("branch"), t.get("base_branch")
    if not repo or not br or not os.path.isdir(repo):
        t["holds_repo"] = False
        return ""
    notes = []
    with lock:
        if cur_branch(repo) == br:
            if discard:
                try:
                    rep = inplace_report(t)
                except Exception as ex:
                    rep = {"new": [], "changed": []}
                    notes.append(f"没能核对主仓库里的未提交改动（{ex}），请自己看一下 git status")
                if rep["new"]:
                    name = f"{br} 放弃时的未提交改动"
                    spec = os.path.join(DATA_DIR, f"stash-{t.get('id', 'task')}.txt")
                    with open(spec, "w", encoding="utf-8") as f:
                        f.write("\0".join(rep["new"]))
                    ok, out = git(["stash", "push", "--include-untracked", "-m", name, f"--pathspec-from-file={spec}",
                                   "--pathspec-file-nul"], repo, timeout=600)
                    try:
                        os.remove(spec)
                    except OSError:
                        pass
                    notes.append(f"任务期间新出现的 {len(rep['new'])} 个未提交改动已存进 git stash（{name}），其中有你自己的改动就用 git stash pop 取回"
                                 if ok else f"任务期间新出现的未提交改动没能存进 stash，还留在工作区：{_names(rep['new'])}")
                    ledger(t.get("id", "-"), "inplace_stash", ok, name if ok else out[-300:])
                if rep["changed"]:
                    notes.append(f"你开工前没提交的文件在任务期间变过，原样保留，请自己核对：{_names(rep['changed'])}")
            ok, out = git(["checkout", base], repo) if base else (False, "任务没有记录基线分支")
            if not ok:
                err = f"主仓库没能切回 {base}，还停在任务分支 {br} 上，请手动处理后切回：{out[-300:]}"
                t["cleanup_error"] = err
                save()
                ledger(t.get("id", "-"), "inplace_cleanup", False, err)
                return "；".join([err] + notes)
        t["holds_repo"] = False
        t.pop("cleanup_error", None)
        save()
        if cur_branch(repo) != br:
            git(["branch", "-D", br], repo)
    return "；".join(notes)


# ---------- 派活 ----------

def create_task(source, ref, title, project, repo, context, meta=None, auto=False, repo_meta=None, confirmed=False):
    """source: req / jira / manual；ref: 需求根消息 id / Jira key / 自定义；context: 交给 Claude 的需求上下文；
    confirmed: 自动接的活，但这次是我亲手点的派活，不用再发开工确认"""
    root = HOOKS.get("root")
    if not repo or not is_git_repo(repo) or (root and os.path.abspath(repo) == os.path.abspath(root)):
        return False, f"项目「{project or '未识别'}」没有找到本地代码仓，不能自主执行", None
    norm_meta = repo_policy.normalize_repo(repo_meta or {"path": repo, "type": "code"})
    with lock:
        for t in S["tasks"].values():
            if t["source"] == source and t["ref"] == ref and t["status"] in ACTIVE:
                return False, "这条已经在自主执行中了", t["id"]
        tid = datetime.now().strftime("%m%d%H%M%S") + f"{abs(hash(ref)) % 100:02d}"
        S["tasks"][tid] = {
            "id": tid, "source": source, "ref": ref, "title": title[:120], "project": project, "repo": repo,
            "repo_meta": norm_meta, "repo_type": norm_meta["type"],
            "context": context, "meta": meta or {}, "auto": auto, "status": "queued",
            "created": now(), "created_ts": time.time(), "rounds": [], "costs": [], "tokens": [], "token_totals": empty_tokens(), "log": [],
        }
        if confirmed:
            S["tasks"][tid]["start_ok"] = now()
            grant("start", "panel", "不等讨论结束，直接派活", S["tasks"][tid])
        enqueue(S["tasks"][tid])
        save()
    ledger(tid, "create", True, f"{source} {ref} [{norm_meta['type']}] {title[:60]}" + ("（自动派活）" if auto else ""))
    return True, "已加入自主执行队列", tid


SYSTEM_RULES = """你是在后台无人值守运行的自主执行 Agent，替用户完成一项项目任务。
硬性规则：
{workspace_rules}
3. 绝对不要 git push、不要发钉钉消息、不要评论或流转 Jira、不要出包或提审：这些由引擎在用户授权后执行。
   即使全局规则要求你推送后评论/流转/回群，在这里也一律不做，只在最终输出里给出草稿。
{env_rules}
   仓库可能有 git 钩子（如提交前要求写变更说明）：按钩子的提示补齐再提交，绝对不要用 --no-verify / -n 绕过。
6. 信息不足或需求有歧义时，不要瞎改：做能确定的部分，把问题写进 questions，status 填 need_info。
7. 最后一条回复必须以一个 ```json 代码块结尾，格式：
{{"status": "done|need_info|cannot", "summary": "一句话说明做了什么", "changes": ["改动点…"],
 "verify": ["需要 QA/提需求的人验证的点…"], "questions": ["需要确认的问题…"],
 "reply_draft": "可直接回在钉钉群里的处理结果（不要 @，不要贴代码）",
 "jira_comment": "修复说明（Jira 任务才需要）"}}
"""

# worktree 模式（构建修复 / 资源接力，以及旧任务）：改动在独立 worktree 里，碰不到 Unity 编辑器打开的那份工程
WORKTREE_ENV_RULES = """4. 子模块（如美术资源库）在 worktree 里没有检出，需要参考时只读访问主仓库：{repo}。
5. 无法运行 Unity，改完后自己通读一遍 diff 做静态检查（空引用、漏改的引用点）。你结束后引擎会用 Roslyn 编译改动涉及的程序集，
   有新增编译错误会把错误发回给你修。"""

# 主仓库模式：改动就在 Unity 编辑器打开的那份工程里，必须先验证再下结论
INPLACE_ENV_RULES = """4. 子模块（如美术资源库 Res）是别的仓库，只读：不要在里面改文件或提交。
5. 改完必须先在主仓库里验证，再下结论。你的改动就在 Unity 编辑器打开的这份工程里，项目自带的 MCP（如 Unity 编辑器 funplay-*）
   连的也是它：
   - 让编辑器刷新 / 重新编译，确认 Console 没有新增的编译错误和报错；
   - 能复现的问题要实际跑一遍（进 Play 模式、触发相关功能），确认现象已经消失；改界面的要打开对应界面看效果；
   - 验证时的临时改动（场景、调试日志、测试数据、PlayerPrefs）验证完要还原，不要提交。
   - 不是 Unity 工程，或改的不是运行时代码：用项目自己的构建 / 测试 / 检查命令验证。
   做了哪些验证、结果如何，写进 summary 和 verify。没有可用的验证手段（MCP 连不上、编辑器没开）或没验证到的点，
   如实写进 questions，不要说成已验证。
   再通读一遍 diff 做静态检查（空引用、漏改的引用点）。你结束后引擎还会用 Roslyn 编译改动涉及的程序集，
   有新增编译错误会把错误发回给你修。"""

INPLACE_RULES = """1. {where_line}引擎已经为本任务从 {base} 开出并切到任务分支 {branch}，直接在主仓库里改，
   Unity 编辑器看到的就是你的改动。不要切换 / 新建 / 删除分支，不要 stash、reset、restore、clean、rebase、merge：这些由引擎负责。
   {dirty_block}
2. 改完用 `{git} add <具体文件>` + `{git} commit` 提交到当前任务分支，提交信息用中文（feat:/fix:/chore: 前缀），可以分多次提交。
   只提交你自己改的文件（包括 Unity 为你新建的文件生成的 .meta），一个个写出路径；
   禁止 `git add -A` / `git add .` / `git add -u` / `git commit -a`，那会把用户手头没提交的工作一起提交进去。
   引擎不会替你补提交：没提交的改动不会进入审核，也不会被合并。"""

# 旧任务（没有 claude_cwd 字段）：会话在 worktree 里启动，规则保持原样
LEGACY_WORKSPACE_RULES = """1. 只在当前工作目录（一个独立的 git worktree，分支 {branch}）里修改文件。你没有向其他目录写入的权限。
2. 改完后用 `git add` + `git commit` 在当前分支提交，提交信息用中文（feat:/fix:/chore: 前缀）。可以分多次提交。"""

# 新任务：会话在项目主仓库启动（为了加载挂在项目目录下的 MCP），改动只能落在 worktree
WORKSPACE_RULES = """1. 你的当前工作目录是项目主仓库 {cwd}，它**只能读、当参考**，绝对不要在里面改文件、提交或切分支。
   本任务的所有修改都只能写在任务 worktree：{wt}（分支 {branch}）。Edit / Write 一律使用该目录下的绝对路径，
   你没有向 worktree 以外任何目录写入的权限。读代码、改代码时也以 worktree 里的文件为准（主仓库可能不是同一个提交）。
2. git 一律用 `git -C {wt_q} <子命令>` 的形式，例如 `git -C {wt_q} add <文件>`、`git -C {wt_q} commit -m "…"`，
   提交信息用中文（feat:/fix:/chore: 前缀），可以分多次提交。裸的 `git add` / `git commit` / `git rm` / `git mv`
   会落到主仓库，已被禁用；也不要 `cd` 到别的目录再执行 git。
   项目自带的 MCP（如 Unity 编辑器 funplay-*）连的是主工程那一份，只能用来查询、检查、验证；
   不要用它修改场景 / 预制体 / 资源或执行有副作用的代码，需要改的文件一律在 worktree 里改。"""


def claude_cwd_of(t):
    """Claude 会话的启动目录。新任务取 t["claude_cwd"]；旧任务（没有该字段）沿用 worktree，
    --resume 和会话记录查找都必须用它（Claude 按启动目录归档会话）。"""
    return t.get("claude_cwd") or t.get("worktree")


def legacy_cwd(t):
    """会话就在 worktree 里启动（旧任务，或配置的启动目录恰好就是 worktree）"""
    cwd, wt = claude_cwd_of(t), t.get("worktree")
    return not cwd or not wt or os.path.normpath(cwd) == os.path.normpath(wt)


def resolve_claude_cwd(t):
    """新任务的启动目录：项目设置里仓库的 claude_cwd 覆盖（如 MergeX11 的 MCP 挂在另一份工程目录下），
    不存在则回退项目主仓库 t["repo"]。"""
    c = str((t.get("repo_meta") or {}).get("claude_cwd") or "").strip()
    if c:
        c = os.path.expanduser(c)
        if os.path.isdir(c):
            return c
        ledger(t.get("id", "-"), "claude_cwd", False, f"配置的 Claude 启动目录不存在：{c}，回退主仓库")
    return t["repo"]


def shell_quote(path):
    return f'"{path}"' if re.search(r"\s", path or "") else path


def path_forms(path):
    """Bash 权限规则按命令前缀匹配：同一路径可能被写成裸路径 / 双引号 / 单引号，三种都列上"""
    out = [path, f'"{path}"', f"'{path}'"]
    return list(dict.fromkeys(out))


CLAUDE_JSON = os.path.join(os.path.expanduser("~"), ".claude.json")


def local_mcp_servers(path, claude_json=None):
    """~/.claude.json 里 projects[path].mcpServers（local 作用域，Claude 只在 cwd 与 key 完全一致时加载）"""
    try:
        with open(claude_json or CLAUDE_JSON, encoding="utf-8") as f:
            projs = (json.load(f) or {}).get("projects") or {}
        norm = os.path.normpath(path)
        for k, v in projs.items():
            if os.path.normpath(k) == norm and isinstance(v, dict):
                return dict(v.get("mcpServers") or {})
    except Exception:
        pass
    return {}


def _valid_mcp(names):
    return [n for n in dict.fromkeys(names) if re.fullmatch(r"[\w.\-]+", n or "")]


def project_mcp_names(cwd, claude_json=None):
    """cwd 下会被 Claude 加载的项目级 MCP 名称：~/.claude.json 的 projects[cwd].mcpServers（local 作用域）
    + cwd/.mcp.json（project 作用域）。读不到就返回空。"""
    if not cwd:
        return []
    names = list(local_mcp_servers(cwd, claude_json).keys())
    try:
        with open(os.path.join(cwd, ".mcp.json"), encoding="utf-8") as f:
            names += list(((json.load(f) or {}).get("mcpServers") or {}).keys())
    except Exception:
        pass
    return _valid_mcp(names)


def extra_mcp_servers(t, cwd, claude_json=None):
    """项目设置里配的启动目录在磁盘上不存在（比如工程搬家了，~/.claude.json 里的 key 还是旧路径），
    cwd 已回退主仓库，但那组 MCP 加载不到：从 ~/.claude.json 读出来，用 --mcp-config 显式注入。"""
    c = str((t.get("repo_meta") or {}).get("claude_cwd") or "").strip()
    if not c:
        return {}
    c = os.path.expanduser(c)
    if os.path.normpath(c) == os.path.normpath(cwd or "") or os.path.isdir(c):
        return {}
    servers = local_mcp_servers(c, claude_json)
    return {k: v for k, v in servers.items() if k in _valid_mcp([k]) and isinstance(v, dict)}


# 能直接改磁盘文件的 MCP 工具：会绕过 Edit/Write 的 worktree 限制写进主仓库，一律禁用
MCP_WRITE_TOOLS = {
    "serena": ["replace_content", "replace_symbol_body", "insert_after_symbol", "insert_before_symbol",
               "rename_symbol", "safe_delete_symbol", "replace_in_files", "create_text_file",
               "delete_lines", "replace_lines", "insert_at_line", "execute_shell_command"],
}


def build_prompt(t):
    media_block = ""
    if HOOKS.get("prepare_media") and t.get("source") in ("req", "manual"):
        try:
            items = HOOKS["prepare_media"](t) or []
            if items:
                media_block = "\n\n## 附件（已按需下载到本机，可直接用 Read 工具查看图片/文件）\n" + "\n".join(
                    f"- [{x['kind']}] {x['label']}: `{x['path']}`" for x in items
                )
        except Exception:
            pass
    return (t["context"] + media_block + rules.prompt_block(t["project"]) + "\n\n---\n"
            + SYSTEM_RULES.format(workspace_rules=workspace_rules(t), env_rules=env_rules(t)))


def env_rules(t):
    return INPLACE_ENV_RULES if is_inplace(t) else WORKTREE_ENV_RULES.format(repo=t["repo"])


def inplace_rules(t):
    repo, cwd = t["repo"], claude_cwd_of(t)
    here = same_path(cwd, repo)
    pre = sorted(t.get("pre_dirty") or {})
    if pre:
        shown = "\n".join(f"   - {x}" for x in pre[:40]) + (f"\n   - …（共 {len(pre)} 个）" if len(pre) > 40 else "")
        dirty = (f"主仓库里有用户开工前就没提交的改动（{len(pre)} 个文件），是用户自己手头的工作：\n{shown}\n"
                 "   不要修改、还原、删除或提交这些文件。任务必须改到其中某个文件时先停下来：status 填 need_info，"
                 "在 questions 里写明要改哪个文件、为什么。")
    else:
        dirty = "任务期间如果出现不是你改的文件变化（用户或 Unity 编辑器所为），不要动它们，也不要提交。"
    where_line = (f"你的当前工作目录就是任务主仓库 {repo}。" if here
                  else f"你的当前工作目录是 {cwd}（为了加载项目的 MCP），任务主仓库是 {repo}。")
    return INPLACE_RULES.format(where_line=where_line, base=t.get("base_branch") or "当前分支", branch=t["branch"],
                                dirty_block=dirty, git="git" if here else f"git -C {shell_quote(repo)}")


def workspace_rules(t):
    if is_inplace(t):
        return inplace_rules(t)
    if legacy_cwd(t):
        return LEGACY_WORKSPACE_RULES.format(branch=t["branch"])
    wt = t["worktree"]
    return WORKSPACE_RULES.format(cwd=claude_cwd_of(t), wt=wt, wt_q=shell_quote(wt), branch=t["branch"])


def wt_hint(t):
    """续接 / 打回提示词里的提醒：新任务的会话不在 worktree 里，要把路径说清楚"""
    if is_inplace(t):
        if same_path(claude_cwd_of(t), t["repo"]):
            return ""
        return (f"\n（提醒：任务主仓库是 {t['repo']}，已在任务分支 {t['branch']} 上，"
                f"git 用 `git -C {shell_quote(t['repo'])} …`。）")
    if legacy_cwd(t):
        return ""
    return (f"\n（提醒：修改只能写在 worktree {t['worktree']}，git 一律用 `git -C {shell_quote(t['worktree'])} …`，"
            "主仓库只读。）")


def learn_from(t, kind, text):
    """打回 / 放弃理由 → 提炼项目规则（后台，不阻塞）"""
    def done(ok, added, replaced, cost, err):
        with lock:
            if cost:
                t.setdefault("costs", []).append([datetime.now().strftime("%Y-%m-%d"), cost])      # 和 today_cost() 的日期键一致
            if added or replaced:
                t.setdefault("learned", []).extend(added + [f"{n}（替换：{o}）" for o, n in replaced])
            save()
        if added or replaced:
            ledger(t["id"], "rule_learn", True, f"{t['project']}：" + "；".join(added + [n for _, n in replaced]))
            agent.notify("Claude - 学到新的项目规则", t["project"], "；".join(added + [n for _, n in replaced])[:90], None)
        elif not ok:
            ledger(t["id"], "rule_learn", False, err[:200])
    rules.learn(t["project"], t["title"], t["id"], kind, text, done)


def submodule_paths(repo):
    try:
        with open(os.path.join(repo, ".gitmodules"), encoding="utf-8") as f:
            return [m.strip() for m in re.findall(r"^\s*path\s*=\s*(.+)$", f.read(), re.M) if m.strip()]
    except OSError:
        return []


def project_mcp_setup(t, cwd, claude_json=None):
    """启动目录下的项目级 MCP：返回 (要放行的 MCP 名, 需要显式注入的配置, 注入用的配置文件路径)"""
    names = project_mcp_names(cwd, claude_json)
    extra = extra_mcp_servers(t, cwd, claude_json)
    mcp_file = ""
    if extra:
        mcp_dir = os.path.join(DATA_DIR, "mcp_configs")
        os.makedirs(mcp_dir, exist_ok=True)
        mcp_file = os.path.join(mcp_dir, f"{t.get('id', 'task')}.json")
        with open(mcp_file, "w", encoding="utf-8") as f:
            json.dump({"mcpServers": extra}, f, ensure_ascii=False, indent=2)
        names = _valid_mcp(names + list(extra))
    return names, extra, mcp_file


def claude_cmd(t, prompt, resume=None, claude_json=None):
    wt = t["worktree"]
    cwd = claude_cwd_of(t)
    inplace = is_inplace(t)
    legacy = legacy_cwd(t) and not inplace
    wt_posix = wt.replace("\\", "/").lstrip("/")
    claude_bin = platform_compat.find_executable("claude") or "claude"
    git_ro = ("status", "diff", "log", "show", "grep", "blame", "ls-files", "rev-parse", "branch --show-current")
    git_w = ("add", "commit", "rm", "mv")
    allowed = ["Read", "Grep", "Glob", "LS", "TodoWrite",
               f"Edit(//{wt_posix}/**)", f"Write(//{wt_posix}/**)", f"MultiEdit(//{wt_posix}/**)",
               "Bash(git status:*)", "Bash(git diff:*)", "Bash(git log:*)", "Bash(git show:*)",
               "Bash(git grep:*)", "Bash(git blame:*)",
               *[f"Bash(git -C {w} {c}:*)" for w in path_forms(wt) for c in (*git_ro, *git_w)],
               "Bash(ls:*)", "Bash(find:*)", "Bash(grep:*)", "Bash(rg:*)", "Bash(cat:*)", "Bash(head:*)",
               "Bash(tail:*)", "Bash(wc:*)", "Bash(diff:*)",
               *[f"Bash(git -C {t['repo']}/Res {c}:*)" for c in ("log", "show", "diff", "ls-tree", "grep", "cat-file", "rev-parse")],
               "mcp__jira__jira_get_issue", "mcp__jira__jira_get_issue_images", "mcp__jira__jira_search",
               "mcp__jira__jira_download_attachments"]
    denied = ["Bash(git commit --no-verify:*)", "Bash(git commit -n:*)", "Bash(git push:*)", "Bash(git reset --hard:*)", "Bash(git checkout:*)", "Bash(git switch:*)",
              "Bash(git worktree:*)", "Bash(rm -rf:*)", "Bash(dws:*)", "Bash(curl:*)",
              *[f"Bash(git -C {w} {c}:*)" for w in path_forms(wt)
                for c in ("commit --no-verify", "commit -n", "push", "reset --hard", "checkout", "switch", "worktree")],
              "mcp__jira__jira_add_comment", "mcp__jira__jira_transition_issue", "mcp__jira__jira_update_issue"]
    mcp_names, extra = [], {}
    if inplace:
        # 主仓库模式：主仓库就是工作副本。放行在里面改和提交；拦住会把用户没提交的工作卷进去 / 冲掉的操作，分支由引擎管
        if same_path(cwd, t["repo"]):
            allowed += [f"Bash(git {c}:*)" for c in git_w]
        risky = ("add -A", "add --all", "add -u", "commit -a", "commit -am", "commit --all", "stash", "restore", "clean",
                 "reset", "rebase", "merge", "cherry-pick", "revert", "branch -D", "branch -d", "branch -m")
        denied += [f"Bash(git {c}:*)" for c in risky]
        denied += [f"Bash(git -C {w} {c}:*)" for w in path_forms(wt) for c in risky]
        for sub in submodule_paths(t["repo"]):
            sp = os.path.join(t["repo"], sub).replace("\\", "/").lstrip("/")
            denied += [f"Edit(//{sp}/**)", f"Write(//{sp}/**)", f"MultiEdit(//{sp}/**)"]
        mcp_names, extra, mcp_file = project_mcp_setup(t, cwd, claude_json)
        allowed += [f"mcp__{n}__*" for n in mcp_names]
    elif legacy:
        # 旧任务：会话就在 worktree 里，裸 git 写操作落在任务分支上，照旧放行
        allowed += [f"Bash(git {c}:*)" for c in git_w]
    else:
        # 新任务：会话在主仓库启动，裸 git 写操作会落到主仓库分支 → 禁用，只能 git -C <worktree>
        denied += [f"Bash(git {c}:*)" for c in git_w]
        for d in dict.fromkeys([cwd, t["repo"]]):
            if d and not os.path.normpath(wt).startswith(os.path.normpath(d) + os.sep):
                dp = d.replace("\\", "/").lstrip("/")
                denied += [f"Edit(//{dp}/**)", f"Write(//{dp}/**)", f"MultiEdit(//{dp}/**)"]
        # 项目级 MCP（如 funplay-<项目>）：放行，无人值守时不会卡在审批
        mcp_names, extra, mcp_file = project_mcp_setup(t, cwd, claude_json)
        allowed += [f"mcp__{n}__*" for n in mcp_names]
        for n in mcp_names:
            denied += [f"mcp__{n}__{x}" for x in MCP_WRITE_TOOLS.get(n, [])]
    cmd = [claude_bin, "-p", prompt, "--output-format", "json", "--permission-mode", "auto"]   # 自动授权模式：由分类器审批，allowed/denied 规则仍生效
    if not legacy and extra:
        cmd += ["--mcp-config", mcp_file]
    for d in dict.fromkeys([wt, t["repo"]]):
        if d and os.path.normpath(d) != os.path.normpath(cwd or ""):
            cmd += ["--add-dir", d]
    media_dir = os.path.join(DATA_DIR, "media_cache")
    if os.path.isdir(media_dir):
        cmd += ["--add-dir", media_dir]
    cmd += ["--allowedTools", *allowed, "--disallowedTools", *denied]
    cmd += ["--model", agent.model_for("task")]   # 默认 Opus，设置页「AI 模型」可改
    if resume:
        cmd += ["--resume", resume]
    return cmd


FORMAT_HINT = "Claude 没有按约定格式给出结论（缺少 ```json 结论块，或结论块不是合法 JSON），请人工核对改动后再决定是否通过"


def normalize_final(v):
    """把结论各字段归一成约定的类型：Claude 偶尔会把数组字段写成一整段话（或反过来），
    原样存下来会让审批弹窗渲染时抛错、钉钉卡片一个字一行。没给的字段不补。"""
    def text(x):
        return x if isinstance(x, str) else json.dumps(x, ensure_ascii=False)

    for k in ("changes", "verify", "questions"):
        if k in v:
            raw = v[k]
            items = raw if isinstance(raw, list) else raw.splitlines() if isinstance(raw, str) else [raw]
            v[k] = [s for s in (text(x).strip() for x in items if x is not None) if s]
    for k in ("summary", "reply_draft", "jira_comment"):
        if k in v and not isinstance(v[k], str):
            raw = v[k]
            v[k] = "\n".join(text(x) for x in raw) if isinstance(raw, list) else "" if raw is None else text(raw)
    return v


def parse_final(text):
    """取最后一个 ```json 结论块。取不到 / 解析不了时不能当成「做完了」——
    否则半成品会被当成 done 走 L1 自动合并，这里一律判为 need_info 等人工确认。"""
    text = text or ""
    m = None
    for m in re.finditer(r"```json\s*(\{.*?\})\s*```", text, re.S):
        pass
    if m:
        try:
            v = json.loads(m.group(1))
            if isinstance(v, dict):
                return normalize_final(v)
        except ValueError:
            pass
    lines = text.strip().splitlines()
    return {"status": "need_info", "summary": lines[0][:200] if lines else "（没有输出结论）",
            "questions": [FORMAT_HINT], "format_error": True}


def task_base(t):
    """任务 worktree 的基线 (分支名, 提交)。构建修复 / 资源接力：远端分支 meta.remote_branch 的最新提交
    （推送时推回的就是这个分支，基线必须和它一致，首次执行和打回重做都一样）；其余：主仓库当前分支。"""
    repo = t["repo"]
    rb = (t.get("meta") or {}).get("remote_branch")
    if rb:
        ok, out = git(["fetch", "origin", rb], repo, timeout=600)
        if not ok:
            raise RuntimeError(f"拉取远端分支 {rb} 失败：" + out[-400:])
        ok, sha = git(["rev-parse", f"origin/{rb}"], repo)
        if not ok:
            raise RuntimeError(f"读取远端分支 {rb} 失败：" + sha[-400:])
        return rb, sha
    ok, base = git(["rev-parse", "--abbrev-ref", "HEAD"], repo)
    ok2, sha = git(["rev-parse", "HEAD"], repo)
    if not (ok and ok2):
        raise RuntimeError("读取基线分支失败：" + (base if not ok else sha))
    o = repo_holder(repo, t.get("id")) if base.startswith(BRANCH_PREFIX) else None
    if o and o.get("branch") == base and o.get("base_branch"):
        # 主仓库这会儿停在别的任务的分支上（那个任务在主仓库里改、还没合并）：独立 worktree 的任务不能拿它当基线，用它原来的分支
        ok3, sha3 = git(["rev-parse", f"refs/heads/{o['base_branch']}"], repo)
        if ok3:
            return o["base_branch"], sha3
    return base, sha


def start_task(tid):
    with lock:
        t = S["tasks"][tid]
        t["status"], t["started"] = "running", now()
        t.pop("wait_reason", None)
        save()
    try:
        if not t.get("worktree") and use_inplace(t):
            base, sha = inplace_begin(t)
            ledger(tid, "inplace", True, f"主仓库 {t['repo']}：{base}@{sha[:8]} → 任务分支 {t['branch']}；"
                                         f"你没提交的 {len(t.get('pre_dirty') or {})} 个文件原样保留；Claude 启动目录 {t['claude_cwd']}")
        elif not t.get("worktree"):
            rb = t["meta"].get("remote_branch")
            base, sha = task_base(t)
            br = BRANCH_PREFIX + tid
            repo_meta = repo_policy.normalize_repo(t.get("repo_meta") or {"path": t["repo"], "type": t.get("repo_type") or "code"})
            wt_base = S["settings"].get("worktree_root") or WT_ROOT
            wt = os.path.join(wt_base, os.path.basename(t["repo"].rstrip("/\\")), tid)
            os.makedirs(os.path.dirname(wt), exist_ok=True)
            ok, out = git(["worktree", "add", "-b", br, wt, sha], t["repo"], timeout=900,
                          env=repo_policy.effective_lfs_env(repo_meta))
            if not ok:
                raise RuntimeError("创建 worktree 失败：" + out[-500:])
            with lock:
                t.update(base_branch=base, base_sha=sha, branch=br, worktree=wt)
                t["claude_cwd"] = resolve_claude_cwd(t)
                save()
            ledger(tid, "worktree", True, f"{wt} ← {base}@{sha[:8]}；Claude 启动目录 {t['claude_cwd']}")
            try:     # 主仓库里被 gitignore 的目录软链（生成代码 / 配置导出）复制过来，Claude 才看得到
                links = compilecheck.mirror_links(t["repo"], wt)
                if links:
                    ledger(tid, "mirror_links", True, f"复制 {len(links)} 个被忽略的目录软链：" + "、".join(l.split("/")[-1] for l in links[:8]))
            except Exception as ex:
                ledger(tid, "mirror_links", False, ex)
            if rb and t["source"] == "build":
                t["context"] += build_commit_ctx(t)
            if t["source"] == "res":
                res_bump(t, t["meta"]["res_target"], t["meta"].get("res_summary") or "")
        if t.get("source") == "jira" and not t.get("jira_started_at"):
            _try_jira_start(t, tid, reason="开工", allow_reopen=False)
        run_round(tid, build_prompt(t), None, "首次执行")
    except RepoBusy as ex:          # 主仓库这会儿被占着：回到排队，空闲了调度器会再开
        with lock:
            t["status"], t["wait_reason"] = "queued", str(ex)
            t.pop("started", None)
            save()
    except Exception as ex:
        with lock:
            t["status"], t["error"], t["finished"] = "error", str(ex), now()
            save()
        ledger(tid, "start", False, ex)
        agent.notify("Claude - 自主执行失败", t["title"][:40], str(ex), None, "Basso")


def run_round(tid, prompt, resume, label):
    t = S["tasks"][tid]
    timeout = S["settings"]["timeout_min"] * 60
    if is_inplace(t):
        inplace_enter(t)            # 主仓库必须停在本任务的分支上才能开跑
    if resume:
        prompt += wt_hint(t)
    t["round_ts"] = time.time()     # 桌面端在这之后说的话，这一轮的 Claude 看不到
    p = subprocess.Popen(claude_cmd(t, prompt, resume), cwd=claude_cwd_of(t), stdout=subprocess.PIPE,
                         stderr=subprocess.PIPE, text=True, encoding="utf-8", errors="replace",
                         env=platform_compat.build_utf8_env(base=agent.child_env()), stdin=subprocess.DEVNULL,
                         **platform_compat.popen_kwargs_new_group())
    procs[tid] = p
    try:
        out, err = p.communicate(timeout=timeout)
    except subprocess.TimeoutExpired:
        platform_compat.terminate_process_tree(p)
        out, err = p.communicate()
        raise RuntimeError(f"超时（{timeout // 60} 分钟），已终止；{'任务分支' if is_inplace(t) else 'worktree'} 保留，可打回让它继续")
    finally:
        procs.pop(tid, None)
    if t.get("status") == "cancelled":
        return
    try:
        res = json.loads(out)
    except ValueError:
        raise RuntimeError(agent.friendly_error((err or out or "无输出").strip()[-800:]))
    text = res.get("result") or ""
    cost = res.get("total_cost_usd") or 0
    tok = extract_tokens(res)
    day_key = datetime.now().strftime("%Y-%m-%d")
    final = parse_final(text)
    # 兜底：没提交的改动由引擎提交（主仓库模式不补提交：工作区里还有用户自己的改动，改为在校验里列出来）
    commit_leftovers(t)
    _, stat = git(["diff", "--stat", f"{t['base_sha']}..HEAD"], t["worktree"])
    _, commits = git(["log", "--oneline", f"{t['base_sha']}..HEAD"], t["worktree"])
    _, patch = git(["diff", f"{t['base_sha']}..HEAD"], t["worktree"], timeout=60)
    os.makedirs(DIFF_DIR, exist_ok=True)
    with open(os.path.join(DIFF_DIR, tid + ".patch"), "w", encoding="utf-8") as f:
        f.write(patch)
    with lock:
        t["session_id"] = res.get("session_id") or t.get("session_id")
        t["costs"].append([day_key, cost])
        t.setdefault("tokens", []).append([day_key, tok])
        t["token_totals"] = add_tokens(dict(t.get("token_totals") or empty_tokens()), tok)
        t["rounds"].append({"label": label, "at": now(), "text": text[-6000:], "cost": cost,
                            "tokens": tok, "duration_ms": res.get("duration_ms"), "num_turns": res.get("num_turns"),
                            "is_error": bool(res.get("is_error"))})
        t.update(final=final, diff_stat=stat[-3000:], commits=commits[-2000:], diff_size=len(patch),
                 finished=now(), finished_ts=time.time(), error=None, wt_sig=_wt_sig(t), uncommitted=[])
        t.pop("wt_pending", None)
        if res.get("is_error"):
            t["status"], t["error"] = "error", agent.friendly_error(text)
        elif t.get("status") != "cancelled":
            # 还不能进「待审」：仓库校验和编译没做完。一进待审，审批卡片就会发出去、能被点通过，
            # 追加消息也会触发续改，都会和下面的校验 / 编译并发。等它们做完再置 review。
            t["status"], t["note"] = "running", "改完校验：正在检查改动…"
        save()
    tok_note = f" | {tok['total']} tok (in {tok['input']}/out {tok['output']}/cache {tok['cache_read']+tok['cache_create']})" if tok["total"] else ""
    ledger(tid, "round", not res.get("is_error"), f"{label}：{final.get('status')} {final.get('summary', '')[:100]}{tok_note}")
    if res.get("is_error"):
        agent.notify("Claude - 自主执行失败", t["title"][:40], t.get("error") or "", None, "Basso")
        return
    if t.get("status") == "cancelled":
        return
    repo_meta = repo_policy.normalize_repo(t.get("repo_meta") or {"path": t.get("repo") or "", "type": t.get("repo_type") or "code"})
    ok_files, files_out = git(["diff", "--name-only", f"{t.get('base_sha') or 'HEAD'}..HEAD"], t["worktree"])
    changed_files = [ln.strip() for ln in (files_out or "").splitlines() if ln.strip()] if ok_files else []
    try:
        change_summary = repo_policy.summarize_changes(t["worktree"], t.get("base_sha") or "", changed_files)
    except Exception:
        change_summary = {"text_files": [], "binary_files": [], "editor_files": [], "total_files": len(changed_files), "requires_manual_merge": False}
    try:
        repo_checks = repo_policy.run_repo_checks(repo_meta, t["worktree"], changed_files)
    except Exception:
        repo_checks = []
    if is_inplace(t):
        try:
            repo_checks = list(repo_checks) + inplace_checks(t)
        except Exception as ex:
            repo_checks = list(repo_checks) + [{"check": "main_repo", "ok": False, "detail": f"核对主仓库工作区出错：{ex!r}"[:300]}]
    with lock:
        t["repo_type"] = repo_meta["type"]
        t["change_summary"] = change_summary
        t["repo_checks"] = repo_checks
        save()
    for rc in repo_checks:
        ledger(tid, f"check:{rc['check']}", rc["ok"], rc["detail"][:200])
    # 改完先编译：仅针对 code 仓库且启用 compile_cs 时执行
    if repo_policy.should_run_compile_check(repo_meta, S["settings"].get("compile_check", True)) \
            and (final.get("status") == "done" or final.get("format_error")):      # 结论格式不对时状态未知，照样编译给审核的人参考
        with lock:
            if t.get("status") != "cancelled":
                t["note"] = "改完先编译：正在编译改动涉及的程序集…"
            save()
        try:
            cres = compilecheck.check(t["repo"], t["worktree"], t["base_sha"])
        except Exception as ex:
            cres = {"status": "skip", "summary": f"编译检查出错：{ex!r}"[:300]}
        with lock:
            t["compile"] = {k: cres.get(k) for k in ("status", "summary", "new_errors", "seconds")}
            save()
        ledger(tid, "compile", cres["status"] != "fail", cres["summary"][:300])
        if t["status"] == "cancelled":
            t.pop("note", None)
            return
        n = t.get("compile_fixes", 0)
        if cres["status"] == "fail" and n < S["settings"].get("compile_fix_rounds", 2):
            with lock:
                t["compile_fixes"] = n + 1
                t.pop("note", None)
                save()
            return run_round(tid, f"引擎用 Roslyn 编译检查发现，你的改动引入了以下编译错误（只列改动后新增的，"
                                  f"共 {len(cres.get('new_errors') or [])} 个）：\n{compilecheck.errors_text(cres)}\n\n"
                                  + ("（主仓库里用户没提交的改动也参与了这次编译；错误如果出在那些不是你改的文件里，不要去改它们，在 questions 里说明。）\n"
                                if is_inplace(t) else "")
                             + "请修复并提交。规则不变，最后同样以 ```json 结论块结尾。",
                             t.get("session_id"), f"编译修复（第 {n + 1} 轮）")
    on_desktop = _desktop_session(t)[0] == "busy"
    with lock:      # 校验 / 编译都做完了，现在才进待审
        t.pop("note", None)
        if t.get("status") == "cancelled":
            save()
            return
        t["status"] = "review"
        save()
    if on_desktop:      # 这一轮跑着的时候桌面端又接着干上了：等它做完再重写结论、进待审，现在不通知、不自动执行、不续改
        enter_desktop(t, "这一轮结束时桌面端还在续接同一个会话")
        return
    if t["source"] == "res" and t["meta"].get("res_pending") and not t.get("applied"):
        head = t["meta"].pop("res_pending")
        ledger(tid, "res_update", True, f"执行期间美术库又有新提交 → {head[:9]}，自动续查")
        res_bump(t, head, "追加资源")
        threading.Thread(target=feedback, args=(tid, f"执行期间美术库又推了新提交，引擎已把 Res 指针更新到 {head[:9]}，"
                         "请检查新增部分对程序侧的影响，最后同样以 ```json 结论块结尾。"), kwargs={"raw": True, "label": "追加资源续查"},
                         daemon=True).start()
        return
    if t.get("pending_updates") and S["settings"]["follow_updates"]:
        ledger(tid, "follow_update", True, f"执行期间需求有 {len(t['pending_updates'])} 条追加消息，自动续改")
        threading.Thread(target=flush_updates, args=(tid,), daemon=True).start()
        return
    has_commit = bool(commits.strip())
    cfail = (t.get("compile") or {}).get("status") == "fail"
    check_fail = any(not c.get("ok") for c in (t.get("repo_checks") or []))
    merge_ok, merge_block_reason = repo_policy.can_auto_merge(
        repo_meta, changed_files, (S["settings"].get("levels") or {}).get("merge", "L2")
    )
    say = {"done": "做完了，等你审核" + ("，但编译没过" if cfail else ""), "need_info": "需要你确认问题", "cannot": "处理不了"}.get(final.get("status"), "等你审核")
    agent.notify("Claude - 自主执行待审核", t["title"][:40],
                 f"{final.get('summary') or ''}（{len(commits.splitlines())} 个提交）",
                 f"Claude 请确认：{t.get('project') or ''}任务{say}")
    # L1 自动动作（严格尊重前置依赖及仓库二进制安全守卫：merge 被拦截时级联暂缓所有依赖它的动作）
    runnable, deferred = auto_eligible_actions(t, S["settings"], has_commit, cfail or check_fail)
    if "merge" in runnable and not merge_ok:
        blocked = {"merge"}
        changed = True
        while changed:
            changed = False
            for a in list(runnable):
                if a in blocked:
                    continue
                if any(d in blocked for d in required_deps(t, a, has_commit=has_commit)):
                    blocked.add(a)
                    changed = True
        runnable = [a for a in runnable if a not in blocked]
        deferred = [a for a in ACTIONS if a in blocked] + [a for a in deferred if a not in blocked]
        ledger(tid, "auto_merge_guard", False, merge_block_reason)
    if (cfail or check_fail) and (runnable or deferred):
        ledger(tid, "auto_apply", False, "校验或编译没通过，L1 自动动作不执行，等你审核")
    elif final.get("status") == "done" and has_commit:
        if deferred:
            ledger(tid, "auto_apply_wait", True,
                   "L1 暂缓（等待前置合并/推送）：" + "、".join(ACTION_NAMES[a] for a in deferred))
        if runnable:
            ledger(tid, "auto_apply", True, "L1 自动执行：" + "、".join(ACTION_NAMES[a] for a in runnable))
            apply(tid, {a: True for a in runnable}, auto=True)


JUNK = (".serena/", ".claude/", ".DS_Store")


def commit_leftovers(t):
    """Claude 漏提交的改动由引擎补提交；工具生成的目录（.serena/ 等）不提交。
    补提交被仓库钩子拦下时记在 t["commit_blocked"]，apply() 据此拒绝继续（否则合并后删 worktree 会丢改动）"""
    wt = t["worktree"]
    t["commit_blocked"] = None
    if is_inplace(t):
        return          # 主仓库工作区里有用户自己没提交的改动，分不清就不替任何人提交
    git(["add", "-u"], wt)
    _, others = git(["ls-files", "--others", "--exclude-standard"], wt)
    keep = [f for f in others.splitlines() if f and not f.startswith(JUNK) and not f.endswith(".DS_Store")]
    if keep:
        git(["add", "--", *keep], wt)
    ok, staged = git(["diff", "--cached", "--name-only"], wt)
    if staged.strip():
        ok, out = git(["commit", "-m", f"chore: Claude 自主执行未提交的改动（{t['title'][:40]}）"], wt)
        t["commit_blocked"] = None if ok else (out[-600:] or "git commit 失败（没有输出）")
        if not ok:
            ledger(t["id"], "commit_leftovers", False, "补提交被仓库钩子拦下：" + out[-200:])


def recent_auto_rebuilds(key, hours=6):
    with lock:
        return sum(1 for ts, k in S.get("rebuilds", []) if k == key and time.time() - ts < hours * 3600)


BUILD_RULES = """
这是一次 Jenkins 构建失败的自动修复。要求：
- 先根据日志摘录（完整日志可以用 Read / grep 读：{log}）确认根因，再看「上次成功构建 → 本次失败」之间的提交，找出引入问题的提交；
- 如果根因其实是环境问题（构建机离线、网络/代理/S3 超时、证书、磁盘、License），不要改代码，status 填 cannot，summary 写清楚是什么环境问题、建议谁处理；
- 远端分支在失败之后如果已经有新提交，先检查是不是已经被人修好了；修好了就不要改，status 填 cannot 并说明；
- 代码/工程问题：做最小修复并提交（不要顺手重构），summary 写清楚根因和引入它的提交（作者）；
- reply_draft 写一段可以发到打包群的说明（根因、修复提交、需要谁注意什么）。
"""


def build_commit_ctx(t):
    m = t["meta"]
    wt = t["worktree"]
    parts = []
    if m.get("ok_sha"):
        ok, log = git(["log", "--oneline", "--no-merges", f'{m["ok_sha"]}..{m["sha"]}'], wt)
        parts.append(f'上次成功构建 #{m.get("ok_number")}（{m["ok_sha"][:8]}）→ 本次失败（{m["sha"][:8]}）之间的提交：\n'
                     + (log[-4000:] if ok and log.strip() else "（取不到，可能上次成功的提交不在这个分支上）"))
    if m.get("sha") and t.get("base_sha") and t["base_sha"] != m["sha"]:
        ok, log = git(["log", "--oneline", f'{m["sha"]}..{t["base_sha"]}'], wt)
        parts.append("失败之后远端分支又有了这些新提交（先检查是否已被修复）：\n" + (log[-3000:] if ok else ""))
    return "\n\n" + "\n\n".join(parts) + "\n" + BUILD_RULES.format(log=m.get("log_path"))


def create_build_task(b, project, repo, auto=False):
    """构建失败：先诊断（拉日志、摘录根因、分类），环境问题出重试卡片，代码问题派修复任务"""
    key = f'{b["key"]}#{b["number"]}'
    with lock:
        for t in S["tasks"].values():
            if t["source"] == "build" and t["meta"].get("build_key") == b["key"] and t["status"] in ACTIVE:
                return False, "这个构建任务已经在处理中", t["id"]
        tid = datetime.now().strftime("%m%d%H%M%S") + f"{abs(hash(key)) % 100:02d}"
        S["tasks"][tid] = {
            "id": tid, "source": "build", "ref": key, "title": f'{b["job"]} #{b["number"]} 构建失败',
            "project": project, "repo": repo, "context": "", "auto": auto, "status": "diagnosing",
            "meta": {"build_key": b["key"], "job": b["job"], "number": b["number"], "by": b.get("by")},
            "created": now(), "created_ts": time.time(), "rounds": [], "costs": [], "log": []}
        save()
    ledger(tid, "create", True, f"构建失败 {key}" + ("（自动）" if auto else ""))
    threading.Thread(target=diagnose_build, args=(tid, b), daemon=True).start()
    return True, "正在诊断构建失败", tid


def diagnose_build(tid, b):
    t = S["tasks"][tid]
    m = t["meta"]
    try:
        jurl = jenkins.job_url(b)
        info = jenkins.build_info(jurl, b["number"])
        text, path = jenkins.fetch_log(jurl, b["number"], b["job"])
        ex = jenkins.excerpt(text)
        cat = jenkins.classify(ex)
        sa = jenkins.success_around(jurl, b["number"])
        m.update(job_url=jurl, params=info["params"], sha=info["sha"], remote_branch=info["branch"],
                 ok_sha=sa["ok_sha"], ok_number=sa["ok_number"], later_success=sa["later_success"], log_path=path, stage=ex["stage"], root=ex["root"], category=cat)
        excerpt_path = path[:-4] + ".excerpt.txt"
        with open(excerpt_path, "w", encoding="utf-8") as f:
            f.write(ex["excerpt"])
        m["excerpt_path"] = excerpt_path
        ledger(tid, "diagnose", True, f'{jenkins.CAT_NAMES[cat]}｜阶段 {ex["stage"]}｜{ex["root"][:150]}')
        if t["status"] == "cancelled":
            return
        repo_ok = is_git_repo(t["repo"]) and not (HOOKS.get("root") and os.path.abspath(t["repo"]) == os.path.abspath(HOOKS["root"]))
        later = sa["later_success"]
        if cat == "env" or not repo_ok or not info["branch"] or later:
            why = (f"（之后的 #{later} 已构建成功，可能已被修好或重试成功，不再自动修复）" if later and cat != "env"
                   else "" if cat == "env" else
                   "（没找到本地代码仓，无法自动修复）" if not repo_ok else "（取不到构建分支，无法自动修复）")
            with lock:
                m["diagnose_only"] = True
                t.update(status="review", finished=now(), final={
                    "status": "env" if cat == "env" else "cannot",
                    "summary": f'{jenkins.CAT_NAMES[cat]}{why}：失败阶段「{ex["stage"] or "未知"}」，{ex["root"] or "见日志摘录"}',
                    "changes": [], "questions": [], "verify": []})
                save()
            auto_ok = (authz.normalize_levels(S["settings"]["levels"])["rebuild"] == "L1" and cat == "env" and not later
                       and recent_auto_rebuilds(b["key"]) == 0)
            agent.notify("Claude - 构建失败诊断", t["title"][:40], t["final"]["summary"][:80],
                         None if auto_ok else f'Claude 请确认：{b["job"]} 构建失败，是{jenkins.CAT_NAMES[cat]}')
            if auto_ok:
                ledger(tid, "auto_apply", True, "L1 自动重试构建（同一任务 6 小时内只自动重试一次）")
                apply(tid, {"rebuild": True}, auto=True)
            return
        with lock:
            t["context"] = f"""Jenkins 构建失败，请修复。
任务：{b["job"]} #{b["number"]}（{jurl}/{b["number"]}/）
构建分支：{info["branch"]}    失败提交：{info["sha"]}    触发人：{b.get("by") or ""}
构建参数：{json.dumps(info["params"], ensure_ascii=False)}
规则初判：{jenkins.CAT_NAMES[cat]}；失败阶段：{ex["stage"] or "未知"}
根因行：{ex["root"] or "（规则没找到，需要你读日志判断）"}

日志摘录（已去掉 Licensing / usbmuxd 等常态噪声）：
{ex["excerpt"]}
"""
            enqueue(t)
            save()
    except Exception as ex:
        with lock:
            t.update(status="error", error=f"诊断失败：{ex!r}", finished=now())
            save()
        ledger(tid, "diagnose", False, ex)


RES_RULES = """
这是一次「美术资源到达」的自动接力。worktree 里已经由引擎提交了 Res 指针更新（美术库子模块没有检出）。
- 美术库改动只读查看：git -C {repo}/Res log / show / diff / ls-tree / grep（old={old}，new={new}）；不要修改美术库里的任何东西；
- 检查程序侧要不要跟着改：主仓库代码 / prefab / 配置里引用的被删资源或路径（按 GUID 或路径 grep 主仓库，不含 Res）、
  新加的物品组 / 关卡 / 多语言 key 程序侧有没有对应的配置或代码、资源目录变化是否影响打包收集（Addressables / 资源清单）；
- 需要改就在主仓库做最小改动并提交；不需要改就只保留指针提交，status 填 done；
- 发现美术侧问题（缺图、命名不规范、配置没导出、和竞品相似风险等）写进 questions，并在 reply_draft 里点名需要谁处理；
- reply_draft：一段回到群里的话，说明资源已接入哪个分支、测试包会出、需要美术/策划验证什么；有问题就说清楚。
"""


def res_bump(t, sha, summary=""):
    """在 worktree 里把 Res 指针更新到 sha 并提交（不检出子模块）"""
    wt = t["worktree"]
    ok, out = git(["update-index", "--cacheinfo", f"160000,{sha},Res"], wt)
    if not ok:
        raise RuntimeError("更新 Res 指针失败：" + out[-300:])
    msg = f'chore({t["meta"]["remote_branch"]}): 更新美术库指针 → {sha[:9]}' + (f"（{summary[:60]}）" if summary else "")
    ok, out = git(["commit", "-m", msg], wt)
    if not ok and "nothing to commit" not in out:
        raise RuntimeError("提交 Res 指针失败：" + out[-300:])
    with lock:
        t["meta"]["res_target"] = sha
        save()
    ledger(t["id"], "res_bump", True, msg)


def create_res_task(project, repo, msg=None, hint="", auto=False):
    """资源到达接力：msg = 触发消息 {ids, when, chat, sender, content}，手动派活时可为空"""
    if not resrelay.res_dir(repo):
        return False, f"项目「{project}」的本地仓库（{repo}）没有 Res 美术库子模块：{resrelay.LAST_ERR.get(repo, '')}", None
    msg = msg or {}
    with lock:
        for t in S["tasks"].values():
            if t["source"] == "res" and t["project"] == project and t["status"] in ACTIVE:
                if msg.get("ids"):   # 同一波资源的多条消息并到一个任务
                    t["meta"]["ids"] = list(dict.fromkeys((t["meta"].get("ids") or []) + msg["ids"]))
                    save()
                return False, "这个项目已经有资源接力在进行中（新消息已并入）", t["id"]
        tid = datetime.now().strftime("%m%d%H%M%S") + f"{abs(hash(project)) % 100:02d}"
        S["tasks"][tid] = {
            "id": tid, "source": "res", "ref": f'{project}@{msg.get("when") or now()}',
            "title": f'{project} 资源到达接力' + (f'（{msg.get("sender")}：{(msg.get("content") or "")[:30]}）' if msg else ""),
            "project": project, "repo": repo, "context": "", "auto": auto, "status": "diagnosing",
            "meta": {"ids": msg.get("ids") or [], "chat": msg.get("chat"), "msg_when": msg.get("when"), "hint": hint},
            "created": now(), "created_ts": time.time(), "rounds": [], "costs": [], "log": []}
        save()
    ledger(tid, "create", True, f"资源接力 {project}" + ("（自动）" if auto else ""))
    threading.Thread(target=diagnose_res, args=(tid,), daemon=True).start()
    return True, "正在检查美术库", tid


def diagnose_res(tid):
    t = S["tasks"][tid]
    m, repo = t["meta"], t["repo"]
    try:
        ok, out = resrelay.fetch(repo)
        if not ok:
            raise RuntimeError("拉取主仓库 / 美术库远端失败：" + out[-300:])
        br = resrelay.pick_branch(repo, m.get("msg_when") or datetime.now().strftime("%Y-%m-%d %H:%M:%S"), m.get("hint") or "")
        if not br and t.get("auto"):      # 自动识别的消息但美术库没有新提交：多半是误识别，安静结束
            with lock:
                t.update(status="cancelled", closed=now(), note="美术库近 6 小时没有新提交，判为误识别")
                save()
            ledger(tid, "res_dismiss", True, "美术库近 6 小时没有新提交，自动结束")
            return
        if not br:
            return res_card(t, "cannot", "最近 6 小时美术库没有任何分支有新提交（且主仓库有同名分支），资源可能还没推上来", blocker=True)
        m["remote_branch"] = br
        # 等这一波推完：美术库该分支安静 res_settle_min 分钟
        for _ in range(48):
            quiet = minutes_since(resrelay.last_res_commit_time(repo, br))
            if t["status"] == "cancelled":
                return
            if quiet is None or quiet >= S["settings"]["res_settle_min"]:
                break
            with lock:
                t["note"] = f"美术库 {br} {quiet:.0f} 分钟前还有新提交，等这一波推完…"
                save()
            time.sleep(150)
            resrelay.fetch(repo)
        t.pop("note", None)
        rep = resrelay.precheck(repo, br)
        m.update(report=resrelay.report_text(rep), res_target=rep.get("res_head"), res_old=rep.get("pointer"),
                 res_summary=(rep.get("subjects") or [""])[0] + (f" 等 {rep.get('n_commits')} 个提交" if (rep.get("n_commits") or 0) > 1 else ""))
        try:
            folder = HOOKS["build_folder"](t["project"])
            m["rebuild_jobs"] = resrelay.debug_jobs(jenkins, folder, br) if folder else []
        except Exception as ex:
            m["rebuild_jobs"] = []
            ledger(tid, "jobs", False, ex)
        ledger(tid, "diagnose", True, m["report"].splitlines()[0])
        if t["status"] == "cancelled":
            return
        if rep.get("blocker"):
            return res_card(t, "need_info", "资源有问题，先别接：" + "；".join(rep["issues"]), blocker=True,
                            reply="资源检查没通过，麻烦先处理一下：\n" + "\n".join(f"- {i}" for i in rep["issues"]))
        if rep.get("synced"):
            return res_card(t, "done", f"主仓库 {br} 的 Res 指针已经是美术库最新（{(rep.get('res_head') or '')[:9]}），无需接力，可以直接出测试包",
                            reply=f"资源已经在 {br} 分支上了，测试包出来后请验证一下。")
        with lock:
            t["context"] = (f"美术资源到达：项目 {t['project']}，分支 {br}。\n"
                            + (f"触发消息（{m.get('chat')}）：{t['title']}\n" if m.get("ids") else "")
                            + "\n引擎预检报告：\n" + m["report"] + "\n"
                            + RES_RULES.format(repo=repo, old=rep.get("pointer"), new=rep.get("res_head")))
            enqueue(t)
            save()
    except Exception as ex:
        with lock:
            t.update(status="error", error=f"资源检查失败：{ex!r}", finished=now())
            save()
        ledger(tid, "diagnose", False, ex)


def res_card(t, status, summary, blocker=False, reply=""):
    with lock:
        t["meta"]["diagnose_only"] = True
        t.update(status="review", finished=now(), final={"status": status, "summary": summary, "changes": [],
                                                         "questions": [], "verify": [], "reply_draft": reply})
        if blocker:
            t["meta"]["rebuild_jobs"] = []
        save()
    agent.notify("Claude - 资源接力", t["title"][:40], summary[:80],
                 f"Claude 请确认：{t['project']} 的资源{'有问题' if blocker else '检查完了'}")


def res_follow():
    """进行中的资源接力：美术库又有新提交 → 待审中（未执行动作）就更新指针并让 Claude 接着检查，执行中等本轮结束"""
    for t in list(S["tasks"].values()):
        if t["source"] != "res" or t["status"] not in ("review", "running", "desktop") or t["meta"].get("diagnose_only"):
            continue
        m = t["meta"]
        resrelay.fetch(t["repo"])
        ok, head = resrelay.git(["rev-parse", f'origin/{m["remote_branch"]}'], resrelay.res_dir(t["repo"]))
        if not ok or head == m.get("res_target") or head == m.get("res_pending"):
            continue
        quiet = minutes_since(resrelay.last_res_commit_time(t["repo"], m["remote_branch"]))
        if quiet is not None and quiet < S["settings"]["res_settle_min"]:
            continue
        ok, log = resrelay.git(["log", "--format=%h %an %s", f'{m["res_target"]}..{head}'], resrelay.res_dir(t["repo"]))
        ledger(t["id"], "res_update", True, f"美术库又有新提交 → {head[:9]}")
        if t["status"] == "review" and not t.get("applied"):
            res_bump(t, head, "追加资源")
            feedback(t["id"], f"美术库在你检查之后又推了新提交，引擎已把 Res 指针更新到 {head[:9]}：\n{log}\n\n"
                              "请同样检查程序侧影响，最后同样以 ```json 结论块结尾。", raw=True, label="追加资源续查")
        else:
            with lock:
                m["res_pending"] = head
                save()
            agent.notify("Claude - 美术库有新提交", t["title"][:40], "执行中，这一轮结束后请留意", None)


def required_deps(t, a, has_commit=None):
    """动作 a 的前置依赖列表。有代码提交的任务，外部通知/关单/重构建必须等代码推送完成。"""
    if has_commit is None:
        has_commit = bool((t.get("commits") or "").strip())
    src = t.get("source")
    if a == "push":
        return [] if src in ("build", "res") else ["merge"]
    if a in ("jira", "reply", "rebuild"):
        # 纯诊断型（环境构建失败、资源预检阻断）没有本地提交，可直接执行对应动作
        if (t.get("meta") or {}).get("diagnose_only"):
            return []
        if has_commit and applicable(t, "push"):
            return ["push"]
    return []


def auto_eligible_actions(t, settings, has_commit, cfail=False):
    """计算 L1 可立即自动执行的动作和被前置依赖暂缓的动作。返回 (runnable, deferred)。"""
    levels = authz.normalize_levels(settings.get("levels"))
    done = t.get("applied") or {}
    cand = [a for a in ACTIONS if levels.get(a) == "L1" and applicable(t, a) and not done.get(a)]
    if cfail or not has_commit:
        return [], cand
    runnable = []
    changed = True
    while changed:
        changed = False
        for a in cand:
            if a in runnable:
                continue
            deps = required_deps(t, a, has_commit=has_commit)
            if all(done.get(d) or d in runnable for d in deps):
                runnable.append(a)
                changed = True
    deferred = [a for a in cand if a not in runnable]
    return runnable, deferred


def approval_plan(t):
    """这条待审任务点「通过」会执行什么、能不能回群、哪些不能执行及原因"""
    done = t.get("applied") or {}
    return authz.plan([a for a in ACTIONS if applicable(t, a) and not done.get(a)], S["settings"].get("levels"),
                      lambda a: required_deps(t, a))


def pending_confirm(t):
    """还没执行、且授权为 L2（需你确认）的动作"""
    p, lv = approval_plan(t), authz.normalize_levels(S["settings"]["levels"])
    return [a for a in ACTIONS if (a in p["approve"] or (a == "reply" and p["reply"])) and lv[a] == "L2"]


def applicable(t, a):
    if t["source"] == "res":
        m = t["meta"]
        return ((a == "push" and not m.get("diagnose_only")) or (a == "rebuild" and bool(m.get("rebuild_jobs")))
                or (a == "reply" and bool(m.get("ids"))))
    if t["source"] == "build":
        return a == "rebuild" or (a == "push" and not t["meta"].get("diagnose_only"))
    if a == "rebuild":
        return False
    if a == "jira":
        return t["source"] == "jira"
    if a == "reply":
        return t["source"] == "req"
    return True


# ---------- 审核动作 ----------

def update_prompt(msgs, t=None):
    body = "\n".join(f'[{m.get("when", "")[5:16]}] {m.get("sender", "")}：{m.get("content", "")}' for m in msgs)
    return ("你开始处理之后，群里围绕这个需求又有了新消息（可能补充、修改甚至推翻了之前的要求）：\n" + body +
            f"\n\n请以最新结论为准，检查已有提交是否还符合要求：需要改就在{where(t or {})}接着改并提交，"
            "不需要改就说明理由。最后同样以 ```json 结论块结尾（reply_draft 要反映最新结论）。")


def flush_updates(tid):
    with lock:
        t = S["tasks"].get(tid)
        # 现在不能续改（比如刚转成桌面处理中）就先留着，等回到待审再带上，不能取出来又丢掉
        msgs = t.pop("pending_updates", None) if t and t["status"] in ("review", "error") else None
        save()
    if t and msgs:
        feedback(tid, update_prompt(msgs, t), raw=True, label="需求更新续改")


def feedback(tid, text, raw=False, label="打回修改", from_desktop=False):
    """from_desktop：桌面端续接结束后的重新总结，只有它能从「桌面处理中」开跑"""
    with lock:
        t = S["tasks"].get(tid)
        if t and t["status"] == "desktop" and not from_desktop:
            return False, "桌面端正在续接这个任务，等它做完回到待审核再打回"
        if not t or t["status"] not in ("review", "error", "desktop"):
            return False, "当前状态不能打回"
        if not wt_alive(t):
            return False, "任务分支已不存在（用「打回重做」重新开）" if is_inplace(t) else "worktree 已不存在"
        t["status"], t["started"] = "running", now()
        # 已经合并 / 推送过再打回：清掉这些标记，否则续改的新提交不会被再次合并推送
        redo_acts = {a: t["applied"].pop(a) for a in ("merge", "push", "rebuild") if (t.get("applied") or {}).get(a)}
        if redo_acts:
            t.setdefault("applied_history", []).append({"at": now(), "applied": redo_acts, "commits": t.get("commits")})
        save()
    ledger(tid, "feedback", True, text[:300])
    t["compile_fixes"] = 0
    if not raw:
        learn_from(t, "打回修改意见", text)

    def work():
        try:
            if t.get("source") == "jira" and not raw:
                _try_jira_start(t, tid, reason=label, allow_reopen=True)
            prompt = text if raw else (f"用户审核后打回，意见如下，请在{where(t)}接着改并提交：\n{text}\n\n"
                                       "规则不变，最后同样以 ```json 结论块结尾。")
            pend = None if raw else t.pop("pending_updates", None)
            if pend:
                prompt = update_prompt(pend, t) + "\n\n另外，" + prompt
            if t.get("session_id"):
                run_round(tid, prompt, t["session_id"], label)
            else:
                run_round(tid, build_prompt(t) + "\n\n" + prompt, None, label)
        except Exception as ex:
            with lock:
                t["status"], t["error"], t["finished"] = "error", str(ex), now()
                save()
            ledger(tid, "feedback_round", False, ex)
    threading.Thread(target=work, daemon=True).start()
    return True, "已打回，Claude 正在接着改"


def tip_of(t):
    """任务改动的顶端：主仓库模式用任务分支名（合并后主仓库的 HEAD 已经回到基线分支），worktree 模式就是 HEAD"""
    return t["branch"] if is_inplace(t) else "HEAD"


def _wt_sig(t):
    """工作树当前状态指纹：HEAD + 相对基线的完整 diff（含未提交）+ 未跟踪文件。变了就说明有人（比如桌面端续接）改过。"""
    wt, base = t.get("worktree"), t.get("base_sha")
    if not wt or not base or not os.path.isdir(wt):
        return None
    if is_inplace(t):
        # 主仓库模式只看任务分支的提交：工作区里用户自己随手改的东西不算「续改」，否则每改一下都会自动重跑一轮
        ok, head = git(["rev-parse", "--verify", "--quiet", f"refs/heads/{t.get('branch')}"], t["repo"])
        return hashlib.sha1(("inplace\n" + head).encode()).hexdigest()[:16] if ok else None
    _, head = git(["rev-parse", "HEAD"], wt)
    _, diff = git(["diff", base], wt, timeout=60)
    _, others = git(["ls-files", "--others", "--exclude-standard"], wt)
    keep = [x for x in others.splitlines() if x and not x.startswith(JUNK) and not x.endswith(".DS_Store")]
    return hashlib.sha1((head + "\n" + diff + "\n" + "\n".join(keep)).encode("utf-8", "replace")).hexdigest()[:16]


def _session_log(t):
    """任务对应的 Claude 会话记录文件（~/.claude/projects/<路径编码>/*.jsonl），没有返回空串"""
    try:
        enc = re.sub(r"[^A-Za-z0-9]", "-", claude_cwd_of(t))   # 会话按启动目录归档
        d = os.path.join(os.path.expanduser("~"), ".claude", "projects", enc)
        if not legacy_cwd(t) or is_inplace(t):
            # 新任务在主仓库启动：同目录下还有别的任务 / 用户自己的会话，只看本任务的会话记录
            f = os.path.join(d, f"{t['session_id']}.jsonl") if t.get("session_id") else ""
            return f if f and os.path.isfile(f) else ""
        fs = [os.path.join(d, x) for x in os.listdir(d) if x.endswith(".jsonl")]
        return max(fs, key=os.path.getmtime) if fs else ""
    except Exception:
        return ""


def _desktop_last_write(t):
    """会话记录最近一次写入的时间戳；桌面端续接会把对话追加到同一份记录里。没有记录返回 0。"""
    try:
        f = _session_log(t)
        return os.path.getmtime(f) if f else 0
    except OSError:
        return 0


SESSION_TAIL = 4 * 1024 * 1024
_talk_cache = {}         # 任务 id → ((文件, 修改时间, 大小), 结果)


def _desktop_talk_ts(t):
    """本轮开跑之后，人在桌面端（或终端）续接这个会话的最近一条对话时间戳；没有返回 0。
    引擎自己跑的轮次（entrypoint 是 sdk-*）不算，光打开会话、改标题这类写入也不算。"""
    f, mt = _session_log(t), _desktop_last_write(t)
    if not f or mt <= _round_ts(t):
        return 0
    try:
        size = os.path.getsize(f)
        key = (f, mt, size, _round_ts(t))
        hit = _talk_cache.get(t["id"])
        if hit and hit[0] == key:
            return hit[1]
        with open(f, "rb") as fh:
            fh.seek(max(0, size - SESSION_TAIL))
            lines = fh.read().splitlines()
    except OSError:
        return 0
    last, tagged = 0, False
    for ln in lines:
        if b'"entrypoint"' not in ln:
            continue
        try:
            r = json.loads(ln)
            ts = datetime.fromisoformat(str(r["timestamp"]).replace("Z", "+00:00")).timestamp()
        except (ValueError, KeyError, TypeError):
            continue
        tagged = True
        if r.get("type") in ("user", "assistant") and not str(r.get("entrypoint")).startswith("sdk"):
            last = max(last, ts)
    if not tagged:         # 旧版 Claude 的记录不带来源：只能看文件在本轮结束后有没有再被写过
        last = mt if mt > _finished_ts(t) + 30 else 0
    res = last if last > _round_ts(t) else 0
    _talk_cache[t["id"]] = (key, res)
    return res


def _pid_matches(pid, started):
    """登记的进程还在，且不是进程号被别的程序复用了"""
    if not platform_compat.is_process_alive(pid):
        return False
    if platform_compat.is_windows() or not started:
        return True
    try:
        p = subprocess.run(["ps", "-o", "lstart=", "-p", str(pid)], capture_output=True, text=True, timeout=10,
                           env={**os.environ, "TZ": "UTC", "LC_ALL": "C"})
        return p.returncode != 0 or p.stdout.split() == str(started).split()
    except Exception:
        return True


def _desktop_session(t):
    """桌面版 / 终端里这个任务的会话现在在不在忙：返回 (状态, 这一段忙碌的起点)。
    Claude 把每个开着的会话登记在 ~/.claude/sessions/<pid>.json，跑长命令、等子任务、等你回答时都不是 idle，
    比「多久没写会话记录」可靠。状态：busy / idle / 空串（没开着，或旧版 Claude 没有登记状态）。"""
    sid = t.get("session_id")
    if not sid:
        return "", None
    d = os.path.join(os.path.expanduser("~"), ".claude", "sessions")
    try:
        names = [x for x in os.listdir(d) if x.endswith(".json")]
    except OSError:
        return "", None
    by_dir = legacy_cwd(t) and not is_inplace(t)       # 旧任务独占一个 worktree，在里面开的会话都算
    state = ""
    for x in names:
        try:
            with open(os.path.join(d, x), encoding="utf-8") as f:
                s = json.load(f)
            if s.get("sessionId") != sid and not (by_dir and s.get("cwd") and same_path(s["cwd"], claude_cwd_of(t))):
                continue
            if not s.get("status") or str(s.get("entrypoint") or "").startswith("sdk"):
                continue
            if not _pid_matches(s.get("pid"), s.get("procStart")):
                continue
        except (OSError, ValueError, AttributeError, TypeError):
            continue
        if s["status"] == "idle":
            state = "idle"
        elif s.get("statusUpdatedAt") is None or s.get("statusUpdatedAt") != t.get("desktop_ack"):
            return "busy", s.get("statusUpdatedAt")
    return state, None


def _finished_ts(t):
    """本轮结束时间（epoch）。新任务直接存了 finished_ts；旧任务的 finished 是不带年份的「MM-DD HH:MM:SS」，
    按今年解析，落在未来就说明是去年的（跨年）。"""
    if t.get("finished_ts"):
        return float(t["finished_ts"])
    try:
        cur = datetime.now()
        d = datetime.strptime(f"{cur.year}-{t.get('finished')}", "%Y-%m-%d %H:%M:%S")
        if (d - cur).total_seconds() > 86400:
            d = d.replace(year=cur.year - 1)
        return d.timestamp()
    except Exception:
        return 0


def _round_ts(t):
    """最近一轮引擎执行的开跑时间；旧数据没有就用结束时间"""
    return float(t.get("round_ts") or _finished_ts(t))


DESKTOP_QUIET_SECS = 120        # 桌面端会话空闲这么久，才认为这次续接做完了
DESKTOP_UNUSED_SECS = 600       # 打开了桌面端却一直没说话也没改东西：回到原来的状态（之后再动手会重新识别）


def enter_desktop(t, why):
    """待审 / 出错的任务转成「桌面处理中」：续接期间不能审批，做完重写结论后再进待审"""
    with lock:
        if t.get("status") not in ("review", "error"):
            return False
        t.update(desktop_from=t["status"], status="desktop", desktop_ts=time.time(), desktop_at=now())
        t.pop("wt_pending", None)
        save()
    ledger(t["id"], "desktop_start", True, why)
    return True


def leave_desktop(t, why):
    """续接没有产生新内容（或没法重新总结）：回到续接前的状态，把续接期间攒下的更新接着处理"""
    with lock:
        if t.get("status") != "desktop":
            return
        t["status"] = t.pop("desktop_from", None) or "review"
        (t.get("meta") or {}).pop("res_pending", None)      # 美术库的新提交交给 res_follow 重新发现
        pend = t["status"] == "review" and t.get("pending_updates") and S["settings"]["follow_updates"]
        save()
    ledger(t["id"], "desktop_end", True, why)
    if pend:
        threading.Thread(target=flush_updates, args=(t["id"],), daemon=True).start()


def watch_worktree(t):
    """跟踪桌面端续接，全自动闭环，不需要手动点任何按钮：
    待审 → 发现桌面端会话在忙 / 有新对话（或任务改动变了）→ 桌面处理中 → 会话空闲一阵、确认做完了
    → 刷新改动，让 Claude 在原会话里核对并重写结论（执行中）→ 回到待审 → 钉钉审批卡片重发（旧卡作废）。
    由 cardapprove.sync_loop 每 15 秒调一次。"""
    st = t.get("status")
    if st == "desktop":
        return _watch_desktop(t)
    if st not in ("review", "error") or not wt_alive(t):
        return False
    if _desktop_session(t)[0] == "busy":
        return enter_desktop(t, "检测到桌面端正在续接这个会话")
    if st == "error":
        return False
    talk = _desktop_talk_ts(t)
    if talk and int(talk) != t.get("desktop_synced"):
        return enter_desktop(t, "检测到桌面端有新的对话")
    sig = _wt_sig(t)
    if sig is None:
        return False
    if t.get("wt_sig") is None:           # 没有基线（旧任务 / 刚升级）：有未提交改动或提交数对不上就当作被改过
        _, dirty = ("", "") if is_inplace(t) else git(["status", "--porcelain"], t["worktree"])
        _, cm = git(["log", "--oneline", f"{t['base_sha']}..{tip_of(t)}"], t["worktree"])
        if not (dirty.strip() or len(cm.splitlines()) != len((t.get("commits") or "").splitlines())):
            t["wt_sig"] = sig
            return False
        t["wt_sig"] = ""
    if sig == t["wt_sig"]:
        t.pop("wt_pending", None)
        return False
    if t.get("wt_pending") != sig:        # 还在变：等下一轮
        t["wt_pending"] = sig
        return False
    t.pop("wt_pending", None)
    ledger(t["id"], "wt_changed", True, "检测到工作树有新改动（手动改的？），自动核对并重写结论，完成后重发钉钉审批卡片")
    ok, msg = resummarize(t["id"])
    if not ok:
        ledger(t["id"], "wt_resummarize", False, msg)
        refresh_changes(t["id"])          # 至少把改动同步进审批页并重发卡片
    return True


def _desktop_work(t):
    """这次续接有没有产生新内容（新对话或新改动），返回 (有没有, 最近一条对话的时间戳)"""
    talk = _desktop_talk_ts(t)
    if talk and int(talk) != t.get("desktop_synced"):
        return True, talk
    sig = _wt_sig(t)
    return bool(sig and t.get("wt_sig") and sig != t["wt_sig"]), talk


def _watch_desktop(t):
    if not wt_alive(t):
        leave_desktop(t, "任务分支 / 工作树已经不在了，没法重新核对，请看一下是不是已经手动处理完")
        return True
    if _desktop_session(t)[0] == "busy":
        t["desktop_busy_ts"] = time.time()
        return False
    work, talk = _desktop_work(t)
    idle = time.time() - max(talk, t.get("desktop_ts") or 0, t.get("desktop_busy_ts") or 0)
    if work and idle >= DESKTOP_QUIET_SECS:
        ledger(t["id"], "desktop_activity", True, "桌面端续接已结束，自动核对并重写结论，完成后重新进入待审")
        _finish_desktop(t, talk)
        return True
    if not work and idle >= DESKTOP_UNUSED_SECS:
        leave_desktop(t, "打开桌面端后没有新的对话和改动，结论不变")
        return True
    return False


def _finish_desktop(t, talk):
    t["desktop_synced"] = int(talk)       # 万一重新总结没跑起来，别拿同一段对话反复触发
    ok, msg = resummarize(t["id"])
    if not ok:
        ledger(t["id"], "wt_resummarize", False, msg)
        leave_desktop(t, "没能重新总结，先按已同步的改动回到待审")
    return ok, msg


def takeover_done(tid):
    """手动告诉系统桌面端续接做完了，不等空闲判断"""
    t = S["tasks"].get(tid)
    if not t or t["status"] != "desktop":
        return False, "这个任务现在不在桌面处理中"
    t["desktop_ack"] = _desktop_session(t)[1]        # 会话还显示在忙（比如挂着后台命令）也以你说的为准
    work, talk = _desktop_work(t)
    if not work:
        leave_desktop(t, "手动结束续接，没有新的对话和改动")
        return True, "桌面端没有新的对话和改动，已回到续接前的状态"
    ledger(tid, "desktop_activity", True, "手动结束续接，核对并重写结论")
    ok, msg = _finish_desktop(t, talk)
    return ok, "正在核对改动、重写结论，完成后回到待审核" if ok else msg


def refresh_changes(tid):
    """桌面端续接 / 手动改过 worktree 后，重新读取改动（不提交、不动状态）：
    更新 diff 补丁、统计、提交列表、涉及文件与仓库校验。工作区里没提交的改动也算进 diff，
    「通过并执行」前会自动补提交。"""
    t = S["tasks"].get(tid)
    if not t or t["status"] not in ("review", "error", "done", "desktop"):
        return False, "当前状态不需要刷新"
    wt = t.get("worktree")
    if not wt_alive(t) or not t.get("base_sha"):
        return False, "工作树已不存在，无法刷新"
    base = t["base_sha"]
    inp = is_inplace(t)
    # 主仓库模式只算任务分支上已提交的改动（工作区里没提交的可能是用户自己的，另在校验里列出）
    rng = [f"{base}..{t['branch']}"] if inp else [base]
    _, dirty = ("", "") if inp else git(["status", "--porcelain"], wt)
    dirty_files = [p for p in (ln.strip().split(None, 1)[-1] for ln in dirty.splitlines() if ln.strip()) if not p.startswith(JUNK) and not p.endswith(".DS_Store")]
    _, stat = git(["diff", "--stat", *rng], wt)
    _, commits = git(["log", "--oneline", f"{base}..{tip_of(t)}"], wt)
    _, patch = git(["diff", *rng], wt, timeout=60)
    ok_files, files_out = git(["diff", "--name-only", *rng], wt)
    changed_files = [ln.strip() for ln in (files_out or "").splitlines() if ln.strip()] if ok_files else []
    repo_meta = repo_policy.normalize_repo(t.get("repo_meta") or {"path": t.get("repo") or "", "type": t.get("repo_type") or "code"})
    try:
        change_summary = repo_policy.summarize_changes(wt, base, changed_files)
    except Exception:
        change_summary = t.get("change_summary")
    try:
        repo_checks = repo_policy.run_repo_checks(repo_meta, wt, changed_files)
        if inp:
            repo_checks = list(repo_checks) + inplace_checks(t)
    except Exception:
        repo_checks = t.get("repo_checks") or []
    os.makedirs(DIFF_DIR, exist_ok=True)
    with open(os.path.join(DIFF_DIR, tid + ".patch"), "w", encoding="utf-8") as fh:
        fh.write(patch)
    with lock:
        sig = _wt_sig(t)
        if sig != t.get("wt_sig"):
            t["rev"] = t.get("rev", 0) + 1      # 内容变了：审批卡片作废并重发
        t.update(diff_stat=stat[-3000:], commits=commits[-2000:], diff_size=len(patch), change_summary=change_summary,
                 repo_checks=repo_checks, uncommitted=dirty_files[:50], refreshed=now(), wt_sig=sig)
        save()
    ledger(tid, "refresh", True, f"{len(changed_files)} 个文件，{len(commits.splitlines())} 个提交，{len(dirty_files)} 个未提交")
    return True, f"已刷新：{len(changed_files)} 个文件改动" + (f"，其中 {len(dirty_files)} 个未提交（通过时自动补提交）" if dirty_files else "")


def resummarize(tid):
    """桌面端续改之后，让 Claude 在原会话里核对当前改动并重写结论（结果 / 改动点 / 待确认 / 需要验证）"""
    refresh_changes(tid)
    t = S["tasks"].get(tid) or {}
    scope = (f"再用 git diff / git log 核对任务分支 {t.get('branch')} 相对基线 {(t.get('base_sha') or '')[:8]} 的全部提交"
             "（桌面端改了没提交的要补提交；主仓库里用户自己没提交的改动不算），不要重新实现；" if is_inplace(t)
             else "再用 git diff / git log 核对当前 worktree 相对基线的全部改动（含未提交的），不要重新实现；")
    return feedback(tid, "用户刚在桌面端接着这个会话继续处理过（对话已在上文，可能还改了工作树）。请结合桌面端的讨论结论，"
                         + scope +
                         "确认无误后，按原规则重写最终结论（要体现桌面端讨论后的最新结论和取舍），"
                         "最后同样以 ```json 结论块结尾。", raw=True, label="桌面续改后重新总结", from_desktop=True)


def redo(tid, text):
    """已完成 / 已放弃 / 已出错且 worktree 已清理的任务，重新打回重做：
    在原 worktree 路径上从主仓库当前 HEAD 重建 worktree（保持路径不变才能 --resume 原会话），
    把你的意见发给原会话，让 Claude 在已合并的结果之上继续修正。改完回到待审，可再次通过并执行。"""
    with lock:
        t = S["tasks"].get(tid)
        if not t:
            return False, "找不到任务"
        if t["status"] not in ("done", "rejected", "error"):
            return False, "当前状态不能打回重做" + ("（待审的任务请用「打回接着改」）" if t["status"] == "review" else "")
        alive = wt_alive(t)
        if alive:
            t["status"] = "error"          # worktree / 任务分支还在：等价于普通打回，交给 feedback
        elif not t.get("worktree") or not t.get("repo") or not os.path.isdir(t["repo"]):
            return False, "缺少仓库或工作树路径，无法重建"
        elif (is_inplace(t) or use_inplace(t)) and repo_holder(t["repo"], tid):
            o = repo_holder(t["repo"], tid)
            return False, f"主仓库正被任务「{o['title'][:30]}」用着（分支 {o['branch']}），等它通过或放弃后再打回重做"
        else:
            t["status"], t["started"] = "running", now()
        save()
    if alive:
        return feedback(tid, text, label="打回重做")
    pushed = bool((t.get("applied") or {}).get("push"))
    upgrade = False
    try:
        repo, wt, br = t["repo"], t["worktree"], t["branch"]
        if is_inplace(t) or use_inplace(t):
            # 旧模式（独立 worktree）做完 / 放弃的需求、Jira、手动任务，重做时也转到主仓库里改和验证
            upgrade, old_cwd = not is_inplace(t), claude_cwd_of(t)
            base, sha = inplace_begin(t)      # 在主仓库当前分支（已含上次的结果）上重新开任务分支
            wt = t["worktree"]
            if upgrade:
                resumable = same_path(old_cwd, t["claude_cwd"])     # Claude 按启动目录归档会话：目录没变才续得上
                with lock:
                    t["upgraded_inplace"] = now()
                    if not resumable and t.get("session_id"):
                        t.setdefault("old_sessions", []).append(t.pop("session_id"))
                    save()
                ledger(tid, "inplace_upgrade", True, "原来在独立 worktree 里做的任务，这次重做改到主仓库任务分支上"
                       + ("" if resumable else "；原会话归档在旧 worktree 目录下续不上，开新会话"))
        else:
            base, sha = task_base(t)      # 构建修复 / 资源接力要回到构建分支，不能用主仓库当前分支；取不到基线就别动旧分支
            git(["worktree", "prune"], repo)
            git(["branch", "-D", br], repo)
            repo_meta = repo_policy.normalize_repo(t.get("repo_meta") or {"path": repo, "type": t.get("repo_type") or "code"})
            os.makedirs(os.path.dirname(wt), exist_ok=True)
            ok2, out = git(["worktree", "add", "-b", br, wt, sha], repo, timeout=900, env=repo_policy.effective_lfs_env(repo_meta))
            if not ok2:
                raise RuntimeError("重建 worktree 失败：" + out[-500:])
            try:
                compilecheck.mirror_links(repo, wt)
            except Exception as ex:
                ledger(tid, "mirror_links", False, ex)
        with lock:
            hist = t.setdefault("applied_history", [])
            if t.get("applied"):
                hist.append({"at": now(), "applied": t["applied"], "commits": t.get("commits")})
            t.update(base_branch=base, base_sha=sha, applied={}, jira_comment_at=None, jira_started_at=None, closed=None, error=None, compile_fixes=0)
            save()
        ledger(tid, "redo", True, f"{wt} ← {base}@{sha[:8]}：{text[:200]}")
        learn_from(t, "打回重做意见", text)
    except Exception as ex:
        with lock:
            t["status"], t["error"], t["finished"] = "error", str(ex), now()
            save()
        ledger(tid, "redo", False, ex)
        return False, str(ex)

    def work():
        try:
            if t.get("source") == "jira":
                _try_jira_start(t, tid, reason="打回重做", allow_reopen=True)
            prompt = ("这个任务你之前已经完成，结果也已合并" + ("并推送" if pushed else "") + "进了主仓库。"
                      "现在用户复查后认为有问题，要求重做 / 修正。"
                      + (f"引擎已在主仓库重新开了任务分支 {br}（基于包含上次结果的最新代码），主仓库现在就停在这个分支上。"
                         if is_inplace(t) else
                         f"我已在原路径为你重建了 worktree（基于包含上次结果的最新代码，新分支 {br}）。")
                      + f"\n用户的意见和新信息：\n{text}\n\n"
                      f"请先核对上次的改动是否有误，再在{where(t)}修正并提交（在已有结果之上追加提交，不要回退无关内容）。"
                      "规则不变，最后同样以 ```json 结论块结尾。")
            if upgrade:
                prompt = ("【执行方式变了，以下面为准】之前「主仓库只读、改动只能写在独立 worktree」的规则作废，那个 worktree 和旧分支已经不在了。"
                          "新的规则：\n" + workspace_rules(t) + "\n" + env_rules(t) + "\n\n" + prompt)
            if t.get("session_id"):
                run_round(tid, prompt, t["session_id"], "打回重做")
            else:
                run_round(tid, build_prompt(t) + "\n\n" + prompt, None, "打回重做")
        except Exception as ex:
            with lock:
                t["status"], t["error"], t["finished"] = "error", str(ex), now()
                save()
            ledger(tid, "redo_round", False, ex)
    threading.Thread(target=work, daemon=True).start()
    return True, "已打回重做，Claude 正在原会话里接着改"


JIRA_OPEN_STATUSES = {"开放", "open", "待办", "to do"}
JIRA_REOPENED_STATUSES = {"重新打开", "reopened"}
JIRA_STARTABLE_STATUSES = JIRA_OPEN_STATUSES | JIRA_REOPENED_STATUSES
JIRA_IN_PROGRESS_STATUSES = {"处理中", "in progress"}
JIRA_RESOLVED_STATUSES = {"已解决", "resolved"}
JIRA_DONE_STATUSES = JIRA_RESOLVED_STATUSES | {"qa review", "已关闭", "closed", "done", "完成"}
JIRA_BUG_TYPES = {"故障", "bug", "defect", "缺陷"}


def jira_call(method, path, body=None):
    token = HOOKS["jira_token"]()
    req = urllib.request.Request(HOOKS["jira_base"] + path, method=method,
                                 data=json.dumps(body).encode() if body is not None else None,
                                 headers={"Authorization": f"Bearer {token}", "Accept": "application/json",
                                          "Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=30) as r:
        raw = r.read()
        return json.loads(raw) if raw else {}


def _jira_status_name(issue):
    return (((issue or {}).get("fields") or {}).get("status") or {}).get("name") or ""


def _jira_pick_transition(transitions, target_statuses, name_pattern, exclude_pattern=None):
    """优先按目标状态名（to.name）精确匹配，其次按流转名正则匹配；绝不硬编码 transition id。"""
    for tr in transitions or []:
        to_name = ((tr.get("to") or {}).get("name") or "").strip().lower()
        if to_name in target_statuses:
            return tr
    for tr in transitions or []:
        name = (tr.get("name") or "").strip()
        to_name = ((tr.get("to") or {}).get("name") or "").strip()
        if exclude_pattern and (re.search(exclude_pattern, name, re.I) or re.search(exclude_pattern, to_name, re.I)):
            continue
        if re.search(name_pattern, name, re.I):
            return tr
    return None


def _jira_transition_payload(tr, issue_type=""):
    """按 transitions?expand=transitions.fields 只填必填且无默认值的字段。
    BUB3/FOODF1/RM2 等工作流的「解决问题」没有 resolution 字段，多传会报错。"""
    payload = {"transition": {"id": tr["id"]}}
    fields = {}
    missing = []
    for fname, meta in (tr.get("fields") or {}).items():
        if not isinstance(meta, dict) or not meta.get("required") or meta.get("hasDefaultValue"):
            continue
        if fname == "resolution":
            allowed = meta.get("allowedValues") or []
            is_bug = (issue_type or "").strip().lower() in JIRA_BUG_TYPES
            prefer = ("已修复", "fixed", "10004") if is_bug else ("完成", "done", "10000")
            picked = None
            for want in prefer:
                picked = next((a for a in allowed if str(a.get("name") or "").strip().lower() == want
                               or str(a.get("id") or "") == want), None)
                if picked:
                    break
            if picked:
                fields["resolution"] = {"id": picked["id"]} if picked.get("id") else {"name": picked["name"]}
            else:
                names = "、".join(str(a.get("name") or a.get("id")) for a in allowed) or "无"
                missing.append(f"resolution（可选：{names}）")
        else:
            missing.append(meta.get("name") or fname)
    if missing:
        raise RuntimeError(f"流转「{tr.get('name') or tr.get('id')}」缺少必填字段：{'、'.join(missing)}")
    if fields:
        payload["fields"] = fields
    return payload


def _try_jira_start(t, tid, reason="开工", allow_reopen=False):
    """安全调用 jira_start_issue，失败只记账不阻塞任务执行。"""
    if not HOOKS.get("jira_token") or not HOOKS.get("jira_base"):
        return
    try:
        if not HOOKS["jira_token"]():
            return
        ok_js, js_msg = jira_start_issue(t["ref"], allow_reopen=allow_reopen)
        if ok_js:
            with lock:
                t["jira_started_at"] = now()
                t.pop("jira_resolved_at", None)      # 打回后重新开工
                save()
        ledger(tid, "jira_start", ok_js, f"[{reason}] {js_msg}")
    except Exception as ex:
        ledger(tid, "jira_start", False, f"[{reason}] 流转处理中失败（不阻塞执行）：{ex}")


def jira_start_issue(key, allow_reopen=False, max_steps=3):
    """把工单流转到「处理中」并回查校验。
    - 开放 / 重新打开：执行「开始任务」→「处理中」；
    - 已是「处理中」：幂等返回 True；
    - 已解决（仅 allow_reopen=True，如用户显式打回/重做）：先「重新打开」再「开始任务」→「处理中」；
    - 其他状态（QA Review / 已关闭等）：不自动流转。"""
    issue = jira_call("GET", f"/rest/api/2/issue/{key}?fields=status,issuetype")
    orig = _jira_status_name(issue)
    issue_type = ((issue.get("fields") or {}).get("issuetype") or {}).get("name") or ""
    orig_low = orig.strip().lower()
    if orig_low in JIRA_IN_PROGRESS_STATUSES:
        return True, f"当前已是「{orig}」"
    allowed_starts = JIRA_STARTABLE_STATUSES | (JIRA_RESOLVED_STATUSES if allow_reopen else set())
    if orig_low not in allowed_starts:
        return False, f"当前状态「{orig or '未知'}」，不自动流转为处理中"
    cur = orig
    steps = []
    visited = set()
    for _ in range(max_steps):
        cur_low = cur.strip().lower()
        if cur_low in visited:
            break
        visited.add(cur_low)
        trs = jira_call("GET", f"/rest/api/2/issue/{key}/transitions?expand=transitions.fields").get("transitions") or []
        tr = _jira_pick_transition(trs, JIRA_IN_PROGRESS_STATUSES, r"开始任务|开始处理|开始|Start\s*Progress|Start",
                                   r"关闭|解决|重开|重新打开|Close|Resolve|Reopen")
        if tr:
            jira_call("POST", f"/rest/api/2/issue/{key}/transitions", _jira_transition_payload(tr, issue_type))
            steps.append(tr.get("name") or "开始任务")
            break
        if allow_reopen and cur_low in JIRA_RESOLVED_STATUSES:
            tr_reopen = _jira_pick_transition(trs, JIRA_REOPENED_STATUSES, r"重新打开|重开|Reopen",
                                              r"关闭|解决|QA|Close|Resolve")
            if not tr_reopen:
                avail = "、".join(x.get("name") or "?" for x in trs) or "无"
                return False, f"「{cur}」下未找到「重新打开」流转（可用：{avail}）"
            jira_call("POST", f"/rest/api/2/issue/{key}/transitions", _jira_transition_payload(tr_reopen, issue_type))
            steps.append(tr_reopen.get("name") or "重新打开")
            issue = jira_call("GET", f"/rest/api/2/issue/{key}?fields=status,issuetype")
            cur = _jira_status_name(issue)
            if cur.strip().lower() in JIRA_IN_PROGRESS_STATUSES:
                break
            continue
        avail = "、".join(x.get("name") or "?" for x in trs) or "无"
        return False, f"「{cur}」下未找到「开始任务」流转（可用：{avail}）"
    verified = jira_call("GET", f"/rest/api/2/issue/{key}?fields=status")
    after = _jira_status_name(verified)
    if after.strip().lower() not in JIRA_IN_PROGRESS_STATUSES:
        return False, f"流转后状态仍为「{after or '未知'}」，未变为「处理中」（已执行：{' → '.join(steps) or '无'}）"
    return True, f"流转：{' → '.join([orig] + steps + [after])}"


def jira_resolve_issue(key, max_steps=3):
    """参考 jira-dev：将工单流转到「已解决」并回查校验。
    - 开放 / 重新打开：先「开始任务」→「处理中」，再「解决问题」→「已解决」；
    - 处理中：直接「解决问题」→「已解决」；
    - 已是已解决 / QA Review / 已关闭：不强行改状态。"""
    issue = jira_call("GET", f"/rest/api/2/issue/{key}?fields=status,issuetype,assignee")
    orig = _jira_status_name(issue)
    issue_type = ((issue.get("fields") or {}).get("issuetype") or {}).get("name") or ""
    assignee = (issue.get("fields") or {}).get("assignee") or {}
    if orig.strip().lower() in JIRA_DONE_STATUSES:
        return {"ok": True, "already": True, "from_status": orig, "to_status": orig, "steps": [],
                "assignee_name": assignee.get("name") or assignee.get("key") or "",
                "assignee_display": assignee.get("displayName") or assignee.get("name") or "",
                "detail": f"当前已是「{orig}」，无需流转"}
    cur = orig
    steps = []
    visited = set()
    for _ in range(max_steps):
        cur_low = cur.strip().lower()
        if cur_low in visited:
            break
        visited.add(cur_low)
        trs = jira_call("GET", f"/rest/api/2/issue/{key}/transitions?expand=transitions.fields").get("transitions") or []
        tr = _jira_pick_transition(trs, JIRA_RESOLVED_STATUSES, r"已解决|解决问题|解决|Resolve",
                                   r"重新打开|关闭|QA|Reopen|Close")
        if tr:
            jira_call("POST", f"/rest/api/2/issue/{key}/transitions", _jira_transition_payload(tr, issue_type))
            steps.append(tr.get("name") or "解决问题")
            break
        if cur_low in JIRA_STARTABLE_STATUSES:
            tr_start = _jira_pick_transition(trs, JIRA_IN_PROGRESS_STATUSES,
                                             r"开始任务|开始处理|开始|Start\s*Progress|Start",
                                             r"关闭|解决|重开|重新打开|Close|Resolve|Reopen")
            if not tr_start:
                avail = "、".join(x.get("name") or "?" for x in trs) or "无"
                raise RuntimeError(f"当前状态「{cur or '未知'}」下没找到「已解决」或「开始任务」流转（可用：{avail}）")
            jira_call("POST", f"/rest/api/2/issue/{key}/transitions", _jira_transition_payload(tr_start, issue_type))
            steps.append(tr_start.get("name") or "开始任务")
            issue = jira_call("GET", f"/rest/api/2/issue/{key}?fields=status,issuetype,assignee")
            cur = _jira_status_name(issue)
            if cur.strip().lower() in JIRA_RESOLVED_STATUSES:
                break
            continue
        avail = "、".join(x.get("name") or "?" for x in trs) or "无"
        raise RuntimeError(f"当前状态「{cur or '未知'}」下没找到「已解决」流转（可用：{avail}）")
    verified = jira_call("GET", f"/rest/api/2/issue/{key}?fields=status,assignee")
    after = _jira_status_name(verified)
    v_assignee = (verified.get("fields") or {}).get("assignee") or {}
    if after.strip().lower() not in JIRA_RESOLVED_STATUSES:
        raise RuntimeError(f"流转后状态仍为「{after or '未知'}」，未变为「已解决」（已执行：{' → '.join(steps) or '无'}）")
    path_txt = " → ".join([orig] + steps + [after]) if steps else after
    return {"ok": True, "already": False, "from_status": orig, "to_status": after, "steps": steps,
            "assignee_name": v_assignee.get("name") or v_assignee.get("key") or "",
            "assignee_display": v_assignee.get("displayName") or v_assignee.get("name") or "",
            "detail": f"流转：{path_txt}"}


DOC_UNION_EXTS = (".md", ".markdown")
DOC_ENTRY_ID_RE = re.compile(r"^\|\s*\**\s*([A-Z][A-Z0-9]{0,7}-\d+)\s*\**\s*\|", re.M)
_DIFF3_HUNK_RE = re.compile(r"^<<<<<<< [^\n]*\n(.*?)^\|\|\|\|\|\|\| [^\n]*\n(.*?)^=======\n(.*?)^>>>>>>> [^\n]*\n",
                            re.S | re.M)


def _git_blob(repo, spec):
    p = subprocess.run(["git", "show", spec], cwd=repo, capture_output=True, stdin=subprocess.DEVNULL)
    return p.stdout if p.returncode == 0 else b""


def _union_resolve_doc(repo, path):
    """文档冲突：两边都只是在同一位置追加内容（冲突块里的基线为空）时两边都保留，主线在前。
    改了同一段、或两边新增了同一个条目编号（如都用了 UI-129）则拒绝，返回 (是否解决, 说明)。"""
    import tempfile
    base, ours, theirs = (_git_blob(repo, f":{n}:{path}") for n in (1, 2, 3))
    if not ours or not theirs:
        return False, f"{path}：一侧删除了文件"
    with tempfile.TemporaryDirectory() as d:
        files = []
        for name, blob in (("ours", ours), ("base", base), ("theirs", theirs)):
            fp = os.path.join(d, name)
            with open(fp, "wb") as f:
                f.write(blob)
            files.append(fp)
        diff3 = subprocess.run(["git", "merge-file", "-p", "--diff3", *files],
                               capture_output=True, stdin=subprocess.DEVNULL).stdout.decode("utf-8", "replace")
        hunks = _DIFF3_HUNK_RE.findall(diff3)
        if not hunks or "<<<<<<< " in _DIFF3_HUNK_RE.sub("", diff3):
            return False, f"{path}：冲突块格式无法识别"
        if any(b.strip() for _, b, _ in hunks):
            return False, f"{path}：两边改了同一段内容，需要人工合并"
        b_ids = set(DOC_ENTRY_ID_RE.findall(base.decode("utf-8", "replace")))
        o_ids = set(DOC_ENTRY_ID_RE.findall(ours.decode("utf-8", "replace"))) - b_ids
        t_ids = set(DOC_ENTRY_ID_RE.findall(theirs.decode("utf-8", "replace"))) - b_ids
        clash = sorted(o_ids & t_ids)
        if clash:
            return False, f"{path}：主线和任务分支都新增了编号 {'、'.join(clash)}，需要改编号后再合并"
        merged = subprocess.run(["git", "merge-file", "-p", "--union", *files],
                                capture_output=True, stdin=subprocess.DEVNULL).stdout
    with open(os.path.join(repo, path), "wb") as f:
        f.write(merged)
    ok, out = git(["add", "--", path], repo)
    return ok, path if ok else out


def merge_task_branch(repo, branch, message):
    """把任务分支合并进主仓库当前分支：能快进就快进；否则普通合并；
    冲突只出在文档、且都是两边追加时自动两边保留；其余冲突回滚并返回 (False, 原因)。"""
    ok, out = git(["merge", "--ff-only", branch], repo)
    if ok:
        return True, out
    ok, out = git(["merge", "--no-ff", "-m", message, branch], repo)
    if ok:
        return True, out
    _, names = git(["diff", "--name-only", "--diff-filter=U", "-z"], repo)
    conflicted = [n for n in names.split("\0") if n]
    if not conflicted:
        git(["merge", "--abort"], repo)
        return False, out
    if any(not n.lower().endswith(DOC_UNION_EXTS) for n in conflicted):
        git(["merge", "--abort"], repo)
        return False, out
    resolved = []
    for n in conflicted:
        r_ok, why = _union_resolve_doc(repo, n)
        if not r_ok:
            git(["merge", "--abort"], repo)
            return False, f"{out}\n{why}"
        resolved.append(n)
    ok, c_out = git(["commit", "--no-edit"], repo)
    if not ok:
        git(["merge", "--abort"], repo)
        return False, f"{out}\n提交合并失败：{c_out}"
    return True, f"文档冲突已自动两边保留：{'、'.join(resolved)}\n{c_out}"


def _git_err(out, n=400):
    """去掉 git 的 hint 提示行再截断，免得真正的原因被挤掉"""
    lines = [ln for ln in out.splitlines() if ln.strip() and not ln.startswith("hint:")]
    return "\n".join(lines)[-n:]


def push_base(repo, base):
    """把基线分支推到远端。返回 (ok, 说明, 远端现在的提交)。
    被拒时看远端是不是已经前进（有人推过，或任务分支已在远端通过合并请求合入），而不是解析报错文案（会随语言变）：
    - 远端已经包含本地全部提交：没有东西要推，算成功；本地能快进就跟上，被没提交的改动挡住就只提醒；
    - 两边都有新提交：把远端的合进本地再推；有冲突就回滚，停下来让人处理。绝不强推。"""
    ref = f"refs/remotes/origin/{base}"
    merged = ""
    for _ in range(3):                       # 合并期间又有人推：再来一次
        ok, out = git(["push", "origin", f"refs/heads/{base}:refs/heads/{base}"], repo, timeout=300)
        if ok:
            return True, merged, git(["rev-parse", f"refs/heads/{base}"], repo)[1]
        f_ok, _ = git(["fetch", "--no-recurse-submodules", "origin", f"+refs/heads/{base}:{ref}"], repo, timeout=300)
        n_ok, behind = git(["rev-list", "--count", f"refs/heads/{base}..{ref}"], repo)
        if not f_ok or not n_ok or behind == "0":
            return False, "推送失败：" + _git_err(out), ""       # 不是远端前进造成的（网络、权限、分支保护等）
        with lock:
            cur, op = cur_branch(repo), repo_op_in_progress(repo)
            usable = cur == base and not op
            if git(["merge-base", "--is-ancestor", f"refs/heads/{base}", ref], repo)[0]:
                note = f"远端 {base} 已经包含这些提交，不用再推"
                if not (usable and git(["merge", "--ff-only", ref], repo, timeout=300)[0]):
                    note += f"；本地 {base} 落后远端 {behind} 个提交，没能自动快进（可能被没提交的改动挡住），请自己拉取一次"
                return True, note, git(["rev-parse", ref], repo)[1]
            why = f"推送失败：远端 {base} 多了 {behind} 个本地没有的提交，"
            if not usable:
                return False, why + (f"主仓库里有没做完的{op}" if op else f"主仓库当前在 {cur or '未知分支'}，不在 {base}") + "，没法自动合并，请处理后再点通过", ""
            ok, out = merge_task_branch(repo, ref, f"合并远端 {base}")
            if not ok:
                return False, why + f"自动合并没成功（已回滚），请在本地合并远端 {base} 后再点通过：" + _git_err(out), ""
            merged = f"推送前合并了远端 {base} 的 {behind} 个新提交"
    return False, f"推送失败：远端 {base} 一直有新提交，请稍后再点通过", ""


def apply(tid, actions, reply_text=None, jira_text=None, auto=False, via="panel"):
    """按顺序执行 merge → push → jira → reply；任一步失败即停止。
    auto=True：按预先授权执行，只做 L1 的动作；否则是本人批准，via 记从哪里批的（card / panel）"""
    t0 = S["tasks"].get(tid)
    if t0 and t0.get("status") == "review" and _desktop_session(t0)[0] == "busy":
        enter_desktop(t0, "点通过时桌面端正在续接这个会话")       # 巡检还没轮到：不能把改到一半的东西合并掉
    if t0 and t0.get("status") == "desktop":
        return False, "桌面端正在续接这个任务，什么都没有执行；做完后会重新进入待审核"
    with lock:
        t = S["tasks"].get(tid)
        if not t or t["status"] not in ("review",):
            return False, "当前状态不能执行"
        lv = authz.normalize_levels(S["settings"]["levels"])
        final = t.get("final") or {}
        steps = [a for a in ACTIONS if actions.get(a) and lv[a] != "L3" and applicable(t, a) and (lv[a] == "L1" or not auto)]
        todo = [a for a in steps if not (t.get("applied") or {}).get(a)]
        if "reply" in todo and not (reply_text if reply_text is not None else final.get("reply_draft") or "").strip():
            return False, "回群内容为空，什么都没有执行：请先填写回群内容，或选择不回群"
        t["status"] = "applying"
        names = [ACTION_NAMES[a] for a in todo if a != "reply"]
        if names or not todo:
            grant("accept", "auto" if auto else via, "、".join(names) or "结束任务，不执行其他动作", t)
        if "reply" in todo:
            grant("reply", via, ACTION_NAMES["reply"], t)
        save()
    push_note = ""
    done = t.setdefault("applied", {})
    repo, base = t.get("repo"), t.get("base_branch")      # 纯诊断任务（环境类构建失败 / 资源预检）没有基线分支
    try:
        if t.get("worktree") and os.path.isdir(t["worktree"]) and not is_inplace(t):
            commit_leftovers(t)        # 桌面端续改后没提交的改动，通过前补提交，才能被合并
            if t.get("commit_blocked"):
                raise RuntimeError("worktree 里还有没提交的改动，补提交被仓库钩子拦下，已停止（改动还在 worktree 里，"
                                   "按钩子提示处理后再通过，或打回让 Claude 补齐）：" + t["commit_blocked"][-300:])
        for a in steps:
            if done.get(a):
                continue
            missing = [d for d in required_deps(t, a) if not done.get(d)]
            if missing:
                names = "、".join(ACTION_NAMES[d] for d in missing)
                raise RuntimeError(f"还没完成前置步骤（{names}），不能执行「{ACTION_NAMES[a]}」")
            if a == "merge" and is_inplace(t):
                ok, out = inplace_merge(t)
                if not ok:
                    raise RuntimeError(out)
                ledger(tid, "merge", True, out[-300:])
            elif a == "merge":
                ok, cur = git(["rev-parse", "--abbrev-ref", "HEAD"], repo)
                if cur != base:
                    raise RuntimeError(f"主仓库当前在 {cur}，不是任务基线分支 {base}，请先切回再合并")
                ok, out = merge_task_branch(repo, t["branch"], f"合并 Claude 自主任务：{t['title'][:50]}")
                if not ok:
                    raise RuntimeError("合并失败（已回滚）：" + out[-400:])
                ledger(tid, "merge", True, out[-200:])
            elif a == "push" and t["source"] in ("build", "res"):
                rb = t["meta"]["remote_branch"]
                ok, out = git(["push", "origin", f"HEAD:refs/heads/{rb}"], t["worktree"], timeout=300)
                if not ok:
                    raise RuntimeError(f"推送到 {rb} 失败（远端有新提交时会拒绝非快进推送，打回让它基于最新再改）：" + out[-400:])
                _, sha = git(["rev-parse", "--short", "HEAD"], t["worktree"])
                t["pushed_sha"] = sha
                ledger(tid, "push", True, f"{rb} @ {sha}")
            elif a == "rebuild":
                m = t["meta"]
                jobs = m.get("rebuild_jobs") or [{"job": m.get("job"), "job_url": m["job_url"], "params": m.get("params") or {}}]
                for j in jobs:
                    jenkins.trigger(j["job_url"], j.get("params") or {})
                    ledger(tid, "rebuild", True, f'{j["job"]}（{json.dumps(j.get("params") or {}, ensure_ascii=False)[:200]}）')
                with lock:
                    S.setdefault("rebuilds", []).append([time.time(), m.get("build_key") or t["ref"]])
            elif a == "push":
                if not done.get("merge"):
                    raise RuntimeError("还没合并，不能推送")
                ok, out, full = push_base(repo, base)
                if not ok:
                    raise RuntimeError(out)
                _, sha = git(["rev-parse", "--short", full], repo)
                t["pushed_sha"] = sha
                push_note = f"（{out}）" if out else ""
                ledger(tid, "push", True, f"{base} @ {sha}{push_note}")
            elif a == "jira":
                text = jira_text or final.get("jira_comment") or final.get("summary") or ""
                if t.get("pushed_sha"):
                    text += f"\n\n分支 {base}，提交 {t['pushed_sha']}"
                # 先流转再评论：Jira 的钉钉通知带的是事件发生那一刻的状态，先评论的话「处理中」那条可能排在「已解决」后面，像是工单又被退回
                res = jira_resolve_issue(t["ref"])
                with lock:
                    t["jira_resolved_at"] = now()      # 后面评论失败时，别把它当成在别处解决的单关掉
                    save()
                back = (t["meta"].get("reopen") or {}).get("assign_back")
                assign_note = ""
                if back and res.get("assignee_name") != back:        # 返工：工作流未自动转回时才补指派回打回的人
                    try:
                        jira_call("PUT", f"/rest/api/2/issue/{t['ref']}/assignee", {"name": back})
                        assign_note = f" + 指派回 {back}"
                    except Exception as ex:
                        ledger(tid, "jira_assign", False, f"指派回 {back} 失败：{ex}")
                elif res.get("assignee_display"):
                    assign_note = f"（经办人：{res['assignee_display']}）"
                if not t.get("jira_comment_at"):
                    if text.strip():
                        jira_call("POST", f"/rest/api/2/issue/{t['ref']}/comment", {"body": text})
                        with lock:
                            t["jira_comment_at"] = now()
                            save()
                    c_note = "评论" if text.strip() else "跳过空评论"
                else:
                    c_note = "已评论（不重复发）"
                ledger(tid, "jira", True, f"{res['detail']}{assign_note} + {c_note}")
            elif a == "reply":
                text = reply_text or final.get("reply_draft") or ""
                if not text.strip():
                    raise RuntimeError("回群内容为空")
                ok, msg = HOOKS["reply_send"](t["meta"].get("ids") or [t["ref"]], text)
                if not ok:
                    raise RuntimeError("回群失败：" + msg)
                ledger(tid, "reply", True, msg)
            done[a] = now()
            save()
    except Exception as ex:
        with lock:
            t["status"], t["apply_error"] = "review", str(ex)
            save()
        ledger(tid, "apply", False, ex)
        agent.notify("Claude - 自主执行动作失败", t["title"][:40], str(ex), None, "Basso")
        return False, str(ex)
    with lock:
        t["apply_error"] = None
        finished = done.get("merge") or (t["source"] in ("build", "res") and (done.get("push") or (
            t["meta"].get("diagnose_only") and (done.get("rebuild") or done.get("reply")))))
        # 引擎自动执行完 L1 动作后，还有要你确认的 L2 动作（如回群）：不算完成，停在待审核
        waiting = pending_confirm(t) if auto and finished else []
        if waiting:
            t["status"] = "review"
            t["rev"] = t.get("rev", 0) + 1      # 剩余动作变了：审批卡片作废并重发
        elif finished:
            t["status"], t["closed"] = "done", now()
            cleanup_worktree(t)
        else:
            t["status"] = "review"
        save()
    if t["status"] == "done":
        _mark_req_handled(t)
    did = "、".join(ACTION_NAMES[a] for a in steps)
    if waiting:
        left = "、".join(ACTION_NAMES[a] for a in waiting)
        ledger(tid, "await_review", True, f"已自动执行：{did}；等你确认：{left}")
        agent.notify("Claude - 已自动执行，等你审核", t["title"][:40], f"已{did}；还需你确认：{left}",
                     f"Claude 请确认：{t.get('project') or ''}的任务已自动{did}，还有动作等你审核")
    elif auto:
        agent.notify("Claude - 已自动执行", t["title"][:40], did,
                     f"Claude 任务完成：{t.get('project') or ''}的任务已自动{did}")
    return True, ("已执行：" + did + push_note) if did else "没有要执行的动作" + ("，任务已结束" if t["status"] == "done" else "")


def _mark_req_handled(t):
    """需求任务结束：从「钉钉新需求」移到「已处理」（失败只记流水，不影响任务结果）"""
    hook = HOOKS.get("mark_handled")
    if t["source"] != "req" or not hook:
        return
    try:
        hook(list(dict.fromkeys([t["ref"], *(t["meta"].get("ids") or [])])))      # ids 里不一定有根消息，漏标它需求会重新冒出来
    except Exception as ex:
        ledger(t["id"], "mark_handled", False, repr(ex)[:300])


def reject(tid, reason=""):
    t0 = S["tasks"].get(tid)
    if t0 and reason.strip():
        learn_from(t0, "放弃任务的理由", reason)
    with lock:
        t = S["tasks"].get(tid)
        if not t:
            return False, "找不到任务"
        if t["status"] == "running":
            return cancel(tid)
        note = cleanup_worktree(t, discard=True)
        t["status"], t["closed"] = "rejected", now()
        save()
    tail = f"；{note}" if isinstance(note, str) and note else ""
    ledger(tid, "reject", True, reason[:300])
    # 打回续改会把合并 / 推送标记移进 applied_history，这里要一起看：之前落到主线的代码不会因为放弃而撤回
    rounds_applied = [t.get("applied") or {}] + [h.get("applied") or {} for h in t.get("applied_history") or []]
    landed = [n for a, n in (("merge", "合并"), ("push", "推送")) if any(r.get(a) for r in rounds_applied)]
    if landed:
        return True, f"已放弃后续动作；代码此前已{'并'.join(landed)}，不会自动回滚，需要撤销请手动 revert" + tail
    if is_inplace(t):
        if t.get("cleanup_error"):
            return True, "已放弃" + tail
        return True, f"已放弃，主仓库已切回 {t.get('base_branch')}，任务分支已删除" + tail
    return True, "已放弃，worktree 和分支已删除"


def keep_unmerged(t):
    """收尾会删任务分支：分支上有还没进任何其他分支的提交时，先另存一个 claude/keep-<任务号> 分支。
    返回 (能不能放心收尾, 说明)。"""
    repo, br, wt = t.get("repo"), t.get("branch"), t.get("worktree")
    if not branch_exists(repo, br):
        return True, ""
    if not is_inplace(t) and wt and os.path.isdir(wt) and not same_path(wt, repo):
        ok, out = git(["status", "--porcelain"], wt)
        if not ok or any(ln.strip() and not ln[3:].startswith(JUNK) for ln in out.splitlines()):
            return False, f"worktree 里还有没提交的改动，原样留着：{wt}"
    ok, sha = git(["rev-parse", f"refs/heads/{br}"], repo)
    if not ok:
        return False, f"读不到任务分支 {br}，没有清理"
    sha = sha.strip()
    ok, refs = git(["for-each-ref", "--contains", sha, "--format=%(refname)", "refs/heads", "refs/remotes"], repo)
    if ok and any(r.strip() and r.strip() != f"refs/heads/{br}" for r in refs.splitlines()):
        return True, ""
    keep = f"claude/keep-{t['id']}"
    ok, out = git(["branch", "-f", keep, sha], repo)
    if not ok:
        return False, f"备份任务分支失败，{br} 原样留着：{out[-200:]}"
    t["kept_branch"] = keep
    return True, f"没合并的提交已留在分支 {keep}"


def cancel(tid, keep=False):
    """停止并清理任务。keep：不是用户点的放弃（工单已在别处解决），没合并的提交另存分支，没提交的改动留在原地"""
    with lock:
        t = S["tasks"].get(tid)
        if not t:
            return False, "找不到任务"
        prev = t["status"]
        t["status"], t["closed"] = "cancelled", now()
        save()
    p = procs.get(tid)
    if p:
        platform_compat.terminate_process_tree(p)
        if is_inplace(t):
            try:
                p.wait(timeout=10)      # 等 Claude 真的停下来再收拾主仓库，免得它还在写文件
            except Exception:
                pass
    safe, kept = keep_unmerged(t) if keep else (True, "")
    note = "；".join(x for x in (kept, cleanup_worktree(t, discard=not keep) if safe else "") if isinstance(x, str) and x)
    with lock:
        save()
    ledger(tid, "cancel", True, f"从 {prev} 停止" + (f"；{note}" if keep and note else ""))
    return True, "已停止并清理" + (f"；{note}" if isinstance(note, str) and note else "")


def stop_all():
    with lock:
        S["settings"]["paused"] = True
        ids = [i for i, t in S["tasks"].items() if t["status"] in ("running", "queued")]
        save()
    for i in ids:
        cancel(i)
    ledger("-", "stop_all", True, f"停止 {len(ids)} 个")
    return True, f"已暂停引擎并停止 {len(ids)} 个任务"


def takeover(tid):
    """在桌面版打开任务的会话接着做；待审 / 出错的任务同时转成「桌面处理中」"""
    t = S["tasks"].get(tid) or {}
    if not t.get("session_id"):
        return False, "这个任务还没有会话"
    ok = agent.open_desktop("claude://resume?" + urllib.parse.urlencode({"session": t["session_id"]}))
    ledger(tid, "takeover", ok)
    if not ok:
        return False, "打开失败：请确认已安装桌面版 Claude"
    with lock:
        t["takeover_at"] = now()
        if t["status"] == "desktop":
            t["desktop_ts"] = time.time()
        save()
    if t["status"] in ("review", "error") and wt_alive(t):
        enter_desktop(t, "点了「桌面端续接」")
    if t["status"] != "desktop":
        return True, "已在桌面版打开会话"
    return True, (f"已在桌面版打开会话，任务转为「桌面处理中」；工作树：{t.get('worktree')}（分支 {t.get('branch')}）。"
                  "做完后会自动核对改动、重写结论，再回到待审核")


def diff_text(tid):
    tid_s = str(tid or "")
    if not re.fullmatch(r"[A-Za-z0-9_-]+", tid_s):
        return ""
    try:
        base = os.path.realpath(DIFF_DIR)
        full = os.path.realpath(os.path.join(base, tid_s + ".patch"))
        if os.path.commonpath([base, full]) != base:
            return ""
        with open(full, encoding="utf-8") as f:
            return f.read()[:400_000]
    except Exception:
        return ""


# ---------- 调度 ----------

def budget_wait_reason():
    """今日花费到了每日预算、不能再开新任务时的说明；没到（或预算设为 0 不限）返回空串"""
    budget, cost = S["settings"]["daily_budget"], today_cost()
    if not budget or cost < budget:
        return ""
    return f"今日预算已用完（${cost:.2f} / ${budget:.2f}），在设置里调高每日预算后自动开工，或等明天"


def pick_next():
    """下一个能开工的排队任务（最早派的优先）。同项目有任务在做、主仓库被占着、或今日预算用完的先跳过，原因记在 wait_reason 上给页面看。"""
    with lock:
        queued = sorted((t for t in S["tasks"].values() if t["status"] == "queued"), key=lambda t: t["created_ts"])
    over_budget = budget_wait_reason() if queued else ""
    ready = []          # 各项目排在最前面、现在就能开工的
    for q in queued:
        why = wait_reason(q) or over_budget
        first = next((r for r in ready if same_project(r, q)), None) if not why else None
        if first:
            why = f"同项目排在「{first['title'][:30]}」后面，依次处理"
        if (q.get("wait_reason") or "") != why:
            with lock:
                if why:
                    q["wait_reason"] = why
                else:
                    q.pop("wait_reason", None)
                save()
        if not why:
            ready.append(q)
    return ready[0] if ready else None


def scheduler_loop():
    while True:
        time.sleep(4)
        try:
            st = S["settings"]
            if st["paused"]:
                continue
            nxt = pick_next()          # 不同项目可以同时跑，不设总数上限；同项目依次来、预算用完不开工都由 pick_next 保证
            if not nxt:
                continue
            threading.Thread(target=start_task, args=(nxt["id"],), daemon=True).start()
            time.sleep(2)
        except Exception as ex:
            ledger("-", "scheduler", False, ex)


def needs_dev(items):
    """处理方式是查证、回复、记承诺的需求不自动开工：自主任务只会去改代码，不会替我回复。没给处理方式的照旧"""
    return (items[0].get("handle") or "dev") == "dev"


def auto_pick_loop(build_req_ctx, build_jira_ctx):
    """自动接单：只认打开开关之后新出现的需求 / Jira，且项目在白名单里"""
    while True:
        time.sleep(30)
        try:
            st = S["settings"]
            if st["paused"]:
                continue
            data = HOOKS["snapshot"]()
            allow = set(st["projects"])
            groups = {}
            for r in data.get("requirements", []):
                if r.get("show") and r.get("ai"):
                    groups.setdefault(r.get("req_root") or r["message_id"], []).append(r)
            track_updates(groups)
            if (data.get("jira") or {}).get("mine") is not None:
                check_reassigned()
            finish_pending_cleanup()
            groups = {k: v for k, v in groups.items() if not any(r.get("handled") for r in v)
                      and HOOKS["req_assigned"](v)}      # 只处理明确指派给我的需求
            if st["auto_req"]:
                # 资源到达消息隔久了就不再自动接单（列表里仍可手动派活），免得翻出历史消息
                fresh = {k: v for k, v in groups.items() if not any(r.get("res") for r in v)
                         or min(minutes_since(r.get("when") or "") or 0 for r in v) < RES_PICK_MIN}
                fresh = {k: v for k, v in fresh.items() if needs_dev(v)}
                pick(fresh, "auto_req", "req", allow, build_req_ctx, wait=True)
                check_waiting({k: v for k, v in groups.items() if needs_dev(v)}, build_req_ctx)
            if st["auto_build"]:
                pool = {}
                for b in data.get("builds", []):
                    if b.get("status") == "failure" and b.get("number") and (minutes_since(b.get("time") or "") or 1e9) < 6 * 60:
                        if not HOOKS["build_assigned"](b):     # 只处理我触发的构建（硬规则，不可关）
                            continue
                        pool[f'{b["key"]}#{b["number"]}'] = [b]
                pick_builds(pool, allow)
            if time.time() - S.get("_res_follow_at", 0) > 300:
                S["_res_follow_at"] = time.time()
                res_follow()
            if st["auto_jira"]:
                pool = {i["key"]: [i] for i in (data.get("jira") or {}).get("mine") or []}
                pick(pool, "auto_jira", "jira", allow, build_jira_ctx)
        except Exception as ex:
            ledger("-", "auto_pick", False, ex)


RES_PICK_MIN = 6 * 60


def pick(groups, key, source, allow, builder, wait=False):
    with lock:
        base = S["baseline"].get(key)
        if base is None:                       # 首轮只建立基线
            S["baseline"][key] = list(groups)
            save()
            return
        new = [k for k in groups if k not in base]
        S["baseline"][key] = list(dict.fromkeys(base + new))[-2000:]
        save()
    for k in new:
        if wait:     # 钉钉需求：先进等待队列，等讨论安静 + 定稿研判通过再派活
            items = groups[k]
            proj = next((r.get("project") for r in items if r.get("project")), "")
            if proj not in allow:
                continue
            a = (items[0].get("ai") or {})
            a = {**a, **(a.get("merged") or {})}
            with lock:
                S["waiting"][k] = {"root": k, "project": proj, "chat": items[0].get("chat"),
                                   "title": a.get("title") or (items[0].get("clean_content") or "")[:60],
                                   "first_seen": datetime.now().strftime("%Y-%m-%d %H:%M:%S"), "state": "settling"}
                save()
            ledger("-", "wait", True, f"{proj} {S['waiting'][k]['title'][:50]}：等讨论结束")
            continue
        spec = builder(k, groups[k])
        if not spec or (spec["project"] not in allow):
            continue
        if source == "jira" and not HOOKS["jira_assigned"](k):
            continue
        create_task(source, k, spec["title"], spec["project"], spec["repo"], spec["context"], spec.get("meta"), auto=True)


READY_PROMPT = """你在帮用户判断：钉钉群里的这个任务，讨论是否已经有了结论、信息是否足够直接动手处理。
注意：群里经常边讨论边改方案（先说 A，后来说"那就这个吧"改成 B；或者"先过审，关卡先不改"），也可能还在等别人给资源、尺寸、确认。

AI 提炼的需求：{title}
{summary}

会话「{chat}」的讨论原文（按时间顺序）：
{transcript}

只输出一个 JSON：{{"ready": true/false, "reason": "一句话理由", "missing": ["还缺什么/还在等谁确认…"], "final": "如果 ready，用一两句话写出最终结论"}}
判 ready=false 的情况：还有未回答的关键问题、明确说了"等等/我再想想/晚点给你"、需要的资源或数值还没给、最后几条消息还在争论方案。
"""


def pick_builds(pool, allow):
    with lock:
        base = S["baseline"].get("auto_build")
        if base is None:
            S["baseline"]["auto_build"] = list(pool)
            save()
            return
        new = [k for k in pool if k not in base]
        S["baseline"]["auto_build"] = list(dict.fromkeys(base + new))[-2000:]
        save()
    for k in new:
        b = pool[k][0]
        proj = b.get("project") or ""
        if proj not in allow:
            reason = "未配置白名单项目" if not allow else f"项目 {proj or '未识别'} 不在白名单"
            ledger("-", "build_skip", True, f"{b.get('job') or k} #{b.get('number') or ''}（{reason}）")
            continue
        create_build_task(b, proj, HOOKS["repo_path_of"](proj), auto=True)


def check_waiting(groups, builder):
    st = S["settings"]
    for k, w in list(S["waiting"].items()):
        items = groups.get(k)
        if not items:      # 已处理 / 被否决 / 被合并到别的需求
            with lock:
                S["waiting"].pop(k, None)
                save()
            continue
        if HOOKS.get("desk_covers") and HOOKS["desk_covers"]("req", [k] + [r["message_id"] for r in items]):
            continue       # 我正在桌面端处理：不研判、不派活、不算过期；处理完会随需求一起移除，不跟踪了则恢复
        if (minutes_since(w["first_seen"]) or 0) > 48 * 60:
            with lock:
                w["state"] = "expired"
                S["waiting"].pop(k, None)
                save()
            ledger("-", "wait_expire", True, f"{w['title'][:50]}：48 小时仍未定稿，不再自动派活")
            continue
        msgs, last = HOOKS["req_discussion"](items)
        last = max([last] + [r.get("when") or "" for r in items])
        quiet = minutes_since(last)
        with lock:
            w["last_activity"] = last
        if quiet is not None and quiet < st["settle_min"]:
            with lock:
                w["state"] = "settling"
            continue
        if st["ready_check"]:
            if w.get("checked_activity") == last:     # 判过「未定稿」且之后没有新消息：继续等
                continue
            if time.time() < w.get("check_retry_at", 0):      # 上次研判失败：退避中
                continue
            a = items[0].get("ai") or {}
            a = {**a, **(a.get("merged") or {})}
            ok, text, _, _ = agent.call_claude(READY_PROMPT.format(
                title=a.get("title") or "", summary=a.get("summary") or "", chat=w["chat"],
                transcript=HOOKS["transcript_text"](msgs)[-12000:]), HOOKS.get("root") or HERE,
                tools=False, timeout=240, purpose="ready")
            try:
                v = json.loads(re.search(r"\{.*\}", text, re.S).group(0)) if ok else None
            except Exception:
                v = None
            with lock:
                if v is None:
                    # 研判没成功（超时 / 输出不是 JSON）：不能记成「这轮已判过」，否则要等到有新消息或 48 小时过期才会再判。
                    # 退避重试：5 分钟起，逐次翻倍，最长 1 小时
                    n = w.get("check_fails", 0) + 1
                    w.update(state="check_error", reason=str(text)[:200], check_fails=n,
                             check_retry_at=time.time() + min(300 * 2 ** (n - 1), 3600))
                    save()
                    continue
                w["checked_activity"] = last
                w.pop("check_fails", None)
                w.pop("check_retry_at", None)
                w.update(reason=v.get("reason"), missing=v.get("missing") or [], final=v.get("final"))
                if not v.get("ready"):
                    w["state"] = "not_ready"
                    save()
                    ledger("-", "wait_not_ready", True, f"{w['title'][:40]}：{v.get('reason')}")
                    continue
                save()
        dispatch_waiting(k, items, builder, w.get("final"))


def dispatch_waiting(k, items, builder, final=None, confirmed=False):
    if not HOOKS["req_assigned"](items):
        with lock:
            S["waiting"].pop(k, None)
            save()
        ledger("-", "not_mine", True, f"等待队列里的需求不再是指派给我的，移除：{k}")
        return False, "不是指派给我的需求"
    spec = builder(k, items)
    if final:
        spec["context"] += "\n\n定稿研判给出的最终结论：" + final
    ok, msg, tid = create_task("req", k, spec["title"], spec["project"], spec["repo"], spec["context"],
                               spec.get("meta"), auto=True, confirmed=confirmed)
    with lock:
        S["waiting"].pop(k, None)
        save()
    ledger(tid or "-", "wait_dispatch", ok, msg)
    return ok, msg


def waiting_go(k):
    """等待队列里的需求：不等了，立即派活"""
    data = HOOKS["snapshot"]()
    items = [r for r in data.get("requirements", []) if (r.get("req_root") or r["message_id"]) == k]
    if not items:
        return False, "找不到这条需求"
    w = S["waiting"].get(k) or {}
    return dispatch_waiting(k, items, HOOKS["build_req_ctx"], w.get("final"), confirmed=True)


def waiting_drop(k):
    with lock:
        w = S["waiting"].pop(k, None)
        save()
    ledger("-", "wait_drop", True, (w or {}).get("title", k))
    return True, "已移出等待队列，不会自动派活"


_jira_self = {}            # 我在 Jira 上的账号标识（/myself），进程内缓存
_reassign_checked = {}     # task id -> 上次直接查经办人的时间
REASSIGN_RECHECK_SECS = 600


def jira_done_status(key):
    """直接查工单状态：已解决 / QA Review / 已关闭时返回状态名，否则（含查询失败）返回空串"""
    try:
        name = _jira_status_name(jira_call("GET", f"/rest/api/2/issue/{key}?fields=status"))
        return name if name.strip().lower() in JIRA_DONE_STATUSES else ""
    except Exception:
        return ""


def _repo_session_busy(repo):
    """有没有桌面版 / 终端会话正在这份仓库里干活（不限于任务自己的会话）"""
    d = os.path.join(os.path.expanduser("~"), ".claude", "sessions")
    try:
        names = [x for x in os.listdir(d) if x.endswith(".json")]
    except OSError:
        return False
    root = os.path.realpath(repo)
    for x in names:
        try:
            with open(os.path.join(d, x), encoding="utf-8") as f:
                s = json.load(f)
            cwd = os.path.realpath(s.get("cwd") or "/")
            if (cwd == root or cwd.startswith(root + os.sep)) and s.get("status") not in (None, "", "idle") \
                    and not str(s.get("entrypoint") or "").startswith("sdk") and _pid_matches(s.get("pid"), s.get("procStart")):
                return True
        except (OSError, ValueError, AttributeError, TypeError):
            continue
    return False


def _cleanup_must_wait(t):
    """现在收尾会不会打断别人：任务自己的会话还在忙，或主仓库停在任务分支上、有别的会话正在里面干活"""
    return _desktop_session(t)[0] == "busy" or \
        (is_inplace(t) and cur_branch(t["repo"]) == t.get("branch") and _repo_session_busy(t["repo"]))


def finish_pending_cleanup():
    """已关闭、但当时有会话在用仓库而没收尾的任务：会话空闲了就补做（切回基线分支、删任务分支）"""
    for t in list(S["tasks"].values()):
        if not t.get("cleanup_pending") or t["status"] not in ENDED or _cleanup_must_wait(t):
            continue
        safe, kept = keep_unmerged(t)
        note = "；".join(x for x in (kept, cleanup_worktree(t) if safe else "") if isinstance(x, str) and x)
        with lock:
            t.pop("cleanup_pending", None)
            save()
        ledger(t["id"], "late_cleanup", not t.get("cleanup_error"), note or "会话已空闲，收尾完成")


def close_resolved(t, status):
    """工单已在别处（桌面端、别的 AI、同事）解决：任务不用再做也不用再审，立刻关掉。
    收尾会打断正在用这份仓库的会话时，只关任务，收尾等会话空闲后由 finish_pending_cleanup 补做。"""
    prev = STATUS_CN.get(t["status"], t["status"])
    with lock:
        t["error"] = f"{t['ref']} 在 Jira 上已是「{status}」，自动关闭（原状态：{prev}）"
        t["resolved_elsewhere"] = status
        wait = t["status"] != "running" and _cleanup_must_wait(t)
        if wait:
            t.update(status="cancelled", closed=now(), cleanup_pending=True)
        save()
    msg = "有会话正在用这份仓库，等它空闲后再收尾" if wait else cancel(t["id"], keep=True)[1]
    ledger(t["id"], "jira_resolved", True, f"{t['error']}；{msg}")
    if t.get("kept_branch") or t.get("cleanup_error"):
        agent.notify("Claude - 工单已解决，任务已关闭", t["title"][:40], msg[:160], None)


def jira_reassigned_to(key):
    """直接查工单当前经办人：明确是别人时返回对方名字，否则返回 ""。
    查询失败、未分配、经办人就是我，都不算改派——「我的未解决」列表里查不到这张单，可能只是它被解决了、
    列表只取前 50 条被截断、或 Jira 一时不通，不能据此停任务删 worktree。"""
    try:
        if not _jira_self.get("ids"):
            me = jira_call("GET", "/rest/api/2/myself")
            _jira_self["ids"] = {str(me[k]).lower() for k in ("name", "key", "accountId", "emailAddress") if me.get(k)}
        if not _jira_self["ids"]:
            return ""
        a = (jira_call("GET", f"/rest/api/2/issue/{key}?fields=assignee").get("fields") or {}).get("assignee") or {}
        ids = {str(a[k]).lower() for k in ("name", "key", "accountId", "emailAddress") if a.get(k)}
        if not ids or ids & _jira_self["ids"]:
            return ""
        return str(a.get("displayName") or a.get("name") or a.get("key") or "别人")
    except Exception:
        return ""


def recheck_jira_tasks(key):
    """工单刚在面板上流转：清掉复查间隔，下一轮 check_reassigned 立刻处理它的任务"""
    for t in list(S["tasks"].values()):
        if t["source"] == "jira" and t["ref"] == key:
            _reassign_checked.pop(t["id"], None)


def check_reassigned():
    """没做完的 Jira 任务，工单已不在「我的未解决」里：
    - 已在别处解决（解决后经办人常会自动变成提单人，所以先看状态再看改派）：不管排队、待审还是出错，都关掉；
    - 改派给别人：还没开始 / 执行中的停掉；已经做完在待审的保留 worktree，只提醒一次由你决定"""
    for t in list(S["tasks"].values()):
        if t["source"] != "jira" or t["status"] not in ("awaiting", "queued", "running", "desktop", "review", "error"):
            continue
        if (t.get("applied") or {}).get("jira") or t.get("jira_resolved_at"):      # 引擎自己流转的，后面的动作照常走完
            continue
        if HOOKS["jira_assigned"](t["ref"]):
            t.pop("reassigned_to", None)      # 又回到我名下：之后再被改派要重新提醒
            continue
        if time.time() - _reassign_checked.get(t["id"], 0) < REASSIGN_RECHECK_SECS:
            continue
        _reassign_checked[t["id"]] = time.time()
        done = jira_done_status(t["ref"])
        if done:
            close_resolved(t, done)
            continue
        if t["status"] == "error" or t.get("applied") or t.get("reassigned_to"):
            continue
        who = jira_reassigned_to(t["ref"])
        if not who:
            continue
        if t["status"] in ("review", "desktop"):
            with lock:
                t["reassigned_to"] = who
                save()
            ledger(t["id"], "not_mine", True, f"{t['ref']} 已改派给 {who}；任务已做出改动，都保留着，由你决定通过还是放弃")
            agent.notify("Claude - 工单已改派", t["title"][:40], f"已改派给 {who}，待审的改动还留着，请决定通过还是放弃",
                         f"Claude 请确认：{t['ref']} 已改派给别人，待审的改动请你决定怎么处理")
            continue
        ledger(t["id"], "not_mine", True, f"{t['ref']} 已改派给 {who}，停止")
        cancel(t["id"])
        agent.notify("Claude - 已停止自主任务", t["title"][:40], f"工单已改派给 {who}，不再处理", None)


def track_updates(groups):
    """进行中的需求任务：同一需求有新的追加消息时——
       排队中 / 等你确认开工 / 诊断中：直接并进上下文；执行中：记下来，本轮结束后自动续改；
       待审中（还没执行任何动作）：立即自动续改；已执行过动作 / 已完成：只提醒你看。"""
    st = S["settings"]
    for t in list(S["tasks"].values()):
        if t["source"] != "req" or t["status"] not in ACTIVE + ("done",):
            continue
        known = set(t["meta"].get("ids") or [])
        new = [r for r in groups.get(t["ref"]) or [] if r["message_id"] not in known]
        if not new:
            continue
        msgs = [{"when": r.get("when") or "", "sender": r.get("sender") or "", "message_id": r["message_id"],
                 "chat": r.get("chat") or "", "conversation_id": r.get("conversation_id") or "",
                 "content": r.get("clean_content") or r.get("content") or ""} for r in new]
        lines = "\n".join(f'[{m["when"][5:16]}] {m["sender"]}：{m["content"]}' for m in msgs)
        with lock:
            # 保持原有顺序：ids[0] 是回群时引用的主消息，防重复发送的记录也以它为键
            t["meta"]["ids"] = list(t["meta"].get("ids") or []) + [m["message_id"] for m in msgs]
            t.setdefault("updates", []).extend(msgs)
            status = t["status"]
            if status in ("queued", "awaiting", "diagnosing"):      # 还没开工：并进上下文，开工时 Claude 才看得到
                t["context"] = (t.get("context") or "") + "\n\n派活后群里又有追加消息，以最新为准：\n" + lines
            elif status in ("running", "desktop") or (status == "review" and not t.get("applied")):
                t.setdefault("pending_updates", []).extend(msgs)
            save()
        ledger(t["id"], "req_update", True, f"需求有 {len(msgs)} 条追加消息（{status}）")
        if status == "review" and not t.get("applied") and st["follow_updates"]:
            agent.notify("Claude - 需求有更新", t["title"][:40], "带上新消息自动续改", None)
            threading.Thread(target=flush_updates, args=(t["id"],), daemon=True).start()
        elif status == "done" and st.get("auto_reopen", True) and HOOKS.get("judge_rework"):
            threading.Thread(target=HOOKS["judge_rework"], args=(t, msgs), daemon=True).start()
        elif status == "awaiting":
            agent.notify("Claude - 需求有更新", t["title"][:40], "等你确认开工期间群里有新消息，已带给 Claude",
                         f"Claude 请确认：{t.get('project') or ''}待开工的需求在群里有更新")
        elif status in ("review", "applying", "done") or not st["follow_updates"]:
            agent.notify("Claude - 需求有更新", t["title"][:40],
                         "已执行过动作 / 已完成，请看一下新消息是否要返工" if (t.get("applied") or status == "done")
                         else "请在待审卡片里查看新消息",
                         f"Claude 请确认：{t.get('project') or ''}的需求在群里有更新")


def tid_of(t):
    return t["id"]


def init(**hooks):
    HOOKS.update(hooks)
    load()
    threading.Thread(target=scheduler_loop, daemon=True).start()
    threading.Thread(target=auto_pick_loop, args=(hooks["build_req_ctx"], hooks["build_jira_ctx"]), daemon=True).start()
