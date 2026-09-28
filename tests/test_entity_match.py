"""实体匹配器（2026-09-25 串写根治）单元测试。

锁定 _match_score 的三道闸：非数字 token 交集 ≥2、数字不算身份 token、
STOP_TOKENS 覆盖分辨率/URL 后缀。以及 prune_rels 用同一把尺子清理存量。
回归背景：#175 曾挂 aicrowd/Simon Willison、#162 曾挂影视帖——全是单通用词/
年份命中写进去的脏关联。
"""

import os
import sqlite3
import sys
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "scripts"))

from entity import MIN_INTER, STOP_TOKENS, _match_score, prune_rels, tokenize


class TestTokenize(unittest.TestCase):
    def test_resolution_and_suffix_tokens_stopped(self):
        for tok in ("4k", "1080p", "720p", "hdr", "php", "html", "aspx"):
            self.assertNotIn(tok, tokenize(f"灵境行者 2026 WEB-{tok.upper()} index.{tok}"),
                             f"{tok} 应在 STOP_TOKENS")

    def test_welfare_brand_tokens_kept(self):
        toks = tokenize("美团LongCat 每天500万Token免费")
        self.assertIn("longcat", toks)
        self.assertIn("美团", toks)


class TestMatchScore(unittest.TestCase):
    def test_numeric_only_overlap_rejected(self):
        """年份/序号命中不算证据（'Don't classify' 2026-08-14 曾串进 LongCat 话题）。"""
        topic = tokenize("美团LongCat免费token额度 2026-08-14 发布")
        raw = tokenize("Don't classify. Hallucinate! 2026 Aug 14")
        self.assertIsNone(_match_score(raw, topic))

    def test_single_generic_token_rejected(self):
        """单通用词命中不通过（aicrowd 'group'、Gemini 'flash' 曾串进 LongCat）。"""
        topic = tokenize("美团LongCat Flash-Lite 系列免费额度 group")
        self.assertIsNone(_match_score(tokenize("Gemini Flash"), topic))
        self.assertIsNone(_match_score(tokenize("sony group corporation"), topic))

    def test_two_distinct_tokens_link(self):
        """两个非数字 token 共现 → 正常关联（Zcode token 帖 ↔ LongCat 话题）。"""
        topic = tokenize("美团LongCat 每天免费token额度 自动刷新 国内")
        raw = tokenize("Zcode 国内版本 1亿 token 免费")
        self.assertIsNotNone(_match_score(raw, topic))

    def test_min_inter_is_two(self):
        self.assertEqual(MIN_INTER, 2)


class TestPrune(unittest.TestCase):
    def _db(self):
        conn = sqlite3.connect(":memory:")
        conn.row_factory = sqlite3.Row
        conn.executescript(
            """
            CREATE TABLE t_topic (
                id INTEGER PRIMARY KEY, profile_id TEXT, title TEXT, summary TEXT,
                deleted INTEGER DEFAULT 0, status TEXT DEFAULT 'ACTIVE',
                origin_domain TEXT
            );
            CREATE TABLE t_raw_item (
                id INTEGER PRIMARY KEY, profile_id TEXT, source_id INTEGER,
                title TEXT, raw_content TEXT, processed INTEGER DEFAULT 0
            );
            CREATE TABLE t_source (
                id INTEGER PRIMARY KEY, profile_id TEXT, biz_url TEXT
            );
            CREATE TABLE t_topic_source_rel (
                topic_id INTEGER, raw_item_id INTEGER, source_id INTEGER,
                relation_type TEXT, UNIQUE (topic_id, raw_item_id)
            );
            """
        )
        conn.execute("INSERT INTO t_topic (id, profile_id, title, origin_domain) VALUES (1, 'default', '美团LongCat 每天免费token额度 自动刷新', 'junk.example')")
        conn.execute("INSERT INTO t_source (id, profile_id, biz_url) VALUES (7, 'default', 'https://linux.do')")
        # 合法证据：两个非数字 token 共现
        conn.execute("INSERT INTO t_raw_item (id, profile_id, source_id, title) VALUES (11, 'default', 7, 'Zcode 国内版本 1亿 token 免费')")
        conn.execute("INSERT INTO t_topic_source_rel VALUES (1, 11, 7, 'evidence')")
        # 脏证据：单通用词 + 年份（模拟 #175 挂进来的 Simon Willison 帖）
        conn.execute("INSERT INTO t_raw_item (id, profile_id, source_id, title) VALUES (12, 'default', 7, 'What blog posts influenced your thinking 2026')")
        conn.execute("INSERT INTO t_topic_source_rel VALUES (1, 12, 7, 'evidence')")
        conn.commit()
        return conn

    def test_prune_removes_stale_keeps_valid(self):
        conn = self._db()
        p = prune_rels(conn)
        self.assertEqual(p["checked"], 2)
        self.assertEqual(p["removed"], 1)
        left = {r[0] for r in conn.execute("SELECT raw_item_id FROM t_topic_source_rel")}
        self.assertEqual(left, {11})
        # origin_domain：原 'junk.example' 来自被删证据 → 置空后按剩余证据源重算
        dom = conn.execute("SELECT origin_domain FROM t_topic WHERE id=1").fetchone()[0]
        self.assertEqual(dom, "linux.do")

    def test_prune_idempotent(self):
        conn = self._db()
        prune_rels(conn)
        p2 = prune_rels(conn)
        self.assertEqual(p2["removed"], 0)


if __name__ == "__main__":
    unittest.main()
