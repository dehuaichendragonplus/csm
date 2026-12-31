"""监控流程的固定规则：提示、夜间攒消息、漏消息核对、只贴手势、派活简报。"""
import json
import os
import sys
import tempfile
import unittest
from datetime import datetime

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import triage  # noqa: E402
import watch_rules as w  # noqa: E402
from test_triage import Base, FakeHost, ev  # noqa: E402

at = lambda s: datetime.strptime(s, w.FMT)  # noqa: E731


class Rules(unittest.TestCase):
    def test_hints(self):
        """右边是必须命中的规则；星号表示要先问用户"""
        for text, want in (
            ("第30关的背景图存在IP侵权风险，保留的原因是什么", "版权法务*"), ("今天可以提审了吗", "提审"), ("帮忙发一下包", "要包"), ("安卓的包给我一下", "要包"),
            ("shop表改好了没", "导表"), ("BI 加一个字段", "导表"), ("谷歌后台的计费点建好了", "商店后台"), ("玩家 141776 反馈不到账", "玩家*"),
            ("把正式服的配置改成 7", "正式服*"), ("今天能发版吗", "发版*"), ("这个旧分支删掉吧", "删除*"), ("日语有漏翻", "多语言"), ("第5关有点卡顿", "性能视觉"),
            ("出个整包", "打包"),
        ):
            got = w.hints(text)
            self.assertTrue(any(f"{want.rstrip('*')}：" in g and g.startswith("【先问用户】") == want.endswith("*") for g in got), (text, got))

    def test_plain_talk_has_no_hint(self):
        for text in ("好的谢谢", "这个按钮往左一点", "明天一起吃饭", "关卡第 9 关有点难", "你看看这个", "这个红包活动不错"):
            self.assertEqual(w.hints(text), [], text)

    def test_query_goes_out_at_once(self):
        for x in ("现在测试怎么进到某个组里，这里说的b组是之前说的c组吗，晓悠那组关卡？", "包好了吗", "1.0.6 上架了没", "为什么这关这么难", "每日任务的奖励，有物品种类的个数限制吗？"):
            self.assertTrue(w.is_query(x), x)
        for x in ("启动画面要改两处，中间能不能不闪黑屏？", "帮忙改成以下配置", "体验优化3.0处理完了吗？完了就打个debug包", "资源在上传", "这个按钮点了没反应，怎么回事？", "能不能把图标换成新的？", "活动档期对过了，" * 20 + "这样行吗？"):
            self.assertFalse(w.is_query(x), x)

    def test_image_only_says_look_first(self):
        self.assertEqual(w.note("[图片消息](mediaId=$iwEc_x) 注意：如需下载使用dws chat message download-media命令下载"), w.IMAGE_NOTE)
        self.assertEqual(w.note("[图片消息](mediaId=$iwEc_x) 这里怎么是空的？"), w.QUERY_NOTE)
        self.assertEqual(w.note("收到"), "")

    def test_build_request_is_recognised(self):
        for x in ("打个最新的debug包", "出个双端测试包", "打包", "麻烦打一个安卓包"):
            self.assertTrue(any("Debug 默认只打热更" in h for h in w.hints(x)), x)

    def test_sync_art_repo_means_dll(self):
        for x in ("代码同步一下美术库", "美术库同步下代码", "打个 DLL", "git没有拉取到最新的反向同步"):
            self.assertTrue(any(h.startswith("同步美术库") for h in w.hints(x)), x)
        self.assertFalse(any(h.startswith("同步美术库") for h in w.hints("图已经传到美术库了")))

    def test_only_ack(self):
        for x in ("收到", "好的，正在处理", "@小王 收到，谢谢", "<@id1> 马上", "在看了", "ok"):
            self.assertTrue(w.only_ack(x), x)
        for x in ("好了", "收到，是 5 个还是 7 个？", "已修好，提交 abc123", "还在查", "看图二", ""):
            self.assertFalse(w.only_ack(x), x)


class NightTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.n = w.Night(tmp.name)

    def test_hold_until_morning_then_once(self):
        x = {"msg": "m1", "why_mine": "@我", "text": "帮我看看", "route": {"project": "A"}}
        self.assertFalse(self.n.hold(x, at("2026-12-31 19:59:59")))
        self.assertTrue(self.n.hold(x, at("2026-12-31 20:00:00")))
        self.assertTrue(self.n.hold(x, at("2027-01-01 08:59:59")))  # 同一条不重复记
        self.assertEqual(self.n.release(at("2027-01-01 08:59:59")), [])
        self.assertEqual([(i["msg"], i["project"]) for i in self.n.release(at("2027-01-01 09:00:00"))], [("m1", "A")])
        self.assertEqual(self.n.release(at("2027-01-01 09:01:00")), [])

    def test_ongoing_work_is_not_held(self):
        for why in ("我自己说的", "答我的提问", "打包失败"):
            self.assertFalse(self.n.hold({"msg": "m", "why_mine": why}, at("2026-12-31 23:00:00")))

    def test_off_lasts_one_night(self):
        x = {"msg": "m1", "why_mine": "@我"}
        for now in ("2026-12-31 15:00:00", "2026-12-31 22:00:00", "2027-01-01 02:00:00"):
            self.assertEqual(self.n.off(at(now)), "2027-01-01 09:00:00", now)
        self.assertFalse(self.n.hold(x, at("2027-01-01 03:00:00")))
        self.assertTrue(self.n.hold(x, at("2027-01-01 20:30:00")))
        self.n.off(at("2027-01-01 21:00:00"))
        self.assertEqual(len(self.n.release(at("2027-01-01 21:00:01"))), 1)  # 放开后，之前攒的马上交出来
        self.n.resume()
        self.assertTrue(self.n.on(at("2027-01-01 21:00:02")))


class SweepTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = tmp.name

    def go(self, rows, full=True, heard=(), log=(), now="2026-12-31 10:30:00", **kw):
        def fetch(a, b):
            self.asked = (a, b)
            return rows, full
        return w.sweep(self.dir, "陈小明", "gw", set(heard), list(log), now=at(now), fetch=fetch, **kw)

    def test_lists_what_was_never_pushed(self):
        m = lambda i, **k: {"openMessageId": i, "sender": "小王", "content": "看下这个", "chat": "项目群", "createTime": f"2026-12-31 10:00:0{i[-1]}", **k}  # noqa: E731
        rows = [m("m1"), m("m2"), m("m3"), m("m4", sender="陈小明"), m("m5", sendType="robot"), m("m6", chat="导表结果通知"), m("m7", openConversationId="gw"), m("m1"), m("m8", content="")]
        r = self.go(rows, heard=["m2", "m3"], log=[{"msg": "m2", "action": "skip", "reason": "不相关"}, {"msg": "m3", "action": "dispatch"}])
        self.assertEqual([(x["msg"], x["heard"], x.get("skipped")) for x in r["messages"]], [("m1", False, None), ("m2", True, "不相关")])
        self.assertEqual(r["not_heard"], 1)

    def test_start_moves_only_when_complete(self):
        self.go([])
        self.assertEqual(self.asked[0], "2026-12-30 10:30:00")
        self.go([], full=False, now="2026-12-31 11:00:00")
        self.assertEqual(self.asked[0], "2026-12-31 10:26:00")
        self.go([], now="2026-12-31 11:30:00")
        self.assertEqual(self.asked[0], "2026-12-31 10:26:00")
        self.go([], now="2026-12-31 11:40:00", since="2026-12-31 08:00:00")
        self.assertEqual(self.asked, ("2026-12-31 08:00:00", "2026-12-31 11:40:00"))

    def test_message_still_being_judged_waits_for_next_time(self):
        rows = [{"openMessageId": i, "sender": "小王", "content": "看下", "chat": "群", "createTime": "2026-12-31 10:28:00"} for i in ("m1", "m2")]
        self.assertEqual([x["msg"] for x in self.go(rows, heard=["m1"])["messages"]], ["m2"])  # 监听根本没收到的照样马上报
        self.assertEqual([x["msg"] for x in self.go(rows, heard=["m1"], now="2026-12-31 10:40:00")["messages"]], ["m1", "m2"])

    def test_broken_fetch_is_not_complete(self):
        class P:
            stdout = '{"error": {"code": "x"}}'
        self.assertEqual(w.list_all("a", "b", lambda *a, **k: P()), ([], False))
        P.stdout = json.dumps({"success": True, "paging": {"hasMore": True}, "result": {"conversationMessagesList": [{"title": "群", "messages": [{"content": "x"}]}]}})
        self.assertEqual(w.list_all("a", "b", lambda *a, **k: P()), ([{"content": "x", "chat": "群"}], False))


class Wired(Base):
    def test_ack_only_text_is_refused(self):
        h = FakeHost()
        self.assertIn("手势", triage.reply(self.make(), h, "q", "收到，正在处理", seen="n")["msg"])
        self.assertIn("手势", triage.send(self.make(), "c1", "标题", "收到", "k", [], lambda *a, **k: self.fail("不该发"))["msg"])
        self.assertEqual(h.sent, [])

    def test_failed_receipt_lookup_is_unknown(self):
        """查回执出错不等于没送到，报失败会让人重发"""
        out = '{"error": {"category": "internal", "message": "query digital employee message status: private MCP operation im/query_message_send_status failed"}}'
        r = triage.send(self.make(), "c1", "标题", "金币要不要乘 10", "k", [], lambda *a, **k: type("P", (), {"stdout": out, "stderr": ""})())
        self.assertEqual(r["status"], "unknown")

    def test_brief_has_every_rule_and_source(self):
        for kind in w.BRIEF:
            s = w.brief(kind, "FindTM2", "/w/FindTM2", "改商店", ev("计费点要新加吗", "m9"))
            self.assertIn("git -C /w/FindTM2", s)
            for x in ("m9", "计费点要新加吗", "商店后台：", "不要自己发钉钉"):
                self.assertIn(x, s)
        self.assertIn("中途不回大厅", w.brief("fix", "A", "/w", "t"))
        self.assertIn("只读", w.brief("query", "A", "/w", "t"))

    def test_new_sessions_open_on_worker(self):
        s = w.where("/Volumes/Work/FoodFlow1")
        for x in ("target=ssh", "host=算力机", "cwd=/Volumes/Work/FoodFlow1", "use_worktree=false"):
            self.assertIn(x, s)
        self.assertNotIn("ssh", w.where("/Users/me/Other"))  # 总控本机的项目不往算力机开
        self.assertEqual(w.real_path("/Volumes/Work/SyncManager"), w.TOOL_REPO)  # 工具自己在总控上改
        self.assertEqual(w.real_path("/Volumes/Work/FoodFlow1"), "/Volumes/Work/FoodFlow1")
        self.assertIn("ssh -n mac-worker 'git -C /Volumes/Work/FoodFlow1", w.brief("fix", "FoodFlow1", "/Volumes/Work/FoodFlow1", "t"))
        self.assertNotIn("mac-worker", w.brief("fix", "X", "/Users/me/X", "t"))
        self.assertIn("/Volumes/Work/FoodFlow1/CLAUDE.md", w.brief("fix", "FoodFlow1", "/Volumes/Work/FoodFlow1", "t"))

    def test_round_survives_a_broken_part(self):
        class Down:
            def call(self, *a, **k):
                raise OSError("断了")
        old, triage.sweep = triage.sweep, lambda t: {"complete": True}
        self.addCleanup(setattr, triage, "sweep", old)
        r = triage.round_up(self.make(), Down(), lambda *a, **k: type("P", (), {"stdout": "完成，0 个失败", "stderr": ""})())
        self.assertIn("断了", r["pending"]["error"])
        self.assertEqual((r["sweep"], r["tasks"], r["decisions"]), ({"complete": True}, [], []))


if __name__ == "__main__":
    unittest.main()
