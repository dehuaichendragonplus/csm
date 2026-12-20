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
import learning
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
# AI 重新提炼职责的时机（提炼要花 token，不频繁做；本地统计每 30 分钟重算，不花 token）
REDISTILL_MIN_GAP = 3 * 86400     # 两次自动提炼至少间隔 3 天（出现新工作项目除外）
REDISTILL_MIN_CHANGES = 10        # 自上次提炼后新增/修改的记忆达到这么多条才值得重提炼
REDISTILL_MAX_AGE = 14 * 86400    # 超过两周且有任何变化，兜底重提炼一次
MEMORY_BUDGET = 22000  # 交给 AI 提炼的记忆原文上限（Windows 命令行长度有限）
MEMORY_PER_PROJECT = 2500
_SKIP_MEM_DIR = ("scratch", "private-tmp", "-tmp-", "spare")

PROMPT_VERSION = "5"  # 提炼提示词变化时改这里，让旧缓存失效
PROJECTS_FILE = os.path.join(DATA_DIR, "projects.json")

# 我的分工原则（用户明确给出的，固定写进画像，优先于 AI 从记忆里归纳的说法）
WORK_PRINCIPLES = [
    "主动接：我负责项目内的程序/工程/工具链/打包发版/技术排查，含未@我的群消息、机器人播报、玩家反馈",
    "不接：策划（数值、玩法关卡设计、活动排期配置）与美术（出图、动效、资源制作）的事，除非点名要我做程序配合",
]

USER_FILE = os.path.join(DATA_DIR, "workprofile.json")  # 本人确认状态与手动补充说明

_lock = threading.Lock()
_cache = {"at": 0.0, "text": "", "data": None, "stale": False}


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


def load_user():
    try:
        with open(USER_FILE, encoding="utf-8") as f:
            d = json.load(f)
        return d if isinstance(d, dict) else {}
    except Exception:
        return {}


def save_user(**kw):
    d = load_user()
    d.update(kw)
    tmp = USER_FILE + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(d, f, ensure_ascii=False, indent=1)
    os.replace(tmp, USER_FILE)
    invalidate()
    return d


def confirmed():
    """首次引导是否完成：本人确认过工作画像"""
    return bool(load_user().get("confirmed_at"))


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


def distill_prompt(me, source, git_stats="", people=""):
    principles = "\n".join(f"- {p}" for p in WORK_PRINCIPLES)
    return f"""根据「{me}」本机 Claude Code 在各工作项目的长期记忆索引和长期 Git 提交统计，提炼{me}的工作职责画像。
画像会附在每次钉钉消息研判的提示词里，用来判断消息该不该{me}处理，所以必须**精准、极简**：只写工作内容和工作性质，不写过程、经验、坑点、形容词和解释。

{me}的分工原则（以此为准，不得写出矛盾的说法）：
{principles}

严格按下面格式输出纯文本（不要标题、不要 markdown 粗体、不要前后说明），总长不超过 350 字：
工种：<一句话，如「Unity 客户端程序，兼打包发版与工具链」>
不做：<一句话>
主力：<项目>｜<负责的模块/方向，≤20 字>（每个项目一行）
参与：<项目>｜<≤20 字>（每个项目一行）
偶尔：<项目、项目…>（一行）
常规：<跨项目职责，顿号分隔，一行>
人物：<姓名>｜<角色：策划/美术/QA/程序/运营/机器人…>｜<主要项目>（每行一人，只写下面「群聊人物」材料能看出角色的，最多 10 人；没有材料就省略此行）

投入程度综合记忆数量与长期 Git 提交量判断；记忆少但提交多的项目不能放进「偶尔」；对项目的投入是长期的，近期没动不降级。只根据材料写，不编造。

{source}

## 长期 Git 提交统计（近 2 年）
{git_stats or "（无）"}

## 群聊人物（发送者｜常在的群｜消息数/判给我的/我回复的｜消息样例）
{people or "（暂无）"}"""


def _git_projects(git_stats):
    return sorted({l.split("：", 1)[0] for l in (git_stats or "").splitlines() if "：" in l})


def redistill_reason(cache, mems, git_projects, now=None, quality=""):
    """判断是否值得让 AI 重新提炼职责；返回原因（空串表示沿用上次结果）"""
    now = now or time.time()
    if not cache.get("text"):
        return "首次生成"
    if cache.get("version") != PROMPT_VERSION:
        return "提炼规则升级"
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


def memory_digest(me, project_of=None, force=False, git_stats="", people="", quality=""):
    """从 Claude 记忆提炼的长期职责摘要。只在合适的时机让 AI 重新提炼（见 redistill_reason），其余时候沿用缓存；
    失败时沿用上次结果，再不行退回记忆索引摘录"""
    mems = collect_memories(project_of)
    if not mems:
        return ""
    cache = load_memory_cache()
    gp = _git_projects(git_stats)
    reason = "手动重新生成" if force else redistill_reason(cache, mems, gp, quality=quality)
    if not reason:
        return cache["text"]
    fp = _fingerprint(mems)
    ok, text, _, _ = agent.call_claude(distill_prompt("、".join(me or []) or "我", memory_source(mems), git_stats, people),
                                       DATA_DIR, tools=False, timeout=240, purpose="profile")
    text = (text or "").strip()
    if ok and text:
        try:
            tmp = MEMORY_CACHE + ".tmp"
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump({"fp": fp, "at": time.time(), "text": text, "version": PROMPT_VERSION, "reason": reason,
                           "mem_projects": sorted({m["name"] for m in mems}), "git_projects": gp},
                          f, ensure_ascii=False)
            os.replace(tmp, MEMORY_CACHE)
        except OSError:
            pass
        return text
    if cache.get("text"):
        return cache["text"]  # 提炼失败沿用上次结果
    return "\n".join(f'{m["name"]}：{m["files"]} 条记忆，最近 {m["last"]}' for m in mems[:15])


def build(me, project_of, my_projects, verdicts=None, events_file=None, extra_repos=None, corrections=None,
          force_memory=False):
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

    git_stats = "\n".join(
        f'{r["name"]}：{r["total"]} 次，{r["first"][:7]}~{r["my_last"][:7]}，活跃 {r["months"]} 个月'
        + (f'；模块：{"、".join(r["topics"])}' if r.get("topics") else "")
        + (f'；例：{"；".join((r.get("long_subjects") or [])[:4])}' if r.get("long_subjects") else "")
        for r in repos if r.get("total"))
    try:
        ls = learning.snapshot()
        mem = memory_digest(me, project_of, force=force_memory, git_stats=git_stats,
                            people=learning.people_source(ls.get("people") or []),
                            quality=learning.quality_drop(ls.get("review")))
    except Exception as ex:
        mem = f"（读取 Claude 记忆失败：{ex}）"
    data = {"memory": mem, "me": me, "inferred_profile": prof.get("inferred_profile") or "", "repos": repos,
            "recent_reqs": done[-15:], "req_by_project": by_proj.most_common(12), "my_chats": chats.most_common(10), "my_projects": list(my_projects or []),
            "corrections": list(corrections or [])[-20:]}
    return render(data), data


def render(d):
    """研判用的精简画像：原则 + 本人补充 + 提炼出的职责 + 量化投入 + 纠正记录。细节只在提炼阶段使用。"""
    lines = [f"分工原则：{p}" for p in WORK_PRINCIPLES]
    notes = (load_user().get("notes") or "").strip()
    if notes:
        lines.append("本人补充（最高优先）：" + "；".join(l.strip() for l in notes.splitlines() if l.strip()))
    if d.get("memory"):
        lines += [l.strip() for l in d["memory"].splitlines() if l.strip()]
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
        d = load_user()
        d.update(last_text=text, last_at=now)
        tmp = USER_FILE + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(d, f, ensure_ascii=False, indent=1)
        os.replace(tmp, USER_FILE)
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
