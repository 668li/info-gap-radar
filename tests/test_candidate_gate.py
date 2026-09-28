#!/usr/bin/env python3
"""
tests/test_candidate_gate.py — L4 候选转正闸门回归测试

真实漏洞背景：自动转正原先只看 discover_count / signal_hits / relevance，
一个课程站或游戏站被外链两次就能变成**常驻信源**，此后天天灌垃圾——而用户
已明确「游戏和课程都不要」。提纯层硬剔除只能事后逐条沉底，治不了源头。
candidate_gate 把 L2 护栏 + L1 评分前移到入口。

核心保证：
1. 课程/游戏娱乐类站名 → 拦（hard_drop），且原因可审计。
2. 游戏板块/游戏股（投资信号，用户要求保留）→ 放行。
3. 娱乐八卦噪声站 → 拦（low_score）。
4. AI/开源/免费资源类站 → 放行，且分数 ≥ CANDIDATE_MIN_SCORE。
5. 闸门与主线提纯共用同一把尺子（score_core.score_candidate 逐值一致）。

零依赖：stdlib unittest。
"""
from __future__ import annotations

import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))

import discovery  # noqa: E402
import guards  # noqa: E402
import score_core  # noqa: E402

gate = discovery.candidate_gate
MIN = score_core.CANDIDATE_MIN_SCORE


class TestHardDropAtGate(unittest.TestCase):
    DROP = [
        "Udemy 免费课程分享站",
        "Python 网课合集",
        "Coursera 公开课导航",
        "free game download hub",
        "游戏攻略大全",
        "手游折扣平台",
        "AI bootcamp 训练营",
    ]

    def test_dropped(self):
        for name in self.DROP:
            ok, why, sc = gate(name)
            self.assertFalse(ok, f"应拦却放行: {name}")
            self.assertTrue(why.startswith("hard_drop"), f"{name} → {why}")

    def test_game_sector_investment_kept(self):
        # 用户明确要求：游戏板块/游戏股属投资信号，必须保留
        for name in ("游戏板块领涨行情追踪", "A股游戏股研报库", "游戏产业投融资数据库"):
            ok, why, sc = gate(name)
            self.assertTrue(ok, f"投资类游戏信号被误杀: {name} ({why})")


class TestScoreGate(unittest.TestCase):
    def test_noise_site_rejected(self):
        for name in ("明星八卦爆料站", "综艺票房排行榜", "球员转会比分速报"):
            ok, why, sc = gate(name)
            self.assertFalse(ok, f"噪声站应拦: {name}")
            self.assertTrue(why.startswith("low_score"), f"{name} → {why}")

    def test_relevant_site_passes(self):
        for name in ("开源大模型周报", "免费 API 聚合导航", "AI 算力价格监测", "半导体产业链数据"):
            ok, why, sc = gate(name)
            self.assertTrue(ok, f"相关站被误拦: {name} ({why})")
            self.assertGreaterEqual(sc, MIN)

    def test_neutral_site_at_threshold(self):
        # 无信号词也无噪声 → 中性基线 40+10(is_new)=50，刚好达标（保守：不误杀）
        ok, why, sc = gate("某地天气数据服务")
        self.assertEqual(sc, MIN)
        self.assertTrue(ok)


class TestSharesSameRuler(unittest.TestCase):
    """闸门分数必须来自 L1 单点真相，不许有私有算法。"""

    CASES = ("开源大模型周报", "免费 API 聚合导航", "某地天气数据服务", "AI 算力价格监测")

    def test_score_identical_to_core(self):
        for name in self.CASES:
            ctx = guards.ItemCtx(title=name, sname=name, cat_id=None, is_new=True)
            guards.run_guards(ctx, [])
            want = score_core.score_candidate(name, name, is_welfare=ctx.is_welfare)
            _ok, _why, got = gate(name)
            self.assertEqual(got, want, name)

    def test_score_candidate_is_score_item_with_is_new(self):
        for name in self.CASES:
            self.assertEqual(
                score_core.score_candidate(name, name),
                score_core.score_item(name, name, is_new=True, is_welfare=False),
            )


if __name__ == "__main__":
    unittest.main(verbosity=2)
