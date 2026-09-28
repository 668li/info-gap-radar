#!/usr/bin/env python3
"""
tests/test_feed_probe.py — 转正「可抓性实证」回归测试

背景（有史可证）：_promote 原先硬编码 source_type='HTML_LIST'，而本环境 HTML_LIST
整类 0 产出——历史自动转正的 2 个源（MiniMax/Kimi）全部沦为死源并被 PAUSE。
现在转正前必须 probe_feed 探到**可用**的 RSS/Atom（有根标签且有条目）才放行。

本测试只锁纯逻辑 _classify_feed（离线、确定性）：
  - 有根标签且有条目 → RSS/ATOM
  - 只有壳没条目 → None（抓来是空的，等于死源）
  - HTML 页面/JSON/空 → None
probe_feed 的网络部分由 _live_probe.py 手动实测，不进 CI（沙箱网络不确定）。
"""
from __future__ import annotations

import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))

import discovery  # noqa: E402

cf = discovery._classify_feed

RSS_OK = """<?xml version="1.0"?><rss version="2.0"><channel>
<title>Blog</title><item><title>Post A</title><link>http://x/a</link></item></channel></rss>"""
ATOM_OK = """<?xml version="1.0"?><feed xmlns="http://www.w3.org/2005/Atom">
<title>Blog</title><entry><title>Post A</title></entry></feed>"""
RDF_OK = """<?xml version="1.0"?><rdf:RDF xmlns:rdf="..."><channel><title>t</title></channel>
<item><title>a</title></item></rdf:RDF>"""
RSS_EMPTY = """<?xml version="1.0"?><rss version="2.0"><channel><title>Blog</title></channel></rss>"""
ATOM_EMPTY = """<?xml version="1.0"?><feed xmlns="http://www.w3.org/2005/Atom"><title>B</title></feed>"""
HTML = "<!DOCTYPE html><html><head><title>Home</title></head><body><h1>hi</h1></body></html>"
JSON = '{"items":[{"title":"a"}]}'


class TestClassifyFeed(unittest.TestCase):
    def test_valid_feeds(self):
        self.assertEqual(cf(RSS_OK), "RSS")
        self.assertEqual(cf(ATOM_OK), "ATOM")
        self.assertEqual(cf(RDF_OK), "RSS")

    def test_shell_without_entries_rejected(self):
        # 只有壳没条目 → 抓来是空的，不能当活源转正
        self.assertIsNone(cf(RSS_EMPTY))
        self.assertIsNone(cf(ATOM_EMPTY))

    def test_non_feed_rejected(self):
        for bad in (HTML, JSON, "", None, "   ", "<h1>rss</h1>"):
            self.assertIsNone(cf(bad), repr(bad)[:40])

    def test_atom_priority_over_rss_marker(self):
        # 同时含 <feed>+<entry> 与字符串 rss → 判 ATOM（更精确的根标签优先）
        mixed = '<?xml version="1.0"?><feed><link href="/rss"/><entry><title>a</title></entry></feed>'
        self.assertEqual(cf(mixed), "ATOM")


class TestPromoteUsesProbedType(unittest.TestCase):
    """回归锁定：_promote 不得再硬编码 HTML_LIST。"""

    def test_no_hardcoded_html_list(self):
        src = (ROOT / "scripts" / "discovery.py").read_text(encoding="utf-8")
        # _promote 的 INSERT 语句里不应再出现 'HTML_LIST' 字面量
        self.assertNotIn("'HTML_LIST', 'general'", src)
        self.assertIn("source_type: str = \"RSS\"", src)

    def test_promote_signature(self):
        import inspect
        sig = inspect.signature(discovery._promote)
        self.assertIn("source_type", sig.parameters)
        self.assertIn("feed_url", sig.parameters)


if __name__ == "__main__":
    unittest.main(verbosity=2)
