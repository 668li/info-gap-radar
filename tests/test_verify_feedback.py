"""
tests/test_verify_feedback.py — 核验反哺回路（2026-09-29 P1）回归

判决来源（2026-09-29 三镜头对抗审查）：核验此前是死胡同——验证完不反哺
采集端，"验证倒挂 17:1"下假源永远无法被识别。本文件锁反哺链路：

  ① welfare_enrich.bump_source_verify_counts：ok/fake 计数落到条目全部关联源
  ② rent_policy.evaluate 假源提前候选：fake≥3 且占比>50% 入选（不豁免
    last_rent_paid NULL），reason 区分"假货源"与"零交租"
  ③ 正常源不误入候选；ok 占比高不被判假
  ④ apply_pause 携带理由进 t_audit_log（rent_pause 留痕可归因）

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
import welfare_enrich  # noqa: E402
import rent_policy  # noqa: E402


def _mk_source(conn, name: str) -> int:
    cur = conn.execute(
        "INSERT INTO t_source (profile_id, name, biz_url, source_type,"
        " crawl_interval_minutes, priority, status, last_rent_paid)"
        " VALUES (?, ?, ?, 'rss', 240, 5, 'ACTIVE', strftime('%Y-%m-%d','now'))",
        (PROFILE_DEFAULT, name, f"https://example.com/{name}"),
    )
    return cur.lastrowid


def _mk_topic_with_source(conn, source_id: int) -> int:
    cur = conn.execute(
        "INSERT INTO t_topic (profile_id, title, summary, circle_code, status,"
        " discovery_channel, applicable_profiles, created_at)"
        " VALUES (?, ?, '摘要', 'default', 'ACTIVE', 'user_reported', '[\"default\"]',"
        " strftime('%Y-%m-%dT%H:%M:%fZ','now'))",
        (PROFILE_DEFAULT, f"话题-{source_id}-{tempfile.mktemp()}"),
    )
    raw = conn.execute(
        "INSERT INTO t_raw_item (profile_id, source_id, content_hash, title, raw_content,"
        " fetched_at) VALUES (?, ?, ?, ?, '内容', strftime('%Y-%m-%dT%H:%M:%fZ','now'))",
        (PROFILE_DEFAULT, source_id, f"hash-{source_id}-{cur.lastrowid}", "标题"),
    )
    conn.execute(
        "INSERT INTO t_topic_source_rel (topic_id, raw_item_id, source_id) VALUES (?, ?, ?)",
        (cur.lastrowid, raw.lastrowid, source_id),
    )
    return cur.lastrowid


class TestVerifyFeedback(unittest.TestCase):
    def setUp(self):
        self.path = tempfile.mktemp(suffix=".db")
        init_db(self.path)
        self.conn = get_connection(self.path)
        self._orig_defaults = db.get_connection.__defaults__
        db.get_connection.__defaults__ = (self.path,)

    def tearDown(self):
        db.get_connection.__defaults__ = self._orig_defaults
        self.conn.close()

    def test_bump_counts_to_all_related_sources(self):
        """ok/fake 计数落到条目全部关联源；无关源不动。"""
        s1 = _mk_source(self.conn, "源甲")
        s2 = _mk_source(self.conn, "源乙")
        s3 = _mk_source(self.conn, "无关源")
        tid = _mk_topic_with_source(self.conn, s1)
        raw2 = self.conn.execute(
            "INSERT INTO t_raw_item (profile_id, source_id, content_hash, title, raw_content,"
            " fetched_at) VALUES (?, ?, ?, '标题', '内容', strftime('%Y-%m-%dT%H:%M:%fZ','now'))",
            (PROFILE_DEFAULT, s2, f"hash-extra-{s2}"),
        )
        self.conn.execute(
            "INSERT INTO t_topic_source_rel (topic_id, raw_item_id, source_id) VALUES (?, ?, ?)",
            (tid, raw2.lastrowid, s2),
        )
        self.conn.commit()

        welfare_enrich.bump_source_verify_counts(self.conn, tid, "ok")
        welfare_enrich.bump_source_verify_counts(self.conn, tid, "fake")
        welfare_enrich.bump_source_verify_counts(self.conn, tid, "fake")
        for sid in (s1, s2):
            row = self.conn.execute(
                "SELECT verified_ok_count ok, verified_fake_count fake FROM t_source WHERE id=?",
                (sid,),
            ).fetchone()
            self.assertEqual(row["ok"], 1)
            self.assertEqual(row["fake"], 2)
        row = self.conn.execute(
            "SELECT verified_ok_count ok, verified_fake_count fake FROM t_source WHERE id=?",
            (s3,),
        ).fetchone()
        self.assertEqual(row["ok"], 0)
        self.assertEqual(row["fake"], 0)

    def test_bump_ignores_unknown_outcome(self):
        """未知 outcome（如抓取失败的无分类）不计数——不误杀。"""
        s1 = _mk_source(self.conn, "源甲")
        tid = _mk_topic_with_source(self.conn, s1)
        self.conn.commit()
        welfare_enrich.bump_source_verify_counts(self.conn, tid, "fetch_fail")
        row = self.conn.execute(
            "SELECT verified_ok_count ok, verified_fake_count fake FROM t_source WHERE id=?",
            (s1,),
        ).fetchone()
        self.assertEqual(row["ok"], 0)
        self.assertEqual(row["fake"], 0)

    def test_rent_fake_source_is_candidate_even_without_rent(self):
        """假货源提前入候选：NULL last_rent_paid 不豁免（假货不因热身期免检）。"""
        s1 = _mk_source(self.conn, "假源")
        self.conn.execute(
            "UPDATE t_source SET verified_ok_count=0, verified_fake_count=4,"
            " last_rent_paid=NULL WHERE id=?", (s1,))
        self.conn.commit()
        cands = rent_policy.evaluate(self.conn, grace_days=14)
        self.assertEqual([c["id"] for c in cands], [s1])
        self.assertIn("假货源", cands[0]["reason"])

    def test_rent_ok_source_not_candidate(self):
        """ok 占比高（真源）不入选；ok=fake=2（占比恰好 50%）也不入选。"""
        s1 = _mk_source(self.conn, "真源")
        s2 = _mk_source(self.conn, "五五开源")
        self.conn.execute("UPDATE t_source SET verified_ok_count=5, verified_fake_count=1 WHERE id=?", (s1,))
        self.conn.execute("UPDATE t_source SET verified_ok_count=2, verified_fake_count=2 WHERE id=?", (s2,))
        self.conn.commit()
        self.assertEqual(rent_policy.evaluate(self.conn), [])

    def test_rent_low_fake_count_not_candidate(self):
        """fake 未达最小计数（<3）不入选——单次误判不杀人。"""
        s1 = _mk_source(self.conn, "偶发假源")
        self.conn.execute(
            "UPDATE t_source SET verified_ok_count=0, verified_fake_count=2,"
            " last_rent_paid=NULL WHERE id=?", (s1,))
        self.conn.commit()
        self.assertEqual(rent_policy.evaluate(self.conn), [])

    def test_advice_logs_reason_and_never_pauses(self):
        """ADR 0012：rent 只写 advisory 留痕，**绝不改 source 状态**。

        背景：原实现 apply_pause() 会执行 UPDATE status='PAUSED'，而它的输入
        last_rent_paid 只在手动跑 purify.run() 时刷新，自动心跳不经过它。
        2026-09-30 实战中它一次性 PAUSE 25 个源，其中 5 个是全库独占话题率
        最高的源，而它们近 30 天实际产出 303–1662 条。不可逆降权重归
        source_health（结构信号），本测试锁死这条边界。"""
        s1 = _mk_source(self.conn, "假源")
        self.conn.execute(
            "UPDATE t_source SET verified_ok_count=0, verified_fake_count=4,"
            " last_rent_paid=NULL WHERE id=?", (s1,))
        self.conn.commit()
        cands = rent_policy.evaluate(self.conn, grace_days=14)
        self.assertEqual([c["id"] for c in cands], [s1])  # fake≥3 仍入选判据

        n = rent_policy.log_advice(self.conn, cands)
        self.assertEqual(n, 1)
        row = self.conn.execute(
            "SELECT detail FROM t_audit_log WHERE action=? AND target_id=?",
            (rent_policy.RENT_ADVICE_ACTION, str(s1)),
        ).fetchone()
        self.assertIsNotNone(row, "advisory 留痕应写入 t_audit_log")
        self.assertIn("假货源", row["detail"])
        self.assertIn("未改状态", row["detail"])
        # 关键断言：源状态纹丝不动
        status = self.conn.execute("SELECT status FROM t_source WHERE id=?", (s1,)).fetchone()["status"]
        self.assertEqual(status, "ACTIVE")
        # 且不留任何 rent_pause 痕迹
        self.assertIsNone(self.conn.execute(
            "SELECT 1 FROM t_audit_log WHERE action='rent_pause'").fetchone())

    def test_advice_dry_run_writes_nothing(self):
        """dry_run 只算不写：连 advisory 留痕都不落库。"""
        s1 = _mk_source(self.conn, "假源")
        self.conn.execute(
            "UPDATE t_source SET verified_ok_count=0, verified_fake_count=4,"
            " last_rent_paid=NULL WHERE id=?", (s1,))
        self.conn.commit()
        cands = rent_policy.evaluate(self.conn, grace_days=14)
        self.assertEqual(rent_policy.log_advice(self.conn, cands, dry_run=True), 1)
        self.assertEqual(self.conn.execute(
            "SELECT COUNT(*) c FROM t_audit_log WHERE action=?",
            (rent_policy.RENT_ADVICE_ACTION,)).fetchone()["c"], 0)


if __name__ == "__main__":
    unittest.main()
