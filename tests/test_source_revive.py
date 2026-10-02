"""
tests/test_source_revive.py — 信源复活通道（2026-09-30 ADR 0012 阶段 1.1）回归

背景：2026-09-30 之前全仓**没有**任何 status 从 PAUSED 改回 ACTIVE 的代码。
rent_policy.apply_pause 与 source_health.run 都是单向降权，文档里承诺的
「可手动复活」是纯人工约定。于是那次基于冻结时间戳的 rent_pause
（25 个源，含独占话题率最高的 542 少数派/540 Lobsters/544 V2EX/541 V2EX热门/
539 ProductHunt）落库后，只能靠手改 SQL 挽回。

锁四件事：
  ① 复活主路径：PAUSED → ACTIVE + 清 consecutive_fail_count + 间隔回 240
  ② 审计留痕：action='source_revive'，detail 带 name/reason/from 值
  ③ dry-run 零写入（含状态与审计都不动）
  ④ 幂等与边界：非 PAUSED 源记 skipped 不报错；不存在的 id 记 skipped；空列表不炸

零依赖：仅标准库 unittest；DB 用临时库，绝不碰 radar_live.db。
"""
import os
import shutil
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))

from db import init_db, get_connection, PROFILE_DEFAULT  # noqa: E402
import db  # noqa: E402
import source_health  # noqa: E402


class SourceReviveTest(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.mkdtemp(prefix="revive_db_")
        self.path = os.path.join(self.tmpdir, "revive_test.db")
        init_db(self.path)
        self.conn = get_connection(self.path)
        self._orig_defaults = db.get_connection.__defaults__
        db.get_connection.__defaults__ = (self.path,)

    def tearDown(self):
        db.get_connection.__defaults__ = self._orig_defaults
        self.conn.close()
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def _mk_paused(self, name: str, fail_count: int = 5, interval: int = 2764800) -> int:
        """造一个 PAUSED 源，间隔取「复利污染后的荒谬值」5.25 年作为回归前提。"""
        cur = self.conn.execute(
            """INSERT INTO t_source (profile_id, name, biz_url, source_type,
                   crawl_interval_minutes, priority, status, consecutive_fail_count)
               VALUES (?, ?, ?, 'RSS', ?, 5, 'PAUSED', ?)""",
            (PROFILE_DEFAULT, name, f"https://example.com/{name}", interval, fail_count),
        )
        self.conn.commit()
        return cur.lastrowid

    def _row(self, sid: int) -> dict:
        r = self.conn.execute(
            "SELECT status, consecutive_fail_count, crawl_interval_minutes "
            "FROM t_source WHERE id=?", (sid,)).fetchone()
        return dict(r)

    def test_revive_resets_status_fails_and_interval(self):
        """复活主路径：三样一起改。间隔回默认 240，不继承 PAUSE 前的荒谬值。"""
        sid = self._mk_paused("Lobsters 热门", fail_count=7, interval=2764800)
        st = source_health.revive(self.conn, [sid], reason="独占话题率 0.75 误杀")
        self.assertEqual([c["id"] for c in st["revived"]], [sid])
        row = self._row(sid)
        self.assertEqual(row["status"], "ACTIVE")
        self.assertEqual(row["consecutive_fail_count"], 0)
        self.assertEqual(row["crawl_interval_minutes"],
                         source_health.RESET_INTERVAL_MIN)

    def test_revive_audits_with_reason(self):
        """审计留痕：action/actor 固定，detail 带 name/reason/来源值。"""
        sid = self._mk_paused("V2EX 最新", fail_count=3, interval=999999)
        source_health.revive(self.conn, [sid], reason="独占话题率 0.72 误杀")
        row = self.conn.execute(
            "SELECT actor, action, target_type, target_id, detail FROM t_audit_log "
            "WHERE action=?", (source_health.REVIVE_ACTION,)).fetchone()
        self.assertIsNotNone(row)
        self.assertEqual(row["actor"], "system")
        self.assertEqual(row["target_type"], "source")
        self.assertEqual(row["target_id"], str(sid))
        self.assertIn("独占话题率 0.72 误杀", row["detail"])
        self.assertIn("V2EX 最新", row["detail"])
        self.assertIn("999999", row["detail"])  # from_interval 留痕
        self.assertIn(str(source_health.RESET_INTERVAL_MIN), row["detail"])

    def test_revive_dry_run_writes_nothing(self):
        """dry-run：状态与审计都不动。"""
        sid = self._mk_paused("TG 镜像", fail_count=4, interval=15360)
        st = source_health.revive(self.conn, [sid], dry_run=True)
        self.assertTrue(st["dry"])
        self.assertEqual([c["id"] for c in st["revived"]], [sid])
        row = self._row(sid)
        self.assertEqual(row["status"], "PAUSED")          # 未改
        self.assertEqual(row["consecutive_fail_count"], 4)  # 未清
        self.assertEqual(row["crawl_interval_minutes"], 15360)
        self.assertIsNone(self.conn.execute(
            "SELECT 1 FROM t_audit_log WHERE action=?",
            (source_health.REVIVE_ACTION,)).fetchone())

    def test_revive_skips_non_paused_and_missing(self):
        """边界：非 PAUSED 与不存在的 id 记 skipped，不报错、可安全重跑。"""
        active = self.conn.execute(
            """INSERT INTO t_source (profile_id, name, biz_url, source_type, status)
               VALUES (?, '活跃源', 'https://example.com/active', 'RSS', 'ACTIVE')""",
            (PROFILE_DEFAULT,)).lastrowid
        self.conn.commit()
        paused = self._mk_paused("该复活的")

        st = source_health.revive(self.conn, [paused, active, 999999])
        self.assertEqual([c["id"] for c in st["revived"]], [paused])
        self.assertEqual([c["id"] for c in st["skipped"]], [active, 999999])
        reasons = {c["id"]: c["reason"] for c in st["skipped"]}
        self.assertIn("ACTIVE", reasons[active])
        self.assertIn("不存在", reasons[999999])
        self.assertEqual(self._row(active)["status"], "ACTIVE")  # 未被动过

    def test_revive_empty_ids_is_noop(self):
        """空列表不炸（CLI 侧 --ids 是 required，这里防的是程序内调用）。"""
        st = source_health.revive(self.conn, [])
        self.assertEqual(st["revived"], [])
        self.assertEqual(st["skipped"], [])
        self.assertIsNone(self.conn.execute(
            "SELECT 1 FROM t_audit_log WHERE action=?",
            (source_health.REVIVE_ACTION,)).fetchone())


if __name__ == "__main__":
    unittest.main()
