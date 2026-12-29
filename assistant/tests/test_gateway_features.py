"""网关进阶功能：审批、重启续接、需求闭环、多项目拆分、排队、统计、长回复、定时任务、终端接手、回传文件。"""
import json
import re
import os
import sys
import tempfile
import threading
import time
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(HERE))
sys.path.insert(0, HERE)

from gateway import GatewayService, approval, decision  # noqa: E402
from gateway import features as gf  # noqa: E402
from gateway.executor import ExecutionResult  # noqa: E402
from gateway.transport import GatewayMessage  # noqa: E402
from test_gateway import FakeInbound, FakeOutbound, _make_projects, _MultiLiveExecutor  # noqa: E402


def _wait(pred, timeout=4.0):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if pred():
            return True
        time.sleep(0.02)
    return False


def _msg(mid, text, quoted_text=""):
    return GatewayMessage(mid, "cid_gw", "owner_1", "主人", text, 100.0, quoted_text=quoted_text)


class _Base(unittest.TestCase):
    def make(self, tmp, ai=None, cfg=None, projects=None):
        src, paths = projects or _make_projects(tmp)
        ex = _MultiLiveExecutor()
        ob = FakeOutbound()
        svc = GatewayService(
            os.path.join(tmp, "gw"),
            inbound=FakeInbound([]),
            outbound=ob,
            executor=ex,
            owner_loader=lambda _b: {"user_id": "owner_1", "user_name": "主人"},
            route_ai_call=ai,
        )
        base = {
            "group_id": "cid_gw",
            "sender_mode": "webhook",
            "project_sources": [src],
            "scan_sibling_repos": False,
            "default_cwd": tmp,
            "route_media_hold_sec": 0,
        }
        base.update(cfg or {})
        svc.update_config(base)
        return svc, ex, ob, paths

    @staticmethod
    def texts(ob):
        return [o["markdown"] for o in ob.sent]


class ApprovalTests(_Base):
    def test_classify(self):
        # 日常 Git 操作默认不审，只审危险的
        self.assertEqual(approval.classify("Bash", {"command": "git push origin main"}), "")
        self.assertEqual(approval.classify("Bash", {"command": "git push -u origin feat/x --follow-tags"}), "")
        self.assertTrue(approval.classify("Bash", {"command": "git push -f origin main"}))
        self.assertTrue(approval.classify("Bash", {"command": "git push --force-with-lease"}))
        self.assertTrue(approval.classify("Bash", {"command": "git push origin --delete feat/x"}))
        self.assertTrue(approval.classify("Bash", {"command": "git reset --hard HEAD~1"}))
        self.assertEqual(approval.classify("mcp__jira__jira_transition_issue", {}), "")
        self.assertTrue(approval.classify("Bash", {"command": "gh release create v1.2"}))
        self.assertTrue(approval.classify("mcp__gm-prod__apply_send_mail", {}))
        self.assertTrue(approval.classify("mcp__jenkins__jenkins_trigger_build", {}))
        self.assertEqual(approval.classify("Bash", {"command": "git status && git diff"}), "")
        self.assertEqual(approval.classify("mcp__gm-prod__get_player_info", {}), "")
        self.assertEqual(approval.classify("Read", {"file_path": "/x"}), "")
        self.assertTrue(approval.classify("Bash", {"command": "make deploy-prod"}, ["deploy-prod"]))

    def test_hook_allow_deny_and_timeout(self):
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as d:
            payload = json.dumps({"tool_name": "Bash", "tool_input": {"command": "git push --force"}, "cwd": d})
            # 普通命令：不输出
            import io
            import contextlib

            buf = io.StringIO()
            with contextlib.redirect_stdout(buf):
                approval.run_hook(d, 30, json.dumps({"tool_name": "Bash", "tool_input": {"command": "ls"}}))
            self.assertEqual(buf.getvalue(), "")

            def decider(allow):
                for _ in range(100):
                    reqs = approval.list_requests(d)
                    if reqs:
                        approval.decide(d, reqs[0]["id"], allow)
                        return
                    time.sleep(0.02)

            for allow, want in ((True, "allow"), (False, "deny")):
                th = threading.Thread(target=decider, args=(allow,))
                th.start()
                buf = io.StringIO()
                with contextlib.redirect_stdout(buf):
                    approval.run_hook(d, 30, payload, poll=0.02)
                th.join()
                out = json.loads(buf.getvalue())["hookSpecificOutput"]
                self.assertEqual(out["permissionDecision"], want)
                self.assertEqual(approval.list_requests(d), [])  # 请求文件已清理
            buf = io.StringIO()
            with contextlib.redirect_stdout(buf):
                approval.run_hook(d, 0, payload, poll=0.02)  # 超时分支：最短等 1 秒后拒绝
            self.assertIn("deny", buf.getvalue())

    def test_modes_and_overrides(self):
        self.assertEqual(approval.effective_enabled("off", {"git_push": True}), [])
        crit = approval.effective_enabled("critical")
        self.assertIn("git_force_push", crit)
        self.assertNotIn("git_reset_hard", crit)
        high = approval.effective_enabled("high", {"git_push": True, "jenkins_write": False})
        self.assertIn("git_reset_hard", high)
        self.assertIn("git_push", high)
        self.assertNotIn("jenkins_write", high)
        self.assertTrue(approval.classify("Bash", {"command": "git push"}, enabled=high))
        self.assertEqual(approval.classify("mcp__jenkins__jenkins_trigger_build", {}, enabled=high), "")
        # 关掉「强制推送」但打开「普通推送」时，强推仍按普通推送审
        self.assertTrue(approval.classify("Bash", {"command": "git push -f"}, enabled=["git_push"]))
        ids = [r["id"] for r in approval.catalog()["rules"]]
        self.assertEqual(len(ids), len(set(ids)))

    def test_config_rules_reach_hook(self):
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            svc, ex, ob, paths = self.make(tmp)
            pub = svc.update_config({"approval_mode": "critical", "approval_rules": {"git_push": True}})
            self.assertIn("approval_catalog", pub)
            self.assertIn("git_push", pub["approval_effective"])
            rules = json.load(open(os.path.join(svc.approval_dir(), "rules.json"), encoding="utf-8"))
            self.assertEqual(rules["mode"], "critical")
            self.assertIn("git_push", rules["enabled"])
            self.assertNotIn("git_reset_hard", rules["enabled"])
            svc.update_config({"approval_mode": "off"})
            self.assertTrue(os.path.exists(os.path.join(svc.approval_dir(), "disabled")))
            self.assertFalse(svc.get_config()["approval_enabled"])

    def test_approval_from_subdir_joins_project_session(self):
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            svc, ex, ob, paths = self.make(tmp)
            sub = os.path.join(paths["MergeX11"], "Assets", "Scripts")
            os.makedirs(sub, exist_ok=True)
            d = svc.approval_dir()
            os.makedirs(d, exist_ok=True)
            approval._atomic_write(approval.req_path(d, "ap-00000b"), {"id": "ap-00000b", "ts": time.time(), "tool": "Bash", "detail": "git push -f", "reason": "强推", "cwd": sub})
            svc._scan_approvals()
            # 历史上按子目录记下的消息也要归到项目里
            svc.store.append_message(role="assistant", source="claude", sender="Claude", title="t", text="旧消息", cwd=sub, project="MergeX11")
            items = [x for x in svc.sessions_overview() if "MergeX11" in str(x.get("name") or x.get("project") or x.get("cwd"))]
            self.assertEqual(len(items), 1, items)
            self.assertEqual(items[0]["cwd"], paths["MergeX11"])
            msgs = svc.store.list_messages(50, cwd=paths["MergeX11"], norm=svc.scope_cwd)
            self.assertTrue(any("需要你批准" in m["text"] for m in msgs))
            self.assertTrue(any("旧消息" in m["text"] for m in msgs))

    def test_settings_written_and_passed_to_session(self):
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            svc, ex, ob, paths = self.make(tmp)
            args = svc.approval_args(svc.get_config())
            self.assertEqual(args[0], "--settings")
            js = json.load(open(args[1], encoding="utf-8"))
            hook = js["hooks"]["PreToolUse"][0]
            self.assertIn("approval.py", hook["hooks"][0]["command"])
            self.assertGreater(hook["hooks"][0]["timeout"], 600)
            svc.update_config({"approval_enabled": False})
            self.assertEqual(svc.approval_args(svc.get_config()), [])
            self.assertTrue(os.path.exists(os.path.join(svc.approval_dir(), "disabled")))

    def test_dingtalk_approve_flow(self):
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            svc, ex, ob, paths = self.make(tmp)
            d = svc.approval_dir()
            os.makedirs(d, exist_ok=True)
            approval._atomic_write(approval.req_path(d, "ap-aaaaaa"), {"id": "ap-aaaaaa", "ts": time.time(), "tool": "Bash", "detail": "git push", "reason": "推送代码到远端", "cwd": paths["MergeX11"]})
            svc._scan_approvals()
            self.assertTrue(any("需要你批准" in t and "MergeX11" in t for t in self.texts(ob)))
            svc.handle_message(_msg("m1", "允许"), "允许")
            dec = json.load(open(approval.dec_path(d, "ap-aaaaaa"), encoding="utf-8"))
            self.assertTrue(dec["allow"])
            self.assertTrue(any("已批准" in t for t in self.texts(ob)))
            self.assertEqual(len(ex.sessions), 0)  # 审批回复不进分诊

    def test_multiple_pending_requires_choice(self):
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            svc, ex, ob, paths = self.make(tmp)
            d = svc.approval_dir()
            os.makedirs(d, exist_ok=True)
            for rid in ("ap-000001", "ap-000002"):
                approval._atomic_write(approval.req_path(d, rid), {"id": rid, "ts": time.time(), "tool": "Bash", "detail": "git push", "reason": "推送", "cwd": tmp})
            svc._scan_approvals()
            svc.handle_message(_msg("m1", "拒绝"), "拒绝")
            self.assertTrue(any("现在有 2 条待批" in t for t in self.texts(ob)))
            svc.handle_message(_msg("m2", "拒绝 ap-000002"), "拒绝 ap-000002")
            self.assertFalse(json.load(open(approval.dec_path(d, "ap-000002"), encoding="utf-8"))["allow"])
            svc.handle_message(_msg("m3", "全部允许"), "全部允许")
            self.assertTrue(json.load(open(approval.dec_path(d, "ap-000001"), encoding="utf-8"))["allow"])


    def test_approval_message_has_buttons(self):
        import urllib.parse as up
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            svc, ex, ob, paths = self.make(tmp)
            d = svc.approval_dir()
            os.makedirs(d, exist_ok=True)
            approval._atomic_write(approval.req_path(d, "ap-00000a"), {"id": "ap-00000a", "ts": time.time(), "tool": "Bash", "detail": "git push", "reason": "推送", "cwd": tmp})
            svc._scan_approvals()
            md = self.texts(ob)[-1]
            links = re.findall(r"dtmd://dingtalkclient/sendMessage\?content=([^)]+)", md)
            self.assertEqual([up.unquote(x) for x in links], ["允许 ap-00000a", "拒绝 ap-00000a"])
            local = [m for m in svc.store.list_messages(50) if "需要你批准" in m.get("text", "")]
            self.assertTrue(local and "dtmd://" not in local[-1]["text"])
            # 点按钮 = 用户发出按钮里的那句话
            svc.handle_message(_msg("b1", "允许 ap-00000a"), "允许 ap-00000a")
            self.assertTrue(json.load(open(approval.dec_path(d, "ap-00000a"), encoding="utf-8"))["allow"])


class DecisionTests(_Base):
    def ask(self, svc, **kw):
        return decision.create(svc.decision_dir(), "出 1.0.6 正式包吗", "已合 release", ["出整包", "先不出"], project="FoodFlow1", **kw)["id"]

    def test_push_once_with_buttons_and_click(self):
        import urllib.parse as up
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            svc, ex, ob, paths = self.make(tmp)
            did = self.ask(svc)
            svc._scan_decisions()
            svc._scan_decisions()
            asked = [x for x in self.texts(ob) if "需要你决定" in x]
            self.assertEqual(len(asked), 1)
            links = [up.unquote(x) for x in re.findall(r"dtmd://dingtalkclient/sendMessage\?content=([^)]+)", asked[0])]
            self.assertEqual(links, [f"选 {did} 出整包", f"选 {did} 先不出"])
            svc.handle_message(_msg("m1", links[1]), links[1])
            self.assertEqual(decision.load(svc.decision_dir(), did)["answer"]["option"], "先不出")
            svc.handle_message(_msg("m2", links[0]), links[0])  # 再点别的不改结果
            self.assertEqual(decision.load(svc.decision_dir(), did)["answer"]["option"], "先不出")
            self.assertIn("已经选了", self.texts(ob)[-1])
            self.assertEqual(len(ex.sessions), 0)  # 决策答复不进分诊

    def test_own_words_number_closed_and_unknown(self):
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            svc, ex, ob, paths = self.make(tmp)
            d = svc.decision_dir()
            a, b, c = self.ask(svc), self.ask(svc), self.ask(svc)
            svc.handle_message(_msg("m1", f"{a} 出整包，转包也开"), f"{a} 出整包，转包也开")
            self.assertEqual({k: decision.load(d, a)["answer"][k] for k in ("option", "text")}, {"option": "", "text": "出整包，转包也开"})
            svc.handle_message(_msg("m2", f"选 {b}"), f"选 {b}")
            self.assertTrue(decision.is_open(decision.load(d, b)))
            svc.handle_message(_msg("m3", f"{b} 2"), f"{b} 2")
            self.assertEqual(decision.load(d, b)["answer"]["option"], "先不出")
            decision.patch(d, c, closed="出整包")
            svc.handle_message(_msg("m4", f"选 {c} 先不出"), f"选 {c} 先不出")
            self.assertNotIn("answer", decision.load(d, c))
            svc.handle_message(_msg("m5", "选 jc-ffffff 出整包"), "选 jc-ffffff 出整包")
            self.assertIn("没有编号", self.texts(ob)[-1])
            self.assertEqual(len(ex.sessions), 0)

    def test_click_arrives_with_bot_mention(self):
        """钉钉实际发出来的是「@Claude 选 jc-… 出整包」（2026-12-29 漏认，网关另开了一个会话去出包）。"""
        for raw in ("@Claude 选 {} 出整包", "@Claude  {} 1", "选 {}：出整包。"):
            with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
                svc, ex, ob, paths = self.make(tmp)
                did = self.ask(svc)
                svc.handle_message(_msg("m1", raw.format(did)), raw.format(did))
                self.assertEqual(decision.load(svc.decision_dir(), did)["answer"]["option"], "出整包", raw)
                self.assertEqual(len(ex.sessions), 0)

    def test_buttons_work_through_the_real_inbox(self):
        """从收消息那一步走起：点按钮带来的「@Claude」要去掉，审批和决策都要认得（2026-12-28 审批点了允许却超时拒绝）。"""
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            svc, ex, ob, paths = self.make(tmp)
            did, d = self.ask(svc), svc.approval_dir()
            os.makedirs(d, exist_ok=True)
            approval._atomic_write(approval.req_path(d, "ap-00000a"), {"id": "ap-00000a", "ts": time.time(), "tool": "Bash", "detail": "git push -f", "reason": "强推", "cwd": tmp})
            svc._scan_approvals()
            svc._injected_inbound = FakeInbound([(True, [], ""), (True, [_msg("b1", "@Claude 允许 ap-00000a"), _msg("b2", f"@Claude 选 {did} 先不出")], "")])
            svc.poll_once()
            svc.store.mark_initialized(1.0, "", [])
            svc.poll_once()
            self.assertTrue(json.load(open(approval.dec_path(d, "ap-00000a"), encoding="utf-8"))["allow"])
            self.assertEqual(decision.load(svc.decision_dir(), did)["answer"]["option"], "先不出")
            self.assertEqual(len(ex.sessions), 0)

    def test_any_message_with_an_id_never_starts_a_task(self):
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            svc, ex, ob, paths = self.make(tmp)
            did = self.ask(svc)
            svc.handle_message(_msg("m1", f"那个 {did} 等明天再说"), f"那个 {did} 等明天再说")
            self.assertEqual(decision.load(svc.decision_dir(), did)["answer"]["text"], "那个 等明天再说")
            self.assertEqual(len(ex.sessions), 0)

    def test_closed_before_sent_is_not_pushed(self):
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            svc, ex, ob, paths = self.make(tmp)
            decision.patch(svc.decision_dir(), self.ask(svc), closed="先不出")
            svc._scan_decisions()
            self.assertFalse(any("需要你决定" in x for x in self.texts(ob)))


class ResumeAndQueueTests(_Base):
    def test_inflight_persisted_and_resumed(self):
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            svc, ex, ob, paths = self.make(tmp)
            svc.handle_message(_msg("m1", "x11 修一下引导"), "x11 修一下引导")
            self.assertTrue(_wait(lambda: len(ex.sessions) == 1))
            self.assertIn(paths["MergeX11"], svc.store.get_kv("inflight"))
            svc.stop()  # 正常退出：保留现场
            self.assertIn(paths["MergeX11"], svc.store.get_kv("inflight"))
            # 模拟重启后的新实例
            src = svc.get_config()["project_sources"][0]
            svc2, ex2, ob2, _ = self.make(tmp, projects=(src, paths))
            svc2._resume_inflight()
            self.assertTrue(_wait(lambda: len(ex2.by_cwd(paths["MergeX11"])) == 1 and ex2.by_cwd(paths["MergeX11"])[0].sent))
            sent = ex2.by_cwd(paths["MergeX11"])[0].sent[0]
            self.assertIn("被中断", sent)
            self.assertIn("修一下引导", sent)
            self.assertTrue(any("已自动续接" in t for t in self.texts(ob2)))

    def test_done_clears_inflight(self):
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            svc, ex, ob, paths = self.make(tmp)
            svc.handle_message(_msg("m1", "x11 修一下引导"), "x11 修一下引导")
            self.assertTrue(_wait(lambda: len(ex.sessions) == 1))
            ex.sessions[0]._on_result(ExecutionResult(ok=True, text="修好了", session_id="s1"))
            self.assertEqual(svc.store.get_kv("inflight"), {})

    def test_job_list_previews_unfinished_session_work(self):
        """「智能任务」列表预览：处理中 / 等审批 / 排队 / 等后台任务都要列出来，做完就消失。"""
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            ai = lambda _p: '{"project": "MergeX11", "confidence": 0.9, "reason": "另一张单子", "kind": "new", "projects": []}'
            svc, ex, ob, paths = self.make(tmp, ai=ai)
            self.assertEqual(svc.job_list(), [])
            svc.handle_message(_msg("m1", "x11 修一下引导"), "x11 修一下引导")
            self.assertTrue(_wait(lambda: len(ex.sessions) == 1 and svc.job_list()))
            x11 = paths["MergeX11"]
            with svc._live_lock:
                svc._slots[x11].turn["notes"] = [{"at": "10:00", "text": "**先看**引导代码"}, {"at": "10:01", "text": "", "acts": {"cmd": 1}}]
            j = svc.job_list()[0]
            self.assertEqual((j["status"], j["project"], j["key"], j["stop_key"], j["note"]), ("running", "MergeX11", x11, x11, "先看引导代码"))
            self.assertIn("修一下引导", j["title"])
            svc.handle_message(_msg("m2", "再看下商店价格表"), "再看下商店价格表")
            self.assertTrue(_wait(lambda: [x["status"] for x in svc.job_list()] == ["running", "queued"]))
            self.assertIn("商店价格表", svc.job_list()[1]["title"])
            svc._approval_open["ap-1"] = {"id": "ap-1", "cwd": x11, "project": "MergeX11", "reason": "强制推送"}
            j = svc.job_list()[0]
            self.assertEqual(j["status"], "approval")
            self.assertIn("强制推送", j["note"])
            svc._approval_open.clear()
            svc._queues.clear()
            with svc._live_lock:
                svc._slots[x11].background = ["等构建"]
            ex.sessions[0]._on_result(ExecutionResult(ok=True, text="等构建结果", session_id="s1", waiting=True))
            j = svc.job_list()[0]
            self.assertEqual(j["status"], "background")
            self.assertIn("等构建", j["note"])
            ex.sessions[0]._on_result(ExecutionResult(ok=True, text="修好了", session_id="s1"))
            self.assertEqual(svc.job_list(), [])

    def test_job_history_and_detail(self):
        """做完的会话任务进历史：详情 id 前后不变，带原话、过程、结果；重启后还在；清空聊天记录时一起清。"""
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            svc, ex, ob, paths = self.make(tmp)
            svc.handle_message(_msg("m1", "x11 修一下引导"), "x11 修一下引导")
            self.assertTrue(_wait(lambda: len(ex.sessions) == 1 and svc.job_list()))
            x11 = paths["MergeX11"]
            jid = svc.job_list()[0]["id"]
            self.assertNotIn("prompt", svc.job_list()[0])  # 列表只给摘要，全文走详情接口
            svc._handle_live_progress("先看引导代码", x11)
            svc._handle_live_activity("Bash git status", x11)
            d = svc.job_detail(jid)
            self.assertTrue(d["live"])
            self.assertEqual((d["prompt"], d["notes"][0]["text"], d["notes"][0]["acts"]), ("x11 修一下引导", "先看引导代码", {"cmd": 1}))
            # 中途追加一句：两段结论都保留，仍是同一条任务
            svc.send_from_ui("还有按钮也改下", sync_to_group=False, target_cwd=x11)
            self.assertTrue(_wait(lambda: svc._slots[x11].in_flight == 2))
            ex.sessions[0]._on_result(ExecutionResult(ok=True, text="引导修好了", session_id="s1"))
            self.assertEqual(svc.job_history(), [])
            ex.sessions[0]._on_result(ExecutionResult(ok=True, text="按钮也改了", session_id="s1", cost_usd=0.2))
            self.assertEqual([(h["id"], h["status"], h["project"]) for h in svc.job_history()], [(jid, "done", "MergeX11")])
            d = svc.job_detail(jid)
            self.assertFalse(d["live"])
            self.assertIn("（追加）还有按钮也改下", d["prompt"])
            self.assertIn("引导修好了", d["result"])
            self.assertIn("按钮也改了", d["result"])
            self.assertEqual(d["notes"][0]["text"], "先看引导代码")
            # 中止的也留底
            svc.send_from_ui("再看下日志", sync_to_group=False, target_cwd=x11)
            self.assertTrue(_wait(lambda: svc.job_list()))
            svc.session_action("stop", x11)
            self.assertEqual(sorted(h["status"] for h in svc.job_history()), ["done", "stopped"])
            # 重启后还在；App 退出打断的不算结束（会自动续接）
            svc.send_from_ui("接着看", sync_to_group=False, target_cwd=x11)
            self.assertTrue(_wait(lambda: svc.job_list()))
            svc.stop()
            svc2, _ex, _ob, _p = self.make(tmp, projects=(os.path.join(tmp, "assistant-data"), paths))
            self.assertEqual(len(svc2.job_history()), 2)
            self.assertIsNone(svc2.job_detail("nope"))
            svc2.clear_job_history()
            self.assertEqual(svc2.job_history(), [])

    def test_new_request_queued_while_busy(self):
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            ai = lambda _p: '{"project": "MergeX11", "confidence": 0.9, "reason": "另一张单子", "kind": "new", "projects": []}'
            svc, ex, ob, paths = self.make(tmp, ai=ai)
            svc.handle_message(_msg("m1", "x11 修一下引导"), "x11 修一下引导")
            self.assertTrue(_wait(lambda: len(ex.sessions) == 1))
            svc.handle_message(_msg("m2", "再看下商店价格表"), "再看下商店价格表")
            self.assertTrue(_wait(lambda: any("已排队" in t for t in self.texts(ob))))
            self.assertEqual(len(ex.sessions[0].sent), 1)  # 没有注入
            self.assertEqual(svc.queue_overview(), {paths["MergeX11"]: 1})
            ex.sessions[0]._on_result(ExecutionResult(ok=True, text="引导修好了", session_id="s1"))
            self.assertTrue(_wait(lambda: len(ex.sessions[0].sent) == 2))
            self.assertIn("商店价格表", ex.sessions[0].sent[1])

    def test_jump_queue(self):
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            ai = lambda _p: '{"project": "MergeX11", "confidence": 0.9, "reason": "x", "kind": "new"}'
            svc, ex, ob, paths = self.make(tmp, ai=ai)
            svc.handle_message(_msg("m1", "x11 修一下引导"), "x11 修一下引导")
            self.assertTrue(_wait(lambda: len(ex.sessions) == 1))
            svc.handle_message(_msg("m2", "顺带看下价格表"), "顺带看下价格表")
            self.assertTrue(_wait(lambda: svc.queue_overview()))
            svc.handle_message(_msg("m3", "插队"), "插队")
            self.assertTrue(_wait(lambda: len(ex.sessions[0].sent) == 2))
            self.assertEqual(svc.queue_overview(), {})


class CloseLoopTests(_Base):
    def test_auto_reply_when_done(self):
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            svc, ex, ob, paths = self.make(tmp)
            calls = []
            svc.close_loop_cb = lambda mid, content: (calls.append((mid, content)) or (True, "delivered", "msg1"))
            svc.dispatch_demand("x11 引导第二步卡住了", "msg_src_1")
            self.assertTrue(_wait(lambda: len(ex.by_cwd(paths["MergeX11"])) == 1))
            sess = ex.by_cwd(paths["MergeX11"])[0]
            self.assertIn("网关会代你引用原消息", sess.sent[0])
            sess._on_result(ExecutionResult(ok=True, text='修好了\n```json\n{"status": "done", "reply": "已修复引导卡住，main 分支 abc123，请拉最新验证"}\n```', session_id="s1"))
            self.assertEqual(calls, [("msg_src_1", "已修复引导卡住，main 分支 abc123，请拉最新验证")])
            self.assertTrue(any("已引用原消息回复" in t for t in self.texts(ob)))

    def test_unclear_status_waits_for_confirm(self):
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            svc, ex, ob, paths = self.make(tmp)
            calls = []
            svc.close_loop_cb = lambda mid, content: (calls.append((mid, content)) or (True, "delivered", ""))
            svc.dispatch_demand("x11 引导第二步卡住了", "msg_src_2")
            self.assertTrue(_wait(lambda: len(ex.sessions) == 1))
            ex.sessions[0]._on_result(ExecutionResult(ok=True, text="看了一下，需要策划确认口径", session_id="s1"))
            self.assertEqual(calls, [])
            self.assertTrue(any("没有自动回复原群" in t for t in self.texts(ob)))
            svc.handle_message(_msg("m9", "发闭环 已确认是配置问题，明天随版本修"), "发闭环 已确认是配置问题，明天随版本修")
            self.assertEqual(calls, [("msg_src_2", "已确认是配置问题，明天随版本修")])


class FanoutTests(_Base):
    def test_split_and_summary(self):
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            svc, ex, ob, paths = self.make(tmp)
            svc.handle_message(_msg("m1", "x11 和 cooking3 都加上登录埋点"), "x11 和 cooking3 都加上登录埋点")
            self.assertTrue(_wait(lambda: len(ex.sessions) == 2))
            self.assertTrue(any("已拆成子任务并行" in t for t in self.texts(ob)))
            x11 = ex.by_cwd(paths["MergeX11"])[0]
            c3 = ex.by_cwd(paths["MergeCooking3"])[0]
            self.assertIn("只处理本项目", x11.sent[0])
            x11._on_result(ExecutionResult(ok=True, text="x11 埋点已加", session_id="a"))
            self.assertFalse(any("多项目任务全部结束" in t for t in self.texts(ob)))
            c3._on_result(ExecutionResult(ok=True, text="c3 埋点已加", session_id="b"))
            summary = [t for t in self.texts(ob) if "多项目任务全部结束" in t]
            self.assertEqual(len(summary), 1)
            self.assertIn("MergeX11", summary[0])
            self.assertIn("MergeCooking3", summary[0])

    def test_sync_to_targets_only(self):
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            svc, ex, ob, paths = self.make(tmp)
            t = "把 x11 的签到改动同步到 cooking3 和 foodflow"
            svc.handle_message(_msg("m1", t), t)
            self.assertTrue(_wait(lambda: len(ex.sessions) == 2))
            self.assertEqual({s.cwd for s in ex.sessions}, {paths["MergeCooking3"], paths["FoodFlow1"]})


class StatsDocScheduleTests(_Base):
    def test_stats(self):
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            svc, ex, ob, paths = self.make(tmp)
            svc.handle_message(_msg("m1", "x11 修闪退"), "x11 修闪退")
            self.assertTrue(_wait(lambda: len(ex.sessions) == 1))
            svc.handle_message(_msg("m2", "改派 cooking3"), "改派 cooking3")
            self.assertTrue(_wait(lambda: svc.route_stats()["sum"]["reassigned"] == 1))
            s = svc.route_stats()
            self.assertEqual(s["sum"]["total"], 1)
            self.assertEqual(s["reassign_rate"], 100.0)
            svc.handle_message(_msg("m3", "/stats"), "/stats")
            self.assertTrue(any("分诊统计" in t for t in self.texts(ob)))

    def test_long_reply_goes_to_doc(self):
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            svc, ex, ob, paths = self.make(tmp, cfg={"long_reply_chars": 500})
            made = []
            svc.doc_creator = lambda name, content: (made.append((name, content)) or "https://alidocs.example/doc1")
            svc.handle_message(_msg("m1", "x11 写个方案"), "x11 写个方案")
            self.assertTrue(_wait(lambda: len(ex.sessions) == 1))
            long_text = "结论：可以做。\n\n" + "细节。" * 400
            ex.sessions[0]._on_result(ExecutionResult(ok=True, text=long_text, session_id="s1"))
            self.assertEqual(len(made), 1)
            body = self.texts(ob)[-1]
            self.assertIn("https://alidocs.example/doc1", body)
            self.assertLess(len(body), 1500)
            local = [m for m in svc.store.list_messages(20) if m.get("role") == "assistant"][-1]["text"]
            self.assertGreater(len(local), 1000)  # 本地控制台保存完整内容

    def test_schedule_parse_and_fire(self):
        spec, body = gf.parse_schedule("每天 10 点 x11 看下昨晚 Jenkins 构建")
        self.assertEqual((spec["kind"], spec["h"], spec["m"]), ("daily", 10, 0))
        self.assertEqual(body, "x11 看下昨晚 Jenkins 构建")
        spec2, _ = gf.parse_schedule("每周五下午 3:30 发周报")
        self.assertEqual((spec2["kind"], spec2["wd"], spec2["h"], spec2["m"]), ("weekly", 4, 15, 30))
        self.assertIsNone(gf.parse_schedule("帮我看下每天的数据"))
        nxt = gf.next_run_ts({"kind": "daily", "h": 10, "m": 0}, time.mktime((2026, 12, 26, 11, 0, 0, 0, 0, -1)))
        self.assertEqual(time.localtime(nxt)[:5], (2026, 12, 27, 10, 0))
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            svc, ex, ob, paths = self.make(tmp)
            svc.handle_message(_msg("m1", "每天 10 点 x11 看下昨晚 Jenkins 构建"), "每天 10 点 x11 看下昨晚 Jenkins 构建")
            items = svc.store.get_kv("schedules")
            self.assertEqual(len(items), 1)
            self.assertEqual(len(ex.sessions), 0)  # 创建定时任务本身不派活
            items[0]["next_ts"] = time.time() - 1
            svc.store.set_kv("schedules", items)
            svc._run_due_schedules()
            self.assertTrue(_wait(lambda: len(ex.by_cwd(paths["MergeX11"])) == 1))
            self.assertGreater(svc.store.get_kv("schedules")[0]["next_ts"], time.time())

    def test_digest(self):
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            svc, ex, ob, paths = self.make(tmp)
            svc.store.append_message(role="user", source="dingtalk", sender="主人", text="x11 修闪退", msg_id="m1")
            svc.handle_message(_msg("m1", "x11 修闪退"), "x11 修闪退")
            self.assertTrue(_wait(lambda: len(ex.sessions) == 1))
            d = svc.build_digest()
            self.assertIn("MergeX11", d)
            self.assertIn("进行中", d)
            svc.handle_message(_msg("m2", "/digest on 9:30"), "/digest on 9:30")
            self.assertEqual(svc.store.get_kv("schedules")[0]["kind"], "digest")


class TerminalAndFileTests(_Base):
    def test_resume_command(self):
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            svc, ex, ob, paths = self.make(tmp)
            self.assertEqual(svc.resume_command(paths["MergeX11"])[0], "")
            svc.store.set_session("sess-123", paths["MergeX11"], "opus", project="MergeX11")
            cmd, _cwd = svc.resume_command(paths["MergeX11"])
            self.assertIn("--resume sess-123", cmd)
            svc.handle_message(_msg("m1", "/resume x11"), "/resume x11")
            self.assertTrue(any("--resume sess-123" in t for t in self.texts(ob)))
            ov = [x for x in svc.sessions_overview() if x["key"] == paths["MergeX11"]][0]
            self.assertTrue(ov["has_session"])

    def test_files_in_reply_are_sent(self):
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            svc, ex, ob, paths = self.make(tmp)
            img = os.path.join(tmp, "shot.png")
            open(img, "wb").write(b"png")
            sent = []
            svc.file_sender = lambda p, proj: (sent.append(p) or (True, ""))
            svc.handle_message(_msg("m1", "x11 截个图"), "x11 截个图")
            self.assertTrue(_wait(lambda: len(ex.sessions) == 1))
            self.assertIn("[发送文件]", ex.sessions[0].sent[0])  # 首条提示里告诉 Claude 怎么发文件
            ex.sessions[0]._on_result(ExecutionResult(ok=True, text=f"截好了\n[发送文件]({img})\n![x](/nope/missing.png)", session_id="s1"))
            self.assertEqual(sent, [img])
            body = self.texts(ob)[-1]
            self.assertIn("已发到群：`shot.png`", body)


class AckReactionTests(_Base):
    class _Inbound(FakeInbound):
        def __init__(self, batches, fail=0):
            super().__init__(batches)
            self.reactions = []
            self.fail = fail

        def add_reaction(self, message_id, emoji):
            self.reactions.append((message_id, emoji))
            return (False, "网络波动") if len(self.reactions) <= self.fail else (True, "")

    def _run(self, tmp, msgs, cfg=None, fail=0):
        svc, _ex, _ob, _paths = self.make(tmp, cfg=cfg)
        ib = self._Inbound([(True, [], ""), (True, msgs, ""), (True, msgs, "")], fail=fail)
        svc._injected_inbound = ib
        handled = []
        svc.handle_message = lambda m, t: handled.append(m.message_id)
        for _ in range(3):
            self.assertTrue(svc.poll_once()[0])
        return ib, handled

    @staticmethod
    def _m(mid, text, sender="owner_1"):
        return GatewayMessage(mid, "cid_gw", sender, "主人" if sender == "owner_1" else "路人", text, time.time() + 5)

    def test_ack_once_and_only_for_accepted(self):
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            ib, handled = self._run(tmp, [self._m("a1", "x11 修个 bug"), self._m("a2", "hi", "stranger")])
            self.assertTrue(_wait(lambda: ib.reactions))
            time.sleep(0.1)
            self.assertEqual(ib.reactions, [("a1", "OK")])
            self.assertEqual(handled, ["a1"])

    def test_ack_disabled(self):
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            ib, handled = self._run(tmp, [self._m("a1", "x11 修个 bug")], cfg={"ack_emoji": ""})
            time.sleep(0.1)
            self.assertEqual(ib.reactions, [])
            self.assertEqual(handled, ["a1"])

    def test_ack_retries_and_never_blocks_task(self):
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            ib, handled = self._run(tmp, [self._m("a1", "x11 修个 bug")], fail=1)
            self.assertEqual(handled, ["a1"])
            self.assertTrue(_wait(lambda: len(ib.reactions) == 2, timeout=5))


class AckOtherGroupTests(_Base):
    def _calls(self, tmp, cid, cfg=None):
        from unittest import mock
        svc, _ex, _ob, _paths = self.make(tmp, cfg=cfg)
        calls = []
        with mock.patch("gateway.service.DwsGroupPollInbound.add_reaction", autospec=True,
                        side_effect=lambda ib, mid, emoji: (calls.append((ib.group_id, mid, emoji)) or (True, ""))):
            svc.ack_other_group(cid, "m1")
            time.sleep(0.1)
        return calls

    def test_other_group(self):
        for cid, cfg, want in (("cid_other", None, [("cid_other", "m1", "OK")]), ("cid_gw", None, []),  # 网关群收到时已经贴过
                               ("cid_other", {"ack_other_groups": False}, []), ("cid_other", {"ack_emoji": ""}, [])):
            with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
                self.assertEqual(self._calls(tmp, cid, cfg), want)


class ChildEnvTests(unittest.TestCase):
    def test_host_markers_not_passed_to_claude(self):
        from unittest import mock
        from gateway import compat

        with mock.patch.dict(os.environ, {"CSM_AUTOSTART_CHILD": "1", "CSM_ASSISTANT_DATA": "/real", "CSM_ASSISTANT_PORT": "8787", "KEEP_ME": "1"}):
            env = compat.clean_child_env()
        self.assertNotIn("CSM_AUTOSTART_CHILD", env)
        self.assertNotIn("CSM_ASSISTANT_DATA", env)
        self.assertNotIn("CSM_ASSISTANT_PORT", env)
        self.assertEqual(env.get("KEEP_ME"), "1")


if __name__ == "__main__":
    unittest.main()
