import json
import os
import sys
import tempfile
import unittest
from unittest import mock

os.environ["CSM_ASSISTANT_DATA"] = os.environ.get("CSM_ASSISTANT_DATA", "") if "csm-test-data-" in os.environ.get("CSM_ASSISTANT_DATA", "") else tempfile.mkdtemp()
sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "dashboard")))

import persona as P  # noqa: E402
import workprofile as W  # noqa: E402

ME = ["陈德怀"]
REPO = {"name": "MergeX11", "project": "MergeX11", "total": 9, "work_subjects": ["fix: 战令", "feat: 棋盘"], "kinds": {"fix": 5}}


def ev(sender, text, chat="李丹", kind="all-direct", i=0):
    return {"sender": sender, "content": text, "chat": chat, "kind": kind, "create_time": f"2026-12-20 10:00:{i:02d}"}


def talk():
    return [ev("李丹", "帮忙出个新包", i=0), ev("陈德怀", "哪个分支？需要正式证书吗", i=1), ev("陈德怀", "18 点前给你", i=2),
            ev("陈德怀", "包好了你验证下", i=3), ev("李丹", "证书也更新一下", i=4)]


class TestCollect(unittest.TestCase):
    def test_only_my_own_words(self):
        extra = [ev("陈德怀", "🤖 需要你确认：排查", chat="陈德怀", i=5), ev("陈德怀", "已处理：助手代发的结果说明", i=6),
                 ev("陈德怀", "很长的汇报" * 40, i=7), ev("陈德怀", "[OK]", i=8), ev("包包下载", "MergeX11 出包了", chat="打包群", kind="all-group", i=9)]
        m = P.collect(talk() + extra, ME, [REPO], ["MergeX11：修战令"], sent={P._key("已处理：助手代发的结果说明")})
        mine = [v for k, v in m["ev"].items() if k.startswith("M")]
        self.assertEqual(len(mine), 3)
        self.assertIn("上文 李丹：帮忙出个新包", mine[0])
        self.assertEqual([p["name"] for p in m["people"]], ["李丹"])  # 私聊对象算，机器人不算


class TestVerify(unittest.TestCase):
    def setUp(self):
        self.m = P.collect(talk(), ME, [REPO], ["MergeX11：修战令"], sent=set())

    def v(self, **kw):
        return P.verify(kw, self.m)

    def test_fake_or_thin_evidence_dropped(self):
        d = self.v(work=[{"name": "战令", "share": "主要", "ev": ["C1", "T1"]}, {"name": "编造", "ev": ["C1", "C99"]}],
                   style=[{"text": "先问清分支", "ev": ["M1", "M2", "M3"]}, {"text": "套话", "ev": ["M1", "C1", "C2"]}])
        self.assertEqual([w["name"] for w in d["work"]], ["战令"])
        self.assertEqual([s["text"] for s in d["style"]], ["先问清分支"])
        self.assertTrue(d["style"][0]["single"])

    def test_people(self):
        d = self.v(people=[{"name": "李丹", "asks": "出包", "how": "态度急躁", "ev": ["P1-1", "P1-2"]},
                           {"name": "王五", "asks": "出包", "ev": ["P1-1"]}])
        self.assertEqual([p["name"] for p in d["people"]], ["李丹"])
        self.assertEqual(d["people"][0]["how"], "")  # 人身评价不写

    def test_direction(self):
        """我找对方做的事不能写成「常找我」：asks 只认对方的话且至少两条，gives 只认我对 TA 说的话"""
        d = self.v(people=[{"name": "李丹", "asks": "更新表", "ev": ["M1", "P1-1"], "gives": "验证包", "gives_ev": ["M2", "M3", "P1-1"]},
                           ])
        self.assertEqual((d["people"][0]["asks"], d["people"][0]["gives"]), ("", "验证包"))
        for once in ({"asks": "出包", "ev": ["P1-1"]}, {"gives": "验证包", "gives_ev": ["M3", "P1-1"]}):  # 只有一次不算「常」
            self.assertFalse(self.v(people=[{"name": "李丹", **once}])["people"])

    def test_malformed(self):
        self.assertFalse(any(P.verify({"work": "x", "people": [1], "style": [{"text": "a", "ev": "M1"}]}, self.m).values()))


class TestRefresh(unittest.TestCase):
    def setUp(self):
        d = tempfile.mkdtemp()
        for k, v in (("PERSONA_FILE", os.path.join(d, "p.json")), ("DATA_DIR", d)):
            p = mock.patch.object(P, k, v)
            p.start()
            self.addCleanup(p.stop)

    def run_(self, reply, **kw):
        with mock.patch.object(P.agent, "call_claude", return_value=reply) as c:
            return P.refresh(talk(), ME, [REPO], dws=False, **kw), c.call_count

    def test_cache_and_failure(self):
        good = json.dumps({"work": [{"name": "战令", "ev": ["C1", "C2"]}],
                           "people": [{"name": "李丹", "projects": ["FoodFlow1"], "asks": "出包", "ev": ["P1-1", "P1-2"]}]})
        c, n = self.run_((True, good, None, None))
        self.assertEqual((n, c["reason"]), (1, "首次分析"))
        self.assertEqual(self.run_((True, good, None, None))[1], 0)          # 没变化不花 token
        c, n = self.run_((False, "超时", None, None), notes="我是系统策划")
        self.assertEqual((n, c["data"]["work"][0]["name"]), (1, "战令"))      # 失败沿用上次
        self.assertEqual(self.run_((False, "", None, None), notes="我是系统策划")[1], 0)  # 且不连续重试
        txt = W.render({"repos": [], "memory": "人物：李丹｜QA｜旧\n人物：小龙｜机器人｜MergeX11"})
        self.assertIn("人物：李丹｜未登记｜FoodFlow1｜常找我：出包", txt)
        self.assertNotIn("｜旧", txt)
        self.assertIn("人物：小龙｜机器人", txt)
        self.assertIn("工作内容：战令", txt)


if __name__ == "__main__":
    unittest.main()
