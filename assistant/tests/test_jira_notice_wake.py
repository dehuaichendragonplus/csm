"""收到 Jira 工作通知时应立即唤醒「我的 Jira」刷新，而不是干等 5 分钟轮询。"""
import json
import os
import sys
import tempfile
import unittest

os.environ.setdefault("CSM_ASSISTANT_DATA", tempfile.mkdtemp())
sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "dashboard")))
import refine  # noqa: E402

JIRA_EVT = {"chat": "工作通知:北京天龙互娱科技有限公司", "sender": "工具人小龙",
            "content": "# JIRA  ISSUE_CREATED\n\n## [BUB3-112](https://jira.dragonplus.vip/browse/BUB3-112) 战令"}
PLAIN_EVT = {"chat": "BubbleWord3 内部群", "sender": "郭超", "content": "最新包"}


class JiraNoticeWakeTest(unittest.TestCase):
    def setUp(self):
        fd, self.path = tempfile.mkstemp(suffix=".jsonl")
        os.close(fd)

    def tearDown(self):
        os.remove(self.path)

    def append(self, *evts):
        with open(self.path, "a", encoding="utf-8") as f:
            for e in evts:
                f.write(json.dumps(e, ensure_ascii=False) + "\n")

    def test_first_call_only_records_offset(self):
        self.append(JIRA_EVT)
        found, off = refine.scan_new_jira_notices(self.path, None)
        self.assertFalse(found)  # 启动时的历史通知不触发
        self.assertEqual(off, os.path.getsize(self.path))

    def test_new_jira_notice_detected(self):
        _, off = refine.scan_new_jira_notices(self.path, None)
        self.append(PLAIN_EVT, JIRA_EVT)
        found, off2 = refine.scan_new_jira_notices(self.path, off)
        self.assertTrue(found)
        found, _ = refine.scan_new_jira_notices(self.path, off2)
        self.assertFalse(found)  # 同一条不重复触发

    def test_plain_message_not_detected(self):
        _, off = refine.scan_new_jira_notices(self.path, None)
        self.append(PLAIN_EVT)
        self.assertFalse(refine.scan_new_jira_notices(self.path, off)[0])

    def test_partial_line_waits_for_completion(self):
        _, off = refine.scan_new_jira_notices(self.path, None)
        line = json.dumps(JIRA_EVT, ensure_ascii=False)
        with open(self.path, "a", encoding="utf-8") as f:
            f.write(line[:20])
        found, off2 = refine.scan_new_jira_notices(self.path, off)
        self.assertFalse(found)
        self.assertEqual(off2, off)
        with open(self.path, "a", encoding="utf-8") as f:
            f.write(line[20:] + "\n")
        self.assertTrue(refine.scan_new_jira_notices(self.path, off2)[0])

    def test_truncated_file_resets(self):
        self.append(*[PLAIN_EVT] * 6)
        _, off = refine.scan_new_jira_notices(self.path, None)
        open(self.path, "w").close()
        self.append(JIRA_EVT)
        self.assertTrue(refine.scan_new_jira_notices(self.path, off)[0])

    def test_missing_file(self):
        self.assertEqual(refine.scan_new_jira_notices(self.path + ".nope", 5), (False, 0))


if __name__ == "__main__":
    unittest.main()
