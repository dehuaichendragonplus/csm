import http.server
import json
import os
import subprocess
import sys
import tempfile
import threading
import unittest
from unittest import mock

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "dashboard")))

import identity


class TestIdentity(unittest.TestCase):
    def test_parse_dws_auth_status_variants(self):
        ok_raw = json.dumps({
            "authenticated": True,
            "token_valid": True,
            "refresh_token_valid": True,
            "refresh_expires_at": "2027-01-18T18:00:00+08:00",
            "user_name": "张三",
            "user_id": "u123",
            "corp_id": "c456",
            "corp_name": "示例公司",
        })
        parsed = identity.parse_dws_auth_status(ok_raw)
        self.assertTrue(parsed["authenticated"])
        self.assertEqual(parsed["user_name"], "张三")
        self.assertEqual(parsed["user_id"], "u123")

        bad = identity.parse_dws_auth_status("not json")
        self.assertFalse(bad["authenticated"])
        self.assertEqual(bad["user_name"], "")

    def test_refresh_profile_reports_dws_error_and_keeps_last_state(self):
        """dws 跑不起来 / 超时不等于未登录：保留上次状态并带回原因"""
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "profile.json")
            identity.save_profile(path, {"dws_authenticated": True, "user_name": "张三"})
            git = mock.patch("identity.detect_git_identity", return_value={})
            exe = mock.patch("identity.platform_compat.find_executable", return_value="dws")
            with git, exe, mock.patch("identity.platform_compat.run_utf8", side_effect=OSError("不是有效的 Win32 应用程序")):
                prof = identity.refresh_profile(path)
            self.assertTrue(prof["dws_authenticated"])
            self.assertIn("Win32", prof["dws_error"])
            self.assertNotIn("dws_error", identity.load_profile(path))

            out = subprocess.CompletedProcess([], 0, '{"authenticated": false}', "")
            with git, exe, mock.patch("identity.platform_compat.run_utf8", return_value=out):
                prof = identity.refresh_profile(path)
            self.assertFalse(prof["dws_authenticated"])
            self.assertEqual(prof["dws_error"], "")

    def test_detect_git_identity_falls_back_to_local_repo(self):
        with tempfile.TemporaryDirectory() as repo:
            subprocess.run(["git", "init", repo], check=True, capture_output=True)
            subprocess.run(["git", "-C", repo, "config", "user.name", "LocalUser"], check=True, capture_output=True)
            subprocess.run(["git", "-C", repo, "config", "user.email", "local@example.com"], check=True, capture_output=True)

            def fake_run(cmd, cwd=None, timeout=30, env=None):
                if "--global" in cmd:
                    return subprocess.CompletedProcess(cmd, 1, "", "")
                return subprocess.run(cmd, cwd=cwd, capture_output=True, text=True, encoding="utf-8")

            with mock.patch("identity.platform_compat.find_executable", return_value="git"), \
                 mock.patch("identity.platform_compat.run_utf8", side_effect=fake_run):
                info = identity.detect_git_identity([repo])
            self.assertEqual(info["git_name"], "LocalUser")
            self.assertEqual(info["git_email"], "local@example.com")

    def test_detect_jira_identity_200_and_401(self):
        mode = {"status": 200}

        class Handler(http.server.BaseHTTPRequestHandler):
            def do_GET(self):
                if mode["status"] == 200:
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json")
                    self.end_headers()
                    self.wfile.write(json.dumps({
                        "name": "zhangsan",
                        "displayName": "张三",
                        "emailAddress": "zhangsan@example.com",
                    }).encode("utf-8"))
                else:
                    self.send_response(401)
                    self.end_headers()

            def log_message(self, format, *args):
                return

        srv = http.server.HTTPServer(("127.0.0.1", 0), Handler)
        base = f"http://127.0.0.1:{srv.server_address[1]}"
        t = threading.Thread(target=srv.serve_forever, daemon=True)
        t.start()
        try:
            ok = identity.detect_jira_identity(base, "secret-tok")
            self.assertTrue(ok["ok"])
            self.assertEqual(ok["display_name"], "张三")
            self.assertEqual(ok["name"], "zhangsan")

            mode["status"] = 401
            fail = identity.detect_jira_identity(base, "bad-tok")
            self.assertFalse(fail["ok"])
            self.assertNotIn("bad-tok", fail.get("error", ""))
        finally:
            srv.shutdown()
            srv.server_close()

    def test_refresh_profile_preserves_aliases_and_no_secrets(self):
        with tempfile.TemporaryDirectory() as tmp:
            p = os.path.join(tmp, "profile.json")
            identity.save_profile(p, {"aliases": ["老张", "San"], "inferred_profile": "偏资源"})
            with mock.patch("identity.detect_dws_identity", return_value={"authenticated": True, "user_name": "张三", "user_id": "u1", "corp_id": "c1", "corp_name": "Co"}), \
                 mock.patch("identity.jobtitle.detect_self", return_value={"title": "系统策划", "dept_name": "策划"}), \
                 mock.patch("identity.detect_git_identity", return_value={"git_name": "zhangsan", "git_email": "zs@example.com"}), \
                 mock.patch("identity.detect_jira_identity", return_value={"ok": True, "name": "zhang.san", "display_name": "张三(Jira)", "email": "zs@example.com"}):
                prof = identity.refresh_profile(p, jira_base="https://jira.example.com", jira_token="SUPER_SECRET_TOKEN")
            self.assertEqual(prof["aliases"], ["老张", "San"])
            self.assertEqual(prof["user_name"], "张三")
            self.assertEqual((prof["title"], prof["dept_name"]), ("系统策划", "策划"))
            self.assertEqual(prof["git_name"], "zhangsan")
            self.assertEqual(prof["jira_display_name"], "张三(Jira)")
            raw = open(p, encoding="utf-8").read()
            self.assertNotIn("SUPER_SECRET_TOKEN", raw)

    def test_is_me_author_matches_only_self(self):
        prof = {
            "user_name": "张三",
            "git_name": "zhangsan",
            "git_email": "zs@example.com",
            "jira_username": "zhang.san",
            "jira_display_name": "张三",
            "aliases": ["老张"],
        }
        self.assertTrue(identity.is_me_author("张三", prof))
        self.assertTrue(identity.is_me_author("zhangsan <zs@example.com>", prof))
        self.assertTrue(identity.is_me_author("老张", prof))
        self.assertFalse(identity.is_me_author("李四 <lisi@example.com>", prof))
        self.assertFalse(identity.is_me_author("", prof))


if __name__ == "__main__":
    unittest.main()
