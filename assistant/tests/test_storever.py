"""线上包版本号：App Store / Google Play 公开页面"""
import json
import os
import tempfile
import unittest
import urllib.error
from unittest import mock

import test_inplace_mode  # noqa: F401  先设好 sys.path
import feeds
import storever

PLAY = '<div>Updated on</div><div class="x">Dec 23, 2026</div> x,["1.0.4"],[[["1.0.5"]],[[[34]]]'
APPLE = json.dumps({"results": [{"version": "1.0.8", "currentVersionReleaseDate": "2026-12-22T14:32:41Z", "trackViewUrl": "https://a"}]})


class TestStoreVersion(unittest.TestCase):
    def setUp(self):
        self.pages = {}
        self.file = os.path.join(tempfile.mkdtemp(), "s.json")
        for p in (mock.patch.object(storever, "CACHE_FILE", self.file), mock.patch.object(storever, "_cache", None),
                  mock.patch.object(storever, "_next_try", {}), mock.patch.object(storever, "_busy", set()),
                  mock.patch.object(storever, "_http", self.http), mock.patch.dict(feeds.BUNDLE_ID_TO_PROJECT, {"com.x.p": "P"}, clear=True)):
            p.start()
            self.addCleanup(p.stop)

    def http(self, url):
        store = "play" if "play.google" in url else "apple"
        c = url[-2:].lower()
        r = self.pages.get((store, c), self.pages.get(store))
        if isinstance(r, Exception):
            raise r
        return r

    def gone(self):
        e = urllib.error.HTTPError("u", 404, "x", {}, None)
        self.addCleanup(e.close)
        return e

    def get(self):
        with storever.lock:
            storever._next_try["P"] = float("inf")       # 只读缓存，不起后台线程
        return {x["platform"]: x for x in storever.of_project("P")}

    def test_both_stores(self):
        self.pages = {"play": PLAY, "apple": APPLE}
        storever.refresh("P", "com.x.p")
        r = self.get()
        self.assertEqual((r["Android"]["version"], r["Android"]["date"]), ("1.0.5", "2026-12-23"))
        self.assertEqual((r["iOS"]["version"], r["iOS"]["date"], r["iOS"]["country"]), ("1.0.8", "2026-12-22", "US"))
        storever._cache = None
        self.assertEqual(self.get()["iOS"]["version"], "1.0.8", "重启后先用磁盘缓存")

    def test_soft_launch_country_and_not_listed(self):
        self.pages = {"play": self.gone(), "apple": '{"results": []}', ("apple", "ph"): APPLE}
        storever.refresh("P", "com.x.p")
        r = self.get()
        self.assertTrue(r["Android"]["missing"])
        self.assertEqual(r["iOS"]["country"], "PH")

    def test_error_keeps_last_result_and_is_not_not_listed(self):
        self.pages = {"play": "<html>改版了</html>", "apple": OSError("超时")}
        storever.refresh("P", "com.x.p")
        self.assertEqual(self.get(), {})
        self.pages = {"play": PLAY, "apple": APPLE}
        storever.refresh("P", "com.x.p")
        self.pages = {"play": OSError("超时"), "apple": OSError("超时")}
        storever.refresh("P", "com.x.p")
        self.assertEqual(self.get()["Android"]["version"], "1.0.5")

    def test_refresh_runs_once_in_background(self):
        with mock.patch.object(storever.threading, "Thread") as th:
            for _ in range(3):
                self.assertEqual(storever.of_project("P"), [])
            self.assertEqual(storever.of_project("没有包名的项目"), [])
        th.assert_called_once()


if __name__ == "__main__":
    unittest.main()
