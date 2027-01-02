"""钉钉消息分诊工具：是不是找我的、归哪个项目、什么时候该先问。"""
import json
import os
import sys
import tempfile
import time
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from gateway.projects import ProjectRegistry  # noqa: E402
from datetime import datetime  # noqa: E402

import triage
import watch_rules  # noqa: E402
from triage import _append, learn_from_task, review, Tasks, Triage, pending, reply, split_quote, unity_editors  # noqa: E402
from gateway.claims import READONLY  # noqa: E402


def ev(content, mid="m1", chat="核心群", sender="小王", kind="all-group", when="2026-12-29 12:00:00", conv="c1", **kw):
    return {"message_id": mid, "content": content, "chat": chat, "sender": sender, "kind": kind, "create_time": when,
            "conversation_id": conv, "mentioned": False, "quoted_sender": "", **kw}


def setUpModule():
    """按上班时间测，晚上和节假日跑结果也一样；要测休息时间的用例自己再改。"""
    m = mock.patch.object(watch_rules.Night, "on", lambda *_: False)
    m.start()
    unittest.addModuleCleanup(m.stop)


class Base(unittest.TestCase):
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
        self.put("profile.json", {"user_name": "陈小明", "jira_display_name": "Xiaoming Chen"})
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


class TriageTest(Base):
    def test_split_quote(self):
        self.assertEqual(split_quote("好的\n[引用] 小王: 出包了吗"), ("好的", "小王", "出包了吗"))
        self.assertEqual(split_quote("好的"), ("好的", "", ""))

    def test_longer_alias_wins(self):
        """产品名里包着别的项目名时，按长的算（2026-12-31「Find Triple Match」被派给了 TripleMatch）"""
        path = os.path.join(self.dir, "code", "TripleMatch")
        os.makedirs(path)
        self.put("projects.json", [{"name": "FindTM2", "path": os.path.join(self.dir, "code", "FindTM2"), "aliases": ["find triple match"]},
                                   {"name": "TripleMatch", "path": path, "aliases": ["triplematch"]}])
        self.registry = ProjectRegistry([self.dir], scan_siblings=False)
        self.assertEqual(self.make().route(ev("【Find Triple Match 提审通知】已提审", "a"))["project"], "FindTM2")
        self.assertEqual(self.make().route(ev("Triple Match 已提审", "b"))["project"], "TripleMatch")

    def test_by_hand(self):
        """我亲手说的话要认得出来，工具代发的不算"""
        t, me = self.make(), "陈小明"
        self.assertTrue(t.by_hand(ev("安卓的直接打开\n[引用] 陈小明: @小王 要不要藏", sender=me, quoted_sender=me)))
        self.assertTrue(t.by_hand(ev("先别做了", sender=me)))
        self.assertFalse(t.by_hand(ev("@小王  改好了\n[引用] 小王: 好了吗", sender=me, quoted_sender="小王")))
        self.assertFalse(t.by_hand(ev("先别做了")))
        self.assertFalse(t.by_hand(ev("[文件] logo.png fileId: abc 注意：如需下载使用dws drive download命令下载", sender=me)))
        self.assertTrue(t.by_hand(ev("[图片消息](mediaId=x)", sender=me)))

    def test_jira_notice(self):
        """工作通知里的工单是机器人发的，经办人是我的不能漏"""
        def note(kind="CREATED", status="开放", who="Xiaoming Chen", chat="工作通知:某公司"):
            return ev(f"# JIRA  ISSUE_{kind}\n\n____\n\n## [FTM2-9](https://x/browse/FTM2-9) 点了没反应\n\n类型: 故障 优先级: 重要 状态: {status} 经办人: {who}\n\n____", chat=chat, sender="AI小龙")
        t = self.make()
        for e in (note(), note("GENERIC", "重新打开"), note("COMMENTED", "处理中")):
            self.assertEqual((t.jira(e), t.ignored(e), t.mine(e)), ("FTM2-9", False, "Jira 工单"))
        for e in (note(who="Hao Deng"), note("GENERIC", "处理中"), note("COMMENTED", "已解决"), note(chat="构建通知")):
            self.assertEqual((t.jira(e), t.ignored(e)), ("", True))

    def test_review_ignores_own_closing(self):
        """自己收尾评论的跳过不算进复盘次数；相关性判断的跳过要算，好检查有没有误杀"""
        t = self.make()
        log = os.path.join(t.dir, "triage_log.jsonl")
        for i in range(30):
            _append(log, {"msg": f"c{i}", "why_mine": "Jira 工单", "action": "skip"})
        self.assertFalse(review(t)["due"])
        for i in range(20):
            _append(log, {"msg": f"s{i}", "why_mine": "答我的提问", "action": "skip"})
        self.assertTrue(review(t)["due"])

    def test_build_failed(self):
        """我触发的包打失败要推，开始、成功、别人触发的不推"""
        def note(status="failure", who="Xiaoming Chen", sender="包包下载"):
            return ev(f"# [find_tm2 » FindTM2_Android_Debug](https://jenkins.x.vip/job/find_tm2/job/FindTM2_Android_Debug/)\n---\n- 任务：[#25](https://jenkins.x.vip/job/find_tm2/25/)\n"
                      f"- 状态：<font color=#F5222D>{status}</font>\n- 持续时间：8 min\n- 执行人：{who}\n- 变更：477d0b7 修 failure 提示（Xiaoming Chen）", chat="FindTM2打包通知群", sender=sender)
        t = self.make()
        for e in (note(), note(sender="AI小龙"), note(sender="Jenkins 通知助手")):
            self.assertEqual((t.build_failed(e), t.ignored(e), t.mine(e)), (True, False, "打包失败"))
        for e in (note("start"), note(who="Abby Liu"), note("success", who="Abby Liu"), note("success", sender="王小虎")):
            self.assertEqual((t.build_failed(e), t.build_done(e)), (False, False))
        self.assertTrue(t.ignored(note("start")) and t.ignored(note("success", who="Abby Liu")))
        self.assertEqual((t.ignored(note("success")), t.mine(note("success"))), (False, "打包完成"))
        self.assertFalse(t.build_failed(note(sender="王小虎")))  # 人转发的走普通规则

    def test_build_batch_is_checked_once(self):
        """同一批的包等齐了才派一个核包分身；中止、失败的不耽误已经打好的"""
        def n(job, num, status, when, who="Xiaoming Chen"):
            return ev(f"# [find_tm2 » {job}](https://jenkins.x.vip/job/find_tm2/job/{job}/)\n---\n- 任务：[#{num}:main](https://jenkins.x.vip/job/find_tm2/job/{job}/{num}/)\n- 状态：<font color=#1>{status}</font>\n- 执行人：{who}\n- 变更：1 x",
                      mid=f"{job}{num}{status}", chat="FindTM2打包通知群", sender="包包下载", when=f"2026-12-29 {when}")
        t, a, i = self.make(), "FindTM2_Android_Debug", "FindTM2_iOS_Release"
        evs = [n(a, 9, "start", "08:00:00"), n(a, 9, "success", "08:40:00"), n(a, 38, "start", "12:00:00"), n(i, 6, "start", "12:01:00"), n("FindTM2_iOS_Debug", 7, "start", "12:02:00", who="Abby Liu"),
               n(a, 38, "success", "12:40:00"), n(i, 6, "success", "12:50:00")]
        r = t.build_line(evs[-2], evs)
        self.assertEqual((r["lane"], r["batch"]["running"], r["project"]), (triage.watch_rules.NOW, [f"{i} #6"], "FindTM2"))
        r = t.build_line(evs[-1], evs)
        self.assertEqual((r["lane"], r["batch"]["done"], r["batch"]["since"]), (triage.watch_rules.AGENT, [f"{a} #38", f"{i} #6"], "2026-12-29 12:00:00"))
        self.assertIn("--kind check --project FindTM2", r["cmd"])
        over = n(i, 6, "aborted", "12:50:00")
        r = t.build_line(over, evs[:-1] + [over])
        self.assertEqual((r["lane"], r["batch"]["done"]), (triage.watch_rules.AGENT, [f"{a} #38"]))
        self.assertIn("没有包要核", t.build_line(n(a, 50, "aborted", "20:00:00"), evs)["do"])
        for job, word in (("FindTM2_Res_Dll", "拉美术库"), ("FindTM2_Android_Release_Upload", "包包上传通知")):
            r = t.build_line(n(job, 1, "success", "12:55:00"), evs)
            self.assertIn(word, r["do"])
            self.assertNotIn("cmd", r)

    def test_judge_down_is_noticed(self):
        """需求研判停了就别每条都白等两分半；只是个别没判的照等"""
        t, now = self.make(), datetime(2026, 12, 29, 12, 30).timestamp()
        evs = [ev("看下", f"m{i}", when=f"2026-12-29 12:0{i}:00") for i in range(6)] + [ev("刚发的", "new", when="2026-12-29 12:29:00")]
        self.assertTrue(t.judge_down(evs, {}, now))
        self.assertFalse(t.judge_down(evs, {"m4": {}}, now))
        self.assertFalse(t.judge_down(evs[-3:], {}, now))
        self.assertTrue(t.judge_down(evs, {"m0": {}}, now))

    def test_unanswered(self):
        """推过、是在问我、我之后没在那个群说过话、也没派活没标处理的，才算没回"""
        t, now = self.make(), datetime(2026, 12, 29, 13).timestamp()
        self.put("state.json", {"handled": {"h": "x"}, "replies": {}})
        evs = [ev("好了吗", "a", conv="c1"), ev("好了吗", "b", conv="c2"), ev("在的", "me", conv="c2", sender="陈小明", when="2026-12-29 12:05:00"), ev("好了吗", "h", conv="c3"), ev("好了吗", "k", conv="c4"),
               ev("改好了", "s", conv="c5"), ev("@小李 好了吗", "q", conv="c6"), ev("好了吗", "old", conv="c7", when="2026-12-27 12:00:00")]
        log = [{"msg": e["message_id"], "action": "ask", "why_mine": "引用我" if e["message_id"] == "q" else "@我"} for e in evs]
        self.assertEqual([x["msg"] for x in t.unanswered(log, evs, [{"refs": ["k"]}], now)], ["a"])
        self.assertEqual(t.unanswered([{**log[0], "action": "skip"}], evs, [], now), [])

    def test_follows_marks_the_same_talk(self):
        t = self.make()
        evs = [ev("看这个", "a"), ev("还有这个", "b", when="2026-12-29 12:03:00"), ev("别人", "c", sender="小李", when="2026-12-29 12:03:00"), ev("隔很久", "d", when="2026-12-29 12:20:00")]
        got = [t.follows(e, evs, [{"msg": "a", "action": "ask"}]) for e in evs]
        self.assertEqual(got, ["", "a", "", ""])
        self.assertEqual(t.follows(evs[1], evs, [{"msg": "a", "action": "skip"}]), "")  # 没推过的不能说「接着上一条」

    def test_releasing_today(self):
        t, now = self.make(), datetime(2026, 12, 29, 12)
        p = {"project": "FindTM2", "status": "open", "due": "2026-12-29 18:00:00", "what": "双端提审"}
        for row, want in ((p, True), ({**p, "status": "done"}, False), ({**p, "due": "2026-12-30 18:00:00"}, False), ({**p, "what": "换图"}, False), ({**p, "project": "RoomMatch2"}, False)):
            self.put("promises.json", {"items": {"x": row}})
            self.assertEqual(t.releasing("FindTM2", now), want, row)

    def test_bot_alert_to_me(self):
        """机器人在项目群 @ 我的玩家问题、告警要推；没 @ 我的、播报类的不推"""
        ask = "🟡 Happy Town · 点关卡没反应 \n 1 位玩家 · 01-02 03:04 \n 问题 #12 ·  {}@小王"
        t = self.make()
        for text in (ask.format("@陈小明 "), ask.format("＠陈小明 "), "FindTM2：存档偶尔读不出 \n 问题 ：进度会丢，玩家反馈没查 \n 要做 \n •＠陈小明 下个版本带上", "线上崩溃率告警 @陈小明"):
            for sender in ("AI小龙", "工具人小龙"):
                e = ev(text, chat="FindTM2", sender=sender)
                self.assertEqual((t.alert(e), t.ignored(e), bool(t.mine(e))), (True, False, True), text)
        for text in (ask.format(""), "玩家反馈 · find_tm2 · 游戏故障 \n 领不了宝箱", "# find_tm2 协议导出 Failed\n异常 @陈小明", "# [prod] find_tm2 构建 Failed @陈小明 告警",
                     "# [a » b](https://jenkins.x.vip/job/a/)\n状态：start 问题 #1 @陈小明", "com.a.b uploaded @陈小明 问题 #3", "⏰ 逾期提醒 \n 问题 #12 玩家卡关，已逾期 2 天 @陈小明",
                     "考勤异常 @陈小明", "早上好 @陈小明", "收到\n[引用] 小王: 玩家卡关 @陈小明"):
            e = ev(text, chat="FindTM2", sender="AI小龙")
            self.assertEqual((t.alert(e), t.ignored(e)), (False, True), text)
        # 2027-01-02 起卡片改写成「经办人 某某 · 测试 某某」，不再 @（漏掉过 MergeX11 #333）；我只是测试人的不推
        card = "🟡 Happy Town · 点关卡没反应 \n 1 位玩家 · 01-02 11:00 \n 问题 #333 · 经办人 {} · 测试 {}"
        for who, want in ((("陈小明", "小王"), True), (("小王", "陈小明"), False), (("陈小明明", "小王"), False)):
            e = ev(card.format(*who), chat="FindTM2", sender="AI小龙")
            self.assertEqual((t.alert(e), t.ignored(e)), (want, not want), who)
        self.assertTrue(t.ignored(ev(ask.format("@陈小明"), chat="FindTM2", sender="Claude")))
        t.gateway_group = "g1"
        self.assertTrue(t.ignored({**ev(ask.format("@陈小明"), sender="AI小龙"), "conversation_id": "g1"}))

    def test_bot_alert_project(self):
        """正文点了产品名就按产品名，没有就按群名；群名认不出才问"""
        t = self.make()
        body = "🟡 {} · 点关卡没反应 \n 1 位玩家 \n 问题 #12 · @陈小明"
        for product, chat, want in (("Happy Town", "FindTM2", ("FindTM2", "dispatch")), ("RoomMatch", "FindTM2", ("RoomMatch2", "dispatch")), ("Happy Town", "客服群", ("", "ask"))):
            r = t.route(ev(body.format(product), chat=chat, sender="AI小龙"), [])
            self.assertEqual((r["project"], r["action"]), want)

    def test_closing_comment(self):
        """自己发修复说明紧接着就解决，不用推；别人的评论要推"""
        def note(kind, status, sec, key="FTM2-9"):
            when = datetime.fromtimestamp(base + sec).strftime("%Y-%m-%d %H:%M:%S")
            return ev(f"# JIRA  ISSUE_{kind}\n\n## [{key}](https://x/browse/{key}) 点了没反应\n\n类型: 故障 优先级: 重要 状态: {status} 经办人: Xiaoming Chen\n", f"{kind}{sec}{key}",
                      chat="工作通知:某公司", sender="AI小龙", when=when)
        t = self.make()
        base = time.time() - 600
        c = note("COMMENTED", "处理中", 0)
        self.assertTrue(t.closing(c, [c, note("GENERIC", "已解决", 15)]))
        self.assertIs(t.closing(c, [c]), False)
        self.assertIs(t.closing(c, [c, note("GENERIC", "已解决", 15, "FTM2-8")]), False)
        self.assertIs(t.closing(c, [c, note("GENERIC", "已解决", 400)]), False)
        self.assertIs(t.closing(note("CREATED", "开放", 0), []), False)
        base = time.time() - 10
        c = note("COMMENTED", "处理中", 0)
        self.assertIsNone(t.closing(c, [c]))

    def test_awaited(self):
        """正等着某人的结论，TA 在同项目群里说了，没 @ 我也算找我的"""
        t = self.make()
        said = lambda text="除了积木拱门，其他都建议调整", chat="RoomMatch2开发", who="小高": t.awaited({**ev(text, chat=chat), "sender": who, "create_time": "2026-12-31 11:27:39"})  # noqa: E731
        wait = {"id": "w1", "dir": "in", "status": "open", "project": "RoomMatch2", "to": "小高、小刘", "created": "2026-12-31 10:50:00"}
        self.assertFalse(said())
        self.put("promises.json", {"items": {"w1": wait}})
        self.assertTrue(said())
        self.assertTrue(said(who="小刘（关卡策划）"))
        self.assertEqual((said(chat="FindTM2研发"), said(who="小王"), said("收到，在看了"), said("@@包包下载", "RoomMatch2打包通知群")), (False,) * 4)
        self.put("promises.json", {"items": {"w1": {**wait, "status": "done"}}})
        self.assertFalse(said())

    def test_mine(self):
        t = self.make()
        self.assertEqual(t.mine(ev("x", kind="all-direct")), "单聊")
        self.assertEqual(t.mine(ev("x", mentioned=True)), "@我")
        self.assertEqual(t.mine(ev("行\n[引用] 陈小明: 好了")), "引用我")
        self.assertEqual(t.mine(ev("小明，包取不到")), "点名")
        self.assertEqual(t.mine(ev("包挂了"), {"is_req": True, "owner": "陈小明"}), "研判归我")
        self.assertEqual(t.mine(ev("包挂了"), {"is_req": True, "owner": "小李"}), "")
        self.assertEqual(t.mine(ev("行\n[引用] 小王: 找小明")), "")  # 引用内容里出现名字不算点名

    def test_answer_without_mention(self):
        """我 @ 过对方，对方不 @ 不引用直接回话（2026-12-29 漏过「2个玩法完全分开吧」）。"""
        t = self.make()
        ask = ev("@王小虎  @晓悠  道具要不要分开？", "q", sender="陈小明", when="2026-12-29 12:00:00")
        def why(text, sender="王小虎", when="2026-12-29 12:30:00", more=(), **kw):
            e = ev(text, "a", sender=sender, when=when, **kw)
            return t.mine(e, None, [ask, *more, e])
        self.assertEqual(why("完全分开吧"), "答我的提问")
        self.assertEqual(why("可以", sender="周晓悠"), "答我的提问")  # @ 里只写了名
        self.assertEqual(why("吃饭去", sender="小李"), "")  # 没 @ 过他
        self.assertEqual(why("@小李 你看下"), "")  # 在跟别人说
        self.assertEqual(why("好的\n[引用] 小李: 发你了"), "")
        self.assertEqual(why("分开", when="2026-12-29 21:00:00"), "")  # 隔太久
        self.assertEqual(why("分开", conv="c2"), "")  # 别的群
        chatter = [ev("嗯", f"x{i}", sender="王小虎", when=f"2026-12-29 12:1{i}:00") for i in range(3)]
        self.assertEqual(why("对了还有个事", more=chatter), "")

    def test_answer_relevance(self):
        ask, e = ev("@王小虎 道具要不要分开？", "q", sender="陈小明"), ev("分开吧", "a", sender="王小虎")
        self.assertEqual(self.make().relevance(e, ask)["related"], "unsure")  # 没有 AI：不判无关
        self.assertEqual(self.make({"related": "no", "why": "在约饭"}).relevance(e, ask)["related"], "no")
        t = self.make({"related": "yes", "point": "道具要不要分开"})
        self.assertEqual(t.relevance(e, ask)["point"], "道具要不要分开")
        self.assertIn("道具要不要分开", self.prompts[0])
        near = ev("就叫 findtm2 吗", "n", sender="小李", when="2026-12-29 12:00:00")
        t.relevance(e, ask, [ask, near, e, ev("别的群", "z", conv="c9")])
        self.assertIn("就叫 findtm2 吗", self.prompts[-1])  # 中间别人问的话要给 AI 看
        self.assertNotIn("别的群", self.prompts[-1])
        self.assertEqual(self.make({"related": "maybe"}).relevance(e, ask)["related"], "unsure")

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

    def test_pure_chat_name_dispatches(self):
        """AI、群名、群里平时聊的都是同一个项目：直接派，不用再问"""
        t = self.make({"project": "RoomMatch2", "confidence": 0.9, "basis": "context", "reason": "群名"})
        e = ev("商店图不用换", chat="RoomMatch 开发")
        old = [ev("旧的", f"o{i}", when="2026-12-28 12:00:00") for i in range(10)]
        verdicts = lambda *other: self.put("ai_reqs.json", {f"o{i}": {"project": "FindTM2" if i in other else "RoomMatch2"} for i in range(10)})  # noqa: E731
        verdicts(3)
        r = t.route(e, old)
        self.assertEqual((r["project"], r["action"]), ("RoomMatch2", "dispatch"))
        self.assertEqual(t.route(e, old[:4])["action"], "ask")  # 看得太少，不知道这个群聊不聊别的
        self.assertEqual(t.route(e, [*old, ev("findtm2 是双端吗", "n", when="2026-12-29 11:55:00")])["action"], "ask")  # 刚在聊别的项目
        self.assertEqual(t.route({**e, "kind": "all-direct"}, old)["action"], "ask")  # 单聊照旧
        verdicts(3, 4)
        self.assertEqual(t.route(e, old)["action"], "ask")  # 混聊的群，像「roommatch核心讨论」
        verdicts(3)
        low = self.make({"project": "RoomMatch2", "confidence": 0.7, "basis": "context", "reason": "猜的"})
        self.assertEqual(low.route(e, old)["action"], "ask")

    def test_chat_name_fills_in_a_work_request(self):
        """2026-12-31 邓豪在 BubbleWord3研发 说「打个最新的debug包」，没认出项目"""
        t = self.make({"project": "__general__", "confidence": 0.4, "basis": "context", "reason": "没点名"})
        r = t.route(ev("打个最新的debug包", chat="roommatch核心讨论"), [])
        self.assertEqual((r["project"], r["source"], r["action"]), ("RoomMatch2", "chat", "ask"))
        self.assertEqual(t.route(ev("元旦快乐", chat="roommatch核心讨论"), [])["project"], self.make({"project": "__general__", "confidence": 0.4, "basis": "context", "reason": "x"}).route(ev("元旦快乐", chat="日常群"), [])["project"])

    def test_follows_the_only_project_named_recently(self):
        t = self.make({"project": "__general__", "confidence": 0.6, "basis": "context", "reason": "没点名"})
        e, near = ev("要提前预定开启买量", chat="roommatch核心讨论"), ev("findtm2 是双端吗", "a", when="2026-12-29 11:50:00")
        r = t.route(e, [near])
        self.assertEqual((r["project"], r["source"], r["action"]), ("FindTM2", "topic", "ask"))
        for evs in ([near, ev("roommatch 也看下", "b", when="2026-12-29 11:55:00")],  # 点过两个项目
                    [ev("findtm2 是双端吗", "a", when="2026-12-29 11:30:00")],  # 隔太久
                    [ev("findtm2 是双端吗", "a", conv="c2", when="2026-12-29 11:50:00")]):  # 别的群
            self.assertNotEqual(t.route(e, evs)["project"], "FindTM2")
        self.assertEqual(t.route(ev("roommatch 的图别换"), [near])["project"], "RoomMatch2")  # 本人点了名以本人为准

    def test_project_named_only_in_recent_picture(self):
        """先发一张截图再说「这个项目」：项目名只在图里。"""
        t = self.make({"project": "__general__", "confidence": 0.3, "basis": "context", "reason": "没点名"})
        e, pic = ev("这个项目要重新上线的话要做几件事", chat="roommatch核心讨论"), ev("[图片消息](mediaId=@x)拉一下人", "pic", when="2026-12-29 11:59:00")
        self.assertNotEqual(t.route(e, [pic])["project"], "FindTM2")
        self.put("img_desc.json", {"pic": "钉钉群「Findtm2市场研发沟通群」"})
        r = t.route(e, [pic])
        self.assertEqual((r["project"], r["action"]), ("FindTM2", "ask"))  # 承接上文，没有研判印证不直接派
        self.assertIn("Findtm2市场研发沟通群", self.prompts[-1])
        # 没说「这个项目」、别人发的图、隔太久的图，都不拿来判断
        for e2, p2 in ((ev("要做几件事", chat="roommatch核心讨论"), pic), (e, {**pic, "sender": "别人"}),
                       (e, {**pic, "create_time": "2026-12-29 11:50:00"})):
            t.route(e2, [p2])
            self.assertNotIn("Findtm2市场研发沟通群", self.prompts[-1])

    def test_content_guess_against_chat_name_asks(self):
        t = self.make({"project": "FindTM2", "confidence": 0.95, "basis": "content", "reason": "功能像"})
        self.assertEqual(t.route(ev("转盘按自然日重置", chat="roommatch核心讨论"), [])["action"], "ask")
        self.assertEqual(t.route(ev("转盘按自然日重置", chat="日常群"), [])["action"], "dispatch")

    def test_chat_name_beats_content_guess(self):
        """2026-12-31 晓悠在 ProjectASMR2开发 说「这个给我打个包吧」，按内容猜成了 RoomMatch2"""
        t = self.make({"project": "FindTM2", "confidence": 0.7, "basis": "content", "reason": "功能像"})
        e = ev("这个给我打个包吧", chat="roommatch核心讨论")
        r = t.route(e, [])
        self.assertEqual((r["project"], r["source"], r["action"]), ("RoomMatch2", "chat", "ask"))
        self.assertIn("FindTM2", r["candidates"])
        near = ev("findtm2 是双端吗", "a", when="2026-12-29 11:50:00")
        self.assertEqual(t.route(e, [near])["project"], "FindTM2")  # 群里刚在聊它，AI 的判断有依据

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
        evs.append(ev("findtm2 是双端吗", "e", when="2026-12-29 11:52:00"))
        t.route(ev("继续"), evs, hint=False)
        self.assertIn("〔FindTM2〕小王：findtm2 是双端吗", self.prompts[0])
        self.assertIn("上文甲", self.prompts[0])
        for x in ("以后的话", "别的群", "太久以前"):
            self.assertNotIn(x, self.prompts[0])


class ReferenceTest(Base):
    def test_reference_is_not_topic(self):
        """项目群里拿别的项目作参照，不算在聊那个项目"""
        t = self.make()
        for said in ("广告策略有没有同步 RoomMatch2", "图标换成 roommatch 里那个", "数值和 RoomMatch2 不一样，先问", "提审可能与roommatch相似度较高",
                     "引导优化   记得从  room match2挪过来", "道具从 RoomMatch2 里移植", "活动改成本地配置，类似roommatch2的方案"):
            r = t.route(ev(said, chat="FindTM2研发"), [])
            self.assertNotEqual(r["project"], "RoomMatch2", said)
            old = ev(said, mid="m0", chat="FindTM2研发", when="2026-12-29 11:59:00")
            self.assertNotEqual(t.route(ev("老玩家也默认停在这", chat="FindTM2研发"), [old])["project"], "RoomMatch2", said)

    def test_real_mention_still_counts(self):
        """真在说另一个项目时照旧按它派；群名看不出项目时也不去掉"""
        t = self.make()
        self.assertEqual(t.route(ev("RoomMatch2 出个安卓包", chat="FindTM2研发"), [])["project"], "RoomMatch2")
        self.assertEqual(t.route(ev("同步 RoomMatch2 的项目库", chat="FindTM2研发"), [])["project"], "RoomMatch2")
        self.assertEqual(t.route(ev("从 RoomMatch2 出个安卓包", chat="FindTM2研发"), [])["project"], "RoomMatch2")
        self.assertEqual(t.route(ev("同步 RoomMatch2 配置", chat="核心群"), [])["project"], "RoomMatch2")

    def test_branch_name_is_not_project(self):
        """分支名里带的项目名不算点名；正文另外点了项目的照旧"""
        t = self.make()
        self.assertNotEqual(t.route(ev("都在分支 feat/roommatch2-shop 上，明早合进 main", chat="FindTM2研发"), [])["project"], "RoomMatch2")
        self.assertEqual(t.route(ev("RoomMatch2 把 feat/findtm2-shop 合一下", chat="核心群"), [])["project"], "RoomMatch2")


class FakeHost:
    def __init__(self, prev=None, status="delivered", lost=False):
        self.prev, self.status, self.lost, self.sent = prev, status, lost, []

    def call(self, path, body=None):
        if path.endswith("prepare"):
            return {"ok": True, "at": [{"id": "u1", "name": "小王"}], "target": body["ids"][0], "direct": False, "prev": self.prev}
        self.sent.append(body)
        return {"ok": False, "lost": True} if self.lost else {"ok": True, "status": self.status}


class ReplyTest(Base):
    def setUp(self):
        super().setUp()
        os.makedirs(os.path.join(self.dir, "logs"))
        with open(os.path.join(self.dir, "logs", "monitor.pid"), "w") as f:
            f.write(str(os.getpid()))
        self.log(ev("包好了吗", "q"), ev("别的群", "x", conv="c2"), ev("我自己找到了", "n"))
        self.t = self.make()

    def log(self, *rows):
        with open(os.path.join(self.dir, "logs", "events.jsonl"), "a", encoding="utf-8") as f:
            for r in rows:
                f.write(json.dumps(r, ensure_ascii=False) + "\n")

    def test_preview_never_sends_and_shows_later_messages(self):
        h = FakeHost()
        r = reply(self.t, h, "q", "好了")
        self.assertEqual((h.sent, r["ok"], r["seen"], len(r["new_messages"])), ([], False, "n", 1))
        self.assertIn("我自己找到了", r["new_messages"][0])

    def test_send_only_if_nothing_new(self):
        h = FakeHost()
        self.assertTrue(reply(self.t, h, "q", "好了", seen="n")["ok"])
        self.assertTrue(h.sent[0]["mark_done"])
        self.log(ev("等等", "n2"))
        r = reply(self.t, h, "q", "好了", seen="n")
        self.assertEqual((len(h.sent), r["ok"], r["seen"], len(r["new_messages"])), (1, False, "n2", 1))

    def test_partial_keeps_pending(self):
        h = FakeHost()
        reply(self.t, h, "q", "还在查", seen="n", partial=True)
        self.assertFalse(h.sent[0]["mark_done"])

    def test_send_is_not_taken_as_my_own_words(self):
        """工具发的新消息不推回来，同群里我亲手说的照常推"""
        me, calls = "陈小明", []
        def run(cmd, **kw):
            calls.append(cmd)
            return mock.Mock(stdout='{"error": {"reason": "delivery_unknown"}}', stderr="")
        r = triage.send(self.t, "c1", "标题", "<@id1> 提交号 **abc123**，先拉最新。", "k1", ["id1"], run)
        self.assertEqual((r["status"], len(calls)), ("unknown", 1))
        now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        self.assertFalse(self.t.by_hand(ev("@小王  提交号 abc123，先拉最新。", sender=me, when=now)))
        self.assertTrue(self.t.by_hand(ev("提交号发我", sender=me, when=now)))
        self.assertTrue(self.t.by_hand(ev("提交号 abc123，先拉最新。", sender=me, when=now, conv="c2")))
        self.assertFalse(triage.send(self.t, "c1", "标题", "没写艾特", "k2", ["id1"], run)["ok"])
        self.assertEqual(len(calls), 1)

    def test_named_people_must_be_mentioned(self):
        """提到同事没 @ 就不发；写 @名字 会换成真的 @（2026-12-31 回复里写了「等某某定」，对方没收到）"""
        self.log(ev("嗯", "a", sender="李小红（策划）", sender_odid="id9"), ev("好", "b", sender="小王", sender_odid="u1"), ev("传好了", "c", sender="包包下载", sender_odid="b1"))
        h = FakeHost()
        r = reply(self.t, h, "q", "等李小红定，包包下载里有", seen="c")
        self.assertIn("李小红 但没有 @", r["msg"])
        self.assertEqual(h.sent, [])
        self.assertTrue(reply(self.t, h, "q", "@李小红 你定一下，小王等着", seen="c")["ok"])
        self.assertEqual((h.sent[0]["content"], [a["id"] for a in h.sent[0]["at"]]), ("<@id9> 你定一下，小王等着", ["u1", "id9"]))
        self.assertTrue(reply(self.t, h, "q", "李小红上午推的", seen="c", no_at=["李小红"])["ok"])
        run = mock.Mock(return_value=mock.Mock(stdout='{"deliveryStatus": "delivered"}', stderr=""))
        self.assertFalse(triage.send(self.t, "c1", "标题", "等李小红定", "k", [], run)["ok"])
        self.assertFalse(run.called)
        self.assertTrue(triage.send(self.t, "c1", "标题", "@李小红 定一下", "k", [], run)["ok"])
        self.assertIn("id9", run.call_args[0][0][-1])
        self.assertTrue(triage.send(self.t, "dm", "标题", "等李小红定", "k", [], run)["ok"])

    def test_replied_or_unknown_not_resent(self):
        h = FakeHost(prev={"status": "delivered"})
        self.assertFalse(reply(self.t, h, "q", "好了", seen="n")["ok"])
        self.assertTrue(reply(self.t, h, "q", "补充", seen="n", update=True)["ok"])
        h = FakeHost(prev={"status": "unknown"})
        self.assertFalse(reply(self.t, h, "q", "好了", seen="n", update=True)["ok"])
        self.assertEqual(h.sent, [])

    def test_reply_dollar_is_not_swallowed(self):
        """两个 $ 之间的字会被钉钉当公式吞掉"""
        r = reply(self.t, FakeHost(), "q", "$2.99 档加 150 金币，$6.99 档加 300；$x$")
        self.assertEqual(r["text"], "2.99 美元档加 150 金币，6.99 美元档加 300；＄x＄")

    def test_reply_sent_outside_assistant_is_noticed(self):
        self.log(ev("好了\n[引用] 小王: 包好了吗", "mine", sender="陈小明"))
        h = FakeHost()
        self.assertIn("已经回复过", reply(self.t, h, "q", "好了", seen="mine")["msg"])
        self.assertEqual(h.sent, [])

    def test_correction_wins_and_teaches(self):
        self.assertFalse(self.t.correct("q", "没有的项目")["ok"])
        self.assertTrue(self.t.correct("q", "FindTM2", "群名误导")["ok"])
        self.assertEqual(self.t.route(ev("包好了吗", "q"), [])["source"], "correct")
        t = self.make({"project": "RoomMatch2", "confidence": 0.9, "basis": "content", "reason": "x"})
        t.route(ev("今天的包好了吗", "q2"), [])
        self.assertIn("「包好了吗」→ FindTM2", self.prompts[0])
        t.route(ev("包好了吗", "q"), [], hint=False)  # 评测时不能把答案给它看
        self.assertNotIn("「包好了吗」→ FindTM2", self.prompts[1])

    def test_learns_from_where_task_really_went(self):
        log = os.path.join(self.dir, "triage_log.jsonl")
        _append(log, {"msg": "q", "action": "dispatch", "project": "RoomMatch2", "reason": "群名"})
        _append(log, {"msg": "n", "action": "dispatch", "project": "FindTM2"})
        self.assertFalse(review(self.t)["due"])
        self.assertEqual(learn_from_task(self.t, ["q", "n", "FTM2-7"], "FindTM2"), ["q"])  # 分对的、不是消息的不记
        self.assertEqual(learn_from_task(self.t, ["q"], "FindTM2"), [])
        got = review(self.t, mark=True)
        self.assertEqual((got["due"], got["total"], got["corrected"][0]["should"]), (True, 2, "FindTM2"))
        self.assertEqual((review(self.t)["due"], review(self.t)["total"]), (False, 0))

    def test_unclear_result_is_not_success(self):
        for h in (FakeHost(status="unknown"), FakeHost(lost=True)):
            r = reply(self.t, h, "q", "好了", seen="n")
            self.assertEqual((r["ok"], r["status"]), (False, "unknown"))

    def test_blocks_secrets_and_dead_monitor(self):
        h = FakeHost()
        for x in ("https://a/robot/send?access_token=1", "文件在 /Users/me/a.txt", ""):
            self.assertFalse(reply(self.t, h, "q", x, seen="n")["ok"])
        os.remove(os.path.join(self.dir, "logs", "monitor.pid"))
        self.assertFalse(reply(self.t, h, "q", "好了", seen="n")["ok"])
        self.assertEqual(h.sent, [])


    def test_backfilled_message_order(self):
        """补收的旧消息写在日志后面：回复它之前，时间上在它之后、日志里却在它前面的话也要给人看"""
        self.log(ev("早先漏掉的问题", "old", when="2026-12-29 11:00:00", backfill=True))
        r = reply(self.t, FakeHost(), "old", "好了")
        self.assertEqual((r["seen"], len(r["new_messages"])), ("old", 2))
        # 发之前又补进来一条更早的，也算没看过
        self.log(ev("更早的", "older", when="2026-12-29 10:00:00", backfill=True))
        h = FakeHost()
        self.assertFalse(reply(self.t, h, "q", "好了", seen="old")["ok"])
        self.assertEqual(h.sent, [])

    def test_no_reply_while_subscription_lost(self):
        """进程活着但订阅没了，群里的新消息看不到，不能发"""
        self.put("logs/listen_state.json", {"pid": os.getpid(), "checked_at": time.time(), "missing": ["all-group"]})
        h = FakeHost()
        self.assertIn("群消息", reply(self.t, h, "q", "好了", seen="n")["msg"])
        self.assertEqual(h.sent, [])


class WatchListenTest(Base):
    """watch：不能只看进程号；补收来的旧答复不能当成新的执行"""

    def setUp(self):
        super().setUp()
        os.makedirs(os.path.join(self.dir, "logs"))
        with open(os.path.join(self.dir, "logs", "monitor.pid"), "w") as f:
            f.write(str(os.getpid()))
        self.now = time.time()

    def problem(self, probe=None, health=None, **state):
        if state:
            self.put("logs/listen_state.json", {"pid": os.getpid(), "checked_at": self.now, "missing": [], **state})
        calls = []

        def ask():
            calls.append(1)
            return probe
        self.calls = calls
        return (health or triage.ListenHealth(self.dir, probe=ask)).problem(self.now)

    def test_reports_from_monitor_state(self):
        self.assertEqual(self.problem(missing=[]), "")
        got = self.problem(missing=["all-group", "at-me"])
        self.assertIn("订阅丢失：群消息、＠我", got)
        self.assertIn("自动重建", got)
        self.assertEqual(self.calls, [])  # 监听自己查过了，不再多查一次
        self.assertIn("补收", self.problem(gap=self.now - 600, fill_error="network"))
        os.remove(os.path.join(self.dir, "logs", "monitor.pid"))
        self.assertIn("没在运行", self.problem(missing=[]))

    def test_checks_itself_when_monitor_does_not(self):
        """旧版监听不写自检结果，或自检停了：watch 自己核对，但要低频"""
        seen = []
        h = triage.ListenHealth(self.dir, probe=lambda: seen.append(1) or ["all-direct"])
        got = h.problem(self.now)
        self.assertIn("订阅丢失：单聊", got)
        self.assertIn("重启助手", got)
        for i in range(60):
            self.assertEqual(h.problem(self.now + i * 5), got)
        self.assertEqual(len(seen), 1)
        self.assertEqual(self.problem(probe=[], checked_at=self.now - 7200, missing=["at-me"]), "")  # 过期的结论不作数
        h = triage.ListenHealth(self.dir, probe=lambda: None)
        self.assertEqual(h.problem(self.now), "")  # 一时查不到不等于丢了
        h.problem(self.now + 700)
        self.assertIn("核对不了", h.problem(self.now + 2000))

    def test_judge_health(self):
        """需求研判停了要有人知道：2026-12-30 停了一天多，只是推送变慢、要问的变多，没有任何提示"""
        now = {"state": "ok", "pending": 0, "at": "12-31 10:00"}
        calls = []

        class Fake:
            def call(self, path, body=None):
                calls.append(path)
                return {"ai_status": dict(now)} if now else {"ok": False, "lost": True}
        h = triage.JudgeHealth(Fake())
        self.assertEqual(h.problem(1000), "")
        self.assertEqual(h.problem(1010), "")
        self.assertEqual(len(calls), 1)  # 监听每 5 秒一圈，不能每圈都查
        now.update(state="need_profile", msg="工作画像文件读不出来", pending=576)
        got = h.problem(1400)
        self.assertIn("工作画像文件读不出来", got)
        self.assertIn("576", got)
        now.update(state="error", msg="超时", at="12-31 10:10")
        self.assertEqual(h.problem(1800), "")  # 偶尔失败会自己重试，先不报
        self.assertIn("超时", h.problem(2500))
        now.update(state="running", msg="", at="12-31 10:20")
        self.assertEqual(h.problem(2900), "")
        self.assertIn("没有进展", h.problem(2900 + 1300))
        now.update(state="ok", pending=0, at="12-31 11:00")
        self.assertEqual(h.problem(4700), "")
        now.clear()
        self.assertEqual(h.problem(5100), "")  # 连不上助手另有提示，不重复报
        now.update(state="error", msg="没登录", pending=3)
        self.assertIn("没登录", triage.JudgeHealth(Fake()).problem(1000, once=True))

        class Down:
            def call(self, path, body=None):
                raise RuntimeError("断了")
        self.assertEqual(triage.JudgeHealth(Down()).problem(1000), "")
        with self.assertRaises(RuntimeError):
            triage.JudgeHealth(Down()).problem(1000, once=True)

    def test_watch_says_judge_stopped_once(self):
        """停和恢复各说一次；积压条数变了不重复说"""
        self.put("logs/listen_state.json", {"pid": os.getpid(), "checked_at": self.now, "missing": []})
        says, out, turns = ["停了：甲；积压 5 条", "停了：甲；积压 9 条", "", ""], [], []

        class Stop(Exception):
            pass

        def sleep(_):
            turns.append(1)
            if len(turns) == len(says):
                raise Stop
        with mock.patch("builtins.print", side_effect=lambda x, **k: out.append(json.loads(x))), mock.patch.object(triage.time, "sleep", sleep), \
                mock.patch.object(triage.JudgeHealth, "problem", lambda *_a, **_k: says[len(turns)]):
            with self.assertRaises(Stop):
                triage.watch(self.make(), os.path.join(self.dir, "c.json"))
        got = [x.get("judge_stopped") or x["info"] for x in out if "judge_stopped" in x or "研判" in str(x.get("info"))]
        self.assertEqual(got, ["需求研判停了：甲；积压 5 条", "需求研判恢复正常"])

    def run_watch(self, *rows, tasks=()):
        stamp = lambda ago: datetime.fromtimestamp(self.now - ago).strftime("%Y-%m-%d %H:%M:%S")  # noqa: E731
        self.put("logs/listen_state.json", {"pid": os.getpid(), "checked_at": self.now, "missing": []})
        self.put("triage_tasks.json", list(tasks))
        self.put("triage_cursor.json", [])
        with open(os.path.join(self.dir, "logs", "events.jsonl"), "w", encoding="utf-8") as f:
            for ago, e in rows:
                f.write(json.dumps({**e, "t": stamp(0), "create_time": stamp(ago)}, ensure_ascii=False) + "\n")
        self.put("ai_reqs.json", {e["message_id"]: {"is_req": False} for _, e in rows})
        out = []

        class Stop(Exception):
            pass

        def stop(_):
            raise Stop
        with mock.patch("builtins.print", side_effect=lambda x, **k: out.append(json.loads(x))), mock.patch.object(triage.time, "sleep", stop), \
                mock.patch.object(watch_rules.Night, "on", lambda *_: False):  # 按白天测，晚上跑结果也一样
            for _ in range(2):  # 重挂一次监听，不能再报一遍
                try:
                    triage.watch(self.make(), os.path.join(self.dir, "triage_cursor.json"))
                except Stop:
                    pass
        return {x["msg"]: x for x in out if x.get("msg")}, [x["msg"] for x in out if x.get("msg")]

    def test_backfilled_answers_are_not_fresh_orders(self):
        me = "陈小明"
        task = {"refs": ["q"], "project": "FindTM2", "session": "s", "title": "t", "status": "open", "at": ""}
        got, order = self.run_watch(
            (1300, ev("要不要合 release？", "q", sender=me)),
            (1200, ev("合吧", "say", sender=me, backfill=True)),
            (1100, ev("@小王 先别合，还有问题", "later", sender=me)),
            (900, ev("@陈小明 看下 findtm2", "miss", backfill=True, mentioned=True)),
            (5, ev("@陈小明 roommatch 也看下", "live", mentioned=True)), tasks=[task])
        self.assertEqual(len(order), len(set(order)))
        late = got["say"]["late"]
        self.assertEqual((late["minutes"], late["confirm_first"]), (20, True))
        self.assertIn("先别合", late["after"][0])
        self.assertFalse(got["miss"]["late"]["confirm_first"])
        self.assertIsNone(got["live"]["late"])

    def test_push_says_who_does_it(self):
        note = "# [find_tm2 » {0}](https://jenkins.x.vip/job/find_tm2/job/{0}/)\n---\n- 任务：[#25](https://jenkins.x.vip/job/find_tm2/25/)\n- 状态：<font color=#1>{1}</font>\n- 执行人：Xiaoming Chen"
        got, order = self.run_watch(
            (300, ev("@陈小明 findtm2 每日任务有个数限制吗？", "q", mentioned=True)), (290, ev("@陈小明 findtm2 第 5 关进不去，改一下", "f", mentioned=True)),
            (200, ev(note.format("FindTM2_iOS_Debug", "start"), "b0", chat="FindTM2打包通知群", sender="包包下载", conv="c9")),
            (100, ev(note.format("FindTM2_iOS_Debug", "success"), "b1", chat="FindTM2打包通知群", sender="包包下载", conv="c9")))
        self.assertEqual(order, ["q", "f", "b1"])
        self.assertEqual((got["q"]["lane"], got["f"]["lane"], got["b1"]["lane"]), ("后台分身查", "排给项目会话", "后台分身查"))
        self.assertIn("--kind query --project FindTM2", got["q"]["cmd"])
        self.assertEqual((got["f"]["same_as"], got["f"]["urgent"][:2]), ("q", "马上"))
        self.assertIn("核包", got["b1"]["do"])
        log = [json.loads(x) for x in open(os.path.join(self.dir, "triage_log.jsonl"), encoding="utf-8")]
        self.assertEqual([(x["msg"], x["lane"]) for x in log], [("q", "后台分身查"), ("f", "排给项目会话")])  # 打包完成不算分诊，不计入复盘

    def test_does_not_wait_for_a_stopped_judge(self):
        rows = [(200 + i, ev(f"第 {i} 条", f"m{i}")) for i in range(6)] + [(90, ev("@小王 roommatch 要不要分开？", "ask", sender="陈小明")), (60, ev("分开吧", "x"))]
        with mock.patch.object(triage, "JUDGE_DOWN_WAIT", 0), mock.patch.object(Triage, "verdicts", return_value={}):
            self.assertIn("x", self.run_watch(*rows)[0])
        with mock.patch.object(Triage, "verdicts", return_value={"m0": {}}):
            self.assertNotIn("x", self.run_watch(*rows)[0])  # 研判正常时照旧等结论

    def test_direct_messages_do_not_wait_for_the_judge(self):
        """@我、单聊、引用、点名一看就是找我的：先推，研判后补（2026-12-31 中位多等了 168 秒）"""
        rows = [(3, ev("@陈小明 roommatch 好了吗", "at", mentioned=True)), (3, ev("在吗", "dm", kind="all-direct", conv="d")), (3, ev("陈小明 看下", "name")),
                (3, ev("@陈小明 [图片消息](mediaId=@x) 这个改下", "pic", mentioned=True)), (3, ev("这个要改", "other"))]
        with mock.patch.object(Triage, "verdicts", return_value={}):
            self.assertEqual(set(self.run_watch(*rows)[0]), {"at", "dm", "name"})  # 带图的等识图，没点我的等研判

    def test_late_verdict_adds_what_was_missing(self):
        """先推时没定下项目，研判出来后补一句；没有新信息就不出声"""
        turns, out = [], []

        class Stop(Exception):
            pass

        def sleep(_):
            turns.append(1)
            if len(turns) == 3:
                raise Stop
        self.put("logs/listen_state.json", {"pid": os.getpid(), "checked_at": self.now, "missing": []})
        self.put("triage_cursor.json", [])
        now = datetime.fromtimestamp(self.now).strftime("%Y-%m-%d %H:%M:%S")
        with open(os.path.join(self.dir, "logs", "events.jsonl"), "w", encoding="utf-8") as f:
            for e in (ev("@陈小明 第 5 关进不去，改一下", "a", mentioned=True, when=now), ev("@陈小明 roommatch 第 6 关改一下", "b", mentioned=True, when=now, conv="c2"),
                      ev("@陈小明 roommatch 第 7 关改一下", "c", mentioned=True, when=now, conv="c3")):
                f.write(json.dumps(e, ensure_ascii=False) + "\n")
        vs = {"a": {"project": "FindTM2"}, "b": {"project": "FindTM2"}, "c": {"project": "RoomMatch2"}}
        with mock.patch("builtins.print", side_effect=lambda x, **k: out.append(json.loads(x))), mock.patch.object(triage.time, "sleep", sleep), \
                mock.patch.object(watch_rules.Night, "on", lambda *_: False), mock.patch.object(Triage, "verdicts", lambda _: vs if turns else {}):
            with self.assertRaises(Stop):
                triage.watch(self.make(), os.path.join(self.dir, "triage_cursor.json"))
        more = {x["update_of"]: x for x in out if x.get("update_of")}
        self.assertEqual(set(more), {"a", "b"})
        self.assertEqual((more["a"]["project"], more["a"]["lane"]), ("FindTM2", "排给项目会话"))
        self.assertIn("go --kind fix --project FindTM2", more["a"]["cmd"])
        self.assertIn("先核对", more["b"]["note"])
        self.assertNotIn("cmd", more["b"])

    def test_backfilled_message_already_dispatched_is_skipped(self):
        for status in ("open", "closed"):
            task = {"refs": ["miss"], "project": "FindTM2", "session": "s", "title": "t", "status": status, "at": ""}
            got, _ = self.run_watch((900, ev("@陈小明 看下 findtm2", "miss", backfill=True, mentioned=True)), tasks=[task])
            self.assertEqual(got, {})


class PendingTest(unittest.TestCase):
    def test_same_scope_as_widget(self):
        d = {"my_projects": ["A"], "mine": {"req": ["r1", "r2", "r3"]},
             "requirements": [{"message_id": "r1", "show": True, "project": "A", "req_root": "r1"}, {"message_id": "r2", "show": True, "project": "A", "req_root": "r1"},
                              {"message_id": "r3", "show": True, "project": "B"}, {"message_id": "r4", "show": True, "project": "A"}],
             "promises": {"open": [{"id": "p1", "due": "2026-12-29 12:30:00"}, {"id": "p2", "due": "2026-12-30 12:00:00"}]},
             "waits": {"open": [{"id": "w1", "due": "2026-12-29 12:30:00"}]},
             "jira": {"mine": [{"key": "A-1", "mapped_project": "A"}, {"key": "B-1", "mapped_project": "B"}]}}
        got = pending(d, datetime(2026, 12, 29, 12, 0))
        self.assertEqual([(x["type"], x["id"]) for x in got], [("我答应的", "p1"), ("新需求", "r1"), ("Jira", "A-1")])


class DoneTest(unittest.TestCase):
    def test_undo_reopens_promise(self):
        """撤回曾经又标了一次完成"""
        for extra, want in (([], "/api/promise/done"), (["--undo"], "/api/promise/reopen")):
            with mock.patch.object(triage.Host, "call", return_value={"ok": True}) as call, mock.patch("builtins.print"), mock.patch.object(sys, "argv", ["triage.py", "done", "--promise", "p1", *extra]):
                self.assertEqual(triage.main(), 0)
            call.assert_called_once_with(want, {"id": "p1"})


class GoTest(Base):
    def setUp(self):
        super().setUp()
        for m in (mock.patch.object(watch_rules.Night, "on", lambda *_: self.night), mock.patch.object(triage, "unity_editors", lambda *_: [])):
            m.start()
            self.addCleanup(m.stop)
        self.night, self.acked = False, []
        os.makedirs(os.path.join(self.dir, "logs"), exist_ok=True)
        with open(os.path.join(self.dir, "logs", "events.jsonl"), "w", encoding="utf-8") as f:
            for e in (ev("roommatch 第 5 关改一下", "m1"), ev("roommatch 第 6 关改一下", "m2"), ev("roommatch 好了吗", "q"), ev("改一下", "me", sender="陈小明")):
                f.write(json.dumps(e, ensure_ascii=False) + "\n")

    def go(self, kind="fix", mid="m1", react=None, **kw):
        t = self.make()
        return triage.go(t, kind, t.registry.find_by_name("RoomMatch2"), "改关卡", mid, react=react or (lambda conv, m: (self.acked.append((conv, m)) or True, "")), **kw)

    def rows(self):
        return Tasks(os.path.join(self.dir, "triage_tasks.json")).open()

    def test_one_step(self):
        res, text = self.go(extra="完成标准：第 5 关能过")
        self.assertEqual((res["status"], res["ack"], self.acked), ("open", "已贴 OK", [("c1", "m1")]))
        self.assertEqual([x["refs"] for x in self.rows()], [["m1"]])
        self.assertIn("第 5 关改一下", text)
        self.assertIn("完成标准：第 5 关能过", text)
        self.assertIn("task close --ref m1", res["next"])
        res, text = self.go(mid="m2")  # 同项目还在做：排队，手势照贴，不出简报免得顺手就派了
        self.assertEqual((res["status"], text, len(self.acked)), ("queued", "", 2))
        self.assertNotIn("stale", res)

    ALIVE = staticmethod(lambda sid: {"idle": 60, "archived": False, "last": ""} if sid else {})

    def tasks(self):
        return Tasks(os.path.join(self.dir, "triage_tasks.json"))

    def test_goes_to_the_session_already_working(self):
        """同项目有会话在改：并给它，不等它全部做完（2026-12-31 扫帚、磁铁就是这样一起做完的）"""
        self.tasks().add(["m1"], "RoomMatch2", "s1", "甲")
        res, text = self.go(mid="m2", extra="完成标准：第 6 关能过", state=self.ALIVE)
        self.assertEqual((res["status"], res["session"], res["ack"]), ("merge", "s1", "已贴 OK"))
        self.assertTrue(text.startswith("新增一项"))
        for want in ("第 6 关改一下", "完成标准：第 6 关能过", "各自单独提交"):
            self.assertIn(want, text)
        self.assertNotIn("开会话参数", text)
        self.assertEqual([x["status"] for x in self.rows()], ["open", "queued"])  # 送到之前仍在排队，发失败也不会丢
        self.assertIn("task add --ref m2 --project RoomMatch2 --session s1", res["next"])
        self.tasks().add(["m2"], "RoomMatch2", "s1")
        self.assertEqual([(x["refs"], x["merged"]) for x in self.rows()], [(["m1", "m2"], [{"refs": ["m2"], "title": "改关卡"}])])

    def test_when_not_to_merge(self):
        self.tasks().add(["m1"], "RoomMatch2", "s1", "甲")
        states = {"单独排队": ({"alone": True}, self.ALIVE), "已归档": ({}, lambda _: {"idle": 60, "archived": True, "last": ""}),
                  "停太久": ({}, lambda _: {"idle": 13 * 3600, "archived": False, "last": ""}), "查不到": ({}, lambda _: {})}
        for name, (kw, st) in states.items():
            with self.subTest(name):
                res, text = self.go(mid="m2", state=st, **kw)
                self.assertEqual((res["status"], text), ("queued", ""))

    def test_session_not_registered_yet(self):
        self.tasks().add(["m1"], "RoomMatch2", "", "甲")
        self.assertEqual(self.go(mid="m2")[0]["status"], "queued")

    def test_quiet_time_sends_nothing(self):
        run = mock.Mock(side_effect=AssertionError("不该发"))
        self.night = True
        t = self.make()
        t.gateway_group = "mine"
        self.assertEqual(triage.send(t, "别的群", "标题", "已修好，提交 abc", "k", [], run=run)["msg"], triage.QUIET)
        self.assertEqual(triage.thumbs(t, ["m1"], react=run)[0]["err"], triage.QUIET)
        run.assert_not_called()
        with self.assertRaises(AssertionError):  # 用户自己的群照常发
            triage.send(t, "mine", "标题", "已修好，提交 abc", "k", [], run=run)

    def test_query_takes_no_place(self):
        res, text = self.go("query", "q")
        self.assertTrue(res["ok"] and text)
        self.assertEqual(self.rows(), [])

    def test_stops_when_it_should(self):
        self.assertFalse(self.go(mid="nope")[0]["ok"])
        self.assertFalse(self.go(mid="")[0]["ok"])
        self.night = True
        res, text = self.go()
        self.assertEqual((res["status"], res["ack"], bool(text), self.acked), ("open", triage.QUIET, True, []))  # 休息时间活照派，只是不贴手势
        self.assertTrue(self.go(mid="me")[0]["ok"])  # 用户本人给的随时做，不给自己贴
        self.assertEqual(self.acked, [])

    def test_ack_failure_does_not_block(self):
        with mock.patch.object(triage.time, "sleep"), mock.patch("gateway.claims.time.sleep"):
            res, text = self.go(react=lambda *_: (False, "网断了"))
        self.assertEqual((res["status"], res["ack"], bool(text)), ("open", "网断了", True))

    def test_already_being_done(self):
        Tasks(os.path.join(self.dir, "triage_tasks.json")).add(["m1"], "RoomMatch2", "s1", "甲")
        res, text = self.go()
        self.assertEqual((res["session"], text), ("s1", ""))
        self.assertIn("SendMessage", res["msg"])

    def test_queue_names_the_idle_one_in_front(self):
        Tasks(os.path.join(self.dir, "triage_tasks.json")).add(["m1"], "RoomMatch2", "s1", "甲")
        with mock.patch.object(triage.stale, "__defaults__", (lambda sid: {"idle": 7200, "archived": False, "last": "已推送"},)):
            res, _ = self.go(mid="m2")
        self.assertEqual((res["stale"][0]["hours"], res["stale"][0]["last"]), (2.0, "已推送"))
        self.assertIn("task close", res["msg"])


class MergedCloseTest(unittest.TestCase):
    def test_closing_the_session_keeps_merged_work(self):
        with tempfile.TemporaryDirectory() as d:
            t = Tasks(os.path.join(d, "t.json"))
            t.add(["a1"], "A", "s1", "甲")
            t.add(["a2"], "A", "s1")  # 同一件事的补充，跟着原来那件走
            t.add(["b"], "A", "", "乙")
            t.add(["c"], "B", "", "丙")
            t.add(["b"], "A", "s1")
            self.assertEqual(t.close("s1"), [])
            self.assertEqual([(x["title"], x["status"], x["done"]) for x in t.open("A")], [("甲", "open", ["a1", "a2"])])
            self.assertEqual([x["title"] for x in t.close("b")], ["甲"])
            self.assertEqual(t.open("A"), [])
            self.assertEqual([x["refs"] for x in t.open("B")], [["c"]])


class StaleTest(unittest.TestCase):
    def test_idle_sessions(self):
        row = lambda s, status="open", project="A", **kw: {"project": project, "title": s, "status": status, "session": s, "refs": [s + "-r"], "at": "2026-12-30 10:00:00", **kw}  # noqa: E731
        st = {"old": {"idle": 7200, "archived": False, "last": "推了"}, "busy": {"idle": 60, "archived": False, "last": ""}, "gone": {"idle": 60, "archived": True, "last": ""}, "ro": {"idle": 9999, "archived": False, "last": ""}}
        got = triage.stale([row("old"), row("wait", "queued"), row("busy", project="B"), row("gone", project="C"), row("ro", place=triage.READONLY, project="D"), row("unknown", project="E"),
                            {**row("x", project="F"), "session": ""}], lambda s: st.get(s, {}))
        self.assertEqual([(x["project"], x["ref"], x["blocking"]) for x in got], [("A", "old", ["wait"]), ("C", "gone", []), ("F", "x-r", [])])  # 查不到的不猜

    def test_reads_desktop_record(self):
        sid = "local_1a3546b9-0c63-4ab0-8cf2-736706e25f0e"
        with tempfile.TemporaryDirectory() as d:
            self.assertEqual(triage.session_state(sid, d), {})
            with open(os.path.join(d, sid + ".json"), "w", encoding="utf-8") as f:
                json.dump({"lastActivityAt": (time.time() - 7200) * 1000, "isArchived": False, "turnWrapUp": {"description": "已推送"}}, f)
            got = triage.session_state(sid, d)
            self.assertEqual((round(got["idle"], -2), got["last"]), (7200, "已推送"))
            self.assertEqual(triage.session_state("../" + sid, d), {})


class TasksTest(unittest.TestCase):
    def setUp(self):
        d = tempfile.TemporaryDirectory()
        self.addCleanup(d.cleanup)
        self.t = Tasks(os.path.join(d.name, "t.json"))

    def test_same_session_merges(self):
        self.t.add(["m1"], "A", "s1", "甲")
        self.t.add(["m2"], "A", "s1", "甲")
        self.assertEqual([x["refs"] for x in self.t.open("A")], [["m1", "m2"]])

    def test_closing_one_ref_keeps_the_rest(self):
        self.t.add(["J-1", "J-2"], "A", "s1", "甲")
        self.assertEqual(self.t.close("J-1"), [])
        self.assertEqual(len(self.t.open("A")), 1)
        self.t.add(["J-1"], "A", "s1")  # 返工
        self.assertEqual(self.t.close("J-2"), [])
        self.assertEqual(len(self.t.close("J-1")), 1)
        self.t.add(["J-3", "J-4"], "A", "s2", "乙")
        self.assertEqual(len(self.t.close("s2")), 1)  # 给会话 ID 整条关掉

    def test_one_at_a_time_per_project(self):
        self.assertEqual(self.t.add(["m1"], "A", "", "甲")["status"], "open")
        self.assertEqual(self.t.add(["m1"], "A", "s1")["session"], "s1")
        self.assertEqual(self.t.add(["m2"], "A", "s2", "乙")["status"], "queued")
        self.assertEqual(self.t.add(["m3"], "B", "s3", "丙")["status"], "open")  # 别的项目不受影响
        self.assertEqual(self.t.add(["m2"], "A", "s2")["status"], "queued")
        self.t.close("m1")
        self.assertEqual((self.t.add(["m2"], "A", "s2")["status"], self.t.open("A")[0]["session"]), ("open", "s2"))
        self.assertEqual(len(self.t.close("m2")), 1)
        self.assertEqual([x["project"] for x in self.t.open()], ["B"])

    def test_only_readonly_runs_in_parallel(self):
        """同项目的修改排队，免得抢 Unity；只查不改的不用排。"""
        self.t.add(["m1"], "A", "s1", "甲")
        self.assertEqual(self.t.add(["r1"], "A", "s4", "查一", READONLY)["status"], "open")
        self.assertEqual(self.t.add(["r2"], "A", "s5", "查二", READONLY)["status"], "open")
        self.assertEqual(self.t.add(["m2"], "A", "s2", "乙")["status"], "queued")
        self.assertEqual(self.t.add(["m3"], "A", "s3", "丙")["status"], "queued")
        self.assertEqual(self.t.ready("A"), [])
        self.t.close("m1")
        self.assertEqual([x["refs"][0] for x in self.t.ready("A")], ["m2"])  # 还有查询在跑也轮得到
        self.assertEqual(self.t.add(["m2"], "A", "s2")["status"], "open")
        self.assertEqual(self.t.add(["m3"], "A", "s3")["status"], "queued")


class UnityTest(unittest.TestCase):
    def test_only_real_editor_of_that_project(self):
        exe = "/Applications/Unity/Hub/Editor/2022.3.62f2/Unity.app/Contents/MacOS/Unity"
        ps = f"""  11 {exe} -projectpath /w/FindTM2/FindTM2 -useHub -accessToken SECRET
  12 {exe} -adb2 -batchMode -name AssetImportWorker0 -projectPath /w/FindTM2/FindTM2
  13 {exe} -projectPath /w/FindTM2_old/x
  14 {exe} -projectPath /w/My Game/Client -logFile a.log
  15 grep Unity"""
        got = unity_editors("/w/FindTM2", ps)
        self.assertEqual(got, [{"pid": 11, "version": "2022.3.62f2", "path": "/w/FindTM2/FindTM2"}])
        self.assertEqual([x["pid"] for x in unity_editors("/w/My Game", ps)], [14])


class DecisionTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.d = triage.decision_dir(self.tmp.name)

    def test_withdrawn_when_gateway_is_down(self):
        r = triage.ask_decision(self.tmp.name, "出包吗", "", ["出", "不出"], wait=0.1)
        self.assertFalse(r["ok"])
        self.assertEqual(triage.decision.rows(self.d), [])

    def test_bad_input_is_refused(self):
        for opts in (["出"], ["出", "出"], ["出", "x" * 21], ["出", "[不出]"]):
            self.assertFalse(triage.ask_decision(self.tmp.name, "出包吗", "", opts, wait=0.1)["ok"])
        self.assertIn("不该发", triage.ask_decision(self.tmp.name, "出包吗", "见 /Users/x/a.md", ["出", "不出"], wait=0.1)["msg"])

    def test_only_the_asker_gets_the_answer(self):
        mine = triage.decision.create(self.d, "我问的", "", ["出", "不出"])["id"]
        other = triage.decision.create(self.d, "别人问的", "", ["出", "不出"], owner="local_x")["id"]
        for i in (mine, other):
            triage.decision.patch(self.d, i, answer={"option": "出", "text": "出"})
        self.assertEqual([g["decision"] for g in triage.new_answers(self.tmp.name)], [mine])
        self.assertIn("只能由它领", triage.wait_answer(self.tmp.name, other, "local_y")["msg"])
        self.assertNotIn("delivered", triage.decision.load(self.d, other))  # 别人来领不影响它
        self.assertEqual(triage.wait_answer(self.tmp.name, other, "local_x")["choice"], "出")
        self.assertIn("领过", triage.wait_answer(self.tmp.name, other, "local_x")["msg"])

    def test_answer_reported_once(self):
        x = triage.decision.create(self.d, "出包吗", "背景", ["出", "不出"], project="A", session="local_1")
        self.assertEqual(triage.new_answers(self.tmp.name), [])
        triage.decision.patch(self.d, x["id"], answer={"option": "出", "text": "出"})
        got = triage.new_answers(self.tmp.name)
        self.assertEqual([(g["decision"], g["choice"], g["session"]) for g in got], [(x["id"], "出", "local_1")])
        self.assertEqual(triage.new_answers(self.tmp.name), [])


class ShareDiskTest(unittest.TestCase):
    """共享盘掉了直接挂，不先试登录（2026-12-31 试登录误报，多断了 26 分钟）。"""
    def setUp(self):
        f = tempfile.NamedTemporaryFile("w", delete=False)
        f.write("smb://u@host/Work\n")
        f.close()
        self.url = f.name
        self.addCleanup(os.unlink, f.name)

    def fake(self, up_after):
        calls = []

        def run(cmd, **kw):
            calls.append(cmd)
            n = sum(c[0].endswith("mount") for c in calls)
            return mock.Mock(stdout="//u@h/Work on /Volumes/Work (smbfs)" if n > up_after else "")
        return run, calls

    def test_mounted_does_nothing(self):
        run, calls = self.fake(0)
        self.assertEqual(triage.share_disk(run, lambda s: None, self.url), "正常")
        self.assertEqual(len(calls), 1)

    def test_remount_without_login_probe(self):
        run, calls = self.fake(2)
        self.assertIn("挂回", triage.share_disk(run, lambda s: None, self.url))
        self.assertEqual([c for c in calls if "smb_mount" in c[0]], [[triage.SHARE_MOUNT, "smb://u@host/Work"]])
        self.assertFalse([c for c in calls if c[0].endswith("open")])  # open 会弹登录框，没人点就卡住
        self.assertFalse([c for c in calls if "smbutil" in c[0]])

    def test_still_down_says_what_to_do(self):
        run, _ = self.fake(99)
        self.assertIn("没挂上", triage.share_disk(run, lambda s: None, self.url))


if __name__ == "__main__":
    unittest.main()
