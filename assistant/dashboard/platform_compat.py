"""Windows & macOS 跨平台兼容层（纯标准库）。

统一封装：
- 可执行文件查找（兼容 Windows PATHEXT .cmd/.exe 与 macOS Homebrew/npm 目录）
- UTF-8 子进程调用与进程树终止
- Electron 原生通知回调桥接（取代 osascript/say/launchctl）
- 路径归一化与运行数据目录定位
"""
import errno
import json
import os
import re
import shutil
import signal
import subprocess
import sys
import urllib.request


def is_windows() -> bool:
    return os.name == "nt"


def is_macos() -> bool:
    return sys.platform == "darwin"


def _default_extra_dirs() -> list[str]:
    home = os.path.expanduser("~")
    if is_windows():
        appdata = os.environ.get("APPDATA", "")
        local = os.environ.get("LOCALAPPDATA", "")
        dirs = [
            os.path.join(appdata, "npm") if appdata else "",
            os.path.join(local, "Programs", "Git", "cmd") if local else "",
            os.path.join(local, "Microsoft", "WindowsApps") if local else "",
            os.path.join(home, ".local", "bin"),
            os.path.join(home, "scoop", "shims"),
        ]
        return [d for d in dirs if d]
    return [
        "/opt/homebrew/bin",
        "/usr/local/bin",
        os.path.join(home, ".local", "bin"),
        os.path.join(home, ".npm-global", "bin"),
    ]


def _native_behind_npm_shim(path: str) -> str:
    """npm 装的 dws.cmd 只是 node 转发脚本，真正的程序是包里的 dws.exe。能找到就直接用它：
    经 cmd.exe 转发时，参数里的换行会截断命令，引号和 & | % 会被当成命令解析。"""
    folder, base = os.path.split(path)
    if base.lower() == "dws.cmd":
        exe = os.path.join(folder, "node_modules", "dingtalk-workspace-cli", "vendor", "dws.exe")
        if os.path.isfile(exe):
            return exe
    return path


def find_executable(name: str, extra_dirs: list[str] | None = None, windows_override: bool | None = None) -> str | None:
    """跨平台查找 CLI 可执行文件，兼容 Windows PATHEXT (.cmd/.bat/.exe)。"""
    if not name:
        return None
    use_win = is_windows() if windows_override is None else bool(windows_override)
    search_dirs = [d for d in (os.environ.get("PATH") or "").split(os.pathsep) if d]
    extras = _default_extra_dirs() if extra_dirs is None else extra_dirs
    for d in extras:
        if d and d not in search_dirs:
            search_dirs.append(d)

    if use_win:
        pathext = [e for e in (os.environ.get("PATHEXT") or ".COM;.EXE;.BAT;.CMD").split(";") if e]
        # 没带扩展名时只认 PATHEXT：npm 会同时放一个无扩展名的 sh 脚本（dws）和 dws.cmd，前者 Windows 执行不了
        if any(name.lower().endswith(ext.lower()) for ext in pathext):
            candidates = [name]
        else:
            candidates = [name + ext for ext in pathext]
        for directory in search_dirs:
            if not os.path.isdir(directory):
                continue
            try:
                entries = {entry.lower(): entry for entry in os.listdir(directory)}
            except OSError:
                continue
            for cand in candidates:
                matched = entries.get(cand.lower())
                if matched:
                    full = os.path.join(directory, matched)
                    if os.path.isfile(full):
                        return _native_behind_npm_shim(full)
        return None

    joined = os.pathsep.join(search_dirs)
    return shutil.which(name, path=joined)


def build_utf8_env(extra: dict | None = None, base: dict | None = None) -> dict:
    """子进程环境。extra：叠加在基底之上的变量；base：基底环境，不传 = 当前进程环境。
    已经过滤过凭证的环境（agent.child_env()）必须作为 base 传入——当成 extra 传会被叠回完整环境，
    过滤掉的 Jira / Jenkins 凭证又原样回来。"""
    env = dict(os.environ if base is None else base)
    env.setdefault("PYTHONUTF8", "1")
    env.setdefault("PYTHONIOENCODING", "utf-8")
    if extra:
        env.update(extra)
    return env


def wrap_cmd_for_windows(cmd: list[str], windows_override: bool | None = None) -> list[str]:
    """Windows 下 .cmd/.bat 无法直接被 CreateProcess(shell=False) 执行，经 cmd.exe /d /s /c 包装。"""
    use_win = is_windows() if windows_override is None else bool(windows_override)
    if not use_win or not cmd:
        return list(cmd)
    exe = str(cmd[0])
    if exe.lower().endswith((".cmd", ".bat")):
        # 路径带空格会被加引号，而 /s 会剥掉命令行首尾的引号；前面垫一个 call，开头就不是引号了
        prefix = ["call"] if " " in exe else []
        return [os.environ.get("ComSpec") or "cmd.exe", "/d", "/s", "/c"] + prefix + [exe] + list(cmd[1:])
    return list(cmd)


def is_process_alive(pid: int) -> bool:
    """跨平台探测 PID 是否存活（Windows 用 OpenProcess/GetExitCodeProcess，避免 os.kill 发送 CTRL_C_EVENT）。"""
    try:
        pid_int = int(pid)
    except Exception:
        return False
    if pid_int <= 0:
        return False
    if is_windows():
        try:
            import ctypes
            PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
            STILL_ACTIVE = 259
            kernel32 = ctypes.windll.kernel32
            handle = kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, pid_int)
            if not handle:
                return False
            try:
                code = ctypes.c_ulong()
                if kernel32.GetExitCodeProcess(handle, ctypes.byref(code)):
                    return code.value == STILL_ACTIVE
                return False
            finally:
                kernel32.CloseHandle(handle)
        except Exception:
            return False
    try:
        os.kill(pid_int, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except Exception:
        return False


def run_utf8(cmd: list[str], cwd: str | None = None, timeout: int = 30, env: dict | None = None,
             base_env: dict | None = None, input: str | None = None) -> subprocess.CompletedProcess:
    """统一 UTF-8 解码与超时处理的子进程调用（兼容 Windows .cmd/.bat 与隐藏控制台窗口）。
    env：叠加变量；base_env：整个基底环境（传过滤后的环境时用它，见 build_utf8_env）。"""
    actual_cmd = wrap_cmd_for_windows(cmd)
    kwargs = {
        "capture_output": True,
        "text": True,
        "encoding": "utf-8",
        "errors": "replace",
        "timeout": timeout,
        "env": build_utf8_env(env, base=base_env),
        "stdin": subprocess.DEVNULL,     # 不继承父进程 stdin：claude -p 会把管道里的内容拼进提示词
    }
    if input is not None:
        del kwargs["stdin"]
        kwargs["input"] = input
    if cwd:
        kwargs["cwd"] = cwd
    if is_windows():
        kwargs["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    return subprocess.run(actual_cmd, **kwargs)


def dws_cmd(args: list[str], windows_override: bool | None = None) -> list[str]:
    """拼出本机可直接执行的 dws 命令行。找不到 dws 时抛 FileNotFoundError。"""
    exe = find_executable("dws", windows_override=windows_override)
    if not exe:
        raise FileNotFoundError("未找到 dws，请先在「设置 › 账号授权」安装")
    cmd = [exe] + [str(a) for a in args]
    wrapped = wrap_cmd_for_windows(cmd, windows_override=windows_override)
    if len(wrapped) != len(cmd) and any(re.search(r'["%&|<>^!\r\n]', a) for a in cmd[1:]):
        raise OSError("当前 dws 只能经 cmd.exe 转发，无法安全传递换行或特殊字符；请用 npm i -g dingtalk-workspace-cli 重装")
    return wrapped


def run_dws(args: list[str], timeout: int = 60, cwd: str | None = None,
            input: str | None = None) -> subprocess.CompletedProcess:
    """执行 dws 的统一入口。不要直接 subprocess.run(["dws", ...])：Windows 上找不到 npm 装的 dws。"""
    return run_utf8(dws_cmd(args), cwd=cwd, timeout=timeout, input=input)


def popen_kwargs_new_group() -> dict:
    if is_windows():
        flags = getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0) | getattr(subprocess, "CREATE_NO_WINDOW", 0)
        return {"creationflags": flags}
    return {"start_new_session": True}


def terminate_process_tree(proc: subprocess.Popen | None, timeout: float = 5.0) -> None:
    """终止子进程及其派生的整个进程树。"""
    if proc is None or proc.poll() is not None:
        return
    try:
        if is_windows():
            subprocess.run(
                ["taskkill", "/PID", str(proc.pid), "/T", "/F"],
                capture_output=True,
                timeout=timeout,
            )
            return
        os.killpg(os.getpgid(proc.pid), signal.SIGTERM)
        try:
            proc.wait(timeout=timeout)
        except subprocess.TimeoutExpired:
            os.killpg(os.getpgid(proc.pid), signal.SIGKILL)
    except Exception:
        try:
            proc.kill()
        except Exception:
            pass


def try_lock(path: str):
    """抢文件锁：抢到返回打开的文件（一直拿着，进程不管怎么退出系统都会放开），别人占着返回 None。"""
    f = open(path, "a+", encoding="utf-8")
    try:
        if is_windows():
            import msvcrt
            f.seek(0)
            msvcrt.locking(f.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl
            fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError as ex:
        if ex.errno in (errno.EAGAIN, errno.EWOULDBLOCK, errno.EACCES, errno.EDEADLK):
            f.close()
            return None
        # 文件系统不支持加锁：照常往下走，总比永远不启动好
    return f


def _macos_notify(title: str, body: str, speak: bool = False) -> bool:
    def q(s: str) -> str:
        return '"' + s.replace("\\", "\\\\").replace('"', '\\"').replace("\n", " ")[:400] + '"'

    script = f"display notification {q(body)} with title {q(title)} sound name \"Ping\""
    try:
        subprocess.run(["osascript", "-e", script], capture_output=True, timeout=8)
        if speak:
            subprocess.Popen(["say", f"{title}，{body}"[:200]], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        return True
    except Exception:
        return False


_WIN_TOAST_PS = r"""
$ErrorActionPreference = 'Stop'
[Windows.UI.Notifications.ToastNotificationManager, Windows.UI.Notifications, ContentType = WindowsRuntime] | Out-Null
[Windows.Data.Xml.Dom.XmlDocument, Windows.Data.Xml.Dom.XmlDocument, ContentType = WindowsRuntime] | Out-Null
$t = [System.Security.SecurityElement]::Escape($env:CSM_TOAST_TITLE)
$b = [System.Security.SecurityElement]::Escape($env:CSM_TOAST_BODY)
$xml = New-Object Windows.Data.Xml.Dom.XmlDocument
$xml.LoadXml("<toast><visual><binding template='ToastGeneric'><text>$t</text><text>$b</text></binding></visual></toast>")
$app = '{1AC14E77-02E7-4E5D-B744-2EB1AE5198B7}\WindowsPowerShell\v1.0\powershell.exe'
[Windows.UI.Notifications.ToastNotificationManager]::CreateToastNotifier($app).Show([Windows.UI.Notifications.ToastNotification]::new($xml))
if ($env:CSM_TOAST_SPEAK -eq '1') {
  Add-Type -AssemblyName System.Speech
  (New-Object System.Speech.Synthesis.SpeechSynthesizer).Speak("$env:CSM_TOAST_TITLE，$env:CSM_TOAST_BODY")
}
"""


def _windows_notify(title: str, body: str, speak: bool = False) -> bool:
    """Windows 10/11 原生 Toast（借 PowerShell 的 AppUserModelID 显示）；标题/正文走环境变量，避免命令行注入。"""
    env = dict(os.environ)
    env.update({
        "CSM_TOAST_TITLE": title.replace("\n", " ")[:200],
        "CSM_TOAST_BODY": body.replace("\n", " ")[:400],
        "CSM_TOAST_SPEAK": "1" if speak else "0",
    })
    try:
        subprocess.Popen(
            ["powershell", "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass", "-Command", _WIN_TOAST_PS],
            env=env, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        return True
    except Exception:
        return False


def _system_notify(title: str, body: str, speak: bool = False) -> bool:
    """开机自启模式（没开 CSM App）下的系统通知兜底。"""
    if os.environ.get("CSM_AUTOSTART_CHILD") != "1":
        return False
    title = str(title or "钉钉私人助手")
    body = str(body or "")
    if is_macos():
        return _macos_notify(title, body, speak=bool(speak))
    if is_windows():
        return _windows_notify(title, body, speak=bool(speak))
    return False


def emit_notification(title: str, body: str, category: str = "info", url: str = "", speak: bool = False) -> bool:
    """把桌面通知转发给 Electron 主进程（CSM_NOTIFY_URL）；未配置或失败时静默降级。"""
    notify_url = (os.environ.get("CSM_NOTIFY_URL") or "").strip()
    if not notify_url or not re.match(r"^http://(127\.0\.0\.1|localhost)(:\d+)?/", notify_url):
        # 开机自启模式（没开 CSM App）：用系统通知兜底，避免提醒静默丢失
        return _system_notify(title, body, speak)
    payload = json.dumps({
        "title": str(title or "钉钉私人助手"),
        "body": str(body or ""),
        "category": str(category or "info"),
        "url": str(url or ""),
        "speak": bool(speak),
    }, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(
        notify_url,
        data=payload,
        method="POST",
        headers={"Content-Type": "application/json; charset=utf-8"},
    )
    try:
        with urllib.request.urlopen(req, timeout=3):
            return True
    except Exception:
        # 自启模式下 App 补交过通知地址但之后退出了：退回系统通知
        return _system_notify(title, body, speak)


def default_data_dir() -> str:
    env_dir = (os.environ.get("CSM_ASSISTANT_DATA") or "").strip()
    if env_dir:
        return os.path.abspath(env_dir)
    home = os.path.expanduser("~")
    if is_windows():
        base = os.environ.get("APPDATA") or os.path.join(home, "AppData", "Roaming")
        return os.path.join(base, "CSM", "dingtalk-assistant")
    if is_macos():
        return os.path.join(home, "Library", "Application Support", "CSM", "dingtalk-assistant")
    base = os.environ.get("XDG_CONFIG_HOME") or os.path.join(home, ".config")
    return os.path.join(base, "CSM", "dingtalk-assistant")


def normalize_path(p: str) -> str:
    """归一化路径用于跨平台比较（统一分隔符、去除末尾斜杠、Windows 盘符小写）。"""
    if not p:
        return ""
    s = str(p).strip().replace("\\", "/")
    if re.match(r"^[A-Za-z]:", s):
        s = s[0].lower() + s[1:]
    while len(s) > 1 and s.endswith("/") and not re.match(r"^[a-z]:/$", s):
        s = s[:-1]
    parts = []
    prefix = ""
    if re.match(r"^[a-z]:/", s):
        prefix = s[:2]
        rest = s[2:]
    elif s.startswith("/"):
        prefix = ""
        rest = s
    else:
        rest = s
    leading_slash = rest.startswith("/")
    for seg in rest.split("/"):
        if not seg or seg == ".":
            continue
        if seg == ".." and parts and parts[-1] != "..":
            parts.pop()
        else:
            parts.append(seg)
    normalized = ("/" if leading_slash else "") + "/".join(parts)
    if prefix:
        return prefix + (normalized or "/")
    return normalized or ("/" if leading_slash else "")


def _probe_version(binary: str | None, args: list[str]) -> str:
    if not binary:
        return ""
    try:
        p = run_utf8([binary] + args, timeout=5)
        out = (p.stdout or p.stderr or "").strip()
        return out.splitlines()[0][:120] if out else ""
    except Exception:
        return ""


def detect_cli_status() -> dict:
    """检测运行所需的本机 CLI 可用性与版本。"""
    py_path = sys.executable or find_executable("python3") or find_executable("python")
    dws_path = find_executable("dws")
    git_path = find_executable("git")
    claude_path = find_executable("claude")
    return {
        "python": {
            "available": bool(py_path),
            "path": py_path or "",
            "version": f"Python {sys.version.split()[0]}",
        },
        "dws": {
            "available": bool(dws_path),
            "path": dws_path or "",
            "version": _probe_version(dws_path, ["--version"]),
        },
        "git": {
            "available": bool(git_path),
            "path": git_path or "",
            "version": _probe_version(git_path, ["--version"]),
        },
        "claude": {
            "available": bool(claude_path),
            "path": claude_path or "",
            "version": _probe_version(claude_path, ["--version"]),
        },
    }
