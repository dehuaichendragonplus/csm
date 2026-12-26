"""测试隔离：必须是 unittest discover 最先导入的模块（文件名 test__ 排在所有 test_x 之前）。

dashboard 里很多模块在导入时就把数据目录算成模块常量（workprofile.USER_FILE、refine.STORE……）。
如果某个测试先 import 了它们，后面的测试再设 CSM_ASSISTANT_DATA 就不起作用，测试会直接读写
本机真实数据——2026-12-26 查实：全量跑测试会把真实 workprofile.json 的 confirmed_at 清空，
导致每次重启都弹「首次引导」要求重新确认工作画像。
这里在任何业务模块被导入之前，把所有数据目录强制指到临时目录（覆盖从 CSM 后台继承来的值）。
"""
import os
import tempfile
import unittest

_TMP = tempfile.mkdtemp(prefix="csm-test-data-")
os.environ["CSM_ASSISTANT_DATA"] = _TMP
os.environ["DINGTALK_GATEWAY_DATA"] = os.path.join(_TMP, "gateway")
for _k in ("CSM_AUTOSTART_CHILD", "CSM_ASSISTANT_PORT"):
    os.environ.pop(_k, None)

_REAL = os.path.join(os.path.expanduser("~"), "Library", "Application Support", "CSM")


class IsolationTests(unittest.TestCase):
    def test_data_dir_is_temporary(self):
        import sys

        sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "dashboard"))
        import platform_compat

        d = platform_compat.default_data_dir()
        self.assertFalse(d.startswith(_REAL), d)
