"""自包含跨平台辅助函数（纯标准库，确保 gateway 包可独立拆出）。"""
from __future__ import annotations

import errno
import json
import os
import re
import shutil
import signal
import subprocess
import sys
import urllib.parse
from typing import Any


SECRET_ENV_KEYS = (
    "JIRA_API_TOKEN",
    "JIRA_PERSONAL_TOKEN",
    "JENKINS_TOKEN",
    "JENKINS_USER",
    "JENKINS_URL",
    "MCP_JENKINS_API_TOKEN",
    "MCP_JENKINS_USER",
    "MCP_JENKINS_URL",
    "CSM_NOTIFY_URL",
    "DINGTALK_WEBHOOK_URL",
    "DINGTALK_WEBHOOK_TOKEN",
    "DINGTALK_WEBHOOK_SECRET",
)


def is_windows() -> bool:
    return os.name == "nt"


def is_macos() -> bool:
    return sys.platform == "darwin"


def default_gateway_data_dir() -> str:
    env_dir = (os.environ.get("DINGTALK_GATEWAY_DATA") or "").strip()
    if env_dir:
        return os.path.abspath(env_dir)
    assistant_dir = (os.environ.get("CSM_ASSISTANT_DATA") or "").strip()
    if assistant_dir:
        return os.path.join(os.path.abspath(assistant_dir), "gateway")
    return os.path.abspath(os.path.expanduser("~/.dingtalk-claude-gateway"))


def default_assistant_data_dir() -> str:
    """钉钉助手数据目录（只读取其中的 projects.json / module_index.json），与 dashboard 的 default_data_dir 一致。"""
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


def _default_extra_dirs() -> list[str]:
    home = os.path.expanduser("~")
    if is_windows():
        appdata = os.environ.get("APPDATA", "")
        local = os.environ.get("LOCALAPPDATA", "")
        return [
            d
            for d in [
                os.path.join(appdata, "npm") if appdata else "",
                os.path.join(local, "Programs", "Git", "cmd") if local else "",
                os.path.join(local, "Microsoft", "WindowsApps") if local else "",
                os.path.join(home, ".local", "bin"),
                os.path.join(home, "scoop", "shims"),
            ]
            if d
        ]
    return [
        "/opt/homebrew/bin",
        "/usr/local/bin",
        os.path.join(home, ".local", "bin"),
        os.path.join(home, ".npm-global", "bin"),
    ]


def _native_behind_npm_shim(path: str) -> str:
    folder, base = os.path.split(path)
    if base.lower() == "dws.cmd":
        exe = os.path.join(folder, "node_modules", "dingtalk-workspace-cli", "vendor", "dws.exe")
        if os.path.isfile(exe):
            return exe
    return path


def find_executable(name: str, extra_dirs: list[str] | None = None) -> str | None:
    if not name:
        return None
    if os.path.isabs(name) and os.path.isfile(name):
        return name
    search_dirs = [d for d in (os.environ.get("PATH") or "").split(os.pathsep) if d]
    for d in (_default_extra_dirs() if extra_dirs is None else extra_dirs):
        if d and d not in search_dirs:
            search_dirs.append(d)
    if is_windows():
        pathext = [e for e in (os.environ.get("PATHEXT") or ".COM;.EXE;.BAT;.CMD").split(";") if e]
        candidates = [name] if any(name.lower().endswith(ext.lower()) for ext in pathext) else [name + ext for ext in pathext]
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
    return shutil.which(name, path=os.pathsep.join(search_dirs))


def build_utf8_env(extra: dict[str, str] | None = None, base: dict[str, str] | None = None) -> dict[str, str]:
    env = dict(os.environ if base is None else base)
    env.setdefault("PYTHONUTF8", "1")
    env.setdefault("PYTHONIOENCODING", "utf-8")
    if extra:
        env.update(extra)
    return env


# CSM 后台自身的运行标记：传给 Claude 会话后，会话里跑的测试 / 脚本会把真实后台当成目标
# （2026-12-26 实际发生过：会话里跑 autostart 测试把正在运行的后台服务停掉了）
HOST_ENV_KEYS = {"CSM_AUTOSTART_CHILD", "CSM_ASSISTANT_DATA", "CSM_ASSISTANT_PORT", "DINGTALK_GATEWAY_DATA"}


def clean_child_env() -> dict[str, str]:
    """剥离父 Claude 会话变量、CSM 后台运行标记与已知敏感凭证，防止嵌套、误伤真实后台或密钥泄漏。"""
    return {
        k: v
        for k, v in os.environ.items()
        if not (k.startswith("CLAUDE") or k in ("AI_AGENT", "__CFBundleIdentifier") or k in SECRET_ENV_KEYS or k in HOST_ENV_KEYS)
    }


def wrap_cmd(cmd: list[str]) -> list[str]:
    if not is_windows() or not cmd:
        return list(cmd)
    exe = str(cmd[0])
    if exe.lower().endswith((".cmd", ".bat")):
        prefix = ["call"] if " " in exe else []
        return [os.environ.get("ComSpec") or "cmd.exe", "/d", "/s", "/c"] + prefix + [exe] + list(cmd[1:])
    return list(cmd)


def popen_kwargs_new_group() -> dict[str, Any]:
    if is_windows():
        return {"creationflags": getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)}
    return {"start_new_session": True}


def run_utf8(
    cmd: list[str],
    *,
    timeout: int = 60,
    cwd: str | None = None,
    base_env: dict[str, str] | None = None,
    extra_env: dict[str, str] | None = None,
    stdin_text: str | None = None,
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        wrap_cmd(cmd),
        cwd=cwd or None,
        env=build_utf8_env(extra=extra_env, base=base_env),
        input=stdin_text,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=timeout,
    )


def terminate_process_tree(proc: subprocess.Popen[Any] | None, timeout: float = 5.0) -> None:
    if proc is None or proc.poll() is not None:
        return
    if is_windows():
        try:
            subprocess.run(
                ["taskkill", "/PID", str(proc.pid), "/T", "/F"],
                capture_output=True,
                timeout=max(timeout, 3.0),
            )
        except Exception:
            try:
                proc.kill()
            except Exception:
                pass
        return
    try:
        os.killpg(os.getpgid(proc.pid), signal.SIGTERM)
    except Exception:
        try:
            proc.terminate()
        except Exception:
            return
    try:
        proc.wait(timeout=timeout)
    except subprocess.TimeoutExpired:
        try:
            os.killpg(os.getpgid(proc.pid), signal.SIGKILL)
        except Exception:
            try:
                proc.kill()
            except Exception:
                pass


def atomic_write_json(path: str, data: Any, indent: int = 2) -> None:
    os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
    tmp = f"{path}.{os.getpid()}.tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=indent)
    os.replace(tmp, path)


def read_json(path: str, default: Any = None) -> Any:
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return default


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


def mask_secret(value: str) -> str:
    s = (value or "").strip()
    if not s:
        return ""
    if len(s) <= 8:
        return "***"
    return f"{s[:4]}...{s[-4:]}"


def mask_webhook_url(raw: str) -> str:
    """脱敏 Webhook URL 或纯 token（保留域名和 token 前后 4 位）。"""
    s = (raw or "").strip()
    if not s:
        return ""
    if re.match(r"^https?://", s, re.I):
        try:
            parsed = urllib.parse.urlsplit(s)
            qs = urllib.parse.parse_qs(parsed.query, keep_blank_values=True)
            masked_pairs = []
            for k, vals in qs.items():
                for v in vals:
                    if k.lower() in ("access_token", "token", "sign", "secret"):
                        masked_pairs.append(f"{k}={mask_secret(v)}")
                    else:
                        masked_pairs.append(f"{k}={urllib.parse.quote(v)}")
            return urllib.parse.urlunsplit((parsed.scheme, parsed.netloc, parsed.path, "&".join(masked_pairs), ""))
        except Exception:
            return mask_secret(s)
    return mask_secret(s)
