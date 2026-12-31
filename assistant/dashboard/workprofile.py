"""工作画像：从本机仓库、我的近期提交、近期确认过的需求、我常参与的会话，汇总出「我在做什么」。

交给 AI 研判时作为依据，由 AI 判断一条消息是否落在我的职责范围内，而不是靠写死的关键词/@规则。
所有数据只在本机读取，结果缓存 CACHE_SEC 秒。
"""
import glob
import hashlib
import json
import os
import re
import shutil
import tempfile
import threading
import time
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta

import agent
import discovery
import identity
import jobtitle
import learning
import persona
import platform_compat
import repostat

DATA_DIR = platform_compat.default_data_dir()
PROFILE_FILE = os.path.join(DATA_DIR, "profile.json")
CACHE_SEC = 1800
DAYS = 14          # 「近期」窗口，只作补充
LONG_DAYS = 730    # 长期工作内容的统计窗口
HIST_DAYS = 180    # 确认过的需求、常发言会话的回看窗口
MAX_REPOS = 30
MAX_SUBJECTS = 6

MEMORY_CACHE = os.path.join(DATA_DIR, "memory_digest.json")
# AI 重新提炼职责的时机（提炼要花 token，不频繁做；本地统计每 30 分钟重算，不花 token）
REDISTILL_MIN_GAP = 3 * 86400     # 两次自动提炼至少间隔 3 天（出现新工作项目除外）
REDISTILL_MIN_CHANGES = 10        # 自上次提炼后新增/修改的记忆达到这么多条才值得重提炼
REDISTILL_MAX_AGE = 14 * 86400    # 超过两周且有任何变化，兜底重提炼一次
MEMORY_BUDGET = 22000  # 交给 AI 提炼的记忆原文上限（Windows 命令行长度有限）
MEMORY_PER_PROJECT = 2500
_SKIP_MEM_DIR = ("scratch", "private-tmp", "-tmp-", "spare")

PROMPT_VERSION = "6"  # 提炼提示词变化时改这里，让旧缓存失效
PROJECTS_FILE = os.path.join(DATA_DIR, "projects.json")

# 分工原则：按本人工种取（工种见 jobtitle），固定写进画像，优先于 AI 从记忆里归纳的说法
WORK_PRINCIPLES = {
    "程序": [
        "主动接：我负责项目内的程序/工程/工具链/打包发版/技术排查，含未@我的群消息、机器人播报、玩家反馈",
        "不接：策划（数值、玩法关卡设计、活动排期配置）与美术（出图、动效、资源制作）的事，除非点名要我做程序配合",
    ],
    "策划": [
        "主动接：我负责项目内的玩法/数值/关卡设计、活动排期与配置表、需求答疑与验收，含未@我的群消息、玩家反馈",
        "不接：程序（写代码、打包发版、崩溃与技术排查）与美术（出图、动效、资源制作）的事，除非点名要我做策划配合",
    ],
    "美术": [
        "主动接：我负责项目内的出图、UI、动效、资源制作与效果验收，含未@我的群消息",
        "不接：程序（写代码、打包发版、技术排查）与策划（数值、玩法关卡设计、活动排期配置）的事，除非点名要我做美术配合",
    ],
    "QA": [
        "主动接：我负责项目内的测试、复现、回归验证与提单跟踪，含未@我的群消息、出包播报、玩家反馈",
        "不接：程序（写代码、修 bug、打包）、策划（数值、玩法、排期）与美术（出图、资源制作）的事，除非点名要我做测试配合",
    ],
    "运营": [
        "主动接：我负责项目内的运营活动、投放、商店与上架、玩家沟通，含未@我的群消息、玩家反馈",
        "不接：程序（写代码、打包、技术排查）、策划（数值、玩法设计）与美术（出图、资源制作）的事，除非点名要我做运营配合",
    ],
}
GENERIC_PRINCIPLES = [  # 工种未知：不替用户下结论
    "主动接：我负责项目内属于我工种的事，含未@我的群消息",
    "不接：其他工种负责的事，除非点名要我配合",
]


def principles_of(role):
    return WORK_PRINCIPLES.get(role) or GENERIC_PRINCIPLES

USER_FILE = os.path.join(DATA_DIR, "workprofile.json")  # 本人确认状态与手动补充说明

_lock = threading.Lock()
_cache = {"at": 0.0, "text": "", "data": None, "stale": False}


def _git(args, cwd, timeout=20):
    return repostat.git_text(args, cwd, timeout)


def _scope_cfg():
    try:
        with open(PROJECTS_FILE, encoding="utf-8") as f:
            c = json.load(f)
    except Exception:
        c = {}
    low = lambda xs: [str(x).lower() for x in xs or [] if str(x).strip()]
    return low(c.get("profile_include")), low(c.get("profile_exclude"))


def _path_key(path):
    """与 Claude Code 记忆目录名相同的路径编码：非字母数字一律换成 -"""
    return re.sub(r"[^A-Za-z0-9]", "-", path)


def work_roots():
    """工作目录根：候选扫描根中去掉用户主目录和「文稿」这类混放个人文件的目录"""
    home = os.path.expanduser("~")
    personal = {platform_compat.normalize_path(p) for p in (home, os.path.join(home, "Documents"))}
    return [r["path"] for r in discovery.candidate_roots() if platform_compat.normalize_path(r["path"]) not in personal]


def is_work(name, path_key, project_of=None):
    """是否工作项目：属于助手里登记的项目，或位于工作目录下；配置 profile_include / profile_exclude 可手动覆盖"""
    inc, exc = _scope_cfg()
    low = (name or "").lower() + " " + (path_key or "").lower()
    if any(x in low for x in exc):
        return False
    if any(x in low for x in inc):
        return True
    if project_of and (project_of(name or "") or project_of(path_key or "")):
        return True
    return any(path_key and path_key.lower().startswith(_path_key(r).lower() + "-") for r in work_roots())


_user_lock = threading.RLock()


def _read_user():
    """返回 (内容, 问题)。末尾多出内容的取前面完整的那段；整个读不出来才算有问题，不能当成「没确认过」悄悄停掉研判。"""
    try:
        with open(USER_FILE, encoding="utf-8") as f:
            s = f.read()
    except FileNotFoundError:
        return {}, ""
    except (OSError, ValueError) as ex:
        return {}, f"工作画像文件读不出来：{str(ex)[:80]}"
    try:
        d, _ = json.JSONDecoder().raw_decode(s.lstrip())
    except ValueError as ex:
        return {}, f"工作画像文件坏了，读不出来：{str(ex)[:80]}"
    return (d, "") if isinstance(d, dict) else ({}, "工作画像文件坏了，读不出来：内容不对")


def load_user():
    return _read_user()[0]


def user_problem():
    """画像文件有没有坏，好的返回空串"""
    return _read_user()[1]


def _update_user(**kw):
    """改几个字段写回去。读改写要一起锁住，临时文件各用各的：
    面板保存和后台重算共用过一个 .tmp，2026-12-30 写串后文件末尾多出半截，研判停了一天多。"""
    with _user_lock:
        d, bad = _read_user()
        if bad and os.path.exists(USER_FILE):
            shutil.copyfile(USER_FILE, USER_FILE + ".bad")  # 覆盖之前留一份，好找回内容
        d.update(kw)
        fd, tmp = tempfile.mkstemp(dir=os.path.dirname(USER_FILE), prefix="workprofile.", suffix=".tmp")
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                json.dump(d, f, ensure_ascii=False, indent=1)
            os.replace(tmp, USER_FILE)
        except BaseException:
            os.path.exists(tmp) and os.remove(tmp)
            raise
        return d


def save_user(**kw):
    d = _update_user(**kw)
    invalidate()
    return d


def confirmed():
    """首次引导是否完成：本人确认过工作画像"""
    return bool(load_user().get("confirmed_at"))


def _is_worktree(d):
    """附属 worktree 与主仓库共用提交历史，算进来会重复计数"""
    try:
        with open(os.path.join(d, ".git"), encoding="utf-8") as f:
            return "/worktrees/" in f.read(1000).replace("\\", "/")
    except OSError:
        return False   # .git 是目录：主仓库


def local_repos(extra=None):
    """本机工作目录下一层的 git 仓库 + 已配置的仓库（不盲扫全盘）"""
    seen, out = set(), []
    paths = list(extra or [])
    for r in discovery.candidate_roots():
        paths += sorted(glob.glob(os.path.join(r["path"], "*")))
    for d in paths:
        if not (os.path.isdir(d) and os.path.exists(os.path.join(d, ".git"))) or _is_worktree(d):
            continue
        n = platform_compat.normalize_path(d)
        if n not in seen:
            seen.add(n)
            out.append(d)
    return out[:200]


def repo_activity(path, authors, days=DAYS, long_days=LONG_DAYS):
    """仓库里我的长期投入（近 long_days 天的提交总数、起止日期、活跃月数、高频主题）+ 近 days 天的提交"""
    last_any = _git(["log", "-1", "--format=%cd", "--date=short"], path).strip()
    rows = set()
    if authors:  # 几个 --author 是「或」的关系，一次查完
        out = _git(["log", "--all", f"--since={long_days}.days", *[f"--author={a}" for a in authors], "--no-merges",
                    "--format=%H\t%cd\t%s", "--date=short"], path, timeout=60)
        rows = {tuple(l.split("\t", 2)) for l in out.splitlines() if l.count("\t") >= 2}
    mine = sorted(((d, s) for _, d, s in rows), reverse=True)
    cutoff = (datetime.now() - timedelta(days=days)).strftime("%Y-%m-%d")
    recent = [m for m in mine if m[0] >= cutoff]
    months = sorted({d[:7] for d, _ in mine})
    # 长期高频主题：conventional commit 的 scope / 前缀，帮助 AI 看出我长期负责的模块
    topics, kinds = Counter(), Counter()
    for _, subj in mine:
        k = re.match(r"\s*(\w{2,10})(?:\([^)]*\))?!?\s*[:：]", subj)
        if k:
            kinds[k.group(1).lower()] += 1
        m = re.match(r"\s*\w+\(([^)]{1,30})\)", subj)
        if m:
            topics[m.group(1)] += 1
    return {"total": len(mine), "first": mine[-1][0] if mine else "", "my_last": mine[0][0] if mine else "",
            "work_subjects": [s[:80] for _, s in mine[::max(1, len(mine) // 12)][:12]], "kinds": dict(kinds),
            "months": len(months), "topics": [t for t, _ in topics.most_common(6)],
            "long_subjects": [s[:70] for _, s in mine[::max(1, len(mine) // MAX_SUBJECTS)][:MAX_SUBJECTS]],
            "mine": len(recent), "subjects": [s[:80] for _, s in recent[:MAX_SUBJECTS]], "last_any": last_any}


def _events(path, days=DAYS):
    since = (datetime.now() - timedelta(days=days)).strftime("%Y-%m-%d")
    out = []
    try:
        with open(path, encoding="utf-8") as f:
            for line in f.readlines()[-20000:]:
                try:
                    e = json.loads(line)
                except ValueError:
                    continue
                if (e.get("create_time") or e.get("t") or "")[:10] >= since:
                    out.append(e)
    except OSError:
        pass
    return out


def claude_home():
    return os.environ.get("CLAUDE_CONFIG_DIR") or os.path.join(os.path.expanduser("~"), ".claude")


def _strip_frontmatter(t):
    if t.startswith("---"):
        end = t.find("\n---", 3)
        if end > 0:
            return t[end + 4:]
    return t


def collect_memories(project_of=None):
    """读本机 Claude Code 各项目的记忆（~/.claude/projects/*/memory）：
    每个项目取 MEMORY.md 索引（一行一条记忆），外加 type: user 的记忆原文。按最近更新排序。"""
    root = os.path.join(claude_home(), "projects")
    out = []
    for d in glob.glob(os.path.join(root, "*", "memory")):
        key = os.path.basename(os.path.dirname(d))
        if any(x in key.lower() for x in _SKIP_MEM_DIR):
            continue
        files = glob.glob(os.path.join(d, "*.md"))
        if not files or not is_work(key, key, project_of):
            continue  # 个人项目不进画像
        mtimes = {f: os.path.getmtime(f) for f in files}
        idx_path = os.path.join(d, "MEMORY.md")
        try:
            with open(idx_path, encoding="utf-8", errors="replace") as f:
                index = f.read()
        except OSError:
            index = "\n".join(f"- {os.path.basename(f)[:-3]}" for f in sorted(files, key=mtimes.get, reverse=True))
        users = []
        for f in files:
            try:
                with open(f, encoding="utf-8", errors="replace") as fh:
                    t = fh.read(4000)
            except OSError:
                continue
            if "type: user" in t[:400]:
                users.append(_strip_frontmatter(t).strip()[:600])
        name = key.strip("-").split("-")[-1] or key
        proj = (project_of(key) if project_of else "") or ""
        out.append({"key": key, "name": proj or name, "project": proj, "files": len(files),
                    "last": datetime.fromtimestamp(max(mtimes.values())).strftime("%Y-%m-%d"),
                    "recent30": sum(1 for v in mtimes.values() if time.time() - v < 30 * 86400),
                    "index": index.strip(), "user": users, "_mt": max(mtimes.values()),
                    "_mtimes": sorted(mtimes.values())})
    out.sort(key=lambda m: m["_mt"], reverse=True)
    return out


def _fingerprint(mems, extra=""):
    h = hashlib.sha1((PROMPT_VERSION + extra).encode())
    for m in mems:
        h.update(f'{m["key"]}|{m["files"]}|{m["_mt"]:.0f}'.encode())
    return h.hexdigest()


def memory_source(mems):
    """拼成交给 AI 的记忆原文，按最近更新优先、总量受限"""
    parts, used = [], 0
    for m in mems:
        head = f'## {m["name"]}（目录 {m["key"]}，{m["files"]} 条记忆，近 30 天更新 {m["recent30"]} 条，最近 {m["last"]}）'
        body = m["index"][:MEMORY_PER_PROJECT]
        if m["user"]:
            body = "[关于我]\n" + "\n".join(m["user"]) + "\n" + body
        chunk = head + "\n" + body
        if used + len(chunk) > MEMORY_BUDGET:
            parts.append(head + "\n（篇幅所限省略）")
            continue
        parts.append(chunk)
        used += len(chunk)
    return "\n\n".join(parts)


def job_text(prof):
    """钉钉职位 / 部门，如「系统策划（部门：策划）」"""
    title, dept = (prof or {}).get("title") or "", (prof or {}).get("dept_name") or ""
    return (title + (f"（部门：{dept}）" if dept else "")) if title else (f"部门：{dept}" if dept else "")


def distill_prompt(me, source, git_stats="", people="", role="", job="", notes=""):
    principles = "\n".join(f"- {p}" for p in principles_of(role))
    known = "\n".join(x for x in (f"- 钉钉通讯录登记：{job}" if job else "", f"- 工种类别：{role}" if role else "",
                                  *(f"- 本人补充（最高优先）：{l.strip()}" for l in notes.splitlines() if l.strip())) if x)
    return f"""根据「{me}」本机 Claude Code 在各工作项目的长期记忆索引和长期 Git 提交统计，提炼{me}的工作职责画像。
画像会附在每次钉钉消息研判的提示词里，用来判断消息该不该{me}处理，所以必须**精准、极简**：只写工作内容和工作性质，不写过程、经验、坑点、形容词和解释。

{me}的已知身份（工种以此为准，不得改成别的工种）：
{known or "- 未登记，按材料内容谨慎判断"}
注意：有 Git 提交、用 Claude 写过脚本或工具，不代表是程序。策划/美术/QA 也会提交配置表、关卡、资源和小工具，要看做的是什么内容；材料看不出工种时写「未确定」，不要默认写程序。

{me}的分工原则（以此为准，不得写出矛盾的说法）：
{principles}

严格按下面格式输出纯文本（不要标题、不要 markdown 粗体、不要前后说明），总长不超过 350 字：
工种：<一句话，先写岗位再写兼任的事，如「系统策划，兼活动配置」「Unity 客户端程序，兼打包发版」>
不做：<一句话>
主力：<项目>｜<负责的模块/方向，≤20 字>（每个项目一行）
参与：<项目>｜<≤20 字>（每个项目一行）
偶尔：<项目、项目…>（一行）
常规：<跨项目职责，顿号分隔，一行>
人物：<姓名>｜<角色：策划/美术/QA/程序/运营/机器人…>｜<主要项目>（每行一人，带「钉钉职位」的角色照职位写，不得改成别的工种；没有职位的只写材料能看出角色的，最多 10 人；没有材料就省略此行）

投入程度综合记忆数量与长期 Git 提交量判断；记忆少但提交多的项目不能放进「偶尔」；对项目的投入是长期的，近期没动不降级。只根据材料写，不编造。

{source}

## 长期 Git 提交统计（近 2 年）
{git_stats or "（无）"}

## 群聊人物（发送者｜常在的群｜消息数/判给我的/我回复的｜消息样例）
{people or "（暂无）"}"""


def _git_projects(git_stats):
    return sorted({l.split("：", 1)[0] for l in (git_stats or "").splitlines() if "：" in l})


def redistill_reason(cache, mems, git_projects, now=None, quality="", role=""):
    """判断是否值得让 AI 重新提炼职责；返回原因（空串表示沿用上次结果）"""
    now = now or time.time()
    if not cache.get("text"):
        return "首次生成"
    if cache.get("version") != PROMPT_VERSION:
        return "提炼规则升级"
    if role and role != cache.get("role", role):
        return f"工种更正为{role}"
    last = cache.get("at", 0)
    age = now - last
    new_mem = sorted({m["name"] for m in mems} - set(cache.get("mem_projects") or []))
    new_git = sorted(set(git_projects) - set(cache.get("git_projects") or []))
    if new_mem or new_git:
        return "出现新的工作项目：" + "、".join(dict.fromkeys(new_mem + new_git))
    changed = sum(1 for m in mems for t in m.get("_mtimes", []) if t > last)
    if quality and age >= 86400:  # 研判准确率下降：说明画像跟不上实际分工，冷却 1 天即可重提炼
        return quality
    if age < REDISTILL_MIN_GAP:
        return ""
    if changed >= REDISTILL_MIN_CHANGES:
        return f"记忆累计新增/更新 {changed} 条"
    if age >= REDISTILL_MAX_AGE and changed:
        return f"距上次提炼已超过 {REDISTILL_MAX_AGE // 86400} 天（期间记忆更新 {changed} 条）"
    return ""


def load_memory_cache():
    try:
        with open(MEMORY_CACHE, encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return {}


def memory_digest(me, project_of=None, force=False, git_stats="", people="", quality="", role="", job="", notes=""):
    """从 Claude 记忆提炼的长期职责摘要。只在合适的时机让 AI 重新提炼（见 redistill_reason），其余时候沿用缓存；
    失败时沿用上次结果，再不行退回记忆索引摘录"""
    mems = collect_memories(project_of)
    if not mems:
        return ""
    cache = load_memory_cache()
    gp = _git_projects(git_stats)
    reason = "手动重新生成" if force else redistill_reason(cache, mems, gp, quality=quality, role=role)
    if not reason:
        return cache["text"]
    fp = _fingerprint(mems)
    ok, text, _, _ = agent.call_claude(distill_prompt("、".join(me or []) or "我", memory_source(mems), git_stats, people,
                                                      role=role, job=job, notes=notes),
                                       DATA_DIR, tools=False, timeout=240, purpose="profile")
    text = (text or "").strip()
    if ok and text:
        try:
            tmp = MEMORY_CACHE + ".tmp"
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump({"fp": fp, "at": time.time(), "text": text, "version": PROMPT_VERSION, "reason": reason, "role": role,
                           "mem_projects": sorted({m["name"] for m in mems}), "git_projects": gp},
                          f, ensure_ascii=False)
            os.replace(tmp, MEMORY_CACHE)
        except OSError:
            pass
        return text
    if cache.get("text"):
        return cache["text"]  # 提炼失败沿用上次结果
    return "\n".join(f'{m["name"]}：{m["files"]} 条记忆，最近 {m["last"]}' for m in mems[:15])


def _refresh_persona(**kw):
    try:
        persona.refresh(**kw)
    except Exception as ex:   # 详细画像失败不影响研判用的精简画像
        print("[persona]", ex)


def build(me, project_of, my_projects, verdicts=None, events_file=None, extra_repos=None, corrections=None,
          force_memory=False):
    """返回 (画像文本, 结构化数据)"""
    prof = identity.load_profile(PROFILE_FILE)
    if prof.get("user_id") and (force_memory or not (prof.get("title") or prof.get("dept_name"))):
        prof = identity.refresh_job(PROFILE_FILE)
    notes = (load_user().get("notes") or "").strip()
    role, job = jobtitle.my_role(prof, notes), job_text(prof)
    if jobtitle.my_role(prof) not in ("", role):
        job = ""  # 本人补充里写明了别的工种，以本人为准，不再带上通讯录的职位
    authors = [a for a in dict.fromkeys([prof.get("git_email"), prof.get("git_name"), *(me or [])]) if a]
    repos = []
    dirs = [d for d in local_repos(extra_repos) if is_work(os.path.basename(d), _path_key(d), project_of)][:MAX_REPOS * 2]
    none = {"total": 0, "first": "", "months": 0, "topics": [], "long_subjects": [], "mine": 0, "my_last": "", "subjects": [], "last_any": ""}
    with ThreadPoolExecutor(4) as pool:  # 研判要等画像算完，几个仓库同时查
        acts = list(pool.map(lambda d: repo_activity(d, authors) if authors else dict(none), dirs))
    for d, act in zip(dirs, acts):
        repos.append({"path": d, "name": os.path.basename(d), "project": project_of(os.path.basename(d)) or "", **act})
    repos.sort(key=lambda r: (r["total"], r["months"], r["mine"], r["last_any"]), reverse=True)
    repos = repos[:MAX_REPOS]

    by_proj = Counter()
    done = []
    for v in (verdicts or {}).values():  # 研判结果本身就是长期累积的，不再按日期截断
        if v.get("is_req") and not v.get("merge_into") and v.get("title"):
            by_proj[v.get("project") or "?"] += 1
            done.append(f'{v.get("project") or "?"}：{v["title"]}')

    chats = Counter()
    for e in _events(events_file, HIST_DAYS) if events_file else []:
        if e.get("sender") and e.get("sender") in (me or []) and e.get("chat"):
            chats[e["chat"]] += 1

    git_stats = "\n".join(
        f'{r["name"]}：{r["total"]} 次，{r["first"][:7]}~{r["my_last"][:7]}，活跃 {r["months"]} 个月'
        + (f'；模块：{"、".join(r["topics"])}' if r.get("topics") else "")
        + (f'；例：{"；".join((r.get("long_subjects") or [])[:4])}' if r.get("long_subjects") else "")
        for r in repos if r.get("total"))
    deep = threading.Thread(target=_refresh_persona, daemon=True, kwargs=dict(
        events=_events(events_file, learning.LOOKBACK_DAYS) if events_file else [], me=list(me or []), repos=repos, reqs=done,
        role=role, job=job, notes=notes, force=force_memory, dws=bool(prof.get("user_id"))))
    deep.start()       # 与职责提炼同时跑，不多等一轮
    try:
        ls = learning.snapshot()
        rows = (ls.get("people") or [])[:15]
        titles = jobtitle.titles()
        if prof.get("user_id"):
            known = {r["name"] for r in rows}
            listed = [n for n, _, _ in map(_person, (load_memory_cache().get("text") or "").splitlines()) if n]
            titles = jobtitle.ensure_titles([(r["name"], r.get("odid") or "") for r in rows]
                                            + [(n, "") for n in listed if n not in known])
        mem = memory_digest(me, project_of, force=force_memory, git_stats=git_stats,
                            people=learning.people_source(rows, titles=titles), role=role, job=job, notes=notes,
                            quality=learning.quality_drop(ls.get("review")))
    except Exception as ex:
        mem = f"（读取 Claude 记忆失败：{ex}）"
    deep.join()
    data = {"memory": mem, "me": me, "role": role, "job": job, "inferred_profile": prof.get("inferred_profile") or "", "repos": repos,
            "recent_reqs": done[-15:], "req_by_project": by_proj.most_common(12), "my_chats": chats.most_common(10), "my_projects": list(my_projects or []),
            "corrections": list(corrections or [])[-20:]}
    return render(data), data


_PERSON_RE = re.compile(r"^\s*人物[：:]\s*([^|｜]+)[|｜]([^|｜]*)(.*)$")


def _person(line):
    """「人物：姓名｜角色｜项目」拆成 (姓名, 角色, 其余)；不是人物行返回空姓名"""
    m = _PERSON_RE.match(line)
    return (m.group(1).strip(), m.group(2).strip(), m.group(3)) if m else ("", "", "")


def fix_people_roles(lines, titles):
    """人物角色以钉钉职位为准，覆盖 AI 猜的角色"""
    out = []
    for l in lines:
        name, _, rest = _person(l)
        out.append(f"人物：{name}｜{titles[name]}{rest}" if titles.get(name) else l)
    return out


def render(d):
    """研判用的精简画像：原则 + 本人补充 + 提炼出的职责 + 量化投入 + 纠正记录。细节只在提炼阶段使用。"""
    lines = [f"分工原则：{p}" for p in principles_of(d.get("role"))]
    notes = (load_user().get("notes") or "").strip()
    if notes:
        lines.append("本人补充（最高优先）：" + "；".join(l.strip() for l in notes.splitlines() if l.strip()))
    titles = jobtitle.titles()
    mem = [l.strip() for l in (d.get("memory") or "").splitlines() if l.strip()]
    lines += persona.prompt_lines(fix_people_roles(mem, titles), titles)
    if (d.get("job") or d.get("role")) and not any(re.match(r"工种[：:]", l) for l in lines):
        lines.append(f'工种：{d.get("job") or d["role"]}')  # 没有 Claude 记忆可提炼时，至少写明工种
    agg = {}
    for r in d["repos"]:  # 同一项目的多个仓库合并统计
        if r.get("total"):
            k = r["project"] or r["name"]
            t, m = agg.get(k, (0, 0))
            agg[k] = (t + r["total"], max(m, r["months"]))
    if agg:
        lines.append(f"近{LONG_DAYS // 365}年提交：" + "、".join(
            f"{k} {t}次/{m}月" for k, (t, m) in sorted(agg.items(), key=lambda kv: -kv[1][0])[:10]))
    idle = [r["project"] or r["name"] for r in d["repos"] if not r.get("total")]
    if idle:
        lines.append("本机有仓库但无我提交：" + "、".join(dict.fromkeys(idle[:12])))
    if d.get("req_by_project"):
        lines.append("已确认需求数：" + "、".join(f"{p} {n}" for p, n in d["req_by_project"][:8]))
    pl = learning.people_line(learning.snapshot().get("people") or [])
    if pl:
        lines.append(pl)
    # 手动纠正与隐式反馈不再整表列出，研判时按相似度逐条附「相似先例」，省 token 且更贴题
    return "\n".join(lines)


def get(me, project_of, my_projects, verdicts=None, events_file=None, extra_repos=None, corrections=None, force=False):
    with _lock:
        if not force and _cache["text"] and not _cache["stale"] and time.time() - _cache["at"] < CACHE_SEC:
            return _cache["text"]
    text, data = build(me, project_of, my_projects, verdicts, events_file, extra_repos, corrections, force_memory=force)
    now = time.time()
    with _lock:
        _cache.update(at=now, text=text, data=data, stale=False)
    try:  # 落盘，重启后面板仍能展示上次生成的画像
        _update_user(last_text=text, last_at=now)
    except OSError:
        pass
    return text


def invalidate():
    """标记需要重算（下次取画像时本地重算，不清掉已展示的内容）"""
    with _lock:
        _cache["stale"] = True


def snapshot():
    with _lock:
        if _cache["text"]:
            return {"at": _cache["at"], "text": _cache["text"], "data": _cache["data"]}
    u = load_user()
    return {"at": u.get("last_at") or 0, "text": u.get("last_text") or "", "data": None}
