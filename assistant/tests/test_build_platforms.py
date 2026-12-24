"""构建与出包：每个平台分别给出结果；子文件夹里的任务不能混成一个"""
import unittest
from datetime import datetime, timedelta
from unittest import mock

import test_inplace_mode  # noqa: F401  先设好 sys.path
import feeds
import jenkins
import server


def ago(hours):
    return (datetime.now() - timedelta(hours=hours)).strftime("%Y-%m-%d %H:%M:%S")


def msg(path, number, status, hours):
    url = "https://jenkins.example.com/" + "/".join("job/" + p for p in path.split(" » "))
    return server.parse_build("P打包通知群", "机器人", f"# [{path}]({url}/)\n- 任务：[#{number}]({url}/{number}/)\n- 状态：<font color=#1>{status}</font>", ago(hours))


def up(platform, status, hours, collision=False):
    return {"project": "P", "platform": platform, "status": status, "time": ago(hours), "collision": collision, "summary": "s", "suggest": ""}


class TestBuildPlatforms(unittest.TestCase):
    def summary(self, builds, uploads=()):
        with mock.patch.object(server, "project_of", return_value="P"):
            builds = [msg(*b) for b in builds]
        return feeds.build_pipeline_summary(server.group_builds(server.merge_builds([], builds)), list(uploads))[0]

    def rows(self, builds):
        return [(b["platform"], b["variant"], b["status"], b["number"]) for b in self.summary(builds)["builds"]]

    def test_failed_platform_not_hidden_by_other(self):
        """SmashBlast1：Android #30 失败、iOS #26 成功，以前显示成「success #30」"""
        self.assertEqual(self.rows([("p » P_Android_Release", 30, "failure", 480), ("p » P_iOS_Release", 26, "success", 479)]),
                         [("Android", "Release", "failure", "30"), ("iOS", "Release", "success", "26")])

    def test_subfolder_jobs_kept_apart(self):
        builds = [("p » ios_check » P_iOS_Release_ios_check", 9, "failure", 3), ("p » ios_check » P_iOS_Debug_ios_check", 5, "success", 2),
                  ("p » ios_check » P_iOS_Res_Dll_ios_check", 10, "success", 1)]
        self.assertEqual(self.rows(builds), [("iOS", "Debug_ios_check", "success", "5"), ("iOS", "Release_ios_check", "failure", "9")])
        b = msg(*builds[0])
        self.assertEqual((b["folder"], b["job"], b["path"]), ("p", "P_iOS_Release_ios_check", "p/ios_check/P_iOS_Release_ios_check"))
        self.assertTrue(b["url"].endswith("/job/P_iOS_Release_ios_check/"))
        with mock.patch.object(jenkins, "cfg", return_value={"url": "https://j"}), mock.patch.object(jenkins, "is_own_url", return_value=False):
            self.assertEqual(jenkins.job_url(b), "https://j/job/p/job/ios_check/job/P_iOS_Release_ios_check")
            self.assertEqual(jenkins.job_url({"folder": "p", "job": "J"}), "https://j/job/p/job/J")

    def test_platform_from_job_name(self):
        for job, want in (("FindTm2_ANDROID_DEBUG", ("Android", "build", "DEBUG")), ("X_Android_Release_ios_check", ("Android", "build", "Release_ios_check")),
                          ("X_iOS_Release_Upload", ("iOS", "upload", "Release_Upload")), ("X_iOS_Res_Dll_ios_check", ("iOS", "aux")), ("X_DLL", ("", "aux"))):
            self.assertEqual(feeds.job_kind(job)[:len(want)], want, job)

    def test_dll_only_shown_when_failed(self):
        ok = ("p » P_iOS_Debug", 1, "success", 2)
        self.assertEqual(len(self.rows([ok, ("p » P_DLL", 5, "success", 1)])), 1)
        self.assertEqual(self.rows([ok, ("p » P_DLL", 5, "failure", 1)])[1], ("", "P_DLL", "failure", "5"))

    def test_stale_running_does_not_replace_result(self):
        self.assertEqual(self.rows([("p » P_Android_Debug", 904, "start", 100), ("p » P_Android_Release", 139, "success", 200)]),
                         [("Android", "Release", "success", "139")])
        self.assertTrue(self.summary([("p » P_Android_Debug", 904, "start", 100)])["builds"][0]["stale"])

    def test_uploads_per_platform(self):
        jobs = [("p » P_iOS_Release_Upload", 11, "success", 5), ("p » P_Android_Release_Upload", 11, "success", 5)]
        r = self.summary(jobs, [up("Android", "failed", 5.5, True)])
        self.assertEqual([(u["platform"], u["status"], u["collision"]) for u in r["uploads"]], [("Android", "failed", True), ("iOS", "uploaded", False)])
        self.assertEqual(r["ready"], [], "只有 Jenkins 任务成功不算可提审")
        self.assertEqual(self.summary([], [up("Android", "uploaded", 1)])["ready"], ["Android"])
        r = self.summary([("p » P_Android_Release_Upload", 12, "failure", 1)], [up("Android", "uploaded", 2)])
        self.assertEqual((r["uploads"][0]["status"], r["ready"]), ("failed", []), "之后重传失败不能还显示已上传")


if __name__ == "__main__":
    unittest.main()
