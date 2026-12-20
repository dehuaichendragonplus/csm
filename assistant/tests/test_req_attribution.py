"""需求归属与跨群合并守卫：多项目反馈群里的纯图片回复不能按群名定项目、不能并进别的群的需求"""
import os
import sys
import tempfile
import unittest

os.environ["CSM_ASSISTANT_DATA"] = tempfile.mkdtemp()
sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "dashboard")))
sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

import refine  # noqa: E402
import server  # noqa: E402

MULTI = "MX5&mx11&colorbean1玩家反馈群"


class MsgProjectTest(unittest.TestCase):
    def setUp(self):
        self._cfg = server.CFG["projects"]
        server.CFG["projects"] = [
            {"name": "MergeX11", "jira": "MX11", "aliases": ["mergex11", "mx11"]},
            {"name": "MergeTM2", "jira": "MTM2", "aliases": ["mergetm2", "merge_match", "mtm2"]},
            {"name": "MergeX5", "jira": "", "aliases": ["mergex5", "mx5"]},
        ]

    def tearDown(self):
        server.CFG["projects"] = self._cfg

    def test_multi_project_chat_is_ambiguous(self):
        self.assertEqual(server.msg_project(MULTI, "[图片消息](mediaId=@x)确实领不了"), "")

    def test_content_wins_over_chat(self):
        self.assertEqual(server.msg_project(MULTI, "玩家反馈 · merge_match · 游戏故障"), "MergeTM2")
        self.assertEqual(server.msg_project("MergeX11", "玩家反馈 · merge_match"), "MergeTM2")

    def test_single_project_chat(self):
        self.assertEqual(server.msg_project("MergeX11", "订单计数坏了"), "MergeX11")

    def test_single_arg_call(self):
        # 仓库扫描 / 工作画像按仓库名单参调用 PROJECT_OF(name)，不能报错
        self.assertEqual(server.msg_project("MergeX11"), "MergeX11")

    def test_removed_project_still_recognized(self):
        # 我把 MergeTM2 / MergeX5 从项目里删掉后：多项目群名仍然算歧义，不能落到剩下的 MergeX11 上
        server.CFG["projects"] = [{"name": "MergeX11", "jira": "MX11", "aliases": ["mergex11", "mx11"]}]
        self.assertEqual(server.msg_project(MULTI, "[图片消息](mediaId=@x)确实领不了"), "")
        self.assertEqual(server.msg_project(MULTI, "玩家反馈 · merge_match · 游戏故障"), "MergeTM2")


class GuardMergeTest(unittest.TestCase):
    def setUp(self):
        refine.verdicts = {"root": {"is_req": True, "project": "MergeX11"}}
        self.by_id = {"root": {"message_id": "root", "conversation_id": "convA"}}

    def test_cross_conv_low_confidence_dropped(self):
        e = {"message_id": "m2", "conversation_id": "convB"}
        v = refine.guard_merge(e, {"merge_into": "root", "confidence": 0.45, "project": "MergeX11"}, self.by_id)
        self.assertEqual(v["merge_into"], "")
        self.assertEqual(v["merge_dropped"], "root")

    def test_cross_conv_other_project_dropped(self):
        e = {"message_id": "m2", "conversation_id": "convB"}
        v = refine.guard_merge(e, {"merge_into": "root", "confidence": 0.95, "project": "MergeTM2"}, self.by_id)
        self.assertEqual(v["merge_into"], "")

    def test_cross_conv_confident_same_project_kept(self):
        e = {"message_id": "m2", "conversation_id": "convB"}
        v = refine.guard_merge(e, {"merge_into": "root", "confidence": 0.9, "project": "MergeX11"}, self.by_id)
        self.assertEqual(v["merge_into"], "root")

    def test_same_conv_kept(self):
        e = {"message_id": "m2", "conversation_id": "convA"}
        v = refine.guard_merge(e, {"merge_into": "root", "confidence": 0.3}, self.by_id)
        self.assertEqual(v["merge_into"], "root")


if __name__ == "__main__":
    unittest.main()
