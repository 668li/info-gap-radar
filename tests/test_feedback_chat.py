"""
tests/test_feedback_chat.py — 「聊天即反馈」回归（2026-10-03 验收 §3）

锁三件事：
  ① 解析：「#12 赞 #7 拒」这类中文指认 → (topic, feedback_engine 枚举值)；
     没有 #序号指认的闲聊文本不解析（宁可漏解析，不误判有用）。
  ② 复用：判定词只取 feedback_engine.POSITIVE/NEGATIVE 既有中文枚举，
     入库走 apply_feedback 原链路（t_feedback + 信源提权降权 + 审计留痕）——
     不另造存储。
  ③ 洁癖：全部走临时库，测试跑完不留脏数据、绝不碰 data/radar_live.db。
"""
from __future__ import annotations

import os
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))

import feedback_chat  # noqa: E402
import feedback_engine  # noqa: E402
from db import init_db, get_connection, PROFILE_DEFAULT  # noqa: E402


class TestParse(unittest.TestCase):
    def test_basic_two_items(self):
        got = feedback_chat.parse_chat_feedback("#12 赞 #7 拒")
        self.assertEqual([(g["topic"], g["value"]) for g in got],
                         [(12, "有用"), (7, "无关")])

    def test_punctuation_and_no_space(self):
        got = feedback_chat.parse_chat_feedback("#12赞、#7无关、#88过期了")
        self.assertEqual([(g["topic"], g["value"]) for g in got],
                         [(12, "有用"), (7, "无关"), (88, "已失效")])

    def test_verbs_map_to_existing_enum(self):
        """判定词必须落在 feedback_engine 既有枚举里（不另立词表）。"""
        for text in ("#1 赞", "#1 有用", "#1 薅到了", "#2 拒", "#2 无关",
                     "#3 过期了", "#3 失效", "#4 留", "#5 已领取"):
            for it in feedback_chat.parse_chat_feedback(text):
                self.assertIn(it["value"],
                              feedback_engine.POSITIVE | feedback_engine.NEGATIVE,
                              f"{text} → {it['value']} 不在既有枚举内")

    def test_chatter_without_ids_not_parsed(self):
        self.assertEqual(feedback_chat.parse_chat_feedback("今天天气不错"), [])
        self.assertEqual(feedback_chat.parse_chat_feedback(""), [])

    def test_duplicate_id_takes_first(self):
        got = feedback_chat.parse_chat_feedback("#9 赞 #9 拒")
        self.assertEqual(len(got), 1)
        self.assertEqual(got[0]["value"], "有用")

    def test_longest_verb_wins(self):
        got = feedback_chat.parse_chat_feedback("#3 这条是过期了")
        self.assertEqual(got[0]["verb"], "过期了")


class TestApplyOnTempDb(unittest.TestCase):
    """入库走既有 apply_feedback；临时库，绝不碰真库。"""

    def setUp(self):
        self.tmpdir = tempfile.mkdtemp(prefix="feedback_chat_db_")
        self.path = os.path.join(self.tmpdir, "fb.db")
        init_db(self.path)
        self.conn = get_connection(self.path)
        self.sid = self.conn.execute(
            "INSERT INTO t_source (profile_id, name, biz_url, source_type,"
            " crawl_interval_minutes, priority, status)"
            " VALUES (?, '测试源', 'https://s.example.com', 'rss', 240, 5, 'ACTIVE')",
            (PROFILE_DEFAULT,)).lastrowid
        self.good = self._mk_topic("云平台送 6000 万 Token（可领）")
        self.bad = self._mk_topic("闲聊帖：20X 到期退订转 plus")
        self.conn.commit()

    def tearDown(self):
        self.conn.close()

    def _mk_topic(self, title):
        tid = self.conn.execute(
            "INSERT INTO t_topic (profile_id, title, circle_code, status,"
            " discovery_channel, applicable_profiles, created_at)"
            " VALUES (?, ?, 'default', 'ACTIVE', 'user_reported', '[\"default\"]',"
            " strftime('%Y-%m-%dT%H:%M:%fZ','now'))",
            (PROFILE_DEFAULT, title)).lastrowid
        raw = self.conn.execute(
            "INSERT INTO t_raw_item (profile_id, source_id, content_hash, title,"
            " raw_content, url, fetched_at)"
            " VALUES (?, ?, ?, ?, '内容', 'https://x.example.com/t/1',"
            " strftime('%Y-%m-%dT%H:%M:%fZ','now'))",
            (PROFILE_DEFAULT, self.sid, f"h{tid}", title)).lastrowid
        self.conn.execute(
            "INSERT INTO t_topic_source_rel (topic_id, raw_item_id, source_id)"
            " VALUES (?, ?, ?)", (tid, raw, self.sid))
        return tid

    def test_positive_and_negative_go_through_existing_chain(self):
        n = feedback_chat.run(f"#{self.good} 赞 #{self.bad} 拒", conn=self.conn)
        self.assertEqual(n, 2)
        rows = {r["topic_id"]: r["feedback"] for r in self.conn.execute(
            "SELECT topic_id, feedback FROM t_feedback")}
        self.assertEqual(rows[self.good], "有用")
        self.assertEqual(rows[self.bad], "无关")
        # 负反馈 → 条目沉底（feedback_engine 既有行为，聊天入口不绕过）
        st = self.conn.execute("SELECT welfare_status FROM t_topic WHERE id=?",
                               (self.bad,)).fetchone()[0]
        self.assertEqual(st, "已失效")
        # 审计留痕：actor='user'，与手敲 radar.py feedback 同源
        actors = {r[0] for r in self.conn.execute(
            "SELECT actor FROM t_audit_log WHERE action='feedback'")}
        self.assertEqual(actors, {"user"})

    def test_source_priority_moved(self):
        before = self.conn.execute("SELECT priority, crawl_interval_minutes"
                                   " FROM t_source WHERE id=?", (self.sid,)).fetchone()
        feedback_chat.run(f"#{self.good} 赞", conn=self.conn)
        after = self.conn.execute("SELECT priority, crawl_interval_minutes"
                                  " FROM t_source WHERE id=?", (self.sid,)).fetchone()
        self.assertGreater(after["priority"], before["priority"])
        self.assertLess(after["crawl_interval_minutes"], before["crawl_interval_minutes"])

    def test_dry_run_writes_nothing(self):
        n = feedback_chat.run(f"#{self.good} 赞", conn=self.conn, dry_run=True)
        self.assertEqual(n, 0)
        self.assertEqual(
            self.conn.execute("SELECT COUNT(*) FROM t_feedback").fetchone()[0], 0)

    def test_missing_topic_skipped_not_crashed(self):
        n = feedback_chat.run("#999999 赞", conn=self.conn)
        self.assertEqual(n, 0)
        self.assertEqual(
            self.conn.execute("SELECT COUNT(*) FROM t_feedback").fetchone()[0], 0)

    def test_cli_end_to_end_on_temp_db(self):
        rc = feedback_chat.main([f"#{self.good} 赞", "--db", self.path])
        self.assertEqual(rc, 0)
        conn2 = get_connection(self.path)
        try:
            self.assertEqual(conn2.execute(
                "SELECT COUNT(*) FROM t_feedback WHERE feedback='有用'"
            ).fetchone()[0], 1)
        finally:
            conn2.close()


if __name__ == "__main__":
    unittest.main()