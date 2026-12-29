"""待处理问题的通知与 AI Agent 接入（由 server.py 调用）

1. 通知：每 15 秒对比一次待处理集合，新出现的项弹 macOS 横幅 + 语音
   - 构建失败（同一任务同一构建号只报一次）
   - 待我处理的 Jira
   - 同步风险仓库（ahead / behind / 子模块漂移）
   - 钉钉需求：monitor_dws.py 已实时通知；只有它没在运行时由这里补发
   首轮只建立基线，不报历史项。
2. AI Agent：对一条待处理需求调用本机 `claude -p`，只读分析（禁用编辑/写入），
   结果存到 agent_runs.json，完成后弹横幅；可用 claude://resume 深链导入桌面版接着干。
"""
import json
import os
import re
import shlex
import subprocess
import urllib.parse
import threading
import time
import webbrowser
from datetime import datetime

import platform_compat

HERE = os.path.dirname(os.path.abspath(__file__))
DATA_DIR = platform_compat.default_data_dir()
os.makedirs(DATA_DIR, exist_ok=True)
RUNS_FILE = os.path.join(DATA_DIR, "agent_runs.json")
NOTIFY_LOG = os.path.join(DATA_DIR, "notify.log")

runs_lock = threading.Lock()
runs = {}  # message_id -> {status, started, finished, cwd, session_id, result, error, project}

READONLY_TOOLS = ["Read", "Grep", "Glob", "LS",
                  "Bash(git log:*)", "Bash(git show:*)", "Bash(git status:*)", "Bash(git diff:*)",
                  "Bash(ls:*)", "Bash(find:*)", "Bash(grep:*)", "Bash(rg:*)", "Bash(cat:*)", "Bash(head:*)"]
DENY_TOOLS = ["Edit", "Write", "MultiEdit", "NotebookEdit"]


def _esc(s):
    return (s or "").replace("\\", "\\\\").replace('"', '\\"')


def notify(title, subtitle, body, spoken=None, sound="Submarine"):
    body = body if len(body) <= 80 else body[:80] + "…"
    full_body = f"{subtitle} · {body}" if subtitle else body
    platform_compat.emit_notification(title, full_body, category="assistant", speak=bool(spoken))
    try:
        os.makedirs(os.path.dirname(os.path.abspath(NOTIFY_LOG)), exist_ok=True)
        with open(NOTIFY_LOG, "a", encoding="utf-8") as f:
            f.write(f"{datetime.now():%F %T}\t{title}\t{subtitle}\t{body}\n")
    except OSError:
        pass


# ---------- 通知 ----------

def pending_items(data, monitor_alive):
    """当前待处理项：key -> (标题, 副标题, 正文, 语音)"""
    items = {}
    if False:  # 钉钉需求改由 refine.py 在 AI 研判后通知
        for r in data.get("requirements", []):
            if r.get("is_req") and not r.get("handled"):
                items["req:" + r["message_id"]] = (
                    "Claude - 钉钉项目需求", f'{r.get("chat")} · {r.get("sender") or ""}',
                    (r.get("clean_content") or r.get("content") or "").replace("\n", " "),
                    f'Claude 请确认：{r.get("chat")} 有新需求')
    for g in data.get("build_groups", []):
        for j in g.get("jobs", []):
            if j.get("recent_failure"):
                items[f'build:{j.get("key")}#{j.get("number")}'] = (
                    "Claude - 构建失败", f'{g.get("project") or ""} · {j.get("job")} #{j.get("number")}',
                    f'触发人 {j.get("by") or "未知"}，{j.get("time") or ""}',
                    f'Claude 请确认：{j.get("job")} 构建失败')
    for i in (data.get("jira") or {}).get("mine") or []:
        items["jira:" + i["key"]] = (
            "Claude - 新的待我处理 Jira", f'{i["key"]} · {i.get("status") or ""}', i.get("summary") or "",
            f'Claude 请确认：有新的 Jira 工单 {i["key"]} 待你处理')
    for r in data.get("repos", []):
        if r.get("tier") == "p0":
            sig = f'{r.get("ahead", 0)}/{r.get("behind", 0)}/{r.get("submodule_drift", 0)}'
            items[f'repo:{r["name"]}:{sig}'] = (
                "Claude - 代码仓同步风险", f'{r["name"]} ({r.get("branch") or ""})',
                f'未推送 {r.get("ahead", 0)}，落后 {r.get("behind", 0)}，子模块漂移 {r.get("submodule_drift", 0)}',
                None)
    return items


def notify_loop(get_snapshot, monitor_alive, ready):
    """get_snapshot() 返回 data 的浅拷贝；ready() 为真后才建立基线（各数据源至少同步过一次）"""
    while not ready():
        time.sleep(5)
    seen = set(pending_items(get_snapshot(), monitor_alive()).keys())
    while True:
        time.sleep(15)
        try:
            cur = pending_items(get_snapshot(), monitor_alive())
            new = [k for k in cur if k not in seen]
            if len(new) > 3:  # 一次冒出很多（如 Jira 首次成功）时合并成一条
                notify("Claude - 新的待处理问题", f"{len(new)} 项", "；".join(cur[k][1] for k in new[:5]),
                       f"Claude 请确认：新增 {len(new)} 项待处理问题")
            else:
                for k in new:
                    notify(*cur[k])
            seen |= set(cur)
        except Exception as ex:
            with open(NOTIFY_LOG, "a", encoding="utf-8") as f:
                f.write(f"{datetime.now():%F %T}\tERROR\t{ex!r}\n")


# ---------- AI Agent ----------

def load_runs():
    global runs
    try:
        with open(RUNS_FILE, encoding="utf-8") as f:
            runs = json.load(f)
    except Exception:
        runs = {}
    for r in runs.values():  # 上次后台退出时还在跑的标为中断
        if r.get("status") == "running":
            r["status"], r["error"] = "error", "后台重启，分析被中断"


def save_runs():
    tmp = RUNS_FILE + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(runs, f, ensure_ascii=False, indent=2)
    os.replace(tmp, RUNS_FILE)


def snapshot_runs():
    with runs_lock:
        return json.loads(json.dumps(runs))


SECRET_ENV_KEYS = ("JIRA_API_TOKEN", "JIRA_PERSONAL_TOKEN", "JENKINS_TOKEN", "JENKINS_USER", "JENKINS_URL",
                   "MCP_JENKINS_API_TOKEN", "MCP_JENKINS_USER", "MCP_JENKINS_URL", "CSM_NOTIFY_URL")


def child_env():
    """去掉父进程（Claude 会话）变量与敏感凭证，避免子进程嵌套或密钥泄漏。
    这是完整的基底环境：传给 run_utf8(base_env=...) / build_utf8_env(base=...)，不要当叠加变量传。"""
    return {k: v for k, v in os.environ.items()
            if not (k.startswith("CLAUDE") or k in ("AI_AGENT", "__CFBundleIdentifier") or k in SECRET_ENV_KEYS)}


def friendly_error(msg):
    if any(k in (msg or "") for k in ("authenticate", "Not logged in", "login", "OAuth")):
        return "本机 claude CLI 未登录：在终端运行 `claude` 并按提示登录一次（桌面 App 的登录不共享给 CLI）。原始信息：" + msg
    return msg


def claude_status(timeout=15):
    """本机 claude CLI 安装与登录状态：{installed, loggedIn, email, orgName, error}"""
    claude_bin = platform_compat.find_executable("claude")
    if not claude_bin:
        return {"installed": False, "loggedIn": False, "error": "未检测到本机 claude CLI"}
    try:
        p = platform_compat.run_utf8([claude_bin, "auth", "status"], timeout=timeout, base_env=child_env())
        d = json.loads(p.stdout or "{}")
    except Exception as ex:
        return {"installed": True, "loggedIn": False, "error": str(ex)[:200]}
    return {"installed": True, "loggedIn": bool(d.get("loggedIn")), "email": d.get("email") or "",
            "orgName": d.get("orgName") or "", "error": ""}


LIGHT_MODEL = "sonnet"     # 辅助任务的出厂默认模型；自主完成需求（autorun）的出厂默认是 Opus
TASK_MODEL = "opus"

# AI 用途表：(key, 名称, 出厂模型；None = 跟随「其他 AI 用途默认」)。设置页「AI 模型」按它渲染；
# 用户在 settings.ai_models 里按 key 覆盖，留空 = 用出厂/默认。
AI_PURPOSES = [
    ("task", "自主执行需求（改代码）", TASK_MODEL),
    ("default", "其他 AI 用途默认", LIGHT_MODEL),
    ("analyze", "需求分析（只读）", None),
    ("ready", "需求定稿判断", None),
    ("reply", "草拟回复", None),
    ("promises", "承诺 / 待回复判定", None),
    ("refine", "需求精炼与合并", None),
    ("reopen", "QA 打回判定", None),
    ("rules", "项目规则学习", None),
    ("weekly", "周报生成", None),
    ("worktime", "月度工作时间分配分析", None),
    ("favorites", "收藏分析", None),
    ("profile", "工作画像提炼", None),
    ("discovery", "项目归类", None),
]
MODEL_HINTS = ["fable", "opus", "sonnet", "haiku"]


def configured_models():
    """用户在设置里配的 {purpose: model}；autorun 未就绪时为空。"""
    try:
        import autorun                       # 延迟导入：autorun 反过来依赖本模块
        st = autorun.S.get("settings") or {}
        m = {k: str(v).strip() for k, v in (st.get("ai_models") or {}).items() if str(v or "").strip()}
        if not m.get("task") and str(st.get("model") or "").strip():     # 兼容旧的单一 model 设置
            m["task"] = str(st["model"]).strip()
        return m
    except Exception:
        return {}


def model_for(purpose=None):
    """某个用途实际使用的模型：专项设置 > 「其他用途默认」设置 > 出厂值"""
    cfg = configured_models()
    if purpose and cfg.get(purpose):
        return cfg[purpose]
    if purpose == "task":
        return TASK_MODEL
    return cfg.get("default") or LIGHT_MODEL


# 轻量启动：不加载 MCP、插件和用户 / 项目设置。这些内容每次要占几万 token、多等好几秒，而纯文本判定完全用不上
LEAN_ARGS = ["--strict-mcp-config", "--setting-sources", ""]
# 只有这两类失败值得按常规方式重试：CLI 太旧不认参数、登录信息写在用户设置里。限流 / 超时等重试也没用，只会多花钱
LEAN_RETRY_RE = re.compile(r"unknown option|setting.?source|未登录|API key", re.I)
_lean_off = False          # 本机确认过轻量启动不可用，之后不再每次先失败一遍


def call_claude(prompt, cwd, tools=True, timeout=900, model=None, purpose=None, lean=None, effort=None, claude_bin=None):
    """返回 (ok, text, session_id, cost)；模型优先级：显式 model > 设置里该 purpose 的模型 > 默认模型。
    lean：轻量启动，默认跟随「不用工具」；要读项目设置 / CLAUDE.md 的深度分析不能用。
    effort：推理强度，只给界面上等着结果的简单任务传 "low" """
    global _lean_off
    model = model or model_for(purpose)
    claude_bin = claude_bin or platform_compat.find_executable("claude")
    if not claude_bin:
        return False, "未检测到本机 claude CLI", None, None
    cmd = [claude_bin, "-p", prompt, "--output-format", "json"] + (["--model", model] if model else [])
    cmd += ["--allowedTools", *READONLY_TOOLS, "--disallowedTools", *DENY_TOOLS] if tools else ["--tools", ""]
    if (not tools if lean is None else lean) and not _lean_off:
        res = _run_claude(cmd + LEAN_ARGS + (["--effort", effort] if effort else []), cwd, timeout)
        if res[0] or not LEAN_RETRY_RE.search(str(res[1])):
            return res
        full = _run_claude(cmd, cwd, timeout)
        _lean_off = full[0]
        return full
    return _run_claude(cmd, cwd, timeout)


def _run_claude(cmd, cwd, timeout):
    try:
        p = platform_compat.run_utf8(cmd, timeout=timeout, cwd=cwd, base_env=child_env())
        out = json.loads(p.stdout)
    except subprocess.TimeoutExpired:
        return False, f"超时（{timeout // 60} 分钟）" if timeout >= 60 else f"超时（{timeout} 秒）", None, None
    except OSError as ex:
        return False, f"无法启动 claude CLI：{ex}", None, None
    except ValueError:
        return False, friendly_error((p.stderr or p.stdout or "无输出").strip()[-800:]), None, None
    if out.get("is_error"):
        return False, friendly_error(out.get("result") or ""), out.get("session_id"), None
    return True, out.get("result") or "", out.get("session_id"), out.get("total_cost_usd")


def build_prompt(lead, thread, project, cwd, me):
    ctx = "\n".join(f'- [{t.get("when", "")[5:16]}] {t.get("sender") or ""}：{t.get("clean_content") or t.get("content") or ""}'
                    for t in thread)
    return f"""你是{me or '我'}的助手。下面是钉钉里一条被判定为「待处理」的消息，请帮我分析，**只读，不要修改任何文件**。

会话：{lead.get('chat')}
项目：{project or '未识别'}
代码目录：{cwd}
判定理由：{lead.get('reason') or ''}

主消息（{lead.get('sender') or ''}，{lead.get('when') or ''}）：
{lead.get('clean_content') or lead.get('content') or ''}

同会话近期的其他待处理消息：
{ctx or '（无）'}

请用中文输出 Markdown，结构如下，简洁、可执行：
1. **结论**：这是不是需要我处理的事？一句话说清要做什么（或为什么不需要做）。
2. **需求要点**：拆成可执行的条目。
3. **代码定位**：在代码目录里实际搜索，列出可能要改的文件/类（带路径）；没有代码目录就跳过。
4. **方案与工作量**：实现思路、风险、预估工时。
5. **需要向对方确认的问题**。
6. **回复草稿**：一段可以直接回在钉钉里的话。
"""


def run_agent(mid, lead, thread, project, cwd, me, on_done=None):
    with runs_lock:
        if runs.get(mid, {}).get("status") == "running":
            return False
        runs[mid] = {"status": "running", "started": datetime.now().strftime("%m-%d %H:%M:%S"),
                     "cwd": cwd, "project": project, "chat": lead.get("chat")}
        save_runs()

    def work():
        ok, text, sid, cost = call_claude(build_prompt(lead, thread, project, cwd, me), cwd, purpose="analyze")
        rec = {"status": "done", "result": text, "session_id": sid, "cost": cost} if ok else \
            {"status": "error", "error": text, "session_id": sid}
        rec["finished"] = datetime.now().strftime("%m-%d %H:%M:%S")
        with runs_lock:
            runs[mid].update(rec)
            save_runs()
        if rec["status"] == "done":
            first = next((l.strip("#*- ").strip() for l in rec["result"].splitlines() if l.strip()), "")
            notify("Claude - AI 分析完成", f'{lead.get("chat")} · {project or ""}', first,
                   f'Claude 任务完成：{lead.get("chat")} 的需求分析好了')
        else:
            notify("Claude - AI 分析失败", lead.get("chat") or "", rec.get("error") or "", None, "Basso")
        if on_done:
            on_done()

    threading.Thread(target=work, daemon=True).start()
    return True


DESKTOP_PROMPT_MAX = 14000   # 桌面版深链 q 参数上限 14336 字符，留点余量


def open_desktop(url):
    """跨平台打开 claude:// 等深链（交给系统默认协议处理器）。"""
    try:
        if platform_compat.is_windows():
            os.startfile(url)
            return True
        if platform_compat.is_macos():
            return subprocess.run(["open", url], capture_output=True).returncode == 0
        return bool(webbrowser.open(url))
    except Exception:
        return False


def open_in_terminal(mid):
    """把这次深度分析的 CLI 会话导入桌面版 Claude 并打开（claude://resume），方便接着让 Claude 动手改"""
    with runs_lock:
        r = runs.get(mid) or {}
    if not r.get("session_id"):
        return False
    return open_desktop("claude://resume?" + urllib.parse.urlencode({"session": r["session_id"]}))


def build_handle_prompt(lead, thread, project, cwd, me):
    a = lead.get("ai") or {}
    if a.get("merged"):
        a = {**a, **a["merged"]}
    todo = "\n".join(f"- {t}" for t in (a.get("todo") or []))
    ctx = "\n".join(f'- [{t.get("when", "")[5:16]}] {t.get("sender") or ""}：{t.get("clean_content") or t.get("content") or ""}'
                    for t in thread)
    with runs_lock:
        analysis = (runs.get(lead.get("message_id")) or {}).get("result") or ""
    return f"""我是{me or '我'}。下面是钉钉群里提给我的任务，请在当前项目目录里协助分析或直接动手处理。
先简要说明你的理解和计划，涉及删除资源、推送、出包、发消息等不可逆操作前先问我。

会话：{lead.get('chat')}
项目：{project or '未识别'}
工作目录：{cwd}
提需求的人：{lead.get('sender') or ''}（{lead.get('when') or ''}）

AI 提炼：{a.get('title') or ''}
{a.get('summary') or ''}
{todo}

原消息：
{lead.get('clean_content') or lead.get('content') or ''}

同会话相关消息：
{ctx or '（无）'}
{chr(10) + '此前的只读分析结果：' + chr(10) + analysis if analysis else ''}
"""


def handle_in_terminal(lead, thread, project, cwd, me, tag=""):
    """在桌面版 Claude 的 Code 标签页新建会话草稿：预填需求上下文（含已有的深度分析结果）和项目目录，
    由用户确认后自己点发送。深链不支持自动发送。"""
    d = os.path.join(DATA_DIR, "handle_prompts")
    os.makedirs(d, exist_ok=True)
    pf = os.path.join(d, f"{abs(hash(lead.get('message_id'))) % 10**10}.md")
    prompt = build_handle_prompt(lead, thread, project, cwd, me)
    with open(pf, "w", encoding="utf-8") as f:
        f.write(prompt)
    if len(prompt) > DESKTOP_PROMPT_MAX:
        prompt = f"需求上下文太长，已写入文件：{pf}\n请先完整读取这个文件，再按里面的要求处理。"
    q = {"q": prompt + tag}
    if cwd and os.path.isdir(cwd):
        q["folder"] = cwd
    return open_desktop("claude://code/new?" + urllib.parse.urlencode(q, quote_via=urllib.parse.quote))



def handle_jira(issue, project, cwd, me, tag=""):
    """Jira 工单一键交给桌面版 Claude：新建会话草稿，预填工单链接与上下文、定位到项目目录，用户点发送开始。
    提示词里带工单链接，桌面版会按全局规则走 jira-dev 流程（拉单、分诊、修复、评论、流转）。"""
    prompt = f"""请处理这个 Jira 工单：{issue.get('url')}

我是{me or '我'}。请先拉取工单详情和附图，判断信息是否充分，
再在当前代码目录里定位并修复。先简要说明你的理解和计划；推送、出包、删除资源等不可逆操作前先问我。

工单：{issue.get('key')}  {issue.get('summary') or ''}
状态 / 优先级：{issue.get('status') or ''} / {issue.get('priority') or ''}
提单人：{issue.get('reporter') or ''}    更新：{issue.get('updated') or ''}
项目：{project or '未识别'}
代码目录：{cwd}
"""
    q = {"q": prompt[:DESKTOP_PROMPT_MAX] + tag}
    if cwd and os.path.isdir(cwd):
        q["folder"] = cwd
    return open_desktop("claude://code/new?" + urllib.parse.urlencode(q, quote_via=urllib.parse.quote))
