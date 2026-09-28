"""羊毛价值分（2026-09-25 铁律版）单元测试。

锁定 score.run_score 的羊毛口径：
  - personal_score = comprehensive_score（"已评分"标记，向后兼容列）；
  - 认知轴（identity_fit/novelty/direction_*）不再写入（显式 NULL）——
    README §一：删认知密度、身份契合、新奇度、主攻方向等一切认知提升维度；
  - 价值轴 = 信源稀缺度（过墙深水 > 大众热榜），认知密度不再加分；
  - ¥ 估值锚（est_value_cny）随评分落库——排序字典序的第一键。
"""

import os
import sqlite3
import sys
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "scripts"))

from db import PROFILE_DEFAULT
from score import derive_value, run_score


def _conn():
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    conn.executescript(
        """
        CREATE TABLE t_topic (
            id INTEGER PRIMARY KEY, legacy_id INTEGER, profile_id TEXT,
            title TEXT, summary TEXT, status TEXT DEFAULT 'ACTIVE',
            deleted INTEGER DEFAULT 0, info_gap_degree REAL,
            next_verify_due TEXT, launch_date TEXT, applicable_profiles TEXT,
            ai_vendor_welfare_type TEXT, platform_command TEXT, extra_json TEXT,
            value_score REAL, urgency_score REAL, accessibility_score REAL,
            comprehensive_score REAL, identity_fit REAL, farm_score REAL,
            farm_tags TEXT, personal_score REAL, novelty_score REAL,
            direction_fit REAL, direction_tags TEXT, est_value_cny REAL
        );
        CREATE TABLE t_topic_score (
            id INTEGER PRIMARY KEY AUTOINCREMENT, topic_id INTEGER, profile_id TEXT,
            value_score REAL, urgency_score REAL, accessibility_score REAL,
            comprehensive_score REAL, farm_score REAL, personal_score REAL,
            info_gap_degree REAL
        );
        CREATE TABLE t_anomaly_signal (
            id INTEGER PRIMARY KEY AUTOINCREMENT, signal_type TEXT,
            signal_value TEXT, status TEXT
        );
        CREATE TABLE t_topic_source_rel (
            topic_id INTEGER, raw_item_id INTEGER, source_id INTEGER, relation_type TEXT
        );
        CREATE TABLE t_raw_item (id INTEGER PRIMARY KEY, url TEXT, source_id INTEGER);
        CREATE TABLE t_source (id INTEGER PRIMARY KEY, profile_id TEXT, source_type TEXT);
        """
    )
    return conn


def _add_topic(conn, tid: int, title: str, **kw):
    cols = {"id": tid, "profile_id": PROFILE_DEFAULT, "title": title, **kw}
    keys = ",".join(cols)
    conn.execute(f"INSERT INTO t_topic ({keys}) VALUES ({','.join('?' * len(cols))})",
                 tuple(cols.values()))


def _add_evidence(conn, tid: int, source_type: str, url: str = "https://x.example/a"):
    cur = conn.execute("INSERT INTO t_source (profile_id, source_type) VALUES (?,?)",
                       (PROFILE_DEFAULT, source_type))
    sid = cur.lastrowid
    cur = conn.execute("INSERT INTO t_raw_item (url, source_id) VALUES (?,?)", (url, sid))
    conn.execute("INSERT INTO t_topic_source_rel VALUES (?,?,?,'evidence')",
                 (tid, cur.lastrowid, sid))


class TestDeriveValue(unittest.TestCase):
    def test_scarcity_orders_value(self):
        deep = derive_value({"title": "过墙社区福利帖"}, scarcity=1.0)
        mass = derive_value({"title": "过墙社区福利帖"}, scarcity=0.25)
        self.assertGreater(deep, mass)

    def test_depth_terms_no_longer_boost(self):
        """认知密度轴已删：技术长文与普通活动同稀缺度 → 同分。"""
        tech = derive_value({"title": "论文 原理 机制 源码 架构 基准 拆解"})
        plain = derive_value({"title": "某平台活动"})
        self.assertEqual(tech, plain)

    def test_info_gap_degree_passthrough(self):
        self.assertEqual(derive_value({"info_gap_degree": 4.2}), 4.2)

    def test_life_noise_discounted(self):
        v = derive_value({"title": "相亲结婚彩礼经验帖"}, scarcity=0.9)
        self.assertLess(v, 1.6 + 1.9 * 0.9)


class TestRunScore(unittest.TestCase):
    def test_personal_equals_comp_and_cognitive_axes_null(self):
        conn = _conn()
        _add_topic(conn, 1, "LongCat 每天500万Token免费")
        run_score(conn)
        t = dict(conn.execute("SELECT * FROM t_topic WHERE id=1").fetchone())
        self.assertIsNotNone(t["personal_score"])
        self.assertAlmostEqual(t["personal_score"], t["comprehensive_score"], places=3)
        self.assertIsNone(t["identity_fit"])
        self.assertIsNone(t["novelty_score"])
        self.assertIsNone(t["direction_fit"])
        self.assertIsNone(t["direction_tags"])
        # 评分快照同步
        s = dict(conn.execute("SELECT * FROM t_topic_score WHERE topic_id=1").fetchone())
        self.assertAlmostEqual(s["personal_score"], s["comprehensive_score"], places=3)

    def test_scarcity_from_evidence_source_type(self):
        conn = _conn()
        _add_topic(conn, 1, "A 平台福利")
        _add_topic(conn, 2, "B 平台福利")
        _add_evidence(conn, 1, "BROWSER_DISCOURSE")
        _add_evidence(conn, 2, "REBANG")
        run_score(conn)
        v1 = conn.execute("SELECT value_score FROM t_topic WHERE id=1").fetchone()[0]
        v2 = conn.execute("SELECT value_score FROM t_topic WHERE id=2").fetchone()[0]
        self.assertGreater(v1, v2)

    def test_est_value_cny_written(self):
        conn = _conn()
        _add_topic(conn, 1, "LongCat 每天500万Token免费")
        run_score(conn)
        ev = conn.execute("SELECT est_value_cny FROM t_topic WHERE id=1").fetchone()[0]
        self.assertIsNotNone(ev)
        # 从锚文件推导（锚唯一落点 references/value_anchor.json，重校准不改测试）
        import value_est
        price, _ = value_est.anchor_info()
        self.assertAlmostEqual(ev, price * 5.0, places=1)  # 500万 × 锚价

    def test_expired_urgency_floor(self):
        conn = _conn()
        _add_topic(conn, 1, "过期活动", status="EXPIRED")
        run_score(conn)
        u = conn.execute("SELECT urgency_score FROM t_topic WHERE id=1").fetchone()[0]
        self.assertEqual(u, 1.0)

    def test_merged_discarded_skipped(self):
        conn = _conn()
        _add_topic(conn, 1, "已合并", status="MERGED")
        _add_topic(conn, 2, "已丢弃", status="DISCARDED")
        _add_topic(conn, 3, "正常话题")
        stat = run_score(conn)
        self.assertEqual(stat["scored"], 1)


if __name__ == "__main__":
    unittest.main()
