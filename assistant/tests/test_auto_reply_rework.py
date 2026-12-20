"""返工后引擎再次回群：已送达过的需求不能被「已经回复过」拦死"""
import os
import sys
import tempfile
import unittest

os.environ.setdefault("CSM_ASSISTANT_DATA", tempfile.mkdtemp())
sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "dashboard")))
import server  # noqa: E402


class TestAutoReplyRework(unittest.TestCase):
    def setUp(self):
        self.sent = []
        self.prev = None
        self._orig = server.reply_api

        def fake(action, body):
            if action == "prepare":
                return True, {"ok": True, "at": [{"id": "x"}], "target": "m1", "direct": False, "prev": self.prev}
            self.sent.append(body)
            return True, {"ok": True, "status": "delivered", "msg": "已发送"}
        server.reply_api = fake

    def tearDown(self):
        server.reply_api = self._orig

    def test_first_reply_not_forced(self):
        ok, _ = server.auto_reply_send(["m1"], "已处理：A")
        self.assertTrue(ok)
        self.assertFalse(self.sent[0]["force"])

    def test_rework_with_new_content_is_sent(self):
        self.prev = {"status": "delivered", "content": "已处理：A"}
        ok, _ = server.auto_reply_send(["m1"], "返工：又改了 B")
        self.assertTrue(ok)
        self.assertTrue(self.sent[0]["force"])

    def test_same_content_not_resent(self):
        self.prev = {"status": "delivered", "content": "已处理：A"}
        ok, msg = server.auto_reply_send(["m1"], "已处理：A ")
        self.assertTrue(ok)
        self.assertEqual(self.sent, [])
        self.assertIn("不重复", msg)

    def test_unknown_receipt_blocks(self):
        self.prev = {"status": "unknown", "content": "已处理：A"}
        ok, msg = server.auto_reply_send(["m1"], "返工：又改了 B")
        self.assertFalse(ok)
        self.assertEqual(self.sent, [])
        self.assertIn("核对", msg)


if __name__ == "__main__":
    unittest.main()
