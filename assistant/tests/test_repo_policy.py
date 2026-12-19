import os
import subprocess
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "dashboard")))

import repo_policy


class TestRepoPolicy(unittest.TestCase):
    def test_normalize_repo_from_string_and_dict(self):
        legacy = repo_policy.normalize_repo("/tmp/MyGame")
        self.assertEqual(legacy["path"], "/tmp/MyGame")
        self.assertEqual(legacy["type"], "code")
        self.assertEqual(legacy["lfs_mode"], "skip")
        self.assertIn("compile_cs", legacy["checks"])

        art = repo_policy.normalize_repo({"path": "/tmp/MyArt", "type": "art"})
        self.assertEqual(art["type"], "art")
        self.assertEqual(art["lfs_mode"], "on_demand")
        self.assertFalse(art["allow_auto_merge"])
        self.assertIn("unity_meta", art["checks"])

    def test_should_run_compile_check_only_for_code(self):
        code_repo = repo_policy.normalize_repo({"path": "/tmp/c", "type": "code"})
        art_repo = repo_policy.normalize_repo({"path": "/tmp/a", "type": "art"})
        level_repo = repo_policy.normalize_repo({"path": "/tmp/l", "type": "level"})
        cfg_repo = repo_policy.normalize_repo({"path": "/tmp/g", "type": "config"})
        self.assertTrue(repo_policy.should_run_compile_check(code_repo, True))
        self.assertFalse(repo_policy.should_run_compile_check(code_repo, False))
        self.assertFalse(repo_policy.should_run_compile_check(art_repo, True))
        self.assertFalse(repo_policy.should_run_compile_check(level_repo, True))
        self.assertFalse(repo_policy.should_run_compile_check(cfg_repo, True))

    def test_can_auto_merge_blocks_binary_in_art_and_level_even_at_l1(self):
        art_repo = repo_policy.normalize_repo({"path": "/tmp/a", "type": "art", "allow_auto_merge": True})
        ok, reason = repo_policy.can_auto_merge(art_repo, ["Assets/UI/icon.png"], "L1")
        self.assertFalse(ok)
        self.assertIn("二进制", reason)

        level_repo = repo_policy.normalize_repo({"path": "/tmp/l", "type": "level", "allow_auto_merge": True})
        ok2, reason2 = repo_policy.can_auto_merge(level_repo, ["Assets/Scenes/Stage1.unity"], "L1")
        self.assertFalse(ok2)
        self.assertTrue(reason2)

        code_repo = repo_policy.normalize_repo({"path": "/tmp/c", "type": "code", "allow_auto_merge": True})
        ok3, _ = repo_policy.can_auto_merge(code_repo, ["Assets/Scripts/Foo.cs"], "L1")
        self.assertTrue(ok3)

        locked_code = repo_policy.normalize_repo({"path": "/tmp/c", "type": "code", "allow_auto_merge": False})
        ok4, _ = repo_policy.can_auto_merge(locked_code, ["Assets/Scripts/Foo.cs"], "L1")
        self.assertFalse(ok4)

    def test_effective_lfs_env(self):
        self.assertEqual(repo_policy.effective_lfs_env({"type": "code", "lfs_mode": "skip"}), {"GIT_LFS_SKIP_SMUDGE": "1"})
        self.assertEqual(repo_policy.effective_lfs_env({"type": "art", "lfs_mode": "on_demand"}), {})
        self.assertEqual(repo_policy.effective_lfs_env({"type": "level", "lfs_mode": "full"}), {})

    def test_run_repo_checks_unity_meta_and_json_valid(self):
        with tempfile.TemporaryDirectory() as wt:
            assets = os.path.join(wt, "Assets")
            os.makedirs(assets, exist_ok=True)
            with open(os.path.join(assets, "new_sprite.png"), "wb") as f:
                f.write(b"\x89PNG")
            with open(os.path.join(assets, "bad.json"), "w", encoding="utf-8") as f:
                f.write("{invalid json")
            with open(os.path.join(assets, "good.json"), "w", encoding="utf-8") as f:
                f.write('{"ok": true}')

            repo = repo_policy.normalize_repo({
                "path": wt,
                "type": "level",
                "checks": ["unity_meta", "json_valid"],
            })
            results = repo_policy.run_repo_checks(repo, wt, ["Assets/new_sprite.png", "Assets/bad.json", "Assets/good.json"])
            by_name = {r["check"]: r for r in results}
            self.assertFalse(by_name["unity_meta"]["ok"])
            self.assertIn("new_sprite.png", by_name["unity_meta"]["detail"])
            self.assertFalse(by_name["json_valid"]["ok"])
            self.assertIn("bad.json", by_name["json_valid"]["detail"])

    def test_route_repo_for_request(self):
        repos = [
            repo_policy.normalize_repo({"id": "c", "path": "/tmp/c", "type": "code"}),
            repo_policy.normalize_repo({"id": "a", "path": "/tmp/a", "type": "art"}),
            repo_policy.normalize_repo({"id": "l", "path": "/tmp/l", "type": "level"}),
            repo_policy.normalize_repo({"id": "g", "path": "/tmp/g", "type": "config"}),
        ]
        self.assertEqual(repo_policy.route_repo_for_request(repos, "改一下第3关关卡配置和prefab")["id"], "l")
        self.assertEqual(repo_policy.route_repo_for_request(repos, "替换这个按钮的美术图标和动画")["id"], "a")
        self.assertEqual(repo_policy.route_repo_for_request(repos, "改表调整活动奖励")["id"], "g")
        self.assertEqual(repo_policy.route_repo_for_request(repos, "修复登录崩溃报错")["id"], "c")

    def test_summarize_changes_classifies_text_and_binary(self):
        with tempfile.TemporaryDirectory() as wt:
            subprocess.run(["git", "init", wt], check=True, capture_output=True)
            subprocess.run(["git", "-C", wt, "config", "user.name", "T"], check=True, capture_output=True)
            subprocess.run(["git", "-C", wt, "config", "user.email", "t@e.com"], check=True, capture_output=True)
            with open(os.path.join(wt, "a.json"), "w", encoding="utf-8") as f:
                f.write('{"v":1}\n')
            with open(os.path.join(wt, "b.png"), "wb") as f:
                f.write(b"1234")
            subprocess.run(["git", "-C", wt, "add", "."], check=True, capture_output=True)
            subprocess.run(["git", "-C", wt, "commit", "-m", "init"], check=True, capture_output=True)
            base_sha = subprocess.run(["git", "-C", wt, "rev-parse", "HEAD"], check=True, capture_output=True, text=True).stdout.strip()
            with open(os.path.join(wt, "a.json"), "w", encoding="utf-8") as f:
                f.write('{"v":2}\n')
            with open(os.path.join(wt, "b.png"), "wb") as f:
                f.write(b"1234567890")
            subprocess.run(["git", "-C", wt, "add", "."], check=True, capture_output=True)
            subprocess.run(["git", "-C", wt, "commit", "-m", "upd"], check=True, capture_output=True)

            summary = repo_policy.summarize_changes(wt, base_sha, ["a.json", "b.png"])
            self.assertEqual(len(summary["text_files"]), 1)
            self.assertEqual(len(summary["binary_files"]), 1)
            self.assertEqual(summary["binary_files"][0]["before_bytes"], 4)
            self.assertEqual(summary["binary_files"][0]["after_bytes"], 10)
            self.assertTrue(summary["requires_manual_merge"])


if __name__ == "__main__":
    unittest.main()
