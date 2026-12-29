# -*- coding: utf-8 -*-
import os
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
import monitor_dws  # noqa: E402


class ClaimPidTest(unittest.TestCase):
    def test_takes_over_only_when_registered_process_is_gone(self):
        with tempfile.TemporaryDirectory() as tmp, mock.patch.object(monitor_dws, "LOG_DIR", tmp):
            path = os.path.join(tmp, "monitor.pid")
            read = lambda: int(open(path, encoding="utf-8").read())  # noqa: E731
            gone = subprocess.Popen([sys.executable, "-c", ""])
            gone.wait()
            for bad in (str(gone.pid), "乱码"):
                with open(path, "w", encoding="utf-8") as f:
                    f.write(bad)
                monitor_dws.claim_pid()
                self.assertEqual(read(), os.getpid())
            with open(path, "w", encoding="utf-8") as f:
                f.write(str(os.getppid()))  # 登记的还活着就不抢
            monitor_dws.claim_pid()
            self.assertEqual(read(), os.getppid())


if __name__ == "__main__":
    unittest.main()
