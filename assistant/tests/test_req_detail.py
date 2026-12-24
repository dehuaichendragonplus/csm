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


del _P
if __name__ == "__main__":
    unittest.main()
