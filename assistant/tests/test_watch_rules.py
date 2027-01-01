"""监控流程的固定规则：提示、休息时间不打扰、漏消息核对、只贴手势、派活简报。"""
import json
import os
import sys
import tempfile
import unittest
from datetime import datetime
from unittest import mock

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
        self.assertEqual(w.lane("[图片消息](mediaId=$iwEc_x) 注意：如需下载使用dws chat message download-media命令下载", why="单聊")["why"], w.IMAGE_NOTE)
        self.assertEqual(w.lane("[图片消息](mediaId=$iwEc_x) 这里怎么是空的？", why="单聊")["to"], w.AGENT)

    def test_lane(self):
        """该谁做。右边是去处"""
        for text, want in (
            ("@陈小明 每日任务的奖励，有物品种类的个数限制吗？", w.AGENT), ("之前那7张就是上面的那些吗，结论已给你", w.AGENT), ("@陈小明 活动改成本地配置", w.SESSION),
            ("引导优化 记得从 room match2挪过来", w.SESSION), ("打个最新的debug包", w.NOW), ("安卓的包给我一下", w.NOW), ("代码同步一下美术库", w.NOW), ("好的谢谢", w.NOW),
            ("之后我看看怎么处理下导表服务的并发问题", w.NOW), ("把正式服的配置改成 7", w.ASK_USER), ("这张图有侵权风险，换掉吧", w.ASK_USER), ("给玩家补发一下金币", w.ASK_USER),
            ("测完了，主仓 55fac8cd9：" + "进度和奖励都正常，改成本地配置后再测一遍；" * 8, w.NOW), ("金币特效的颜色请对调一下。" + "寻找用紫币、整理用金币；" * 12, w.SESSION),
        ):
            self.assertEqual(w.lane(text, why="@我", project="A", action="dispatch", msg="m", names=["陈小明", "小明"])["to"], want, text)

    def test_lane_never_loosens_ask(self):
        """碰到要先问的：查可以派只读的，改一律先问，归属再有把握、单子再急也一样"""
        q = w.lane("正式服的活动开了没有？", why="@我", project="A", action="dispatch", msg="m")
        self.assertEqual(q["to"], w.AGENT)
        self.assertIn("答复或动手前先问用户", q["why"])
        self.assertIn("--kind query", q["cmd"])
        for text in ("正式服挂了，马上改一下", "今天就要上线，帮忙合 release", "删掉旧分支"):
            r = w.lane(text, why="@我", project="A", action="dispatch", msg="m", open_tasks=[{"title": "t", "status": "open"}])
            self.assertEqual((r["to"], r.get("cmd")), (w.ASK_USER, None), text)
        self.assertIn("先问用户", w.lane("删除按钮点了没反应", why="Jira 工单", project="A", action="dispatch", jira="A-1")["why"])

    def test_lane_by_reason(self):
        f = lambda text, why, **k: w.lane(text, why=why, project="A", action="dispatch", msg="m1", names=["陈小明", "小明"], **k)  # noqa: E731
        self.assertEqual(f("状态：failure", "打包失败")["to"], w.AGENT)
        self.assertEqual(f("点了没反应", "Jira 工单", jira="A-1")["to"], w.SESSION)
        self.assertIn("--ref A-1", f("点了没反应", "Jira 工单", jira="A-1")["cmd"])
        self.assertEqual(f("第 3 关卡住 @小明", "机器人告警")["to"], w.AGENT)
        self.assertIn("小王", f("@小王 这些不用换吧，帮忙看下", "引用我")["why"])  # 引用了我，但是在问别人
        doing = [{"title": "换图", "status": "open", "session": "s"}]
        self.assertIn("换图", f("改成红色", "@我", open_tasks=doing)["why"])
        self.assertIn("换图", f("先别做了", "我自己说的", open_tasks=doing)["why"])

    def test_unsure_project_is_said_out_loud(self):
        r = w.lane("帮忙改成红色", why="@我", project="A", action="ask", msg="m")
        self.assertIn("项目没把握", r["why"])
        r = w.lane("帮忙改成红色", why="@我", project="", action="ask", msg="m")
        self.assertNotIn("cmd", r)  # 没定项目就不给命令，免得照着跑派错
        self.assertEqual(w.lane("组内可以消化一下么", why="单聊", action="general")["to"], w.NOW)

    def test_command_is_safe_to_paste(self):
        """标题取自别人发的消息，会拼进命令行"""
        import shlex
        cmd = w.lane("这个 $(rm -rf ~) `id` '; reboot; \" 怎么弄？", why="@我", project="A", action="dispatch", msg="msgA/b+c==")["cmd"]
        a = shlex.split(cmd)
        self.assertEqual((a[a.index("--msg") + 1], a[a.index("--project") + 1], len(a)), ("msgA/b+c==", "A", 9))
        self.assertFalse(set("$`;()") & set(cmd), cmd)

    def test_urgency(self):
        for text, kw, want in (("第 5 关进不去", {}, "马上"), ("尽快给个包", {}, "马上"), ("x", {"why": "打包失败"}, "马上"), ("好了吗", {"asked_before": True}, "马上"), ("好了吗", {"releasing": True}, "今天"),
                               ("今天能提审吗", {}, "今天"), ("好了吗", {}, "不急"), ("第 5 关闪退修好了，" + "其他都正常；" * 30, {}, "不急")):
            self.assertEqual(w.urgency(text, **kw)[0], want, text)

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
        self.assertFalse(self.n.hold(x, at("2026-12-31 18:59:59")))
        self.assertTrue(self.n.hold(x, at("2026-12-31 19:00:00")))
        self.assertTrue(self.n.hold(x, at("2027-01-04 08:59:59")))  # 同一条不重复记
        self.assertEqual(self.n.release(at("2027-01-04 08:59:59")), [])
        self.assertEqual([(i["msg"], i["project"]) for i in self.n.release(at("2027-01-04 09:00:00"))], [("m1", "A")])
        self.assertEqual(self.n.release(at("2027-01-04 09:01:00")), [])

    def test_ongoing_work_is_not_held(self):
        for why in ("我自己说的", "答我的提问", "打包失败"):
            self.assertFalse(self.n.hold({"msg": "m", "why_mine": why}, at("2026-12-31 23:00:00")))

    def test_off_lasts_one_night(self):
        x = {"msg": "m1", "why_mine": "@我"}
        for now in ("2026-12-31 15:00:00", "2026-12-31 22:00:00", "2027-01-01 02:00:00"):
            self.assertEqual(self.n.off(at(now)), "2027-01-04 09:00:00", now)
        self.assertFalse(self.n.hold(x, at("2027-01-01 03:00:00")))
        self.assertTrue(self.n.hold(x, at("2027-01-04 20:30:00")))
        self.n.off(at("2027-01-04 21:00:00"))
        self.assertEqual(len(self.n.release(at("2027-01-04 21:00:01"))), 1)  # 放开后，之前攒的马上交出来
        self.n.resume()
        self.assertTrue(self.n.on(at("2027-01-04 21:00:02")))


    def test_urgent_first_in_the_morning(self):
        for i, u in enumerate(("不急", "今天：要发版", "马上：进不去", "不急")):
            self.n.hold({"msg": f"m{i}", "why_mine": "@我", "urgent": u}, at("2026-12-31 21:00:00"))
        self.assertEqual([x["msg"] for x in self.n.release(at("2027-01-04 09:00:00"))], ["m2", "m1", "m0", "m3"])

    def test_rest_days(self):
        for x, rest in (("2027-01-01 11:00:00", True), ("2027-01-03 15:00:00", True), ("2027-01-04 10:00:00", False), ("2027-01-09 10:00:00", True),  # 普通周六
                        ("2027-01-31 10:00:00", False), ("2027-02-10 10:00:00", True), ("2027-06-09 10:00:00", True), ("2027-01-31 19:30:00", True)):  # 调休上班的周日；春节；端午
            self.assertEqual(w.is_night(at(x)), rest, x)
        for x, end in (("2027-01-01 11:00:00", "2027-01-04"), ("2027-01-05 20:00:00", "2027-01-06"), ("2027-01-06 03:00:00", "2027-01-06"), ("2027-01-08 20:00:00", "2027-01-11"), ("2027-02-04 20:00:00", "2027-02-14")):
            self.assertEqual(w.night_end(at(x)).strftime(w.FMT), end + " 09:00:00", x)


class DigestTest(unittest.TestCase):
    NOW = "2026-12-31 17:00:00"

    def go(self, pending=(), items=(), said=(), unanswered=(), closed=(), **raw):
        raw = {"health": "正常", "share": "正常", "sweep": {"complete": True, "messages": []}, "todo_sync": "完成，0 个失败", "pending": list(pending), "tasks": [], "decisions": [], "review_due": False, **raw}
        return w.digest(raw, {x["id"]: x for x in items}, list(said), list(unanswered), set(closed), "陈小明", at(self.NOW))

    def test_three_piles(self):
        mk = lambda i, d, what, to="自己", due="2026-12-31 15:00:00": ({"type": "我答应的" if d == "out" else "等别人的", "id": i, "title": what, "to": to, "due": due},  # noqa: E731
                                                                    {"id": i, "dir": d, "what": what, "to": to, "project": "A", "created": "2026-12-31 09:00:00"})
        rows = [mk("p1", "out", "第 30 关背景换图后重打包", "小王"), mk("p2", "out", "正式服导商品表，先找你确认"), mk("p3", "in", "真机测试结果", "小李"), mk("p4", "in", "高楼改图要不要换", "小高"),
                mk("p5", "out", "语言界面空白格修掉", due="2026-12-31 17:30:00")]
        say = lambda who, text, chat="A 群", project="A", when="2026-12-31 12:00:00": {"time": when, "chat": chat, "sender": who, "text": text, "projects": {project}}  # noqa: E731
        r = self.go([x[0] for x in rows], [x[1] for x in rows], [
            say("陈小明", "第 30 关背景换图好了，包重打了"), say("小高（法务）", "高楼改图可以，要换"),
            say("陈小明", "语言界面空白格修掉还没好"), say("陈小明", "已逾期：语言界面空白格修好", chat="陈小明"), say("陈小明", "语言界面空白格修好了", project="B"),
            say("陈小明", "语言界面空白格修好了", when="2026-12-31 08:00:00")])
        self.assertEqual([x.split("promise=")[1][:2] for x in r["maybe_done"]], ["p1", "p4"])
        self.assertEqual([x.split("promise=")[1][:2] for x in r["do_now"]], ["p2", "p5"])
        self.assertTrue(r["do_now"][0].startswith("【先问用户】[超时 2 小时]"), r["do_now"][0])
        self.assertIn("p3", r["waiting"][0])
        self.assertTrue(r["conclusion"].startswith("现在要动手 2 件（超时 1 件）；等别人 1 件（超时 1 件，可以催）；可能已完成待核实 2 件"), r["conclusion"])

    def test_unanswered_question_comes_first(self):
        r = self.go([{"type": "Jira", "id": "A-1", "project": "A", "title": "x"}], unanswered=[{"time": "2026-12-31 10:00:00", "chat": "A 群", "sender": "小王", "msg": "m1", "text": "有限制吗"}], review_due=True)
        self.assertIn("还没回", r["do_now"][0])
        self.assertIn("msg=m1", r["do_now"][0])
        self.assertIn("复盘", r["do_now"][-1])

    def test_one_talk_is_one_entry(self):
        m = lambda i, when, who="小王", heard=False: {"time": f"2026-12-31 {when}", "chat": "群", "sender": who, "msg": i, "heard": heard, "text": i}  # noqa: E731
        r = self.go(sweep={"complete": True, "messages": [m("a", "10:00:00"), m("x", "10:01:00", "小李"), m("b", "10:05:00"), m("c", "10:14:00"), m("d", "11:00:00"), m("e", "11:01:00", heard=True)]})
        self.assertEqual([x["msgs"] for x in r["missed"]], [["a", "b", "c"], ["x"], ["d"]])  # 一条都不能丢
        self.assertIn("msg=e", r["heard_not_pushed"][0])

    def test_trouble_is_not_hidden(self):
        r = self.go(health="订阅丢失", share="没挂上：x", sweep={"complete": False, "messages": []}, todo_sync="新建 1，2 个失败")
        self.assertEqual([x[:3] for x in r["do_now"]], ["监听：", "共享盘"])
        self.assertEqual(set(r["broken"]), {"sweep", "todo_sync"})
        self.assertIn("pending", self.go(pending=(), **{}) and w.digest({"pending": {"ok": False, "msg": "连不上助手", "lost": True}}, {}, [], [], set(), "我", at(self.NOW))["broken"])


class StalePlaceTest(unittest.TestCase):
    def test_idle_place_comes_first_when_blocking(self):
        x = {"project": "A", "title": "甲", "ref": "s1", "hours": 3.2, "archived": False, "last": "已推送", "blocking": ["乙"]}
        r = w.digest({"stale": [x, {**x, "project": "B", "archived": True, "blocking": []}]}, {}, [], [], set(), "我", at("2026-12-31 12:00:00"))
        self.assertIn("A「甲」会话 3.2 小时没动，后面排着 乙", r["do_now"][0])
        self.assertIn("task close --ref s1", r["do_now"][0])
        self.assertIn("会话已归档", r["do_now"][1])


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


@mock.patch.object(w.Night, "on", lambda *_: False)  # 按上班时间测，节假日跑结果也一样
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
        self.assertNotIn("<补上>", w.brief("query", "A", "/w", "t") + w.brief("check", "A", "/w", "t"))  # 这两种拿来就能派
        self.assertIn("triage.py pkg -", w.brief("check", "A", "/w", "t"))

    def test_sessions_open_here_and_work_over_plain_ssh(self):
        s = w.where("/Volumes/Work/FoodFlow1")
        for x in ("cwd=/Volumes/Work/FoodFlow1", "use_worktree=false", "开在总控"):
            self.assertIn(x, s)
        self.assertNotIn("target=ssh", s)  # 算力机上的远程服务会被系统拦住读不了盘
        self.assertNotIn("ssh", w.where("/Users/me/Other"))  # 总控本机的项目不往算力机开
        self.assertEqual(w.real_path("/Volumes/Work/SyncManager"), w.TOOL_REPO)  # 工具自己在总控上改
        self.assertEqual(w.real_path("/Volumes/Work/FoodFlow1"), "/Volumes/Work/FoodFlow1")
        self.assertIn("ssh -n mac-worker 'git -C /Volumes/Work/FoodFlow1", w.brief("fix", "FoodFlow1", "/Volumes/Work/FoodFlow1", "t"))
        self.assertIn("nohup", w.brief("fix", "FoodFlow1", "/Volumes/Work/FoodFlow1", "t"))
        self.assertNotIn("mac-worker", w.brief("fix", "X", "/Users/me/X", "t"))
        self.assertIn("/Volumes/Work/FoodFlow1/CLAUDE.md", w.brief("fix", "FoodFlow1", "/Volumes/Work/FoodFlow1", "t"))

    def test_round_survives_a_broken_part(self):
        class Down:
            def call(self, *a, **k):
                raise OSError("断了")
        old, triage.sweep = triage.sweep, lambda t: {"complete": True}
        self.addCleanup(setattr, triage, "sweep", old)
        r = triage.round_up(self.make(), Down(), lambda *a, **k: type("P", (), {"stdout": "完成，0 个失败", "stderr": ""})())
        self.assertIn("断了", r["broken"]["pending"])
        self.assertIn("没查成：judge、pending", r["conclusion"])  # 查不到不能当成没事
        self.assertEqual((r["missed"], r["working"], r["waiting"]), ([], [], []))


if __name__ == "__main__":
    unittest.main()
