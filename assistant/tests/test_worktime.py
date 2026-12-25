"""月度工作时间分配：待办识别、只统计配置项目、分析结果校验、提交与核对"""
import io
import json
import os
import sys
import tempfile
import unittest
import urllib.error
from datetime import datetime
from unittest import mock

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "dashboard")))

import server  # noqa: E402
import worktime  # noqa: E402

FID = "6b2dec9d43d0f49a46f2e4e6"
URL = f"https://dingtalk-h5-dev.dragonplus.com/common/finish_monthly_work_report?id={FID}"
APPS = [{"app_name": "Zen Bubble Merge", "nick_name": "BubbleWord3"}, {"app_name": "RoomMatch2", "nick_name": "RoomMatch2"},
        {"app_name": "FindTM2", "nick_name": "FindTM2"}, {"app_name": "HomeDream", "nick_name": ""}]
MINE = ["BubbleWord3", "RoomMatch2", "FindTM2", "NoSuchGame"]


def at(day, hour):
    return int(datetime(2026, 12, day, hour, 10).timestamp())


class Sync:
    """线程换成同步执行"""
    def __init__(self, target, args=(), daemon=None):
        self.run = lambda: target(*args)

    def start(self):
        self.run()


class Base(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.done = False
        self.dws = mock.Mock(side_effect=lambda a: {"detailUrl": {"pcUrl": URL}, "isDone": self.done,
                                                    "createdTime": datetime(2026, 12, 25, 12).timestamp() * 1000})
        hooks = {"dws_json": self.dws, "my_projects": lambda: MINE, "me_name": lambda: "我", "snapshot": lambda: {},
                 "jira_search": mock.Mock(return_value=([], 0)), "repos": lambda: [],
                 "project_of": lambda n: "RoomMatch2" if "roommatch2" in n.lower() else ""}
        self.ai, self.post = mock.Mock(), mock.Mock(return_value='{"code":0}')
        for p in (mock.patch.object(worktime, "STATE_FILE", os.path.join(tmp.name, "worktime.json")),
                  mock.patch.dict(worktime.S, {"tasks": {}, "forms": {}}),
                  mock.patch.dict(worktime.HOOKS, hooks, clear=True),
                  mock.patch.object(worktime, "VERIFY_GAP", 0),
                  mock.patch.object(worktime.threading, "Thread", Sync),
                  mock.patch.object(worktime.agent, "notify"),
                  mock.patch.object(worktime.agent, "call_claude", self.ai),
                  mock.patch.object(worktime, "fetch_form", return_value={"apps": APPS, "isTest": False}),
                  mock.patch.object(worktime, "_post", self.post),
                  mock.patch.object(worktime.workprofile, "local_repos", return_value=[]),
                  mock.patch.dict(worktime.weekly.cache, {"weeks": [], "at": "x"})):
            p.start()
            self.addCleanup(p.stop)

    def reply(self, *rows, note=""):
        self.ai.return_value = (True, json.dumps({"rows": [{"project": p, "ratio": n, "reason": "r"} for p, n in rows], "note": note}), "s", 0.1)

    def form(self, **kw):
        worktime.S["tasks"]["1"] = {"form": FID, "created": 0}
        f = {"id": FID, "start": "2026-12-01", "end": "2026-12-25", "status": "draft", "rows": [], "apps": APPS[:3], **kw}
        worktime.S["forms"][FID] = f
        return f


class TestAttach(Base):
    def test_duplicate_todos_share_one_analysis(self):
        self.reply(("RoomMatch2", 100))
        todos = [{"subject": "月度工作时间分配统计", "taskId": t} for t in ("1", "2")] + [{"subject": "考勤异常", "taskId": "3"}]
        worktime.attach(todos)
        self.assertEqual([t.get("worktime") for t in todos], [FID, FID, None])
        self.assertEqual(self.ai.call_count, 1)
        self.assertEqual(server.group_todos(todos)[0]["worktime"], [FID])
        f = worktime.S["forms"][FID]
        self.assertEqual((f["start"], f["status"]), ("2026-12-01", "draft"))
        worktime.attach(todos)                       # 之后每轮同步不再查详情、不再重复分析
        self.assertEqual((self.dws.call_count, self.ai.call_count), (2, 1))

    def test_only_company_form_link_is_accepted(self):
        self.assertEqual(worktime.form_id_of(URL), FID)
        for bad in (URL.replace("https", "http"), URL.replace("dragonplus.com", "dragonplus.com.evil.cn"),
                    URL.replace("finish_monthly", "other"), URL + "x", "", None):
            self.assertEqual(worktime.form_id_of(bad), "", bad)

    def test_month_range(self):
        self.assertEqual(worktime.month_range(datetime(2026, 12, 25), datetime(2026, 12, 26)), ("2026-12-01", "2026-12-26"))
        self.assertEqual(worktime.month_range(datetime(2026, 11, 24), datetime(2026, 12, 3)), ("2026-11-01", "2026-11-30"))


class TestAnalyze(Base):
    def test_day_shares_by_hour_not_by_commit_count(self):
        commits = [("A", at(1, 10), str(i)) for i in range(20)] + [("B", at(1, 15), "x"), ("B", at(2, 9), "y")]
        self.assertEqual(worktime.day_shares(commits), {"A": 0.5, "B": 1.5})

    def test_only_configured_projects(self):
        apps, missing = worktime.my_apps(APPS, MINE)
        self.assertEqual([a["app_name"] for a in apps], ["Zen Bubble Merge", "RoomMatch2", "FindTM2"])
        self.assertEqual(missing, ["NoSuchGame"])
        repos = worktime.project_repos(["/w/BubbleWord3", "/w/device-qa", "/w/SyncManager", "/w/HomeDream", "/w/RoomMatch2/Res"],
                                       worktime.app_index(apps), worktime.HOOKS["project_of"])
        self.assertEqual(repos, [("/w/BubbleWord3", "Zen Bubble Merge"), ("/w/RoomMatch2/Res", "RoomMatch2")])

    def test_draft_drops_other_projects_and_fills_100(self):
        f = self.form()
        self.reply(("BubbleWord3", 30), ("RoomMatch2", 30), ("HomeDream", 40), note="n")
        self.assertTrue(worktime.draft(FID)[0])
        self.assertEqual([(r["project"], r["ratio"]) for r in f["rows"]], [("Zen Bubble Merge", 50), ("RoomMatch2", 50)])
        self.assertEqual(worktime.payload()[FID]["rows"][0]["project"], "BubbleWord3")   # 摘要用代号
        self.assertIn("HomeDream", f["note"])
        self.assertIn("NoSuchGame", f["note"])
        self.assertNotIn("HomeDream", self.ai.call_args.args[0])
        self.post.assert_not_called()                # 分析完只等核对，绝不自动提交

    def test_failed_redraft_keeps_previous_rows(self):
        f = self.form(rows=[{"project": "RoomMatch2", "ratio": 100, "reason": ""}])
        self.ai.return_value = (False, "限流", None, None)
        worktime.draft(FID)
        self.assertEqual((f["status"], len(f["rows"])), ("draft", 1))
        self.assertIn("限流", f["error"])

    def test_to_100(self):
        rows = worktime.to_100([{"project": str(i), "ratio": 1} for i in range(3)])
        self.assertEqual([r["ratio"] for r in rows], [34, 33, 33])
        self.assertEqual(worktime.to_100([]), [])

    def test_prompt_fits_windows_command_line(self):
        commits = [(p, at(1 + i % 24, 9), "很长的提交标题" * 20) for i in range(600) for p in ("RoomMatch2", "FindTM2", "Zen Bubble Merge")]
        reports = [(str(i), {"content": "周" * 9000, "output": "产" * 900}) for i in range(5)]
        with mock.patch.object(worktime, "PROMPT_BUDGET", 27000):
            p = worktime.build_prompt("我", {"start": "a", "end": "b"}, APPS, worktime.evidence_of(commits), commits, reports,
                                      {"jira": ["x" * 80] * 60, "builds": {}, "reqs": []})
        self.assertLess(len(p), 32000)


class TestSubmit(Base):
    ROWS = [{"project": "RoomMatch2", "ratio": 60}, {"project": "FindTM2", "ratio": 40}]

    def test_payload_same_as_web_page_and_verified_by_todo(self):
        f = self.form()
        self.post.side_effect = lambda p: setattr(self, "done", True) or "{}"
        self.assertTrue(worktime.submit(FID, self.ROWS)[0])
        self.assertEqual(self.post.call_args.args[0], {"id": FID, "isTest": False, "projectsRatios": [
            {"project": "Zen Bubble Merge", "ratio": 0}, {"project": "RoomMatch2", "ratio": 60},
            {"project": "FindTM2", "ratio": 40}, {"project": "HomeDream", "ratio": 0}]})
        self.assertEqual((f["status"], f["verified"]), ("submitted", True))
        self.assertFalse(worktime.submit(FID, self.ROWS)[0])

    def test_rejects_bad_rows(self):
        self.form()
        for rows in ([{"project": "RoomMatch2", "ratio": 99}], [{"project": "HomeDream", "ratio": 100}], [],
                     [{"project": "RoomMatch2", "ratio": 50.5}, {"project": "FindTM2", "ratio": 49.5}]):
            self.assertFalse(worktime.submit(FID, rows)[0], rows)
        self.post.assert_not_called()

    def test_already_done_todo_is_not_submitted_again(self):
        f = self.form()
        self.done = True
        worktime.submit(FID, self.ROWS)
        self.post.assert_not_called()
        self.assertEqual(f["status"], "submitted")

    def test_definite_failure_can_retry(self):
        f = self.form()
        self.post.side_effect = worktime.NotSent("HTTP 400")
        worktime.submit(FID, self.ROWS)
        self.assertEqual(f["status"], "draft")
        self.assertIn("没有提交", f["error"])

    def test_uncertain_result_blocks_blind_resubmit(self):
        for effect in (TimeoutError("timed out"), None):       # 超时；或返回了但待办没完成
            f = self.form()
            self.post.side_effect = effect
            worktime.submit(FID, self.ROWS)
            self.assertEqual(f["status"], "unknown")
            n = self.post.call_count
            self.assertFalse(worktime.submit(FID, self.ROWS)[0])
            self.assertEqual(self.post.call_count, n)
            worktime.submit(FID, self.ROWS, force=True)
            self.assertEqual(self.post.call_count, n + 1)

    def test_restart_while_submitting_is_uncertain(self):
        self.form(status="submitting")
        worktime.save()
        worktime.load()
        self.assertEqual(worktime.S["forms"][FID]["status"], "unknown")


class TestHttp(unittest.TestCase):
    def call(self, **kw):
        with mock.patch.object(worktime.urllib.request, "urlopen", **kw):
            return worktime._post({})

    def test_response_handling(self):
        ok = lambda b: {"return_value": mock.MagicMock(__enter__=lambda s: io.BytesIO(b))}
        self.assertEqual(self.call(**ok(b'{"code":0}')), '{"code":0}')
        for kw in (ok(b'{"error":"x"}'), {"side_effect": urllib.error.HTTPError("u", 400, "", {}, None)}):
            with self.assertRaises(worktime.NotSent):
                self.call(**kw)
        with self.assertRaises(urllib.error.HTTPError):        # 5xx 可能已写入，算结果不明
            self.call(side_effect=urllib.error.HTTPError("u", 502, "", {}, None))

    def test_fetch_form(self):
        page = lambda fid: ('<script id="__NEXT_DATA__" type="application/json">' + json.dumps(
            {"props": {"pageProps": {"apps": [{"app_name": "A"}], "id": fid, "isTest": False}}}) + "</script>").encode()
        for body, ok in ((page(FID), True), (page("x"), False), (b"<html>", False)):
            with mock.patch.object(worktime.urllib.request, "urlopen", return_value=mock.MagicMock(__enter__=lambda s, b=body: io.BytesIO(b))):
                if ok:
                    self.assertEqual(worktime.fetch_form(FID)["apps"], [{"app_name": "A", "nick_name": ""}])
                else:
                    with self.assertRaises(worktime.NotSent):
                        worktime.fetch_form(FID)


if __name__ == "__main__":
    unittest.main()
