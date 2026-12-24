"""美术资源到达消息按普通需求处理：进需求列表、同一波合并、不再单独自动接力"""
import json
import os
import sys
import tempfile
import unittest
from datetime import datetime, timedelta
from unittest import mock

os.environ["CSM_ASSISTANT_DATA"] = tempfile.mkdtemp()
sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "dashboard")))
sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

import refine  # noqa: E402
import server  # noqa: E402


class ResRequirementTest(unittest.TestCase):
    def setUp(self):
        for target, name, value in ((refine, "_me", ["张三"]), (server, "me_name", lambda: "张三")):
            patcher = mock.patch.object(target, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)

    def collect(self, events):
        fd, path = tempfile.mkstemp()
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.writelines(json.dumps(e, ensure_ascii=False) + "\n" for e in events)
        old = server.EVENTS
        server.EVENTS = path
        try:
            server.collect_messages()
            return {r["message_id"]: r for r in server.data["requirements"]}
        finally:
            server.EVENTS = old
            os.remove(path)

    def msg(self, mid, content, minutes_ago, mentioned=True):
        when = (datetime.now() - timedelta(minutes=minutes_ago)).strftime("%Y-%m-%d %H:%M:%S")
        return {"message_id": mid, "conversation_id": "c1", "chat": "美术群", "sender": "小美",
                "content": content, "mentioned": mentioned, "create_time": when, "kind": "at-me"}

    def test_weak_upload_message_becomes_requirement(self):
        r = self.collect([self.msg("m1", "上传了", 10)])["m1"]
        self.assertTrue(r["res"] and r["show"] and r["ai"]["is_req"])
        self.assertIn("资源到达", r["ai"]["title"])
        self.assertTrue(server.req_assigned([r]))

    def test_same_wave_is_one_requirement(self):
        got = self.collect([self.msg("m1", "美术库资源推上去了", 30), self.msg("m2", "上传了", 10)])
        self.assertEqual(got["m2"]["req_root"], "m1")

    def test_not_addressed_to_me_is_ignored(self):
        got = self.collect([self.msg("m1", "上传了", 10, mentioned=False)])
        self.assertNotIn("m1", got)

    def test_context_carries_relay_hint(self):
        got = self.collect([self.msg("m1", "上传了", 10)])
        self.assertIn("Res 指针", server.req_ctx("m1", [got["m1"]])["context"])


if __name__ == "__main__":
    unittest.main()
