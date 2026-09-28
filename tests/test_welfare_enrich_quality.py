#!/usr/bin/env python3
"""
tests/test_welfare_enrich_quality.py — 富化「可领」语义收紧（2026-09-28 第七轮）

事故：2026-09-28 早盘 15 条富化里 8 条假「可领」——新闻/噪声页正文必有链接，
`has_valid_info = bool(links or ...)` 把「页面里有链接」当「能领」（#990 千禧年
数学新闻拿 ✅、howto=图片链接/YouTube/kaggle.com/cookies）。宪法 §〇.3 的
「✅富化确认」语义被腐蚀。

收紧规则（_decide_status）：
  已领完（claimed_out） > 可领（has_claim_path：动作句 或 兑换码） > 信息不足。
  纯链接/纯有效期/纯限制 ≠ 领取路径。媒体图片链接不算领取链接（extract_links 过滤）。
"""
from __future__ import annotations

import os
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))

import welfare_enrich  # noqa: E402


class TestExtractLinksMediaFilter(unittest.TestCase):
    def test_media_links_dropped(self):
        body = ("看图 https://s3.example.com/a/1.png!720 和 https://img.example.com/2.gif"
                " 以及 https://x.com/claim")
        links = welfare_enrich.extract_links(body)
        self.assertEqual(links, ["https://x.com/claim"],
                         "图片/媒体链接不得充当领取链接")

    def test_media_with_query_dropped(self):
        body = "https://cdn.example.com/pic.webp?v=2 https://y.example.com/go"
        self.assertEqual(welfare_enrich.extract_links(body),
                         ["https://y.example.com/go"])


class TestDecideStatus(unittest.TestCase):
    def test_news_body_is_insufficient(self):
        # #990 原型：新闻正文有链接、无任何领取动作句 → 不得「可领」
        body = ("OpenAI 宣布攻克千禧年难题。参与工作的 Agent 数量达到约 1 万个。"
                "他们使用过多个模型，包括 Claude 和 Codex。"
                "详情见 https://news.example.com/article")
        ex = welfare_enrich.extract_welfare(body)
        self.assertFalse(ex["has_claim_path"])
        self.assertEqual(welfare_enrich._decide_status(ex), "信息不足")

    def test_empty_howto_is_insufficient(self):
        # #1740 原型：howto 为空也曾写「可领」
        ex = welfare_enrich.extract_welfare("有人遇到这种情况吗？求助。")
        self.assertEqual(welfare_enrich._decide_status(ex), "信息不足")

    def test_real_wool_with_action_sentence_is_claimable(self):
        body = ("打开 App 找到活动中心即可领取，活动时间 2026/7/20 至 2026/9/30。"
                "领取链接: https://cloud.example.com/activity")
        ex = welfare_enrich.extract_welfare(body)
        self.assertTrue(ex["has_claim_path"])
        self.assertEqual(welfare_enrich._decide_status(ex), "可领")

    def test_code_only_is_claim_path(self):
        body = "本期福利口令：ABC123，在兑换页输入即可。"
        ex = welfare_enrich.extract_welfare(body)
        self.assertTrue(ex["has_claim_path"], "兑换码本身就是领取路径")
        self.assertEqual(welfare_enrich._decide_status(ex), "可领")

    def test_expiry_only_is_insufficient(self):
        body = "活动到 9 月 30 日结束，详情见 https://news.example.com/x"
        ex = welfare_enrich.extract_welfare(body)
        self.assertEqual(welfare_enrich._decide_status(ex), "信息不足",
                         "纯有效期/链接不算领取路径")

    def test_claimed_out_wins(self):
        body = "已领完，下次早点来。领取链接: https://x.example.com/a"
        ex = welfare_enrich.extract_welfare(body)
        self.assertEqual(welfare_enrich._decide_status(ex), "已领完")


if __name__ == "__main__":
    unittest.main()
