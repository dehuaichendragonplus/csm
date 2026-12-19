import os
import sys
import tempfile
import unittest

_TMP = tempfile.mkdtemp()
os.environ["CSM_ASSISTANT_DATA"] = _TMP
sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "dashboard")))
sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

import monitor_dws as base  # noqa: E402
import refine  # noqa: E402

FAULT = ("玩家反馈 · mergex11 · 游戏故障 \n 它一直显示新任务，但什么都没有，我可能得退游了。 \n"
         " •情绪 / 类型:  负面 / 游戏故障\n•玩家ID:  69792\n•地区:  US")
PRAISE = "玩家反馈 · mergex11 · 好评 \n 很好玩！\n•情绪 / 类型:  正面 / 好评"


def _ev(content, chat="MergeX11"):
    return {"kind": "all-group", "chat": chat, "sender": "工具人小龙", "content": content,
            "message_id": "m1", "mentioned": False}


class TestPlayerFeedback(unittest.TestCase):
    def setUp(self):
        refine.PROJECTS = lambda: ["MergeX11", "MergeTM2"]
        alias = {"mergex11": "MergeX11", "merge_match": "MergeTM2"}
        refine.PROJECT_OF = lambda *t: next((v for k, v in alias.items() if k in " ".join(t).lower()), "")
        refine.set_me(["陈德怀"])

    def test_player_fault_parse(self):
        self.assertEqual(base.player_fault(FAULT), ("mergex11", "游戏故障"))
        self.assertIsNone(base.player_fault(PRAISE))
        self.assertIsNone(base.player_fault("聊聊游戏故障"))

    def test_classify_hits_fault(self):
        ok, reason = base.classify("MergeX11", "工具人小龙", FAULT, 1, base.load_config(), [])
        self.assertTrue(ok)
        self.assertIn("游戏故障", reason)

    def test_rule_eval_group_not_at_me(self):
        ok, reason, cand = refine.rule_eval(_ev(FAULT))
        self.assertTrue(ok and cand)
        self.assertIn("MergeX11", reason)
        self.assertEqual(refine.rule_eval(_ev(PRAISE))[1], "群聊未指向我")

    def test_rule_eval_not_my_project(self):
        refine.PROJECTS = lambda: ["RoomMatch2"]
        self.assertEqual(refine.rule_eval(_ev(FAULT))[1], "群聊未指向我")


if __name__ == "__main__":
    unittest.main()
