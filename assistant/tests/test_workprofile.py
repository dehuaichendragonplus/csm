import os
import sys
import tempfile
import unittest

os.environ["CSM_ASSISTANT_DATA"] = tempfile.mkdtemp()
sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "dashboard")))
sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

import refine  # noqa: E402
import workprofile  # noqa: E402

FAULT = "玩家反馈 · mergex11 · 游戏故障 \n 它一直显示新任务，但什么都没有。\n•玩家ID:  69792"


def _ev(content, chat="MergeX11", sender="工具人小龙", **kw):
    return {"kind": "all-group", "chat": chat, "sender": sender, "content": content,
            "message_id": "m1", "mentioned": False, **kw}


class TestCandidates(unittest.TestCase):
    """规则只排除纯噪声，是否该我处理交给 AI"""

    def setUp(self):
        refine.set_me(["陈德怀"])

    def test_unaddressed_group_goes_to_ai(self):
        ok, reason, cand = refine.rule_eval(_ev(FAULT))
        self.assertFalse(ok)
        self.assertTrue(cand)

    def test_at_other_still_goes_to_ai(self):
        self.assertTrue(refine.rule_eval(_ev("@张三 帮忙看下这个报错", mentioned=False))[2])

    def test_noise_filtered(self):
        self.assertFalse(refine.rule_eval(_ev("[图片]"))[2])
        self.assertFalse(refine.rule_eval(_ev("这个需求我来做", sender="陈德怀"))[2])
        self.assertFalse(refine.rule_eval(_ev("https://example.com/a"))[2])


class TestProfile(unittest.TestCase):
    def test_render(self):
        txt = workprofile.render({
            "me": ["陈德怀"], "inferred_profile": "偏代码开发", "my_projects": ["MergeX11"],
            "repos": [{"name": "RoomMatch2", "project": "RoomMatch2", "mine": 3, "my_last": "2026-12-19",
                       "subjects": ["fix: 修复"], "last_any": "2026-12-19"},
                      {"name": "MergeX11", "project": "MergeX11", "mine": 0, "my_last": "",
                       "subjects": [], "last_any": "2026-11-25"}],
            "recent_reqs": ["RoomMatch2：去 SDK 提审"], "my_chats": [("RoomMatch2", 5)],
            "corrections": ["认领为我的：[MergeX11] 工具人小龙：玩家反馈 · 游戏故障"]})
        self.assertIn("RoomMatch2（项目 RoomMatch2）：3 次", txt)
        self.assertIn("近期没有提交：MergeX11(2026-11-25)", txt)
        self.assertIn("手动纠正", txt)
        self.assertIn("认领为我的", txt)

    def test_prompt_contains_profile(self):
        refine.set_me(["陈德怀"])
        p = refine.build_prompt([_ev(FAULT, message_id="m1", create_time="2026-12-20 02:22:01")],
                                {"m1": []}, [], profile="- 画像占位XYZ")
        self.assertIn("画像占位XYZ", p)
        self.assertIn("不要只看有没有 @陈德怀", p)


if __name__ == "__main__":
    unittest.main()
