"""后台服务开机自启：登录系统即拉起助手后台 + 钉钉消息监听，无需打开 CSM App。

- macOS：LaunchAgent（~/Library/LaunchAgents），由 launchd 运行 autostart_runner.py；
- Windows：HKCU\\Software\\Microsoft\\Windows\\CurrentVersion\\Run，用 pythonw.exe 无窗口运行 autostart_runner.py
  （不需要管理员权限；守护进程写 autostart.pid，关闭开关时据此结束整棵进程树）；
- 守护进程负责启动 / 看护 server.py 与 monitor_dws.py；
- 如果 CSM App 已经在 8787 跑着自己的后台，守护进程只等待，App 退出后再接手，不会抢端口；
- App 之后再打开时会复用这里拉起的后台，并通过 /api/host/attach 把 Jira / Jenkins 凭证与通知地址补交过来
  （凭证仍只经 Electron safeStorage 解密后在内存里传递，不落盘、不进钥匙串）。
"""
from __future__ import annotations

import os
import plistlib
import re
import secrets
import shutil
import subprocess
import sys
import threading
from typing import Any

LABEL = "com.dragonplus.csm.assistant-service"
HOST_KEY_FILE = "host_key"
# App 可以补交给后台的环境变量白名单（只写不读）
ATTACH_ENV_KEYS = (
    "JIRA_API_TOKEN",
    "JIRA_BASE",
    "JENKINS_TOKEN",
    "JENKINS_URL",
    "JENKINS_USER",
    "CSM_NOTIFY_URL",
)

HERE = os.path.dirname(os.path.abspath(__file__))
RUNNER = os.path.join(HERE, "autostart_runner.py")


WIN_RUN_KEY = r"Software\Microsoft\Windows\CurrentVersion\Run"
WIN_VALUE_NAME = "CSMAssistantService"


def is_windows() -> bool:
    return os.name == "nt"


def is_macos() -> bool:
    return sys.platform == "darwin"


def supported() -> bool:
    return is_macos() or is_windows()


def plist_path() -> str:
    return os.path.expanduser(f"~/Library/LaunchAgents/{LABEL}.plist")


# ---------------- 本机校验密钥（App ↔ 后台补交凭证用） ----------------
def ensure_host_key(data_dir: str) -> str:
    os.makedirs(data_dir, exist_ok=True)
    fp = os.path.join(data_dir, HOST_KEY_FILE)
    try:
        with open(fp, encoding="utf-8") as f:
            key = f.read().strip()
        if re.fullmatch(r"[0-9a-f]{64}", key):
            return key
    except OSError:
        pass
    key = secrets.token_hex(32)
    fd = os.open(fp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        f.write(key)
    os.chmod(fp, 0o600)
    return key


def read_host_key(data_dir: str) -> str:
    try:
        with open(os.path.join(data_dir, HOST_KEY_FILE), encoding="utf-8") as f:
            return f.read().strip()
    except OSError:
        return ""


def apply_attach(env: dict[str, Any]) -> list[str]:
    """把 App 补交的白名单环境变量写进当前进程（空值 = 清除）。返回实际变更的键名（不含值）。"""
    changed: list[str] = []
    for k in ATTACH_ENV_KEYS:
        if k not in env:
            continue
        v = str(env.get(k) or "").strip()
        if k == "CSM_NOTIFY_URL" and v and not re.match(r"^http://(127\.0\.0\.1|localhost)(:\d+)?/", v):
            continue
        if v:
            if os.environ.get(k) != v:
                os.environ[k] = v
                changed.append(k)
        elif k in os.environ:
            os.environ.pop(k, None)
            changed.append(k)
    return changed


# ---------------- plist ----------------
_EXTRA_PATH_DIRS = (
    "/opt/homebrew/bin",
    "/opt/homebrew/sbin",
    "/usr/local/bin",
    "~/.local/bin",
    "~/.npm-global/bin",
    "~/.bun/bin",
    "~/.cargo/bin",
)


def build_path_env(base: str | None = None) -> str:
    """launchd 默认 PATH 只有 /usr/bin:/bin…，找不到 dws / claude / git，这里合并当前 PATH 与常见安装目录。"""
    seen: list[str] = []

    def add(d: str) -> None:
        d = os.path.expanduser(d)
        if d and d not in seen and os.path.isdir(d):
            seen.append(d)

    for tool in ("dws", "claude", "git", "node"):
        exe = shutil.which(tool)
        if exe:
            add(os.path.dirname(exe))
    for d in (base if base is not None else os.environ.get("PATH", "")).split(os.pathsep):
        add(d)
    for d in _EXTRA_PATH_DIRS:
        add(d)
    for d in ("/usr/bin", "/bin", "/usr/sbin", "/sbin"):
        add(d)
    return os.pathsep.join(seen)


def build_plist(*, python: str, runner: str, data_dir: str, port: int, path_env: str) -> dict[str, Any]:
    log_dir = os.path.join(data_dir, "logs")
    return {
        "Label": LABEL,
        "ProgramArguments": [python, runner],
        "WorkingDirectory": os.path.dirname(runner),
        "RunAtLoad": True,
        # 守护进程自己会看护子进程；它本身异常退出时由 launchd 拉起
        "KeepAlive": {"SuccessfulExit": False},
        "ThrottleInterval": 20,
        "ProcessType": "Background",
        "EnvironmentVariables": {
            "PATH": path_env,
            "HOME": os.path.expanduser("~"),
            "LANG": "zh_CN.UTF-8",
            "PYTHONUTF8": "1",
            "PYTHONIOENCODING": "utf-8",
            "CSM_ASSISTANT_DATA": data_dir,
            "CSM_ASSISTANT_PORT": str(port),
        },
        "StandardOutPath": os.path.join(log_dir, "autostart.out.log"),
        "StandardErrorPath": os.path.join(log_dir, "autostart.err.log"),
    }


def desired_plist(data_dir: str, port: int) -> dict[str, Any]:
    return build_plist(python=sys.executable, runner=RUNNER, data_dir=data_dir, port=port, path_env=build_path_env())


def _read_plist() -> dict[str, Any] | None:
    try:
        with open(plist_path(), "rb") as f:
            return plistlib.load(f)
    except Exception:
        return None


def _write_plist(pl: dict[str, Any]) -> None:
    os.makedirs(os.path.dirname(plist_path()), exist_ok=True)
    os.makedirs(os.path.join(pl["EnvironmentVariables"]["CSM_ASSISTANT_DATA"], "logs"), exist_ok=True)
    tmp = plist_path() + ".tmp"
    with open(tmp, "wb") as f:
        plistlib.dump(pl, f)
    os.replace(tmp, plist_path())




def _is_runner_child() -> bool:
    return os.environ.get("CSM_AUTOSTART_CHILD") == "1"


# ================= macOS：launchctl =================
def _domain() -> str:
    return f"gui/{os.getuid()}"


def _launchctl(*args: str, timeout: int = 15) -> tuple[int, str]:
    try:
        p = subprocess.run(["launchctl", *args], capture_output=True, text=True, timeout=timeout)
        return p.returncode, (p.stdout or "") + (p.stderr or "")
    except Exception as ex:
        return 1, str(ex)


def _loaded_info() -> tuple[bool, int]:
    code, out = _launchctl("print", f"{_domain()}/{LABEL}")
    if code != 0:
        return False, 0
    m = re.search(r"^\s*pid\s*=\s*(\d+)", out, re.M)
    return True, int(m.group(1)) if m else 0


def _mac_status() -> dict[str, Any]:
    pl = _read_plist()
    loaded, pid = _loaded_info()
    cur_runner = (pl or {}).get("ProgramArguments", ["", ""])[-1] if pl else ""
    return {
        "supported": True,
        "platform": "macos",
        "enabled": pl is not None,
        "loaded": loaded,
        "runner_pid": pid,
        "location": plist_path(),
        "runner": cur_runner,
        "stale": bool(pl and cur_runner and cur_runner != RUNNER),
        "managed_by_runner": _is_runner_child(),
    }


def _mac_enable(data_dir: str, port: int) -> dict[str, Any]:
    pl = desired_plist(data_dir, port)
    old = _read_plist()
    _write_plist(pl)
    loaded, _pid = _loaded_info()
    if loaded and old == pl:
        return {"ok": True, "msg": "后台服务开机自启已开启", **_mac_status()}
    if loaded:
        if _is_runner_child():
            # 当前后台就是守护进程拉起的：现在重载会把自己杀掉，新配置下次登录生效
            return {"ok": True, "msg": "已更新自启配置，下次登录生效", **_mac_status()}
        _launchctl("bootout", f"{_domain()}/{LABEL}")
    code, out = _launchctl("bootstrap", _domain(), plist_path())
    if code != 0 and "already" not in out.lower():
        return {"ok": False, "msg": f"注册开机自启失败：{out.strip()[:200]}", **_mac_status()}
    return {"ok": True, "msg": "后台服务开机自启已开启（下次登录系统时自动运行，无需打开 CSM）", **_mac_status()}


def _mac_disable() -> dict[str, Any]:
    try:
        os.remove(plist_path())
    except FileNotFoundError:
        pass

    def _stop() -> None:
        _launchctl("bootout", f"{_domain()}/{LABEL}")

    if _is_runner_child():
        _deferred(_stop)
        return _stopping_reply("macos")
    _stop()
    return {"ok": True, "msg": "已关闭后台服务开机自启", **_mac_status()}


def _mac_refresh(data_dir: str, port: int) -> bool:
    old = _read_plist()
    if old is None:
        return False
    new = desired_plist(data_dir, port)
    if old.get("ProgramArguments") == new.get("ProgramArguments") and old.get("EnvironmentVariables", {}).get(
        "CSM_ASSISTANT_DATA"
    ) == data_dir:
        return False
    _write_plist(new)
    return True


# ================= Windows：HKCU Run + 守护进程 pid =================
def _winreg():
    import winreg  # noqa: PLC0415  仅 Windows 存在

    return winreg


def win_pythonw(python: str | None = None) -> str:
    """优先用同目录的 pythonw.exe（不弹控制台窗口），没有就退回 python.exe。"""
    exe = python or sys.executable
    folder, base = os.path.split(exe)
    if base.lower() == "python.exe":
        cand = os.path.join(folder, "pythonw.exe")
        if os.path.isfile(cand):
            return cand
    return exe


def build_win_command(*, python: str, runner: str, data_dir: str, port: int) -> str:
    """Run 注册表项的命令行（Run 项不能设环境变量，数据目录 / 端口用参数传）。"""
    return subprocess.list2cmdline([python, runner, "--data", data_dir, "--port", str(port)])


def desired_win_command(data_dir: str, port: int) -> str:
    return build_win_command(python=win_pythonw(), runner=RUNNER, data_dir=data_dir, port=port)


def _win_read_run() -> str | None:
    wr = _winreg()
    try:
        with wr.OpenKey(wr.HKEY_CURRENT_USER, WIN_RUN_KEY, 0, wr.KEY_READ) as k:
            val, _typ = wr.QueryValueEx(k, WIN_VALUE_NAME)
            return str(val)
    except OSError:
        return None


def _win_write_run(cmd: str) -> None:
    wr = _winreg()
    with wr.CreateKeyEx(wr.HKEY_CURRENT_USER, WIN_RUN_KEY, 0, wr.KEY_SET_VALUE) as k:
        wr.SetValueEx(k, WIN_VALUE_NAME, 0, wr.REG_SZ, cmd)


def _win_delete_run() -> None:
    wr = _winreg()
    try:
        with wr.OpenKey(wr.HKEY_CURRENT_USER, WIN_RUN_KEY, 0, wr.KEY_SET_VALUE) as k:
            wr.DeleteValue(k, WIN_VALUE_NAME)
    except OSError:
        pass


def _runner_pid(data_dir: str) -> int:
    import autostart_runner  # noqa: PLC0415
    import platform_compat  # noqa: PLC0415

    pid = autostart_runner.read_pid(data_dir)
    return pid if pid and platform_compat.is_process_alive(pid) else 0


def _win_spawn_runner(data_dir: str, port: int) -> None:
    """启用时立即拉起一份守护进程（与 launchd RunAtLoad 等效），脱离当前进程、不弹窗口。"""
    flags = 0
    for name in ("DETACHED_PROCESS", "CREATE_NEW_PROCESS_GROUP", "CREATE_NO_WINDOW", "CREATE_BREAKAWAY_FROM_JOB"):
        flags |= getattr(subprocess, name, 0)
    args = [win_pythonw(), RUNNER, "--data", data_dir, "--port", str(port)]
    env = {k: v for k, v in os.environ.items() if k not in ATTACH_ENV_KEYS and k != "CSM_AUTOSTART_CHILD"}
    try:
        subprocess.Popen(args, cwd=HERE, env=env, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                         stderr=subprocess.DEVNULL, creationflags=flags, close_fds=True)
    except OSError:
        # 在 Job 对象里不允许 breakaway 时去掉该标志重试
        flags &= ~getattr(subprocess, "CREATE_BREAKAWAY_FROM_JOB", 0)
        subprocess.Popen(args, cwd=HERE, env=env, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                         stderr=subprocess.DEVNULL, creationflags=flags, close_fds=True)


def _win_kill_tree(pid: int) -> None:
    try:
        subprocess.run(["taskkill", "/PID", str(pid), "/T", "/F"], capture_output=True, timeout=15,
                       creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    except Exception:
        pass


def _win_status(data_dir: str) -> dict[str, Any]:
    cmd = _win_read_run()
    pid = _runner_pid(data_dir) if data_dir else 0
    return {
        "supported": True,
        "platform": "windows",
        "enabled": cmd is not None,
        "loaded": bool(pid),
        "runner_pid": pid,
        "location": "HKCU\\" + WIN_RUN_KEY + "\\" + WIN_VALUE_NAME,
        "runner": RUNNER if cmd and RUNNER in cmd else (cmd or ""),
        "stale": bool(cmd and RUNNER not in cmd),
        "managed_by_runner": _is_runner_child(),
    }


def _win_enable(data_dir: str, port: int) -> dict[str, Any]:
    os.makedirs(os.path.join(data_dir, "logs"), exist_ok=True)
    try:
        _win_write_run(desired_win_command(data_dir, port))
    except OSError as ex:
        return {"ok": False, "msg": f"写入开机启动项失败：{ex}", **_win_status(data_dir)}
    if not _runner_pid(data_dir) and not _is_runner_child():
        try:
            _win_spawn_runner(data_dir, port)
        except OSError as ex:
            return {"ok": True, "msg": f"已开启（下次登录生效）；立即启动守护进程失败：{ex}", **_win_status(data_dir)}
    return {"ok": True, "msg": "后台服务开机自启已开启（登录 Windows 时自动运行，无需打开 CSM）", **_win_status(data_dir)}


def _win_disable(data_dir: str) -> dict[str, Any]:
    _win_delete_run()
    pid = _runner_pid(data_dir) if data_dir else 0
    if not pid:
        return {"ok": True, "msg": "已关闭后台服务开机自启", **_win_status(data_dir)}
    if _is_runner_child():
        _deferred(lambda: _win_kill_tree(pid))
        return _stopping_reply("windows")
    _win_kill_tree(pid)
    return {"ok": True, "msg": "已关闭后台服务开机自启，并停止了后台守护进程", **_win_status(data_dir)}


def _win_refresh(data_dir: str, port: int) -> bool:
    cur = _win_read_run()
    if cur is None:
        return False
    new = desired_win_command(data_dir, port)
    if cur == new:
        return False
    _win_write_run(new)
    return True


# ================= 对外接口 =================
def _deferred(fn) -> None:
    """当前后台由守护进程拉起：先把响应发回去，稍后再停（停守护进程会连带结束本后台）。"""
    t = threading.Timer(1.5, fn)
    t.daemon = True
    t.start()


def _stopping_reply(plat: str) -> dict[str, Any]:
    return {
        "ok": True,
        "msg": "已关闭开机自启。当前后台由自启服务运行，将随之停止；再次打开 CSM 即可恢复。",
        "supported": True,
        "platform": plat,
        "enabled": False,
        "stopping": True,
    }


def _unsupported() -> dict[str, Any]:
    return {"ok": False, "supported": False, "enabled": False, "msg": "当前系统暂不支持后台服务开机自启（仅支持 macOS / Windows）"}


def status(data_dir: str = "", port: int = 8787) -> dict[str, Any]:
    if is_macos():
        return _mac_status()
    if is_windows():
        return _win_status(data_dir)
    return _unsupported()


def enable(data_dir: str, port: int) -> dict[str, Any]:
    if is_macos():
        return _mac_enable(data_dir, port)
    if is_windows():
        return _win_enable(data_dir, port)
    return _unsupported()


def disable(data_dir: str = "", port: int = 8787) -> dict[str, Any]:
    if is_macos():
        return _mac_disable()
    if is_windows():
        return _win_disable(data_dir)
    return _unsupported()


def refresh_if_stale(data_dir: str, port: int) -> bool:
    """App 升级 / 换位置后自动修正启动项里的脚本路径（只改配置，下次登录生效）。"""
    if is_macos():
        return _mac_refresh(data_dir, port)
    if is_windows():
        return _win_refresh(data_dir, port)
    return False
