import os
import subprocess
import sys
import tempfile
import time
import unittest
from unittest import mock

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "dashboard")))

import discovery


def _init_git_repo(path: str, days_ago: int = 1, commit_msg: str = "init") -> None:
    os.makedirs(path, exist_ok=True)
    subprocess.run(["git", "init", path], check=True, capture_output=True)
    subprocess.run(["git", "-C", path, "config", "user.name", "Tester"], check=True, capture_output=True)
    subprocess.run(["git", "-C", path, "config", "user.email", "t@example.com"], check=True, capture_output=True)
    ts = int(time.time() - days_ago * 86400)
    date_str = time.strftime("%Y-%m-%dT%H:%M:%S+00:00", time.gmtime(ts))
    env = os.environ.copy()
    env["GIT_AUTHOR_DATE"] = date_str
    env["GIT_COMMITTER_DATE"] = date_str
    with open(os.path.join(path, "README.md"), "w", encoding="utf-8") as f:
        f.write("demo\n")
    subprocess.run(["git", "-C", path, "add", "README.md"], check=True, capture_output=True)
    subprocess.run(["git", "-C", path, "commit", "-m", commit_msg], check=True, capture_output=True, env=env)


class TestRepoTypeBySource(unittest.TestCase):
    def _unity(self, root, n_cs, n_dll):
        os.makedirs(os.path.join(root, "ProjectSettings"))
        sc = os.path.join(root, "Assets", "Scripts")
        os.makedirs(sc)
        for i in range(n_cs):
            open(os.path.join(sc, f"A{i}.cs"), "w").close()
        for i in range(n_dll):
            open(os.path.join(root, "Assets", f"L{i}.dll"), "w").close()
        pl = os.path.join(root, "Assets", "Plugins")
        os.makedirs(pl)
        for i in range(300):
            open(os.path.join(pl, f"P{i}.cs"), "w").close()

    def test_program_repo_has_source_art_repo_only_dll(self):
        with tempfile.TemporaryDirectory() as d:
            prog, art = os.path.join(d, "prog"), os.path.join(d, "art")
            self._unity(os.path.join(prog, "Game"), 150, 3)
            self._unity(os.path.join(art, "Game"), 5, 20)
            self.assertEqual(discovery.infer_repo_type(*discovery._sample_files(prog))[0], "code")
            self.assertEqual(discovery.infer_repo_type(*discovery._sample_files(art))[0], "art")


class TestDiscovery(unittest.TestCase):
    def test_skips_sensitive_and_noisy_dirs_and_symlinks(self):
        with tempfile.TemporaryDirectory() as root, tempfile.TemporaryDirectory() as outside:
            _init_git_repo(os.path.join(root, ".ssh", "secret_repo"))
            _init_git_repo(os.path.join(root, "node_modules", "pkg_repo"))
            _init_git_repo(os.path.join(root, "Library", "cache_repo"))
            _init_git_repo(os.path.join(root, "Temp", "tmp_repo"))
            _init_git_repo(os.path.join(outside, "linked_repo"))
            try:
                os.symlink(outside, os.path.join(root, "link_dir"))
            except OSError:
                pass
            good = os.path.join(root, "RoomMatch2")
            _init_git_repo(good, days_ago=1)

            groups = discovery.scan_projects([root])
            found_paths = [r["path"] for g in groups for r in g["repos"]]
            self.assertEqual(found_paths, [os.path.abspath(good)])

    def test_infers_repo_types_and_lfs(self):
        with tempfile.TemporaryDirectory() as root:
            code_dir = os.path.join(root, "GameCode")
            _init_git_repo(code_dir)
            for i in range(6):
                open(os.path.join(code_dir, f"F{i}.cs"), "w", encoding="utf-8").close()

            art_dir = os.path.join(root, "GameArt")
            _init_git_repo(art_dir)
            with open(os.path.join(art_dir, ".gitattributes"), "w", encoding="utf-8") as f:
                f.write("*.png filter=lfs diff=lfs merge=lfs -text\n")
            for i in range(6):
                open(os.path.join(art_dir, f"sprite_{i}.png"), "wb").write(b"\x89PNG")

            level_dir = os.path.join(root, "GameLevels")
            _init_git_repo(level_dir)
            for i in range(6):
                open(os.path.join(level_dir, f"stage_{i}.unity"), "w", encoding="utf-8").close()

            cfg_dir = os.path.join(root, "GameConfigs")
            _init_git_repo(cfg_dir)
            for i in range(6):
                open(os.path.join(cfg_dir, f"table_{i}.xlsx"), "wb").write(b"PK")

            groups = discovery.scan_projects([root])
            by_name = {os.path.basename(r["path"]): r for g in groups for r in g["repos"]}
            self.assertEqual(by_name["GameCode"]["type"], "code")
            self.assertEqual(by_name["GameArt"]["type"], "art")
            self.assertTrue(by_name["GameArt"]["has_lfs"])
            self.assertEqual(by_name["GameArt"]["lfs_mode"], "on_demand")
            self.assertEqual(by_name["GameLevels"]["type"], "level")
            self.assertEqual(by_name["GameConfigs"]["type"], "config")

    def test_activity_sorting_puts_recent_before_stale_backup(self):
        with tempfile.TemporaryDirectory() as root:
            stale = os.path.join(root, "MyGame_backup")
            _init_git_repo(stale, days_ago=120)
            active = os.path.join(root, "ActiveGame")
            _init_git_repo(active, days_ago=2)

            groups = discovery.scan_projects([root])
            paths = [r["path"] for g in groups for r in g["repos"]]
            self.assertEqual(paths[0], os.path.abspath(active))
            repos_by_path = {r["path"]: r for g in groups for r in g["repos"]}
            self.assertTrue(repos_by_path[os.path.abspath(stale)]["is_stale_or_backup"])
            self.assertFalse(repos_by_path[os.path.abspath(active)]["is_stale_or_backup"])

    def test_ignored_and_existing_paths_handled(self):
        with tempfile.TemporaryDirectory() as root:
            ign = os.path.join(root, "IgnoredProj")
            ext = os.path.join(root, "ExistingProj")
            _init_git_repo(ign)
            _init_git_repo(ext)

            groups = discovery.scan_projects([root], ignored_paths=[ign], existing_paths=[ext])
            repos = [r for g in groups for r in g["repos"]]
            paths = [r["path"] for r in repos]
            self.assertNotIn(os.path.abspath(ign), paths)
            self.assertIn(os.path.abspath(ext), paths)
            self.assertTrue(repos[0]["already_added"])

    def test_merge_discovered_preserves_manual_edits_and_skips_ignored(self):
        existing = [{
            "name": "RoomMatch2",
            "jira": "RM2",
            "aliases": ["roommatch2"],
            "enabled": True,
            "repos": [{
                "id": "r1",
                "label": "我的自定义名称",
                "path": "/tmp/rm2_code",
                "type": "code",
                "base_branch": "develop",
                "lfs_mode": "skip",
                "checks": ["compile_cs"],
                "allow_auto_merge": True,
            }],
        }]
        selected = [{
            "name": "RoomMatch2",
            "jira": "RM2",
            "aliases": ["roommatch2"],
            "repos": [
                {"path": "/tmp/rm2_code", "label": "覆盖尝试", "type": "art", "base_branch": "main"},
                {"path": "/tmp/rm2_art", "label": "美术资源", "type": "art", "base_branch": "main"},
                {"path": "/tmp/rm2_ign", "label": "已忽略", "type": "config", "base_branch": "main"},
            ],
        }]
        merged = discovery.merge_discovered_projects(existing, selected, ignored_paths=["/tmp/rm2_ign"])
        self.assertEqual(len(merged), 1)
        repos = merged[0]["repos"]
        self.assertEqual(len(repos), 2)
        self.assertEqual(repos[0]["label"], "我的自定义名称")
        self.assertEqual(repos[0]["base_branch"], "develop")
        self.assertEqual(repos[1]["path"], "/tmp/rm2_art")

    def test_classify_with_ai_falls_back_gracefully(self):
        candidates = [{
            "name": "DemoGame",
            "jira": "",
            "aliases": ["demogame"],
            "repos": [{"path": "/tmp/demo", "label": "demo", "type": "code", "has_lfs": False, "reasons": ["code"], "recent_commits": []}],
        }]
        with mock.patch("discovery.platform_compat.find_executable", return_value=None):
            res = discovery.classify_with_ai(candidates, [])
        self.assertEqual(res["groups"], candidates)
        self.assertIn("inferred_profile", res)
        self.assertFalse(res["used_ai"])

        fake_proc = subprocess.CompletedProcess(["claude"], 0, "not valid json", "")
        with mock.patch("discovery.platform_compat.find_executable", return_value="claude"), \
             mock.patch("discovery.platform_compat.run_utf8", return_value=fake_proc):
            res2 = discovery.classify_with_ai(candidates, [])
        self.assertEqual(res2["groups"], candidates)
        self.assertFalse(res2["used_ai"])


if __name__ == "__main__":
    unittest.main()
