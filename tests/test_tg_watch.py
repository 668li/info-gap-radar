"""
tests/test_tg_watch.py — T0 分钟层（ADR 0019 阶段 1）回归测试

覆盖：
  - extra_config 合并：set_tier 不覆盖既有 structure_hash / base_interval，并写审计
  - 到期筛选：按源自身间隔节流 / 失败指数退避 / 连败达顶不再抓
  - watch_once：dry-run 零网络、失败不崩、统计口径（crawled/fail/new_items/edited）
  - seed_t0：默认只预览不写库；apply 才标记；既无真羊毛又无产出的源不入选
  - t0_sources：显式 ids 覆盖 T0 标记（--ids 用于排障与单源试抓）

零依赖：仅标准库 unittest；DB 用临时库，绝不碰 radar_live.db；网络一律 mock。
"""
import json
import os
import shutil
import sqlite3
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))

import tg_watch  # noqa: E402
from db import init_db, get_connection, PROFILE_DEFAULT  # noqa: E402


def _ago(minutes: float) -> str:
    return (datetime.now(timezone.utc) - timedelta(minutes=minutes)).strftime(
        "%Y-%m-%dT%H:%M:%S.%fZ")


class _TempDbCase(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.mkdtemp(prefix="t0_test_")
        self.path = os.path.join(self.tmpdir, "t.db")
        init_db(self.path)
        self.conn = get_connection(self.path)

    def tearDown(self):
        self.conn.close()
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def _add_source(self, sid, extra=None, last_crawl=None, fails=0,
                    stype="TELEGRAM_WEB", status="ACTIVE"):
        self.conn.execute(
            """INSERT INTO t_source
               (id, profile_id, name, biz_url, source_type, circle_code, category_code,
                frequency, crawl_interval_minutes, priority, status,
                last_crawl_at, consecutive_fail_count, extra_config)
               VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (sid, PROFILE_DEFAULT, f"源{sid}", f"https://t.me/s/ch{sid}", stype,
             "general", "uncategorized", "daily", 240, 7, status,
             last_crawl, fails, json.dumps(extra) if extra else None),
        )
        self.conn.commit()


class TestTierMarking(_TempDbCase):
    def test_set_tier_merges_and_audits(self):
        self._add_source(7001, extra={"structure_hash": "abc", "base_interval": 240})
        self.assertTrue(tg_watch.set_tier(self.conn, 7001, "T0"))
        cfg = json.loads(self.conn.execute(
            "SELECT extra_config FROM t_source WHERE id=7001").fetchone()["extra_config"])
        self.assertEqual(cfg["tier"], "T0")
        # 既有键必须活着——覆盖掉就等于抹掉结构指纹与间隔基准锚
        self.assertEqual(cfg["structure_hash"], "abc")
        self.assertEqual(cfg["base_interval"], 240)
        audit = self.conn.execute(
            "SELECT COUNT(*) c FROM t_audit_log WHERE action='tier_assign'").fetchone()
        self.assertEqual(audit["c"], 1)

    def test_set_tier_is_idempotent(self):
        self._add_source(7002)
        self.assertTrue(tg_watch.set_tier(self.conn, 7002, "T0"))
        self.assertFalse(tg_watch.set_tier(self.conn, 7002, "T0"))
        audit = self.conn.execute(
            "SELECT COUNT(*) c FROM t_audit_log WHERE action='tier_assign'").fetchone()
        self.assertEqual(audit["c"], 1)

    def test_malformed_extra_config_degrades(self):
        self._add_source(7003)
        self.conn.execute("UPDATE t_source SET extra_config='{not json' WHERE id=7003")
        self.conn.commit()
        self.assertEqual(tg_watch.load_extra("{not json"), {})
        self.assertIsNone(tg_watch.tier_of({"extra_config": "[1,2]"}))


class TestDueSources(_TempDbCase):
    def test_only_t0_marked_sources_are_candidates(self):
        self._add_source(7010, extra={"tier": "T0"})
        self._add_source(7011, extra={"tier": "T1"})
        self._add_source(7012)
        ids = [s["id"] for s in tg_watch.t0_sources(self.conn)]
        self.assertEqual(ids, [7010])

    def test_explicit_ids_override_tier_mark(self):
        self._add_source(7013, extra={"tier": "T1"})
        ids = [s["id"] for s in tg_watch.t0_sources(self.conn, [7013])]
        self.assertEqual(ids, [7013])

    def test_paused_source_not_candidate(self):
        self._add_source(7014, extra={"tier": "T0"}, status="PAUSED")
        self.assertEqual(tg_watch.t0_sources(self.conn), [])

    def test_interval_gate(self):
        # 用相对量而非硬编码分钟数：T0_INTERVAL_MIN 是可调常量（实测从 2 降到 1
        # 以对抗计划任务唤醒抖动），写死分钟数会让测试随调参变红。
        self._add_source(7015, extra={"tier": "T0"},
                         last_crawl=_ago(tg_watch.T0_INTERVAL_MIN / 2))
        due, wait = tg_watch.due_sources(self.conn)
        self.assertEqual(due, [])
        self.assertEqual(wait[0]["id"], 7015)
        self.assertIn("间隔", wait[0]["reason"])

    def test_never_crawled_is_due(self):
        self._add_source(7016, extra={"tier": "T0"}, last_crawl=None)
        due, wait = tg_watch.due_sources(self.conn)
        self.assertEqual([s["id"] for s in due], [7016])
        self.assertEqual(wait, [])

    def test_stale_crawl_is_due(self):
        self._add_source(7017, extra={"tier": "T0"}, last_crawl=_ago(30))
        due, _ = tg_watch.due_sources(self.conn)
        self.assertEqual([s["id"] for s in due], [7017])

    def test_failure_backoff_extends_interval(self):
        src = {"consecutive_fail_count": 0}
        self.assertEqual(tg_watch.effective_interval_min(src), tg_watch.T0_INTERVAL_MIN)
        src["consecutive_fail_count"] = 2
        self.assertEqual(tg_watch.effective_interval_min(src),
                         tg_watch.T0_INTERVAL_MIN * 4)
        # 退避封顶：连败再多也不会无限拉长
        src["consecutive_fail_count"] = 99
        self.assertEqual(tg_watch.effective_interval_min(src),
                         tg_watch.T0_INTERVAL_MIN * 2 ** tg_watch.BACKOFF_CAP)

    def test_fail_ceiling_stops_polling(self):
        self._add_source(7018, extra={"tier": "T0"}, last_crawl=_ago(600),
                         fails=tg_watch.FAIL_CEILING)
        due, wait = tg_watch.due_sources(self.conn)
        self.assertEqual(due, [])
        self.assertIn("不再抓", wait[0]["reason"])


class TestWatchOnce(_TempDbCase):
    def test_dry_run_touches_no_network(self):
        self._add_source(7020, extra={"tier": "T0"})
        with mock.patch.object(tg_watch.fetcher, "crawl_source") as crawl:
            st = tg_watch.watch_once(self.conn, dry_run=True)
        crawl.assert_not_called()
        self.assertTrue(st["dry"])
        self.assertEqual(st["due"], 1)

    def test_counts_inserted_and_edits(self):
        self._add_source(7021, extra={"tier": "T0"})
        with mock.patch.object(tg_watch.fetcher, "crawl_source",
                               return_value=[{"inserted": 3, "edited": 1}]):
            st = tg_watch.watch_once(self.conn)
        self.assertEqual(st["crawled"], 1)
        self.assertEqual(st["new_items"], 3)
        self.assertEqual(st["fail"], 0)

    def test_error_does_not_abort_round(self):
        self._add_source(7022, extra={"tier": "T0"})
        self._add_source(7023, extra={"tier": "T0"})
        results = [[{"_error": "boom"}], [{"inserted": 2}]]
        with mock.patch.object(tg_watch.fetcher, "crawl_source",
                               side_effect=[results[0], results[1]]):
            st = tg_watch.watch_once(self.conn)
        self.assertEqual(st["fail"], 1)
        self.assertEqual(st["crawled"], 1)
        self.assertEqual(st["new_items"], 2)
        self.assertIn("boom", st["errors"][0])


class TestLockRetry(_TempDbCase):
    """撞锁原地重试（2026-10-05 诊断：6/239 轮 locked 全在主跑窗，损失 2min 轮次）。"""

    def test_locked_error_retries_in_place(self):
        self._add_source(7024, extra={"tier": "T0"})
        locked = sqlite3.OperationalError("database is locked")
        with mock.patch.object(
                tg_watch.fetcher, "crawl_source",
                side_effect=[locked, [{"inserted": 5}]]), \
             mock.patch.object(tg_watch.time, "sleep") as sleep_:
            st = tg_watch.watch_once(self.conn)
        # 重试成功：不计 fail，本轮照常推进
        self.assertEqual(st["fail"], 0)
        self.assertEqual(st["crawled"], 1)
        self.assertEqual(st["new_items"], 5)
        self.assertEqual(st["locked_retry"], ["[7024] 源7024"])
        sleep_.assert_called_once_with(tg_watch.LOCK_RETRY_WAIT_SEC)

    def test_locked_error_twice_counts_fail_not_crash(self):
        self._add_source(7025, extra={"tier": "T0"})
        locked = sqlite3.OperationalError("database is locked")
        with mock.patch.object(tg_watch.fetcher, "crawl_source",
                               side_effect=[locked, locked]), \
             mock.patch.object(tg_watch.time, "sleep"):
            st = tg_watch.watch_once(self.conn)
        self.assertEqual(st["fail"], 1)
        self.assertEqual(st["crawled"], 0)
        self.assertIn("撞锁重试仍失败", st["errors"][0])

    def test_non_locked_operational_error_reraises(self):
        # 只有锁竞争才重试：其它 DB 故障原样上抛，不掩盖
        self._add_source(7026, extra={"tier": "T0"})
        err = sqlite3.OperationalError("no such table: t_source")
        with mock.patch.object(tg_watch.fetcher, "crawl_source", side_effect=err), \
             mock.patch.object(tg_watch.time, "sleep") as sleep_:
            with self.assertRaises(sqlite3.OperationalError):
                tg_watch.watch_once(self.conn)
        sleep_.assert_not_called()

    def test_commit_locked_retries_once(self):
        class FakeConn:
            def __init__(self):
                self.calls = 0

            def commit(self):
                self.calls += 1
                if self.calls == 1:
                    raise sqlite3.OperationalError("database is locked")

        fake = FakeConn()
        with mock.patch.object(tg_watch.time, "sleep") as sleep_:
            tg_watch._commit_with_lock_retry(fake)
        self.assertEqual(fake.calls, 2)
        sleep_.assert_called_once_with(tg_watch.LOCK_RETRY_WAIT_SEC)

    def test_commit_non_locked_reraises(self):
        class FakeConn:
            def commit(self):
                raise sqlite3.OperationalError("no such table: x")

        with mock.patch.object(tg_watch.time, "sleep") as sleep_:
            with self.assertRaises(sqlite3.OperationalError):
                tg_watch._commit_with_lock_retry(FakeConn())
        sleep_.assert_not_called()


class TestSeedT0(_TempDbCase):
    def _seed_rows(self):
        self._add_source(7030)  # 纯 TG，无任何产出 → 不该入选
        self._add_source(7031)
        self.conn.execute(
            """INSERT INTO t_raw_item
               (profile_id, source_id, content_hash, title, raw_content, url, fetched_at)
               VALUES (?,?,?,?,?,?,?)""",
            (PROFILE_DEFAULT, 7031, "h31", "真羊毛", "正文", "https://t.me/s/ch7031/1",
             _ago(60)),
        )
        self.conn.commit()

    def test_dry_run_writes_nothing(self):
        self._seed_rows()
        st = tg_watch.seed_t0(self.conn, limit=5)
        self.assertTrue(st["dry"])
        self.assertEqual(st["changed"], 0)
        self.assertEqual([c["id"] for c in st["candidates"]], [7031])
        cfg = self.conn.execute(
            "SELECT extra_config FROM t_source WHERE id=7031").fetchone()["extra_config"]
        self.assertIsNone(cfg)

    def test_apply_marks_and_respects_limit(self):
        self._seed_rows()
        self._add_source(7032)
        self.conn.execute(
            """INSERT INTO t_raw_item
               (profile_id, source_id, content_hash, title, raw_content, url, fetched_at)
               VALUES (?,?,?,?,?,?,?)""",
            (PROFILE_DEFAULT, 7032, "h32", "真羊毛2", "正文", "https://t.me/s/ch7032/1",
             _ago(60)),
        )
        self.conn.commit()
        st = tg_watch.seed_t0(self.conn, limit=1, apply=True)
        self.assertEqual(st["changed"], 1)
        self.assertEqual(len(st["candidates"]), 1)
        marked = self.conn.execute(
            "SELECT COUNT(*) c FROM t_source WHERE json_extract(extra_config,'$.tier')='T0'"
        ).fetchone()["c"]
        self.assertEqual(marked, 1)

    def test_non_tg_sources_never_seeded(self):
        self._add_source(7033, stype="RSS")
        self.conn.execute(
            """INSERT INTO t_raw_item
               (profile_id, source_id, content_hash, title, raw_content, url, fetched_at)
               VALUES (?,?,?,?,?,?,?)""",
            (PROFILE_DEFAULT, 7033, "h33", "白嫖", "正文", "https://x.dev/a", _ago(60)),
        )
        self.conn.commit()
        st = tg_watch.seed_t0(self.conn, limit=5)
        self.assertEqual(st["candidates"], [])


if __name__ == "__main__":
    unittest.main()