"""构建与出包的版本号：按构建提交读 app_version.py；上传取之前最近一次成功的 Release 包"""
import os
import subprocess
import tempfile
import unittest
import urllib.error
from datetime import datetime
from unittest import mock

import test_inplace_mode  # noqa: F401  先设好 sys.path
import buildver
import feeds

APPINFO = """
info_Android = AppInfo('Android', '1.0.30',  '50', 'v1_0_30', True)
info_iOS     = AppInfo('iOS',     '1.0.31', '51', 'v1_0_31', True)
%sinfo_Android_Debug = AppInfo('Android', '0.0.1', '4', 'v1_0_0', True)
def main():
	update_app_version(info_Android)
	%supdate_app_version(info_Android_Debug)
"""
JOB = {"job": "P_Android_Release", "path": "p/P_Android_Release", "number": "7", "url": ""}


class TestParse(unittest.TestCase):
    def test_platform_and_debug_variants(self):
        src = APPINFO % ("", "")
        self.assertEqual(buildver.parse_version(src, "Android", "P_Android_Release"), {"version": "1.0.30", "code": "50"})
        self.assertEqual(buildver.parse_version(src, "iOS", "P_iOS_Release"), {"version": "1.0.31", "code": "51"})
        self.assertEqual(buildver.parse_version(src, "Android", "P_Android_Debug"), {"version": "0.0.1", "code": "4"})

    def test_commented_or_unused_debug_info_is_ignored(self):
        for src in (APPINFO % ("# ", "# "), APPINFO % ("", "# ")):
            self.assertEqual(buildver.parse_version(src, "Android", "P_Android_Debug")["version"], "1.0.30")

    def test_shared_version_constants(self):
        src = 'VERSION = "1.0.6"          # 包版本号\nVERSION_CODE = "6"\n'
        self.assertEqual(buildver.parse_version(src, "iOS", "P_iOS_Debug"), {"version": "1.0.6", "code": "6"})
        self.assertIsNone(buildver.parse_version("print(1)", "iOS", "P_iOS_Debug"))


class TestLookup(unittest.TestCase):
    def setUp(self):
        self.dir = os.path.realpath(tempfile.mkdtemp())
        for p in (mock.patch.object(buildver, "CACHE_FILE", os.path.join(self.dir, "c.json")), mock.patch.object(buildver, "_cache", None),
                  mock.patch.object(buildver, "_next_try", {}), mock.patch.object(buildver, "_pending", set()),
                  mock.patch.object(buildver, "_worker", object()), mock.patch.object(buildver, "_repo_of", lambda p: self.repo),
                  mock.patch.dict(os.environ, test_inplace_mode.GIT_ENV)):
            p.start()
            self.addCleanup(p.stop)
        self.origin, self.repo = os.path.join(self.dir, "origin"), os.path.join(self.dir, "repo")
        self.g(["init", "-b", "main", self.origin], self.dir)
        self.first = self.commit("1.0.1", "3")

    def g(self, args, cwd):
        return subprocess.run(["git", *args], cwd=cwd, capture_output=True, text=True, check=True).stdout.strip()

    def commit(self, version, code, d="Tools"):
        os.makedirs(os.path.join(self.origin, d), exist_ok=True)
        with open(os.path.join(self.origin, d, "app_version.py"), "w", encoding="utf-8") as f:
            f.write(f"info_Android = AppInfo('Android', '{version}', '{code}', 'v', True)\n")
        self.g(["add", "."], self.origin)
        self.g(["commit", "-m", version], self.origin)
        return self.g(["rev-parse", "HEAD"], self.origin)

    def drain(self):
        while not buildver._queue.empty():
            buildver._run(*buildver._queue.get())

    def test_reads_commit_of_the_build_not_current_head(self):
        self.commit("9.9.9", "99", "BuildTools")      # 两份都有时以 Tools 为准
        sha = self.commit("1.0.2", "4")
        self.g(["clone", self.origin, self.repo], self.dir)
        self.assertEqual(buildver.version_at(self.repo, self.first, "Android", JOB["job"]), {"version": "1.0.1", "code": "3"})
        self.assertEqual(buildver.version_at(self.repo, sha, "Android", JOB["job"]), {"version": "1.0.2", "code": "4"})
        self.assertIsNone(buildver.version_at(self.repo, "--help", "Android", JOB["job"]))

    def test_missing_commit_is_fetched_without_touching_branches(self):
        self.g(["clone", self.origin, self.repo], self.dir)
        sha, refs = self.commit("1.0.2", "4"), self.g(["show-ref"], self.repo)
        self.assertEqual(buildver.version_at(self.repo, sha, "Android", JOB["job"])["version"], "1.0.2")
        self.assertEqual(self.g(["show-ref"], self.repo), refs)
        self.assertFalse(os.path.exists(os.path.join(self.repo, ".git", "FETCH_HEAD")))

    def test_build_is_looked_up_in_background_then_cached(self):
        self.g(["clone", self.origin, self.repo], self.dir)
        with mock.patch.object(buildver.jenkins, "job_url", return_value="u"), \
                mock.patch.object(buildver.jenkins, "build_info", return_value={"sha": self.first}) as info:
            self.assertIsNone(buildver.of_build("P", "Android", JOB))
            self.assertIsNone(buildver.of_build("P", "Android", JOB))
            self.drain()
            self.assertEqual(buildver.of_build("P", "Android", JOB), {"version": "1.0.1", "code": "3"})
            buildver._cache = None                       # 重启后直接用磁盘缓存
            self.assertEqual(buildver.of_build("P", "Android", JOB)["code"], "3")
            info.assert_called_once()

    def test_failed_lookup_is_not_retried_every_refresh(self):
        gone = urllib.error.HTTPError("u", 404, "Not Found", {}, None)
        self.addCleanup(gone.close)
        with mock.patch.object(buildver.jenkins, "job_url", return_value="u"), \
                mock.patch.object(buildver.jenkins, "build_info", side_effect=gone) as info:
            for _ in range(3):
                self.assertIsNone(buildver.of_build("P", "Android", JOB))
                self.drain()
            info.assert_called_once()

    def test_upload_uses_last_successful_release_before_it(self):
        self.g(["clone", self.origin, self.repo], self.dir)
        later = self.commit("1.0.2", "4")
        ms = lambda s: int(datetime.strptime(s, "%Y-%m-%d %H:%M:%S").timestamp() * 1000)
        b = lambda n, res, end, sha: {"number": n, "result": res, "timestamp": ms(end) - 60000, "duration": 60000,
                                      "actions": [{}, {"lastBuiltRevision": {"SHA1": sha}}]}
        builds = [b(9, "SUCCESS", "2026-12-25 13:00:00", later), b(8, "FAILURE", "2026-12-25 11:00:00", later),
                  b(7, "SUCCESS", "2026-12-25 10:00:00", self.first)]
        with mock.patch.object(buildver.jenkins, "job_url", return_value="u"), \
                mock.patch.object(buildver.jenkins, "call", return_value={"builds": builds}):
            buildver.of_upload("P", "Android", JOB, "2026-12-25 12:00:00")
            self.drain()
            self.assertEqual(buildver.of_upload("P", "Android", JOB, "2026-12-25 12:00:00"),
                             {"version": "1.0.1", "code": "3", "from": "P_Android_Release #7"})


    def test_code_of_live_version(self):
        """商店只给版本号：取商店更新之前最近一次写着它的提交，提审分支上的也算"""
        def at(day, version, code):
            with mock.patch.dict(os.environ, {"GIT_COMMITTER_DATE": f"2026-12-{day}T12:00:00+0800"}):
                self.commit(version, code)
        at(16, "1.0.5", "30")             # 建工程时残留的别的项目的版本号
        at(17, "1.0.5", "8")
        self.g(["checkout", "-b", "ios-check"], self.origin)
        at(18, "1.0.5", "9")
        self.g(["checkout", "main"], self.origin)
        at(22, "1.0.5", "10")
        self.g(["clone", self.origin, self.repo], self.dir)
        live = lambda v, d: buildver._fetch_live("P", "Android", v, d)
        self.assertEqual(live("1.0.5", "2026-12-19"), {"code": "9"})
        self.assertEqual(live("1.0.5", "2026-12-22"), {"code": "10"})
        self.assertIsNone(live("1.0.5", "2026-12-10"))
        self.assertIsNone(live("7.7.7", ""))

    def test_code_of_live_version_from_old_app_builder(self):
        d = os.path.join(self.origin, "P/Assets/Scripts/Editor")
        os.makedirs(d)
        with open(os.path.join(d, "AppBuilder.cs"), "w", encoding="utf-8") as f:
            f.write('public static string resourcesVersion = "v18";\npublic static string version = "1.0.4";\npublic static string versionCode = "18";\n')
        self.g(["add", "."], self.origin)
        self.g(["commit", "-m", "旧工程"], self.origin)
        self.g(["clone", self.origin, self.repo], self.dir)
        self.assertEqual(buildver._fetch_live("P", "iOS", "1.0.4", ""), {"code": "18"})


class TestReleaseJob(unittest.TestCase):
    def test_which_build_an_upload_came_from(self):
        j = lambda path: {"job": path.split("/")[-1], "path": path}
        rel = lambda *paths: (feeds._release_job([j(p) for p in paths], "Android") or {}).get("path")
        self.assertEqual(rel("p/P_iOS_Release", "p/P_Android_Debug", "p/P_Android_Release"), "p/P_Android_Release")
        self.assertEqual(rel("p/P_Android_Debug"), "p/P_Android_Release", "没有 Release 的通知时按命名规律推")
        self.assertEqual(rel("p/P_ANDROID_DEBUG"), "p/P_ANDROID_RELEASE")
        self.assertIsNone(rel("p/ios_check/P_Android_Release_ios_check"), "分支变体不能当成主线的包")
        ups = feeds._platform_uploads([{**j("p/c/P_iOS_Release_Upload_c"), "status": "success", "time": "2026-12-25 10:00:00"}], [])
        self.assertEqual(ups[0]["release_job"], {"job": "P_iOS_Release_c", "path": "p/c/P_iOS_Release_c"})


if __name__ == "__main__":
    unittest.main()
