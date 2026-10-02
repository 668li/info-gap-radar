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


class TestExtractLinksJumpFilter(unittest.TestCase):
    def test_a11y_skip_links_dropped(self):
        # #2335 原型：jina 读页把无障碍跳转渲染成 markdown，锚点/根 URL
        # 顶掉了真实领取页，howto 三条全是 Skip to
        body = ("[Skip to main content](https://www.anthropic.com/open-source#main-content)"
                "[Skip to footer](https://www.anthropic.com/open-source#footer)"
                "[](https://www.anthropic.com/)"
                "领取链接: https://console.anthropic.com/")
        self.assertEqual(welfare_enrich.extract_links(body),
                         ["https://console.anthropic.com/"])

    def test_anchor_only_url_dropped(self):
        body = "https://example.com/#pricing 去 https://example.com/act"
        self.assertEqual(welfare_enrich.extract_links(body),
                         ["https://example.com/act"])

    def test_normal_fragment_link_kept(self):
        body = "领取 https://example.com/claim#step2"
        self.assertEqual(welfare_enrich.extract_links(body),
                         ["https://example.com/claim#step2"])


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


class TestBuildHowtoNoiseGate(unittest.TestCase):
    """ADR 0014 FR-005：新闻导语句不进 howto、引流句整个否决。
    错站样本实证：#232 howto=PANews 报道正文；#664 howto=快跑AI 引流广告。"""

    def test_news_lead_sentence_dropped(self):
        body = ("PANews 8月31日消息，据泰国媒体Thaiger报道，官方已向注册用户开放。"
                "登录控制台即可领取100元券。")
        howto = welfare_enrich.build_howto(body, [], [])
        self.assertIsNotNone(howto)
        first_line = howto.splitlines()[0] if howto else ""
        self.assertNotIn("PANews", first_line, "新闻导语不得作 howto 首行")
        self.assertIn("领取", first_line)

    def test_ad_body_rejected(self):
        body = "低价稳定中转机场，可开票，需要的私聊，长期服务。"
        self.assertIsNone(welfare_enrich.build_howto(body, [], []),
                          "引流广告正文不得产出 howto")


class TestWriteStatusGate(unittest.TestCase):
    """ADR 0004 收口（2026-09-28 判决）：ai_search 人工口等未实抓正文不得直写「可领」。

    run() 唯一写库点经 _write_status：正文为空/缺失一律「信息不足」留待核验；
    实抓正文路径（probe/jina）判定照旧。"""

    def test_title_only_never_claimable(self):
        # ai_search ingest 的标题/摘要文本（未实抓正文）就算满是领取词/兑换码也不得「可领」
        title_like = "学生认证免费领取 50 元代金券，注册即送，兑换码 ABCD1234"
        ex = welfare_enrich.extract_welfare(title_like)
        self.assertEqual(welfare_enrich._decide_status(ex), "可领",
                         "前置：该文本若被当正文用本会判可领——收口闸必须拦住")
        for empty in ("", None, "   \n  "):
            self.assertEqual(welfare_enrich._write_status(empty, ex), "信息不足")

    def test_real_body_still_decides(self):
        # 实抓正文不受收口影响：与 _decide_status 判定一致
        body = ("打开 App 找到活动中心即可领取，活动时间 2026/7/20 至 2026/9/30。"
                "领取链接: https://cloud.example.com/activity")
        ex = welfare_enrich.extract_welfare(body)
        self.assertEqual(welfare_enrich._write_status(body, ex),
                         welfare_enrich._decide_status(ex))
        self.assertEqual(welfare_enrich._write_status(body, ex), "可领")


if __name__ == "__main__":
    unittest.main()
