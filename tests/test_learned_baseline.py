#!/usr/bin/env python3
"""
tests/test_learned_baseline.py — L3 习得基线回归测试（Karpathy Verifiability）

核心保证：
1. 无交互数据时，merged_known 完全等于手写先验（零回归）。
2. 有 ≥min_events 频次的交互时，习得层把高频别名补进 known（加法，不削减先验）。
3. extract_aliases 只对拉丁产品/模型名生效、过滤过宽停用词。

用内存 SQLite 构造最小表，不触碰真实 radar_live.db。
零依赖：仅标准库 unittest + sqlite3。
"""
from __future__ import annotations

import sqlite3
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))

import learned_baseline as lb  # noqa: E402


def make_db() -> sqlite3.Connection:
    c = sqlite3.connect(":memory:")
    c.row_factory = sqlite3.Row
    c.execute("CREATE TABLE t_known_baseline (profile_id TEXT, concept TEXT, aliases TEXT)")
    c.execute("CREATE TABLE t_topic (id INTEGER PRIMARY KEY, title TEXT, legacy_id TEXT)")
    c.execute("CREATE TABLE t_raw_item (id INTEGER PRIMARY KEY, title TEXT)")
    c.execute("""CREATE TABLE t_interaction (
        id INTEGER PRIMARY KEY, profile_id TEXT,
        topic_id INTEGER, legacy_item_id TEXT, event_type TEXT)""")
    return c


def seed_baseline(c: sqlite3.Connection, rows):
    c.executemany(
        "INSERT INTO t_known_baseline VALUES (?,?,?)", rows)
    c.commit()


class TestExtractAliases(unittest.TestCase):
    def test_latin_product_names(self):
        out = lb.extract_aliases("Trae 更新 Claude GPT-5 发布")
        self.assertIn("trae", out)
        self.assertIn("claude", out)
        self.assertIn("gpt-5", out)

    def test_stoplist_filtered(self):
        out = lb.extract_aliases("New API 发布 免费 更新")
        self.assertNotIn("api", out)
        self.assertNotIn("免费", out)  # CJK 不抽取
        self.assertNotIn("new", out)    # 纯小写普通词不抽取

    def test_empty(self):
        self.assertEqual(lb.extract_aliases(""), set())
        self.assertEqual(lb.extract_aliases(None), set())


class TestMergedKnown(unittest.TestCase):
    def setUp(self):
        self.conn = make_db()
        seed_baseline(self.conn, [
            ("default", "Trae", '["trae"]'),
            ("default", "Cursor", '["cursor"]'),
        ])

    def tearDown(self):
        self.conn.close()

    def test_no_interactions_equals_seed(self):
        # 无交互 → 习得层空 → merged 完全等于手写先验（零回归）
        merged = lb.merged_known(self.conn)
        aliases = {a for a, _ in merged}
        self.assertEqual(aliases, {"trae", "cursor"})
        learned = lb.learned_known(self.conn)
        self.assertEqual(learned, [])

    def test_learned_additive(self):
        # 3 个不同话题都含 "Trae" 且有 save 事件 → 习得 'trae'（但 seed 已有，不重复）
        # 用 "Docker" 造一个 seed 未覆盖的高频别名
        for i in range(3):
            self.conn.execute("INSERT INTO t_topic (id, title) VALUES (?,?)",
                               (i + 1, f"Docker 部署实战 {i}"))
            self.conn.execute(
                "INSERT INTO t_interaction (profile_id, topic_id, event_type) VALUES ('default',?, 'save')",
                (i + 1,))
        self.conn.commit()
        learned = lb.learned_known(self.conn, min_events=3)
        learned_aliases = {a for a, _ in learned}
        self.assertIn("docker", learned_aliases)
        # 合并后：seed(trae,cursor) + learned(docker)，不削减
        merged = lb.merged_known(self.conn, min_events=3)
        merged_aliases = {a for a, _ in merged}
        self.assertEqual(merged_aliases, {"trae", "cursor", "docker"})

    def test_below_threshold_not_learned(self):
        # 仅 1 个话题含 Docker → 频次 1 < 3 → 不习得
        self.conn.execute("INSERT INTO t_topic (id, title) VALUES (1, 'Docker 入门')")
        self.conn.execute(
            "INSERT INTO t_interaction (profile_id, topic_id, event_type) VALUES ('default',1,'save')")
        self.conn.commit()
        learned = lb.learned_known(self.conn, min_events=3)
        self.assertNotIn(("docker", "docker"), learned)


if __name__ == "__main__":
    unittest.main(verbosity=2)
