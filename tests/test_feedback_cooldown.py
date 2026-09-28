"""
tests/test_feedback_cooldown.py — P2-7 条目级反馈 + 连续 3 次负反馈自动冷却 回归测试

二轮对抗式审查判决（P2-7）："--did 已上线但无人用。反馈入口应嵌入条目
（✅有用/❌无用/🔧路径失效），连续 3 次 ❌ 的类型自动黑名单。"

覆盖：
  ① digest.record_item_feedback 映射（dead→已失效）落 t_feedback
  ② _source_noise_streak 连负计数（含当前条，遇正反馈清零）
  ③ 连续 3 次负反馈 → 信源自动冷却（priority=1 / interval=1440 / 审计留痕）
  ④ 正反馈打断连负计数（不触发冷却）

零依赖：仅标准库 unittest；DB 用临时库，绝不碰 radar_live.db。
"""
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))

from db import init_db, get_connection, PROFILE_DEFAULT  # noqa: E402
import db  # noqa: E402
import digest  # noqa: E402
import feedback_engine  # noqa: E402


def _mk_topic(conn, title: str, source_id: int) -> int:
    cur = conn.execute(
        "INSERT INTO t_topic (profile_id, title, summary, circle_code, status,"
        " discovery_channel, applicable_profiles, created_at)"
        " VALUES (?, ?, '摘要', 'default', 'ACTIVE', 'user_reported', '[\"default\"]',"
        " strftime('%Y-%m-%dT%H:%M:%fZ','now'))",
        (PROFILE_DEFAULT, title),
    )
    raw = conn.execute(
        "INSERT INTO t_raw_item (profile_id, source_id, content_hash, title, raw_content,"
        " fetched_at) VALUES (?, ?, ?, ?, '内容', strftime('%Y-%m-%dT%H:%M:%fZ','now'))",
        (PROFILE_DEFAULT, source_id, f"hash{title}{source_id}", title),
    )
    conn.execute(
        "INSERT INTO t_topic_source_rel (topic_id, raw_item_id, source_id) VALUES (?, ?, ?)",
        (cur.lastrowid, raw.lastrowid, source_id),
    )
    return cur.lastrowid


def _mk_source(conn, name: str) -> int:
    cur = conn.execute(
        "INSERT INTO t_source (profile_id, name, biz_url, source_type,"
        " crawl_interval_minutes, priority, status)"
        " VALUES (?, ?, 'https://example.com', 'rss', 240, 5, 'ACTIVE')",
        (PROFILE_DEFAULT, name),
    )
    return cur.lastrowid


class TestFeedbackCooldown(unittest.TestCase):
    def setUp(self):
        self.path = tempfile.mktemp(suffix=".db")
        init_db(self.path)
        self.conn = get_connection(self.path)
        self._orig_defaults = db.get_connection.__defaults__
        db.get_connection.__defaults__ = (self.path,)
        self.sid = _mk_source(self.conn, "测试信源A")
        self.conn.commit()

    def tearDown(self):
        db.get_connection.__defaults__ = self._orig_defaults
        self.conn.close()

    def test_item_feedback_mapping(self):
        # dead → 已失效（落在 NEGATIVE 集内），useful/noise 原样
        tid = _mk_topic(self.conn, "可行动福利甲", self.sid)
        self.conn.commit()
        res = digest.record_item_feedback(tid, "dead")
        row = self.conn.execute(
            "SELECT feedback FROM t_feedback WHERE topic_id=? ORDER BY id DESC LIMIT 1",
            (tid,),
        ).fetchone()
        self.assertEqual(row["feedback"], "已失效")
        self.assertEqual(res["action"], "降权降速")
        with self.assertRaises(ValueError):
            digest.record_item_feedback(tid, "乱写")

    def test_noise_streak_counts_consecutive(self):
        t1 = _mk_topic(self.conn, "话题一", self.sid)
        t2 = _mk_topic(self.conn, "话题二", self.sid)
        self.conn.commit()
        feedback_engine.apply_feedback(self.conn, t1, "noise")
        self.assertEqual(feedback_engine._source_noise_streak(self.conn, self.sid), 1)
        feedback_engine.apply_feedback(self.conn, t2, "noise")
        self.assertEqual(feedback_engine._source_noise_streak(self.conn, self.sid), 2)

    def test_positive_breaks_streak(self):
        t1 = _mk_topic(self.conn, "话题一", self.sid)
        t2 = _mk_topic(self.conn, "话题二", self.sid)
        t3 = _mk_topic(self.conn, "话题三", self.sid)
        self.conn.commit()
        feedback_engine.apply_feedback(self.conn, t1, "noise")
        feedback_engine.apply_feedback(self.conn, t2, "useful")   # 正反馈清零
        feedback_engine.apply_feedback(self.conn, t3, "noise")
        self.assertEqual(feedback_engine._source_noise_streak(self.conn, self.sid), 1)

    def test_negative_feedback_sinks_topic(self):
        # 2026-09-26 修复：负反馈不只降源，条目本身 welfare_status='已失效'
        # （digest 死词闸据此沉 💀）；正反馈不动条目状态。
        t1 = _mk_topic(self.conn, "死羊毛条目", self.sid)
        t2 = _mk_topic(self.conn, "好羊毛条目", self.sid)
        self.conn.commit()
        res = feedback_engine.apply_feedback(self.conn, t1, "已失效")
        st = self.conn.execute(
            "SELECT welfare_status FROM t_topic WHERE id=?", (t1,)
        ).fetchone()
        self.assertEqual(st["welfare_status"], "已失效")
        self.assertEqual(res["item_action"], "条目置已失效（榜单沉底）")
        feedback_engine.apply_feedback(self.conn, t2, "useful")
        st2 = self.conn.execute(
            "SELECT welfare_status FROM t_topic WHERE id=?", (t2,)
        ).fetchone()
        self.assertIsNone(st2["welfare_status"], "正反馈不应改条目状态")

    def test_three_consecutive_noise_cooldowns_source(self):
        ids = [_mk_topic(self.conn, f"话题{i}", self.sid) for i in range(1, 4)]
        self.conn.commit()
        for tid in ids[:2]:
            feedback_engine.apply_feedback(self.conn, tid, "noise")
        s = self.conn.execute(
            "SELECT priority, crawl_interval_minutes FROM t_source WHERE id=?",
            (self.sid,),
        ).fetchone()
        self.assertGreater(s["priority"], feedback_engine.PRIORITY_MIN,
                           "前 2 次负反馈只普通降权，不应冷却")
        res = feedback_engine.apply_feedback(self.conn, ids[2], "noise")
        s2 = self.conn.execute(
            "SELECT priority, crawl_interval_minutes FROM t_source WHERE id=?",
            (self.sid,),
        ).fetchone()
        self.assertEqual(s2["priority"], feedback_engine.PRIORITY_MIN,
                         "连续 3 次负反馈 → 优先级降到最低")
        self.assertEqual(s2["crawl_interval_minutes"], feedback_engine.SOURCE_COOLDOWN_MINUTES,
                         "连续 3 次负反馈 → 冷却间隔 1 天")
        self.assertTrue(any("自动冷却" in t["note"] for t in res["sources_touched"]))
        audit = self.conn.execute(
            "SELECT COUNT(*) n FROM t_audit_log WHERE action='source_cooldown' AND target_id=?",
            (str(self.sid),),
        ).fetchone()["n"]
        self.assertEqual(audit, 1, "冷却事件必须留审计痕")

    def test_negative_interval_capped(self):
        """2026-09-27 第五轮 TDD：负反馈 ×1.3 原无上限，多次负反馈后间隔
        指数膨胀（真实事故：微博热搜 20447232min ≈ 39 年）。封顶
        MAX_SOURCE_INTERVAL_MINUTES=30 天，与缓刑复测节奏一致。"""
        conn = self.conn
        conn.execute("UPDATE t_source SET crawl_interval_minutes=40000000 WHERE id=?",
                     (self.sid,))
        tid = _mk_topic(conn, "普通条目测试封顶", self.sid)
        conn.commit()
        res = feedback_engine.apply_feedback(conn, tid, "noise")
        s = conn.execute("SELECT crawl_interval_minutes FROM t_source WHERE id=?",
                         (self.sid,)).fetchone()
        self.assertEqual(
            s["crawl_interval_minutes"], feedback_engine.MAX_SOURCE_INTERVAL_MINUTES,
            "负反馈间隔膨胀必须封顶（30 天）")
        self.assertEqual(res["sources_touched"][0]["interval"],
                         feedback_engine.MAX_SOURCE_INTERVAL_MINUTES)


if __name__ == "__main__":
    unittest.main()
