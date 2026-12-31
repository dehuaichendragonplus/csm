"""assistant/gateway 独立性与核心行为单元测试（纯本地，无线上调用）。"""
import ast
import base64
import hashlib
import hmac
import json
import os
import re
import sys
import tempfile
import threading
import time
import unittest
import urllib.parse

ASSISTANT_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ASSISTANT_DIR not in sys.path:
    sys.path.insert(0, ASSISTANT_DIR)

from gateway import (  # noqa: E402
    GatewayMessage,
    GatewayService,
    OutboundResult,
    WebhookOutbound,
    config as cfg_mod,
    formatter,
    router,
)
from gateway import __main__ as gw_main  # noqa: E402
from gateway.executor import ExecutionResult, parse_structured_tail  # noqa: E402
from gateway.transport import (  # noqa: E402
    build_signed_webhook_url,
    parse_dws_messages,
    parse_timestamp,
)


class FakeInbound:
    def __init__(self, batches=None):
        self.batches = list(batches or [])
        self.idx = 0

    def fetch(self):
        if self.idx < len(self.batches):
            item = self.batches[self.idx]
            self.idx += 1
            return item
        return True, [], ""


class FakeOutbound:
    def __init__(self):
        self.sent = []
        self._lock = threading.Lock()

    def send(self, title, markdown, *, reply_to=""):
        with self._lock:
            mid = f"out_{len(self.sent) + 1}"
            self.sent.append({"title": title, "markdown": markdown, "reply_to": reply_to, "mid": mid})
        return OutboundResult(ok=True, sent_count=1, message_ids=[mid])


class FakeExecutor:
    def __init__(self, results=None):
        self.results = list(results or [])
        self.calls = []
        self.cancelled = []
        self._lock = threading.Lock()

    def available(self):
        return True, "/fake/claude"

    def cancel(self, task_id):
        self.cancelled.append(task_id)
        return True

    def run(self, prompt, **kwargs):
        with self._lock:
            self.calls.append({"prompt": prompt, **kwargs})
            if self.results:
                return self.results.pop(0)
        return ExecutionResult(ok=True, text="收到回复", session_id="sess_default", duration_sec=0.2, cost_usd=0.001)


class DecouplingTests(unittest.TestCase):
    def test_gateway_has_no_csm_or_dashboard_imports(self):
        gw_dir = os.path.join(ASSISTANT_DIR, "gateway")
        forbidden = {
            "server",
            "autorun",
            "agent",
            "platform_compat",
            "cardapprove",
            "reply",
            "favorites",
            "gm_review",
            "gm_mcp",
            "discovery",
            "identity",
        }
        for fname in os.listdir(gw_dir):
            if not fname.endswith(".py"):
                continue
            path = os.path.join(gw_dir, fname)
            with open(path, encoding="utf-8") as f:
                tree = ast.parse(f.read(), filename=path)
            for node in ast.walk(tree):
                if isinstance(node, ast.Import):
                    for alias in node.names:
                        top = alias.name.split(".")[0]
                        self.assertNotIn(top, forbidden, f"{fname} 不应依赖 {alias.name}")
                elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
                    top = node.module.split(".")[0]
                    self.assertNotIn(top, forbidden, f"{fname} 不应依赖 {node.module}")


class ConfigAndMaskingTests(unittest.TestCase):
    def test_secret_preserve_and_masking(self):
        cur = cfg_mod.normalize_config(
            {
                "group_id": "cid123",
                "webhook_url": "https://oapi.dingtalk.com/robot/send?access_token=abcdef1234567890",
                "webhook_secret": "SEC1234567890abcdef",
            }
        )
        # 留空默认保留旧密钥和已绑定群
        updated = cfg_mod.merge_config_patch(
            cur,
            {"poll_interval_sec": 6, "webhook_url": "", "webhook_secret": "", "group_id": "", "group_name": ""},
        )
        self.assertEqual(updated["poll_interval_sec"], 6)
        self.assertEqual(updated["group_id"], "cid123")
        self.assertEqual(updated["webhook_url"], cur["webhook_url"])
        self.assertEqual(updated["webhook_secret"], cur["webhook_secret"])

        pub = cfg_mod.public_config(updated)
        self.assertNotIn("webhook_url", pub)
        self.assertNotIn("webhook_secret", pub)
        self.assertTrue(pub["has_webhook_url"])
        self.assertTrue(pub["has_webhook_secret"])
        self.assertNotIn("abcdef1234567890", pub["webhook_url_masked"])
        self.assertNotIn("SEC1234567890abcdef", pub["webhook_secret_masked"])

        # 显式清除
        cleared = cfg_mod.merge_config_patch(updated, {"clear_webhook_secret": True})
        self.assertEqual(cleared["webhook_secret"], "")

    def test_effort_config_normalization_and_status(self):
        cfg = cfg_mod.normalize_config({"default_model": "opus", "default_effort": "high", "task_effort": "invalid", "permission_mode": "auto"})
        self.assertEqual(cfg["default_effort"], "high")
        self.assertEqual(cfg["task_effort"], "high")
        self.assertEqual(cfg["permission_mode"], "auto")
        st = router.format_status(running=False, cfg=cfg, active_session=None, tasks=[])
        self.assertIn("思考度：`high`", st)
        self.assertIn("自动模式", st)
        cfg_bad = cfg_mod.normalize_config({"permission_mode": "bogus"})
        self.assertEqual(cfg_bad["permission_mode"], "acceptEdits")


class FormatterAndWebhookTests(unittest.TestCase):
    def test_split_markdown_preserves_code_fences_and_keyword(self):
        code_lines = "\n".join(f"print({i})" for i in range(120))
        md = f"说明开头\n```python\n{code_lines}\n```\n结尾"
        chunks = formatter.split_markdown(md, max_bytes=450, keyword="Claude")
        self.assertGreater(len(chunks), 1)
        for ch in chunks:
            self.assertIn("Claude", ch)
            # 每片代码块围栏成对闭合
            self.assertEqual(ch.count("```") % 2, 0, f"代码块未闭合: {ch}")

    def test_rate_limiter_throttles_when_full(self):
        now = [0.0]
        sleeps = []

        def fake_clock():
            return now[0]

        def fake_sleep(dt):
            sleeps.append(dt)
            now[0] += dt

        limiter = formatter.RateLimiter(2, clock=fake_clock, sleep=fake_sleep)
        limiter.acquire()
        limiter.acquire()
        limiter.acquire()
        self.assertEqual(len(sleeps), 1)
        self.assertGreaterEqual(sleeps[0], 59.0)

    def test_signed_webhook_url_matches_hmac_sha256(self):
        ts_ms = 1700000000000
        secret = "SECtestsecret"
        url = build_signed_webhook_url("my_token_123", secret, timestamp_ms=ts_ms)
        parsed = urllib.parse.urlsplit(url)
        qs = urllib.parse.parse_qs(parsed.query)
        self.assertEqual(qs["access_token"], ["my_token_123"])
        self.assertEqual(qs["timestamp"], [str(ts_ms)])
        expected = base64.b64encode(
            hmac.new(secret.encode("utf-8"), f"{ts_ms}\n{secret}".encode("utf-8"), hashlib.sha256).digest()
        ).decode("ascii")
        self.assertEqual(qs["sign"], [expected])

    def test_webhook_outbound_posts_markdown_and_keyword(self):
        captured = []

        def fake_post(url, body_bytes):
            captured.append((url, json.loads(body_bytes.decode("utf-8"))))
            return 200, json.dumps({"errcode": 0, "errmsg": "ok"})

        ob = WebhookOutbound(
            "tok123",
            secret="SECabc",
            keyword="助手",
            http_post=fake_post,
            limiter=formatter.RateLimiter(20),
        )
        res = ob.send("完成", "任务处理好了")
        self.assertTrue(res.ok)
        self.assertEqual(res.sent_count, 1)
        self.assertIn("助手", captured[0][1]["markdown"]["text"])
        self.assertIn("助手", captured[0][1]["markdown"]["title"])

    def test_webhook_outbound_mentions_user_when_enabled(self):
        captured = []

        def fake_post(url, body_bytes):
            captured.append(json.loads(body_bytes.decode("utf-8")))
            return 200, json.dumps({"errcode": 0, "errmsg": "ok"})

        ob = WebhookOutbound(
            "tok123",
            keyword="Claude",
            at_user_ids=["26370134"],
            http_post=fake_post,
            limiter=formatter.RateLimiter(20),
        )
        res = ob.send("完成", "处理完成", mention=True)
        self.assertTrue(res.ok)
        self.assertEqual(captured[0]["at"]["atUserIds"], ["26370134"])
        self.assertIn("@26370134", captured[0]["markdown"]["text"])


class TransportAndRouterTests(unittest.TestCase):
    def test_parse_dws_messages_and_timestamps(self):
        ts, s = parse_timestamp(1700000000000)
        self.assertAlmostEqual(ts, 1700000000.0, places=1)
        self.assertTrue(s)

        payload = {
            "messages": [
                {
                    "messageId": "m2",
                    "senderId": "u1",
                    "sender": "张三",
                    "text": "追问 #gw-a1b2",
                    "createTime": "2026-12-26 12:05:00",
                    "quotedMessage": {"messageId": "m0", "text": "[#gw-a1b2] 上一轮结果"},
                },
                {
                    "messageId": "m1",
                    "senderId": "u1",
                    "sender": "张三",
                    "text": "你好",
                    "createTime": "2026-12-26 12:00:00",
                },
            ]
        }
        msgs = parse_dws_messages(payload, default_group_id="cid1")
        self.assertEqual([m.message_id for m in msgs], ["m1", "m2"])
        self.assertEqual(msgs[1].quoted_message_id, "m0")
        self.assertEqual(router.extract_ref_tag(msgs[1].quoted_text), "gw-a1b2")

    def test_command_parsing_and_prefix(self):
        self.assertEqual(router.parse_command("/task 修 bug").name, "task")
        self.assertEqual(router.parse_command("/task 修 bug").arg, "修 bug")
        self.assertEqual(router.parse_command("/reset").name, "new")
        self.assertEqual(router.parse_command("/clear").name, "clear")
        self.assertEqual(router.parse_command("/effort high").name, "effort")
        self.assertEqual(router.parse_command("/effort high").arg, "high")
        self.assertIsNone(router.parse_command("普通聊天"))
        self.assertTrue(router.is_claude_slash_command("/compact"))
        self.assertTrue(router.is_claude_slash_command("/review src/"))
        self.assertTrue(router.is_claude_slash_command("/plugin:skill arg"))
        self.assertFalse(router.is_claude_slash_command("/Volumes/Work/MyProject"))
        self.assertEqual(router.strip_prefix("@ai /status", "@ai"), (True, "/status"))
        self.assertEqual(router.strip_prefix("随便聊聊", "@ai"), (False, "随便聊聊"))

    def test_parse_structured_tail(self):
        text = '分析完毕。\n```json\n{"status":"need_info","summary":"需确认分支","questions":["合到哪个分支？"]}\n```'
        parsed = parse_structured_tail(text)
        self.assertEqual(parsed["status"], "need_info")
        self.assertEqual(parsed["questions"], ["合到哪个分支？"])

    def test_media_extract_strip_and_safe_resolve(self):
        from gateway import media as gw_media

        raw = {
            "messageType": "image",
            "resourceRefs": [
                {"resourceId": "$orig_id", "resourceIdType": "mediaId"},
                {"resourceId": "@thumb_id", "resourceIdType": "mediaId", "contentType": "image"},
            ],
        }
        refs = gw_media.extract_images("[图片消息](mediaId=$orig_id)", raw)
        self.assertEqual(len(refs), 1)
        self.assertEqual(refs[0]["media_id"], "$orig_id")
        self.assertEqual(gw_media.strip_media_hints("看下 [图片消息](mediaId=$abc123)"), "看下 [图片]")
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            fp, _ = gw_media.resolve_cached_file(tmp, "../../etc/passwd")
            self.assertIsNone(fp)
            cdir = gw_media.cache_dir(tmp)
            os.makedirs(cdir, exist_ok=True)
            name = "0123456789abcdef0123.png"
            with open(os.path.join(cdir, name), "wb") as f:
                f.write(b"\x89PNG\r\n\x1a\n")
            fp2, ctype = gw_media.resolve_cached_file(tmp, name)
            self.assertTrue(fp2 and fp2.endswith(name))
            self.assertEqual(ctype, "image/png")


class GatewayServiceTests(unittest.TestCase):
    def _make_service(self, tmp, batches, executor=None, cfg_patch=None):
        inbound = FakeInbound(batches)
        outbound = FakeOutbound()
        ex = executor or FakeExecutor()
        svc = GatewayService(
            tmp,
            inbound=inbound,
            outbound=outbound,
            executor=ex,
            owner_loader=lambda _bin: {"user_id": "owner_1", "user_name": "主人"},
        )
        base = {
            "group_id": "cid_gw",
            "group_name": "Claude 助手群",
            "sender_mode": "webhook",
            "bot_name": "ClaudeBot",
            "allow_self": True,
            # 测试与本机环境隔离：不读取真实钉钉助手项目数据
            "project_sources": [],
            "scan_sibling_repos": False,
        }
        if cfg_patch:
            base.update(cfg_patch)
        svc.update_config(base)
        return svc, outbound, ex

    def _wait_until(self, pred, timeout=3.0):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if pred():
                return True
            time.sleep(0.02)
        return pred()

    def test_first_poll_seeds_cursor_without_replaying_history(self):
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            old_msg = GatewayMessage("m_old", "cid_gw", "owner_1", "主人", "历史消息", 100.0, "2026-12-26 10:00:00")
            new_msg = GatewayMessage("m_new", "cid_gw", "owner_1", "主人", "你好 Claude", 200.0, "2026-12-26 12:00:00")
            svc, ob, ex = self._make_service(tmp, [(True, [old_msg], ""), (True, [old_msg, new_msg], "")])

            svc.poll_once()
            self.assertEqual(len(ex.calls), 0)
            self.assertTrue(svc.store.initialized)

            svc.poll_once()
            self.assertTrue(self._wait_until(lambda: len(ob.sent) == 1))
            self.assertEqual(len(ex.calls), 1)
            self.assertIn("你好 Claude", ex.calls[0]["prompt"])
            self.assertEqual(ex.calls[0]["tool_mode"], "edit")

    def test_filters_unauthorized_bot_and_own_sent_echo(self):
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            echo_text = "这是助手刚发的回复"
            m_other = GatewayMessage("m1", "cid_gw", "stranger", "陌生人", "rm -rf", 201.0)
            m_bot = GatewayMessage("m2", "cid_gw", "bot", "ClaudeBot", "机器人的话", 202.0)
            m_echo = GatewayMessage("m3", "cid_gw", "owner_1", "主人", echo_text, 203.0)
            svc, ob, ex = self._make_service(tmp, [(True, [], ""), (True, [m_other, m_bot, m_echo], "")])

            svc.poll_once()
            svc.store.record_sent(text=echo_text)
            svc.poll_once()
            time.sleep(0.1)
            self.assertEqual(len(ex.calls), 0)
            self.assertEqual(len(ob.sent), 0)
            hist = svc.store.recent_history(10)
            self.assertTrue(any(h.get("event") == "ignored_unauthorized" for h in hist))

    def test_task_lifecycle_and_followup_by_tag(self):
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            ex = FakeExecutor(
                [
                    ExecutionResult(
                        ok=True,
                        text="需确认细节",
                        session_id="sess_task_1",
                        status="need_info",
                        summary="缺少目标分支",
                        questions=["改到 main 还是 dev？"],
                    ),
                    ExecutionResult(
                        ok=True,
                        text="已改完并验证",
                        session_id="sess_task_1",
                        status="done",
                        summary="已在 dev 分支完成修改",
                        changes=["foo.py"],
                    ),
                ]
            )
            m1 = GatewayMessage("m1", "cid_gw", "owner_1", "主人", "/task 修复登录超时", 200.0)
            svc, ob, _ = self._make_service(tmp, [(True, [], ""), (True, [m1], "")], executor=ex)

            svc.poll_once()
            svc.poll_once()
            self.assertTrue(self._wait_until(lambda: len(ob.sent) == 2))
            self.assertIn("需要确认", ob.sent[1]["markdown"])
            tid = svc.store.list_tasks(1)[0]["id"]

            # 模拟群里带 #gw-xxxx 继续回复回答问题
            m2 = GatewayMessage("m2", "cid_gw", "owner_1", "主人", f"#{tid} 改到 dev 分支", 210.0)
            svc.handle_message(m2, f"#{tid} 改到 dev 分支")
            self.assertTrue(self._wait_until(lambda: len(ob.sent) == 4))
            self.assertEqual(ex.calls[1]["session_id"], "sess_task_1")
            self.assertIn("任务完成", ob.sent[3]["markdown"])
            self.assertEqual(svc.store.get_task(tid)["status"], "done")

    def test_standalone_cli_init(self):
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            rc = gw_main.main(["--data", tmp, "--init"])
            self.assertEqual(rc, 0)
            self.assertTrue(os.path.isfile(os.path.join(tmp, "config.json")))

    def test_token_usage_recording_and_summary(self):
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            from gateway.executor import extract_tokens

            tok = extract_tokens(
                {
                    "usage": {
                        "input_tokens": 1200,
                        "output_tokens": 300,
                        "cache_creation_input_tokens": 500,
                        "cache_read_input_tokens": 4000,
                    }
                }
            )
            self.assertEqual(tok["total"], 6000)

            svc, _, _ = self._make_service(tmp, [(True, [], "")])
            svc.store.record_usage(tok, cost_usd=0.05, model="sonnet", date_str="2026-12-26")
            svc.store.record_usage(
                {"input": 100, "output": 50, "cache_create": 0, "cache_read": 0, "total": 150},
                cost_usd=0.01,
                model="opus",
                date_str="2026-12-26",
            )
            u = svc.store.usage_summary(date_str="2026-12-26")
            self.assertEqual(u["total"]["total"], 6150)
            self.assertEqual(u["today"]["calls"], 2)
            self.assertAlmostEqual(u["total"]["cost_usd"], 0.06, places=4)
            self.assertIn("sonnet", u["by_model"])
            self.assertIn("opus", u["by_model"])

            # 清空当前会话重置 session 桶，但不影响 today/total
            svc.store.clear_active_session()
            u2 = svc.store.usage_summary(date_str="2026-12-26")
            self.assertEqual(u2["session"]["total"], 0)
            self.assertEqual(u2["total"]["total"], 6150)

    def test_realtime_multi_message_steering_without_queuing(self):
        class FakeLiveSession:
            def __init__(self, on_result, on_session):
                self.sent = []
                self.stopped = False
                self._on_result = on_result
                self._on_session = on_session
                self._on_session("live_sess_1")

            def is_alive(self):
                return not self.stopped

            def matches(self, **_kwargs):
                return not self.stopped

            def send(self, prompt):
                self.sent.append(prompt)
                return True

            def stop(self):
                self.stopped = True

        class StreamingFakeExecutor:
            def __init__(self):
                self.sessions = []

            def available(self):
                return True, "/fake/claude"

            def cancel(self, _tid):
                return True

            def open_session(self, on_result=None, on_session=None, **_kwargs):
                s = FakeLiveSession(on_result, on_session)
                self.sessions.append(s)
                return s

        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            ex = StreamingFakeExecutor()
            svc, ob, _ = self._make_service(tmp, [(True, [], "")], executor=ex)
            m1 = GatewayMessage("m1", "cid_gw", "owner_1", "主人", "开始分析项目", 200.0)
            m2 = GatewayMessage("m2", "cid_gw", "owner_1", "主人", "补充：先看 backend 目录", 201.0)
            svc.handle_message(m1, "开始分析项目")
            self.assertTrue(self._wait_until(lambda: len(ex.sessions) == 1 and len(ex.sessions[0].sent) == 1))
            # 第一条还没返回 result 时，第二条必须立刻写入同一会话 stdin，不排队等待！
            svc.handle_message(m2, "补充：先看 backend 目录")
            self.assertTrue(self._wait_until(lambda: len(ex.sessions[0].sent) == 2))
            self.assertTrue(ex.sessions[0].sent[1].endswith("补充：先看 backend 目录"))
            self.assertIn("并入正在进行的任务", ex.sessions[0].sent[1])  # 任务进行中追加的话按纠正 / 补充注入
            # 默认关闭钉钉群进度刷屏，只发最终回复
            self.assertEqual(len(ob.sent), 0)

            # 依次回调两条 result
            ex.sessions[0]._on_result(ExecutionResult(ok=True, text="第一条完成", session_id="live_sess_1"))
            ex.sessions[0]._on_result(ExecutionResult(ok=True, text="已按补充优先看 backend", session_id="live_sess_1"))
            self.assertTrue(self._wait_until(lambda: svc.get_active_turn() is None))
            self.assertTrue(any("已按补充优先看 backend" in item["markdown"] for item in ob.sent))

    def test_send_from_ui_works_without_group_and_persists_messages(self):
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            ex = FakeExecutor([ExecutionResult(ok=True, text="本地回复 OK", session_id="s_ui")])
            svc = GatewayService(
                tmp,
                executor=ex,
                owner_loader=lambda _bin: {"user_id": "owner_1", "user_name": "主人"},
            )
            res = svc.send_from_ui("你好，测试本地对话", sync_to_group=True)
            self.assertTrue(res["ok"])
            self.assertFalse(res["synced"])
            self.assertTrue(self._wait_until(lambda: len(svc.store.list_messages(10)) == 2))
            msgs = svc.store.list_messages(10)
            self.assertEqual(msgs[0]["role"], "user")
            self.assertEqual(msgs[0]["source"], "ui")
            self.assertEqual(msgs[1]["role"], "assistant")
            self.assertIn("本地回复 OK", msgs[1]["text"])

            svc.store.clear_messages()
            self.assertEqual(svc.store.list_messages(10), [])

    def test_clear_and_passthrough_claude_slash_command(self):
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            ex = FakeExecutor([ExecutionResult(ok=True, text="上下文已压缩", session_id="s_cli")])
            svc, ob, _ = self._make_service(tmp, [(True, [], "")], executor=ex)
            m1 = GatewayMessage("m1", "cid_gw", "owner_1", "主人", "/compact", 200.0)
            svc.handle_message(m1, "/compact")
            self.assertTrue(self._wait_until(lambda: len(ex.calls) == 1))
            self.assertEqual(ex.calls[0]["prompt"], "/compact")

            svc.store.set_active_session("s_cli", tmp, "sonnet", turns=3)
            m2 = GatewayMessage("m2", "cid_gw", "owner_1", "主人", "/clear", 201.0)
            svc.handle_message(m2, "/clear")
            self.assertIsNone(svc.store.get_active_session())
            self.assertEqual(len(svc.store.list_messages(10)), 1)
            self.assertIn("已清空", svc.store.list_messages(10)[0]["text"])

            m3 = GatewayMessage("m3", "cid_gw", "owner_1", "主人", "/effort max", 202.0)
            svc.handle_message(m3, "/effort max")
            self.assertEqual(svc.get_config()["default_effort"], "max")

    def test_tables_to_lists_skips_code_fences(self):
        md = (
            "说明文字\n"
            "| 文件 | 改动 | 状态 |\n"
            "| --- | --- | --- |\n"
            "| server.py | 新增上传接口 | 完成 |\n"
            "| gateway.js | 支持粘贴截图 | 完成 |\n"
            "\n```md\n"
            "| a | b |\n"
            "| - | - |\n"
            "| 1 | 2 |\n"
            "```\n"
        )
        out = formatter.tables_to_lists(md)
        self.assertIn("**server.py**", out)
        self.assertIn("- 改动：新增上传接口", out)
        self.assertIn("- 状态：完成", out)
        self.assertIn("**gateway.js**", out)
        # 代码块里的管道表格必须原样保留
        self.assertIn("```md\n| a | b |\n| - | - |\n| 1 | 2 |\n```", out)

    def test_summarize_tool_use_and_live_activity(self):
        from gateway.executor import _summarize_tool_use

        self.assertEqual(_summarize_tool_use("Read", {"file_path": "/a/b/server.py"}), "Read server.py")
        self.assertEqual(_summarize_tool_use("Edit", {"path": "/x/gateway.js"}), "Edit gateway.js")
        self.assertTrue(_summarize_tool_use("Bash", {"command": "python3   -m   unittest"}).startswith("Bash python3 -m unittest"))
        self.assertEqual(_summarize_tool_use("Grep", {"pattern": "tables_to_lists"}), "Grep tables_to_lists")

        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            svc, _, _ = self._make_service(tmp, [(True, [], "")])
            with svc._state_lock:
                svc._active_turn = {"stage": "处理中", "steps": []}
            for i in range(8):
                svc._handle_live_activity(f"Read file_{i}.py")
            # 重复相邻步骤不重复追加
            svc._handle_live_activity("Read file_7.py")
            turn = svc.get_active_turn()
            self.assertEqual(len(turn["steps"]), 6)
            self.assertEqual(turn["steps"][-1], "Read file_7.py")
            self.assertEqual(turn["stage"], "Read file_7.py")

    def test_budget_warning_text_thresholds(self):
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            svc, _, _ = self._make_service(
                tmp,
                [(True, [], "")],
                cfg_patch={"cost_warn_usd": 1.0, "daily_warn_usd": 5.0, "context_warn_tokens": 100000},
            )
            low_res = ExecutionResult(ok=True, text="ok", cost_usd=0.2, tokens={"input": 100, "output": 50, "cache_create": 0, "cache_read": 0, "total": 150})
            self.assertEqual(svc._budget_warning_text(low_res, svc.get_config()), "")

            svc.store.record_usage({"input": 1, "output": 1, "cache_create": 0, "cache_read": 0, "total": 2}, cost_usd=6.0, model="opus")
            high_res = ExecutionResult(
                ok=True,
                text="ok",
                cost_usd=1.5,
                tokens={"input": 80000, "output": 5000, "cache_create": 0, "cache_read": 40000, "total": 125000},
            )
            warn = svc._budget_warning_text(high_res, svc.get_config())
            self.assertIn("单次消耗", warn)
            self.assertIn("125k tok", warn)
            self.assertIn("今日累计", warn)

    def test_save_uploaded_image_validation(self):
        from gateway import media as gw_media

        # 最小合法 PNG 头（1x1 透明 PNG）
        png_bytes = base64.b64decode(
            "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNk+A8AAQUBAScY42YAAAAASUVORK5CYII="
        )
        data_url = "data:image/png;base64," + base64.b64encode(png_bytes).decode("ascii")
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            ok, name, err = gw_media.save_uploaded_image(tmp, data_base64=data_url, filename="shot.png")
            self.assertTrue(ok, err)
            self.assertTrue(name.endswith(".png"))
            fp, ctype = gw_media.resolve_cached_file(tmp, name)
            self.assertTrue(fp and os.path.isfile(fp))
            self.assertEqual(ctype, "image/png")

            ok2, _, _ = gw_media.save_uploaded_image(tmp, data_base64=base64.b64encode(b"not an image").decode("ascii"))
            self.assertFalse(ok2)

            ok3, _, _ = gw_media.save_uploaded_image(tmp, data_base64="   ")
            self.assertFalse(ok3)

            too_big = base64.b64encode(b"\x89PNG\r\n\x1a\n" + b"0" * (gw_media.MAX_IMAGE_BYTES + 16)).decode("ascii")
            ok4, _, err4 = gw_media.save_uploaded_image(tmp, data_base64=too_big)
            self.assertFalse(ok4)
            self.assertIn("10 MB", err4)

    def test_extract_files_and_voice(self):
        from gateway import media as gw_media

        f_refs = gw_media.extract_files(
            "看下这个 [文件] report.pdf fileId: abc_123",
            {
                "messageType": "file",
                "resourceRefs": [
                    {"resourceId": "abc_123", "resourceIdType": "fileId", "name": "report.pdf"},
                    {"resourceId": "xyz_789", "resourceIdType": "fileId", "name": "spec.docx"},
                ],
            },
        )
        self.assertEqual([r["id"] for r in f_refs], ["abc_123", "xyz_789"])
        self.assertEqual(f_refs[0]["label"], "report.pdf")

        v_with_text = gw_media.extract_voice("[语音消息](mediaId=$v1)", {"messageType": "audio", "recognition": "帮我看下日志"})
        self.assertEqual(v_with_text["transcript"], "帮我看下日志")
        self.assertEqual(v_with_text["media_id"], "$v1")

        v_no_text = gw_media.extract_voice("[语音消息](mediaId=$v2)", {"messageType": "voice", "resourceRefs": [{"resourceId": "$v2"}]})
        self.assertEqual(v_no_text["transcript"], "")
        self.assertEqual(v_no_text["media_id"], "$v2")

        self.assertIsNone(gw_media.extract_voice("普通文本", {"messageType": "text"}))


class LiveSessionProtocolTests(unittest.TestCase):
    """用假 CLI 验证：result 带上本轮真正吸收的消息条数；路由调用失败会重试并留下原因。"""

    FAKE = """#!/usr/bin/env python3
import json, sys
def out(d): print(json.dumps(d), flush=True)
def replay(m): out({"type": "user", "isReplay": True, "uuid": m["uuid"], "message": m["message"]})
ms = [json.loads(sys.stdin.readline()) for _ in range(3)]
out({"type": "user", "uuid": "history", "isReplay": True, "message": {"content": "old"}})
replay(ms[0]); replay(ms[1])
out({"type": "result", "result": "ab", "session_id": "s"})
replay(ms[2])
out({"type": "result", "result": "c", "session_id": "s"})
sys.stdin.readline()
"""

    def test_progress_notes_only_keep_narration(self):
        from gateway.executor import progress_notes

        blocks = [{"type": "text", "text": "先看日志"}, {"type": "tool_use", "id": "t1", "name": "Bash", "input": {"command": "tail x"}}]
        self.assertEqual(progress_notes({"type": "assistant", "message": {"content": blocks}}), ["先看日志"])  # 命令不进进度窗
        self.assertEqual(progress_notes({"type": "assistant", "parent_tool_use_id": "p", "message": {"content": blocks}}), [])
        self.assertEqual(progress_notes({"type": "user", "message": {"content": [{"type": "tool_result", "content": "输出"}]}}), [])

    def test_progress_notes_in_active_turn(self):
        from gateway import service as gw_service

        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            svc = GatewayService(tmp, executor=FakeExecutor(), owner_loader=lambda _b: {})
            slot = gw_service._LiveSlot(tmp, "P")
            slot.in_flight, slot.turn = 1, {"id": "chat", "started_ts": 1}
            svc._slots[tmp] = slot
            svc._handle_live_activity("Read a.py", tmp)  # 还没说话就先动手
            svc._handle_live_progress("开始改", tmp)
            for st in ("Bash ls", "Bash ls", "Edit a.py", "mcp__x"):
                svc._handle_live_activity(st, tmp)
            first, second = svc.active_turns()[0]["notes"]
            self.assertEqual((first["text"], first["acts"]), ("", {"read": 1}))
            self.assertEqual(second["acts"], {"cmd": 2, "edit": 1, "other": 1})
            for i in range(50):
                svc._handle_live_progress(str(i), tmp)
            notes = svc.active_turns()[0]["notes"]
            self.assertEqual((len(notes), notes[-1]["text"]), (gw_service._PROGRESS_KEEP, "49"))

    @unittest.skipIf(os.name == "nt", "假 CLI 用 shebang 脚本")
    def test_result_reports_absorbed_count(self):
        from gateway.executor import PersistentClaudeSession

        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            exe = os.path.join(tmp, "claude")
            with open(exe, "w", encoding="utf-8") as f:
                f.write(self.FAKE)
            os.chmod(exe, 0o755)
            got = []
            s = PersistentClaudeSession(exe=exe, cwd=tmp, on_result=got.append)
            for t in "abc":
                self.assertTrue(s.send(t))
            end = time.monotonic() + 10
            while len(got) < 2 and time.monotonic() < end:
                time.sleep(0.02)
            s.stop()
            self.assertEqual([r.consumed for r in got], [2, 1])

    FAKE_BG = """#!/usr/bin/env python3
import json, sys
def out(d): print(json.dumps(d), flush=True)
def say(t, parent=None): out({"type": "assistant", "parent_tool_use_id": parent, "message": {"content": [{"type": "text", "text": t}]}})
def tool_result(): out({"type": "user", "message": {"content": [{"type": "tool_result", "content": "x"}]}})
def done(t): out({"type": "result", "result": t, "session_id": "s"})
def bg(*ds): out({"type": "system", "subtype": "background_tasks_changed", "tasks": [{"description": d} for d in ds]})
def replay():
    m = json.loads(sys.stdin.readline()); out({"type": "user", "isReplay": True, "uuid": m["uuid"], "message": m["message"]})
replay(); bg("跑场景 A"); tool_result(); say("WAITING: 等场景 A"); done("WAITING: 等场景 A")
say("子代理的话", "p1")
replay(); say("**WAITING:** 还在跑"); done("**WAITING:** 还在跑")
out({"type": "system", "subtype": "task_notification"}); bg()
say("看结果"); out({"type": "system", "subtype": "task_notification"}); say("WAITING: 通知刚到"); done("WAITING: 通知刚到")
say("全部通过"); done("全部通过")
say("又被唤醒"); done("WAITING: 后台其实已经没有任务")
sys.stdin.readline()
"""

    @unittest.skipIf(os.name == "nt", "假 CLI 用 shebang 脚本")
    def test_waiting_for_background_is_not_a_final_result(self):
        """等后台任务的中间汇报不算做完；真正做完时把挂着的消息一起结掉。"""
        from gateway.executor import WAIT_HINT, PersistentClaudeSession

        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            exe = os.path.join(tmp, "claude")
            with open(exe, "w", encoding="utf-8") as f:
                f.write(self.FAKE_BG)
            os.chmod(exe, 0o755)
            got, notes, turns, bgs = [], [], [], []
            s = PersistentClaudeSession(
                exe=exe, cwd=tmp, on_result=got.append, on_progress=notes.append, on_turn=lambda: turns.append(1), on_background=bgs.append
            )
            self.assertIn(WAIT_HINT, " ".join(s._proc.args))
            s.send("a")
            s.send("b")
            end = time.monotonic() + 10
            while len(got) < 5 and time.monotonic() < end:
                time.sleep(0.02)
            s.stop()
            self.assertEqual([r.text for r in got], ["等场景 A", "还在跑", "通知刚到", "全部通过", "后台其实已经没有任务"])
            self.assertEqual([r.waiting for r in got], [True, True, True, False, False])
            self.assertEqual([r.consumed for r in got], [1, 2, 2, 2, 1])
            self.assertEqual([r.answers_user for r in got], [False, True, False, False, False])
            self.assertEqual([r.auto for r in got], [False, False, False, False, True])
            self.assertEqual(len(turns), 5)  # 子代理的事件不算主会话开工
            self.assertEqual(bgs, [["跑场景 A"], []])
            self.assertEqual(notes[0], "等场景 A")

    def test_system_hint_is_merged(self):
        from gateway.executor import _with_system_hint

        cmd = ["claude", "--append-system-prompt", "沙盒约束", "--x"]
        _with_system_hint(cmd, "H")
        self.assertEqual(cmd, ["claude", "--append-system-prompt", "沙盒约束\nH", "--x"])

    def test_route_call_retries_and_reports_error(self):
        from gateway.assign import make_cli_ai_call

        errs = []
        ex = FakeExecutor([ExecutionResult(ok=False, text="", status="error", error="未检测到本机 claude CLI"), ExecutionResult(ok=True, text="{}")])
        self.assertEqual(make_cli_ai_call(ex, retry_delays=(0,), on_error=lambda e, final: errs.append((e, final)))("p"), "{}")
        self.assertEqual(errs, [("未检测到本机 claude CLI", False)])

    def test_listen_error_only_when_persistent_and_clears_on_recovery(self):
        """偶发一次拉取失败不提示；连续失败才提示；监听恢复后立即清除，不用等下次发消息。"""
        from unittest import mock

        from gateway import service as svc_mod

        fail = {"on": True}

        class Inbound:
            def fetch(self):
                return (False, [], "连接钉钉失败（网络波动）") if fail["on"] else (True, [], "")

        def wait(pred):
            end = time.monotonic() + 3
            while time.monotonic() < end and not pred():
                time.sleep(0.01)
            return pred()

        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            svc = GatewayService(tmp, inbound=Inbound(), outbound=FakeOutbound(), executor=FakeExecutor([]), owner_loader=lambda _b: {"user_id": "u"})
            svc.update_config({"group_id": "cid"})
            svc._fail_count, svc._poll_error = 1, "偶发"
            self.assertEqual(svc.status()["listen_error"], "")
            svc._fail_count = 0
            with mock.patch.object(svc_mod, "_BACKOFF_STEPS", (0.01,)):
                svc.start()
                try:
                    self.assertTrue(wait(lambda: svc.status()["listen_error"] == "连接钉钉失败（网络波动）"))
                    fail["on"] = False
                    self.assertTrue(wait(lambda: svc.status()["listen_error"] == "" and svc.status()["last_error"] == ""))
                finally:
                    svc.stop()

    def test_brief_error_makes_dws_json_readable(self):
        from gateway.transport import brief_error

        eof = json.dumps({"error": {"actions": ["检查网络"], "category": "api", "cause": 'Post "https://example.com": EOF', "code": 1}}, ensure_ascii=False, indent=2)
        self.assertEqual(brief_error(eof), "连接钉钉失败（网络波动）")
        self.assertEqual(brief_error('{"error": {"message": "机器人不在群里", "code": 2}}'), "机器人不在群里")
        self.assertEqual(brief_error("未检测到 dws CLI"), "未检测到 dws CLI")
        self.assertEqual(brief_error('{"error": 半截'), '{"error": 半截')

    def test_route_call_timeout_leaves_room_for_retry(self):
        """单次调用整个卡死时，不能耗光总时限：要留出时间重试。"""
        from gateway.assign import make_cli_ai_call

        limits, errs = [], []

        class Ex:
            def run(self, _p, **kw):
                limits.append(kw["timeout_sec"])
                if len(limits) == 1:
                    return ExecutionResult(ok=False, text="", status="error", error="执行超时")
                return ExecutionResult(ok=True, text="{}")

        self.assertEqual(make_cli_ai_call(Ex(), retry_delays=(0,), on_error=lambda e, final: errs.append(final))("p"), "{}")
        self.assertEqual(errs, [False])
        self.assertLessEqual(limits[0], 30)

    def test_match_reassign_refers_to_previous_message(self):
        for text, name in (
            ("上面的截图是这个是MergeX11的任务", "MergeX11"),
            ("上面的截图是 FindTM2 的任务", "FindTM2"),
            ("刚才那条是 x11 的", "x11"),
            ("这张图是 cooking3 的问题", "cooking3"),
            ("改派 cooking3", "cooking3"),
        ):
            self.assertEqual(router.match_reassign(text).strip(), name, text)
        for text in ("上面的截图是什么意思", "上面的截图是 FindTM2 的任务，顺便把包也打了", "刚才那条做完了吗", "FindTM2 的包出了吗"):
            self.assertEqual(router.match_reassign(text), "", text)


# ======================= 智能项目分配 =======================
from gateway.assign import ProjectAssigner  # noqa: E402
from gateway.projects import ProjectRegistry, derive_short_aliases, normalize_text  # noqa: E402


class _FakeLive:
    def __init__(self, cwd, on_result, on_session):
        self.cwd = cwd
        self.sent = []
        self.stopped = False
        self._on_result = on_result
        self._on_session = on_session

    def is_alive(self):
        return not self.stopped

    def matches(self, **kw):
        return not self.stopped and kw.get("cwd") == self.cwd

    def send(self, prompt):
        self.sent.append(prompt)
        return True

    def stop(self):
        self.stopped = True


class _MultiLiveExecutor:
    def __init__(self):
        self.sessions = []
        self.lock = threading.Lock()

    def available(self):
        return True, "/fake/claude"

    def cancel(self, _tid):
        return True

    def run(self, prompt, **kw):
        return ExecutionResult(ok=True, text="fallback", session_id="s_fb")

    def open_session(self, cwd="", on_result=None, on_session=None, **_kw):
        s = _FakeLive(cwd, on_result, on_session)
        s.resume_id = _kw.get("session_id", "")
        with self.lock:
            self.sessions.append(s)
        return s

    def by_cwd(self, cwd):
        return [s for s in self.sessions if s.cwd == cwd]


def _make_projects(root):
    """构造三个假项目目录 + 钉钉助手格式的 projects.json / module_index.json。"""
    paths = {}
    for name in ("MergeX11", "MergeCooking3", "FoodFlow1"):
        d = os.path.join(root, "work", name)
        os.makedirs(os.path.join(d, ".git"))
        paths[name] = d
    os.makedirs(os.path.join(root, "work", "SideTool", ".git"))  # 同级未登记仓库 → 自动发现
    src = os.path.join(root, "assistant-data")
    os.makedirs(src)
    with open(os.path.join(src, "projects.json"), "w", encoding="utf-8") as f:
        json.dump(
            {
                "projects": [
                    {"name": "MergeX11", "jira": "MX11", "aliases": ["mergex11", "mx11"], "repos": [{"path": paths["MergeX11"]}]},
                    {"name": "MergeCooking3", "jira": "MC3", "aliases": ["mc3"], "repos": [{"path": paths["MergeCooking3"]}]},
                    {"name": "FoodFlow1", "jira": "FOODF1", "aliases": ["foodflow"], "repos": [{"path": paths["FoodFlow1"]}]},
                ]
            },
            f,
        )
    with open(os.path.join(src, "module_index.json"), "w", encoding="utf-8") as f:
        json.dump(
            {
                "repos": {
                    paths["MergeX11"]: {"terms": {"收集箱": {"a": 30}, "棋盘": {"a": 20}, "优化": {"a": 9}}},
                    paths["MergeCooking3"]: {"terms": {"厨房": {"a": 25}, "订单": {"a": 18}, "优化": {"a": 9}}},
                    paths["FoodFlow1"]: {"terms": {"传送带": {"a": 22}, "优化": {"a": 9}}},
                }
            },
            f,
        )
    return src, paths


class ProjectRegistryAndAssignerTests(unittest.TestCase):
    def test_normalize_handles_voice_and_spacing(self):
        self.assertEqual(normalize_text("Merge X 十一"), "mergex11")
        self.assertEqual(normalize_text("么几叉十一闪退"), "么几x11闪退")
        self.assertEqual(normalize_text("看一下十分钟"), "看一下十分钟")  # 普通中文数字不改

    def test_windows_paths(self):
        from unittest import mock

        from gateway import assign as gw_assign
        from gateway import compat as gw_compat
        from gateway import projects as gw_projects

        # Windows 绝对路径能被识别成「路径」线索
        m = [x.group(0) for x in gw_assign.ABS_PATH_RE.finditer(r"看下 D:\Work\MergeX11\Assets 和 e:/repo/foo，")]
        self.assertEqual(m, [r"D:\Work\MergeX11\Assets", "e:/repo/foo"])
        self.assertEqual([x.group(0) for x in gw_assign.ABS_PATH_RE.finditer("比例 3:4 时间 10:30")], [])
        # Windows 下路径大小写不敏感：模拟 normcase 小写化
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            src, paths = _make_projects(tmp)
            with mock.patch.object(gw_projects, "_path_key", lambda p: p.lower() if p else ""):
                reg = ProjectRegistry([src])
                hit = reg.find_by_path(paths["MergeX11"].upper() + os.sep + "Assets")
                self.assertIsNotNone(hit)
                self.assertEqual(hit.name, "MergeX11")
                self.assertEqual(hit.path, paths["MergeX11"])  # 保留原始大小写作为 cwd
        # 默认项目来源：Windows 走 %APPDATA%
        with mock.patch.object(gw_compat, "is_windows", return_value=True), mock.patch.object(
            gw_compat, "is_macos", return_value=False
        ), mock.patch.dict(os.environ, {"APPDATA": r"C:\Users\me\AppData\Roaming"}):
            os.environ.pop("CSM_ASSISTANT_DATA", None)
            self.assertEqual(
                gw_compat.default_assistant_data_dir(),
                os.path.join(r"C:\Users\me\AppData\Roaming", "CSM", "dingtalk-assistant"),
            )

    def test_registry_reads_files_and_scans_siblings(self):
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            src, paths = _make_projects(tmp)
            reg = ProjectRegistry([src])
            names = {p.name: p for p in reg.projects()}
            self.assertIn("MergeX11", names)
            self.assertIn("SideTool", names)  # 自动发现
            self.assertEqual(names["SideTool"].source, "scan")
            self.assertEqual(names["MergeX11"].jira, "MX11")
            self.assertIn("收集箱", names["MergeX11"].keywords)
            self.assertNotIn("优化", names["MergeX11"].keywords)  # 各项目都有的通用词被过滤
            shorts = derive_short_aliases(reg.projects())
            self.assertIn("x11", shorts[paths["MergeX11"]])
            self.assertIn("cooking3", shorts[paths["MergeCooking3"]])
            self.assertEqual(reg.find_by_path(os.path.join(paths["FoodFlow1"], "Assets")).name, "FoodFlow1")

    def test_rule_routing(self):
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            src, paths = _make_projects(tmp)
            a = ProjectAssigner(ProjectRegistry([src]))
            cases = {
                "x11 闪退修一下": "MergeX11",
                "merge x 十一 的引导": "MergeX11",
                "MC3-88 这个单看下": "MergeCooking3",
                f"看下 {paths['FoodFlow1']}/Assets/a.cs 报错": "FoodFlow1",
                "cooking 3 出个测试包": "MergeCooking3",
            }
            for text, want in cases.items():
                res = a.assign(text)
                self.assertEqual(res.label, want, text)
                self.assertGreaterEqual(res.confidence, 0.95, text)
            self.assertEqual(a.assign("buff1 数值调一下").label, "")  # 不能被 ff1 之类简称误伤
            multi = a.assign("把 x11 的配置同步到 cooking3")
            self.assertIsNone(multi.project)
            self.assertEqual({p.name for p in multi.candidates}, {"MergeX11", "MergeCooking3"})

    def test_route_model_setting_takes_effect_without_restart(self):
        from gateway import executor as gw_exec

        self.assertEqual(cfg_mod.normalize_config({})["route_model"], "haiku")
        self.assertEqual(cfg_mod.normalize_config({"route_model": "  "})["route_model"], "haiku")
        with tempfile.TemporaryDirectory() as tmp:
            ex = gw_exec.ClaudeExecutor()
            used = []

            def fake_run(prompt, **kw):
                used.append(kw["model"])
                return ExecutionResult(ok=True, text="{}", tokens={"input": 1, "output": 1, "total": 2}, cost_usd=0.01)

            ex.run = fake_run
            svc = GatewayService(
                os.path.join(tmp, "gw"), inbound=FakeInbound([]), outbound=FakeOutbound(), executor=ex,
                owner_loader=lambda _b: {"user_id": "owner_1", "user_name": "主人"},
            )
            svc.assigner.ai_call("p")
            pub = svc.update_config({"route_model": "fable"})
            svc.assigner.ai_call("p")
            self.assertEqual(used, ["haiku", "fable"])
            self.assertEqual(pub["route_model"], "fable")
            self.assertEqual(svc.get_config()["default_model"], "sonnet")  # 不影响处理任务的模型
            svc.update_config({"default_model": "opus"})
            self.assertEqual(svc.get_config()["route_model"], "fable")  # 切主模型也不动分诊模型
            self.assertIn("fable", svc.store.usage_summary()["by_model"])

    def test_ai_routing_and_general(self):
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            src, _paths = _make_projects(tmp)
            prompts = []

            def fake_ai(prompt):
                prompts.append(prompt)
                if "天气" in prompt.split("## 待判定消息")[-1]:
                    return '{"project": "__general__", "confidence": 0.95, "reason": "天气"}'
                return '```json\n{"project": "MergeCooking3", "confidence": 0.9, "reason": "厨房订单"}\n```'

            a = ProjectAssigner(ProjectRegistry([src]), ai_call=fake_ai)
            r1 = a.assign("厨房订单的按钮颜色改一下")
            self.assertEqual((r1.label, r1.source), ("MergeCooking3", "ai"))
            self.assertIn("厨房", prompts[0])  # 关键词画像进入了 AI 判定
            r2 = a.assign("明天天气怎么样")
            self.assertTrue(r2.general)
            # AI 不可用时：关键词兜底
            b = ProjectAssigner(ProjectRegistry([src]))
            self.assertEqual(b.assign("收集箱的棋盘有问题").label, "MergeX11")


class SmartRoutingAccuracyTests(unittest.TestCase):
    """规则初筛 → AI 终审：截图证据、多条线混着聊、一条说几个项目、退回转派。"""

    def _assigner(self, tmp, answer):
        src, paths = _make_projects(tmp)
        calls = []

        def ai(prompt, images=None):
            calls.append((prompt, images))
            return json.dumps(answer, ensure_ascii=False)

        return ProjectAssigner(ProjectRegistry([src]), ai_call=ai), calls, paths

    @staticmethod
    def _img(tmp, name="a.jpg"):
        fp = os.path.join(tmp, name)
        with open(fp, "wb") as f:
            f.write(b"\xff\xd8\xff")
        return fp, f"[图片]\n\n[已下载图片到本地，可用 Read 工具直接查看]\n- {fp}"

    def test_screenshot_evidence_beats_context_guess(self):
        """AI 只凭「刚聊过 x11」归给 x11，但截图群名是 FoodFlow1：以截图为准；文字点了名则以文字为准。"""
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            ans = {"image": {"kind": "chat", "title": "FoodFlow1 项目群", "ids": ""}, "basis": "context", "project": "MergeX11", "confidence": 0.9, "kind": "followup"}
            a, calls, _ = self._assigner(tmp, ans)
            fp, img = self._img(tmp)
            r = a.assign(f"{img}\n\n这里也看看对不对")
            self.assertEqual((r.label, r.source, r.kind), ("FoodFlow1", "image", "new"))
            self.assertEqual(calls[0][1], [fp])
            self.assertNotIn(fp, calls[0][0])
            ans.update(project="FoodFlow1", basis="explicit")
            self.assertEqual(a.assign(f"{img}\n\nx11 有没有同样的问题").label, "MergeX11")
            ans.update(project="SideTool", basis="content", image={"kind": "tool_ui", "title": "FoodFlow1", "ids": ""})
            self.assertEqual(a.assign(f"{img}\n\n这里显示不对").label, "SideTool")  # 工具界面里列出的项目名不算

    def test_ai_can_override_name_mention_only_with_evidence(self):
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            ans = {"project": "SideTool", "confidence": 0.9, "basis": "content", "kind": "new"}
            a, calls, _ = self._assigner(tmp, ans)
            self.assertEqual(a.assign("网关把 x11 的消息分错了").label, "SideTool")
            self.assertIn("提到「x11」", calls[0][0])
            for weak in ({"basis": "context"}, {"confidence": 0.6}, {"project": ""}):
                a2, _c, _p = self._assigner(tempfile.mkdtemp(dir=tmp), {**ans, **weak})
                self.assertEqual(a2.assign("x11 出个包").label, "MergeX11", weak)
            a.ai_call = lambda *_a: ""
            self.assertEqual(a.assign("x11 出个包").confidence, 0.95)  # AI 不可用：直接用规则结果

    def test_reply_to_fills_missing_project(self):
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            a, calls, _ = self._assigner(tmp, {"project": "", "confidence": 0.2, "basis": "context", "reply_to": 1})
            tl = [{"role": "assistant", "project": "FoodFlow1", "text": "先改客户端还是等后端？", "ago": "5分钟"},
                  {"role": "user", "project": "MergeX11", "text": "出个包", "ago": "1分钟"}]
            r = a.assign("先改客户端", timeline=tl, upcoming=["后面这句"])
            self.assertEqual((r.label, r.confidence), ("FoodFlow1", 0.7))
            self.assertIn("[1] 5分钟前 回复〔FoodFlow1〕先改客户端还是等后端？", calls[0][0])
            self.assertIn("后面这句", calls[0][0])

    def test_parts_split_and_leftover(self):
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            parts = [{"project": "MergeX11", "text": "弹窗不用再弹", "kind": "followup"}, {"project": "FoodFlow1", "text": "先改客户端"}, {"project": "没这个", "text": "还有那个"}]
            a, _c, paths = self._assigner(tmp, {"project": "MergeX11", "confidence": 0.9, "basis": "content", "parts": parts})
            r = a.assign("弹窗不用再弹，传送带先改客户端，还有那个")
            self.assertEqual([p.name for p in r.projects], ["MergeX11", "FoodFlow1"])
            self.assertEqual(r.parts[paths["MergeX11"]], {"text": "弹窗不用再弹", "kind": "followup"})
            self.assertEqual(r.leftover, ["还有那个"])

    def test_registry_infers_jira_and_skips_clones(self):
        from gateway.projects import infer_jira_prefix

        self.assertEqual(infer_jira_prefix("SmashBlast1", "fix SMB1-1\nSMB1-2 x\nSMB1-3\nSFX-9 SFX-8 SFX-7 AB1-1 AB1-2 AB1-3"), "SMB1")
        self.assertEqual(infer_jira_prefix("SmashBlast1", "SMB1-1"), "")  # 只出现一次不算
        self.assertEqual(infer_jira_prefix("SyncManager", "BUB3-1 BUB3-2 BUB3-3"), "")

    def test_jira_prefix_is_cached_and_failure_is_not(self):
        """每次启动都隔着共享盘查 git 会把监听堵住几分钟；查失败也不能记成「没有前缀」"""
        from unittest import mock
        from gateway import projects as gp
        with tempfile.TemporaryDirectory() as d:
            f, todo = os.path.join(d, "c.json"), [("SmashBlast1", "/w/SmashBlast1")]
            with mock.patch.object(gp, "_git_log_text", return_value=None):
                self.assertEqual(gp._jira_prefixes(todo, f), {})
            with mock.patch.object(gp, "_git_log_text", return_value="SMB1-1\nSMB1-2\nSMB1-3"):
                self.assertEqual(gp._jira_prefixes(todo, f), {"/w/SmashBlast1": "SMB1"})
            with mock.patch.object(gp, "_git_log_text", side_effect=AssertionError("不该再查")):
                self.assertEqual(gp._jira_prefixes(todo, f), {"/w/SmashBlast1": "SMB1"})

    def test_git_log_runs_on_the_machine_that_owns_the_repo(self):
        from unittest import mock
        from gateway import projects as gp
        with mock.patch.object(gp.subprocess, "run") as run:
            run.return_value.returncode, run.return_value.stdout = 0, "x"
            gp._git_log_text("/Volumes/Work/A 1", [{"path": "/Volumes/Work", "ssh": "h", "remote_path": "/data"}])
            self.assertEqual(run.call_args[0][0][0], "ssh")
            self.assertIn("git -C '/data/A 1' log", run.call_args[0][0][-1])
            gp._git_log_text("/Users/a/B1", [{"path": "/Volumes/Work", "ssh": "h"}])
            self.assertEqual(run.call_args[0][0][0], "git")
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            src, paths = _make_projects(tmp)
            for name, url in (("MergeX11", "git@h:o/MergeX11.git"), ("MergeX11_copy", "git@h:o/MergeX11"), ("SideTool", "git@h:o/side.git")):
                os.makedirs(os.path.join(tmp, "work", name, ".git"), exist_ok=True)
                with open(os.path.join(tmp, "work", name, ".git", "config"), "w") as f:
                    f.write(f'[core]\n\tbare = false\n[remote "origin"]\n\turl = {url}\n')
            names = {p.name for p in ProjectRegistry([src]).projects()}
            self.assertIn("SideTool", names)
            self.assertNotIn("MergeX11_copy", names)

    def test_run_with_images_uses_stream_input(self):
        from unittest import mock

        from gateway import executor as gw_exec

        seen = {}

        class P:
            returncode, pid = 0, 1

            def __init__(self, cmd, **kw):
                seen["cmd"] = cmd

            def communicate(self, input=None, timeout=None):
                seen["input"] = input
                return '{"type":"system"}\n{"type":"result","result":"好","session_id":"s"}\n', ""

        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            fp, _ = self._img(tmp)
            ex = gw_exec.ClaudeExecutor()
            with mock.patch.object(ex, "available", return_value=(True, "claude")), mock.patch.object(gw_exec.subprocess, "Popen", P):
                r = ex.run("看图", cwd=tmp, tool_mode="none", images=[fp])
                self.assertEqual((r.ok, r.text), (True, "好"))
                content = json.loads(seen["input"])["message"]["content"]
                self.assertEqual([c["type"] for c in content], ["text", "image"])
                self.assertNotIn("看图", seen["cmd"])


class SmartRoutingServiceTests(unittest.TestCase):
    def _svc(self, tmp, ai=None, cfg=None):
        src, paths = _make_projects(tmp)
        ex = _MultiLiveExecutor()
        ob = FakeOutbound()
        data = os.path.join(tmp, "gw")
        svc = GatewayService(
            data,
            inbound=FakeInbound([]),
            outbound=ob,
            executor=ex,
            owner_loader=lambda _b: {"user_id": "owner_1", "user_name": "主人"},
            route_ai_call=ai,
        )
        base = {
            "group_id": "cid_gw",
            "sender_mode": "webhook",
            "bot_name": "ClaudeBot",
            "project_sources": [src],
            "scan_sibling_repos": False,
            "default_cwd": tmp,
        }
        base.update(cfg or {})
        svc.update_config(base)
        return svc, ex, ob, paths

    @staticmethod
    def _wait(pred, timeout=3.0):
        end = time.monotonic() + timeout
        while time.monotonic() < end:
            if pred():
                return True
            time.sleep(0.02)
        return False

    @staticmethod
    def _msg(mid, text, quoted_text=""):
        return GatewayMessage(mid, "cid_gw", "owner_1", "主人", text, 100.0, quoted_text=quoted_text)

    def test_image_only_follows_previous_route_without_asking(self):
        calls = []

        def ai(prompt):
            calls.append(prompt)
            return '{"project": "MergeX11", "confidence": 0.6, "reason": "猜的"}'

        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            svc, ex, ob, paths = self._svc(tmp, ai=ai, cfg={"route_media_hold_sec": 1})
            svc.handle_message(self._msg("m1", "cooking3 出个测试包"), "cooking3 出个测试包")
            self.assertTrue(self._wait(lambda: len(ex.by_cwd(paths["MergeCooking3"])) == 1))
            img = "[图片]\n\n[已下载图片到本地，可用 Read 工具直接查看]\n- /tmp/a.jpg"
            svc.handle_message(self._msg("m2", img), img)
            self.assertTrue(self._wait(lambda: len(ex.by_cwd(paths["MergeCooking3"])[0].sent) >= 2))
            self.assertEqual(len(calls), 1)  # 图片读不到：不为它调 AI，也没有追问
            self.assertFalse(any("交给哪个项目" in o["markdown"] for o in ob.sent))

    def test_image_only_without_recent_route_goes_general(self):
        """没有可承接对话的单独图片：先等文字说明，等不到再按通用问题处理，绝不丢。"""
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            svc, ex, ob, paths = self._svc(tmp, cfg={"route_media_hold_sec": 1})
            svc.handle_message(self._msg("m1", "[图片]"), "[图片]")
            time.sleep(0.3)
            self.assertEqual(len(ex.sessions), 0)  # 暂存中
            self.assertTrue(self._wait(lambda: len(ex.by_cwd(tmp)) == 1, timeout=4))
            self.assertFalse(any("交给哪个项目" in o["markdown"] for o in ob.sent))

    def test_image_then_text_are_routed_together(self):
        """先发截图、再发文字说明：两条合在一起分配到同一个项目会话。"""
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            svc, ex, ob, paths = self._svc(tmp, cfg={"route_media_hold_sec": 10})
            img = "[图片]\n\n[已下载图片到本地，可用 Read 工具直接查看]\n- /tmp/a.jpg"
            svc.handle_message(self._msg("m1", img), img)
            svc.handle_message(self._msg("m2", "cooking3 这里三个按钮重叠了"), "cooking3 这里三个按钮重叠了")
            self.assertTrue(self._wait(lambda: len(ex.by_cwd(paths["MergeCooking3"])) == 1))
            sent = ex.by_cwd(paths["MergeCooking3"])[0].sent[0]
            self.assertIn("/tmp/a.jpg", sent)
            self.assertIn("三个按钮重叠", sent)
            self.assertEqual(len(ex.sessions), 1)

    def test_followup_goes_into_busy_project_session(self):
        """某项目正在干活时，没点名的纠正 / 补充直接注入它的当前会话，不追问。"""
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            ai = lambda _p: '{"project": "", "confidence": 0.2, "reason": "没有线索"}'
            svc, ex, ob, paths = self._svc(tmp, ai=ai)
            svc.handle_message(self._msg("m1", "x11 修一下引导闪退"), "x11 修一下引导闪退")
            self.assertTrue(self._wait(lambda: len(ex.by_cwd(paths["MergeX11"])) == 1))
            svc.store.set_route_pending(None)
            # 让「最近路由」过期，只剩「正在干活」这条线索
            svc.store._state["route_recent"] = []
            svc.handle_message(self._msg("m2", "不对，是第二关的引导"), "不对，是第二关的引导")
            self.assertTrue(self._wait(lambda: len(ex.by_cwd(paths["MergeX11"])[0].sent) == 2))
            self.assertIn("第二关的引导", ex.by_cwd(paths["MergeX11"])[0].sent[1])
            self.assertFalse(any("交给哪个项目" in o["markdown"] for o in ob.sent))

    def test_pending_question_merges_instead_of_overwriting(self):
        """连续几条都判不出：并入同一个待确认问题，选完后一起处理，前面的消息不丢。"""
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            ai = lambda _p: '{"project": "", "confidence": 0.2, "reason": "没有线索"}'
            svc, ex, ob, paths = self._svc(tmp, ai=ai)
            svc.assigner.keyword_scores = lambda _t: []
            svc.handle_message(self._msg("m1", "x11 看下"), "x11 看下")  # 先让有候选项
            self.assertTrue(self._wait(lambda: len(ex.sessions) == 1))
            svc.store._state["route_recent"] = []
            ex.sessions[0]._on_result(ExecutionResult(ok=True, text="好了", session_id="s1"))
            self.assertTrue(self._wait(lambda: len(ob.sent) == 1))
            pend = {"tag": "gw-t1", "text": "第一句", "options": [paths["MergeCooking3"]], "names": ["MergeCooking3"],
                    "ts": time.time(), "msg_id": "p1", "msg_ids": ["p1"], "ai_guess": ""}
            svc.store.set_route_pending(pend)
            svc.handle_message(self._msg("m2", "第二句补充"), "第二句补充")
            self.assertTrue(self._wait(lambda: any("并入上面待确认" in o["markdown"] for o in ob.sent)))
            self.assertEqual(svc.store.get_route_pending()["msg_ids"], ["p1", "m2"])
            svc.handle_message(self._msg("m3", "1"), "1")
            self.assertTrue(self._wait(lambda: len(ex.by_cwd(paths["MergeCooking3"])) == 1))
            sent = ex.by_cwd(paths["MergeCooking3"])[0].sent[0]
            self.assertIn("第一句", sent)
            self.assertIn("第二句补充", sent)

    def test_parallel_projects_each_get_own_session(self):
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            svc, ex, ob, paths = self._svc(tmp)
            svc.handle_message(self._msg("m1", "x11 帮我修闪退"), "x11 帮我修闪退")
            svc.handle_message(self._msg("m2", "cooking3 出个测试包"), "cooking3 出个测试包")
            self.assertTrue(self._wait(lambda: len(ex.sessions) == 2))
            x11 = ex.by_cwd(paths["MergeX11"])[0]
            c3 = ex.by_cwd(paths["MergeCooking3"])[0]
            self.assertIn("MergeX11", x11.sent[0])  # 首条带项目分配提示（MISROUTE 自检）
            self.assertFalse(x11.stopped)  # 切到另一个项目不会中断前一个项目
            self.assertEqual(len(svc.active_turns()), 2)
            c3._on_result(ExecutionResult(ok=True, text="包已出", session_id="s_c3"))
            x11._on_result(ExecutionResult(ok=True, text="闪退已修", session_id="s_x11"))
            self.assertTrue(self._wait(lambda: len(ob.sent) == 2))
            by_text = {("包已出" in o["markdown"]): o["markdown"] for o in ob.sent}
            self.assertIn("【MergeCooking3】", by_text[True])
            self.assertIn("分配依据", by_text[True])
            self.assertEqual(svc.store.get_session(paths["MergeX11"])["session_id"], "s_x11")
            self.assertEqual(svc.store.get_session(paths["MergeCooking3"])["project"], "MergeCooking3")

    def test_quote_reply_returns_to_same_project_and_sticky(self):
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            svc, ex, ob, paths = self._svc(tmp)
            svc.handle_message(self._msg("m1", "x11 看下引导"), "x11 看下引导")
            self.assertTrue(self._wait(lambda: len(ex.sessions) == 1))
            ex.sessions[0]._on_result(ExecutionResult(ok=True, text="引导看完了", session_id="s1"))
            self.assertTrue(self._wait(lambda: len(ob.sent) == 1))
            tag = re.search(r"#(gw-[0-9a-f]+)", ob.sent[0]["markdown"]).group(1)
            # 引用回复：即使文字里点名了别的项目以外的内容，也回到 x11
            svc.handle_message(self._msg("m2", "再把按钮往左挪", quoted_text=f"#{tag}"), "再把按钮往左挪")
            self.assertTrue(self._wait(lambda: len(ex.sessions[0].sent) == 2))
            self.assertEqual(len(ex.sessions), 1)
            # 无线索的补充：x11 正在处理中，直接并入它的会话，不再追问
            svc.handle_message(self._msg("m3", "顺便把颜色也改了"), "顺便把颜色也改了")
            self.assertTrue(self._wait(lambda: len(ex.sessions[0].sent) == 3))
            self.assertIn("顺便把颜色也改了", ex.sessions[0].sent[2])
            self.assertFalse(any("交给哪个项目" in o["markdown"] for o in ob.sent))

    def test_ai_low_confidence_asks_and_choice_learns(self):
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            ai = lambda _p: '{"project": "MergeX11", "confidence": 0.4, "reason": "可能是棋盘"}'
            svc, ex, ob, paths = self._svc(tmp, ai=ai)
            svc.handle_message(self._msg("m1", "订单界面卡顿"), "订单界面卡顿")
            self.assertTrue(self._wait(lambda: any("交给哪个项目" in o["markdown"] for o in ob.sent)))
            self.assertEqual(len(ex.sessions), 0)  # 拿不准时绝不擅自派发
            pending = svc.store.get_route_pending()
            idx = pending["names"].index("MergeCooking3") + 1 if "MergeCooking3" in pending["names"] else None
            if idx is None:  # 候选里没有就用名字回答（引用提问）
                tag = pending["tag"]
                svc.handle_message(self._msg("m2", "cooking3", quoted_text=f"#{tag}"), "cooking3")
            else:
                svc.handle_message(self._msg("m2", str(idx)), str(idx))
            self.assertTrue(self._wait(lambda: len(ex.by_cwd(paths["MergeCooking3"])) == 1))
            self.assertEqual(svc.store.route_examples()[-1]["project"], "MergeCooking3")

    def test_ai_medium_confidence_dispatches_without_asking(self):
        """把握一般（0.5~0.85）：直接派发并附上可改派提示，不打断用户。"""
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            ai = lambda _p: '{"project": "MergeX11", "confidence": 0.6, "reason": "可能是棋盘"}'
            svc, ex, ob, paths = self._svc(tmp, ai=ai)
            svc.handle_message(self._msg("m1", "订单界面卡顿"), "订单界面卡顿")
            self.assertTrue(self._wait(lambda: len(ex.by_cwd(paths["MergeX11"])) == 1))
            self.assertFalse(any("交给哪个项目" in o["markdown"] for o in ob.sent))
            ex.sessions[0]._on_result(ExecutionResult(ok=True, text="看过了", session_id="s1"))
            self.assertTrue(self._wait(lambda: len(ob.sent) == 1))
            self.assertIn("改派", ob.sent[0]["markdown"])

    def test_merged_followups_clear_busy_state(self):
        """追加消息被并进当前任务、只回一个 result：在途数归零，重启也不会重跑。"""
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            svc, ex, ob, paths = self._svc(tmp)
            x11 = paths["MergeX11"]
            svc.handle_message(self._msg("m1", "x11 看下引导"), "x11 看下引导")
            self.assertTrue(self._wait(lambda: len(ex.sessions) == 1 and len(ex.sessions[0].sent) == 1))
            for i, t in ((2, "还有 x11 的按钮"), (3, "另外 x11 的颜色")):
                svc.handle_message(self._msg(f"m{i}", t), t)
                self.assertTrue(self._wait(lambda: len(ex.sessions[0].sent) == i))
            ex.sessions[0]._on_result(ExecutionResult(ok=True, text="都改好了", session_id="s1", consumed=3))
            self.assertEqual(svc._slots[x11].in_flight, 0)
            self.assertEqual(len(svc._slots[x11].pending), 0)
            self.assertIsNone(svc.get_active_turn())
            self.assertNotIn(x11, svc.store.get_kv("inflight", {}))

    def test_partly_consumed_keeps_only_the_rest(self):
        """并了一条、还剩一条单独成轮：续接记录里只留没做的那条。"""
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            svc, ex, ob, paths = self._svc(tmp)
            x11 = paths["MergeX11"]
            for i, t in ((1, "x11 看下引导"), (2, "还有 x11 的按钮"), (3, "另外 x11 的颜色")):
                svc.handle_message(self._msg(f"m{i}", t), t)
                self.assertTrue(self._wait(lambda: len(ex.sessions) == 1 and len(ex.sessions[0].sent) == i))
            ex.sessions[0]._on_result(ExecutionResult(ok=True, text="前两条好了", session_id="s1", consumed=2))
            self.assertEqual(svc._slots[x11].in_flight, 1)
            self.assertEqual(svc.store.get_kv("inflight", {})[x11]["prompts"], ["另外 x11 的颜色"])

    def _x11_started(self, tmp, cfg=None):
        svc, ex, ob, paths = self._svc(tmp, cfg=cfg)
        svc.handle_message(self._msg("m1", "x11 看下存档"), "x11 看下存档")
        self.assertTrue(self._wait(lambda: len(ex.sessions) == 1 and len(ex.sessions[0].sent) == 1))
        return svc, ex.sessions[0], ob, paths["MergeX11"]

    def test_background_wait_keeps_progress_and_stays_silent(self):
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            svc, live, ob, x11 = self._x11_started(tmp)
            n = len(ob.sent)
            svc._handle_live_background(x11, ["跑场景 A", "编译"])
            live._on_result(ExecutionResult(ok=True, text="等场景 A", session_id="s1", waiting=True, cost_usd=1.0, duration_sec=10))
            turn = svc.get_active_turn()
            self.assertEqual(turn["stage"], "后台等待中：跑场景 A 等 2 项")
            self.assertEqual(len(ob.sent), n)  # 中间汇报不发钉钉
            self.assertIn(x11, svc.store.get_kv("inflight", {}))  # 此时重启也能续接
            svc._slots[x11].last_used -= 86400
            svc._reap_idle_slots(svc.get_config())
            self.assertFalse(live.stopped)
            # 后台任务完成 → 自动继续，过程照常显示
            svc._handle_live_background(x11, [])
            svc._handle_live_turn(x11)
            svc._handle_live_progress("场景 A 通过", x11)
            turn = svc.get_active_turn()
            self.assertIn("继续处理", turn["stage"])
            self.assertEqual(turn["notes"][-1]["text"], "场景 A 通过")
            live._on_result(ExecutionResult(ok=True, text="修好了", session_id="s1", cost_usd=1.5, duration_sec=5))
            self.assertEqual(len(ob.sent), n + 1)
            self.assertIn("修好了", ob.sent[-1]["markdown"])
            self.assertIn("15.0s · $1.5000", ob.sent[-1]["markdown"])  # 整个任务的用时和费用
            self.assertIsNone(svc.get_active_turn())
            self.assertNotIn(x11, svc.store.get_kv("inflight", {}))
            self.assertAlmostEqual(svc.store.usage_summary()["today"]["cost_usd"], 1.5)  # 累计值不重复相加

    def test_question_during_background_wait_is_answered(self):
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            svc, live, ob, x11 = self._x11_started(tmp)
            svc._handle_live_background(x11, ["跑场景 A"])
            live._on_result(ExecutionResult(ok=True, text="等", session_id="s1", waiting=True))
            svc.handle_message(self._msg("m2", "x11 汇报进度"), "x11 汇报进度")
            self.assertTrue(self._wait(lambda: len(live.sent) == 2))
            live._on_result(ExecutionResult(ok=True, text="做到一半", session_id="s1", waiting=True, consumed=2, answers_user=True))
            self.assertIn("做到一半", ob.sent[-1]["markdown"])
            self.assertIn("后台等待中", svc.get_active_turn()["stage"])
            live._on_result(ExecutionResult(ok=True, text="完", session_id="s1", consumed=2))
            self.assertEqual((svc._slots[x11].in_flight, len(svc._slots[x11].pending)), (0, 0))

    def test_auto_wakeup_after_final_shows_progress(self):
        """上一轮已按做完回复，后台任务又把会话唤醒：补进度窗；期间新发的消息不能被误消掉。"""
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            svc, live, ob, x11 = self._x11_started(tmp)
            live._on_result(ExecutionResult(ok=True, text="先到这", session_id="s1"))
            self.assertIsNone(svc.get_active_turn())
            svc._handle_live_turn(x11)
            turn = svc.get_active_turn()
            self.assertIn("继续处理", turn["stage"])
            self.assertIn("x11", turn["title"])
            svc.handle_message(self._msg("m2", "x11 再看下按钮"), "x11 再看下按钮")
            self.assertTrue(self._wait(lambda: len(live.sent) == 2))
            live._on_result(ExecutionResult(ok=True, text="后台结果", session_id="s1", auto=True))
            self.assertEqual(svc._slots[x11].in_flight, 1)
            self.assertEqual([p["prompt"] for p in svc._slots[x11].pending], ["x11 再看下按钮"])
            live._on_result(ExecutionResult(ok=True, text="按钮好了", session_id="s1"))
            self.assertEqual((svc._slots[x11].in_flight, len(svc._slots[x11].pending)), (0, 0))

    def test_background_wait_fallbacks(self):
        """后台任务没了却没自动继续 → 用最后一次汇报收尾；等太久 → 只提醒一次。"""
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            svc, live, ob, x11 = self._x11_started(tmp)
            cfg, slot = svc.get_config(), svc._slots[x11]
            svc._handle_live_background(x11, ["跑场景 A"])
            live._on_result(ExecutionResult(ok=True, text="等场景 A", session_id="s1", waiting=True))
            n = len(ob.sent)
            svc._check_waiting(cfg)
            self.assertEqual(len(ob.sent), n)
            slot.last_used -= 3600
            svc._check_waiting(cfg)
            svc._check_waiting(cfg)
            self.assertEqual(len(ob.sent), n + 1)
            self.assertIn("还没结果", ob.sent[-1]["markdown"])
            svc._handle_live_background(x11, [])
            svc._check_waiting(cfg)
            self.assertIsNotNone(svc.get_active_turn())  # 刚结束，先等它自动继续
            slot.background_ts -= 600
            svc._check_waiting(cfg)
            self.assertEqual(len(ob.sent), n + 2)
            self.assertIn("等场景 A", ob.sent[-1]["markdown"])
            self.assertIsNone(svc.get_active_turn())

    def test_idle_session_with_background_task_is_kept(self):
        """常驻后台任务（没标 WAITING）：照常回复，会话空闲半小时不回收，太久才回收。"""
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            svc, live, ob, x11 = self._x11_started(tmp)
            svc._handle_live_background(x11, ["开发服务器"])
            live._on_result(ExecutionResult(ok=True, text="服务起好了", session_id="s1"))
            self.assertIn("服务起好了", ob.sent[-1]["markdown"])
            self.assertEqual([o["background"] for o in svc.sessions_overview() if o["key"].endswith("MergeX11")], [1])
            svc._slots[x11].last_used -= 3600
            svc._reap_idle_slots(svc.get_config())
            self.assertFalse(live.stopped)
            svc._slots[x11].last_used -= 86400
            svc._reap_idle_slots(svc.get_config())
            self.assertTrue(live.stopped)

    def test_turn_cost_is_delta_of_cumulative_total(self):
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            svc = GatewayService(tmp, executor=FakeExecutor(), owner_loader=lambda _b: {})
            r = lambda c, sid="s": ExecutionResult(ok=True, text="", session_id=sid, cost_usd=c)
            self.assertEqual(svc._turn_cost(r(4.0)), 4.0)
            self.assertAlmostEqual(svc._turn_cost(r(4.2)), 0.2)
            self.assertAlmostEqual(svc._turn_cost(r(4.5), "s"), 0.3)  # 重启后续接，累计值接着加
            self.assertEqual(svc._turn_cost(r(0.0)), 0.0)  # 出错没花钱，不打乱基准
            self.assertAlmostEqual(svc._turn_cost(r(4.6)), 0.1)
            self.assertEqual(svc._turn_cost(r(1.0)), 1.0)  # 累计值重新起算
            self.assertIsNone(svc._turn_cost(r(9.0, "old"), "old"))  # 续接的旧会话没有基准：不计
            self.assertAlmostEqual(svc._turn_cost(r(9.5, "old"), "old"), 0.5)

    def test_ai_failure_asks_instead_of_gluing_to_last_project(self):
        """AI 判断暂时失败（如 CLI 正在升级）：新需求不能默默塞进上一条的项目，补充口吻的才承接。"""
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            svc, ex, ob, paths = self._svc(tmp, ai=lambda _p: "")
            svc.handle_message(self._msg("m1", "x11 看下引导"), "x11 看下引导")
            self.assertTrue(self._wait(lambda: len(ex.sessions) == 1 and len(ex.sessions[0].sent) == 1))
            t = "导出按钮点了没反应，需要修一下"
            svc.handle_message(self._msg("m2", t), t)
            self.assertTrue(self._wait(lambda: any("交给哪个项目" in o["markdown"] for o in ob.sent)))
            self.assertEqual(len(ex.sessions[0].sent), 1)
            svc.store.set_route_pending(None)
            svc.handle_message(self._msg("m3", "顺便把颜色也改了"), "顺便把颜色也改了")
            self.assertTrue(self._wait(lambda: len(ex.sessions[0].sent) == 2))

    def test_ai_says_new_but_unknown_project_asks(self):
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            ai = lambda _p: '{"project": "", "confidence": 0.3, "reason": "像是一件新事务", "kind": "new"}'
            svc, ex, ob, paths = self._svc(tmp, ai=ai)
            svc.handle_message(self._msg("m1", "x11 看下引导"), "x11 看下引导")
            self.assertTrue(self._wait(lambda: len(ex.sessions) == 1 and len(ex.sessions[0].sent) == 1))
            svc.handle_message(self._msg("m2", "整理一份新的报表"), "整理一份新的报表")
            self.assertTrue(self._wait(lambda: any("交给哪个项目" in o["markdown"] for o in ob.sent)))
            self.assertEqual(len(ex.sessions[0].sent), 1)

    def test_ai_sees_replies_and_image_waits_for_text(self):
        """刚聊过 x11 也不先把截图塞过去：和后面的文字一起按内容分到 cooking3；AI 能看到最近的回复。"""
        prompts = []

        def ai(p):
            prompts.append(p)
            return '{"project": "MergeCooking3", "confidence": 0.9, "reason": "订单", "kind": "new"}'

        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            svc, ex, ob, paths = self._svc(tmp, ai=ai, cfg={"route_media_hold_sec": 30})
            svc.handle_message(self._msg("m1", "x11 看下引导"), "x11 看下引导")
            self.assertTrue(self._wait(lambda: len(ex.sessions) == 1))
            ex.sessions[0]._on_result(ExecutionResult(ok=True, text="这张单其实是 MC3-174", session_id="s1"))
            svc.handle_message(self._msg("m2", "[图片]"), "[图片]")
            svc.handle_message(self._msg("m3", "这里显示不对"), "这里显示不对")
            self.assertTrue(self._wait(lambda: len(ex.by_cwd(paths["MergeCooking3"])) == 1))
            sent = ex.by_cwd(paths["MergeCooking3"])[0].sent[0]
            self.assertIn("[图片]", sent)
            self.assertIn("这里显示不对", sent)
            self.assertEqual(len(ex.by_cwd(paths["MergeX11"])[0].sent), 1)
            self.assertIn("MC3-174", prompts[-1])

    def _ai(self, fn):
        calls = []

        def ai(prompt, images=None):
            calls.append(prompt)
            return json.dumps(fn(prompt.rsplit("## 待判定消息", 1)[1], images), ensure_ascii=False)

        return ai, calls

    def test_mixed_talk_splits_and_keeps_timeline(self):
        """几条线混着聊：一条消息答两个项目 → 各拿各的部分；后面的判断能看到每条线聊到哪。"""
        def fn(text, _i):
            if "传送带先改" in text:
                return {"basis": "content", "project": "MergeX11", "confidence": 0.9, "parts": [
                    {"project": "MergeX11", "text": "弹窗不用再弹", "kind": "followup"}, {"project": "FoodFlow1", "text": "传送带先改客户端", "kind": "followup"},
                    {"project": "？", "text": "那个也看下"}]}
            return {"project": "", "confidence": 0.1}

        ai, calls = self._ai(fn)
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            svc, ex, ob, paths = self._svc(tmp, ai=ai)
            for mid, t in (("m1", "x11 改下签到弹窗"), ("m2", "foodflow 查下传送带卡住")):
                svc.store.append_message(role="user", source="dingtalk", text=t, msg_id=mid)
                svc.handle_message(self._msg(mid, t), t)
            self.assertTrue(self._wait(lambda: len(ex.sessions) == 2))
            svc.handle_message(self._msg("m3", "弹窗不用再弹，传送带先改客户端，那个也看下"), "弹窗不用再弹，传送带先改客户端，那个也看下")
            self.assertTrue(self._wait(lambda: all(len(s.sent) == 2 for s in ex.sessions)))
            self.assertIn("前 用户〔MergeX11〕x11 改下签到弹窗", calls[-1])
            self.assertIn("前 用户〔FoodFlow1〕foodflow 查下传送带卡住", calls[-1])
            self.assertIn("只处理本项目的部分：「弹窗不用再弹」", ex.by_cwd(paths["MergeX11"])[0].sent[1])
            self.assertIn("只处理本项目的部分：「传送带先改客户端」", ex.by_cwd(paths["FoodFlow1"])[0].sent[1])
            tip = next(o["markdown"] for o in ob.sent if "已拆成子任务" in o["markdown"])
            self.assertIn("没认出是哪个项目，请单独再说一次：那个也看下", tip)

    def test_vague_message_rejudged_with_next_one(self):
        """「先看下那个」判不准，期间又来一条说明：带上后面的重判一次。"""
        gate = threading.Event()

        def fn(text, _i):
            if "先看下那个" in text and not gate.is_set():
                gate.set()
                self.assertTrue(self._wait(lambda: len(svc._upcoming_msgs()) == 1))
                return {"basis": "context", "project": "MergeX11", "confidence": 0.8}
            return {"basis": "content", "project": "MergeCooking3", "confidence": 0.9}

        ai, calls = self._ai(fn)
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            svc, ex, ob, paths = self._svc(tmp, ai=ai)
            svc.handle_message(self._msg("m1", "先看下那个"), "先看下那个")
            self.assertTrue(gate.wait(3))
            svc.handle_message(self._msg("m2", "就是订单卡顿"), "就是订单卡顿")
            self.assertTrue(self._wait(lambda: len(ex.by_cwd(paths["MergeCooking3"])) == 1 and len(ex.sessions[0].sent) == 2))
            self.assertEqual(ex.by_cwd(paths["MergeX11"]), [])
            self.assertIn("## 紧跟着又发来的消息", calls[1])
            self.assertIn("就是订单卡顿", calls[1])

    def test_image_only_is_routed_by_its_content(self):
        def fn(_t, images):
            return {"image": {"kind": "jira", "title": "", "ids": "FOODF1-1"}, "project": "FoodFlow1", "confidence": 0.9} if images else {"project": ""}

        ai, _c = self._ai(fn)
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            svc, ex, ob, paths = self._svc(tmp, ai=ai, cfg={"route_media_hold_sec": 1})
            svc.handle_message(self._msg("m1", "x11 看下引导"), "x11 看下引导")
            self.assertTrue(self._wait(lambda: len(ex.sessions) == 1))
            img = SmartRoutingAccuracyTests._img(tmp)[1]
            svc.handle_message(self._msg("m2", img), img)
            self.assertTrue(self._wait(lambda: len(ex.by_cwd(paths["FoodFlow1"])) == 1))
            self.assertEqual(len(ex.by_cwd(paths["MergeX11"])[0].sent), 1)
            svc._learn_route(f"{img}\n\n这个问题也看一下", "FoodFlow1")
            self.assertEqual(svc.store.route_examples(), [])  # 线索在图里的不当样本

    def test_misrouted_message_is_bounced_to_named_project(self):
        ai, _c = self._ai(lambda t, _i: {"basis": "content", "project": "MergeX11", "confidence": 0.9, "kind": "followup"})
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            svc, ex, ob, paths = self._svc(tmp, ai=ai)
            svc.handle_message(self._msg("m1", "导出按钮没反应"), "导出按钮没反应")
            self.assertTrue(self._wait(lambda: [len(x.sent) for x in ex.sessions] == [1]))
            x11 = ex.sessions[0]
            x11._on_result(ExecutionResult(ok=True, text="这不是本项目的功能。\nMISROUTE: MergeCooking3", session_id="s1"))
            self.assertTrue(self._wait(lambda: [len(x.sent) for x in ex.by_cwd(paths["MergeCooking3"])] == [1]))
            self.assertIn("导出按钮没反应", ex.by_cwd(paths["MergeCooking3"])[0].sent[0])
            self.assertTrue(self._wait(lambda: ob.sent))  # 新会话先开工，说明随后才发出
            self.assertIn("已自动转过去处理", ob.sent[-1]["markdown"])
            self.assertNotIn("MISROUTE", ob.sent[-1]["markdown"])
            # 对方又退回来：不再转，避免来回踢
            ex.by_cwd(paths["MergeCooking3"])[0]._on_result(ExecutionResult(ok=True, text="MISROUTE: MergeX11", session_id="s2"))
            time.sleep(0.2)
            self.assertEqual(len(x11.sent), 1)
            # 用户自己点名的：听用户的，不转
            svc.handle_message(self._msg("m2", "x11 看下导出"), "x11 看下导出")
            self.assertTrue(self._wait(lambda: len(x11.sent) == 2))
            x11._on_result(ExecutionResult(ok=True, text="MISROUTE: FoodFlow1", session_id="s1"))
            time.sleep(0.2)
            self.assertEqual(ex.by_cwd(paths["FoodFlow1"]), [])

    def test_general_question_goes_to_default_cwd(self):
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            ai = lambda _p: '{"project": "__general__", "confidence": 0.95, "reason": "天气"}'
            svc, ex, ob, _paths = self._svc(tmp, ai=ai)
            svc.handle_message(self._msg("m1", "明天天气怎么样"), "明天天气怎么样")
            self.assertTrue(self._wait(lambda: len(ex.sessions) == 1))
            self.assertEqual(ex.sessions[0].cwd, tmp)
            self.assertNotIn("智能分配到项目", ex.sessions[0].sent[0])

    def test_reassign_and_pin_and_stop_project(self):
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            svc, ex, ob, paths = self._svc(tmp)
            svc.handle_message(self._msg("m1", "x11 厨房订单改一下"), "x11 厨房订单改一下")
            self.assertTrue(self._wait(lambda: len(ex.sessions) == 1))
            # 派错了：改派 cooking3 → 停掉 x11 的处理，原消息转给 cooking3，并记住纠正
            svc.handle_message(self._msg("m2", "改派 cooking3"), "改派 cooking3")
            self.assertTrue(self._wait(lambda: len(ex.by_cwd(paths["MergeCooking3"])) == 1))
            self.assertTrue(ex.by_cwd(paths["MergeX11"])[0].stopped)
            self.assertIn("厨房订单改一下", ex.by_cwd(paths["MergeCooking3"])[0].sent[0])
            self.assertEqual(svc.store.route_examples()[-1]["project"], "MergeCooking3")
            # 自然语言切换 = 固定项目
            svc.handle_message(self._msg("m3", "切换到 foodflow"), "切换到 foodflow")
            self.assertTrue(self._wait(lambda: svc.store.get_pinned() == paths["FoodFlow1"]))
            svc.handle_message(self._msg("m4", "顺便看下日志"), "顺便看下日志")
            self.assertTrue(self._wait(lambda: len(ex.by_cwd(paths["FoodFlow1"])) == 1))
            # /stop 项目：只停该项目
            svc.handle_message(self._msg("m5", "/stop foodflow"), "/stop foodflow")
            self.assertTrue(ex.by_cwd(paths["FoodFlow1"])[0].stopped)
            self.assertFalse(ex.by_cwd(paths["MergeCooking3"])[0].stopped)
            svc.handle_message(self._msg("m6", "/projects"), "/projects")
            self.assertTrue(any("项目看板" in o["markdown"] for o in ob.sent))

    def test_image_with_failed_ai_asks_instead_of_general(self):
        """只发了图片、AI 判断又失败：列出最近的项目来问，不塞给通用助手。"""
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            svc, ex, ob, paths = self._svc(tmp, ai=lambda _p, *_a: "", cfg={"route_media_hold_sec": 0})
            img = os.path.join(tmp, "shot.png")
            with open(img, "wb") as f:
                f.write(b"png")
            for name in ("MergeX11", "FoodFlow1"):
                svc.store.add_route_recent(name, paths[name], "昨天的事")
            for r in svc.store._state["route_recent"]:
                r["ts"] -= 50000
            text = f"[图片]\n\n[已下载图片到本地，可用 Read 工具直接查看]\n- {img}"
            svc.handle_message(self._msg("m1", text), text)
            self.assertTrue(self._wait(lambda: len(ob.sent) == 1))
            self.assertIn("FoodFlow1", ob.sent[0]["markdown"])
            self.assertEqual(ex.sessions, [])
            svc.handle_message(self._msg("m2", "1"), "1")
            self.assertTrue(self._wait(lambda: len(ex.by_cwd(paths["FoodFlow1"])) == 1))
            self.assertIn(img, ex.by_cwd(paths["FoodFlow1"])[0].sent[0])

    def test_console_correction_in_general_window_moves_message(self):
        """在「通用助手」窗口里说「上面的截图是 x11 的任务」：停掉通用助手，原消息（含图片路径）转给 x11。"""
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            svc, ex, ob, paths = self._svc(tmp)
            img = os.path.join(tmp, "很长的目录名" * 12, "shot.png")
            text = f"[图片消息](mediaId={'x' * 90})\n\n[已下载图片到本地，可用 Read 工具直接查看]\n- {img}"
            svc.send_from_ui(text, sync_to_group=False, target_cwd="__general__")
            self.assertTrue(self._wait(lambda: len(ex.by_cwd(tmp)) == 1 and ex.by_cwd(tmp)[0].sent))
            svc.store.add_route_recent("FoodFlow1", paths["FoodFlow1"], "别的窗口的消息")  # 不能误改派到它
            svc.send_from_ui("上面的截图是这个是 x11 的任务", sync_to_group=False, target_cwd="__general__")
            self.assertTrue(self._wait(lambda: len(ex.by_cwd(paths["MergeX11"])) == 1))
            self.assertTrue(ex.by_cwd(tmp)[0].stopped)
            self.assertTrue(self._wait(lambda: ex.by_cwd(paths["MergeX11"])[0].sent))
            self.assertIn(img, ex.by_cwd(paths["MergeX11"])[0].sent[0])
            # 在 x11 自己的窗口里说「这个是 x11 的问题」不算纠正，照常发给它
            svc.send_from_ui("这个是 x11 的问题", sync_to_group=False, target_cwd=paths["MergeX11"])
            self.assertTrue(self._wait(lambda: len(ex.by_cwd(paths["MergeX11"])[0].sent) == 2))

    def test_console_scope_overview_and_targeted_send(self):
        """控制台会话栏：消息按项目归属可筛选、总览列出各会话、指定会话发送跳过智能分配。"""
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            svc, ex, ob, paths = self._svc(tmp)
            svc.store.append_message(role="user", source="dingtalk", sender="主人", text="x11 修闪退", msg_id="m1")
            svc.handle_message(self._msg("m1", "x11 修闪退"), "x11 修闪退")
            self.assertTrue(self._wait(lambda: len(ex.sessions) == 1))
            ex.sessions[0]._on_result(ExecutionResult(ok=True, text="修好了", session_id="s1"))
            self.assertTrue(self._wait(lambda: len(ob.sent) == 1))
            x11_msgs = svc.store.list_messages(50, cwd=paths["MergeX11"])
            self.assertTrue(any("修好了" in m["text"] for m in x11_msgs))
            self.assertTrue(any(m["id"] == "m1" for m in x11_msgs))  # 用户消息事后被标注到项目
            self.assertEqual(svc.store.list_messages(50, cwd="__general__"), [])
            ov = {o["name"]: o for o in svc.sessions_overview()}
            self.assertIn("通用助手", ov)
            self.assertEqual(ov["MergeX11"]["turns"], 1)
            self.assertIn("修好了", ov["MergeX11"]["last_text"])
            # 控制台选中 Cooking3 后发送：即使文字点名 x11 也直接发给 Cooking3
            res = svc.send_from_ui("顺便看下 x11 的日志", sync_to_group=False, target_cwd=paths["MergeCooking3"])
            self.assertEqual(res["message"]["project"], "MergeCooking3")
            self.assertTrue(self._wait(lambda: len(ex.by_cwd(paths["MergeCooking3"])) == 1))
            self.assertEqual(svc.session_action("stop", paths["MergeCooking3"])["ok"], True)
            self.assertTrue(ex.by_cwd(paths["MergeCooking3"])[0].stopped)
            self.assertTrue(svc.session_action("reset", paths["MergeX11"])["ok"])
            self.assertIsNone(svc.store.get_session(paths["MergeX11"]))

    def test_reaper_runs_without_group_polling(self):
        """未启动钉钉群监听（纯控制台本地对话）时，空闲会话进程也要按时回收，且保留 session_id 可续接。"""
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            svc, ex, ob, paths = self._svc(tmp, cfg={"live_idle_sec": 60})
            svc._reaper_interval = 0.05
            self.assertFalse(svc.is_running())
            svc.handle_message(self._msg("m1", "x11 看下"), "x11 看下")
            self.assertTrue(self._wait(lambda: len(ex.sessions) == 1))
            ex.sessions[0]._on_result(ExecutionResult(ok=True, text="ok", session_id="s_keep"))
            self.assertTrue(self._wait(lambda: not svc.active_turns()))
            with svc._live_lock:
                svc._slots[paths["MergeX11"]].last_used -= 3600
            self.assertTrue(self._wait(lambda: ex.sessions[0].stopped and not svc.live_slots()))
            self.assertEqual(svc.store.get_session(paths["MergeX11"])["session_id"], "s_keep")
            self.assertTrue(self._wait(lambda: svc._reaper is None))  # 没有会话进程后回收线程自行退出
            # 再发消息：续接原会话
            svc.handle_message(self._msg("m2", "x11 继续"), "x11 继续")
            self.assertTrue(self._wait(lambda: len(ex.sessions) == 2))
            self.assertEqual(ex.sessions[1].resume_id, "s_keep")

    def test_long_idle_session_starts_fresh(self):
        """会话超过 session_fresh_idle_sec 没对话：下一条自动开新会话，并在回复里说明。"""
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            svc, ex, ob, paths = self._svc(tmp, cfg={"session_fresh_idle_sec": 3600})
            key = paths["MergeX11"]
            svc.handle_message(self._msg("m1", "x11 看下"), "x11 看下")
            self.assertTrue(self._wait(lambda: len(ex.sessions) == 1))
            ex.sessions[0]._on_result(ExecutionResult(ok=True, text="ok", session_id="s_old"))
            self.assertTrue(self._wait(lambda: not svc.active_turns()))
            # 1 小时内：照常续接同一进程
            svc.handle_message(self._msg("m2", "x11 再看下"), "x11 再看下")
            self.assertTrue(self._wait(lambda: len(ex.sessions[0].sent) == 2))
            ex.sessions[0]._on_result(ExecutionResult(ok=True, text="ok2", session_id="s_old"))
            self.assertTrue(self._wait(lambda: not svc.active_turns()))
            with svc.store._lock:
                svc.store._state["sessions"][key]["updated_ts"] -= 5 * 3600
            svc.handle_message(self._msg("m3", "x11 新问题"), "x11 新问题")
            self.assertTrue(self._wait(lambda: len(ex.sessions) == 2))
            self.assertTrue(ex.sessions[0].stopped)
            self.assertEqual(ex.sessions[1].resume_id, "")  # 不再 --resume 旧会话
            self.assertIn("智能分配到项目", ex.sessions[1].sent[0])  # 新会话重新带上首轮提示
            ex.sessions[1]._on_result(ExecutionResult(ok=True, text="新会话回复", session_id="s_new"))
            self.assertTrue(self._wait(lambda: any("新会话回复" in o["markdown"] for o in ob.sent)))
            last = [o for o in ob.sent if "新会话回复" in o["markdown"]][-1]["markdown"]
            self.assertIn("已自动开启新会话", last)
            self.assertEqual(svc.store.get_session(key)["session_id"], "s_new")
            # 设为 0：永远续接
            svc.update_config({"session_fresh_idle_sec": 0})
            with svc.store._lock:
                svc.store._state["sessions"][key]["updated_ts"] -= 30 * 86400
            self.assertEqual(svc._maybe_fresh_session(key, svc.get_config()), "")

    def test_capacity_evicts_idle_lru(self):
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            svc, ex, ob, paths = self._svc(tmp, cfg={"max_live_sessions": 1})
            svc.handle_message(self._msg("m1", "x11 看下"), "x11 看下")
            self.assertTrue(self._wait(lambda: len(ex.sessions) == 1))
            # x11 正忙 → cooking3 开不了
            svc.handle_message(self._msg("m2", "cooking3 看下"), "cooking3 看下")
            self.assertTrue(self._wait(lambda: any("项目会话已满" in o["title"] for o in ob.sent)))
            ex.sessions[0]._on_result(ExecutionResult(ok=True, text="ok", session_id="s1"))
            self.assertTrue(self._wait(lambda: not svc.active_turns()))
            # x11 空闲后 → 回收 x11，开 cooking3；x11 的 session_id 保留可续接
            svc.handle_message(self._msg("m3", "cooking3 看下"), "cooking3 看下")
            self.assertTrue(self._wait(lambda: len(ex.by_cwd(paths["MergeCooking3"])) == 1))
            self.assertTrue(ex.sessions[0].stopped)
            self.assertEqual(svc.store.get_session(paths["MergeX11"])["session_id"], "s1")


if __name__ == "__main__":
    unittest.main()
