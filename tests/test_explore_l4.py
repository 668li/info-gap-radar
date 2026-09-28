#!/usr/bin/env python3
"""
tests/test_explore_l4.py — L4 探索闭环回归测试（Karpathy Verifiability）

核心保证：
1. score_candidate 与主线提纯共用同一把尺子（score_core.score_item 逐值一致）——
   探索不许走"私有评分"，否则探索产出与日常提纯无法比较，正反馈闭环就是自欺。
2. _recent_positive_interactions 只数 save/act、只数窗口内、只数本 profile。
3. compute_intensity 的 L0 修正是**加法且零回归**：
   - 正交互为 0（L0 刚上线的真实现状）→ 决策与旧算法逐字段相同；
   - 正交互 ≥3 → 覆盖低自评，扩量（真实奖励胜过 AI 自评）；
   - 自评低但有 ≥1 正交互 → 从 contract 救回 hold（不掐掉正在起效的探索）；
   - 队列真积压 → 即便正交互高也不硬扩（防灌爆）。

用内存 SQLite 构造最小表，不触碰真实 radar_live.db。零依赖：stdlib unittest + sqlite3。
"""
from __future__ import annotations

import sqlite3
import sys
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))

import explore  # noqa: E402
import score_core  # noqa: E402

TS = "%Y-%m-%dT%H:%M:%S.%fZ"  # 对齐 SQLite strftime('%Y-%m-%dT%H:%M:%fZ')


def ago(days: float) -> str:
    return (datetime.now(timezone.utc) - timedelta(days=days)).strftime(TS)


def make_db() -> sqlite3.Connection:
    c = sqlite3.connect(":memory:")
    c.row_factory = sqlite3.Row
    c.execute("""CREATE TABLE t_explore_task (
        id INTEGER PRIMARY KEY, profile_id TEXT, task_type TEXT, query_text TEXT,
        status TEXT, yield_score REAL, done_at TEXT)""")
    c.execute("""CREATE TABLE t_runtime_config (
        profile_id TEXT, config_key TEXT, config_value TEXT,
        updated_at TEXT DEFAULT '', UNIQUE(profile_id, config_key))""")
    c.execute("""CREATE TABLE t_interaction (
        id INTEGER PRIMARY KEY, profile_id TEXT, topic_id INTEGER,
        legacy_item_id TEXT, event_type TEXT, created_at TEXT)""")
    return c


def add_done(c, yields, days_ago=1.0):
    for y in yields:
        c.execute(
            "INSERT INTO t_explore_task (profile_id, task_type, query_text, status, yield_score, done_at)"
            " VALUES ('default','term','q','done',?,?)", (y, ago(days_ago)))
    c.commit()


def add_pending(c, n):
    for i in range(n):
        c.execute(
            "INSERT INTO t_explore_task (profile_id, task_type, query_text, status)"
            " VALUES ('default','term',?, 'pending')", (f"q{i}",))
    c.commit()


def add_events(c, event_type, n, days_ago=1.0, profile="default"):
    for _ in range(n):
        c.execute(
            "INSERT INTO t_interaction (profile_id, event_type, created_at) VALUES (?,?,?)",
            (profile, event_type, ago(days_ago)))
    c.commit()


class TestScoreCandidateSharesRuler(unittest.TestCase):
    """探索候选必须过主线的同一把可验证尺子。"""

    CASES = [
        ("免费 API 额度上调 100 万 tokens", "public-apis 免费API"),
        ("OpenAI 发布新模型 o5", "OpenAI 博客"),
        ("某明星综艺路透", "TG·科技未来"),
        ("Trae 更新 IDE", "Linux.do 社区"),
        ("", "某普通源"),
    ]

    def test_identical_to_core(self):
        # score_candidate 的默认值（is_new=True / 其余 False）必须与显式传给 core 的一致
        base = {"is_new": True, "is_welfare": False, "is_known": False, "forum_low": False}
        for title, src in self.CASES:
            for flags in ({}, {"is_welfare": True}, {"is_known": True},
                          {"forum_low": True}, {"is_new": False},
                          {"is_welfare": True, "is_known": True, "forum_low": True}):
                want = score_core.score_item(title, src, **{**base, **flags})
                got = explore.score_candidate(title, src, **flags)
                self.assertEqual(got, want, f"{title!r}/{src!r}/{flags}")


class TestRecentPositiveInteractions(unittest.TestCase):
    def setUp(self):
        self.conn = make_db()

    def tearDown(self):
        self.conn.close()

    def test_empty(self):
        self.assertEqual(explore._recent_positive_interactions(self.conn), 0)

    def test_counts_only_strong_positive(self):
        add_events(self.conn, "save", 2)
        add_events(self.conn, "act", 1)
        add_events(self.conn, "impression", 50)   # 曝光不算正交互
        add_events(self.conn, "skip", 9)          # 跳过更不算
        add_events(self.conn, "click", 4)         # click 是弱正，L4 桥不计
        self.assertEqual(explore._recent_positive_interactions(self.conn), 3)

    def test_window_and_profile(self):
        add_events(self.conn, "save", 3, days_ago=30)      # 窗口外
        add_events(self.conn, "save", 2, profile="other")  # 别的 profile
        add_events(self.conn, "save", 1, days_ago=2)       # 命中
        self.assertEqual(explore._recent_positive_interactions(self.conn, days=7), 1)
        self.assertEqual(explore._recent_positive_interactions(self.conn, days=60), 4)

    def test_missing_table_returns_zero(self):
        c = sqlite3.connect(":memory:")
        c.row_factory = sqlite3.Row
        self.assertEqual(explore._recent_positive_interactions(c), 0)  # 老库无表 → 不崩
        c.close()


class TestComputeIntensity(unittest.TestCase):
    def setUp(self):
        self.conn = make_db()

    def tearDown(self):
        self.conn.close()

    # ---- 零回归：正交互为 0 时行为等同旧算法 ----
    def test_first_run_hold(self):
        info = explore.compute_intensity(self.conn)
        self.assertEqual((info["level"], info["mult"]), ("hold", 1.0))
        self.assertEqual(info["positive_7d"], 0)

    def test_high_yield_expand_no_interaction(self):
        add_done(self.conn, [4.5, 5.0])
        info = explore.compute_intensity(self.conn)
        self.assertEqual(info["level"], "expand")
        self.assertIn("均分", info["reason"])

    def test_low_yield_contract_no_interaction(self):
        add_done(self.conn, [1.0, 1.5])
        info = explore.compute_intensity(self.conn)
        self.assertEqual((info["level"], info["mult"]), ("contract", 0.5))

    def test_mid_yield_hold_no_interaction(self):
        add_done(self.conn, [3.0, 3.2])
        info = explore.compute_intensity(self.conn)
        self.assertEqual(info["level"], "hold")

    def test_queue_congestion_contract(self):
        add_done(self.conn, [5.0])
        add_pending(self.conn, explore.PENDING_CAP)  # 满队列
        info = explore.compute_intensity(self.conn)
        self.assertEqual(info["level"], "contract")

    # ---- L0 修正：真实奖励胜过自评 ----
    def test_positive_overrides_low_yield(self):
        add_done(self.conn, [1.0, 1.2])            # 自评很低 → 基线 contract
        add_events(self.conn, "save", 3)           # 但勇谚真收了 3 条
        info = explore.compute_intensity(self.conn)
        self.assertEqual((info["level"], info["mult"]), ("expand", 1.6))
        self.assertEqual(info["positive_7d"], 3)
        self.assertIn("真实正交互", info["reason"])

    def test_positive_rescues_contract_to_hold(self):
        add_done(self.conn, [1.0])                 # 基线 contract
        add_events(self.conn, "save", 1)           # 只有 1 次正交互（< POSITIVE_EXPAND）
        info = explore.compute_intensity(self.conn)
        self.assertEqual((info["level"], info["mult"]), ("hold", 1.0))
        self.assertIn("救回", info["reason"])

    def test_positive_promotes_hold_to_expand(self):
        add_done(self.conn, [3.0])                 # 基线 hold
        add_events(self.conn, "act", 4)
        info = explore.compute_intensity(self.conn)
        self.assertEqual(info["level"], "expand")

    def test_congested_blocks_positive_expand(self):
        add_done(self.conn, [1.0])
        add_pending(self.conn, explore.PENDING_CAP)  # 队列爆
        add_events(self.conn, "save", 9)             # 正交互很高
        info = explore.compute_intensity(self.conn)
        self.assertEqual(info["level"], "contract")  # 仍收缩，防灌爆

    def test_expand_stays_expand_with_positive(self):
        add_done(self.conn, [5.0])
        add_events(self.conn, "save", 5)
        info = explore.compute_intensity(self.conn)
        self.assertEqual((info["level"], info["mult"]), ("expand", 1.6))
        self.assertIn("均分", info["reason"])  # 已 expand 不改写理由

    # ---- 持久化 ----
    def test_persisted_to_runtime_config(self):
        add_done(self.conn, [4.8])
        add_events(self.conn, "save", 3)
        explore.compute_intensity(self.conn)
        row = self.conn.execute(
            "SELECT config_value FROM t_runtime_config WHERE config_key='explore_intensity'"
        ).fetchone()
        self.assertIsNotNone(row)
        import json
        d = json.loads(row[0])
        self.assertEqual(d["level"], "expand")
        self.assertEqual(d["positive_7d"], 3)


if __name__ == "__main__":
    unittest.main(verbosity=2)
