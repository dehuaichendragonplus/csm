"""后台服务开机自启：plist 生成、本机密钥、凭证补交白名单、启停（launchctl 打桩）、守护进程退避、通知兜底。"""
import os
import plistlib
import stat
import sys
import tempfile
import time
import unittest
from unittest import mock

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.abspath(os.path.join(HERE, "..", "dashboard")))

import autostart  # noqa: E402
import autostart_runner  # noqa: E402
import platform_compat  # noqa: E402

# 测试绝不能碰真实后台：从 CSM 后台 / 网关会话里跑测试时会继承这些运行标记
for _k in ("CSM_AUTOSTART_CHILD", "CSM_ASSISTANT_DATA", "CSM_ASSISTANT_PORT", "DINGTALK_GATEWAY_DATA"):
    os.environ.pop(_k, None)



class PlistAndKeyTests(unittest.TestCase):
    def test_build_plist(self):
        pl = autostart.build_plist(python="/py", runner="/r/autostart_runner.py", data_dir="/d", port=8787, path_env="/opt/homebrew/bin:/usr/bin")
        self.assertEqual(pl["Label"], autostart.LABEL)
        self.assertEqual(pl["ProgramArguments"], ["/py", "/r/autostart_runner.py"])
        self.assertTrue(pl["RunAtLoad"])
        self.assertEqual(pl["KeepAlive"], {"SuccessfulExit": False})  # 正常退出（用户关闭）不再拉起
        env = pl["EnvironmentVariables"]
        self.assertEqual(env["CSM_ASSISTANT_DATA"], "/d")
        self.assertEqual(env["CSM_ASSISTANT_PORT"], "8787")
        self.assertNotIn("JIRA_API_TOKEN", env)  # 凭证绝不写进 plist
        plistlib.dumps(pl)  # 可序列化

    def test_path_env_contains_system_dirs(self):
        p = autostart.build_path_env("/nonexistent-dir")
        self.assertIn("/usr/bin", p.split(os.pathsep))
        self.assertNotIn("/nonexistent-dir", p.split(os.pathsep))

    def test_host_key_is_private_and_stable(self):
        with tempfile.TemporaryDirectory() as d:
            k1 = autostart.ensure_host_key(d)
            k2 = autostart.ensure_host_key(d)
            self.assertEqual(k1, k2)
            self.assertRegex(k1, r"^[0-9a-f]{64}$")
            if os.name != "nt":  # Windows 没有 POSIX 权限位，文件在用户目录下由 ACL 保护
                mode = stat.S_IMODE(os.stat(os.path.join(d, autostart.HOST_KEY_FILE)).st_mode)
                self.assertEqual(mode, 0o600)
            self.assertEqual(autostart.read_host_key(d), k1)

    def test_apply_attach_whitelist(self):
        with mock.patch.dict(os.environ, {"JENKINS_USER": "old"}, clear=False):
            changed = autostart.apply_attach(
                {
                    "JIRA_API_TOKEN": "tok",
                    "PATH": "/evil",  # 不在白名单
                    "CSM_NOTIFY_URL": "http://evil.com/notify",  # 非本机地址拒收
                    "JENKINS_USER": "",  # 空值 = 清除
                }
            )
            self.assertEqual(os.environ.get("JIRA_API_TOKEN"), "tok")
            self.assertNotEqual(os.environ.get("PATH"), "/evil")
            self.assertNotIn("JENKINS_USER", os.environ)
            self.assertNotEqual(os.environ.get("CSM_NOTIFY_URL"), "http://evil.com/notify")
            self.assertEqual(set(changed), {"JIRA_API_TOKEN", "JENKINS_USER"})
            os.environ.pop("JIRA_API_TOKEN", None)


class EnableDisableTests(unittest.TestCase):
    """macOS 路径：launchctl 打桩，可在任何系统上跑。"""

    def setUp(self):
        self.p0 = mock.patch.object(autostart, "is_macos", return_value=True)
        self.p0w = mock.patch.object(autostart, "is_windows", return_value=False)
        self.p0.start()
        self.p0w.start()
        self.addCleanup(self.p0.stop)
        self.addCleanup(self.p0w.stop)
        self.tmp = tempfile.TemporaryDirectory()
        self.plist = os.path.join(self.tmp.name, "agents", f"{autostart.LABEL}.plist")
        self.calls = []
        self.loaded = False

        def fake_launchctl(*args, timeout=15):
            self.calls.append(args)
            if args[0] == "print":
                return (0, "pid = 4242\n") if self.loaded else (113, "not found")
            if args[0] == "bootstrap":
                self.loaded = True
            if args[0] == "bootout":
                self.loaded = False
            return 0, ""

        self.p1 = mock.patch.object(autostart, "plist_path", lambda: self.plist)
        self.p2 = mock.patch.object(autostart, "_launchctl", fake_launchctl)
        self.p1.start()
        self.p2.start()

    def tearDown(self):
        self.p1.stop()
        self.p2.stop()
        self.tmp.cleanup()

    def test_enable_then_disable(self):
        data = os.path.join(self.tmp.name, "data")
        res = autostart.enable(data, 8787)
        self.assertTrue(res["ok"])
        self.assertTrue(os.path.exists(self.plist))
        self.assertEqual(res["runner_pid"], 4242)
        self.assertTrue(any(c[0] == "bootstrap" for c in self.calls))
        # 再开一次且配置没变：不重复 bootout/bootstrap
        n = len(self.calls)
        autostart.enable(data, 8787)
        self.assertFalse(any(c[0] in ("bootout", "bootstrap") for c in self.calls[n:]))
        res = autostart.disable(data, 8787)
        self.assertTrue(res["ok"])
        self.assertFalse(os.path.exists(self.plist))
        self.assertFalse(self.loaded)

    def test_disable_from_runner_child_is_deferred(self):
        data = os.path.join(self.tmp.name, "data")
        autostart.enable(data, 8787)
        with mock.patch.dict(os.environ, {"CSM_AUTOSTART_CHILD": "1"}):
            res = autostart.disable(data, 8787)
        self.assertTrue(res.get("stopping"))
        self.assertTrue(self.loaded)  # 先回响应，稍后才卸载
        time.sleep(1.8)
        self.assertFalse(self.loaded)

    def test_refresh_if_stale_rewrites_runner_path(self):
        data = os.path.join(self.tmp.name, "data")
        os.makedirs(os.path.dirname(self.plist), exist_ok=True)
        old = autostart.build_plist(python=sys.executable, runner="/old/app/autostart_runner.py", data_dir=data, port=8787, path_env="/usr/bin")
        with open(self.plist, "wb") as f:
            plistlib.dump(old, f)
        self.assertTrue(autostart.refresh_if_stale(data, 8787))
        with open(self.plist, "rb") as f:
            self.assertEqual(plistlib.load(f)["ProgramArguments"][-1], autostart.RUNNER)
        self.assertFalse(autostart.refresh_if_stale(data, 8787))


class _FakeKey:
    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


class _FakeWinreg:
    HKEY_CURRENT_USER = "HKCU"
    KEY_READ = 1
    KEY_SET_VALUE = 2
    REG_SZ = 1

    def __init__(self):
        self.values: dict[str, str] = {}

    def OpenKey(self, root, sub, res=0, access=0):
        return _FakeKey()

    def CreateKeyEx(self, root, sub, res=0, access=0):
        return _FakeKey()

    def QueryValueEx(self, key, name):
        if name not in self.values:
            raise FileNotFoundError(name)
        return self.values[name], self.REG_SZ

    def SetValueEx(self, key, name, res, typ, val):
        self.values[name] = val

    def DeleteValue(self, key, name):
        if name not in self.values:
            raise FileNotFoundError(name)
        del self.values[name]


class WindowsAutostartTests(unittest.TestCase):
    """Windows 路径：注册表 Run 项 + 守护进程 pid，winreg / 进程操作全部打桩。"""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.data = os.path.join(self.tmp.name, "My Data")  # 带空格，验证命令行引号
        self.reg = _FakeWinreg()
        self.spawned: list[tuple] = []
        self.killed: list[int] = []
        self.alive_pid = 0
        for target, attr, val in [
            (autostart, "is_macos", lambda: False),
            (autostart, "is_windows", lambda: True),
            (autostart, "_winreg", lambda: self.reg),
            (autostart, "_runner_pid", lambda dd: self.alive_pid),
            (autostart, "_win_spawn_runner", lambda dd, port: self.spawned.append((dd, port))),
            (autostart, "_win_kill_tree", lambda pid: self.killed.append(pid)),
        ]:
            p = mock.patch.object(target, attr, val)
            p.start()
            self.addCleanup(p.stop)

    def test_command_line_quotes_paths(self):
        cmd = autostart.build_win_command(python=r"C:\Program Files\Python312\pythonw.exe", runner=r"C:\CSM\autostart_runner.py",
                                          data_dir=r"C:\Users\me\AppData\Roaming\CSM\dingtalk-assistant", port=8787)
        self.assertTrue(cmd.startswith('"C:\\Program Files\\Python312\\pythonw.exe" '))
        self.assertIn("--data", cmd)
        self.assertTrue(cmd.endswith("--port 8787"))

    def test_pythonw_preferred(self):
        with tempfile.TemporaryDirectory() as d:
            py = os.path.join(d, "python.exe")
            open(py, "w").close()
            self.assertEqual(autostart.win_pythonw(py), py)  # 没有 pythonw.exe → 原样
            open(os.path.join(d, "pythonw.exe"), "w").close()
            self.assertEqual(autostart.win_pythonw(py), os.path.join(d, "pythonw.exe"))

    def test_enable_writes_run_key_and_spawns(self):
        res = autostart.enable(self.data, 8787)
        self.assertTrue(res["ok"], res)
        self.assertEqual(res["platform"], "windows")
        val = self.reg.values[autostart.WIN_VALUE_NAME]
        self.assertIn(autostart.RUNNER, val)
        self.assertIn(f'"{self.data}"', val)
        self.assertEqual(self.spawned, [(self.data, 8787)])
        self.assertTrue(autostart.status(self.data, 8787)["enabled"])
        # 守护进程已在跑：再开一次不重复拉起
        self.alive_pid = 999
        autostart.enable(self.data, 8787)
        self.assertEqual(len(self.spawned), 1)

    def test_enable_from_runner_child_does_not_spawn(self):
        with mock.patch.dict(os.environ, {"CSM_AUTOSTART_CHILD": "1"}):
            autostart.enable(self.data, 8787)
        self.assertEqual(self.spawned, [])

    def test_disable_removes_key_and_kills_runner(self):
        autostart.enable(self.data, 8787)
        self.alive_pid = 4321
        res = autostart.disable(self.data, 8787)
        self.assertTrue(res["ok"])
        self.assertNotIn(autostart.WIN_VALUE_NAME, self.reg.values)
        self.assertEqual(self.killed, [4321])

    def test_disable_from_runner_child_is_deferred(self):
        autostart.enable(self.data, 8787)
        self.alive_pid = 4321
        with mock.patch.dict(os.environ, {"CSM_AUTOSTART_CHILD": "1"}):
            res = autostart.disable(self.data, 8787)
        self.assertTrue(res.get("stopping"))
        self.assertEqual(self.killed, [])
        time.sleep(1.8)
        self.assertEqual(self.killed, [4321])

    def test_refresh_if_stale(self):
        self.assertFalse(autostart.refresh_if_stale(self.data, 8787))  # 没开启 → 不动
        self.reg.values[autostart.WIN_VALUE_NAME] = '"C:\\old\\pythonw.exe" "C:\\old\\autostart_runner.py"'
        self.assertTrue(autostart.status(self.data, 8787)["stale"])
        self.assertTrue(autostart.refresh_if_stale(self.data, 8787))
        self.assertIn(autostart.RUNNER, self.reg.values[autostart.WIN_VALUE_NAME])
        self.assertFalse(autostart.refresh_if_stale(self.data, 8787))


class RunnerTests(unittest.TestCase):
    def test_parse_args_sets_env(self):
        with mock.patch.dict(os.environ, {}, clear=False):
            autostart_runner._parse_args(["--data", r"C:\Users\me\CSM", "--port", "8799"])
            self.assertEqual(os.environ["CSM_ASSISTANT_DATA"], r"C:\Users\me\CSM")
            self.assertEqual(autostart_runner.port(), 8799)

    def test_single_instance_pid(self):
        with tempfile.TemporaryDirectory() as d:
            self.assertTrue(autostart_runner._claim_pid(d))
            self.assertEqual(autostart_runner.read_pid(d), os.getpid())
            with mock.patch.object(autostart_runner.os, "getpid", return_value=os.getpid() + 100000):
                self.assertFalse(autostart_runner._claim_pid(d))  # 已有存活实例
            autostart_runner._release_pid(d)
            self.assertEqual(autostart_runner.read_pid(d), 0)

    def test_child_python_avoids_pythonw(self):
        with tempfile.TemporaryDirectory() as d:
            pyw = os.path.join(d, "pythonw.exe")
            py = os.path.join(d, "python.exe")
            open(pyw, "w").close()
            open(py, "w").close()
            with mock.patch.object(autostart_runner.sys, "executable", pyw), mock.patch.object(
                autostart_runner.platform_compat, "is_windows", return_value=True
            ):
                self.assertEqual(autostart_runner.child_python(), py)

    def test_backend_online_false_on_free_port(self):
        self.assertFalse(autostart_runner.backend_online(1))

    def test_child_backoff(self):
        with tempfile.TemporaryDirectory() as d, mock.patch.dict(os.environ, {"CSM_ASSISTANT_DATA": d}):
            c = autostart_runner.Child("x", [sys.executable, "-c", "import sys; sys.exit(3)"], d)
            c.start(dict(os.environ))
            c.proc.wait(5)
            c.reap()
            self.assertEqual(c.fails, 1)
            self.assertGreater(c.next_start, time.time() + 5)  # 快速崩溃 → 退避
            c.started_at = time.time() - 700
            c.proc = mock.Mock(poll=lambda: 0, returncode=0)
            c.reap()
            self.assertEqual(c.fails, 0)  # 稳定运行过 10 分钟 → 退避清零

    def test_child_env_marks_autostart(self):
        with mock.patch.dict(os.environ, {"CSM_NOTIFY_URL": "http://127.0.0.1:1/notify"}):
            env = autostart_runner.child_env()
        self.assertEqual(env["CSM_AUTOSTART_CHILD"], "1")
        self.assertNotIn("CSM_NOTIFY_URL", env)


class NotifyFallbackTests(unittest.TestCase):
    def test_no_fallback_outside_autostart(self):
        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("CSM_NOTIFY_URL", None)
            os.environ.pop("CSM_AUTOSTART_CHILD", None)
            with mock.patch.object(platform_compat, "_macos_notify") as mn:
                self.assertFalse(platform_compat.emit_notification("t", "b"))
                mn.assert_not_called()

    def test_windows_fallback_in_autostart_mode(self):
        with mock.patch.dict(os.environ, {"CSM_AUTOSTART_CHILD": "1"}):
            os.environ.pop("CSM_NOTIFY_URL", None)
            with mock.patch.object(platform_compat, "is_macos", return_value=False), mock.patch.object(
                platform_compat, "is_windows", return_value=True
            ), mock.patch.object(platform_compat, "_windows_notify", return_value=True) as wn:
                self.assertTrue(platform_compat.emit_notification("标题", "内容"))
                wn.assert_called_once_with("标题", "内容", speak=False)

    def test_fallback_in_autostart_mode(self):
        with mock.patch.dict(os.environ, {"CSM_AUTOSTART_CHILD": "1"}):
            os.environ.pop("CSM_NOTIFY_URL", None)
            with mock.patch.object(platform_compat, "is_macos", return_value=True), mock.patch.object(
                platform_compat, "_macos_notify", return_value=True
            ) as mn:
                self.assertTrue(platform_compat.emit_notification("标题", "内容"))
                mn.assert_called_once()


if __name__ == "__main__":
    unittest.main()
