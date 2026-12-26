"""需求的处理方式和「查证后回复」：不要开发的消息要能分出来，查证只读、结论有依据、草稿不自动发"""
import json
import os
import sys
import tempfile
import threading
import time
import unittest
from datetime import datetime, timedelta
from unittest import mock

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "dashboard")))

import agent  # noqa: E402
import autorun  # noqa: E402
import handling  # noqa: E402
import refine  # noqa: E402
import server  # noqa: E402

GOOD = """我查了配置表和最近的提交。

```json
{"outcome": "answered", "conclusion": "第 30 关的步数现在是 25，上周五改过一次。",
 "evidence": [{"path": "Assets/Config/level.json", "line": 412, "note": "moves 字段为 25"},
              {"path": "../secret/keys.txt", "line": 1, "note": "跳出项目目录"},
              {"path": "C:\\\\Users\\\\x\\\\a.txt", "line": 2, "note": "绝对路径"}],
 "draft": "查了下，30 关现在是 25 步，上周五调过。", "missing": ""}
```"""


class SyncThread:
    """把后台线程改成当场执行，测试里不用等"""
    def __init__(self, target=None, args=(), kwargs=None, daemon=None):
        self.run = lambda: target(*args, **(kwargs or {}))

    def start(self):
        self.run()


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        for p in (mock.patch.object(handling, "RUNS_FILE", os.path.join(self.tmp.name, "verify_runs.json")),
                  mock.patch.object(handling, "runs", {}),
                  mock.patch.object(agent, "notify", lambda *a, **k: None)):
            p.start()
            self.addCleanup(p.stop)

    def verify(self, reply, root="m1"):
        calls = []

        def fake(prompt, cwd, **kw):
            calls.append((prompt, cwd, kw))
            return reply

        with mock.patch.object(agent, "call_claude", fake), mock.patch.object(handling.threading, "Thread", SyncThread):
            res = handling.start(root, {"chat": "项目群", "sender": "李四", "when": "2026-12-22 10:00:00",
                                        "clean_content": "30 关现在是多少步？"}, [], "P", self.tmp.name, "我")
        return res, calls


class TestModes(unittest.TestCase):
    def test_normalize(self):
        self.assertEqual(handling.normalize(" Verify "), "verify")
        self.assertEqual(handling.normalize("查证后回复"), "verify")
        for bad in (None, "", "ship", 3, "dev / verify"):
            self.assertEqual(handling.normalize(bad), "")

    def test_my_change_wins_over_ai(self):
        verdicts = {"m1": {"handle": "dev"}, "m2": {"handle": "乱写"}}
        self.assertEqual(handling.effective("m1", verdicts, {}), "dev")
        self.assertEqual(handling.effective("m1", verdicts, {"m1": "promise"}), "promise")
        self.assertEqual(handling.effective("m2", verdicts, {}), "")
        self.assertEqual(handling.effective("m3", verdicts, None), "")


class TestParse(unittest.TestCase):
    def test_outcomes_and_evidence_stay_inside_project(self):
        ok, res = handling.parse(GOOD)
        self.assertTrue(ok)
        self.assertEqual(res["outcome"], "answered")
        self.assertEqual([(e["path"], e["line"]) for e in res["evidence"]], [("Assets/Config/level.json", 412)])
        self.assertIn("25 步", res["draft"])
        for o in ("needs_change", "unclear"):
            ok, res = handling.parse(json.dumps({"outcome": o, "conclusion": "x", "evidence": "不是列表", "missing": "缺版本号"}))
            self.assertEqual((ok, res["outcome"], res["evidence"], res["missing"]), (True, o, [], "缺版本号"))

    def test_bad_output_is_an_error_not_a_guess(self):
        for text in ("查完了，没问题。", "```json\n{坏的}\n```", '{"outcome": "done", "conclusion": "x"}',
                     '{"outcome": "answered", "conclusion": ""}', '{"conclusion": "没有结局"}', ""):
            ok, res = handling.parse(text)
            self.assertFalse(ok, text)
            self.assertIsInstance(res, str)

    def test_takes_last_block(self):
        text = '示例：```json\n{"outcome": "unclear", "conclusion": "示例"}\n```\n正式：\n```json\n{"outcome": "answered", "conclusion": "正式结论"}\n```'
        self.assertEqual(handling.parse(text)[1]["conclusion"], "正式结论")


class TestVerifyRun(Base):
    def test_done_run_is_stored_and_readonly(self):
        (ok, _), calls = self.verify((True, GOOD, "sid", 0.12))
        self.assertTrue(ok)
        run = handling.get("m1")
        self.assertEqual((run["status"], run["outcome"], run["cost"], run["session_id"]), ("done", "answered", 0.12, "sid"))
        prompt, cwd, kw = calls[0]
        self.assertEqual(cwd, self.tmp.name)
        self.assertIn("30 关现在是多少步", prompt)
        self.assertIn("只读", prompt)
        self.assertNotIn("tools", kw)            # 沿用只读分析的放行清单，不单独放宽
        with open(handling.RUNS_FILE, encoding="utf-8") as f:
            self.assertEqual(json.load(f)["m1"]["outcome"], "answered")

    def test_failures_keep_reason(self):
        self.verify((False, "超时（15 分钟）", None, None))
        self.assertEqual((handling.get("m1")["status"], handling.get("m1")["error"]), ("error", "超时（15 分钟）"))
        self.verify((True, "查完了，但忘了给结论", "sid", 0.01), root="m2")
        run = handling.get("m2")
        self.assertEqual(run["status"], "error")
        self.assertIn("忘了给结论", run["raw"])

    def test_needs_repo_and_no_double_run(self):
        ok, msg = handling.start("m1", {"chat": "群"}, [], "P", "", "我")
        self.assertFalse(ok)
        self.assertIn("没有关联本地项目目录", msg)
        gate = threading.Event()
        with mock.patch.object(agent, "call_claude", lambda *a, **k: (gate.wait(5), (True, GOOD, None, None))[1]):
            self.assertTrue(handling.start("m1", {"chat": "群"}, [], "P", self.tmp.name, "我")[0])
            self.assertEqual(handling.start("m1", {"chat": "群"}, [], "P", self.tmp.name, "我"), (False, "正在查证中"))
            gate.set()
            for _ in range(200):                  # 等后台那次查完，免得它在测试收尾后才写结果
                if handling.get("m1")["status"] != "running":
                    break
                time.sleep(0.01)
            self.assertEqual(handling.get("m1")["status"], "done")

    def test_crash_does_not_leave_it_running(self):
        def boom(*a, **k):
            raise OSError("磁盘满了")

        with mock.patch.object(agent, "call_claude", boom), mock.patch.object(handling.threading, "Thread", SyncThread):
            handling.start("m1", {"chat": "群"}, [], "P", self.tmp.name, "我")
        self.assertEqual(handling.get("m1")["status"], "error")
        self.assertIn("磁盘满了", handling.get("m1")["error"])

    def test_old_runs_are_pruned(self):
        handling.runs.update({f"old{i}": {"status": "done", "ts": i} for i in range(handling.KEEP_RUNS + 5)})
        handling.runs["busy"] = {"status": "running", "ts": -1}
        handling.save()
        self.assertEqual(len(handling.runs), handling.KEEP_RUNS + 1)
        self.assertIn("busy", handling.runs)          # 还在查的不能被清掉
        self.assertNotIn("old0", handling.runs)
        self.assertIn(f"old{handling.KEEP_RUNS + 4}", handling.runs)

    def test_interrupted_run_marked_on_load(self):
        with open(handling.RUNS_FILE, "w", encoding="utf-8") as f:
            json.dump({"m1": {"status": "running"}, "m2": {"status": "done", "outcome": "answered"}}, f)
        handling.load()
        self.assertEqual(handling.runs["m1"]["status"], "error")
        self.assertEqual(handling.runs["m2"]["status"], "done")

    def test_conclusion_goes_to_dev_task(self):
        self.verify((True, GOOD.replace("answered", "needs_change"), None, None))
        block = handling.context_block(handling.get("m1"))
        self.assertIn("第 30 关的步数现在是 25", block)
        self.assertIn("Assets/Config/level.json:412", block)
        self.assertEqual(handling.context_block(None), "")
        self.assertEqual(handling.context_block({"status": "error"}), "")


class TestRefinePrompt(unittest.TestCase):
    def test_prompt_asks_for_handle(self):
        e = {"message_id": "m1", "chat": "项目群", "sender": "李四", "create_time": "2026-12-22 10:00:00", "content": "30 关现在多少步"}
        with mock.patch.object(refine, "hint_lines", lambda e: ""), mock.patch.object(refine, "alias_lines", lambda: ""):
            p = refine.build_prompt([e], {}, profile="画像")
        self.assertIn('"handle": "dev / verify / reply / promise', p)
        self.assertIn("verify＝对方在问一个事实", p)

    def test_my_handle_changes_become_corrections(self):
        evs = [{"message_id": "m1", "chat": "项目群", "sender": "李四", "content": "30 关现在多少步"},
               {"message_id": "m2", "chat": "项目群", "sender": "王五", "content": "周五能给包吗"}]
        with mock.patch.object(refine, "recent_events", lambda days=3: evs), \
                mock.patch.object(refine, "OVERRIDES", lambda: {"m2": True}), \
                mock.patch.object(refine, "HANDLE_OVERRIDES", lambda: {"m1": "verify", "m2": "乱写"}):
            out = refine.corrections()
        self.assertEqual(out, ["处理方式改为「查证后回复」：[项目群] 李四：30 关现在多少步", "认领为我的：[项目群] 王五：周五能给包吗"])


class TestServer(Base):
    def setUp(self):
        super().setUp()
        self.state = os.path.join(self.tmp.name, "state.json")
        self.req = {"message_id": "m1", "req_root": "m1", "chat": "项目群", "sender": "李四", "when": "2026-12-22 10:00:00",
                    "conversation_id": "c1", "project": "P", "clean_content": "30 关现在是多少步？", "show": True}
        for p in (mock.patch.object(server, "STATE", self.state),
                  mock.patch.dict(server.data, {"requirements": [self.req]}),
                  mock.patch.object(server, "collect_messages", lambda: None),
                  mock.patch.object(server.refine, "learn", lambda *a, **k: None),
                  mock.patch.object(server, "req_discussion", lambda items: ([], None)),
                  mock.patch.object(server, "me_name", lambda: "我"),
                  mock.patch.object(server, "repo_path_of", lambda project: self.tmp.name)):
            p.start()
            self.addCleanup(p.stop)

    def saved(self):
        return server.load_json(self.state, {}).get("handle_override") or {}

    def test_set_and_clear_handle(self):
        self.assertEqual(server.set_req_handle("m1", "promise"), (True, "已改为「记为承诺」"))
        self.assertEqual(self.saved(), {"m1": "promise"})
        self.assertFalse(server.set_req_handle("m1", "ship")[0])
        self.assertEqual(self.saved(), {"m1": "promise"})      # 不认识的取值不能把已有的冲掉
        self.assertEqual(server.set_req_handle("m1", ""), (True, "已改回 AI 的判断"))
        self.assertEqual(self.saved(), {})
        self.assertFalse(server.set_req_handle("", "dev")[0])

    def test_start_verify_uses_project_repo(self):
        seen = {}

        def fake(prompt, cwd, **kw):
            seen.update(prompt=prompt, cwd=cwd)
            return True, GOOD, None, 0.1

        with mock.patch.object(agent, "call_claude", fake), mock.patch.object(handling.threading, "Thread", SyncThread):
            ok, _ = server.start_verify(["m1"])
        self.assertTrue(ok)
        self.assertEqual(seen["cwd"], self.tmp.name)
        self.assertEqual(handling.get("m1")["outcome"], "answered")
        self.assertEqual(server.start_verify(["nope"]), (False, "找不到这条需求"))


class TestCollect(unittest.TestCase):
    """需求列表里的处理方式：跟着整条需求走，我改过的优先"""
    def collect(self, override=None):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        events, state = os.path.join(tmp.name, "events.jsonl"), os.path.join(tmp.name, "state.json")
        now = datetime.now()
        msg = lambda mid, text, ago: {"message_id": mid, "conversation_id": "c1", "chat": "项目群", "sender": "李四", "content": text,
                                      "mentioned": True, "kind": "at-me",
                                      "create_time": (now - timedelta(minutes=ago)).strftime("%Y-%m-%d %H:%M:%S")}
        with open(events, "w", encoding="utf-8") as f:
            f.writelines(json.dumps(e, ensure_ascii=False) + "\n" for e in (
                msg("m1", "30 关现在是多少步？", 30), msg("m2", "安卓和 iOS 都要看一下", 20), msg("m3", "顺便把按钮改成绿色", 10),
                dict(msg("m4", "上传了", 5), conversation_id="c2", chat="美术群")))
        with open(state, "w", encoding="utf-8") as f:
            json.dump({"handled": {}, "handle_override": override or {}}, f)
        verdicts = {"m1": {"is_req": True, "confidence": 0.95, "title": "确认关卡步数", "handle": "verify"},
                    "m2": {"is_req": True, "confidence": 0.95, "merge_into": "m1", "handle": "dev"},
                    "m3": {"is_req": True, "confidence": 0.95, "title": "按钮改色", "handle": "没见过的值"},
                    "m4": {"is_req": True, "confidence": 0.95, "title": "资源到了", "handle": "reply"}}
        with mock.patch.object(server, "EVENTS", events), mock.patch.object(server, "STATE", state), \
                mock.patch.object(server, "me_name", lambda: "我"), mock.patch.object(refine, "_me", ["我"]), \
                mock.patch.object(refine, "verdicts", verdicts):
            server.collect_messages()
            return {r["message_id"]: r for r in server.data["requirements"]}

    def test_auto_pick_skips_non_dev(self):
        got = self.collect({"m3": "reply"})
        self.assertFalse(autorun.needs_dev([got["m1"], got["m2"]]))     # 查证后回复：不自动开工
        self.assertFalse(autorun.needs_dev([got["m3"]]))
        self.assertTrue(autorun.needs_dev([{"message_id": "x"}]))       # 没给处理方式的照旧
        self.assertTrue(autorun.needs_dev([{"handle": "dev"}]))

    def test_resource_arrival_is_dev_unless_i_change_it(self):
        got = self.collect()
        self.assertTrue(got["m4"]["res"])
        self.assertEqual(got["m4"]["handle"], "dev")
        self.assertEqual(self.collect({"m4": "reply"})["m4"]["handle"], "reply")

    def test_follows_root_and_ignores_unknown(self):
        got = self.collect()
        self.assertEqual([(got[m]["handle"], got[m]["handle_set"]) for m in ("m1", "m2", "m3")],
                         [("verify", False), ("verify", False), ("", False)])

    def test_my_change_applies_to_whole_requirement(self):
        got = self.collect({"m1": "promise", "m3": "reply"})
        self.assertEqual([(got[m]["handle"], got[m]["handle_set"]) for m in ("m1", "m2", "m3")],
                         [("promise", True), ("promise", True), ("reply", True)])


class TestGatewayAndJira(Base):
    """网关机器人自己的播报不是需求；需求对应的 Jira 单解决后自动收进「已处理」"""
    def test_gateway_bot_messages_are_not_requirements(self):
        bot = {"message_id": "g1", "conversation_id": "gw", "chat": "助手群", "sender": "机器人", "kind": "all-group",
               "mentioned": True, "content": "@我 AB1-7 已修好并推送，请确认", "create_time": f"{datetime.now():%F %T}"}
        human = dict(bot, message_id="g2", sender="李四", content="@我 帮忙修一下登录报错")
        other = dict(bot, message_id="g3", conversation_id="c9")          # 别的群里同名的人不受影响
        events, state = os.path.join(self.tmp.name, "events.jsonl"), os.path.join(self.tmp.name, "state.json")
        with open(events, "w", encoding="utf-8") as f:
            f.writelines(json.dumps(e, ensure_ascii=False) + "\n" for e in (bot, human, other))
        verdicts = {m: {"is_req": True, "confidence": 0.95, "title": m, "handle": "dev"} for m in ("g1", "g2", "g3")}
        with mock.patch.object(server, "EVENTS", events), mock.patch.object(server, "STATE", state), \
                mock.patch.object(refine, "EVENTS", events), mock.patch.object(refine, "_me", ["我"]), \
                mock.patch.object(refine, "GATEWAY_BOT", lambda: ("gw", "机器人")), \
                mock.patch.object(server, "me_name", lambda: "我"), mock.patch.object(refine, "verdicts", verdicts):
            server.collect_messages()
            self.assertEqual({r["message_id"] for r in server.data["requirements"]}, {"g2", "g3"})   # 以前误判的也不再显示
            self.assertEqual({e["message_id"] for e in refine.candidates()[0]}, {"g2", "g3"})        # 也不再送去研判、弹横幅

    def settle(self, issue, reqs, tasks=None):
        done = []
        with mock.patch.dict(server.data, {"requirements": reqs}), \
                mock.patch.object(server, "collect_messages", lambda: None), \
                mock.patch.object(server, "mark_req_handled", done.extend), \
                mock.patch.dict(server.autorun.S, {"tasks": tasks or {}}), \
                mock.patch.object(server.autorun, "jira_call", lambda *a, **k: issue):
            server.settle_jira_reqs()
        return done

    def test_requirement_closes_when_its_issue_is_resolved(self):
        def r(mid, when, title="修复 AB1-7 登录报错", **kw):
            return {"message_id": mid, "req_root": "m1", "show": True, "handled": None, "handle": "dev",
                    "when": when, "ai": {"title": title}, **kw}

        rows = [r("m1", "2026-12-26 10:00:00"), r("m2", "2026-12-26 11:00:00")]
        def issue(at, status="已解决", to="Resolved"):
            return {"fields": {"status": {"name": status}}, "changelog": {"histories": [
                {"created": "2026-12-26T09:00:00.000+0800", "items": [{"field": "status", "toString": "In Progress"}]},
                {"created": at, "items": [{"field": "assignee", "toString": "x"}, {"field": "status", "toString": to}]}]}}

        local = lambda t: datetime.strptime(t, "%Y-%m-%d %H:%M:%S").astimezone().strftime("%Y-%m-%dT%H:%M:%S.000%z")
        ok = issue(local("2026-12-26 12:00:00"))
        self.assertEqual(sorted(self.settle(ok, rows)), ["m1", "m2"])
        self.assertEqual(self.settle(issue(local("2026-12-26 12:00:00"), "处理中", "In Progress"), rows), [])
        self.assertEqual(self.settle(issue(local("2026-12-26 10:30:00")), rows), [])      # 解决在最后一条消息之前
        late = rows + [r("m3", "2026-12-26 12:30:00")]                    # 解决之后又有人提：说明还有事
        self.assertEqual(self.settle(ok, late), [])
        self.assertEqual(self.settle(ok, [r("m1", "2026-12-26 10:00:00", "修 AB1-7 和 AB1-8")]), [])   # 不止一张单
        self.assertEqual(self.settle(ok, [r("m1", "2026-12-26 10:00:00", handle="verify")]), [])       # 等我回话的不收
        task = {"t": {"id": "t", "source": "req", "ref": "m1", "status": "review"}}
        self.assertEqual(self.settle(ok, rows, task), [])                 # 任务还没收尾


class TestFoldAsks(unittest.TestCase):
    """同一段讨论只问我一次：拿不准的消息并进已有需求、跟着我的否决走，或连成一组"""
    def r(self, mid, minute, kind, conv="c1", **kw):
        base = {"message_id": mid, "req_root": mid, "conversation_id": conv, "when": f"2026-12-25 10:{minute:02d}:00",
                "show": kind in ("req", "ask_req"), "ask": kind.startswith("ask"), "override": None, "handled": None}
        if kind == "no":
            base.update(override=False, show=False)
        return {**base, **kw}

    def fold(self, *rows):
        server.fold_asks(list(rows))
        return {x["message_id"]: x for x in rows}

    def test_uncertain_followups_join_existing_requirement(self):
        got = self.fold(self.r("a", 0, "req"), self.r("b", 4, "ask"), self.r("c", 20, "ask_req"), self.r("z", 5, "ask", conv="c2"))
        for m in ("b", "c"):
            self.assertEqual((got[m]["req_root"], got[m]["show"], got[m]["ask"]), ("a", True, False))
        self.assertTrue(got["z"]["ask"])                      # 别的会话不受影响
        self.assertEqual(got["a"]["req_root"], "a")

    def test_follows_my_rejection(self):
        got = self.fold(self.r("a", 0, "no"), self.r("b", 4, "ask_req"), self.r("c", 50, "ask"))
        self.assertEqual((got["b"]["show"], got["b"]["ask"], got["b"]["folded"]), (False, False, "no"))
        self.assertTrue(got["c"]["ask"])                      # 隔了 46 分钟，算新的讨论，照常问

    def test_chain_of_uncertain_asks_once(self):
        got = self.fold(self.r("a", 0, "ask"), self.r("b", 3, "ask_req"), self.r("c", 9, "ask"))
        self.assertEqual(got["a"]["ask_more"], 2)
        self.assertNotIn("ask_follow", got["a"])
        for m in ("b", "c"):
            self.assertEqual((got[m]["ask_follow"], got[m]["req_root"], got[m]["show"]), ("a", "a", False))

    def test_answer_settles_the_chain(self):
        asked = [self.r("a", 0, "ask"), self.r("b", 3, "ask")]
        got = self.fold(*asked, self.r("c", 6, "req"))         # 后面出现了确定的需求：前面拿不准的并进去
        self.assertEqual([(got[m]["req_root"], got[m]["ask"]) for m in ("a", "b")], [("c", False), ("c", False)])
        got = self.fold(self.r("a", 0, "ask", override=True, ask=False, show=True), self.r("b", 3, "ask"))   # 我认领了头一条
        self.assertEqual((got["b"]["req_root"], got["b"]["ask"], got["b"]["show"]), ("a", False, True))
        got = self.fold(self.r("a", 0, "ask"), self.r("b", 3, "no"))                                         # 我否决了后一条
        self.assertEqual((got["a"]["show"], got["a"]["ask"]), (False, False))

    def test_handled_requirement_does_not_swallow_new_messages(self):
        got = self.fold(self.r("a", 0, "req", handled="12-25 10:01"), self.r("b", 4, "ask"))
        self.assertEqual((got["b"]["req_root"], got["b"]["ask"]), ("b", True))

    def test_other_project_in_shared_chat_is_another_discussion(self):
        got = self.fold(self.r("a", 0, "req", project="P1"), self.r("b", 4, "ask", project="P2"), self.r("c", 6, "ask", project="P1"))
        self.assertEqual((got["b"]["req_root"], got["b"]["ask"]), ("b", True))
        self.assertEqual((got["c"]["req_root"], got["c"]["ask"]), ("a", False))     # 中间插了别的项目的消息，不打断这段讨论

    def test_confident_requirements_stay_separate(self):
        got = self.fold(self.r("a", 0, "req"), self.r("b", 2, "req"), self.r("c", 3, "no"))
        self.assertEqual([got[m]["req_root"] for m in ("a", "b", "c")], ["a", "b", "c"])


class TestPromptContext(unittest.TestCase):
    def test_context_shows_earlier_verdicts(self):
        e = {"message_id": "m3", "chat": "项目群", "sender": "李四", "create_time": "2026-12-25 10:06:00", "content": "那就这么定"}
        ctx = {"m3": [{"message_id": "m1", "create_time": "2026-12-25 10:00:00", "sender": "李四", "content": "按钮改成绿色"},
                      {"message_id": "m2", "create_time": "2026-12-25 10:03:00", "sender": "王五", "content": "我这边看下"},
                      {"message_id": "m0", "create_time": "2026-12-25 09:50:00", "sender": "王五", "content": "早"}]}
        verdicts = {"m1": {"is_req": True, "title": "按钮改色"}, "m2": {"is_req": False}, "m0": {"is_req": True, "fallback": True}}
        with mock.patch.object(refine, "hint_lines", lambda e: ""), mock.patch.object(refine, "alias_lines", lambda: ""), \
                mock.patch.object(refine, "verdicts", verdicts), mock.patch.object(refine, "OVERRIDES", lambda: {"m2": False}):
            p = refine.build_prompt([e], ctx, profile="画像")
        self.assertIn("按钮改成绿色〔已判为需求 id=m1：按钮改色〕", p)
        self.assertIn("我这边看下〔我已确认：不是我的〕", p)
        self.assertIn("王五：早\n", p)                         # 规则兜底的判定不算数，不标
        self.assertIn("沿用上文", p)


class TestMergeRepair(unittest.TestCase):
    """同一件事不要拆成几条需求：AI 抄错的 id 要纠正，同项目要认得出，需求已经进了本会话就不算跨群"""
    A, B, C = "msgAAAAAAAAAAAAAAAAAAAAA==", "msgBBBBBBBBBBBBBBBBBBBBB==", "msgCCCCCCCCCCCCCCCCCCCCC=="

    def ev(self, mid, conv, minute):
        return {"message_id": mid, "conversation_id": conv, "create_time": f"2026-12-25 15:{minute:02d}:00"}

    def patch(self, verdicts):
        for p in (mock.patch.object(refine, "verdicts", verdicts), mock.patch.object(refine, "PROJECT_OF", lambda *t: "")):
            p.start()
            self.addCleanup(p.stop)

    def test_resolve_mistyped_id(self):
        known = {self.A, self.B}
        self.assertEqual(refine.resolve_id(self.A[:-2], known), self.A)          # 丢了末尾的 ==
        self.assertEqual(refine.resolve_id(self.A[:20], known), self.A)          # 截短了
        self.assertEqual(refine.resolve_id(self.A, known), self.A)
        self.assertEqual(refine.resolve_id("msg", known), "msg")                 # 对得上不止一个：不猜
        self.assertEqual(refine.resolve_id("msgZZZ", known), "msgZZZ")
        self.assertEqual(refine.resolve_id("", known), "")

    def test_same_project_variants(self):
        self.patch({})
        self.assertTrue(refine.same_project("roommatch（ProjectASMR2）", "ProjectASMR2"))
        self.assertTrue(refine.same_project("projectasmr2", "ProjectASMR2"))
        self.assertFalse(refine.same_project("RoomMatch", "RoomMatch2"))
        self.assertFalse(refine.same_project("", "ProjectASMR2"))
        self.assertFalse(refine.same_project("MX5", "MX11"))

    def test_cross_chat_merge_needs_same_project_and_confidence(self):
        self.patch({self.A: {"is_req": True, "project": "ProjectASMR2", "merged": {"project": "roommatch（ProjectASMR2）"}}})
        by_id = {self.A: self.ev(self.A, "c1", 0)}
        e = self.ev(self.B, "c2", 5)
        keep = refine.guard_merge(e, {"merge_into": self.A, "confidence": 0.85, "project": "ProjectASMR2"}, by_id)
        self.assertEqual(keep["merge_into"], self.A)
        for v in ({"merge_into": self.A, "confidence": 0.7, "project": "ProjectASMR2"},
                  {"merge_into": self.A, "confidence": 0.9, "project": "MergeTM2"}):
            got = refine.guard_merge(e, v, by_id)
            self.assertEqual((got["merge_into"], got["merge_dropped"]), ("", self.A))

    def test_requirement_already_in_this_chat_is_not_cross_chat(self):
        self.patch({self.A: {"is_req": True, "project": "P"}, self.B: {"is_req": True, "merge_into": self.A, "project": "P"}})
        by_id = {self.A: self.ev(self.A, "c1", 0), self.B: self.ev(self.B, "c2", 5)}
        got = refine.guard_merge(self.ev(self.C, "c2", 9), {"merge_into": self.A, "confidence": 0.6, "project": "P"}, by_id)
        self.assertEqual(got["merge_into"], self.A)
        got = refine.guard_merge(self.ev(self.C, "c3", 9), {"merge_into": self.A, "confidence": 0.6, "project": "P"}, by_id)
        self.assertEqual(got["merge_into"], "")               # 别的会话仍然要守

    def test_reguard_heals_old_splits_without_loops(self):
        note = refine.MERGE_DROP_NOTE
        verdicts = {self.A: {"is_req": True, "project": "P", "merge_dropped": self.B[:-2], "why": "互相指" + note},
                    self.B: {"is_req": True, "project": "P", "merge_dropped": self.A[:-2], "why": "补充" + note},
                    self.C: {"is_req": True, "project": "P", "merge_dropped": "msgNOPE", "why": "找不到目标" + note}}
        self.patch(verdicts)
        by_id = {self.A: self.ev(self.A, "c1", 0), self.B: self.ev(self.B, "c1", 5), self.C: self.ev(self.C, "c1", 9)}
        self.assertEqual(refine.reguard(by_id), 1)
        self.assertEqual((verdicts[self.A]["merge_into"], verdicts[self.A]["why"]), (self.B, "互相指"))
        self.assertNotIn("merge_into", verdicts[self.B])      # 反过来再并就绕成一圈了
        self.assertEqual(verdicts[self.C]["merge_dropped"], "msgNOPE")
        self.assertEqual(refine.reguard(by_id), 0)


if __name__ == "__main__":
    unittest.main()
