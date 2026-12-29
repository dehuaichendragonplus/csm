"""钉钉消息分诊工具：是不是找我的、归哪个项目、什么时候该先问。"""
import json
import os
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from gateway.projects import ProjectRegistry  # noqa: E402
from triage import Triage, split_quote  # noqa: E402


def ev(content, mid="m1", chat="核心群", sender="小王", kind="all-group", when="2026-12-29 12:00:00", conv="c1", **kw):
    return {"message_id": mid, "content": content, "chat": chat, "sender": sender, "kind": kind, "create_time": when,
            "conversation_id": conv, "mentioned": False, "quoted_sender": "", **kw}


class TriageTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = tmp.name
        projects = []
        for n, alias in (("FindTM2", "findtm2"), ("RoomMatch2", "roommatch")):
            path = os.path.join(self.dir, "code", n)
            os.makedirs(path)
            projects.append({"name": n, "path": path, "aliases": [alias]})
        self.put("projects.json", projects)
        self.put("profile.json", {"user_name": "陈小明"})
        self.registry = ProjectRegistry([self.dir], scan_siblings=False)

    def put(self, name, obj):
        with open(os.path.join(self.dir, name), "w", encoding="utf-8") as f:
            json.dump(obj, f, ensure_ascii=False)

    def make(self, answer=None):
        self.prompts = []

        def ai(prompt):
            self.prompts.append(prompt)
            return json.dumps(answer)

        return Triage(self.dir, use_ai=False, ai_call=ai if answer else None, registry=self.registry)

    def test_split_quote(self):
        self.assertEqual(split_quote("好的\n[引用] 小王: 出包了吗"), ("好的", "小王", "出包了吗"))
        self.assertEqual(split_quote("好的"), ("好的", "", ""))

    def test_mine(self):
        t = self.make()
        self.assertEqual(t.mine(ev("x", kind="all-direct")), "单聊")
        self.assertEqual(t.mine(ev("x", mentioned=True)), "@我")
        self.assertEqual(t.mine(ev("行\n[引用] 陈小明: 好了")), "引用我")
        self.assertEqual(t.mine(ev("小明，包取不到")), "点名")
        self.assertEqual(t.mine(ev("包挂了"), {"is_req": True, "owner": "陈小明"}), "研判归我")
        self.assertEqual(t.mine(ev("包挂了"), {"is_req": True, "owner": "小李"}), "")
        self.assertEqual(t.mine(ev("行\n[引用] 小王: 找小明")), "")  # 引用内容里出现名字不算点名

    def test_ignored(self):
        t = self.make()
        self.assertTrue(t.ignored(ev("x", sender="陈小明")))
        self.assertTrue(t.ignored(ev("x", sender="包包下载")))
        self.assertFalse(t.ignored(ev("x")))

    def test_named_project_beats_chat_name(self):
        r = self.make().route(ev("findtm2 是双端吗", chat="roommatch核心讨论"), [])
        self.assertEqual((r["project"], r["action"]), ("FindTM2", "dispatch"))

    def test_chat_name_alone_is_not_enough(self):
        e = ev("商店图不用换", chat="roommatch核心讨论")
        r = self.make().route(e, [])
        self.assertEqual((r["action"], r["candidates"]), ("ask", ["RoomMatch2"]))
        t = self.make({"project": "RoomMatch2", "confidence": 0.95, "basis": "explicit", "reason": "群名"})
        self.assertEqual(t.route(e, [])["action"], "ask")

    def test_requirement_verdict_settles_or_conflicts(self):
        e = ev("商店图不用换", chat="roommatch核心讨论")
        self.put("ai_reqs.json", {"m1": {"project": "FindTM2"}})
        t = self.make({"project": "RoomMatch2", "confidence": 0.95, "basis": "explicit", "reason": "群名"})
        self.assertEqual((t.route(e, [])["project"], t.route(e, [])["action"]), ("FindTM2", "dispatch"))
        r = self.make().route(ev("roommatch 的商店图不用换"), [])  # 本人点了名，和研判对不上
        self.assertEqual((r["action"], r["candidates"]), ("ask", ["RoomMatch2", "FindTM2"]))
        self.assertNotIn("需求研判", json.dumps(t.route(e, [], hint=False), ensure_ascii=False))

    def test_context_only_from_same_chat_before_message(self):
        t = self.make({"project": "FindTM2", "confidence": 0.9, "basis": "content", "reason": "x"})
        evs = [ev("上文甲", "a", when="2026-12-29 11:50:00"), ev("以后的话", "b", when="2026-12-29 12:10:00"),
               ev("别的群", "c", conv="c2", when="2026-12-29 11:55:00"), ev("太久以前", "d", when="2026-12-29 08:00:00")]
        t.route(ev("继续"), evs)
        self.assertIn("上文甲", self.prompts[0])
        for x in ("以后的话", "别的群", "太久以前"):
            self.assertNotIn(x, self.prompts[0])


if __name__ == "__main__":
    unittest.main()
