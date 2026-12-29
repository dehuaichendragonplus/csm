"""发送失败时要带上 dws 说的原因（2026-12-29 回复刘伟失败，只返回了 {}）。"""
import os
import sys
import unittest
from types import SimpleNamespace
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "dashboard"))
import reply  # noqa: E402


class ReplyErrorTest(unittest.TestCase):
    def send(self, code, out, err):
        with mock.patch.object(reply.platform_compat, "run_dws", return_value=SimpleNamespace(returncode=code, stdout=out, stderr=err)):
            return reply.send("m", "正文", [{"id": "x", "name": "小王"}], True)

    def test_reason_kept(self):
        self.assertEqual(self.send(1, "", "network timeout"), (False, "failed", "network timeout"))
        self.assertEqual(self.send(3, "{}", ""), (False, "failed", "dws 退出码 3，没有输出"))

    def test_direct_args(self):
        """单聊同时带收件人和等回执会被 dws 拒掉，一条都发不出去"""
        with mock.patch.object(reply.platform_compat, "run_dws", return_value=SimpleNamespace(returncode=0, stdout="{}", stderr="")) as run:
            reply.send("m", "正文", [{"id": "x", "name": "小王"}], True)
            direct = run.call_args[0][0]
            reply.send("m", "正文", [{"id": "x", "name": "小王"}], False)
            group = run.call_args[0][0]
        self.assertIn("--wait-delivery", direct)
        self.assertNotIn("--open-dingtalk-id", direct)
        self.assertEqual(direct[direct.index("--content") + 1], "正文")
        self.assertEqual(group[group.index("--at-open-dingtalk-ids") + 1], "x")

    def test_normal(self):
        self.assertEqual(self.send(0, '{"deliveryStatus":"delivered","messageId":"n"}', "")[:2], (True, "delivered"))
        self.assertEqual(self.send(0, "{}", "")[1], "unknown")


if __name__ == "__main__":
    unittest.main()
