"""代码仓状态（分支、改动数、领先落后、最近提交、子模块漂移），看板每 2 分钟查一轮。

仓库在别的机器上、本机只是挂了共享盘时，在那台机器上本地查：经共享盘跑 git status 要扫完整个工程，
实测超过 60 秒，既占满共享盘，超时被杀还会留下空的 index.lock。
在 projects.json 里配 repo_hosts，例如 [{"path": "/Volumes/Work", "ssh": "mac-worker", "remote_path": "/Volumes/Work"}]。
连不上时只报错，不退回去走共享盘。
"""
from __future__ import annotations

import json
import os
import shlex
import subprocess
from datetime import datetime

import platform_compat

MARK = "@@csm:"
# --no-optional-locks：只读查询不去抢 index.lock，不和正在提交的人冲突
GIT = "git --no-optional-locks"
SCRIPT = f"""cd {{path}} || exit 66
echo "{MARK}branch"; {GIT} rev-parse --abbrev-ref HEAD || exit 67
echo "{MARK}dirty"; {GIT} status --porcelain --untracked-files=no || exit 67
echo "{MARK}track"; {GIT} rev-list --left-right --count '@{{{{u}}}}...HEAD' 2>/dev/null
echo "{MARK}last"; {GIT} log -1 --format=%ct%x1f%an%x1f%s
echo "{MARK}sub"; {GIT} submodule status 2>/dev/null
echo "{MARK}end"
"""


def host_of(path: str, hosts) -> tuple[str, str] | None:
    """仓库归哪台机器管：返回 (ssh 主机名, 那台机器上的路径)；在本机的返回 None。"""
    p = os.path.normpath(path)
    for h in hosts or []:
        if not isinstance(h, dict) or not h.get("path") or not h.get("ssh"):
            continue
        base = os.path.normpath(h["path"])
        if p == base or p.startswith(base + os.sep):
            remote = (h.get("remote_path") or base).rstrip("/")
            return h["ssh"], remote + p[len(base):].replace(os.sep, "/")
    return None


def _exec(cmd: list[str], timeout: int, cwd: str | None = None) -> str:
    p = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=timeout,
                       cwd=cwd, stdin=subprocess.DEVNULL, env=dict(os.environ, GIT_TERMINAL_PROMPT="0"))
    if p.returncode != 0:
        raise RuntimeError((p.stderr or "").strip()[-200:] or f"退出码 {p.returncode}")
    return p.stdout


def configured_hosts(path: str = "") -> list:
    """projects.json 里的 repo_hosts；没配或读不出来就当都在本机。"""
    try:
        with open(path or os.path.join(platform_compat.default_data_dir(), "projects.json"), encoding="utf-8") as f:
            return json.load(f).get("repo_hosts") or []
    except (OSError, ValueError, AttributeError):
        return []


def git_text(args: list[str], cwd: str, timeout: int = 20, hosts=None) -> str:
    """只读 git 查询的输出，失败返回空串。仓库在别的机器上就到那台机器上跑：
    2026-12-31 工作画像经共享盘逐个仓库跑 git log，一条要 30 秒以上，需求研判一直等着它；在算力机本地约 1 秒。"""
    at = host_of(cwd, configured_hosts() if hosts is None else hosts)
    try:
        if at:
            cmd = f"git --no-optional-locks -C {shlex.quote(at[1])} {shlex.join(args)}"
            return _exec(["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=8", at[0], cmd], timeout)
        return _exec(["git", *args], timeout, cwd)
    except (RuntimeError, OSError, ValueError, subprocess.SubprocessError):
        return ""


def _sections(out: str) -> dict[str, str]:
    res, key = {}, None
    for line in out.split("\n"):
        if line.startswith(MARK):
            key = line[len(MARK):].strip()
            res[key] = ""
        elif key:
            res[key] += line + "\n"
    if "end" not in res:
        raise RuntimeError("仓库状态没有返回完整")
    return res


def _remote(ssh: str, path: str) -> dict[str, str]:
    return _sections(_exec(["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=8", ssh, SCRIPT.format(path=shlex.quote(path))], 60))


def _local(path: str) -> dict[str, str]:
    base = GIT.split()

    def opt(*args):
        try:
            return _exec([*base, *args], 30, path)
        except RuntimeError:     # 没有上游分支、没有提交时 git 会报错，当作没有
            return ""
    return {"branch": _exec([*base, "rev-parse", "--abbrev-ref", "HEAD"], 20, path),
            "dirty": _exec([*base, "status", "--porcelain", "--untracked-files=no"], 60, path),
            "track": opt("rev-list", "--left-right", "--count", "@{u}...HEAD"),
            "last": opt("log", "-1", "--format=%ct%x1f%an%x1f%s"),
            "sub": opt("submodule", "status")}


def status(path: str, hosts=None) -> dict:
    """查一个仓库。查不到抛异常，由调用方决定怎么显示。"""
    at = host_of(path, hosts)
    s = _remote(*at) if at else _local(path)
    r = {"name": os.path.basename(path), "path": path, "branch": s["branch"].strip(),
         "dirty": len([x for x in s["dirty"].splitlines() if x.strip()])}
    ab = s.get("track", "").split()
    r["upstream"] = len(ab) >= 2
    r["behind"], r["ahead"] = (int(ab[0]), int(ab[1])) if r["upstream"] else (0, 0)
    parts = s.get("last", "").strip().split("\x1f")
    if len(parts) == 3:
        r["last_ts"] = int(parts[0])
        r["last_time"] = datetime.fromtimestamp(int(parts[0])).strftime("%m-%d %H:%M")
        r["last_author"], r["last_msg"] = parts[1], parts[2]
    # 子模块指针是否与工作区不一致（+ 号开头）
    r["submodule_drift"] = len([x for x in s.get("sub", "").splitlines() if x.startswith("+")])
    return r


def collect(paths: list[str], hosts=None, old: list[dict] | None = None) -> tuple[list[dict], list[str]]:
    """逐个查，一个失败不影响其他：失败的沿用上次结果，没有上次结果就不显示。返回 (结果, 错误说明)。"""
    prev = {r.get("path"): r for r in old or []}
    out, errs = [], []
    for d in paths:
        try:
            out.append(status(d, hosts))
        except (RuntimeError, OSError, ValueError, subprocess.SubprocessError) as ex:
            why = "超时" if isinstance(ex, subprocess.TimeoutExpired) else str(ex)
            errs.append(f"{os.path.basename(d)}：{why}")
            if d in prev:
                out.append(prev[d])
    return out, errs
