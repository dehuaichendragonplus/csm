import os
import subprocess
import sys
import tempfile
import time
import unittest

os.environ["CSM_ASSISTANT_DATA"] = tempfile.mkdtemp()
sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "dashboard")))
sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

import learning as L  # noqa: E402

NOW = time.time()


def ts(days_ago):
    return time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(NOW - days_ago * 86400))


def ev(mid, sender, content, chat="MergeX11", days=1, conv="c1", **kw):
    return {"message_id": mid, "sender": sender, "content": content, "chat": chat, "conversation_id": conv,
            "kind": "all-group", "create_time": ts(days), **kw}


PO = lambda *t: "MergeX11" if "mergex11" in " ".join(t).lower() else ""


class TestImplicit(unittest.TestCase):
    def test_quote_reply_reply_task_and_stale(self):
        events = [
            ev("a", "策划甲", "战令第三档奖励领取不了，帮忙看下", days=2),
            ev("b", "陈德怀", "我看下\n[引用] 策划甲: 战令第三档奖励领取不了，帮忙看下", days=1.9, quoted_sender="策划甲"),
            ev("c", "QA乙", "小棋盘升级卡死", days=10),
            ev("d", "QA乙", "体力商店图标错位", days=1),
            ev("e", "运营丙", "明天活动上线", days=1),
        ]
        verdicts = {"c": {"is_req": True}, "e": {"is_req": True}}
        imp = L.implicit_labels(events, verdicts, {}, {}, {"d": {}}, [{"meta": {"ids": ["e"]}}], ["陈德怀"], now=NOW)
        self.assertEqual(imp["a"]["src"], "我引用回复了")
        self.assertTrue(imp["d"]["label"])      # 面板回复
        self.assertTrue(imp["e"]["label"])      # 自动执行
        self.assertFalse(imp["c"]["label"])     # 判给我但 7 天没动
        merged = L.merged_labels(imp, {"c": True})
        self.assertTrue(merged["c"]["label"])   # 手动认领优先
        self.assertEqual(merged["c"]["src"], "手动认领")


class TestPeople(unittest.TestCase):
    def test_people_line(self):
        events = [ev(f"m{i}", "策划甲", f"第{i}个需求要改下战令") for i in range(4)]
        events += [ev(f"n{i}", "美术丁", f"新切图第{i}版已上传") for i in range(16)]
        labels = {f"m{i}": {"label": True, "src": "x", "w": 1} for i in range(3)}
        rows = L.people_stats(events, labels, {}, ["陈德怀"])
        line = L.people_line(rows)
        self.assertIn("常给我派活：策划甲(3/4)", line)
        self.assertIn("很少涉及我：美术丁(0/16)", line)
        self.assertIn("策划甲｜常在 MergeX11", L.people_source(rows))


class TestModules(unittest.TestCase):
    def test_module_hint_from_git(self):
        repo = tempfile.mkdtemp()
        run = lambda *a, **kw: subprocess.run(["git", "-C", repo, *a], check=True, capture_output=True, **kw)
        run("init")
        for who, subj, n in (("me@x.com", "feat(战令): 战令通行证宝箱", 5), ("other@x.com", "fix: 小棋盘道具图标", 4),
                             ("other@x.com", "chore: 杂项", 30)):
            for i in range(n):
                env = dict(os.environ, GIT_AUTHOR_NAME=who.split("@")[0], GIT_AUTHOR_EMAIL=who,
                           GIT_COMMITTER_NAME="c", GIT_COMMITTER_EMAIL="c@x.com")
                run("commit", "--allow-empty", "-m", f"{subj} {i}", env=env)
        idx = L.build_module_index(repo)
        self.assertIn("通行证", idx["terms"])
        L._modules["repos"] = {repo: {"project": "MergeX11", **idx}}
        hint = L.module_hint("玩家说通行证宝箱领不了", "MergeX11", ["me@x.com"])
        self.assertIn("我 5", hint)
        hint2 = L.module_hint("小棋盘道具图标不对", "MergeX11", ["me@x.com"])
        self.assertIn("我 0", hint2)
        self.assertIn("other", hint2)
        self.assertEqual(L.module_hint("今天天气不错", "MergeX11", ["me@x.com"]), "")


class TestCasesAndRules(unittest.TestCase):
    def test_similar_cases(self):
        events = [ev("a", "工具人小龙", "玩家反馈 · mergex11 · 游戏故障 战令宝箱领不了"),
                  ev("b", "运营丙", "周五团建", chat="闲聊群")]
        labels = {"a": {"label": True, "src": "手动认领", "w": 1.5}, "b": {"label": False, "src": "手动否决", "w": 1.5}}
        cases = L.build_cases(events, labels, {}, PO, {"a": {"commits": ["fix(战令): 宝箱领取校验"]}})
        sim = L.similar_cases(ev("x", "工具人小龙", "玩家反馈 · mergex11 · 游戏故障 任务红点常亮"), cases, "MergeX11")
        self.assertEqual([c["id"] for c in sim], ["a"])
        self.assertIn("上次处理改了：fix(战令): 宝箱领取校验", L.case_line(sim[0]))

    def test_learn_rules_only_negative_and_revoked_by_claim(self):
        events = [ev(f"m{i}", "工具人小龙", f"玩家反馈 · merge_match · 游戏故障 第{i}条", chat="MergeTM2") for i in range(7)]
        verdicts = {f"m{i}": {"is_req": False, "ts": NOW} for i in range(7)}
        rules = L.learn_rules(events, verdicts, {}, {})
        self.assertEqual(len(rules), 1)
        sig = next(iter(rules))
        self.assertTrue(sig.startswith("MergeTM2|工具人小龙|玩家反馈"))
        # 认领过一次 → 规则失效
        self.assertEqual(L.learn_rules(events, verdicts, {"m3": {"label": True, "src": "手动认领", "w": 1.5}}, {}), {})
        # 画像变化前的 AI 判定不作为依据
        self.assertEqual(L.learn_rules(events, verdicts, {}, {}, epoch_ts=NOW + 10), {})
        # 不足样本不学
        self.assertEqual(L.learn_rules(events[:5], verdicts, {}, {}), {})


class TestReview(unittest.TestCase):
    def test_review_and_quality(self):
        events = [ev(f"m{i}", "x", "y", days=0) for i in range(12)]
        verdicts = {f"m{i}": {"is_req": True} for i in range(10)}
        verdicts.update({"m10": {"is_req": False}, "m11": {"is_req": False, "auto_rule": "s"}})
        labels = {f"m{i}": {"label": i < 5, "src": "x", "w": 1} for i in range(10)}
        labels["m10"] = {"label": True, "src": "x", "w": 1}
        r = L.review(events, verdicts, labels, now=NOW)
        cur = r["this"]
        self.assertEqual((cur["judged"], cur["confirmed"], cur["wrong"], cur["missed"], cur["auto_skipped"]), (10, 5, 5, 1, 1))
        self.assertEqual(cur["precision"], 0.5)
        self.assertIn("准确率 50%", r["text"])
        self.assertIn("准确率降到 50%", L.quality_drop(r))


class TestOutcome(unittest.TestCase):
    def test_handled_ts_year(self):
        ref = time.mktime(time.strptime("2026-12-30 10:00", "%Y-%m-%d %H:%M"))
        self.assertEqual(time.strftime("%Y-%m-%d", time.localtime(L._handled_ts("01-02 09:00", ref))), "2027-01-02")


if __name__ == "__main__":
    unittest.main()
