"""同一时间只能有一个后台：先占端口再启动服务，没占到的立刻退出，不收消息、不跑任务。"""
import os
import socket
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import urllib.request
from unittest import mock

DASH = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "dashboard"))
sys.path.insert(0, DASH)


def _get(url, timeout=5):
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    with opener.open(url, timeout=timeout) as r:
        return r.status, r.read()


class SingleBackendTests(unittest.TestCase):
    def test_port_taken_exits_without_starting_anything(self):
        """真实起一个 server.py 进程：端口已被占用时干净退出，不写进程号、不启动任何服务。"""
        with socket.socket() as s, tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            s.bind(("127.0.0.1", 0))
            s.listen()
            env = {**os.environ, "CSM_ASSISTANT_DATA": tmp, "CSM_ASSISTANT_PORT": str(s.getsockname()[1]), "PYTHONUTF8": "1"}
            env.pop("CSM_NOTIFY_URL", None)
            p = subprocess.run([sys.executable, os.path.join(DASH, "server.py")], env=env, capture_output=True, text=True, encoding="utf-8", timeout=40)
            self.assertEqual(p.returncode, 0, p.stderr[-800:])
            self.assertIn("已被占用", p.stdout)
            self.assertFalse(os.path.exists(os.path.join(tmp, "logs", "server.pid")))
            self.assertFalse(os.path.exists(os.path.join(tmp, "gateway", "history.jsonl")))

    def test_page_answers_during_startup_and_second_instance_yields(self):
        import server

        with socket.socket() as s:
            s.bind(("127.0.0.1", 0))
            port = s.getsockname()[1]
        base = f"http://127.0.0.1:{port}"
        release, calls, srvs = threading.Event(), [], []
        real_bind = server.bind_backend

        def bind(p):
            srv = real_bind(p)
            if srv:
                srvs.append(srv)
            return srv

        def slow_start():
            calls.append(1)
            release.wait(10)

        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp, mock.patch.object(server, "bind_backend", bind), \
                mock.patch.object(server, "start_services", slow_start), mock.patch.object(server, "DATA_DIR", tmp), \
                mock.patch.dict(os.environ, {"CSM_ASSISTANT_PORT": str(port)}):
            first = threading.Thread(target=server.main, daemon=True)
            first.start()
            try:
                end = time.monotonic() + 5
                while not calls and time.monotonic() < end:
                    time.sleep(0.01)
                # 初始化还没完：别的进程已经能认出这里有后台
                self.assertEqual(_get(base + "/csm-shell.js")[0], 200)
                self.assertIn("钉钉私人助手".encode(), _get(base + "/")[1])
                # 接口要等初始化完才答
                got = []
                t = threading.Thread(target=lambda: got.append(_get(base + "/api/autostart", 10)[0]), daemon=True)
                t.start()
                time.sleep(0.3)
                self.assertEqual(got, [])
                # 第二个实例直接返回，不启动服务，也不改进程号
                server.main()
                self.assertEqual(calls, [1])
                with open(os.path.join(tmp, "logs", "server.pid"), encoding="utf-8") as f:
                    self.assertEqual(f.read(), str(os.getpid()))
                release.set()
                t.join(5)
                self.assertEqual(got, [200])
            finally:
                release.set()
                for srv in srvs:
                    srv.shutdown()
                    srv.server_close()
                first.join(5)
                server._READY.set()


if __name__ == "__main__":
    unittest.main()
