import http.server
import json
import os
import sys
import tempfile
import threading
import unittest

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "dashboard")))

import platform_compat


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

    def test_is_process_alive_for_self_and_invalid_pid(self):
        self.assertTrue(platform_compat.is_process_alive(os.getpid()))
        self.assertFalse(platform_compat.is_process_alive(-1))
        self.assertFalse(platform_compat.is_process_alive(99999999))


if __name__ == "__main__":
    unittest.main()
