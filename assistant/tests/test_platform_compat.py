import http.server
import json
import os
import sys
import tempfile
import threading
import unittest
from unittest import mock

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "dashboard")))

import platform_compat

# 测试绝不能碰真实后台：从 CSM 后台 / 网关会话里跑测试时会继承这些运行标记
for _k in ("CSM_AUTOSTART_CHILD", "CSM_ASSISTANT_DATA", "CSM_ASSISTANT_PORT", "DINGTALK_GATEWAY_DATA"):
    os.environ.pop(_k, None)



class TestPlatformCompat(unittest.TestCase):
    def test_find_executable_respects_windows_pathext(self):
        with tempfile.TemporaryDirectory() as tmp:
            cmd_path = os.path.join(tmp, "dws.CMD")
            with open(cmd_path, "w", encoding="utf-8") as f:
                f.write("@echo off\r\necho ok\r\n")
            old_path = os.environ.get("PATH")
            old_pathext = os.environ.get("PATHEXT")
            try:
                os.environ["PATH"] = tmp
                os.environ["PATHEXT"] = ".EXE;.CMD"
                found = platform_compat.find_executable("dws", extra_dirs=[], windows_override=True)
                self.assertEqual(os.path.normcase(found), os.path.normcase(cmd_path))
            finally:
                if old_path is None:
                    os.environ.pop("PATH", None)
                else:
                    os.environ["PATH"] = old_path
                if old_pathext is None:
                    os.environ.pop("PATHEXT", None)
                else:
                    os.environ["PATHEXT"] = old_pathext

    def test_find_executable_skips_npm_sh_shim_on_windows(self):
        """npm 全局安装会同时生成 dws（sh 脚本）/ dws.cmd / dws.ps1，Windows 只能执行 .cmd"""
        with tempfile.TemporaryDirectory() as tmp:
            for name in ("dws", "dws.cmd", "dws.ps1"):
                with open(os.path.join(tmp, name), "w", encoding="utf-8") as f:
                    f.write("")
            with mock.patch.dict(os.environ, {"PATH": tmp, "PATHEXT": ".COM;.EXE;.BAT;.CMD"}):
                for name in ("dws", "dws.cmd"):
                    found = platform_compat.find_executable(name, extra_dirs=[], windows_override=True)
                    self.assertEqual(found, os.path.join(tmp, "dws.cmd"))
                os.remove(os.path.join(tmp, "dws.cmd"))
                self.assertIsNone(platform_compat.find_executable("dws", extra_dirs=[], windows_override=True))

    def test_run_utf8_decodes_chinese(self):
        p = platform_compat.run_utf8([sys.executable, "-c", "print('钉钉私人助手-中文输出')"])
        self.assertEqual(p.returncode, 0)
        self.assertIn("钉钉私人助手-中文输出", p.stdout)

    def test_normalize_path_handles_slashes_and_drive_case(self):
        a = platform_compat.normalize_path("C:/Work/MyProj/")
        b = platform_compat.normalize_path("c:\\Work\\MyProj")
        self.assertEqual(a, b)

    def test_emit_notification_posts_json_and_handles_missing_url(self):
        old_url = os.environ.pop("CSM_NOTIFY_URL", None)
        try:
            self.assertFalse(platform_compat.emit_notification("t", "b"))
            received = []

            class Handler(http.server.BaseHTTPRequestHandler):
                def do_POST(self):
                    length = int(self.headers.get("Content-Length", "0"))
                    body = self.rfile.read(length).decode("utf-8")
                    received.append(json.loads(body))
                    self.send_response(200)
                    self.end_headers()
                    self.wfile.write(b'{"ok":true}')

                def log_message(self, format, *args):
                    return

            srv = http.server.HTTPServer(("127.0.0.1", 0), Handler)
            port = srv.server_address[1]
            t = threading.Thread(target=srv.serve_forever, daemon=True)
            t.start()
            try:
                os.environ["CSM_NOTIFY_URL"] = f"http://127.0.0.1:{port}/notify"
                ok = platform_compat.emit_notification("标题", "内容", category="req", url="http://127.0.0.1:8787/")
                self.assertTrue(ok)
                self.assertEqual(len(received), 1)
                self.assertEqual(received[0]["title"], "标题")
                self.assertEqual(received[0]["body"], "内容")
                self.assertEqual(received[0]["category"], "req")
            finally:
                srv.shutdown()
                srv.server_close()
        finally:
            if old_url is None:
                os.environ.pop("CSM_NOTIFY_URL", None)
            else:
                os.environ["CSM_NOTIFY_URL"] = old_url

    def test_detect_cli_status_contains_expected_keys(self):
        status = platform_compat.detect_cli_status()
        for key in ("python", "dws", "git", "claude"):
            self.assertIn(key, status)
            self.assertIn("available", status[key])
        self.assertTrue(status["python"]["available"])

    def test_wrap_cmd_for_windows_wraps_cmd_and_bat(self):
        wrapped = platform_compat.wrap_cmd_for_windows(["C:\\npm\\dws.CMD", "auth", "status"], windows_override=True)
        self.assertEqual(wrapped[1:4], ["/d", "/s", "/c"])
        self.assertEqual(wrapped[4], "C:\\npm\\dws.CMD")
        self.assertEqual(platform_compat.wrap_cmd_for_windows(["dws", "auth"], windows_override=False), ["dws", "auth"])

    def test_wrap_cmd_for_windows_keeps_quotes_when_path_has_space(self):
        """cmd /s /c 会剥掉首尾引号，用户名带空格时路径会断开；前面加 call 就不会被剥"""
        exe = "C:\\Users\\Zhang San\\npm\\dws.cmd"
        wrapped = platform_compat.wrap_cmd_for_windows([exe, "auth", "status"], windows_override=True)
        self.assertEqual(wrapped[1:], ["/d", "/s", "/c", "call", exe, "auth", "status"])

    def _npm_dir(self, tmp, native):
        open(os.path.join(tmp, "dws.cmd"), "w").close()
        exe = os.path.join(tmp, "node_modules", "dingtalk-workspace-cli", "vendor", "dws.exe")
        if native:
            os.makedirs(os.path.dirname(exe))
            open(exe, "w").close()
        return exe

    def test_dws_cmd_runs_native_exe_behind_npm_shim(self):
        """直接跑包里的 dws.exe，不经 cmd.exe：多行正文、引号、& 原样传递"""
        text = '第一行\n第二行 "引号" & 100%'
        with tempfile.TemporaryDirectory() as tmp, \
                mock.patch.dict(os.environ, {"PATH": tmp, "PATHEXT": ".EXE;.CMD"}):
            exe = self._npm_dir(tmp, native=True)
            self.assertEqual(platform_compat.dws_cmd(["chat", "--content", text], windows_override=True),
                             [exe, "chat", "--content", text])

    def test_dws_cmd_refuses_unsafe_args_through_cmd_exe(self):
        with tempfile.TemporaryDirectory() as tmp, \
                mock.patch.dict(os.environ, {"PATH": tmp, "PATHEXT": ".EXE;.CMD"}):
            self._npm_dir(tmp, native=False)
            self.assertIn("/c", platform_compat.dws_cmd(["auth", "status"], windows_override=True))
            for bad in ("a\nb", "a & calc", 'say "hi"', "%PATH%"):
                with self.assertRaises(OSError):
                    platform_compat.dws_cmd(["chat", "--content", bad], windows_override=True)

    def test_run_utf8_passes_input(self):
        p = platform_compat.run_utf8([sys.executable, "-c", "import sys; print(sys.stdin.read())"], input="中文输入")
        self.assertIn("中文输入", p.stdout)

    def test_no_bare_dws_subprocess(self):
        """Windows 上 subprocess 直接跑 "dws" 会找不到程序，必须走 run_dws / dws_cmd"""
        root = os.path.dirname(platform_compat.__file__)
        for name in sorted(os.listdir(root)):
            if name.endswith(".py") and name != "platform_compat.py":
                with open(os.path.join(root, name), encoding="utf-8") as f:
                    self.assertNotRegex(f.read(), r"""(run|Popen)\(\s*\[\s*["']dws["']""", name)

    def test_is_process_alive_for_self_and_invalid_pid(self):
        self.assertTrue(platform_compat.is_process_alive(os.getpid()))
        self.assertFalse(platform_compat.is_process_alive(-1))
        self.assertFalse(platform_compat.is_process_alive(99999999))


if __name__ == "__main__":
    unittest.main()
