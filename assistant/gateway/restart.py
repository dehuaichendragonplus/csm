"""/restart 的两件容易出错的事：让重启脚本活得比 App 久；如实判断到底换没换上新版。

- 脚本要退出并替换正在运行的 App。挂在 App 底下的进程可能跟着一起没（2026-12-29 退出旧 App 后无声中断，新版没换上），
  所以交给 launchd 单独跑一次，不设自动重跑。
- launchd 直接跑 /bin/bash 读不了外接盘上的脚本（Operation not permitted），由 Python 拉起就可以。
- 「重启完成」只认脚本日志，加上本进程确实是换包之后才启动的；网关起来了不等于换上了新版。
"""
from __future__ import annotations

import os
import plistlib
import re
import subprocess
import sys
import time

BOOT = time.time()  # 本进程加载这份代码的时间
LABEL = "com.dragonplus.csm.restart-once"
IDLE_SEC = 600  # 日志这么久没有新内容又没有结论：脚本断了（打包期间日志本来就不动，要留够）
RUN = "import subprocess,sys; c=subprocess.call(sys.argv[1:],stdin=subprocess.DEVNULL); print(f'[脚本结束] {c}',flush=True)"
_ENV = ("PATH", "HOME", "USER", "LOGNAME", "SHELL", "TMPDIR", "LANG")
_STAMP_RE = re.compile(r"^\[(\d{4}-\d\d-\d\d \d\d:\d\d:\d\d)\]\s*")


def launch(args: list[str], log: str, work_dir: str) -> str:
    """脱离当前 App 运行，输出写进 log。返回用的方式：launchd / child。启动不了抛异常。"""
    open(log, "w", encoding="utf-8").close()
    cmd = [sys.executable, "-c", RUN, *args]
    env = {**{k: os.environ[k] for k in _ENV if os.environ.get(k)}, "CSM_RESTART_LOG": log}
    plist = os.path.join(work_dir, "restart.plist")
    with open(plist, "wb") as f:
        plistlib.dump({"Label": LABEL, "ProgramArguments": cmd, "EnvironmentVariables": env, "RunAtLoad": True, "AbandonProcessGroup": True,
                       "WorkingDirectory": "/", "StandardOutPath": log, "StandardErrorPath": log}, f)
    domain = f"gui/{os.getuid()}"
    try:
        subprocess.run(["launchctl", "bootout", f"{domain}/{LABEL}"], capture_output=True, timeout=15)
        if subprocess.run(["launchctl", "bootstrap", domain, plist], capture_output=True, timeout=15).returncode == 0:
            return "launchd"
    except (OSError, subprocess.SubprocessError):
        pass
    with open(log, "a", encoding="utf-8") as f:
        subprocess.Popen(cmd, stdout=f, stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL, start_new_session=True, env={**os.environ, "CSM_RESTART_LOG": log})
    return "child"


def _stamp(line: str) -> float:
    m = _STAMP_RE.match(line)
    return time.mktime(time.strptime(m.group(1), "%Y-%m-%d %H:%M:%S")) if m else 0.0


def verdict(text: str, *, build: bool, since: float, boot: float = BOOT) -> tuple[bool | None, str]:
    """看脚本日志下结论：(True, "") 换上了；(False, 原因)；(None, "") 还没跑完。"""
    lines = [x for x in text.splitlines() if x.strip()]
    find = lambda s: next((x for x in lines if s in x), "")  # noqa: E731
    for word, why in (("回滚", "新版没启动起来，已换回旧版"), ("build 失败", "打包失败，没有重启"), ("校验失败", "新包校验没通过，没有重启")):
        if find(word):
            return False, why
    if find("运行中 OK"):
        swapped = find("已替换")
        if build and not swapped:
            return False, "重启了，但没换上新版"
        if boot < (_stamp(swapped) if swapped else since) - 1 or find("不是新启动的进程"):
            return False, "App 换了，但后台还是旧进程，新代码没生效"
        return True, ""
    if find("[脚本结束]"):
        last = next((x for x in reversed(lines) if "[脚本结束]" not in x), "没有任何输出")
        return False, f"重启脚本中途退出：{_STAMP_RE.sub('', last)[:200]}"
    return None, ""


def check(log: str, *, build: bool, since: float) -> tuple[bool | None, str]:
    try:
        with open(log, encoding="utf-8", errors="replace") as f:
            text = f.read()
        idle = time.time() - max(since, os.path.getmtime(log))
    except OSError:
        text, idle = "", time.time() - since
    done, why = verdict(text, build=build, since=since)
    if done is None and idle > IDLE_SEC:
        last = next((x for x in reversed(text.splitlines()) if x.strip()), "没有任何输出")
        return False, f"重启脚本中途断了，停在：{_STAMP_RE.sub('', last)[:200]}"
    return done, why
