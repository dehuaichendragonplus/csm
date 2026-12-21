"""合并自主任务分支时：文档两边都只是追加内容的冲突自动两边保留；改了同一段、撞编号、代码冲突则仍报错。"""
import os
import subprocess
import sys
import tempfile
import unittest

os.environ.setdefault("CSM_ASSISTANT_DATA", tempfile.mkdtemp())
sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "dashboard")))
import autorun  # noqa: E402

DOC = "docs/13-事实库.md"
BASE = "# 事实库\n\n| 编号 | 内容 |\n|---|---|\n| UI-128 | 旧条目 |\n\n## 变更记录\n\n| 日期 | 说明 |\n|---|---|\n| 2026-12-21 | 新增 UI-128 |\n"


def sh(cwd, *args):
    subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True)


class DocMergeTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.repo = self.tmp.name
        sh(self.repo, "init", "-q", "-b", "main")
        sh(self.repo, "config", "user.email", "t@t")
        sh(self.repo, "config", "user.name", "t")
        self.write(DOC, BASE)
        self.write("a.cs", "class A {}\n")
        sh(self.repo, "add", "-A")
        sh(self.repo, "commit", "-qm", "base")
        sh(self.repo, "branch", "task")

    def tearDown(self):
        self.tmp.cleanup()

    def write(self, rel, text):
        p = os.path.join(self.repo, rel)
        os.makedirs(os.path.dirname(p), exist_ok=True)
        with open(p, "w", encoding="utf-8") as f:
            f.write(text)

    def read(self, rel):
        with open(os.path.join(self.repo, rel), encoding="utf-8") as f:
            return f.read()

    def commit_on(self, branch, files):
        sh(self.repo, "checkout", "-q", branch)
        for rel, text in files.items():
            self.write(rel, text)
        sh(self.repo, "commit", "-qam", f"{branch} change")
        sh(self.repo, "checkout", "-q", "main")

    def test_both_append_keeps_both(self):
        self.commit_on("main", {DOC: BASE + "| 2026-12-21 | 新增 EC-243 |\n"})
        self.commit_on("task", {DOC: BASE.replace("| UI-128 | 旧条目 |\n", "| UI-128 | 旧条目 |\n| UI-129 | 新条目 |\n")
                                + "| 2026-12-21 | 新增 UI-129 |\n"})
        ok, out = autorun.merge_task_branch(self.repo, "task", "合并测试")
        self.assertTrue(ok, out)
        text = self.read(DOC)
        self.assertIn("新增 EC-243", text)
        self.assertIn("新增 UI-129", text)
        self.assertIn("| UI-129 | 新条目 |", text)
        self.assertNotIn("<<<<<<<", text)
        self.assertIn("自动两边保留", out)
        st = subprocess.run(["git", "status", "--porcelain"], cwd=self.repo, capture_output=True, text=True).stdout
        self.assertEqual(st.strip(), "")

    def test_same_entry_id_refused(self):
        self.commit_on("main", {DOC: BASE.replace("| UI-128 | 旧条目 |\n", "| UI-128 | 旧条目 |\n| UI-129 | 主线条目 |\n")})
        self.commit_on("task", {DOC: BASE.replace("| UI-128 | 旧条目 |\n", "| UI-128 | 旧条目 |\n| UI-129 | 任务条目 |\n")})
        ok, out = autorun.merge_task_branch(self.repo, "task", "合并测试")
        self.assertFalse(ok)
        self.assertIn("UI-129", out)
        self.assertEqual(self.read(DOC).count("UI-129"), 1)  # 已回滚到主线

    def test_modified_same_line_refused(self):
        self.commit_on("main", {DOC: BASE.replace("旧条目", "主线改")})
        self.commit_on("task", {DOC: BASE.replace("旧条目", "任务改")})
        ok, out = autorun.merge_task_branch(self.repo, "task", "合并测试")
        self.assertFalse(ok)
        self.assertIn("主线改", self.read(DOC))

    def test_code_conflict_refused(self):
        self.commit_on("main", {"a.cs": "class A { int x; }\n", DOC: BASE + "| x | main |\n"})
        self.commit_on("task", {"a.cs": "class A { int y; }\n", DOC: BASE + "| y | task |\n"})
        ok, out = autorun.merge_task_branch(self.repo, "task", "合并测试")
        self.assertFalse(ok)
        self.assertIn("CONFLICT", out)
        self.assertEqual(self.read("a.cs"), "class A { int x; }\n")

    def test_fast_forward(self):
        self.commit_on("task", {"a.cs": "class A { int y; }\n"})
        ok, _ = autorun.merge_task_branch(self.repo, "task", "合并测试")
        self.assertTrue(ok)
        self.assertEqual(self.read("a.cs"), "class A { int y; }\n")


if __name__ == "__main__":
    unittest.main()
