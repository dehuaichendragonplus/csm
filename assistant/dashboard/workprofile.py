"""工作画像：从本机仓库、我的近期提交、近期确认过的需求、我常参与的会话，汇总出「我在做什么」。

交给 AI 研判时作为依据，由 AI 判断一条消息是否落在我的职责范围内，而不是靠写死的关键词/@规则。
所有数据只在本机读取，结果缓存 CACHE_SEC 秒。
"""
import glob
import hashlib
import json
import os
import re
import subprocess
import threading
import time
from collections import Counter
from datetime import datetime, timedelta

import agent
import discovery
import identity
import platform_compat

DATA_DIR = platform_compat.default_data_dir()
PROFILE_FILE = os.path.join(DATA_DIR, "profile.json")
CACHE_SEC = 1800
DAYS = 14          # 「近期」窗口，只作补充
LONG_DAYS = 730    # 长期工作内容的统计窗口
HIST_DAYS = 180    # 确认过的需求、常发言会话的回看窗口
MAX_REPOS = 30
MAX_SUBJECTS = 6

MEMORY_CACHE = os.path.join(DATA_DIR, "memory_digest.json")
MEMORY_MAX_AGE = 24 * 3600
MEMORY_BUDGET = 22000  # 交给 AI 提炼的记忆原文上限（Windows 命令行长度有限）
MEMORY_PER_PROJECT = 2500
_SKIP_MEM_DIR = ("scratch", "private-tmp", "-tmp-", "spare")

PROMPT_VERSION = "3"  # 提炼提示词变化时改这里，让旧缓存失效
PROJECTS_FILE = os.path.join(DATA_DIR, "projects.json")

# 我的分工原则（用户明确给出的，固定写进画像，优先于 AI 从记忆里归纳的说法）
WORK_PRINCIPLES = [
    "项目内属于我负责的部分（程序/工程/工具链/打包发版/技术排查等），即使群里没 @我、是机器人播报或玩家反馈，也要主动接。",
    "策划负责的部分（数值、玩法与关卡设计、活动排期与配置决策）和美术负责的部分（出图、动效、美术资源制作）不需要我主动接，除非明确点名要我做程序侧的配合。",
    "只考虑工作项目，个人项目与工作无关。",
]

_lock = threading.Lock()
_cache = {"at": 0.0, "text": "", "data": None}


def _git(args, cwd, timeout=20):
    try:
        p = subprocess.run(["git", *args], cwd=cwd, capture_output=True, text=True, timeout=timeout,
                           env=dict(os.environ, GIT_TERMINAL_PROMPT="0"),
                           encoding="utf-8", errors="replace")
        return p.stdout if p.returncode == 0 else ""
    except Exception:
        return ""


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


def local_repos(extra=None):
    """本机工作目录下一层的 git 仓库 + 已配置的仓库（不盲扫全盘）"""
    seen, out = set(), []
    paths = list(extra or [])
    for r in discovery.candidate_roots():
        paths += sorted(glob.glob(os.path.join(r["path"], "*")))
    for d in paths:
        if not (os.path.isdir(d) and os.path.exists(os.path.join(d, ".git"))):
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
    for a in authors:
        out = _git(["log", "--all", f"--since={long_days}.days", f"--author={a}", "--no-merges",
                    "--format=%H\t%cd\t%s", "--date=short"], path, timeout=60)
        rows |= {tuple(l.split("\t", 2)) for l in out.splitlines() if l.count("\t") >= 2}
    mine = sorted(((d, s) for _, d, s in rows), reverse=True)
    cutoff = (datetime.now() - timedelta(days=days)).strftime("%Y-%m-%d")
    recent = [m for m in mine if m[0] >= cutoff]
    months = sorted({d[:7] for d, _ in mine})
    # 长期高频主题：conventional commit 的 scope / 前缀，帮助 AI 看出我长期负责的模块
    topics = Counter()
    for _, subj in mine:
        m = re.match(r"\s*\w+\(([^)]{1,30})\)", subj)
        if m:
            topics[m.group(1)] += 1
    return {"total": len(mine), "first": mine[-1][0] if mine else "", "my_last": mine[0][0] if mine else "",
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
                    "index": index.strip(), "user": users, "_mt": max(mtimes.values())})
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


def distill_prompt(me, source, git_stats=""):
    principles = "\n".join(f"- {p}" for p in WORK_PRINCIPLES)
    return f"""下面是「{me}」本机 Claude Code 在各个工作项目里积累的长期记忆索引（每行一条：标题 — 要点），以及每个项目记忆的数量和最近更新时间；后面附{me}在各仓库的长期 Git 提交统计。
请据此提炼出{me}的**工作职责画像**，供另一个 AI 判断钉钉群消息是不是该{me}处理。

{me}本人明确的分工原则（以此为准，画像里不要写出与之矛盾的说法，例如「只处理明确指派的」）：
{principles}

输出纯文本，不超过 1200 字，格式：
- 角色与工种：{me}主要做什么（程序/客户端/工具/出包发版/配表/美术接入…），不做什么
- 按项目列出：项目名｜{me}在该项目长期负责的方向和模块｜投入程度（综合记忆积累与长期 Git 提交量：长期主力/参与较多/偶尔；记忆少但提交多的项目不能判成「偶尔」）
  注意：{me}对一个项目的工作是长期持续的，记忆多但最近没更新的项目依然算{me}负责，不要因为近期没动就降级为「曾经」
- 跨项目的常规职责（如发版出包、去 SDK 提审、工具链、自动化测试…）

只根据下面的材料写，不要编造；只写工作项目。

{source}

## 长期 Git 提交统计（近 2 年）
{git_stats or "（无）"}"""


def memory_digest(me, project_of=None, force=False, git_stats=""):
    """从 Claude 记忆提炼的长期职责摘要；记忆有变化或超过一天才重新提炼，失败时退回记忆索引摘录"""
    mems = collect_memories(project_of)
    if not mems:
        return ""
    fp = _fingerprint(mems)  # Git 统计只影响提炼内容，不单独触发重算（每天也会刷新一次）
    try:
        with open(MEMORY_CACHE, encoding="utf-8") as f:
            cache = json.load(f)
    except Exception:
        cache = {}
    if not force and cache.get("fp") == fp and time.time() - cache.get("at", 0) < MEMORY_MAX_AGE and cache.get("text"):
        return cache["text"]
    ok, text, _, _ = agent.call_claude(distill_prompt("、".join(me or []) or "我", memory_source(mems), git_stats),
                                       DATA_DIR, tools=False, timeout=240, model="sonnet")
    text = (text or "").strip()
    if ok and text:
        try:
            tmp = MEMORY_CACHE + ".tmp"
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump({"fp": fp, "at": time.time(), "text": text}, f, ensure_ascii=False)
            os.replace(tmp, MEMORY_CACHE)
        except OSError:
            pass
        return text
    if cache.get("text"):
        return cache["text"]  # 提炼失败沿用上次结果
    return "\n".join(f'{m["name"]}：{m["files"]} 条记忆，最近 {m["last"]}' for m in mems[:15])


def build(me, project_of, my_projects, verdicts=None, events_file=None, extra_repos=None, corrections=None):
    """返回 (画像文本, 结构化数据)"""
    prof = identity.load_profile(PROFILE_FILE)
    authors = [a for a in dict.fromkeys([prof.get("git_email"), prof.get("git_name"), *(me or [])]) if a]
    repos = []
    for d in [d for d in local_repos(extra_repos) if is_work(os.path.basename(d), _path_key(d), project_of)][:MAX_REPOS * 2]:
        act = repo_activity(d, authors) if authors else {"total": 0, "first": "", "months": 0, "topics": [],
                                                          "long_subjects": [], "mine": 0, "my_last": "",
                                                          "subjects": [], "last_any": ""}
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

    git_stats = "\n".join(f'{r["name"]}：{r["total"]} 次，{r["first"][:7]}~{r["my_last"][:7]}，活跃 {r["months"]} 个月'
                          for r in repos if r.get("total"))
    try:
        mem = memory_digest(me, project_of, git_stats=git_stats)
    except Exception as ex:
        mem = f"（读取 Claude 记忆失败：{ex}）"
    data = {"memory": mem, "me": me, "inferred_profile": prof.get("inferred_profile") or "", "repos": repos,
            "recent_reqs": done[-15:], "req_by_project": by_proj.most_common(12), "my_chats": chats.most_common(10), "my_projects": list(my_projects or []),
            "corrections": list(corrections or [])[-20:]}
    return render(data), data


def render(d):
    lines = ["- 我的分工原则（本人明确给出，优先于下面归纳的内容）："] + [f"  · {p}" for p in WORK_PRINCIPLES]
    lines += [f'- 我：{"、".join(d["me"] or []) or "（未知）"}' +
             (f'；自评/推断的工作类型：{d["inferred_profile"]}' if d.get("inferred_profile") else "")]
    if d.get("memory"):
        lines.append("- 从我本机 Claude 记忆提炼的长期职责（反映我平时一直在做什么，和近期提交同等重要）：")
        lines += ["  " + l for l in d["memory"].splitlines() if l.strip()]
    if d.get("my_projects"):
        lines.append(f'- 助手里关注的项目：{"、".join(d["my_projects"])}（仅表示关注，不代表都由我负责）')
    active = [r for r in d["repos"] if r.get("total")]
    idle = [r for r in d["repos"] if not r.get("total")]
    if active:
        lines.append(f"- 我在本机仓库的长期投入（近 {LONG_DAYS // 365} 年，按投入量排序；长期投入多的项目即使最近没提交也仍是我的）：")
        for r in active:
            line = (f'  · {r["name"]}' + (f'（项目 {r["project"]}）' if r["project"] else "") +
                    f'：共 {r["total"]} 次提交，{r["first"][:7]} 至 {r["my_last"][:7]}，活跃 {r["months"]} 个月')
            if r.get("topics"):
                line += f'；常做模块：{"、".join(r["topics"])}'
            line += f'；近 {DAYS} 天 {r["mine"]} 次'
            subj = "；".join(r["subjects"][:3] or r.get("long_subjects", [])[:4])
            if subj:
                line += f"。例：{subj}"
            lines.append(line)
    if idle:
        lines.append(f"- 本机还有这些仓库，近 {LONG_DAYS // 365} 年没有我的提交：" +
                     "、".join(f'{r["name"]}({r["last_any"] or "?"})' for r in idle[:20]))
    if not d["repos"]:
        lines.append("- 本机没有发现 git 仓库")
    if d.get("req_by_project"):
        lines.append("- 助手累计确认为我的需求（按项目）：" + "、".join(f"{p}({n})" for p, n in d["req_by_project"]))
    if d.get("recent_reqs"):
        lines.append("- 其中最近几条：" + "；".join(d["recent_reqs"]))
    if d.get("my_chats"):
        lines.append(f"- 近 {HIST_DAYS} 天我常发言的会话：" + "、".join(f"{c}({n})" for c, n in d["my_chats"]))
    if d.get("corrections"):
        lines.append("- 我手动纠正过的研判（最能代表我的真实分工，遇到同类消息照此判断）：")
        lines += [f"  · {c}" for c in d["corrections"]]
    return "\n".join(lines)


def get(me, project_of, my_projects, verdicts=None, events_file=None, extra_repos=None, corrections=None, force=False):
    with _lock:
        if not force and _cache["text"] and time.time() - _cache["at"] < CACHE_SEC:
            return _cache["text"]
    text, data = build(me, project_of, my_projects, verdicts, events_file, extra_repos, corrections)
    with _lock:
        _cache.update(at=time.time(), text=text, data=data)
    return text


def invalidate():
    with _lock:
        _cache["at"] = 0.0


def snapshot():
    with _lock:
        return {"at": _cache["at"], "text": _cache["text"], "data": _cache["data"]}
