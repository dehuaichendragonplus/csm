"""承诺 / 等待事项的详情接口：原消息、前后对话、附件、催办记录都要能看到"""
import json
import os
import sys
import tempfile
import unittest
from unittest import mock

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "dashboard")))

import media  # noqa: E402
import promises  # noqa: E402
import server  # noqa: E402

CONV = "cidA/b+c="


def ev(mid, when, sender, content, conv=CONV):
    return {"message_id": mid, "create_time": when, "sender": sender, "content": content, "conversation_id": conv, "chat": "李四"}


class TestPromiseDetail(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.events = os.path.join(self.tmp.name, "events.jsonl")
        self.write([
            ev("m1", "2026-12-22 10:00:00", "我", "图好了吗"),
            ev("m2", "2026-12-22 10:05:00", "李四", "[图片消息](mediaId=@abc-1)检查完这个就发给你了\n[引用] 我：图好了吗"),
            ev("mx", "2026-12-22 10:05:30", "王五", "别的会话", conv="other"),
            ev("m3", "2026-12-22 10:06:00", "李四", "我再 check 下"),
        ])
        self.item = {"id": "p1", "dir": "in", "type": "their", "mid": "m2", "conv": CONV, "chat": "李四", "kind": "all-direct",
                     "to": "李四", "what": "成果文件", "text": "[图片消息](mediaId=@abc-1)检查完这个就发给你了", "quoted": "我：图好了吗",
                     "when": "2026-12-22 10:05:00", "due": "2026-12-22 11:05:00", "status": "open", "evidence": "",
                     "nudges": [{"t": "2026-12-22 12:00:00", "text": "进展如何", "state": "sent"}],
                     "created": "2026-12-22 10:06:30", "project": "", "card": {"nonce": "SECRET"}, "who_odid": "OD"}
        for p in (mock.patch.object(server, "EVENTS", self.events),
                  mock.patch.dict(promises.S, {"items": {"p1": self.item}})):
            p.start()
            self.addCleanup(p.stop)

    def write(self, events):
        with open(self.events, "w", encoding="utf-8") as f:
            f.writelines(json.dumps(e, ensure_ascii=False) + "\n" for e in events)

    def test_detail_has_context_attachments_and_nudges(self):
        ok, res = server.promise_detail("p1")
        self.assertTrue(ok)
        self.assertEqual([m["message_id"] for m in res["messages"]], ["m1", "m2", "m3"])
        cur = res["messages"][1]
        self.assertTrue(cur["current"])
        self.assertNotIn("mediaId", cur["content"])
        self.assertNotIn("[引用]", cur["content"])
        self.assertEqual(cur["quoted"], "我：图好了吗")
        self.assertEqual(cur["attachments"][0]["id"], "@abc-1")
        self.assertEqual(res["item"]["nudges"][0]["state"], "sent")
        self.assertNotIn("card", res["item"])      # 卡片审批口令不外泄
        self.assertNotIn("SECRET", json.dumps(res))

    def test_original_message_survives_log_rotation(self):
        self.write([])
        ok, res = server.promise_detail("p1")
        self.assertTrue(ok)
        self.assertEqual(len(res["messages"]), 1)
        self.assertEqual(res["messages"][0]["sender"], "李四")
        self.assertEqual(res["messages"][0]["attachments"][0]["id"], "@abc-1")

    def test_manual_item_and_missing(self):
        promises.S["items"]["p2"] = {"id": "p2", "dir": "out", "mid": None, "conv": None, "chat": "李四", "kind": "manual",
                                     "to": "李四", "what": "导出证书", "text": "导出证书", "quoted": "", "when": "2026-12-22 10:00:00",
                                     "due": "2026-12-22 11:00:00", "status": "open", "created": "2026-12-22 10:00:00"}
        ok, res = server.promise_detail("p2")
        self.assertTrue(ok)
        self.assertEqual(res["messages"], [])
        self.assertFalse(server.promise_detail("nope")[0])

    def test_long_followup_keeps_newest_and_reports_omitted(self):
        self.write([ev("m2", "2026-12-22 10:05:00", "李四", "稍等")]
                   + [ev(f"n{i}", f"2026-12-22 10:{10 + i}:00", "李四", f"第{i}条") for i in range(45)])
        _, res = server.promise_detail("p1")
        self.assertEqual(res["messages"][-1]["content"], "第44条")
        self.assertEqual(res["omitted"], 15)

    def test_list_payload_carries_readable_text(self):
        with mock.patch.object(promises, "minutes_to", return_value=1):
            it = promises.payload("in")["open"][0]
        self.assertEqual(it["excerpt"], "[图片消息]检查完这个就发给你了")

    def test_media_clean_text(self):
        self.assertEqual(media.strip_media("[图片消息](mediaId=$x) 注意：如需下载使用dws chat 命令下载"), "[图片消息]")


if __name__ == "__main__":
    unittest.main()
