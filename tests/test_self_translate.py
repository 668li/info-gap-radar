#!/usr/bin/env python3
"""
tests/test_self_translate.py — AI 自译机制化回归（2026-09-30 内化）

锁定：plan 只取近窗口内未翻译的外文标题（新→旧、上限生效、纯中文不进队列）；
apply 幂等回填（已有缓存不覆盖、空值对拒收）。
零依赖：stdlib unittest；DB 用临时库，绝不碰 radar_live.db。
"""
from __future__ import annotations

import os
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))

from db import init_db, get_connection, PROFILE_DEFAULT  # noqa: E402
import self_translate  # noqa: E402


def _mk(conn, title: str, created: str):
    conn.execute(
        "INSERT INTO t_topic (profile_id, title, created_at) VALUES (?, ?, ?)",
        (PROFILE_DEFAULT, title, created),
    )


def _iso_now(offset_hours: float = 0) -> str:
    """相对当前 UTC 的 ISO 串——种子时间不得硬编码（2026-09-30 硬编码在
    days=2 相对窗口上，10-02 CN16:00 准时引爆：0 != 3）。"""
    from datetime import datetime, timedelta, timezone
    dt = datetime.now(timezone.utc) - timedelta(hours=offset_hours)
    return dt.strftime("%Y-%m-%dT%H:%M:%S.000Z")


class TestSelfTranslate(unittest.TestCase):
    def setUp(self):
        self.path = tempfile.mktemp(suffix=".db")
        init_db(self.path)
        self.conn = get_connection(self.path)

    def tearDown(self):
        self.conn.close()
        if os.path.exists(self.path):
            os.remove(self.path)

    def test_plan_recent_uncached_foreign_only(self):
        _mk(self.conn, "Russian TG line item", _iso_now(1))
        _mk(self.conn, "纯中文标题不需要翻译", _iso_now(2))
        _mk(self.conn, "Old foreign item", _iso_now(24 * 30))  # 窗口外
        cached = "Cached english title"
        _mk(self.conn, cached, _iso_now(3))
        self.conn.execute("INSERT INTO t_translation(src, dst) VALUES (?, ?)",
                          (cached, "已有缓存的英文标题"))
        self.conn.commit()
        out = self_translate.plan(self.conn, limit=10, days=2)
        self.assertEqual(out, ["Russian TG line item"])

    def test_plan_limit(self):
        for i in range(8):
            _mk(self.conn, f"foreign title {i}", _iso_now(i + 1))
        self.conn.commit()
        self.assertEqual(len(self_translate.plan(self.conn, limit=3, days=2)), 3)

    def test_apply_idempotent_and_counts(self):
        n1 = self_translate.apply(self.conn, {"Hello world": "你好世界", "": "空key拒收"})
        self.assertEqual(n1, 1, "空 key 对拒收")
        n2 = self_translate.apply(self.conn, {"Hello world": "第二次不覆盖"})
        self.assertEqual(n2, 0, "已有缓存幂等跳过")
        row = self.conn.execute(
            "SELECT dst FROM t_translation WHERE src='Hello world'").fetchone()
        self.assertEqual(row["dst"], "你好世界")


class TestNeedsTranslateRatio(unittest.TestCase):
    """purify._needs_translate 占比分母只算字母（2026-10-01 修正）：
    中文为主的混排标题（空格/数字稀释占比）曾被误判待翻译，
    污染自译队列——实证「ChatGPT Pro 200 补偿的 62500 Credits 到账了」。"""

    def test_mixed_cn_title_not_queued(self):
        from purify import _needs_translate
        self.assertFalse(_needs_translate("ChatGPT Pro 200 补偿的 62500 Credits 到账了"))
        self.assertFalse(_needs_translate("智谱双节注册礼：实名注册 bigmodel.cn 直领 3 亿 GLM tokens"))

    def test_foreign_titles_still_queued(self):
        from purify import _needs_translate
        self.assertTrue(_needs_translate("My experience writing automated tests for a SPA"))
        self.assertTrue(_needs_translate("Ask HN: What are you reading?"))
        self.assertFalse(_needs_translate(""))
        self.assertFalse(_needs_translate("纯中文标题没有外文"))


if __name__ == "__main__":
    unittest.main()
