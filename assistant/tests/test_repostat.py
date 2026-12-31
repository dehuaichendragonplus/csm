"""代码仓状态：本机仓库就地查；在别的机器上的仓库走 ssh，绝不经共享盘；一个失败不拖垮整轮"""
import json
import os
import shlex
import subprocess
import tempfile
import unittest
from unittest import mock

import test_inplace_mode  # noqa: F401  先设好 sys.path
import repostat

HOSTS = [{"path": "/Volumes/Work", "ssh": "worker"}]


def sh(*args, cwd):
    subprocess.run(["git", "-c", "user.name=甲", "-c", "user.email=a@b.c", *args], cwd=cwd, check=True, capture_output=True)


class TestHost(unittest.TestCase):
    def test_mapping(self):
        self.assertEqual(repostat.host_of("/Volumes/Work/A", HOSTS), ("worker", "/Volumes/Work/A"))
        self.assertEqual(repostat.host_of("/Volumes/Work/A", [{"path": "/Volumes/Work/", "ssh": "w", "remote_path": "/data/"}]), ("w", "/data/A"))
        for p, h in (("/Volumes/Work2/A", HOSTS), ("/Users/me/A", HOSTS), ("/Volumes/Work/A", None), ("/Volumes/Work/A", [{"path": "/Volumes/Work"}])):
            self.assertIsNone(repostat.host_of(p, h))


class TestStatus(unittest.TestCase):
    def setUp(self):
        t = tempfile.TemporaryDirectory()
        self.addCleanup(t.cleanup)
        up, self.repo = os.path.join(t.name, "up"), os.path.join(t.name, "我的 repo")
        os.mkdir(up)
        sh("init", "-q", "-b", "main", cwd=up)
        with open(os.path.join(up, "a.txt"), "w") as f:
            f.write("1")
        sh("add", ".", cwd=up)
        sh("commit", "-qm", "首次", cwd=up)
        sh("clone", "-q", up, self.repo, cwd=t.name)
        sh("commit", "-q", "--allow-empty", "-m", "修复：看板", cwd=self.repo)
        with open(os.path.join(self.repo, "a.txt"), "w") as f:
            f.write("22")

    def check(self, r):
        self.assertEqual((r["branch"], r["dirty"], r["ahead"], r["behind"], r["upstream"]), ("main", 1, 1, 0, True))
        self.assertEqual((r["last_author"], r["last_msg"], r["submodule_drift"], r["name"]), ("甲", "修复：看板", 0, "我的 repo"))

    def test_local(self):
        self.check(repostat.status(self.repo))

    def test_remote_same_result_without_touching_share(self):
        real, seen = subprocess.run, []

        def fake(cmd, **kw):
            seen.append((cmd, kw.get("cwd")))
            return real(["sh", "-c", cmd[-1]], **kw)      # 用本机 sh 代替远端执行同一段脚本
        hosts = [{"path": os.path.dirname(self.repo), "ssh": "worker"}]
        with mock.patch.object(repostat.subprocess, "run", fake):
            self.check(repostat.status(self.repo, hosts))
        self.assertEqual(len(seen), 1)
        self.assertEqual((seen[0][0][0], seen[0][0][-2], seen[0][1]), ("ssh", "worker", None))

    def test_no_upstream(self):
        sh("checkout", "-q", "-b", "新分支", cwd=self.repo)
        r = repostat.status(self.repo)
        self.assertEqual((r["branch"], r["upstream"], r["ahead"]), ("新分支", False, 0))

    def test_query_does_not_take_index_lock(self):
        lock = os.path.join(self.repo, ".git", "index.lock")
        open(lock, "w").close()
        self.check(repostat.status(self.repo))
        self.assertTrue(os.path.exists(lock))


class TestCollect(unittest.TestCase):
    def test_one_failure_keeps_last_result(self):
        def fake(d, hosts):
            if d.endswith("bad"):
                raise subprocess.TimeoutExpired("ssh", 60)
            if d.endswith("new"):
                raise RuntimeError("连不上")
            return {"path": d, "dirty": 0}
        with mock.patch.object(repostat, "status", fake):
            rs, errs = repostat.collect(["/x/ok", "/x/bad", "/x/new"], None, [{"path": "/x/bad", "dirty": 9}])
        self.assertEqual(rs, [{"path": "/x/ok", "dirty": 0}, {"path": "/x/bad", "dirty": 9}])
        self.assertEqual(errs, ["bad：超时", "new：连不上"])

    def test_truncated_remote_output_is_error(self):
        with self.assertRaises(RuntimeError):
            repostat._sections(repostat.MARK + "branch\nmain\n")

    def test_git_text_runs_where_the_repo_lives(self):
        done = mock.Mock(returncode=0, stdout="ok\n", stderr="")
        args = ["log", "--author=陈 小明", "--format=%H\t%s"]
        with mock.patch.object(repostat.subprocess, "run", return_value=done) as run:
            self.assertEqual(repostat.git_text(args, "/Volumes/Work/A 1", hosts=HOSTS), "ok\n")
            cmd = run.call_args[0][0]
            self.assertEqual((cmd[0], cmd[-2]), ("ssh", "worker"))
            self.assertEqual(shlex.split(cmd[-1]), ["git", "--no-optional-locks", "-C", "/Volumes/Work/A 1", *args])
            self.assertIsNone(run.call_args[1]["cwd"])  # 不碰共享盘
            repostat.git_text(args, "/Users/me/B", hosts=HOSTS)
            self.assertEqual((run.call_args[0][0], run.call_args[1]["cwd"]), (["git", *args], "/Users/me/B"))
        for ex in (subprocess.TimeoutExpired("ssh", 1), OSError("没有 ssh")):
            with mock.patch.object(repostat.subprocess, "run", side_effect=ex):
                self.assertEqual(repostat.git_text(args, "/Volumes/Work/A", hosts=HOSTS), "")

    def test_hosts_come_from_projects_json(self):
        with tempfile.TemporaryDirectory() as d:
            f = os.path.join(d, "projects.json")
            self.assertEqual(repostat.configured_hosts(f), [])
            for text, want in (("{坏", []), ("[]", []), (json.dumps({"repo_hosts": HOSTS}), HOSTS)):
                with open(f, "w", encoding="utf-8") as h:
                    h.write(text)
                self.assertEqual(repostat.configured_hosts(f), want)


if __name__ == "__main__":
    unittest.main()
