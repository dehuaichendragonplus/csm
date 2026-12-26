"""gm_mcp 离线单元测试：OAuth PKCE/DCR、Token 刷新、Streamable HTTP SSE/JSON、严格禁止 apply 重试。"""
import base64
import hashlib
import json
import os
import stat
import sys
import tempfile
import time
import unittest
import urllib.parse
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "dashboard"))
import gm_mcp


class TestGmMcp(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.auth_file = os.path.join(self.tmp.name, "gm_prod_auth.json")
        self.calls = []
        self.responder = lambda m, u, h, b, t: (200, {"content-type": "application/json"}, b"{}")

        def fake_http(method, url, headers=None, body=None, timeout=30):
            self.calls.append((method, url, dict(headers or {}), body))
            return self.responder(method, url, headers or {}, body, timeout)

        self.patches = [
            mock.patch.object(gm_mcp, "AUTH_FILE", self.auth_file),
            mock.patch.object(gm_mcp, "_http_request", side_effect=fake_http),
        ]
        for p in self.patches:
            p.start()
        gm_mcp.reset_runtime_cache()

    def tearDown(self):
        for p in reversed(self.patches):
            p.stop()
        gm_mcp.reset_runtime_cache()
        self.tmp.cleanup()

    def _seed_auth(self, expires_delta=3600, refresh_token="rt_1", access_token="at_1"):
        gm_mcp._save_auth({
            "client_id": "cid_1",
            "redirect_uri": "http://127.0.0.1:8787/api/gm/oauth/callback",
            "access_token": access_token,
            "refresh_token": refresh_token,
            "expires_at": int(time.time() + expires_delta),
            "scope": "gm-mcp-prod",
        })

    def test_oauth_pkce_dcr_and_file_mode(self):
        def resp(method, url, headers, body, timeout):
            if url.endswith("/.well-known/oauth-authorization-server"):
                return 200, {}, json.dumps({
                    "authorization_endpoint": "https://sso.test/auth",
                    "token_endpoint": "https://sso.test/token",
                    "registration_endpoint": "https://sso.test/register",
                }).encode()
            if url == "https://sso.test/register":
                return 201, {}, json.dumps({"client_id": "dyn_cid"}).encode()
            if url == "https://sso.test/token":
                return 200, {}, json.dumps({
                    "access_token": "tok_secret_xyz",
                    "refresh_token": "ref_secret_abc",
                    "expires_in": 1800,
                    "scope": "gm-mcp-prod",
                }).encode()
            return 404, {}, b""

        self.responder = resp
        res = gm_mcp.start_oauth("http://127.0.0.1:8787/api/gm/oauth/callback")
        self.assertTrue(res["ok"])
        parsed = urllib.parse.urlparse(res["auth_url"])
        qs = urllib.parse.parse_qs(parsed.query)
        self.assertEqual(qs["client_id"][0], "dyn_cid")
        self.assertEqual(qs["code_challenge_method"][0], "S256")
        self.assertEqual(qs["scope"][0], "gm-mcp-prod")
        state = qs["state"][0]

        st = gm_mcp.finish_oauth("code_123", state)
        self.assertTrue(st["auth_ok"])
        # 绝不泄露任何 token
        raw_st = json.dumps(st)
        self.assertNotIn("tok_secret_xyz", raw_st)
        self.assertNotIn("ref_secret_abc", raw_st)

        # 验证 PKCE code_verifier 与 challenge 匹配
        token_calls = [c for c in self.calls if c[1] == "https://sso.test/token"]
        self.assertEqual(len(token_calls), 1)
        form = urllib.parse.parse_qs(token_calls[0][3])
        verifier = form["code_verifier"][0]
        expected = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()
        self.assertEqual(expected, qs["code_challenge"][0])

        # 验证文件权限 0600
        mode = stat.S_IMODE(os.stat(self.auth_file).st_mode)
        self.assertEqual(mode, 0o600)

        # state 一次性使用，重放必须失败
        with self.assertRaises(gm_mcp.GmMcpError):
            gm_mcp.finish_oauth("code_123", state)

    def test_streamable_http_sse_and_json_parsing(self):
        self._seed_auth()

        def resp(method, url, headers, body, timeout):
            payload = json.loads(body)
            m = payload.get("method")
            if m == "initialize":
                return 200, {"content-type": "application/json", "mcp-session-id": "sid_1"}, json.dumps({
                    "jsonrpc": "2.0", "id": payload["id"], "result": {"protocolVersion": "2025-03-26"}
                }).encode()
            if m == "notifications/initialized":
                return 202, {}, b""
            if m == "tools/call":
                sse = (
                    "event: message\n"
                    f"data: {json.dumps({'jsonrpc': '2.0', 'id': payload['id'], 'result': {'content': [{'type': 'text', 'text': json.dumps([{'app': 'bubble_word3'}])}]}})}\n\n"
                )
                return 200, {"content-type": "text/event-stream"}, sse.encode()
            return 404, {}, b""

        self.responder = resp
        apps = gm_mcp.list_my_apps()
        self.assertEqual(apps, [{"app": "bubble_word3"}])

    def test_auto_refresh_on_expiry_and_401(self):
        self._seed_auth(expires_delta=10, access_token="old_at", refresh_token="rt_good")

        def resp(method, url, headers, body, timeout):
            if url.endswith("/.well-known/oauth-authorization-server"):
                return 200, {}, json.dumps({
                    "authorization_endpoint": "https://sso.test/auth",
                    "token_endpoint": "https://sso.test/token",
                }).encode()
            if url == "https://sso.test/token":
                return 200, {}, json.dumps({"access_token": "new_at", "expires_in": 3600}).encode()
            payload = json.loads(body)
            if payload.get("method") == "initialize":
                self.assertEqual(headers.get("Authorization"), "Bearer new_at")
                return 200, {"content-type": "application/json", "mcp-session-id": "s1"}, json.dumps({
                    "jsonrpc": "2.0", "id": payload["id"], "result": {}
                }).encode()
            if payload.get("method") == "notifications/initialized":
                return 202, {}, b""
            return 200, {"content-type": "application/json"}, json.dumps({
                "jsonrpc": "2.0", "id": payload["id"],
                "result": {"content": [{"type": "text", "text": '{"items": []}'}]},
            }).encode()

        self.responder = resp
        out = gm_mcp.list_resource_publishes("bubble_word3", status=0)
        self.assertEqual(out, {"items": []})
        self.assertEqual(gm_mcp._load_auth()["access_token"], "new_at")

    def test_apply_never_retries_on_failure(self):
        self._seed_auth()
        apply_calls = 0

        def resp(method, url, headers, body, timeout):
            nonlocal apply_calls
            payload = json.loads(body)
            m = payload.get("method")
            if m == "initialize":
                return 200, {"content-type": "application/json", "mcp-session-id": "s1"}, json.dumps({
                    "jsonrpc": "2.0", "id": payload["id"], "result": {}
                }).encode()
            if m == "notifications/initialized":
                return 202, {}, b""
            if m == "tools/call":
                apply_calls += 1
                return 500, {"content-type": "text/plain"}, b"boom"
            return 404, {}, b""

        self.responder = resp
        with self.assertRaises(gm_mcp.GmMcpError):
            gm_mcp.apply_resource_publish_change("plan_abc")
        self.assertEqual(apply_calls, 1)

    def test_validation_and_session_reinit(self):
        self._seed_auth()
        with self.assertRaises(ValueError):
            gm_mcp.preview_resource_publish_action("app", "id1", "bad_action")
        with self.assertRaises(ValueError):
            gm_mcp.preview_resource_publish_action("app", "id1", "approve", remark="x" * 201)
        with self.assertRaises(ValueError):
            gm_mcp.apply_resource_publish_change("")

        seen = {"init": 0, "call": 0}

        def resp(method, url, headers, body, timeout):
            payload = json.loads(body)
            m = payload.get("method")
            if m == "initialize":
                seen["init"] += 1
                return 200, {"content-type": "application/json", "mcp-session-id": f"s{seen['init']}"}, json.dumps({
                    "jsonrpc": "2.0", "id": payload["id"], "result": {}
                }).encode()
            if m == "notifications/initialized":
                return 202, {}, b""
            seen["call"] += 1
            if seen["call"] == 1:
                return 404, {}, b"session expired"
            return 200, {"content-type": "application/json"}, json.dumps({
                "jsonrpc": "2.0", "id": payload["id"],
                "result": {"content": [{"type": "text", "text": '{"ok": true}'}]},
            }).encode()

        self.responder = resp
        out = gm_mcp.check_resource_publish_progress("app", "id1")
        self.assertEqual(out, {"ok": True})
        self.assertEqual(seen["init"], 2)


if __name__ == "__main__":
    unittest.main()
