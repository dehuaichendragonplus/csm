"""其他群里派给我的需求，要不要在原消息上贴「OK」"""
import os
import sys
import tempfile
import time
import unittest

os.environ["CSM_ASSISTANT_DATA"] = tempfile.mkdtemp()
sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "dashboard")))
sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

import refine  # noqa: E402


def ev(ago=30, **kw):
    e = {"message_id": "m1", "conversation_id": "c1", "kind": "all-group", "chat": "某项目研发", "sender": "同事甲", "content": "帮忙改下商店图",
         "create_time": time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(time.time() - ago))}
    e.update(kw)
    return e


REQ = {"is_req": True, "owner": "王小明", "merge_into": ""}


class ShouldAckTest(unittest.TestCase):
    def setUp(self):
        self._old = refine._me, refine.ACK
        refine.set_me(["王小明"])

    def tearDown(self):
        refine._me, refine.ACK = self._old

    def test_new_req(self):
        self.assertTrue(refine.should_ack(ev(), REQ))
        self.assertTrue(refine.should_ack(ev(), {**REQ, "owner": "王小明、同事乙"}))

    def test_followup_only_when_addressed(self):
        v = {**REQ, "merge_into": "m0"}
        self.assertFalse(refine.should_ack(ev(content="全流程完备"), v))
        self.assertTrue(refine.should_ack(ev(mentioned=True), v))
        self.assertTrue(refine.should_ack(ev(content="@王小明 可以出包了"), v))

    def test_skipped(self):
        for e, v in ((ev(), None), (ev(), {**REQ, "is_req": False}), (ev(), {**REQ, "owner": "同事乙"}), (ev(), {**REQ, "owner": ""}),
                     (ev(), {**REQ, "fallback": True}), (ev(sender="包包下载"), REQ), (ev(sender="王小明"), REQ),
                     (ev(kind="all-direct"), REQ), (ev(backfill=True), REQ), (ev(ago=3600), REQ), (ev(create_time=""), REQ)):
            self.assertFalse(refine.should_ack(e, v), (e, v))

    def test_failure_does_not_raise(self):
        def boom(_e):
            raise RuntimeError("x")
        refine.ACK = boom
        refine.ack(ev(), REQ)


if __name__ == "__main__":
    unittest.main()
