"""自主任务授权：全局一套、审批人只有本人、一次「通过」、回群单独确认，每次授权都留记录"""
import os
import sys
import tempfile
import unittest
from unittest import mock

os.environ.setdefault("CSM_ASSISTANT_DATA", tempfile.mkdtemp())
sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "dashboard")))
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import authz  # noqa: E402
import autorun  # noqa: E402
import cardapprove  # noqa: E402
import server  # noqa: E402
from test_autorun_review_gate import ReviewGateBase  # noqa: E402

L2 = {k: "L2" for k in autorun.ACTIONS}


def settings(**kw):
    st = {**autorun.DEFAULT_SETTINGS, "levels": dict(L2), "start_confirm": dict(autorun.DEFAULT_SETTINGS["start_confirm"])}
    st.update(kw)
    return st


class TestLevels(unittest.TestCase):
    def test_reply_can_never_be_automatic(self):
        self.assertEqual(authz.normalize_levels({"reply": "L1"})["reply"], "L2")
        self.assertEqual(authz.normalize_levels({"reply": "L3"})["reply"], "L3")

    def test_unknown_or_missing_level_means_ask_me(self):
        lv = authz.normalize_levels({"merge": "whatever", "push": None})
        self.assertEqual((lv["merge"], lv["push"], lv["jira"]), ("L2", "L2", "L2"))

    def test_update_settings_refuses_automatic_reply(self):
        with mock.patch.dict(autorun.S["settings"], {"levels": dict(L2)}), mock.patch.object(autorun, "save"):
            autorun.update_settings({"levels": {"reply": "L1", "jira": "L1"}})
            self.assertEqual(autorun.S["settings"]["levels"]["reply"], "L2")
            self.assertEqual(autorun.S["settings"]["levels"]["jira"], "L1")

    def test_old_saved_automatic_reply_is_downgraded_on_load(self):
        old = autorun.S
        path = os.path.join(tempfile.mkdtemp(), "a.json")
        with open(path, "w", encoding="utf-8") as f:
            f.write('{"settings": {"levels": {"reply": "L1", "merge": "L1"}}, "tasks": {}}')
        try:
            with mock.patch.object(autorun, "STATE_FILE", path):
                autorun.load()
            self.assertEqual(autorun.S["settings"]["levels"]["reply"], "L2")
            self.assertEqual(autorun.S["settings"]["levels"]["merge"], "L1")
        finally:
            autorun.S = old


class TestPlan(ReviewGateBase):
    def levels(self, **kw):
        autorun.S["settings"]["levels"] = {**L2, **kw}

    def test_pass_covers_everything_but_reply(self):
        self.levels()
        p = autorun.approval_plan(self.t)
        self.assertEqual(p["approve"], ["merge", "push"])
        self.assertTrue(p["reply"])
        self.assertEqual(p["off"], {})

    def test_action_behind_a_forbidden_one_is_not_offered(self):
        self.levels(push="L3")
        p = autorun.approval_plan(self.t)
        self.assertEqual(p["approve"], ["merge"])
        self.assertFalse(p["reply"])
        self.assertIn("推送", p["off"]["reply"])

    def test_card_pass_does_not_fail_when_push_is_forbidden(self):
        self.t.update(source="jira", ref="A-1")
        self.levels(push="L3")
        self.assertEqual(cardapprove.default_actions(self.t), ["merge"])
        ok, msg = autorun.apply(self.tid, {a: True for a in cardapprove.default_actions(self.t)}, via="card")
        self.assertTrue(ok, msg)
        self.assertEqual(self.t["status"], "done")

    def test_already_done_actions_are_not_offered_again(self):
        self.levels()
        self.t["applied"] = {"merge": "x", "push": "x"}
        p = autorun.approval_plan(self.t)
        self.assertEqual((p["approve"], p["reply"]), ([], True))

    def test_snapshot_gives_page_the_same_plan_as_the_card(self):
        self.levels(push="L3")
        t = next(x for x in autorun.payload()["tasks"] if x["id"] == self.tid)
        card = [a for a in autorun.ACTIONS if a in t["plan"]["approve"] or (a == "reply" and t["plan"]["reply"])]
        self.assertEqual(card, cardapprove.default_actions(self.t))

    def test_automatic_run_only_does_what_was_pre_authorized(self):
        self.levels(merge="L1")
        autorun.apply(self.tid, {"merge": True, "push": True, "reply": True}, auto=True)
        self.assertEqual(set(self.t["applied"]), {"merge"})
        self.assertEqual(self.replied, [])

    def test_empty_reply_is_refused_before_anything_is_merged(self):
        self.levels()
        self.t["final"]["reply_draft"] = ""
        ok, msg = autorun.apply(self.tid, {"merge": True, "push": True, "reply": True}, reply_text="  ")
        self.assertFalse(ok)
        self.assertIn("回群内容", msg)
        self.assertEqual(self.merged, [])
        self.assertEqual(self.t["status"], "review")


class TestRecords(ReviewGateBase):
    def setUp(self):
        super().setUp()
        p = mock.patch.dict(autorun.S, {"auth_log": []})
        p.start()
        self.addCleanup(p.stop)
        p = mock.patch.dict(autorun.HOOKS, {"me_name": lambda: "小王"})
        p.start()
        self.addCleanup(p.stop)
        autorun.S["settings"]["levels"] = dict(L2)

    def last(self):
        return autorun.S["auth_log"][-1]

    def test_card_approval_records_who_where_and_what(self):
        autorun.apply(self.tid, {"merge": True, "push": True}, via="card")
        r = self.last()
        self.assertEqual((r["by"], r["via"], r["gate"], r["task"]), ("小王", "card", "accept", self.tid))
        self.assertIn("推送", r["what"])

    def test_reply_is_its_own_record(self):
        autorun.apply(self.tid, {"merge": True, "push": True, "reply": True}, via="panel")
        self.assertEqual([r["gate"] for r in autorun.S["auth_log"]], ["accept", "reply"])

    def test_automatic_run_is_not_recorded_as_my_click(self):
        autorun.S["settings"]["levels"]["merge"] = "L1"
        autorun.apply(self.tid, {"merge": True}, auto=True)
        self.assertEqual(self.last()["via"], "auto")

    def test_refused_approval_leaves_no_record(self):
        self.t["status"] = "done"
        autorun.apply(self.tid, {"merge": True}, via="card")
        self.assertEqual(autorun.S["auth_log"], [])

    def test_start_confirmation_is_recorded(self):
        self.t["status"] = "awaiting"
        autorun.confirm_start(self.tid, True, via="card")
        self.assertEqual((self.last()["gate"], self.last()["via"]), ("start", "card"))

    def test_settings_change_records_old_and_new(self):
        with mock.patch.dict(autorun.S["settings"], {"projects": []}):
            autorun.update_settings({"levels": {"jira": "L1"}, "projects": ["P"]})
            what = self.last()["what"]
        self.assertEqual(self.last()["gate"], "settings")
        self.assertIn("我确认后执行 → 自动执行", what)
        self.assertIn("P", what)

    def test_saving_without_change_adds_no_record(self):
        autorun.update_settings({"levels": dict(L2), "daily_budget": 30})
        self.assertEqual(autorun.S["auth_log"], [])


class TestStartGate(unittest.TestCase):
    def enqueue(self, auto, confirm=True, **kw):
        t = {"id": "q", "source": "req", "title": "x", "auto": auto, "meta": {}, **kw}
        with mock.patch.dict(autorun.S["settings"], {"start_confirm": {"req": confirm}}), \
             mock.patch.dict(autorun.S, {"auth_log": []}), \
             mock.patch.object(autorun.threading, "Thread"):
            autorun.enqueue(t)
            return t["status"], list(autorun.S["auth_log"])

    def test_manual_dispatch_is_the_authorization(self):
        st, log = self.enqueue(auto=False)
        self.assertEqual((st, log[0]["gate"], log[0]["via"]), ("queued", "start", "panel"))

    def test_pre_authorized_category_starts_and_says_so(self):
        st, log = self.enqueue(auto=True, confirm=False)
        self.assertEqual((st, log[0]["via"]), ("queued", "auto"))

    def test_waiting_for_me_is_not_yet_an_authorization(self):
        self.assertEqual(self.enqueue(auto=True), ("awaiting", []))

    def test_dispatching_a_waiting_request_by_hand_does_not_ask_twice(self):
        made = {}

        def create(*a, **kw):
            made.update(kw)
            return True, "ok", "t1"
        spec = {"title": "t", "project": "P", "repo": "/r", "context": "", "meta": {}}
        with mock.patch.dict(autorun.HOOKS, {"req_assigned": lambda i: True, "build_req_ctx": lambda k, i: dict(spec),
                                             "snapshot": lambda: {"requirements": [{"message_id": "k"}]}}), \
             mock.patch.object(autorun, "create_task", side_effect=create), mock.patch.object(autorun, "save"):
            autorun.waiting_go("k")
        self.assertTrue(made.get("confirmed"))


class TestDescribe(unittest.TestCase):
    """设置页显示「实际效果」：几个开关叠加后到底会怎样"""

    def view(self, repos=(), **kw):
        return authz.describe(settings(**kw), owner="小王", repos=list(repos))

    def act(self, v, a):
        return next(x for x in v["actions"] if x["key"] == a)

    def cat(self, v, c):
        return next(x for x in v["cats"] if x["key"] == c)

    def test_owner_and_scope(self):
        v = self.view()
        self.assertEqual(v["owner"], "小王")

    def test_category_without_projects_is_shown_as_not_working(self):
        c = self.cat(self.view(auto_req=True, projects=[]), "req")
        self.assertFalse(c["active"])
        self.assertIn("没有授权项目", c["effect"])

    def test_category_modes(self):
        v = self.view(auto_req=True, auto_jira=True, auto_build=False, projects=["P"],
                      start_confirm={"req": True, "jira": False, "build": True, "res": True, "reopen": True})
        self.assertEqual([self.cat(v, c)["mode"] for c in ("req", "jira", "build")], ["confirm", "auto", "off"])
        self.assertTrue(self.cat(v, "jira")["active"])

    def test_auto_jira_behind_manual_merge_follows_my_pass(self):
        a = self.act(self.view(levels={**L2, "jira": "L1"}), "jira")
        self.assertIn("通过", a["effect"])
        self.assertNotIn("不经你确认", a["effect"])

    def test_auto_chain_is_flagged(self):
        a = self.act(self.view(levels={**L2, "merge": "L1", "push": "L1"}), "push")
        self.assertIn("不经你确认", a["effect"])
        self.assertTrue(a["risk"])

    def test_auto_push_warns_about_tasks_that_skip_merge(self):
        a = self.act(self.view(levels={**L2, "push": "L1"}), "push")
        self.assertIn("构建修复", a["effect"])
        self.assertTrue(a["risk"])

    def test_forbidden_merge_blocks_the_rest(self):
        a = self.act(self.view(levels={**L2, "merge": "L3"}), "jira")
        self.assertIn("禁止", a["effect"])

    def test_repo_restriction_is_listed_under_merge(self):
        v = self.view(repos=[{"project": "P", "label": "art", "allow_auto_merge": False}], levels={**L2, "merge": "L1"})
        self.assertIn("P", self.act(v, "merge")["effect"])

    def test_reply_offers_no_automatic_option(self):
        self.assertEqual(self.act(self.view(), "reply")["choices"], ["L2", "L3"])


class TestApi(unittest.TestCase):
    def test_preview_does_not_save(self):
        before = autorun.json.dumps(autorun.S["settings"], sort_keys=True)
        with mock.patch.object(autorun, "save") as save:
            ok, res = server.auto_api("authz_preview", {"patch": {"levels": {"merge": "L1"}, "projects": ["P"]}})
        self.assertTrue(ok)
        self.assertEqual(next(a for a in res["authz"]["actions"] if a["key"] == "merge")["level"], "L1")
        self.assertEqual(autorun.json.dumps(autorun.S["settings"], sort_keys=True), before)
        save.assert_not_called()

    def test_panel_apply_is_recorded_as_panel(self):
        with mock.patch.object(autorun, "apply", return_value=(True, "ok")) as ap:
            server.auto_api("apply", {"id": "x", "actions": {"merge": True}, "via": "card"})
        self.assertEqual(ap.call_args.kwargs.get("via"), "panel")


if __name__ == "__main__":
    unittest.main()
