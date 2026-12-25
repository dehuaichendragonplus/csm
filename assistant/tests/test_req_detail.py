"""钉钉消息详情接口：AI 拿不准的一句话，要能看到前后对话和判断依据"""
import unittest
from unittest import mock

from test_promise_detail import CONV, TestPromiseDetail as _P, ev, server


class TestReqDetail(unittest.TestCase):
    write = _P.write
    setUp = _P.setUp

    def req(self, **kw):
        r = {**ev("m2", "2026-12-22 10:05:00", "李四", "[图片消息](mediaId=@abc-1)检查完这个就发给你了"), "when": "2026-12-22 10:05:00",
             "project": "P", "ask": True, "show": False, "override": None, "ai": {"why": "补充说明", "confidence": 0.6}, **kw}
        p = mock.patch.dict(server.data, {"requirements": [r]})
        p.start()
        self.addCleanup(p.stop)

    def test_context_and_verdict(self):
        self.req()
        ok, res = server.req_detail("m2")
        self.assertTrue(ok)
        self.assertEqual([(m["message_id"], m["current"]) for m in res["messages"]], [("m1", False), ("m2", True), ("m3", False)])
        self.assertEqual(res["messages"][1]["quoted"], "我：图好了吗")
        self.assertEqual(res["item"]["ai"]["why"], "补充说明")

    def test_keeps_nearest_followups(self):
        self.write([ev("m2", "2026-12-22 10:05:00", "李四", "稍等")]
                   + [ev(f"n{i}", f"2026-12-22 10:{10 + i}:00", "李四", f"第{i}条") for i in range(30)])
        self.req()
        _, res = server.req_detail("m2")
        self.assertEqual(res["messages"][1]["content"], "第0条")
        self.assertEqual((len(res["messages"]), res["later"]), (21, 10))

    def test_rotated_log_and_missing(self):
        self.write([])
        self.req()
        _, res = server.req_detail("m2")
        self.assertEqual(res["messages"][0]["attachments"][0]["id"], "@abc-1")
        self.assertFalse(server.req_detail("nope")[0])

    def test_open_in_dingtalk(self):
        """需求按自己的会话定位，前后对话按消息记录里的会话定位，查不到就不打开"""
        self.req()
        events = {"m1": {"conversation_id": CONV}}
        with mock.patch.object(server.favorites, "find_event", side_effect=events.get), \
                mock.patch.object(server.favorites.agent, "open_desktop", return_value=True) as op:
            self.assertTrue(server.open_message("m2")[0])
            self.assertTrue(server.open_message("m1")[0])
            self.assertEqual([c.args[0] for c in op.call_args_list],
                             [f"dingtalk://dingtalkclient/page/conversation?openConversationId=cidA%2Fb%2Bc%3D&openMsgId={m}" for m in ("m2", "m1")])
            for bad in ("nope", ""):
                self.assertFalse(server.open_message(bad)[0])
            self.assertEqual(op.call_count, 2)
            op.return_value = False
            self.assertIn("打不开钉钉", server.open_message("m2")[1])


del _P
if __name__ == "__main__":
    unittest.main()
