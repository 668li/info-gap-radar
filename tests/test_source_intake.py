#!/usr/bin/env python3
"""
tests/test_source_intake.py — 信源接入内化三件套回归（ADR 0008）

锁定：
- F1 试抓 dry-run：run_scan(dry_run=True, source_id=N) 真实走 crawl_source，
  但事务回滚后 t_raw_item / 水位线 / 扫描日志零残留（crawl_source 打桩模拟写入）；
  非 dry-run 同桩正常落库（对照）
- F2 信号源：set_participation_mode 留痕 + signal_only_topic_ids 只收「全部证据
  来自 signal_only 源」的话题（混合佐证/无 rel 话题不受影响）；ledger_alive_top
  打标后 _admitted 判负（附录折叠，不占主榜席）
- F3 间隔自适应：高产减半（地板 60）/零产加倍（天花板 1440，已到顶不动）/
  X·浏览器·盯梢·失败源豁免 / PAUSED 不扫；audit 留痕 + 每日一次守卫 + dry-run 不写

fixture 用 tempfile 文件库（:memory: 是死胎——审查 P0-1）。零依赖：仅 unittest。
"""
from __future__ import annotations

import hashlib
import os
import shutil
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))

import db  # noqa: E402
import digest  # noqa: E402
import fetcher  # noqa: E402


def _mem_conn():
    fd, path = tempfile.mkstemp(suffix=".db")
    os.close(fd)
    db.init_db(path)
    conn = db.get_connection(path)
    return conn, path


def _mk_source(conn, name, source_type="HTML_LIST", interval=240,
               status="ACTIVE", fails=0):
    cur = conn.execute(
        "INSERT INTO t_source (profile_id, name, biz_url, source_type,"
        " crawl_interval_minutes, status, consecutive_fail_count)"
        " VALUES (?, ?, ?, ?, ?, ?, ?)",
        (db.PROFILE_DEFAULT, name, f"https://example.com/{name}", source_type,
         interval, status, fails))
    return cur.lastrowid


def _mk_raw(conn, source_id, title, days_ago=0):
    ts = (datetime.now(timezone.utc) - timedelta(days=days_ago)).strftime(
        "%Y-%m-%dT%H:%M:%S")
    conn.execute(
        "INSERT INTO t_raw_item (profile_id, source_id, content_hash, title,"
        " raw_content, fetched_at) VALUES (?, ?, ?, ?, ?, ?)",
        (db.PROFILE_DEFAULT, source_id,
         hashlib.sha256(f"{title}|{source_id}".encode()).hexdigest(),
         title, "内容", ts))


def _mk_topic_with_rel(conn, title, source_ids, howto=None, ref=None):
    cur = conn.execute(
        "INSERT INTO t_topic (profile_id, title, summary, circle_code, status,"
        " discovery_channel, applicable_profiles, welfare_howto, reference_url,"
        " deleted) VALUES (?, ?, '摘要', 'default', 'ACTIVE', 'user_reported',"
        " '[\"default\"],', ?, ?, 0)",
        (db.PROFILE_DEFAULT, title, howto, ref))
    tid = cur.lastrowid
    for sid in source_ids:
        rid = conn.execute(
            "INSERT INTO t_raw_item (profile_id, source_id, content_hash, title,"
            " raw_content, fetched_at) VALUES (?, ?, ?, ?, 'x',"
            " strftime('%Y-%m-%dT%H:%M:%S','now'))",
            (db.PROFILE_DEFAULT, sid,
             hashlib.sha256(f"rel-{tid}-{sid}".encode()).hexdigest(),
             f"raw-{tid}-{sid}")).lastrowid
        conn.execute(
            "INSERT INTO t_topic_source_rel (topic_id, raw_item_id, source_id,"
            " relation_type) VALUES (?, ?, ?, 'evidence')", (tid, rid, sid))
    return tid


class TestDryRunTrialFetch(unittest.TestCase):
    """F1 核心保证：dry-run 真抓但回滚零残留；同桩非 dry-run 正常落库。"""

    def setUp(self):
        self.conn, self.dbpath = _mem_conn()
        self.sid = _mk_source(self.conn, "试抓测试源")
        self.conn.commit()
        self._orig_crawl = fetcher.crawl_source

    def tearDown(self):
        fetcher.crawl_source = self._orig_crawl
        self.conn.close()
        if os.path.exists(self.dbpath):
            os.remove(self.dbpath)

    def _fake_crawl_writes(self, conn, source):
        """模拟 crawl_source 的真实副作用：写 t_raw_item + 水位线 + 探活状态。"""
        conn.execute(
            "INSERT INTO t_raw_item (profile_id, source_id, content_hash, title,"
            " raw_content, fetched_at) VALUES (?, ?, ?, ?, 'body',"
            " strftime('%Y-%m-%dT%H:%M:%S','now'))",
            (db.PROFILE_DEFAULT, source["id"],
             hashlib.sha256(str(source["id"]).encode()).hexdigest(),
             "试抓抓到的标题"))
        fetcher.set_watermark(conn, source["id"], 99)
        conn.execute("UPDATE t_source SET last_crawl_at="
                     "strftime('%Y-%m-%dT%H:%M:%S','now') WHERE id=?",
                     (source["id"],))
        return [{"inserted": 1, "count": 1, "filtered": 0, "external_links": []}]

    def test_dry_run_leaves_no_trace(self):
        fetcher.crawl_source = self._fake_crawl_writes
        stat = fetcher.run_scan(self.conn, source_id=self.sid, dry_run=True)
        self.assertTrue(stat.get("dry"))
        self.assertEqual(stat["new_items"], 1)
        self.assertEqual(self.conn.execute(
            "SELECT COUNT(*) c FROM t_raw_item").fetchone()["c"], 0)
        self.assertIsNone(fetcher.get_watermark(self.conn, self.sid))
        self.assertEqual(self.conn.execute(
            "SELECT COUNT(*) c FROM t_scan_log").fetchone()["c"], 0)
        self.assertIsNone(self.conn.execute(
            "SELECT last_crawl_at FROM t_source WHERE id=?",
            (self.sid,)).fetchone()["last_crawl_at"])

    def test_real_scan_with_same_stub_persists(self):
        fetcher.crawl_source = self._fake_crawl_writes
        stat = fetcher.run_scan(self.conn, source_id=self.sid)
        self.assertEqual(stat["new_items"], 1)
        self.assertEqual(self.conn.execute(
            "SELECT COUNT(*) c FROM t_raw_item").fetchone()["c"], 1)
        self.assertEqual(fetcher.get_watermark(self.conn, self.sid), 99)

    def test_dry_run_without_source_id_only_lists(self):
        stat = fetcher.run_scan(self.conn, dry_run=True)
        self.assertTrue(stat.get("dry"))
        self.assertEqual(self.conn.execute(
            "SELECT COUNT(*) c FROM t_raw_item").fetchone()["c"], 0,
            "清单模式绝不触发抓取")


class TestBatchEndRetry(unittest.TestCase):
    """批末对失败源定向重试（2026-10-06 时效修复：10-03 14:30 批 15% 成功率，
    该 3h 窗近全漏只能等下一批）。重试翻案的源计入 success/new_items，
    重试后仍失败才留在 fail；崩塌（成功率<50%）时批日志必须 WARN。"""

    def setUp(self):
        self.conn, self.dbpath = _mem_conn()
        self.sids = [_mk_source(self.conn, f"重试源{i}") for i in range(4)]
        self.conn.commit()
        self._orig_crawl = fetcher.crawl_source

    def tearDown(self):
        fetcher.crawl_source = self._orig_crawl
        self.conn.close()
        if os.path.exists(self.dbpath):
            os.remove(self.dbpath)

    def test_half_failed_recovered_by_retry(self):
        ok = [{"inserted": 2, "count": 2, "filtered": 0, "external_links": []}]
        err = [{"_error": "URLError: connection refused"}]
        # 4 源（id 序抓取）：源1/源4 成功、源2/源3 失败 → 批末重试源2 翻案、源3 仍失败。
        # 「重试时恢复」用主循环末次调用后的相位标记模拟。
        calls = {"n": 0}

        def crawl(conn, s):
            calls["n"] += 1
            if calls["n"] == 4:            # 主循环结束，进入批末重试前
                conn_phase["on"] = True
            if s["id"] == self.sids[1]:
                return ok if conn_phase["on"] else err
            if s["id"] == self.sids[2]:
                return err
            return ok

        conn_phase = {"on": False}
        fetcher.crawl_source = crawl
        stat = fetcher.run_scan(self.conn)
        self.assertEqual(stat["sources"], 4)
        self.assertEqual(stat["retried"], 2)
        self.assertEqual(stat["recovered"], 1)
        self.assertEqual(stat["success"], 3)
        self.assertEqual(stat["fail"], 1)
        self.assertEqual(stat["new_items"], 6)  # 源1/源4/源2(重试翻案) 各 +2
        # t_scan_log 里的成败与返回值一致（重试后口径）
        row = self.conn.execute(
            "SELECT success_count, fail_count FROM t_scan_log").fetchone()
        self.assertEqual(row["success_count"], 3)
        self.assertEqual(row["fail_count"], 1)

    def test_collapse_warns_when_majority_still_fail(self):
        # WARN 阈值 total>=5：补 2 源凑 6 源批次，1 成 5 败 → 必 WARN
        extra = [_mk_source(self.conn, f"崩塌源{i}") for i in range(2)]
        self.conn.commit()
        all_ids = self.sids + extra
        err = [{"_error": "SSLEOFError"}]
        ok = [{"inserted": 1, "count": 1, "filtered": 0, "external_links": []}]
        fetcher.crawl_source = lambda conn, s: (ok if s["id"] == all_ids[0] else err)
        import io
        from contextlib import redirect_stdout
        buf = io.StringIO()
        with redirect_stdout(buf):
            stat = fetcher.run_scan(self.conn)
        out = buf.getvalue()
        self.assertEqual(stat["fail"], 5)
        self.assertEqual(stat["success"], 1)
        self.assertIn("[WARN]", out)
        self.assertIn("[retry]", out)

    def test_all_success_skips_retry(self):
        ok = [{"inserted": 1, "count": 1, "filtered": 0, "external_links": []}]
        calls = {"n": 0}

        def crawl(conn, s):
            calls["n"] += 1
            return ok

        fetcher.crawl_source = crawl
        stat = fetcher.run_scan(self.conn)
        self.assertEqual(stat["retried"], 0)
        self.assertEqual(stat["recovered"], 0)
        self.assertEqual(calls["n"], 4)  # 无重试：每源恰好抓一次


class TestParticipationMode(unittest.TestCase):
    """F2：留痕 + signal_only 独供话题判定 + ledger 准入判负。"""

    def setUp(self):
        self.conn, self.dbpath = _mem_conn()
        self.sid_editorial = _mk_source(self.conn, "正经源")
        self.sid_signal = _mk_source(self.conn, "讨论源")
        self.conn.commit()

    def tearDown(self):
        self.conn.close()
        if os.path.exists(self.dbpath):
            os.remove(self.dbpath)

    def test_setter_and_audit(self):
        st = fetcher.set_participation_mode(self.conn, "讨论", "signal_only")
        self.assertEqual(st["to"], "signal_only")
        self.assertEqual(self.conn.execute(
            "SELECT participation_mode FROM t_source WHERE id=?",
            (self.sid_signal,)).fetchone()["participation_mode"], "signal_only")
        self.assertEqual(self.conn.execute(
            "SELECT COUNT(*) c FROM t_audit_log WHERE action='source_participation'"
        ).fetchone()["c"], 1)
        with self.assertRaises(ValueError):
            fetcher.set_participation_mode(self.conn, "讨论", "hidden")
        with self.assertRaises(LookupError):
            fetcher.set_participation_mode(self.conn, 999999, "editorial")

    def test_signal_only_topic_ids_and_admission(self):
        fetcher.set_participation_mode(self.conn, "讨论", "signal_only")
        # 种子全部带真 howto+深链（否则连 pool 都进不了——B 层三正则不命中的
        # 话题在 ledger_pool 之外，测不到准入判负）
        t_editorial = _mk_topic_with_rel(self.conn, "editorial 源独供",
                                         [self.sid_editorial],
                                         howto="活动页 → 领取", ref="https://a.com/p/1")
        t_signal = _mk_topic_with_rel(self.conn, "signal 源独供",
                                      [self.sid_signal],
                                      howto="活动页 → 领取", ref="https://b.com/p/2")
        t_mixed = _mk_topic_with_rel(self.conn, "混合佐证",
                                     [self.sid_signal, self.sid_editorial],
                                     howto="活动页 → 领取", ref="https://c.com/p/3")
        t_norel = _mk_topic_with_rel(self.conn, "无 rel 话题", [],
                                     howto="活动页 → 领取", ref="https://d.com/p/4")
        self.conn.commit()
        self.assertEqual(digest.signal_only_topic_ids(self.conn), {t_signal},
                         "混合佐证/无 rel 话题不受信号源影响")
        alive = {t["id"]: t for t in digest.ledger_alive_top(self.conn)}
        self.assertTrue(alive[t_signal].get("_signal_only"))
        self.assertFalse(alive[t_signal]["_admitted"],
                         "signal_only 独供话题主榜准入判负（附录折叠）")
        self.assertTrue(alive[t_editorial]["_admitted"])
        self.assertTrue(alive[t_mixed]["_admitted"], "有 editorial 佐证照常准入")
        self.assertIn(t_norel, alive, "无 rel 话题默认 editorial 语义")


class TestTuneIntervals(unittest.TestCase):
    """F3：高产减半 / 零产加倍 / 天花板与豁免 / 每日守卫 / dry-run。"""

    def setUp(self):
        self.conn, self.dbpath = _mem_conn()
        self.s_fast = _mk_source(self.conn, "高产源", interval=240)
        self.s_idle = _mk_source(self.conn, "空转源", interval=100)
        self.s_dormant = _mk_source(self.conn, "沉睡源", interval=2000)
        self.s_x = _mk_source(self.conn, "X源", source_type="BROWSER_X", interval=720)
        self.s_browser = _mk_source(self.conn, "浏览器源",
                                    source_type="BROWSER_DISCOURSE", interval=492)
        self.s_fail = _mk_source(self.conn, "失败源", interval=240, fails=2)
        self.s_mid = _mk_source(self.conn, "中间源", interval=240)
        self.s_paused = _mk_source(self.conn, "停用源", interval=240, status="PAUSED")
        for i in range(fetcher._TUNE_HIGH_YIELD):        # 恰好达高产线
            _mk_raw(self.conn, self.s_fast, f"快条目{i}")
        for i in range(fetcher._TUNE_HIGH_YIELD + 10):
            _mk_raw(self.conn, self.s_fail, f"失败源条目{i}")
        for i in range(10):                              # 中间态：不调
            _mk_raw(self.conn, self.s_mid, f"中条目{i}")
        self.conn.commit()

    def tearDown(self):
        self.conn.close()
        if os.path.exists(self.dbpath):
            os.remove(self.dbpath)

    def _interval(self, sid):
        return self.conn.execute(
            "SELECT crawl_interval_minutes FROM t_source WHERE id=?",
            (sid,)).fetchone()["crawl_interval_minutes"]

    def test_tune_rules_and_daily_guard(self):
        st = fetcher.tune_intervals(self.conn)
        self.assertEqual(self._interval(self.s_fast), 120, "高产减半")
        self.assertEqual(self._interval(self.s_idle), 200, "零产加倍")
        self.assertEqual(self._interval(self.s_dormant), 2000, "已到天花板不再动")
        self.assertEqual(self._interval(self.s_x), 720, "X 红线源豁免")
        self.assertEqual(self._interval(self.s_browser), 492, "浏览器源豁免")
        self.assertEqual(self._interval(self.s_fail), 240, "失败源不动")
        self.assertEqual(self._interval(self.s_mid), 240, "中间产出不动")
        self.assertEqual(self._interval(self.s_paused), 240, "PAUSED 不扫")
        self.assertEqual(self.conn.execute(
            "SELECT COUNT(*) c FROM t_audit_log WHERE action='interval_tune'"
        ).fetchone()["c"], 1)
        st2 = fetcher.tune_intervals(self.conn)
        self.assertIn("skipped", st2, "同日二次调用被守卫拦截")

    def test_dry_run_computes_without_writes(self):
        st = fetcher.tune_intervals(self.conn, dry_run=True)
        self.assertTrue(st["dry"])
        self.assertGreater(st["speedup"], 0)
        self.assertEqual(self._interval(self.s_fast), 240, "dry-run 不写库")
        self.assertEqual(self.conn.execute(
            "SELECT COUNT(*) c FROM t_audit_log WHERE action='interval_tune'"
        ).fetchone()["c"], 0)


if __name__ == "__main__":
    unittest.main()
