"""开机自启守护进程：拉起并看护助手后台 server.py 与钉钉消息监听 monitor_dws.py。

由谁运行：
- macOS：launchd（LaunchAgent，登录即运行，异常退出时 launchd 拉起）；
- Windows：登录时由 HKCU\\...\\Run 用 pythonw.exe 无窗口运行（启用开关时也会立即拉起一份）。

规则：
- 8787 上已有可用的助手后台（例如 CSM App 自己拉起的）→ 不抢端口，只等待；App 退出后再接手；
- 自己拉起的后台挂了 → 退避重启；钉钉已授权才启动消息监听，挂了同样退避重启；
- 收到 SIGTERM（launchctl bootout / 注销）→ 结束所有子进程后退出；Windows 由 taskkill /T 连同子进程一起结束；
- 同一数据目录只允许一个守护进程（autostart.pid）。
只依赖标准库。
"""
from __future__ import annotations

import json
import os
import signal
import subprocess
import sys
import time
import urllib.request

HERE = os.path.dirname(os.path.abspath(__file__))
ASSISTANT_DIR = os.path.dirname(HERE)
SERVER = os.path.join(HERE, "server.py")
MONITOR = os.path.join(ASSISTANT_DIR, "monitor_dws.py")
BACKOFF = (5, 10, 30, 60, 120)
TICK = 10.0
PID_FILE = "autostart.pid"

if HERE not in sys.path:
    sys.path.insert(0, HERE)
import platform_compat  # noqa: E402

# 探测本机端口时绕开系统代理（Windows / macOS 的 urllib 会读系统代理设置）
_LOCAL_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))


def _parse_args(argv: list[str]) -> None:
    """Windows 的 Run 注册表项不能带环境变量，用 --data / --port 传入后写回环境变量。"""
    it = iter(argv)
    for a in it:
        if a == "--data":
            v = next(it, "")
            if v:
                os.environ["CSM_ASSISTANT_DATA"] = v
        elif a == "--port":
            v = next(it, "")
            if v:
                os.environ["CSM_ASSISTANT_PORT"] = v


def data_dir() -> str:
    return platform_compat.default_data_dir()


def port() -> int:
    try:
        return int(os.environ.get("CSM_ASSISTANT_PORT") or 8787)
    except ValueError:
        return 8787


def log(msg: str) -> None:
    d = os.path.join(data_dir(), "logs")
    try:
        os.makedirs(d, exist_ok=True)
        fp = os.path.join(d, "autostart.log")
        if os.path.exists(fp) and os.path.getsize(fp) > 1_000_000:
            os.replace(fp, fp + ".1")
        with open(fp, "a", encoding="utf-8") as f:
            f.write(f"{time.strftime('%Y-%m-%d %H:%M:%S')} {msg}\n")
    except OSError:
        pass


def backend_online(p: int) -> bool:
    """8787 上是否已有带 CSM 外壳的助手后台（与 Electron hasCsmShell 判定一致）。"""
    try:
        with _LOCAL_OPENER.open(f"http://127.0.0.1:{p}/csm-shell.js", timeout=2) as r:
            return r.status == 200
    except Exception:
        return False


def dws_authenticated() -> bool:
    try:
        # 走统一入口：launchd 的 PATH 很短、Windows 的 dws 是 npm 的 .cmd，find_executable 都会处理
        out = platform_compat.run_dws(["auth", "status"], timeout=15).stdout or ""
        i = out.find("{")
        return i >= 0 and bool(json.loads(out[i:]).get("authenticated"))
    except Exception:
        return False


class Child:
    def __init__(self, name: str, argv: list[str], cwd: str):
        self.name, self.argv, self.cwd = name, argv, cwd
        self.proc: subprocess.Popen | None = None
        self.fails = 0
        self.next_start = 0.0
        self.started_at = 0.0

    def alive(self) -> bool:
        return self.proc is not None and self.proc.poll() is None

    def start(self, env: dict[str, str]) -> None:
        log(f"启动 {self.name}")
        self.proc = subprocess.Popen(
            self.argv,
            cwd=self.cwd,
            env=env,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            **platform_compat.popen_kwargs_new_group(),  # macOS 新会话；Windows 新进程组 + 不弹控制台窗口
        )
        self.started_at = time.time()

    def reap(self) -> None:
        """子进程退出后安排退避重启；稳定运行超过 10 分钟的视为恢复正常，重置退避。"""
        if self.proc is None or self.proc.poll() is None:
            return
        code = self.proc.returncode
        ran = time.time() - self.started_at
        self.proc = None
        self.fails = 0 if ran > 600 else self.fails + 1
        wait = BACKOFF[min(self.fails, len(BACKOFF) - 1)] if self.fails else 3
        self.next_start = time.time() + wait
        log(f"{self.name} 退出 code={code}，运行 {int(ran)}s，{wait}s 后重启")

    def stop(self) -> None:
        if not self.alive():
            return
        platform_compat.terminate_process_tree(self.proc, timeout=8.0)
        self.proc = None


def child_env() -> dict[str, str]:
    env = dict(os.environ)
    env.update(
        {
            "PYTHONUTF8": "1",
            "PYTHONIOENCODING": "utf-8",
            "CSM_ASSISTANT_DATA": data_dir(),
            "CSM_ASSISTANT_PORT": str(port()),
            "CSM_AUTOSTART_CHILD": "1",
        }
    )
    env.pop("CSM_NOTIFY_URL", None)  # 没有 App 时不转发桌面通知，由后台用系统通知兜底
    return env


def child_python() -> str:
    """子进程用 python.exe 而不是 pythonw.exe：pythonw 下 sys.stdout 为 None，print 会出错；
    窗口由 CREATE_NO_WINDOW 隐藏。"""
    exe = sys.executable
    if platform_compat.is_windows() and os.path.basename(exe).lower() == "pythonw.exe":
        cand = os.path.join(os.path.dirname(exe), "python.exe")
        if os.path.isfile(cand):
            return cand
    return exe


def read_pid(dd: str) -> int:
    try:
        with open(os.path.join(dd, PID_FILE), encoding="utf-8") as f:
            return int(f.read().strip() or 0)
    except (OSError, ValueError):
        return 0


def _claim_pid(dd: str) -> bool:
    """单实例：已有存活的守护进程就退出。"""
    old = read_pid(dd)
    if old and old != os.getpid() and platform_compat.is_process_alive(old):
        return False
    os.makedirs(dd, exist_ok=True)
    with open(os.path.join(dd, PID_FILE), "w", encoding="utf-8") as f:
        f.write(str(os.getpid()))
    return True


def _release_pid(dd: str) -> None:
    if read_pid(dd) == os.getpid():
        try:
            os.remove(os.path.join(dd, PID_FILE))
        except OSError:
            pass


def main(argv: list[str] | None = None) -> int:
    _parse_args(list(sys.argv[1:] if argv is None else argv))
    import autostart  # noqa: E402

    dd = data_dir()
    if not _claim_pid(dd):
        log(f"已有守护进程 pid={read_pid(dd)} 在运行，本实例退出")
        return 0
    autostart.ensure_host_key(dd)
    p = port()
    py = child_python()
    server = Child("后台服务", [py, SERVER], HERE)
    monitor = Child("钉钉消息监听", [py, MONITOR], ASSISTANT_DIR)
    stopping = {"flag": False}

    def on_term(_sig, _frm):
        stopping["flag"] = True

    for sig in (signal.SIGTERM, signal.SIGINT, getattr(signal, "SIGBREAK", None)):
        if sig is not None:
            try:
                signal.signal(sig, on_term)
            except (ValueError, OSError):
                pass
    log(f"守护进程启动 pid={os.getpid()} port={p}")
    yielded = False
    last_auth_check = 0.0
    authed = False
    try:
        while not stopping["flag"]:
            server.reap()
            monitor.reap()
            now = time.time()
            if not server.alive():
                if monitor.alive():
                    monitor.stop()  # 后台不是自己的了，监听也交给对方
                if backend_online(p):
                    if not yielded:
                        log(f"{p} 已有助手后台在运行（可能是 CSM App），等待其退出后接手")
                        yielded = True
                elif now >= server.next_start:
                    yielded = False
                    server.start(child_env())
                    for _ in range(40):
                        if backend_online(p) or not server.alive():
                            break
                        time.sleep(0.5)
            elif not monitor.alive() and now >= monitor.next_start and os.path.exists(MONITOR):
                if now - last_auth_check > 60:
                    authed = dws_authenticated()
                    last_auth_check = now
                    if not authed:
                        log("钉钉未授权，暂不启动消息监听（每分钟重试）")
                if authed:
                    monitor.start(child_env())
            for _ in range(int(TICK * 2)):
                if stopping["flag"]:
                    break
                time.sleep(0.5)
        log("收到停止信号，结束子进程")
    finally:
        monitor.stop()
        server.stop()
        _release_pid(dd)
    return 0


if __name__ == "__main__":
    sys.exit(main())
