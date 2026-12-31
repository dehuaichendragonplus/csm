import json
import os
import sys
import tempfile
import threading
import unittest

os.environ["CSM_ASSISTANT_DATA"] = os.environ.get("CSM_ASSISTANT_DATA", "") if "csm-test-data-" in os.environ.get("CSM_ASSISTANT_DATA", "") else tempfile.mkdtemp()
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


class TestRedistill(unittest.TestCase):
    """AI 重新提炼只在合适时机触发，避免频繁消耗 token"""
    NOW = 1_800_000_000
    DAY = 86400

    def _cache(self, days_ago, **kw):
        return {"text": "x", "version": workprofile.PROMPT_VERSION, "at": self.NOW - days_ago * self.DAY,
                "mem_projects": ["MergeX11"], "git_projects": ["MergeX11"], **kw}

    def _mems(self, changed_days_ago):
        return [{"name": "MergeX11", "_mtimes": [self.NOW - d * self.DAY for d in changed_days_ago]}]

    def r(self, cache, mems, git=("MergeX11",)):
        return workprofile.redistill_reason(cache, mems, list(git), now=self.NOW)

    def test_first_time(self):
        self.assertEqual(self.r({}, self._mems([])), "首次生成")

    def test_no_change_never_redistills(self):
        self.assertEqual(self.r(self._cache(60), self._mems([90])), "")

    def test_cooldown_blocks_many_changes(self):
        self.assertEqual(self.r(self._cache(1), self._mems([0.5] * 30)), "")

    def test_new_project_bypasses_cooldown(self):
        self.assertIn("RoomMatch2", self.r(self._cache(0.1), self._mems([]), git=("MergeX11", "RoomMatch2")))

    def test_enough_changes_after_cooldown(self):
        self.assertIn("12 条", self.r(self._cache(4), self._mems([1] * 12)))

    def test_few_changes_wait_until_max_age(self):
        self.assertEqual(self.r(self._cache(5), self._mems([1, 2])), "")
        self.assertIn("超过 14 天", self.r(self._cache(15), self._mems([1, 2])))

    def test_prompt_upgrade(self):
        self.assertEqual(self.r(self._cache(1, version="old"), self._mems([])), "提炼规则升级")


class TestProfile(unittest.TestCase):
    def test_notes_and_confirm(self):
        workprofile.save_user(notes="MergeTM2 也归我", confirmed_at="")
        self.assertFalse(workprofile.confirmed())
        txt = workprofile.render({"me": [], "repos": [], "memory": ""})
        self.assertIn("本人补充（最高优先）：MergeTM2 也归我", txt)
        workprofile.save_user(confirmed_at="2026-12-20 10:00")
        self.assertTrue(workprofile.confirmed())
        workprofile.save_user(notes="", confirmed_at="")

    def test_broken_file_is_recovered(self):
        """2026-12-30 文件末尾多出半截旧内容，读不出来就被当成没确认过画像，需求研判停了一天多"""
        self.addCleanup(workprofile.save_user, notes="", confirmed_at="")
        good = json.dumps({"notes": "补充", "confirmed_at": "2026-12-26 18:14"}, ensure_ascii=False, indent=1)
        with open(workprofile.USER_FILE, "w", encoding="utf-8") as f:
            f.write(good + '2-26 18:14"\n}')
        self.assertTrue(workprofile.confirmed())
        self.assertEqual(workprofile.user_problem(), "")
        workprofile.save_user(notes="新补充")
        with open(workprofile.USER_FILE, encoding="utf-8") as f:
            self.assertEqual(json.load(f), {"notes": "新补充", "confirmed_at": "2026-12-26 18:14"})

    def test_unreadable_file_is_reported_and_kept(self):
        self.addCleanup(workprofile.save_user, notes="", confirmed_at="")
        bad = workprofile.USER_FILE + ".bad"
        self.addCleanup(lambda: os.path.exists(bad) and os.remove(bad))
        with open(workprofile.USER_FILE, "w", encoding="utf-8") as f:
            f.write('{"notes": "写到一半')
        self.assertFalse(workprofile.confirmed())
        self.assertIn("读不出来", workprofile.user_problem())
        workprofile.save_user(notes="x")  # 覆盖之前留一份，别把原来的内容弄没了
        with open(bad, encoding="utf-8") as f:
            self.assertIn("写到一半", f.read())
        self.assertEqual(workprofile.user_problem(), "")

    def test_concurrent_writes_keep_file_whole(self):
        """面板点保存和后台重算画像会同时写，文件要一直完整，谁的字段都不能丢"""
        self.addCleanup(workprofile.save_user, notes="", confirmed_at="", last_text="")
        workprofile.save_user(confirmed_at="2026-12-26 18:14")
        errors = []

        def work(key, size):
            try:
                for i in range(150):
                    workprofile.save_user(**{key: str(i % 10) * (size * (i % 5 + 1))})
                    with open(workprofile.USER_FILE, encoding="utf-8") as f:
                        json.load(f)
            except Exception as ex:
                errors.append(repr(ex))
        ts = [threading.Thread(target=work, args=a) for a in (("notes", 50), ("last_text", 4000), ("other", 900))]
        [x.start() for x in ts]
        [x.join() for x in ts]
        self.assertEqual(errors, [])
        u = workprofile.load_user()
        self.assertEqual((u["confirmed_at"], len(u["notes"]), len(u["last_text"])), ("2026-12-26 18:14", 250, 20000))

    def test_render(self):
        txt = workprofile.render({
            "me": ["陈德怀"], "role": "程序", "inferred_profile": "偏代码开发", "my_projects": ["MergeX11"],
            "memory": "- 角色：客户端程序\n- MergeX11｜长期主力",
            "repos": [{"name": "RoomMatch2", "project": "RoomMatch2", "total": 120, "first": "2025-06-01",
                       "my_last": "2026-12-19", "months": 14, "topics": ["ios_check"], "long_subjects": [],
                       "mine": 3, "subjects": ["fix: 修复"], "last_any": "2026-12-19"},
                      {"name": "NewDragonSDK", "project": "", "total": 0, "first": "", "my_last": "", "months": 0,
                       "topics": [], "long_subjects": [], "mine": 0, "subjects": [], "last_any": "2026-05-08"}],
            "recent_reqs": ["RoomMatch2：去 SDK 提审"], "my_chats": [("RoomMatch2", 5)],
            "corrections": ["认领为我的：[MergeX11] 工具人小龙：玩家反馈 · 游戏故障"]})
        self.assertIn("近2年提交：RoomMatch2 120次/14月", txt)
        self.assertIn("无我提交：NewDragonSDK", txt)
        self.assertNotIn("fix: 修复", txt)  # 提交说明只用于提炼，不进研判画像
        self.assertLess(len(txt), 600)
        self.assertIn("MergeX11｜长期主力", txt)
        self.assertIn("不接：策划", txt)
        self.assertNotIn("认领为我的", txt)  # 纠正改为按相似度逐条附先例，不再整表进画像

    def test_collect_memories(self):
        home = tempfile.mkdtemp()
        os.environ["CLAUDE_CONFIG_DIR"] = home
        try:
            for key, body in (("-Volumes-Work-MergeX11", "- [发版](a.md) — 发版流程"),
                              ("-private-tmp-claude-scratchpad", "- 临时"),
                              ("-Users-x-Documents-dragonplus-xiaoshuo", "- 小说大纲")):
                d = os.path.join(home, "projects", key, "memory")
                os.makedirs(d)
                open(os.path.join(d, "MEMORY.md"), "w", encoding="utf-8").write(body)
                open(os.path.join(d, "a.md"), "w", encoding="utf-8").write("---\nmetadata:\n  type: user\n---\n我是客户端")
            mems = workprofile.collect_memories(lambda t: "MergeX11" if "mergex11" in t.lower() else "")
            self.assertEqual([m["project"] for m in mems], ["MergeX11"])  # 临时目录、个人项目被跳过
            self.assertIn("我是客户端", mems[0]["user"][0])
            src = workprofile.memory_source(mems)
            self.assertIn("发版流程", src)
        finally:
            os.environ.pop("CLAUDE_CONFIG_DIR", None)

    def test_prompt_contains_profile(self):
        refine.set_me(["陈德怀"])
        p = refine.build_prompt([_ev(FAULT, message_id="m1", create_time="2026-12-20 02:22:01")],
                                {"m1": []}, [], profile="- 画像占位XYZ")
        self.assertIn("画像占位XYZ", p)
        self.assertIn("不论是否 @陈德怀", p)


if __name__ == "__main__":
    unittest.main()
