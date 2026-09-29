"""
tests/test_digest_rules.py — 用户 2026-08-21 固化的日报四规则回归测试

规则① 全历史去重：digest_reported_ids 只增不删；generate 初始排除集=全部历史已报道。
规则② 主动搜索：--search 通道 _active_search 在空库不炸（不联网冒烟）。
规则③ 口径一致：简报头部含口径声明行。
规则④ 自检：_self_check 零重复判定 + 简报尾部自检行。

零依赖：仅标准库 unittest；DB 用临时库，绝不碰 radar_live.db。
"""
import os
import sys
import tempfile
import unittest
from datetime import date, datetime, timezone, timedelta
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))

from db import init_db, get_connection, PROFILE_DEFAULT, DEFAULT_DB_PATH  # noqa: E402
import db  # noqa: E402
import digest  # noqa: E402


def _mk_topic(i: int, title: str = "话题", created: str = "2026-08-21T00:00:00.000000Z") -> dict:
    return {
        "id": i, "legacy_id": f"t{i:03d}", "title": f"{title}{i}", "status": "ACTIVE",
        "info_gap_degree": 3, "comprehensive_score": 3.0 + (i % 5) * 0.1,
        "value_score": 2.0, "urgency_score": 2.0, "accessibility_score": 3.0,
        "source_count": 1, "identity_fit": 0.6, "farm_score": 0.0, "farm_tags": "",
        "personal_score": 1.0, "novelty_score": 0.8, "applicable_profiles": '["default"]',
        "ai_vendor_welfare_type": None, "platform_command": None,
        "discovery_channel": "user_reported", "launch_date": None, "next_verify_due": None,
        "circle_code": "default", "reference_url": None, "community_signal": None,
        "usefulness_note": None, "est_value_cny": None, "created_at": created,
    }


class TestReportedPersistence(unittest.TestCase):
    def setUp(self):
        self.path = tempfile.mktemp(suffix=".db")
        init_db(self.path)
        self.conn = get_connection(self.path)

    def tearDown(self):
        self.conn.close()
        if os.path.exists(self.path):
            os.remove(self.path)

    def test_save_load_roundtrip(self):
        self.assertEqual(digest._load_reported(self.conn), set())
        digest._save_reported(self.conn, {"1", "t013", "42"})
        self.assertEqual(digest._load_reported(self.conn), {"1", "t013", "42"})
        # 再次 save（追加语义：覆盖写入，不丢旧）
        digest._save_reported(self.conn, {"1", "7"})
        self.assertEqual(digest._load_reported(self.conn), {"1", "7"})

    def test_audit_reported_ids_backfill(self):
        # 空库无 audit → 空集合
        self.assertEqual(digest._audit_reported_ids(self.conn), set())
        # 插入两条历史 digest 记录 → 回填各席 id（数字与字符串混存）
        import json
        for detail in (
            {"leap": [1, 2], "main": [3], "stranger": [4], "novel": []},
            {"leap": [], "main": [5, "t013"], "stranger": [], "novel": [6]},
        ):
            self.conn.execute(
                "INSERT INTO t_audit_log (profile_id, actor, action, target_type, target_id, detail)"
                " VALUES (?, 'system', 'digest', 'report', '2026-08-20', ?)",
                (PROFILE_DEFAULT, json.dumps(detail, ensure_ascii=False)),
            )
        self.conn.commit()
        got = digest._audit_reported_ids(self.conn)
        self.assertEqual(got, {"1", "2", "3", "4", "5", "6", "t013"})

    def test_load_reported_first_run_backfills_from_audit(self):
        import json
        self.conn.execute(
            "INSERT INTO t_audit_log (profile_id, actor, action, target_type, target_id, detail)"
            " VALUES (?, 'system', 'digest', 'report', '2026-08-19', ?)",
            (PROFILE_DEFAULT, json.dumps({"leap": [10], "main": [], "stranger": [], "novel": []})),
        )
        self.conn.commit()
        self.assertEqual(digest._load_reported(self.conn), {"10"})


class TestSelfCheck(unittest.TestCase):
    def test_zero_duplicate(self):
        ok, n = digest._self_check({1, 2, 3}, {"4", "5"})
        self.assertTrue(ok)
        self.assertEqual(n, 0)

    def test_has_duplicate(self):
        ok, n = digest._self_check({1, 2, "t013"}, {"2", "t013"})
        self.assertFalse(ok)
        self.assertEqual(n, 2)

    def test_str_normalization(self):
        # 数字 42 与字符串 "42" 视为同一报道
        ok, n = digest._self_check({42}, {"42"})
        self.assertFalse(ok)
        self.assertEqual(n, 1)


class TestFreshness(unittest.TestCase):
    def test_counts_recent_created(self):
        # 用相对"现在"的日期，避免测试被运行时钟漂移搞挂（原来硬编码 2026-08-21 为"今天"）。
        now = datetime.now(timezone.utc)
        today = (now.strftime("%Y-%m-%dT%H:%M:%S.") + f"{now.microsecond:06d}Z")
        within7 = ((now - timedelta(days=5)).strftime("%Y-%m-%dT%H:%M:%S.") +
                   f"{(now - timedelta(days=5)).microsecond:06d}Z")
        old = ((now - timedelta(days=40)).strftime("%Y-%m-%dT%H:%M:%S.") +
               f"{(now - timedelta(days=40)).microsecond:06d}Z")
        topics = [
            _mk_topic(1, created=today),   # 今天 → 新鲜
            _mk_topic(2, created=within7),  # 7 天内
            _mk_topic(3, created=old),     # 存量
            _mk_topic(4, created=None),     # 无时间 → 存量
        ]
        s = digest._freshness_stats(topics)
        self.assertEqual(s["fresh_7d"], 2)
        self.assertEqual(s["total"], 4)


class TestActiveSearchSmoke(unittest.TestCase):
    def test_empty_db_no_crash(self):
        """空库 run_scan 应立即返回空统计，不联网不炸（规则②通道可用性）。"""
        self.path = tempfile.mktemp(suffix=".db")
        init_db(self.path)
        conn = get_connection(self.path)
        try:
            r = digest._active_search(conn)
            self.assertIn("new_raw", r)
            self.assertIn("created", r)
        finally:
            conn.close()
            if os.path.exists(self.path):
                os.remove(self.path)


class TestGenerateDedup(unittest.TestCase):
    """规则① 集成：generate 的报道 ids 不得与预置 reported 集合有交集。"""

    def setUp(self):
        self.path = tempfile.mktemp(suffix=".db")
        init_db(self.path)
        self.conn = get_connection(self.path)
        # generate() 内部 get_connection() 无参 → 必须 patch 默认参数指向 temp 库，
        # 否则会连到真实 radar_live.db（harness 已知坑）
        self._orig_defaults = db.get_connection.__defaults__
        db.get_connection.__defaults__ = (self.path,)
        # 10 个话题；预置 reported 覆盖前 6 个（id 1-6），剩余 7-10 为"未报道"
        self._orig_report_dir = digest.REPORT_DIR
        digest.REPORT_DIR = Path(tempfile.mkdtemp(prefix="digest_test_"))

    def tearDown(self):
        db.get_connection.__defaults__ = self._orig_defaults
        self.conn.close()
        digest.REPORT_DIR = self._orig_report_dir
        if os.path.exists(self.path):
            os.remove(self.path)

    def test_reported_ids_never_repicked(self):
        for i in range(1, 11):
            self.conn.execute(
                "INSERT INTO t_topic (profile_id, title, summary, circle_code, status,"
                " info_gap_degree, discovery_channel, applicable_profiles, created_at)"
                " VALUES (?, ?, '测试摘要', 'default', 'ACTIVE', 4, 'user_reported', '[\"default\"]',"
                " strftime('%Y-%m-%dT%H:%M:%fZ','now'))",
                (PROFILE_DEFAULT, f"话题{i}",),
            )
        self.conn.commit()
        digest._save_reported(self.conn, {"1", "2", "3", "4", "5", "6"})
        digest.generate(date_str="2026-08-21", rescore=False)
        # 今日已报道集合（含归档）不应含历史 id
        reported_now = digest._load_reported(self.conn)
        self.assertTrue(reported_now >= {"1", "2", "3", "4", "5", "6"})
        new_ids = reported_now - {"1", "2", "3", "4", "5", "6"}
        self.assertTrue(len(new_ids) > 0, "去重后仍应能选出未报道话题")
        self.assertTrue(all(int(x) in range(7, 11) or not x.isdigit() for x in new_ids),
                        f"新报道 {new_ids} 混入了历史 id")

    def test_report_contains_selfcheck_line(self):
        for i in range(1, 6):
            self.conn.execute(
                "INSERT INTO t_topic (profile_id, title, summary, circle_code, status,"
                " info_gap_degree, discovery_channel, applicable_profiles, created_at)"
                " VALUES (?, ?, '测试摘要', 'default', 'ACTIVE', 4, 'user_reported', '[\"default\"]',"
                " strftime('%Y-%m-%dT%H:%M:%fZ','now'))",
                (PROFILE_DEFAULT, f"话题{i}",),
            )
        self.conn.commit()
        out = digest.generate(date_str="2026-08-21", rescore=False)
        text = Path(out).read_text(encoding="utf-8")
        self.assertIn("## 🎭 情景推演", text)
        self.assertIn("✅ **自检**", text)           # 规则④ 自检行
        self.assertIn("📌 **口径**", text)           # 规则③ 口径声明行
        self.assertIn("只推全新信息", text)


class TestWelfareMarkTitleSink(unittest.TestCase):
    """三态标注：标题死词沉底（2026-09-26 调研员事故 #672：标题【已结束】却标 ✅）"""

    TODAY = "2026-09-26"

    def test_title_dead_word_sinks(self):
        t = {"title": "【已结束】小米 MiMo 问卷送 50 元 token", "title_zh": None,
             "welfare_status": "可领", "welfare_expiry": None}
        self.assertEqual(digest._welfare_mark(t, self.TODAY), "💀")

    def test_title_zh_dead_word_sinks(self):
        t = {"title": "Mimo survey", "title_zh": "小米问卷活动已过期",
             "welfare_status": "可领", "welfare_expiry": None}
        self.assertEqual(digest._welfare_mark(t, self.TODAY), "💀")

    def test_title_plain_end_phrase_not_sunk(self):
        # 窄词表防误伤：裸"结束"（如"周末结束前领"）不判死
        t = {"title": "周末结束前领 50 元算力券", "title_zh": None,
             "welfare_status": None, "welfare_expiry": None}
        self.assertEqual(digest._welfare_mark(t, self.TODAY), "⏳")

    def test_status_dead_still_sinks(self):
        t = {"title": "完全正常的标题", "title_zh": None,
             "welfare_status": "已领完", "welfare_expiry": None}
        self.assertEqual(digest._welfare_mark(t, self.TODAY), "💀")

    def test_expiry_past_sinks(self):
        t = {"title": "正常标题", "title_zh": None,
             "welfare_status": "可领", "welfare_expiry": "2026-09-01"}
        self.assertEqual(digest._welfare_mark(t, self.TODAY), "💀")


class TestWelfareMarkFieldFirstExpiry(unittest.TestCase):
    """截止字段优先口径（2026-09-28 第八轮）：welfare_expiry 非空即 ISO——
    写入口过 welfare_enrich.ensure_iso_expiry 守卫（相对词换算富化日+N、散文置
    NULL），存量由 migrate.backfill_welfare_expiry 回填。渲染期只认 ISO、不再对
    散文做正则猜测：#1285 事故即核验批注「领取后1年有效（无全局截止，2026-09-27
    官方页核验）」被正则抠出日期，全库唯一可兑现条目被误杀进💀区。
    （取代第五轮的中文散文渲染期解析——转换前移到写入/回填层。）
    """

    TODAY = "2026-09-27"

    def _t(self, expiry):
        return {"title": "正常标题", "title_zh": None,
                "welfare_status": "可领", "welfare_expiry": expiry}

    def test_iso_past_sinks(self):
        self.assertEqual(digest._welfare_mark(self._t("2026-09-01"), self.TODAY), "💀")

    def test_iso_future_kept(self):
        self.assertEqual(digest._welfare_mark(self._t("2026-09-30"), self.TODAY), "✅")

    def test_prose_expiry_never_date_sunk(self):
        # 散文/批注一律不判过期——#1285：批注内嵌日期不得再触发💀
        for raw in ("截止至2025年2月", "2026年9月1日", "至2026/9/30",
                    "过期时间 9月6日", "3天", "随时可领",
                    "领取后1年有效（无全局截止，2026-09-27 官方页核验）"):
            self.assertEqual(digest._welfare_mark(self._t(raw), self.TODAY), "✅",
                             f"非 ISO 值不得被判死: {raw!r}")

    def test_parse_iso_expiry_strict(self):
        self.assertEqual(digest._parse_iso_expiry("2026-09-30"), date(2026, 9, 30))
        self.assertEqual(digest._parse_iso_expiry("2026-09-30T08:00:00Z"),
                         date(2026, 9, 30))
        for raw in ("9天", "截止至2025年2月", "2026/9/30", "随时可领", "", None):
            self.assertIsNone(digest._parse_iso_expiry(raw), f"不猜: {raw!r}")


class TestProvenanceUrlGate(unittest.TestCase):
    """出处 URL 可用性判定（2026-09-27 第五轮 TDD）：宪法 §〇.3 出处闸原只查
    `startswith('http')`，搜索引擎泛首页（#1342 的 https://google.com/）也算
    「有出处」——点击领取路径即断链。规则：泛首页主机且无有效路径 = 无出处；
    同主机的深链（x.com/status/…、v2ex.com/t/…）仍是合法出处。"""

    def test_generic_homepage_rejected(self):
        for u in ("https://google.com/", "http://baidu.com", "https://www.google.com/",
                  "https://bing.com/", "https://duckduckgo.com"):
            self.assertFalse(digest._is_usable_provenance_url(u), f"泛首页应拒绝: {u}")

    def test_deep_link_kept(self):
        for u in ("https://x.com/user/status/2103525609162883302",
                  "https://www.v2ex.com/t/1243373",
                  "https://t.me/s/linux_do_channel/518861",
                  "https://university.aliyun.com/action/tiaozhanbei",
                  "https://cloud.siliconflow.cn"):
            self.assertTrue(digest._is_usable_provenance_url(u), f"深链/官方页应保留: {u}")

    def test_garbage_rejected(self):
        for u in ("", None, "javascript:void(0)", "ftp://example.com/file",
                  "https://google.com"):
            self.assertFalse(digest._is_usable_provenance_url(u))


if __name__ == "__main__":
    unittest.main()
