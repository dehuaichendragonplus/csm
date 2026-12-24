"""任务队列：同一个项目依次处理，不同项目并行"""
import os
import sys
import time
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import test_inplace_mode as tim  # noqa: E402
from test_inplace_mode import autorun  # noqa: E402


class StopLoop(BaseException):
    pass


class TestProjectQueue(tim.Base):
    def q(self, tid, project, order, status="queued", source="build", repo=None):
        return self.task(tid, repo or os.path.join(self.root, project), project=project, source=source, status=status,
                         created_ts=1000 + order)

    def run_scheduler(self, rounds, budget=0):
        """空转调度循环 rounds 次，返回依次开工的任务"""
        started, naps = [], [0]

        def start(tid):
            started.append(tid)
            autorun.S["tasks"][tid]["status"] = "running"

        def sleep(sec):
            if sec == 4:
                naps[0] += 1
                if naps[0] > rounds:
                    raise StopLoop
        with mock.patch.object(autorun, "start_task", side_effect=start), \
                mock.patch.object(autorun.threading, "Thread", tim.SyncThread), \
                mock.patch.object(autorun.time, "sleep", side_effect=sleep), \
                mock.patch.dict(autorun.S["settings"], {"paused": False, "daily_budget": budget}):
            with self.assertRaises(StopLoop):
                autorun.scheduler_loop()
        return started

    def test_projects_run_in_parallel_and_each_project_in_order(self):
        a1, a2 = self.q("a1", "A", 1), self.q("a2", "A", 2)
        self.q("b1", "B", 3)
        self.q("c1", "C", 4)
        self.assertEqual(self.run_scheduler(6), ["a1", "b1", "c1"], "三个项目同时跑，A 的第二个要等")
        self.assertIn("测试任务 a1", a2["wait_reason"])
        a1["status"] = "review"
        self.assertEqual(self.run_scheduler(2), ["a2"], "上一个做完轮到下一个")
        self.assertFalse(a2.get("wait_reason"))

    def test_every_working_state_holds_the_project(self):
        a1, a2 = self.q("a1", "A", 1), self.q("a2", "A", 2)
        for st in ("running", "desktop", "applying"):
            a1["status"] = st
            self.assertIn(autorun.STATUS_CN[st], autorun.wait_reason(a2))
        a1["status"] = "done"
        self.assertEqual(autorun.wait_reason(a2), "")

    def test_same_repo_counts_as_same_project(self):
        repo = os.path.join(self.root, "shared")
        self.q("a1", "A", 1, status="running", repo=repo)
        self.assertTrue(autorun.wait_reason(self.q("b1", "别名", 2, repo=repo)))

    def test_queued_behind_sibling_shows_reason(self):
        self.q("a1", "A", 1)
        a2 = self.q("a2", "A", 2)
        self.assertEqual(autorun.pick_next()["id"], "a1")
        self.assertIn("依次处理", a2["wait_reason"])

    def test_over_budget_shows_reason_and_resumes_after_raise(self):
        done = self.q("a1", "A", 1, status="cancelled")
        done["costs"] = [[time.strftime("%Y-%m-%d"), 155.16]]
        b1 = self.q("b1", "B", 2)
        self.assertEqual(self.run_scheduler(2, budget=100), [], "预算用完不开新任务")
        self.assertIn("今日预算已用完（$155.16 / $100.00）", b1["wait_reason"])
        self.assertEqual(self.run_scheduler(2, budget=200), ["b1"], "调高预算后自动开工")
        self.assertFalse(b1.get("wait_reason"))


if __name__ == "__main__":
    unittest.main()
