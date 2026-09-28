"""
tests/test_intel_adapter.py — X榜单情报页适配器（INTEL_LIST）回归（2026-09-25 接入）

覆盖 parse_intel_list：条目抽取（标题/领取链接/摘要/类型话题标签）、
源级筛选标准（类型[涨价/停服/提醒]不收、话题[课程学习]不收）、
领取链接优先非 X 外链、X 原推兜底。

零依赖：离线 HTML fixture，不发网络请求。
"""
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))

import fetcher  # noqa: E402

_FIXTURE = """
<html><body>
<div class="it-row" id="it-1" data-tag="送额度" data-topics="AI 模型,Agent">
  <a class="it-ttl" href="https://x.com/someone/status/1">注册Meta Muse并填邀请码送10亿词元</a>
  <p class="it-sum">通过远端浏览器访问链接注册Muse，输入邀请码即可获得10亿token</p>
  <a href="https://gemini.google.com/muse">去领取</a>
</div>
<div class="it-row" id="it-2" data-tag="限免" data-topics="效率工具">
  <a class="it-ttl" href="https://x.com/someone/status/2">某PDF工具限时免领</a>
  <p class="it-sum">官网直接下载</p>
</div>
<div class="it-row" id="it-3" data-tag="涨价" data-topics="API 额度">
  <a class="it-ttl" href="https://x.com/someone/status/3">某API涨价20%</a>
  <p class="it-sum">调价公告</p>
</div>
<div class="it-row" id="it-4" data-tag="免费" data-topics="课程学习">
  <a class="it-ttl" href="https://x.com/someone/status/4">AI入门课限时免费</a>
  <p class="it-sum">课程领取</p>
</div>
<div class="it-row" id="it-5" data-tag="停服" data-topics="云服务">
  <a class="it-ttl" href="https://x.com/someone/status/5">某平台宣布停运</a>
  <p class="it-sum">12月24日停止</p>
</div>
</body></html>
"""


class TestIntelAdapter(unittest.TestCase):
    def test_extracts_items_with_claim_link(self):
        items = fetcher.parse_intel_list(_FIXTURE, "https://xbangdan.com/intel/")
        # it-3 涨价 / it-4 课程学习 / it-5 停服 应全部丢弃
        self.assertEqual(len(items), 2)
        first = items[0]
        self.assertIn("Muse", first["title"])
        # 领取链接优先非 X 外链（gemini.google.com 而非 x.com 原推）
        self.assertEqual(first["url"], "https://gemini.google.com/muse")
        self.assertIn("[送额度|", first["summary"])

    def test_claim_fallback_to_x_permalink(self):
        items = fetcher.parse_intel_list(_FIXTURE, "https://xbangdan.com/intel/")
        second = items[1]
        # 无领取外链 → 回退 X 原推（保证出处闸有出处）
        self.assertEqual(second["url"], "https://x.com/someone/status/2")

    def test_max_items_cap(self):
        many = _FIXTURE.replace('</body>', ''.join(
            f'<div class="it-row" data-tag="免费" data-topics="AI 模型">'
            f'<a class="it-ttl" href="https://x.com/a/status/{i}">条目{i}</a>'
            f'<p class="it-sum">s</p></div>' for i in range(20)) + '</body>')
        items = fetcher.parse_intel_list(many, "https://xbangdan.com/intel/", max_items=5)
        self.assertEqual(len(items), 5)


if __name__ == "__main__":
    unittest.main()
