"""待确认开工的任务详情：原消息全部标出、带前后对话和交给 Claude 的说明，不泄露卡片 nonce"""
import json
import unittest
from unittest import mock

from test_promise_detail import CONV, TestPromiseDetail as _P, ev, server

autorun = server.autorun


class TestTaskDetail(unittest.TestCase):
    write = _P.write
    setUp = _P.setUp

    def prepare(self, reqs, **kw):
        t = {"id": "t1", "source": "req", "ref": "m2", "title": "改清单", "project": "P", "status": "awaiting", "context": "请处理",
             "meta": {"ids": ["m3", "m2"]}, "start_card": {"nonce": "SECRET"}, **kw}
        for p in (mock.patch.dict(server.data, {"requirements": reqs}), mock.patch.dict(autorun.S["tasks"], {"t1": t}, clear=True)):
            p.start()
            self.addCleanup(p.stop)

    def req(self, mid, when, content, ai=None):
        return {**ev(mid, when, "李四", content), "when": when, "project": "P", "ai": ai or {}}

    def test_all_merged_messages_marked(self):
        merged = {"title": "归纳", "summary": "合并后的概述", "todo": ["改 A"]}
        self.prepare([self.req("m3", "2026-12-22 10:06:00", "我再 check 下", {"summary": "单条"}),
                      self.req("m2", "2026-12-22 10:05:00", "发给你了", {"summary": "单条", "merged": merged})])
        ok, res = server.task_detail("t1")
        self.assertTrue(ok)
        self.assertEqual([(m["message_id"], m["current"]) for m in res["messages"]], [("m1", False), ("m2", True), ("m3", True)])
        self.assertEqual((res["item"]["ai"]["summary"], res["item"]["ai"]["todo"]), ("合并后的概述", ["改 A"]))
        self.assertEqual((res["item"]["conversation_id"], res["item"]["context"]), (CONV, "请处理"))
        self.assertNotIn("SECRET", json.dumps(res, ensure_ascii=False))

    def test_window_covers_last_merged_message(self):
        self.write([ev("m2", "2026-12-22 10:05:00", "李四", "开头")]
                   + [ev(f"n{i:02}", f"2026-12-22 10:{10 + i}:00", "李四", f"第{i}条") for i in range(40)]
                   + [ev("m3", "2026-12-22 10:55:00", "李四", "结尾")]
                   + [ev(f"z{i:02}", f"2026-12-22 11:{10 + i}:00", "李四", "后续") for i in range(25)])
        self.prepare([self.req("m2", "2026-12-22 10:05:00", "开头"), self.req("m3", "2026-12-22 10:55:00", "结尾")])
        _, res = server.task_detail("t1")
        self.assertEqual([m["message_id"] for m in res["messages"] if m["current"]], ["m2", "m3"])
        self.assertEqual(res["later"], 5)

    def test_expired_message_or_jira_still_shows_context(self):
        self.prepare([])
        for kw in ({}, {"source": "jira", "ref": "ABC-1", "meta": {}}):
            autorun.S["tasks"]["t1"].update(kw)
            ok, res = server.task_detail("t1")
            self.assertTrue(ok)
            self.assertEqual((res["messages"], res["item"]["context"]), ([], "请处理"))

    def test_missing_task(self):
        self.prepare([])
        self.assertFalse(server.task_detail("nope")[0])


del _P
if __name__ == "__main__":
    unittest.main()
