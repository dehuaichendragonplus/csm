"""美术在我负责项目的群里直接发设计稿文件（PSD 等）= 换界面需求，必须进研判候选。
真实漏接：12-21 room2美术群，美术只发了「[文件] 局内整理发.psd」和一张效果图，没有任何文字、没有 @。
文件消息以「[文件]」开头，被当成系统提示噪声在换界面判断之前就丢掉了。"""
import os
import sys
import tempfile
import unittest
from unittest import mock

os.environ.setdefault("CSM_ASSISTANT_DATA", tempfile.mkdtemp())
sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "dashboard")))
import refine  # noqa: E402

PSD = "[文件] 局内整理发.psd fileId: QPGYqjpJYdPLvq44s0A3GEP3Vakx1Z5N 注意：如需下载使用dws drive download命令下载"
IMG = "[图片消息](mediaId=$iwEeAqNwbmcDAQTRAwAF0QXJBrAkjTJ_uqkcnAr3rsc1vgcAB9Ij00OuCAAJomltCgAL0gAVrMg) 注意：如需下载使用dws chat download命令下载"


def ev(content, mid="m1", chat="room2美术", sender="徐田", when="2026-12-21 18:59:51", **kw):
    return {"kind": "all-group", "chat": chat, "sender": sender, "content": content, "mentioned": False,
            "message_id": mid, "conversation_id": "c-" + chat, "create_time": when, **kw}


class Base(unittest.TestCase):
    def setUp(self):
        refine.set_me(["陈德怀"])
        for name, val in (("PROJECTS", lambda: ["RoomMatch2"]),
                          ("PROJECT_OF", lambda chat, content="", *a: "RoomMatch2" if "room2" in chat.lower() else
                           "OtherGame" if "other" in chat.lower() else "")):
            p = mock.patch.object(refine, name, val)
            p.start()
            self.addCleanup(p.stop)


class TestDesignFileIsRequirement(Base):
    def test_psd_file_in_my_project_chat_is_candidate(self):
        ok, reason, cand = refine.rule_eval(ev(PSD))
        self.assertTrue(cand)
        self.assertTrue(ok)
        self.assertIn("RoomMatch2", reason)

    def test_other_design_formats(self):
        for name in ("主界面改版.psb", "shop_v2.PSD", "活动弹窗.fig", "结算页.sketch"):
            self.assertTrue(refine.rule_eval(ev(f"[文件] {name} fileId: abcDEF123 注意：如需下载使用dws drive download命令下载"))[2], name)

    def test_psd_in_direct_chat_is_candidate(self):
        ok, reason, cand = refine.rule_eval(ev(PSD, kind="all-direct", chat="徐田"))
        self.assertFalse(cand)          # 单聊认不出项目：仍按原规则，不强行认成换界面需求
        with mock.patch.object(refine, "PROJECT_OF", lambda *a: "RoomMatch2"):
            self.assertTrue(refine.rule_eval(ev(PSD, kind="all-direct", chat="徐田"))[2])

    def test_not_my_project_or_my_own_file_stays_noise(self):
        self.assertFalse(refine.rule_eval(ev(PSD, chat="other美术"))[2])          # 不是我负责的项目
        self.assertFalse(refine.rule_eval(ev(PSD, chat="闲聊群"))[2])              # 认不出项目
        self.assertFalse(refine.rule_eval(ev(PSD, sender="陈德怀"))[2])            # 我自己发的

    def test_other_files_and_plain_noise_stay_noise(self):
        for c in ("[文件] 排期表.xlsx fileId: QPGYqjpJ 注意：如需下载使用dws drive download命令下载",
                  "[文件] build_log.txt fileId: xx", "[动画表情]", "[语音]"):
            self.assertFalse(refine.rule_eval(ev(c))[2], c)

    def test_random_ids_do_not_look_like_design_files(self):
        """fileId / mediaId 是随机串，里面碰巧出现 psd / psb 不能当成换界面需求"""
        self.assertFalse(refine.ui_reskin(ev("[文件] 排期表.xlsx fileId: QPGYpsdJYdPLvq44PSBs0A3 注意：如需下载使用dws drive download命令下载")))
        self.assertFalse(refine.ui_reskin(ev("[图片消息](mediaId=$iwEeAqNwPsDbmcDAQTRpsbAwAF0QX) 注意：如需下载使用dws chat download命令下载")))
        self.assertEqual(refine.ui_reskin(ev("新的效果图发群里了，按这个换一下")), "RoomMatch2")


class TestPromptHints(Base):
    def test_design_file_hint_reaches_ai(self):
        e = ev(PSD)
        e["rule_req"], e["rule_reason"], e["candidate"] = refine.rule_eval(e)
        with mock.patch.object(refine, "profile_text", return_value="程序"), mock.patch.object(refine, "hint_lines", return_value=""):
            prompt = refine.build_prompt([e], {"m1": []}, [])
        self.assertIn("局内整理发.psd", prompt)
        self.assertIn("设计稿", prompt)
        self.assertIn("换界面", prompt)

    def test_companion_image_points_to_design_file(self):
        """紧跟设计稿的效果图：提示 AI 并到设计稿那条需求上，而不是判成「无上下文的纯图片」"""
        psd, img = ev(PSD, mid="m1"), ev(IMG, mid="m2", when="2026-12-21 18:59:59")
        img["rule_req"], img["rule_reason"], img["candidate"] = refine.rule_eval(img)
        with mock.patch.object(refine, "profile_text", return_value="程序"), mock.patch.object(refine, "hint_lines", return_value=""):
            prompt = refine.build_prompt([img], {"m2": [psd]}, [])
            self.assertIn("效果图", prompt)
            self.assertIn("merge_into", prompt.split("消息列表：")[1])
            self.assertIn("m1", prompt.split("消息列表：")[1])
            far = ev(IMG, mid="m3", when="2026-12-21 20:30:00")
            self.assertNotIn("效果图", refine.build_prompt([far], {"m3": [psd]}, []).split("消息列表：")[1])
            other = ev(IMG, mid="m4", sender="别人", when="2026-12-21 19:00:10")
            self.assertNotIn("效果图", refine.build_prompt([other], {"m4": [psd]}, []).split("消息列表：")[1])

    def test_candidates_context_includes_design_file(self):
        psd, img = ev(PSD, mid="m1"), ev(IMG, mid="m2", when="2026-12-21 18:59:59")
        with mock.patch.object(refine, "recent_events", return_value=[psd, img]):
            cands, context = refine.candidates()
        self.assertEqual([c["message_id"] for c in cands], ["m1", "m2"])
        self.assertEqual([c["message_id"] for c in context["m2"]], ["m1"])


if __name__ == "__main__":
    unittest.main()
