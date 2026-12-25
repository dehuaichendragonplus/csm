"""构建与出包：每个包的版本号

打包通知、Jenkins 构建参数里都没有版本号；ProjectSettings.asset 里是占位值（1.0.0），打包时才被 app_version.py 改写。
所以按「构建号 → Jenkins 记录的提交 → 那个提交里的 app_version.py」来取，拿到的就是打进包里的版本。
商店上传没有单独的版本信息：取上传之前最近一次成功的 Release 包（上传任务传的就是它的产物）。

查询要访问 Jenkins 和 git，放后台线程做；界面只读缓存，没查到就先不显示，下次刷新再补上。
"""
import json
import os
import queue
import re
import subprocess
import threading
import time
import urllib.error
import urllib.parse
from datetime import datetime, timedelta, timezone

import jenkins
import platform_compat

CACHE_FILE = os.path.join(platform_compat.default_data_dir(), "build_versions.json")
CACHE_MAX = 500
RETRY_SEC = 600             # 没查到（网络、提交还没拉到）多久后再试
GONE_RETRY_SEC = 24 * 3600  # Jenkins 上已经没有这次构建了
# 两份都有时以 Tools 为准：SmashBlast1 的 BuildTools 那份是移植工程时留下的旧脚本，打包不用它
VERSION_FILES = ("Tools/app_version.py", "BuildTools/app_version.py")
APPINFO_RE = re.compile(r"""^\s*(\w+)\s*=\s*AppInfo\(\s*['"](Android|iOS)['"]\s*,\s*['"]([\w.]+)['"]\s*,\s*['"]?(\d+)""", re.M)
VERSION_RE = re.compile(r"""^VERSION\s*=\s*['"]([\w.]+)['"]""", re.M)
CODE_RE = re.compile(r"""^VERSION_CODE\s*=\s*['"]?(\d+)""", re.M)
# 早期工程（换成 app_version.py 之前）把版本号直接写在打包代码里，只用来查历史版本
APP_BUILDER = "*/Assets/Scripts/Editor/AppBuilder.cs"
BUILDER_RE = re.compile(r'public static string version = "([\w.]+)";.*?public static string versionCode = "(\d+)";', re.S)
SHA_RE = re.compile(r"^[0-9a-f]{40}$")

lock = threading.Lock()
_cache = None
_next_try, _pending = {}, set()
_queue = queue.Queue()
_worker = None
_repo_of = lambda project: ""


def init(repo_of):
    global _repo_of
    _repo_of = repo_of


def parse_version(text, platform, job):
    """app_version.py 的内容 → {"version", "code"}。和脚本自己的规则一致：任务名带 debug 且脚本真的用了 Debug 那组才取它"""
    src = "\n".join(ln for ln in text.splitlines() if not ln.lstrip().startswith("#"))
    infos = {name: {"version": v, "code": c} for name, plat, v, c in APPINFO_RE.findall(src) if plat == platform}
    name = f"info_{platform}"
    if "debug" in job.lower() and re.search(rf"update_app_version\(\s*{name}_Debug\s*\)", src) and f"{name}_Debug" in infos:
        return infos[f"{name}_Debug"]
    if name in infos:
        return infos[name]
    v, c = VERSION_RE.search(src), CODE_RE.search(src)      # FindTM2：两个平台共用一组
    return {"version": v.group(1), "code": c.group(1) if c else ""} if v else None


def _git(args, repo, timeout=60):
    p = subprocess.run(["git", *args], cwd=repo, capture_output=True, timeout=timeout, stdin=subprocess.DEVNULL,
                       env={**os.environ, "GIT_TERMINAL_PROMPT": "0"})
    return p.returncode == 0, p.stdout.decode("utf-8", "replace")


def version_at(repo, sha, platform, job):
    """读某个提交里的版本号；提交本机还没有就只把它拉下来（不动分支、工作区和 FETCH_HEAD）"""
    if not repo or not os.path.isdir(repo) or not SHA_RE.match(sha or ""):
        return None
    if not _git(["cat-file", "-e", sha + "^{commit}"], repo)[0]:
        _git(["fetch", "--quiet", "--no-tags", "--no-recurse-submodules", "--no-write-fetch-head", "origin", sha], repo, 180)
    for f in VERSION_FILES:
        ok, text = _git(["show", f"{sha}:{f}"], repo)
        got = parse_version(text, platform, job) if ok else None
        if got:
            return got
    return None


def _history(repo, pathspecs):
    """改过这些文件的提交，每条 (提交时间, 提交, 文件)；所有分支都算（提审包常在单独分支上）"""
    ok, out = _git(["log", "--all", "--no-renames", "--diff-filter=AM", "--name-only", "--format=@%H %ct", "--", *pathspecs], repo)
    sha, ts = "", 0
    for ln in out.splitlines() if ok else []:
        if ln.startswith("@"):
            sha, ts = ln[1:].split()
        elif ln.strip():
            yield int(ts), sha, ln.strip()


def _fetch_live(project, platform, version, date):
    """商店只公开版本号：取商店更新之前，最近一次写着这个版本号的提交里的 code。
    不能取最大的 code：FindTM2 的初始提交里残留着别的工程的 1.0.4 / 5，它自己的 1.0.4 是 4"""
    repo = _repo_of(project)
    if not repo or not os.path.isdir(repo):
        return None
    until = datetime.strptime(date, "%Y-%m-%d").replace(tzinfo=timezone.utc) + timedelta(days=1) if date else None
    for specs in (VERSION_FILES[:1], VERSION_FILES[1:], (APP_BUILDER,)):
        for ts, sha, f in sorted(_history(repo, specs), reverse=True):
            if until and ts >= until.timestamp():
                continue
            ok, text = _git(["show", f"{sha}:{f}"], repo)
            if not ok:
                continue
            if f.endswith(".cs"):
                m = BUILDER_RE.search(text)
                got = {"version": m.group(1), "code": m.group(2)} if m else None
            else:
                got = parse_version(text, platform, "Release")
            if got and got["version"] == version and got["code"]:
                return {"code": got["code"]}
    return None


def _fetch_build(project, platform, job):
    info = jenkins.build_info(jenkins.job_url(job), job["number"])
    return version_at(_repo_of(project), info["sha"], platform, job["job"])


def _fetch_upload(project, platform, job, when):
    """上传之前最近一次成功的 Release 出包"""
    tree = "builds[number,result,timestamp,duration,actions[lastBuiltRevision[SHA1]]]{0,30}"
    builds = jenkins.call(f"{jenkins.job_url(job)}/api/json?tree={urllib.parse.quote(tree, safe='[],{}')}").get("builds") or []
    end = lambda b: datetime.fromtimestamp((b["timestamp"] + b["duration"]) / 1000).strftime("%Y-%m-%d %H:%M:%S")
    b = max((b for b in builds if b.get("result") == "SUCCESS" and end(b) <= when), key=lambda b: b["number"], default=None)
    if not b:
        return None
    sha = next((a["lastBuiltRevision"]["SHA1"] for a in b.get("actions") or [] if a and "lastBuiltRevision" in a), "")
    got = version_at(_repo_of(project), sha, platform, job["job"])
    return {**got, "from": f'{job["job"]} #{b["number"]}'} if got else None


def of_build(project, platform, job):
    """某次出包的版本号；还没查到返回 None（已排进后台）"""
    if not (platform and job.get("number") and job.get("path")):
        return None
    return _get(f'{job["path"]}#{job["number"]}', _fetch_build, project, platform, job)


def of_upload(project, platform, job, when):
    """某次商店上传的版本号。job 是对应的 Release 出包任务"""
    if not (platform and job and when):
        return None
    return _get(f'{job["path"]}@{when}', _fetch_upload, project, platform, job, when)


def code_of_live(project, platform, version, date):
    """线上版本对应的 build code；还没查到返回空串"""
    return (_get(f"live:{project}/{platform}/{version}@{date}", _fetch_live, project, platform, version, date) or {}).get("code", "")


def _load():
    global _cache
    if _cache is None:
        try:
            with open(CACHE_FILE, encoding="utf-8") as f:
                _cache = json.load(f)
        except (OSError, ValueError):
            _cache = {}
    return _cache


def _get(key, fn, *args):
    global _worker
    with lock:
        hit = _load().get(key)
        if hit:
            return hit
        if key in _pending or time.time() < _next_try.get(key, 0):
            return None
        _pending.add(key)
        if _worker is None:
            _worker = threading.Thread(target=_loop, daemon=True)
            _worker.start()
    _queue.put((key, fn, args))
    return None


def _loop():
    while True:
        _run(*_queue.get())


def _run(key, fn, args):
    got, wait = None, RETRY_SEC
    try:
        got = fn(*args)
    except urllib.error.HTTPError as ex:
        wait = GONE_RETRY_SEC if ex.code == 404 else RETRY_SEC
    except Exception:
        pass            # 没配 Jenkins 凭证、网络不通、git 超时：不显示版本号，过一会儿再试
    with lock:
        _pending.discard(key)
        if not got:
            _next_try[key] = time.time() + wait
            return
        _next_try.pop(key, None)
        cache = _load()
        cache[key] = got
        for k in list(cache)[:-CACHE_MAX]:
            del cache[k]
        tmp = CACHE_FILE + ".tmp"
        try:
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(cache, f, ensure_ascii=False)
            os.replace(tmp, CACHE_FILE)
        except OSError:
            pass
