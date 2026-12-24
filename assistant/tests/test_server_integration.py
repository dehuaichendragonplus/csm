import http.server
import json
import os
import subprocess
import sys
import tempfile
import threading
import unittest
import urllib.error
import urllib.request

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "dashboard")))


def _http_json(url: str, method: str = "GET", body: dict | None = None):
    data = json.dumps(body).encode("utf-8") if body is not None else None
    headers = {"Content-Type": "application/json"} if data is not None else {}
    req = urllib.request.Request(url, data=data, method=method, headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=10) as r:
            return r.status, json.loads(r.read().decode("utf-8"))
    except urllib.error.HTTPError as ex:
        raw = ex.read().decode("utf-8")
        return ex.code, json.loads(raw) if raw else {}


class TestServerIntegration(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        cls.data_dir = os.path.join(cls.tmp.name, "data")
        cls.scan_root = os.path.join(cls.tmp.name, "workspace")
        cls.demo_repo = os.path.join(cls.scan_root, "SampleGame")
        os.makedirs(cls.demo_repo, exist_ok=True)
        subprocess.run(["git", "init", cls.demo_repo], check=True, capture_output=True)
        subprocess.run(["git", "-C", cls.demo_repo, "config", "user.name", "Tester"], check=True, capture_output=True)
        subprocess.run(["git", "-C", cls.demo_repo, "config", "user.email", "t@example.com"], check=True, capture_output=True)
        with open(os.path.join(cls.demo_repo, "main.cs"), "w", encoding="utf-8") as f:
            f.write("// demo\n")
        subprocess.run(["git", "-C", cls.demo_repo, "add", "main.cs"], check=True, capture_output=True)
        subprocess.run(["git", "-C", cls.demo_repo, "commit", "-m", "init"], check=True, capture_output=True)

        os.environ["CSM_ASSISTANT_DATA"] = cls.data_dir
        os.environ["JIRA_API_TOKEN"] = "SUPER_SECRET_JIRA_TOKEN_DO_NOT_LEAK"
        import importlib
        import server as srv_mod
        cls.srv_mod = importlib.reload(srv_mod)
        cls.httpd = http.server.ThreadingHTTPServer(("127.0.0.1", 0), cls.srv_mod.Handler)
        cls.base = f"http://127.0.0.1:{cls.httpd.server_address[1]}"
        cls.thread = threading.Thread(target=cls.httpd.serve_forever, daemon=True)
        cls.thread.start()

    @classmethod
    def tearDownClass(cls):
        cls.httpd.shutdown()
        cls.httpd.server_close()
        os.environ.pop("JIRA_API_TOKEN", None)
        os.environ.pop("CSM_ASSISTANT_DATA", None)
        cls.tmp.cleanup()

    def test_projects_seed_and_crud_never_deletes_disk(self):
        code, initial = _http_json(f"{self.base}/api/projects")
        self.assertEqual(code, 200)
        self.assertTrue(initial["projects"])
        # 模板不含个人绝对路径
        self.assertNotIn("/Volumes/Work", json.dumps(initial, ensure_ascii=False))

        # POST 新增
        code, created = _http_json(f"{self.base}/api/projects", "POST", {
            "name": "TempTestProj",
            "jira": "TTP",
            "aliases": ["temptest"],
            "repos": [{"path": self.demo_repo, "type": "code", "label": "主工程"}],
        })
        self.assertEqual(code, 200)
        self.assertTrue(created["ok"])

        # PUT 更新
        code, updated = _http_json(f"{self.base}/api/projects/TempTestProj", "PUT", {
            "jira": "TTP2",
            "repos": [{"path": self.demo_repo, "type": "art", "label": "改后标签"}],
        })
        self.assertEqual(code, 200)
        proj = next(p for p in updated["projects"] if p["name"] == "TempTestProj")
        self.assertEqual(proj["jira"], "TTP2")
        self.assertEqual(proj["repos"][0]["type"], "art")

        # DELETE 仅删配置，不动磁盘目录
        code, deleted = _http_json(f"{self.base}/api/projects/TempTestProj", "DELETE")
        self.assertEqual(code, 200)
        self.assertFalse(any(p["name"] == "TempTestProj" for p in deleted["projects"]))
        self.assertTrue(os.path.isdir(self.demo_repo))

    def test_jira_key_and_aliases_editable_after_repo_linked(self):
        srv = self.srv_mod
        code, _ = _http_json(f"{self.base}/api/projects", "POST", {
            "name": "EditKeyProj",
            "jira": "EKP",
            "aliases": ["editkey"],
            "repos": [{"path": self.demo_repo, "type": "code", "label": "主工程"}],
        })
        self.assertEqual(code, 200)
        try:
            # 只改 Jira Key 和别名，不带 repos：已关联的仓库原样保留
            srv._jira_wake.clear()
            code, updated = _http_json(f"{self.base}/api/projects/EditKeyProj", "PUT", {
                "jira": "EKP2",
                "aliases": ["editkey", "改名后的别名"],
            })
            self.assertEqual(code, 200)
            proj = next(p for p in updated["projects"] if p["name"] == "EditKeyProj")
            self.assertEqual(proj["jira"], "EKP2")
            self.assertEqual(proj["aliases"], ["editkey", "改名后的别名"])
            self.assertEqual(len(proj["repos"]), 1)
            self.assertEqual(srv.project_of("EKP2-12 崩溃"), "EditKeyProj")
            self.assertEqual(srv.project_of("改名后的别名 出包了"), "EditKeyProj")
            self.assertEqual(srv.project_of("EKP-12 崩溃"), "")
            self.assertTrue(srv._jira_wake.is_set(), "改了 Jira Key 应立即唤醒 Jira 刷新")

            # 只动仓库设置不影响工单归属，不该白白触发一轮 Jira 查询
            srv._jira_wake.clear()
            code, _ = _http_json(f"{self.base}/api/projects/EditKeyProj", "PUT", {
                "repos": [{"path": self.demo_repo, "type": "art", "label": "主工程"}],
            })
            self.assertEqual(code, 200)
            self.assertFalse(srv._jira_wake.is_set())

            # Jira Key 和别名都可以清空
            code, cleared = _http_json(f"{self.base}/api/projects/EditKeyProj", "PUT", {"jira": "", "aliases": []})
            self.assertEqual(code, 200)
            proj = next(p for p in cleared["projects"] if p["name"] == "EditKeyProj")
            self.assertEqual((proj["jira"], proj["aliases"]), ("", []))
            self.assertEqual(srv.project_of("EKP2-12 崩溃"), "")
        finally:
            _http_json(f"{self.base}/api/projects/EditKeyProj", "DELETE")

    def test_jira_keys_revalidated_when_configured_keys_change(self):
        from unittest import mock
        srv = self.srv_mod
        calls = []

        def fake_valid():
            calls.append(1)
            return [p["jira"] for p in srv.CFG["projects"] if p.get("jira")]

        saved = list(srv.CFG["projects"])
        try:
            with mock.patch.object(srv, "jira_valid_keys", fake_valid), \
                    mock.patch.dict(srv._jira_keys, {"of": None, "ok": []}):
                srv.CFG["projects"] = [{"name": "A", "jira": "AAA", "aliases": []}]
                self.assertEqual(srv.jira_keys(), ["AAA"])
                self.assertEqual(srv.jira_keys(), ["AAA"])
                self.assertEqual(len(calls), 1, "key 没变时沿用上次的校验结果")
                srv.CFG["projects"][0]["jira"] = "BBB"
                self.assertEqual(srv.jira_keys(), ["BBB"])
                self.assertEqual(len(calls), 2, "改了 Jira Key 要重新校验，不能一直用启动时的旧 key")
        finally:
            srv.CFG["projects"] = saved

    def test_discover_scan_and_apply_respects_ignored(self):
        code, scanned = _http_json(f"{self.base}/api/projects/discover/scan", "POST", {
            "roots": [self.scan_root],
            "use_ai": False,
        })
        self.assertEqual(code, 200)
        self.assertTrue(any(g["name"] == "SampleGame" for g in scanned["groups"]))

        code, applied = _http_json(f"{self.base}/api/projects/discover/apply", "POST", {
            "selected": [],
            "ignored_paths": [self.demo_repo],
        })
        self.assertEqual(code, 200)

        code, rescanned = _http_json(f"{self.base}/api/projects/discover/scan", "POST", {
            "roots": [self.scan_root],
            "use_ai": False,
        })
        self.assertEqual(code, 200)
        found_paths = [r["path"] for g in rescanned["groups"] for r in g["repos"]]
        self.assertNotIn(os.path.abspath(self.demo_repo), found_paths)

    def test_identity_and_env_status_never_leak_token(self):
        code, saved = _http_json(f"{self.base}/api/identity", "POST", {"aliases": ["测试花名"]})
        self.assertEqual(code, 200)
        self.assertEqual(saved["profile"]["aliases"], ["测试花名"])
        self.assertNotIn("SUPER_SECRET_JIRA_TOKEN_DO_NOT_LEAK", json.dumps(saved, ensure_ascii=False))

        code, env_st = _http_json(f"{self.base}/api/env/status")
        self.assertEqual(code, 200)
        self.assertIn("cli", env_st)
        self.assertIn("jenkins", env_st)
        self.assertIn(env_st["jenkins"]["mode"], ("full", "readonly"))
        self.assertNotIn("SUPER_SECRET_JIRA_TOKEN_DO_NOT_LEAK", json.dumps(env_st, ensure_ascii=False))

        code, cleared_dws = _http_json(f"{self.base}/api/identity", "POST", {"clear": "dws"})
        self.assertEqual(code, 200)
        self.assertFalse(cleared_dws["profile"]["dws_authenticated"])
        self.assertEqual(cleared_dws["profile"]["user_name"], "")

        code, cleared_jira = _http_json(f"{self.base}/api/identity", "POST", {"clear": "jira"})
        self.assertEqual(code, 200)
        self.assertEqual(cleared_jira["profile"]["jira_username"], "")

    def test_jira_verify_blocks_ssrf_and_cross_origin_secret_fallback(self):
        code, bad_scheme = _http_json(f"{self.base}/api/jira/verify", "POST", {
            "jira_base": "file:///etc/passwd",
            "token": "abc",
        })
        self.assertEqual(code, 400)
        code, cross_origin = _http_json(f"{self.base}/api/jira/verify", "POST", {
            "jira_base": "https://evil.example.com",
            "token": "",
        })
        self.assertEqual(code, 400)

    def test_diff_text_blocks_path_traversal_and_child_env_strips_secrets(self):
        import agent
        import autorun
        self.assertEqual(autorun.diff_text("../../etc/passwd"), "")
        self.assertEqual(autorun.diff_text("a/b"), "")
        env = agent.child_env()
        self.assertNotIn("JIRA_API_TOKEN", env)

    def test_host_header_and_no_hardcoded_author(self):
        import refine
        refine._me = []
        self.assertEqual(refine.my_aliases(), [])
        self.assertFalse(self.srv_mod.build_assigned({"by": "陈德怀"}))
        req = urllib.request.Request(f"{self.base}/api/env/status", headers={"Host": "evil.example.com"})
        try:
            urllib.request.urlopen(req, timeout=5)
            self.fail("expected 403 for evil Host header")
        except urllib.error.HTTPError as ex:
            self.assertEqual(ex.code, 403)

    def test_widget_route_returns_404_not_500(self):
        code, _ = _http_json(f"{self.base}/widget")
        self.assertEqual(code, 404)


if __name__ == "__main__":
    unittest.main()
