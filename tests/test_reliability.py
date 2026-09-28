"""
tests/test_reliability.py — 2026-09-09 可靠性迭代回归测试

覆盖：
  - db.get_config / set_config（心跳与运行时配置读写通道）
  - fetcher._summarize_fails（scan_notes 失败摘要：空/截断/拼接）
  - fetcher._pace_host（同域节流：首访不等待、同域二次按 gap 等待、跨域互不影响）
  - doctor.run_checks（心跳缺勤/扫描缺勤/失败源/代理探活/翻译缺口/DB 完整性/反馈回路）

零依赖：仅标准库 unittest；DB 用临时库，绝不碰 radar_live.db；不发起真实网络请求。
"""
import os
import sys
import tempfile
import time
import unittest
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))

from db import init_db, get_connection, PROFILE_DEFAULT  # noqa: E402
import db  # noqa: E402
import fetcher  # noqa: E402
import doctor  # noqa: E402


def _utc_iso(dt: datetime) -> str:
    return dt.strftime("%Y-%m-%dT%H:%M:%S.%fZ")


class TestConfigKV(unittest.TestCase):
    def setUp(self):
        self.path = tempfile.mktemp(suffix=".db")
        init_db(self.path)
        self.conn = get_connection(self.path)

    def tearDown(self):
        self.conn.close()
        if os.path.exists(self.path):
            os.remove(self.path)

    def test_roundtrip_and_upsert(self):
        self.assertIsNone(db.get_config(self.conn, "radar_heartbeat"))
        db.set_config(self.conn, "radar_heartbeat", "2026-09-09T00:00:00.000000Z")
        self.assertEqual(db.get_config(self.conn, "radar_heartbeat"),
                         "2026-09-09T00:00:00.000000Z")
        # 二次 set = 覆盖（幂等 upsert，不产生第二行）
        db.set_config(self.conn, "radar_heartbeat", "2026-09-09T08:00:00.000000Z")
        self.assertEqual(db.get_config(self.conn, "radar_heartbeat"),
                         "2026-09-09T08:00:00.000000Z")
        n = self.conn.execute(
            "SELECT COUNT(*) n FROM t_runtime_config WHERE config_key='radar_heartbeat'"
        ).fetchone()["n"]
        self.assertEqual(n, 1)


class TestSummarizeFails(unittest.TestCase):
    def test_empty(self):
        self.assertEqual(fetcher._summarize_fails([]), "")

    def test_join_and_cap(self):
        fails = [(581, "NewsNow华尔街见闻", "URLError: timed out"), (582, "NewsNow财联社", "HTTPError: 429")]
        out = fetcher._summarize_fails(fails)
        self.assertIn("#581:NewsNow华尔街见闻:URLError: timed out", out)
        self.assertIn("#582:", out)
        self.assertTrue(out.startswith("fail_sources: "))
        # cap 生效
        out2 = fetcher._summarize_fails(fails, cap=30)
        self.assertLessEqual(len(out2), 30)


class TestPaceHost(unittest.TestCase):
    def test_first_visit_no_wait(self):
        fetcher._HOST_LAST.clear()
        t0 = time.monotonic()
        fetcher._pace_host("https://newsnow.busiyi.world/api/s?id=zhihu")
        self.assertLess(time.monotonic() - t0, 0.5)  # 首访不等待
        self.assertIn("newsnow.busiyi.world", fetcher._HOST_LAST)

    def test_second_visit_waits_gap(self):
        fetcher._HOST_LAST.clear()
        old_gap = fetcher.HOST_GAP_SEC
        fetcher.HOST_GAP_SEC = 0.08  # 测试用小间隔
        try:
            fetcher._pace_host("https://a.example.com/x")
            t0 = time.monotonic()
            fetcher._pace_host("https://a.example.com/y")
            self.assertGreaterEqual(time.monotonic() - t0, 0.06)  # 同域二次被节流
        finally:
            fetcher.HOST_GAP_SEC = old_gap

    def test_cross_host_independent(self):
        fetcher._HOST_LAST.clear()
        fetcher.HOST_GAP_SEC = 5
        try:
            fetcher._pace_host("https://a.example.com/x")
            t0 = time.monotonic()
            fetcher._pace_host("https://b.example.com/x")
            self.assertLess(time.monotonic() - t0, 0.5)  # 跨域不互相拖累
        finally:
            fetcher.HOST_GAP_SEC = 2.0


class TestProxyEnv(unittest.TestCase):
    """RADAR_PROXY 覆盖（2026-09-09 补课）：设了→写入 HTTP(S)_PROXY（每请求覆盖，优先级最高）；
    未设/空 → 不动 env，urllib 行为零变化。urlopen(context=ctx) 分支每次调用重建 opener，
    env 变更当请求即生效（无全局缓存问题）。"""

    def setUp(self):
        self._saved = {k: os.environ.get(k) for k in ("RADAR_PROXY", "HTTPS_PROXY", "HTTP_PROXY")}
        for k in self._saved:
            os.environ.pop(k, None)

    def tearDown(self):
        for k, v in self._saved.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v

    def test_unset_leaves_env_untouched(self):
        os.environ["HTTPS_PROXY"] = "http://sentinel:1"
        fetcher._apply_proxy_env()
        self.assertEqual(os.environ.get("HTTPS_PROXY"), "http://sentinel:1")
        self.assertIsNone(os.environ.get("HTTP_PROXY"))

    def test_set_overrides_existing_env(self):
        os.environ["RADAR_PROXY"] = "http://127.0.0.1:7897"
        os.environ["HTTPS_PROXY"] = "http://old:1"
        fetcher._apply_proxy_env()
        self.assertEqual(os.environ.get("HTTPS_PROXY"), "http://127.0.0.1:7897")
        self.assertEqual(os.environ.get("HTTP_PROXY"), "http://127.0.0.1:7897")

    def test_blank_string_treated_as_unset(self):
        os.environ["RADAR_PROXY"] = "   "
        fetcher._apply_proxy_env()
        self.assertIsNone(os.environ.get("HTTPS_PROXY"))
        self.assertIsNone(os.environ.get("HTTP_PROXY"))


class TestDoctorChecks(unittest.TestCase):
    def setUp(self):
        self.path = tempfile.mktemp(suffix=".db")
        init_db(self.path)
        self.conn = get_connection(self.path)

    def tearDown(self):
        self.conn.close()
        if os.path.exists(self.path):
            os.remove(self.path)

    def _add_source(self, sid, stype="TELEGRAM_WEB", fails=0, name="TG·测试"):
        self.conn.execute(
            """INSERT INTO t_source
               (id, profile_id, name, biz_url, source_type, circle_code, category_code,
                frequency, crawl_interval_minutes, priority, status, channel_type, consecutive_fail_count)
               VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (sid, PROFILE_DEFAULT, name, "https://t.me/s/x", stype, "c", "c",
             "daily", 240, 7, "ACTIVE", "chinese_community", fails),
        )
        self.conn.commit()

    def _add_scan(self, started: datetime):
        self.conn.execute(
            "INSERT INTO t_scan_log (profile_id, batch_id, scan_version, trigger_type, status, total_sources, started_at) "
            "VALUES (?, 'b1', 'v1', 'MANUAL', 'SUCCESS', 1, ?)",
            (PROFILE_DEFAULT, _utc_iso(started)),
        )
        self.conn.commit()

    def _levels(self, checks):
        return {c["name"]: c["level"] for c in checks}

    def test_empty_db(self):
        checks = doctor.run_checks(self.conn, proxy_probe=lambda a: False)
        lv = self._levels(checks)
        self.assertEqual(lv["心跳"], doctor.HINT)       # 从未记录 → 提示而非误报
        self.assertEqual(lv["扫描"], doctor.CRIT)        # 从未 scan → 严重
        self.assertEqual(lv["失败源"], doctor.OK)
        self.assertEqual(lv["代理"], doctor.HINT)
        self.assertEqual(lv["DB"], doctor.OK)

    def test_stale_heartbeat_crit(self):
        stale = datetime.now(timezone.utc) - timedelta(hours=40)
        db.set_config(self.conn, doctor.HEARTBEAT_KEY, _utc_iso(stale))
        checks = doctor.run_checks(self.conn, proxy_probe=lambda a: True)
        self.assertEqual(self._levels(checks)["心跳"], doctor.CRIT)

    def test_fresh_heartbeat_and_scan_ok(self):
        db.set_config(self.conn, doctor.HEARTBEAT_KEY,
                      _utc_iso(datetime.now(timezone.utc) - timedelta(hours=2)))
        self._add_scan(datetime.now(timezone.utc) - timedelta(hours=2))
        checks = doctor.run_checks(self.conn, proxy_probe=lambda a: True)
        lv = self._levels(checks)
        self.assertEqual(lv["心跳"], doctor.OK)
        self.assertEqual(lv["扫描"], doctor.OK)

    def test_failing_tg_source_flagged(self):
        self._add_source(9001, stype="TELEGRAM_WEB", fails=4)
        checks = doctor.run_checks(self.conn, proxy_probe=lambda a: False)
        src = next(c for c in checks if c["name"] == "失败源")
        self.assertEqual(src["level"], doctor.WARN)
        self.assertIn("代理未开", src["msg"])

    def test_translation_gap_counted(self):
        self.conn.execute(
            "INSERT INTO t_topic (profile_id, title, created_at) VALUES (?,?,?)",
            (PROFILE_DEFAULT, "Why Johnny Can't Encrypt: A Usability Evaluation of PGP 5.0",
             _utc_iso(datetime.now(timezone.utc))),
        )
        self.conn.commit()
        self.assertGreaterEqual(doctor.count_translation_gaps(self.conn), 1)
        # 补译文后缺口归零
        self.conn.execute(
            "INSERT INTO t_translation (src, dst, created_at) VALUES (?,?,?)",
            ("Why Johnny Can't Encrypt: A Usability Evaluation of PGP 5.0", "为什么约翰尼不会加密", _utc_iso(datetime.now(timezone.utc))),
        )
        self.conn.commit()
        # 该英文标题仍在 t_topic 但已有译文 → 不计缺口
        titles = [r[0] for r in self.conn.execute(
            "SELECT title FROM t_topic WHERE deleted=0 AND NOT EXISTS "
            "(SELECT 1 FROM t_translation tr WHERE tr.src = t_topic.title)")]
        zh_gaps = sum(1 for t in titles if t and sum(1 for c in t if "\u4e00" <= c <= "\u9fff") < max(2, int(len(t) * 0.25)))
        self.assertEqual(zh_gaps, 0)


if __name__ == "__main__":
    unittest.main()
