"""工作画像：从本机仓库、我的近期提交、近期确认过的需求、我常参与的会话，汇总出「我在做什么」。

交给 AI 研判时作为依据，由 AI 判断一条消息是否落在我的职责范围内，而不是靠写死的关键词/@规则。
所有数据只在本机读取，结果缓存 CACHE_SEC 秒。
"""
import glob
import json
import os
import subprocess
import threading
import time
from collections import Counter
from datetime import datetime, timedelta

import discovery
import identity
import platform_compat

DATA_DIR = platform_compat.default_data_dir()
PROFILE_FILE = os.path.join(DATA_DIR, "profile.json")
CACHE_SEC = 1800
DAYS = 14
MAX_REPOS = 30
MAX_SUBJECTS = 6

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


def repo_activity(path, authors, days=DAYS):
    """仓库里我近 days 天的提交：(次数, 最近日期, 提交说明若干)，以及仓库整体最近提交日期"""
    since = f"{days}.days"
    last_any = _git(["log", "-1", "--format=%cd", "--date=short"], path).strip()
    mine = []
    for a in authors:
        out = _git(["log", "--all", f"--since={since}", f"--author={a}", "--no-merges", "--format=%cd\t%s",
                    "--date=short", "-n", "200"], path)
        mine += [l for l in out.splitlines() if "\t" in l]
    mine = sorted(set(mine), reverse=True)
    return {"mine": len(mine), "my_last": mine[0].split("\t")[0] if mine else "",
            "subjects": [l.split("\t", 1)[1][:80] for l in mine[:MAX_SUBJECTS]], "last_any": last_any}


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


def build(me, project_of, my_projects, verdicts=None, events_file=None, extra_repos=None, corrections=None):
    """返回 (画像文本, 结构化数据)"""
    prof = identity.load_profile(PROFILE_FILE)
    authors = [a for a in dict.fromkeys([prof.get("git_email"), prof.get("git_name"), *(me or [])]) if a]
    repos = []
    for d in local_repos(extra_repos)[:MAX_REPOS * 2]:
        act = repo_activity(d, authors) if authors else {"mine": 0, "my_last": "", "subjects": [], "last_any": ""}
        repos.append({"path": d, "name": os.path.basename(d), "project": project_of(os.path.basename(d)) or "", **act})
    repos.sort(key=lambda r: (r["mine"], r["my_last"], r["last_any"]), reverse=True)
    repos = repos[:MAX_REPOS]

    since = (datetime.now() - timedelta(days=DAYS)).strftime("%m-%d")
    done = []
    for v in (verdicts or {}).values():
        if v.get("is_req") and not v.get("merge_into") and (v.get("at") or "") >= since and v.get("title"):
            done.append(f'{v.get("project") or "?"}：{v["title"]}')

    chats = Counter()
    for e in _events(events_file) if events_file else []:
        if e.get("sender") and e.get("sender") in (me or []) and e.get("chat"):
            chats[e["chat"]] += 1

    data = {"me": me, "inferred_profile": prof.get("inferred_profile") or "", "repos": repos,
            "recent_reqs": done[-15:], "my_chats": chats.most_common(10), "my_projects": list(my_projects or []),
            "corrections": list(corrections or [])[-20:]}
    return render(data), data


def render(d):
    lines = [f'- 我：{"、".join(d["me"] or []) or "（未知）"}' +
             (f'；自评/推断的工作类型：{d["inferred_profile"]}' if d.get("inferred_profile") else "")]
    if d.get("my_projects"):
        lines.append(f'- 助手里关注的项目：{"、".join(d["my_projects"])}（仅表示关注，不代表都由我负责）')
    active = [r for r in d["repos"] if r["mine"]]
    idle = [r for r in d["repos"] if not r["mine"]]
    if active:
        lines.append(f"- 我近 {DAYS} 天在本机仓库的提交（最能说明我在做什么）：")
        for r in active:
            subj = "；".join(r["subjects"])
            lines.append(f'  · {r["name"]}' + (f'（项目 {r["project"]}）' if r["project"] else "") +
                         f'：{r["mine"]} 次，最近 {r["my_last"]}。例：{subj}')
    if idle:
        lines.append("- 本机还有这些仓库，但我近期没有提交：" +
                     "、".join(f'{r["name"]}({r["last_any"] or "?"})' for r in idle[:20]))
    if not d["repos"]:
        lines.append("- 本机没有发现 git 仓库")
    if d.get("recent_reqs"):
        lines.append(f"- 我近 {DAYS} 天确认过的需求：" + "；".join(d["recent_reqs"]))
    if d.get("my_chats"):
        lines.append("- 我常发言的会话：" + "、".join(f"{c}({n})" for c, n in d["my_chats"]))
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
