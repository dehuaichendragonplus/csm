"""核包工具：在算力机上跑的那份脚本，和总控这边怎么送过去。"""
import io
import os
import plistlib
import struct
import sys
import tempfile
import unittest
import zipfile
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import pkgcheck  # noqa: E402
import triage  # noqa: E402


def so(align):
    head = b"\x7fELF\x02" + b"\0" * 27 + struct.pack("<Q", 64) + b"\0" * 14 + struct.pack("<HH", 56, 1)
    return head.ljust(64, b"\0") + struct.pack("<I", 1) + b"\0" * 44 + struct.pack("<Q", align)


def dex(defined, mentioned):
    """最小的 dex：defined 是带了代码的类，mentioned 只是被提到。"""
    names = defined + mentioned
    s_ids, data = 112, b""
    t_ids = s_ids + 4 * len(names)
    c_defs = t_ids + 4 * len(names)
    base = c_defs + 32 * len(defined)
    offs = []
    for n in names:
        offs.append(base + len(data))
        data += bytes([len(n)]) + n + b"\0"
    head = bytearray(b"dex\n035\0".ljust(112, b"\0"))
    struct.pack_into("<IIII", head, 0x38, len(names), s_ids, len(names), t_ids)
    struct.pack_into("<II", head, 0x60, len(defined), c_defs)
    return bytes(head) + struct.pack(f"<{len(names)}I", *offs) + struct.pack(f"<{len(names)}I", *range(len(names))) + b"".join(struct.pack("<I", i).ljust(32, b"\0") for i in range(len(defined))) + data


class PkgTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = tmp.name

    def pack(self, name, files):
        path = os.path.join(self.dir, name)
        with zipfile.ZipFile(path, "w") as z:
            for k, v in files.items():
                z.writestr(k, v)
        return path

    def ipa(self, name="A_Release.ipa", dev=False, extra=None):
        info = {"CFBundleIdentifier": "com.a.b", "CFBundleShortVersionString": "1.0.8", "CFBundleVersion": "9", "MinimumOSVersion": "13.0"}
        prov = b"0\x82junk" + plistlib.dumps({"Name": "adhoc", "Entitlements": {"get-task-allow": dev}, "ProvisionedDevices": ["x", "y"]}) + b"tail"
        return self.pack(name, {"Payload/A.app/Info.plist": plistlib.dumps(info), "Payload/A.app/embedded.mobileprovision": prov, "Payload/A.app/Data/a.bundle": b"1", "Payload/A.app/Data/Res.version": "2026", **(extra or {})})

    def test_ios(self):
        x = pkgcheck.check(self.ipa(), {"version": "1.0.8", "code": "9"}, self.dir)
        self.assertEqual((x["version"], x["code"], x["bad"], x["look"]), ("1.0.8", "9", [], []))
        self.assertIn("Ad Hoc，2 台设备", "".join(x["facts"]))
        self.assertIn("Res.version=2026", "".join(x["facts"]))
        x = pkgcheck.check(self.ipa(dev=True, extra={"Payload/A.app/Frameworks/IronSource.framework/x": b"1"}), {"code": "10"}, self.dir)
        self.assertEqual(len(x["bad"]), 3, x["bad"])  # 开发签名、ironSource、code 不对

    def android(self, manifest, files, name="A_Release.aab"):
        def run(cmd, **kw):
            return mock.Mock(stdout=manifest if "manifest" in cmd else "Owner: CN=Some One, O=x", stderr="", returncode=0)
        with mock.patch.object(pkgcheck, "newest", lambda p: "/tool"), mock.patch.object(pkgcheck.subprocess, "run", run):
            return pkgcheck.check(self.pack(name, files), {"version": "1.0.8", "package": "com.a.b"}, self.dir)

    def test_android(self):
        mf = '<manifest android:versionCode="9" android:versionName="1.0.8" package="com.a.b"><uses-sdk android:minSdkVersion="28" android:targetSdkVersion="36"/><application android:appCategory="0" android:debuggable="{}"/></manifest>'
        good = {"base/lib/arm64-v8a/a.so": so(16384), "base/lib/armeabi-v7a/a.so": so(4096), "base/dex/classes.dex": dex([b"Lcom/a/B;"], [b"Lcom/ironsource/mediationsdk/IronSource;"]), "x/a.bundle": b"1"}
        x = self.android(mf.format("false"), good)
        self.assertEqual((x["bad"], x["look"], x["target"]), ([], [], "36"))
        x = self.android(mf.format("true"), {**good, "base/lib/arm64-v8a/old.so": so(4096), "base/dex/classes.dex": dex([b"Lcom/a/B;", b"Lcom/ironsource/x;"], [])})
        self.assertEqual(len(x["bad"]), 3, x["bad"])  # 可调试、16 KB、ironSource
        self.assertIn("清单读不出来", self.android("", good)["bad"][0])  # 工具坏了不能当成没问题

    def test_apk_tree_format(self):
        ns = "http://schemas.android.com/apk/res/android:"
        a = pkgcheck.attrs(f'A: {ns}versionCode(0x0101021b)=9\nA: {ns}versionName(0x0101021c)="1.0.8" (Raw: "1.0.8")\nA: package="com.a.b" (Raw: "com.a.b")\nA: {ns}debuggable(0x0101000f)=true\nA: {ns}appCategory(0x01010545)=0\n')
        self.assertEqual((a["versionCode"], a["versionName"], a["package"], a["debuggable"], a["appCategory"], a["isGame"]), ("9", "1.0.8", "com.a.b", "true", "0", ""))

    def test_expired_link_and_old_package(self):
        page = os.path.join(self.dir, "x.ipa")
        with open(page, "w") as f:
            f.write("<html>403</html>")
        self.assertIn("下载码可能过期", pkgcheck.check(page, {}, self.dir)["bad"][0])
        src = self.ipa()

        def fetch(url, path):
            with open(src, "rb") as a, open(path, "wb") as b:
                b.write(a.read())
            return "", pkgcheck.datetime(2026, 12, 31, 7, 0)
        with mock.patch.object(pkgcheck, "fetch", fetch):
            x = pkgcheck.check("https://h/A_Release.ipa?t=SECRET", {"since": "2026-12-31 16:10:00"}, self.dir)
        self.assertIn("比这次构建早", x["bad"][0])
        self.assertNotIn("SECRET", pkgcheck.report([x]))
        self.assertEqual([n for n in os.listdir(self.dir) if n.startswith("tmp")], [])  # 核完不留几百 MB

    def test_fetch_hides_code(self):
        seen = {}

        def run(cmd, input="", **kw):
            seen.update(cmd=cmd, input=input)
            return mock.Mock(returncode=22, stderr="curl: (22) https://h/a.apk?t=SECRET 403")
        with mock.patch.object(pkgcheck.subprocess, "run", run):
            err, _ = pkgcheck.fetch("https://h/a.apk?t=SECRET", os.path.join(self.dir, "a.apk"))
        self.assertNotIn("SECRET", err + " ".join(seen["cmd"]))
        self.assertIn("SECRET", seen["input"])
        for bad in ("http://h/a.apk", 'https://h/a"\noutput = "/etc/x', "file:///etc/passwd"):
            self.assertIn("只收 https", pkgcheck.fetch(bad, "x")[0])

    def test_report_starts_with_verdict(self):
        a, b = ({"name": n, "bad": [], "look": [], "facts": ["f"], "version": "1.0.8", "code": c} for n, c in (("a", "9"), ("b", "8")))
        self.assertTrue(pkgcheck.report([a]).startswith("结论：1 个包，没发现问题"))
        self.assertIn("不一致", pkgcheck.report([a, b]))
        self.assertTrue(pkgcheck.report([{**a, "bad": ["坏"]}, b]).startswith("结论：2 个包，1 个有问题：a"))


class SendTest(unittest.TestCase):
    def test_link_goes_through_stdin_only(self):
        def run(cmd, input="", **kw):
            self.cmd, self.input = cmd, input
            return mock.Mock(returncode=1, stdout="结论：1 个包，1 个有问题：a\n", stderr="")
        code, text = triage.check_packages(["https://h/a.apk?t=SECRET"], {"code": "9", "since": ""}, run)
        self.assertEqual((code, text), (1, "结论：1 个包，1 个有问题：a"))
        self.assertNotIn("SECRET", " ".join(self.cmd))
        self.assertIn("SECRET", self.input.split("\n")[0])

    def test_not_checked_is_not_passed(self):
        for ps in (mock.Mock(returncode=255, stdout="", stderr="连不上"), mock.Mock(returncode=0, stdout="", stderr="")):
            code, text = triage.check_packages(["/a.apk"], {}, lambda *a, **k: ps)
            self.assertEqual(code, 2)
            self.assertIn("没核成", text)

    def test_boot_line_runs_the_script(self):
        """ssh 那头的一行引导：先读任务，再执行后面的源码"""
        out = io.StringIO()
        with open(pkgcheck.__file__, encoding="utf-8") as f:
            src = '{"sources": ["/没有这个.apk"]}\n' + f.read()
        with mock.patch.object(sys, "stdin", io.StringIO(src)), mock.patch.object(sys, "stdout", out), mock.patch.object(os, "makedirs"), self.assertRaises(SystemExit) as ex:
            exec(triage.PKG_BOOT, {})
        self.assertEqual(ex.exception.code, 1)
        self.assertIn("没有这个文件", out.getvalue())


if __name__ == "__main__":
    unittest.main()
