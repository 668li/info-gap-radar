"""WEB_PAGE_WATCH（官方页盯梢）单元测试：extract/fingerprint/基线状态机。"""

import os
import sqlite3
import sys
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "scripts"))

import fetcher


class TestPageWatchExtract(unittest.TestCase):
    def test_strips_tags_and_scripts(self):
        html = "<html><head><style>.a{color:red}</style></head><body>" \
               "<script>var x=1;</script><h1>智谱 GLM 活动</h1><p>免费 token</p></body></html>"
        text = fetcher.page_watch_extract(html)
        self.assertIn("智谱 GLM 活动", text)
        self.assertIn("免费 token", text)
        self.assertNotIn("var x=1", text)
        self.assertNotIn("color:red", text)
        self.assertNotIn("<", text)

    def test_unescapes_entities(self):
        self.assertIn("免费&额度", fetcher.page_watch_extract("<p>免费&amp;额度</p>"))


class TestPageWatchFingerprint(unittest.TestCase):
    def test_whitespace_and_timestamp_insensitive(self):
        a = "活动时间 2026-09-25 10:30 开始 免费领取"
        b = "活动时间2026-10-01 23:59开始\n\t免费  领取"
        self.assertEqual(fetcher.page_watch_fingerprint(a), fetcher.page_watch_fingerprint(b))

    def test_content_change_detected(self):
        a = fetcher.page_watch_fingerprint("新用户礼包 500万 Token")
        b = fetcher.page_watch_fingerprint("新用户礼包 800万 Token")
        self.assertNotEqual(a, b)


class TestPageWatchBaseline(unittest.TestCase):
    def setUp(self):
        self.conn = sqlite3.connect(":memory:")
        self.conn.execute(
            "CREATE TABLE t_runtime_config (profile_id TEXT, config_key TEXT, "
            "config_value TEXT, updated_at TEXT, PRIMARY KEY (profile_id, config_key))"
        )

    def _state(self, fp: str) -> str:
        return fetcher._pw_baseline_state(self.conn, "default", "page_watch_baseline_1", fp)

    def test_first_run_stores_baseline(self):
        self.assertEqual(self._state("aaa"), "baseline")

    def test_unchanged_detected(self):
        self._state("aaa")
        self.assertEqual(self._state("aaa"), "unchanged")

    def test_change_detected(self):
        self._state("aaa")
        self.assertEqual(self._state("bbb"), "changed")


if __name__ == "__main__":
    unittest.main()
