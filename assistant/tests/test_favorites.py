"""AI 自动收藏：过滤、分段、本地校验、两次复核分流、去重与版本、学习、接口"""
import json
import os
import sys
import tempfile
import unittest
from datetime import datetime, timedelta
from unittest import mock

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "dashboard")))

import favorites as fav  # noqa: E402

ME = "张三"
PROJECTS = {"GameA": ["gamea", "ga1"], "GameB": ["gameb"]}
BASE = datetime.now().replace(microsecond=0) - timedelta(hours=10)
DOC = "https://alidocs.dingtalk.com/i/nodes/AbCdEf123456?utm_source=im&corpId=x"


def ev(n, sender, content, conv="cidG==", chat="GameA研发群", kind="all-group", minutes=None, **kw):
    when = (BASE + timedelta(minutes=n if minutes is None else minutes)).strftime(fav.FMT)
    return {"message_id": f"msg{n}", "conversation_id": conv, "chat": chat, "kind": kind, "sender": sender, "content": content,
            "create_time": when, "mentioned": False, "quoted_sender": "", **kw}


def projects_in(text):
    t = (text or "").lower()
    return [n for n, a in PROJECTS.items() if n.lower() in t or any(x in t for x in a)]


class Base(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = tmp.name
        self.reminders, self.ledger = [], []
        for k, v in (("EVENTS", "events.jsonl"), ("ITEMS_FILE", "favorites.json"), ("STATE_FILE", "state.json"), ("BOOKMARKS", "bookmarks.json")):
            p = mock.patch.object(fav, k, os.path.join(self.dir, v))
            p.start()
            self.addCleanup(p.stop)

        def add_reminder(title, due_at="", project=""):
            self.reminders.append((title, due_at, project))
            return (True, {"due_at": due_at}) if due_at else (False, "请设置触发时间")

        p = mock.patch.dict(fav.HOOKS, dict(
            me_name=lambda: ME, profile=lambda: "程序", confirmed=lambda: True, my_projects=lambda: ["GameA"], projects_in=projects_in,
            aliases=lambda: list(PROJECTS.items()), config=lambda: {}, ledger=lambda *a: self.ledger.append(a), add_reminder=add_reminder))
        p.start()
        self.addCleanup(p.stop)
        p = mock.patch.object(fav, "doc_info", lambda url: "")
        p.start()
        self.addCleanup(p.stop)
        fav.load()
        fav.S.update(enabled=True, calibrated=True, backfilled=True)

    def write(self, *events):
        with open(fav.EVENTS, "w", encoding="utf-8") as f:
            f.writelines(json.dumps(e, ensure_ascii=False) + "\n" for e in events)

    def run_ai(self, cands, *verdicts, force=True):
        """cands：初筛结果；verdicts：两次复核各自保留的 id 列表（默认都全部保留）"""
        self.prompts = []
        votes = list(verdicts) or [None, None]

        def ask(prompt):
            self.prompts.append(prompt)
            if "挑刺的复核人" not in prompt:
                return cands
            keep = votes.pop(0) if votes else None
            return [{"id": c["id"], "keep": keep is None or c["id"] in keep, "reject_reason": "" if keep is None or c["id"] in keep else "只是过程"}
                    for c in cands]
        with mock.patch.object(fav, "_ask", ask):
            return fav.tick(force)

    def by_status(self, st):
        return [i for i in fav.items.values() if i["status"] == st]


def cand(i="m1", **kw):
    return {"id": i, "type": "message", "title": "适配器最高 2.5", "summary": "s", "scope": "通用", "relation": "role",
            "evidence": "最高只能升到 2.5", "reuse": "升级时", **kw}


class TestParsing(Base):
    def test_bots_and_own_cards_are_ignored(self):
        for e in (ev(1, "包包下载", "### 📦 x"), ev(2, "AI小龙", "# JIRA x"), ev(3, "通勤助手", "出门"), ev(4, "Jenkins 通知助手", "x"),
                  ev(5, ME, "⏰ 快到期", chat=ME), ev(6, "李四", "打卡", chat="工作通知:公司"), ev(7, "李四", "  ")):
            self.assertTrue(fav.ignored(e, ME), e["content"])
        self.assertFalse(fav.ignored(ev(8, "王五", "周会改到三点"), ME))
        self.assertTrue(fav.ignored(ev(9, "李四", "hi", chat="水群"), ME, {"ignore_chats": ["水群"]}))

    def test_secret_detection_and_redaction(self):
        for t in ("后台密码：Abc12345", "password = hunter22", "token: abcd1234", "key 是 sk-abcdefghijklmnop1234", "账号 admin 密码 Qwer1234!"):
            self.assertTrue(fav.has_secret(t), t)
        self.assertNotIn("Abc12345", fav.redact("后台密码：Abc12345，别外传"))
        for t in ("密码忘了怎么办", "Adjust事件token申请清单_20261224.xlsx", "登录密码改版需求"):
            self.assertFalse(fav.has_secret(t), t)

    def test_link_key_ignores_tracking(self):
        self.assertEqual(fav.link_key(DOC), fav.link_key("https://alidocs.dingtalk.com/i/nodes/AbCdEf123456?cid=9"))
        self.assertEqual(fav.link_key("https://docs.google.com/spreadsheets/d/1x1VbJIVm2Gjs/edit#gid=1"), "google:1x1VbJIVm2Gjs")
        self.assertNotEqual(fav.link_key("https://a.com/x?id=1"), fav.link_key("https://a.com/x?id=2"))

    def test_doc_card_links(self):
        text = f"接入指南\n创建者：李四\n![image](https://img.alicdn.com/a.png)\n[{DOC}]({DOC})\n[引用] 王五: https://b.com/z"
        self.assertEqual([(l["title"], l["url"]) for l in fav.extract_links(text)], [("接入指南", DOC)])
        self.assertEqual(len(fav.extract_links("https://a.com/x url: https://a.com/x")), 1)
        self.assertEqual(fav.extract_links("[规划表](https://a.com/p) 看下")[0]["title"], "规划表")

    def test_version_key(self):
        a = fav.version_key("GameA_复查清单_给程序_20261224_134414.md")
        self.assertEqual(a, fav.version_key("GameA_复查清单_给程序_20261223_173807.md"))
        self.assertEqual(fav.version_key("Reply_EN_GameA_1.0.1(5).txt"), fav.version_key("Reply_EN_GameA_1.0.2(1).txt"))
        self.assertNotEqual(a, fav.version_key("GameA_删除清单_给程序_20261223.md"))

    def test_internal_ids_never_shown(self):
        self.assertEqual(fav.no_ids("且与 m64 同属一天的通知", {"m64": "升级计划"}), "且与「升级计划」同属一天的通知")
        self.assertEqual(fav.no_ids("已被m7替代；见 m8、m9"), "已被另一条消息替代；见另一条消息、另一条消息")
        for t in ("升级到 5.0", "com1 端口", "M4 芯片", "http://a.com/m64x", ""):
            self.assertEqual(fav.no_ids(t), t)

    def test_stored_ids_cleaned_on_load(self):
        self.write(ev(1, "李四", TestRouting.TEXT))
        self.run_ai([cand()])
        next(iter(fav.items.values()))["doubt"] = "两次复核意见不一致：与 m64 重复"
        fav.S["rejected"] = [{"id": "rej_1", "title": "x", "why": "已被 m3 替代", "at": fav.now(), "item": None}]
        fav.save()
        fav.load()
        self.assertEqual(next(iter(fav.items.values()))["doubt"], "两次复核意见不一致：与另一条消息重复")
        self.assertEqual(fav.S["rejected"][0]["why"], "已被另一条消息替代")

    def test_evidence_must_exist_in_source(self):
        self.assertTrue(fav.evidence_ok("最高只能升到 **2.5**。", ["示例最高只能升到 2.5，注意"]))
        self.assertTrue(fav.evidence_ok("最高只能…注意", ["最高只能升到 2.5，注意"]))
        self.assertFalse(fav.evidence_ok("最高可以升到 5.0", ["最高只能升到 2.5"]))
        self.assertFalse(fav.evidence_ok("", ["x"]))
        card = f"接入指南\n创建者：李四\n![image](https://img.alicdn.com/a.png)\n[{DOC}]({DOC})"
        self.assertTrue(fav.evidence_ok(f"接入指南 创建者：李四 {DOC.split('?')[0]}", [card]))     # AI 照抄时会跳过图片
        self.assertFalse(fav.evidence_ok(DOC, [card]))


class TestSegments(Base):
    def seg(self, *evs, seen=(), at=None):
        return fav.segments([{**e, "when": e["create_time"]} for e in evs], set(seen), at=at)

    def test_waits_until_quiet_or_too_long(self):
        es = [ev(i, "李四", "x") for i in range(0, 60, 10)]
        self.assertEqual(self.seg(*es, at=BASE + timedelta(minutes=55)), [])
        self.assertEqual(len(self.seg(*es, at=BASE + timedelta(minutes=81))), 1)
        busy = [ev(i, "李四", "x") for i in range(0, 185, 5)]
        self.assertEqual(len(self.seg(*busy, at=BASE + timedelta(minutes=185))), 1)

    def test_seen_messages_become_context(self):
        s = self.seg(ev(1, "李四", "旧"), ev(2, "李四", "新"), seen=["msg1"])[0]
        self.assertEqual([e["message_id"] for e in s["ctx"]], ["msg1"])
        text, idx = fav.render([s])
        self.assertIn("[上文]", text)
        self.assertEqual([e["message_id"] for e, _ in idx.values()], ["msg2"])

    def test_long_conversation_is_split_without_losing_messages(self):
        es = [ev(i, "李四", "字" * 300) for i in range(1, 41)]
        bs = fav.batches(self.seg(*es), limit=4000)
        self.assertGreater(len(bs), 3)
        self.assertEqual([e["message_id"] for b in bs for s in b for e in s["new"]], [e["message_id"] for e in es])
        self.assertTrue(bs[1][0]["ctx"])
        self.assertTrue(all(len(fav.render(b)[0]) < 8000 for b in bs))


class TestPromptSize(Base):
    def test_review_split_by_length_and_count(self):
        def c(i, n):
            return {**cand(f"m{i}"), "context": "字" * n}
        big = [c(i, 4500) for i in range(12)]
        parts = fav.review_chunks(big)
        self.assertEqual([x["id"] for p in parts for x in p], [x["id"] for x in big])
        self.assertTrue(all(len(fav.review_prompt(p)) < 22000 for p in parts))
        self.assertEqual([len(p) for p in fav.review_chunks([c(i, 10) for i in range(25)])], [12, 12, 1])
        self.assertEqual([len(p) for p in fav.review_chunks([c(1, 50000)])], [1])
        self.assertEqual(fav.review_chunks([]), [])


class TestRouting(Base):
    TEXT = "示例适配器最高只能升到 2.5"

    def test_both_reviews_agree(self):
        self.write(ev(1, "李四", self.TEXT))
        self.assertTrue(self.run_ai([cand()]))
        it = self.by_status("active")[0]
        self.assertEqual((it["project"], it["scope"], it["relation"]), ("GameA", "project", "role"))
        self.assertEqual(it["source"]["message_ids"], ["msg1"])
        self.assertIn("2.5", it["snapshot"])

    def test_disagreement_goes_to_pending_and_both_no_is_rejected(self):
        self.write(ev(1, "李四", self.TEXT), ev(2, "李四", "发版前一定跑清单"))
        self.run_ai([cand(), cand("m2", evidence="发版前一定跑清单", title="清单")], ["m1"], [])
        self.assertEqual([i["title"] for i in self.by_status("pending")], ["适配器最高 2.5"])
        self.assertIn("不一致", self.by_status("pending")[0]["doubt"])
        self.assertEqual([(r["title"], r["why"]) for r in fav.S["rejected"]], [("清单", "只是过程")])

    def test_review_reason_uses_titles(self):
        self.write(ev(1, "李四", self.TEXT), ev(2, "李四", "发版前一定跑清单"))

        def ask(prompt):
            if "挑刺的复核人" not in prompt:
                return [cand(), cand("m2", evidence="发版前一定跑清单", title="清单")]
            return [{"id": "m1", "keep": True}, {"id": "m2", "keep": False, "reject_reason": "与 m1 说的是一件事"}]
        with mock.patch.object(fav, "_ask", ask):
            fav.tick(True)
        self.assertEqual(fav.S["rejected"][0]["why"], "与「适配器最高 2.5」说的是一件事")

    def test_first_calibration_everything_pending_then_auto(self):
        fav.S.update(calibrated=False, backfilled=False)
        self.write(ev(1, "李四", self.TEXT))
        self.run_ai([cand()], force=False)
        self.assertEqual(self.by_status("active"), [])
        it = self.by_status("pending")[0]
        fav.housekeeping()
        self.assertFalse(fav.S["calibrated"])
        self.assertTrue(fav.act({"op": "accept", "id": it["id"]})[0])
        self.assertTrue(fav.S["calibrated"])

    def test_fabricated_evidence_dropped_before_review(self):
        self.write(ev(1, "李四", self.TEXT))
        self.run_ai([cand(evidence="可以随便升级到 5.0")])
        self.assertEqual(len(self.prompts), 1)       # 没有候选就不再花钱复核
        self.assertIn("原文里找不到", fav.S["rejected"][0]["why"])

    def test_claimed_relation_is_verified(self):
        self.write(ev(1, "李四", "以后周报都发到群里", chat="闲聊群"))
        self.run_ai([cand(evidence="周报都发到群里", relation="all")])
        self.assertEqual(self.by_status("pending")[0]["relation"], "weak")
        self.write(ev(2, "李四", "@所有人 以后周报都发到群里", chat="闲聊群", conv="c2"))
        self.run_ai([cand(evidence="周报都发到群里", relation="all")])
        self.assertEqual(self.by_status("active")[0]["relation"], "all")

    def test_role_outside_my_projects_is_weak(self):
        self.write(ev(1, "李四", "GameB 适配器最高只能升到 2.5", chat="GameB群"))
        self.run_ai([cand()])
        self.assertEqual((self.by_status("pending")[0]["project"], self.by_status("pending")[0]["relation"]), ("GameB", "weak"))

    def test_my_own_links_not_collected_but_confirmed_conclusion_is(self):
        self.write(ev(1, ME, "https://a.com/tool 用这个"), ev(2, ME, "按钮颜色统一用蓝色"), ev(3, "李四", "好的，就按这个"))
        self.run_ai([cand(type="link", evidence="用这个", relation="joined"), cand("m2", evidence="按钮颜色统一用蓝色", relation="joined", title="结论")])
        self.assertEqual([i["title"] for i in self.by_status("active")], ["结论"])
        self.assertIn("自己发出去", fav.S["rejected"][0]["why"])

    def test_my_conclusion_without_reply_dropped(self):
        self.write(ev(1, ME, "按钮颜色统一用蓝色"))
        self.run_ai([cand(evidence="按钮颜色统一用蓝色", relation="joined")])
        self.assertFalse(fav.items)

    def test_secret_message_never_stored(self):
        self.write(ev(1, "李四", "测试后台密码：Abc12345 大家记一下"))
        self.run_ai([cand(evidence="大家记一下", title="后台密码 Abc12345")])
        self.assertFalse(fav.items)
        self.assertNotIn("Abc12345", json.dumps(self.prompts, ensure_ascii=False))
        for f in (fav.STATE_FILE, fav.ITEMS_FILE):
            with open(f, encoding="utf-8") as fh:
                self.assertNotIn("Abc12345", fh.read())
        rid = fav.payload()["rejected"][0]
        self.assertFalse(rid["can"])
        self.assertFalse(fav.act({"op": "restore", "id": rid["id"]})[0])

    def test_series_merged_into_one(self):
        self.write(*[ev(i, "李四", f"接入{i}\n创建者：李四\n[u](https://alidocs.dingtalk.com/i/nodes/Node{i}xxxxxx)") for i in (1, 2, 3)])
        self.run_ai([cand(type="doc", title="接入合集", evidence="接入1", members=["m2", "m3", "m9"])])
        it, = self.by_status("active")
        self.assertEqual(len(it["links"]), 3)
        self.assertEqual(it["source"]["message_ids"], ["msg1", "msg2", "msg3"])

    def test_duplicate_links_skipped(self):
        with open(fav.BOOKMARKS, "w", encoding="utf-8") as f:
            json.dump([{"url": DOC, "title": "手工收藏"}], f)
        self.write(ev(1, "李四", f"规划表 {DOC.split('?')[0]}?cid=1"))
        self.run_ai([cand(type="doc", evidence="规划表")])
        self.assertFalse(fav.items)
        self.assertIn("已经收藏过", fav.S["rejected"][0]["why"])

    def test_new_version_updates_existing(self):
        def file(n, stamp):
            return ev(n, "李四", f"[文件] GameA_复查清单_{stamp}.md fileId: file{n}abc 注意：如需下载使用dws drive download命令下载")
        self.write(file(1, "20261223_100000"))
        self.run_ai([cand(type="doc", title="复查清单", evidence="GameA_复查清单")])
        self.write(file(1, "20261223_100000"), file(2, "20261224_110000"))
        self.run_ai([cand(type="doc", title="复查清单新", evidence="GameA_复查清单")])
        it, = fav.items.values()
        self.assertEqual((it["title"], it["files"][0]["file_id"], len(it["versions"])), ("复查清单新", "file2abc", 1))

    def test_unknown_project_is_global_and_pending(self):
        self.write(ev(1, "李四", self.TEXT, chat="技术群"))
        self.run_ai([cand(scope="神秘项目")])
        self.assertEqual((self.by_status("pending")[0]["scope"], self.by_status("pending")[0]["doubt"]), ("global", "项目归属不确定"))

    def test_multi_project_text_is_global(self):
        self.assertEqual(fav.resolve_scope("GameA", "gamea 和 gameb 都要升级", "GameA群"), ("", True))


class TestProgress(Base):
    def test_not_analyzed_twice(self):
        self.write(ev(1, "李四", TestRouting.TEXT))
        self.run_ai([cand()])
        self.run_ai([cand()])
        self.assertEqual((len(fav.items), self.prompts), (1, []))
        fav.load()                                    # 重启后进度还在
        self.run_ai([cand()])
        self.assertEqual(len(fav.items), 1)

    def test_call_failure_keeps_messages(self):
        self.write(ev(1, "李四", TestRouting.TEXT))
        with mock.patch.object(fav, "_ask", side_effect=fav.CallError("未登录")):
            for _ in range(5):
                self.assertFalse(fav.tick(True))
        self.assertEqual((fav.S["seen"], fav.status["state"]), ([], "error"))

    def test_bad_format_retries_then_skips(self):
        self.write(ev(1, "李四", TestRouting.TEXT))
        with mock.patch.object(fav, "_ask", side_effect=fav.FormatError("x")):
            self.assertEqual([fav.tick(True) for _ in range(3)], [False, False, True])
        self.assertEqual(fav.S["seen"], ["msg1"])
        self.assertIn("已跳过", fav.status["msg"])

    def test_array_parsing(self):
        self.assertEqual(fav._array("说明\n[]"), [])
        for t in ("没有", "[坏", ""):
            self.assertRaises(fav.FormatError, fav._array, t)

    def test_broken_file_is_backed_up_and_never_overwritten(self):
        with open(fav.ITEMS_FILE, "w", encoding="utf-8") as f:
            f.write("{坏的")
        fav.load()
        self.assertTrue(fav.broken)
        self.assertFalse(fav.act({"op": "add", "title": "x"})[0])
        fav.save()
        with open(fav.ITEMS_FILE, encoding="utf-8") as f:
            self.assertEqual(f.read(), "{坏的")
        self.assertTrue([n for n in os.listdir(self.dir) if ".broken-" in n])


class TestLearningAndApi(Base):
    def item(self, n=1):
        self.write(ev(n, "李四", f"第{n}条 {TestRouting.TEXT}"))
        self.run_ai([cand()])
        return next(i for i in fav.items.values() if i["source"]["message_ids"] == [f"msg{n}"])

    def test_three_strikes_then_pending_then_recover(self):
        for n in (1, 2, 3):
            it = self.item(n)
            self.assertEqual(it["status"], "active")
            fav.act({"op": "remove", "id": it["id"], "reason": "process"})
        it = self.item(4)
        self.assertEqual(it["status"], "pending")
        fav.act({"op": "accept", "id": it["id"]})
        self.assertEqual(self.item(5)["status"], "active")

    def test_outdated_removal_is_not_a_strike(self):
        for n in (1, 2, 3):
            fav.act({"op": "remove", "id": self.item(n)["id"], "reason": "outdated"})
        self.assertEqual(self.item(4)["status"], "active")

    def test_feedback_reaches_prompt(self):
        fav.act({"op": "remove", "id": self.item(1)["id"], "reason": "not_mine"})
        self.item(2)
        self.assertIn("不该收（与我无关）：适配器最高 2.5", self.prompts[0])

    def test_removed_can_be_restored_and_is_not_recollected(self):
        it = self.item(1)
        fav.act({"op": "remove", "id": it["id"], "reason": "process"})
        self.assertEqual(fav.payload()["items"], [])
        self.assertEqual(fav.payload()["rejected"][0]["id"], it["id"])
        fav.act({"op": "restore", "id": it["id"]})
        self.assertEqual(self.by_status("active")[0]["id"], it["id"])
        self.assertEqual([f["verdict"] for f in fav.S["feedback"]], ["应该收"])      # 改主意后只留最后一次

    def test_edit_and_remind(self):
        it = self.item(1)
        self.assertTrue(fav.act({"op": "edit", "id": it["id"], "title": "新标题", "project": "", "due": "2026-12-30"})[0])
        self.assertEqual((it["title"], it["scope"], it["edited"]), ("新标题", "global", True))
        self.assertFalse(fav.act({"op": "edit", "id": it["id"], "title": " "})[0])
        self.assertFalse(fav.act({"op": "remind", "id": it["id"], "due_at": ""})[0])
        self.assertTrue(fav.act({"op": "remind", "id": it["id"], "due_at": "2026-12-30 09:30"})[0])
        self.assertEqual(self.reminders[-1][0], "新标题")

    def test_manual_add(self):
        self.write(ev(1, "李四", f"指南\n创建者：李四\n[{DOC}]({DOC})"), ev(2, "李四", "密码：Abc12345"))
        self.assertTrue(fav.act({"op": "add_message", "mid": "msg1"})[0])
        it, = self.by_status("active")
        self.assertEqual((it["title"], it["type"], it["origin"]), ("指南", "doc", "manual"))
        self.assertFalse(fav.act({"op": "add_message", "mid": "msg1"})[0])
        self.assertFalse(fav.act({"op": "add_message", "mid": "msg2"})[0])
        self.assertFalse(fav.act({"op": "add", "title": "x", "url": "javascript:alert(1)"})[0])
        self.assertTrue(fav.act({"op": "add", "title": "后台", "url": "https://a.com"})[0])
        self.assertFalse(fav.act({"op": "add", "title": "后台2", "url": "https://a.com/"})[0])

    def test_expired_notice_archived(self):
        it = self.item(1)
        it.update(type="notice", due="2020-01-01")
        fav.housekeeping()
        self.assertEqual(it["status"], "archived")

    def test_open_in_dingtalk(self):
        self.write(ev(1, "李四", TestRouting.TEXT, conv="cid/a+b=="), ev(2, "李四", "别的", conv="other"))
        self.run_ai([cand()])
        it, = self.by_status("active")
        with mock.patch.object(fav.agent, "open_desktop", return_value=True) as op:
            self.assertTrue(fav.act({"op": "open", "id": it["id"]})[0])
            op.assert_called_once_with(
                "dingtalk://dingtalkclient/page/conversation?openConversationId=cid%2Fa%2Bb%3D%3D&openMsgId=msg1")
            self.assertFalse(fav.act({"op": "open", "id": it["id"], "mid": "msg2"})[0])      # 别的会话的消息
            self.assertFalse(fav.act({"op": "open", "id": "nope"})[0])
            self.assertEqual(op.call_count, 1)


class TestServerDetail(Base):
    def test_detail_falls_back_to_snapshot(self):
        import server
        self.write(ev(1, "李四", TestRouting.TEXT))
        self.run_ai([cand()])
        it, = self.by_status("active")
        with mock.patch.object(server, "EVENTS", os.path.join(self.dir, "none.jsonl")):      # 日志已清理
            ok, res = server.favorite_detail(it["id"])
        self.assertTrue(ok)
        self.assertEqual([(m["message_id"], m["current"]) for m in res["messages"]], [("msg1", True)])
        self.assertIn("2.5", res["messages"][0]["content"])
        self.assertFalse(server.favorite_detail("nope")[0])
        fav.act({"op": "add", "title": "后台", "url": "https://a.com"})
        manual = next(i for i in fav.items.values() if i["origin"] == "manual")
        self.assertEqual(server.favorite_detail(manual["id"])[1]["messages"], [])

    def test_brief_changes_when_items_change(self):
        a = fav.brief()
        fav.act({"op": "add", "title": "x"})
        self.assertNotEqual(a["rev"], fav.brief()["rev"])


if __name__ == "__main__":
    unittest.main()
