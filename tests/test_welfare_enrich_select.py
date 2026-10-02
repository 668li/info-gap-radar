"""
tests/test_welfare_enrich_select.py — 富化跨源候选选择（2026-09-26 富化前移）回归测试

覆盖 welfare_enrich.select_welfare_topics 的两种模式：
  ① source_id>0：单源模式不变（只选该源未富化话题）
  ② source_id=0：跨源模式——带出处 URL、未富化、未被反馈杀死，
    按 est_value_cny > comprehensive_score 降序
  ③ resolve_topic_url 取得到出处 URL

零依赖：仅标准库 unittest；DB 用临时库，绝不碰 radar_live.db。
"""
import os
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))

from db import init_db, get_connection, PROFILE_DEFAULT  # noqa: E402
import welfare_enrich  # noqa: E402


def _mk_source(conn, name: str) -> int:
    cur = conn.execute(
        "INSERT INTO t_source (profile_id, name, biz_url, source_type,"
        " crawl_interval_minutes, priority, status)"
        " VALUES (?, ?, ?, 'rss', 240, 5, 'ACTIVE')",
        (PROFILE_DEFAULT, name, f"https://{name}.example.com"),
    )
    return cur.lastrowid


def _mk_topic_with_url(conn, title: str, source_id: int, url: str | None,
                       est: float | None = None, cs: float = 3.0,
                       welfare_status: str | None = None,
                       enriched: bool = False,
                       discovery_channel: str = "user_reported") -> int:
    cur = conn.execute(
        "INSERT INTO t_topic (profile_id, title, summary, circle_code, status,"
        " discovery_channel, applicable_profiles, comprehensive_score, est_value_cny,"
        " welfare_status, welfare_enriched_at, created_at)"
        " VALUES (?, ?, '摘要', 'default', 'ACTIVE', ?, '[\"default\"]', ?, ?, ?, ?,"
        " strftime('%Y-%m-%dT%H:%M:%fZ','now'))",
        (PROFILE_DEFAULT, title, discovery_channel, cs, est, welfare_status,
         "2026-09-26T00:00:00Z" if enriched else None),
    )
    if url is not None:
        raw = conn.execute(
            "INSERT INTO t_raw_item (profile_id, source_id, content_hash, title, url,"
            " raw_content, fetched_at) VALUES (?, ?, ?, ?, ?, '内容',"
            " strftime('%Y-%m-%dT%H:%M:%fZ','now'))",
            (PROFILE_DEFAULT, source_id, f"hash{title}{source_id}", title, url),
        )
        conn.execute(
            "INSERT INTO t_topic_source_rel (topic_id, raw_item_id, source_id) VALUES (?, ?, ?)",
            (cur.lastrowid, raw.lastrowid, source_id),
        )
    return cur.lastrowid


class TestCrossSourceSelect(unittest.TestCase):
    def setUp(self):
        fd, self.path = tempfile.mkstemp(suffix=".db")
        os.close(fd)
        init_db(self.path)
        self.conn = get_connection(self.path)
        self.s1 = _mk_source(self.conn, "福利板")
        self.s2 = _mk_source(self.conn, "V2EX")

    def tearDown(self):
        self.conn.close()
        if os.path.exists(self.path):
            os.remove(self.path)

    def _seed(self):
        self.t_low = _mk_topic_with_url(self.conn, "低价值", self.s1,
                                        "https://linux.do/t/topic/111", est=50.0)
        self.t_high = _mk_topic_with_url(self.conn, "高价值", self.s2,
                                         "https://www.v2ex.com/t/1240510", est=500.0)
        self.t_no_url = _mk_topic_with_url(self.conn, "无URL", self.s2, None, est=999.0)
        self.t_dead = _mk_topic_with_url(self.conn, "已死", self.s1,
                                         "https://linux.do/t/topic/222", est=888.0,
                                         welfare_status="已失效")
        self.t_done = _mk_topic_with_url(self.conn, "已富化", self.s1,
                                         "https://linux.do/t/topic/333", est=777.0,
                                         enriched=True)
        self.conn.commit()

    def test_cross_source_select_orders_by_value_and_filters(self):
        self._seed()
        rows = welfare_enrich.select_welfare_topics(self.conn, 0, 10)
        ids = [r["id"] for r in rows]
        self.assertIn(self.t_high, ids)
        self.assertIn(self.t_low, ids)
        self.assertNotIn(self.t_no_url, ids, "无出处 URL 的条目不选（jina/probe 都无从下手）")
        self.assertNotIn(self.t_dead, ids, "被反馈杀死的条目不选")
        self.assertNotIn(self.t_done, ids, "已富化的幂等跳过")
        self.assertLess(ids.index(self.t_high), ids.index(self.t_low),
                        "est_value 高的排前面")

    def test_cross_source_respects_limit(self):
        for i in range(5):
            _mk_topic_with_url(self.conn, f"话题{i}", self.s2,
                               f"https://www.v2ex.com/t/{i}", est=float(i))
        self.conn.commit()
        rows = welfare_enrich.select_welfare_topics(self.conn, 0, 3)
        self.assertEqual(len(rows), 3)

    def test_single_source_mode_unchanged(self):
        self._seed()
        rows = welfare_enrich.select_welfare_topics(self.conn, self.s1, 10)
        ids = [r["id"] for r in rows]
        self.assertIn(self.t_low, ids)
        self.assertNotIn(self.t_high, ids, "单源模式只选该源")
        self.assertNotIn(self.t_dead, ids)
        self.assertNotIn(self.t_done, ids)

    def test_resolve_topic_url(self):
        self._seed()
        url = welfare_enrich.resolve_topic_url(self.conn, self.t_high)
        self.assertEqual(url, "https://www.v2ex.com/t/1240510")
        self.assertIsNone(welfare_enrich.resolve_topic_url(self.conn, self.t_no_url))


class TestShadowPriorityOrdering(unittest.TestCase):
    """spec R12（审查 P1-2）：跨源候选=不确定集优先——影子为正且现行闸门漏的
    判定不一致条目 > uncertain 中段 > 其余按原价值序。"""

    def setUp(self):
        fd, self.path = tempfile.mkstemp(suffix=".db")
        os.close(fd)
        init_db(self.path)
        self.conn = get_connection(self.path)
        self.s1 = _mk_source(self.conn, "福利板")

    def tearDown(self):
        self.conn.close()
        if os.path.exists(self.path):
            os.remove(self.path)

    def _seed_with_shadow(self):
        # A：低价值但影子新召回（影子 pass、现行闸门漏）→ 应排最前
        self.t_recalled = _mk_topic_with_url(
            self.conn, "Anthropic grants $50 API credits", self.s1,
            "https://example.com/a", est=10.0)
        # B：高价值但影子 discard、闸门命中 → 归"其余"
        self.t_gated = _mk_topic_with_url(
            self.conn, "某平台免费额度活动", self.s1,
            "https://example.com/b", est=999.0)
        # C：中价值影子 uncertain（闸门命中）→ 中段
        self.t_unc = _mk_topic_with_url(
            self.conn, "另一平台免费活动", self.s1,
            "https://example.com/c", est=50.0)
        for tid, band, score, gate in (
                (self.t_recalled, "pass", 3.0, 0),
                (self.t_gated, "discard", 0.0, 1),
                (self.t_unc, "uncertain", 1.0, 1)):
            self.conn.execute(
                "INSERT INTO t_wool_shadow (profile_id, topic_id, run_date,"
                " shadow_score, band, gate_wool) VALUES (?, ?, '2026-09-26', ?, ?, ?)",
                (PROFILE_DEFAULT, tid, score, band, gate))
        self.conn.commit()

    def test_mismatch_first_then_uncertain_then_rest(self):
        self._seed_with_shadow()
        rows = welfare_enrich.select_welfare_topics(self.conn, 0, 10)
        ids = [r["id"] for r in rows]
        self.assertIn(self.t_recalled, ids)
        self.assertLess(ids.index(self.t_recalled), ids.index(self.t_unc),
                        "影子新召回（判定不一致）优先于 uncertain 中段")
        self.assertLess(ids.index(self.t_unc), ids.index(self.t_gated),
                        "uncertain 中段优先于其余价值序")

    def test_unshadowed_topics_still_selected(self):
        tid = _mk_topic_with_url(self.conn, "未影子条目免费额度", self.s1,
                                 "https://example.com/d", est=500.0)
        self.conn.commit()
        rows = welfare_enrich.select_welfare_topics(self.conn, 0, 10)
        self.assertIn(tid, [r["id"] for r in rows], "未影子化不丢候选（影子缺数据不插队也不排除）")


class TestEnrichStatsAudit(unittest.TestCase):
    """富化 stats 落 t_audit_log（2026-09-26 第二轮审查 D 前置）：提额实测前
    必须先有失败率基线——stats 此前只打 stdout，A-02 回退判据无分母。"""

    def setUp(self):
        fd, self.path = tempfile.mkstemp(suffix=".db")
        os.close(fd)
        init_db(self.path)
        self.conn = get_connection(self.path)

    def tearDown(self):
        self.conn.close()
        if os.path.exists(self.path):
            os.remove(self.path)

    def test_log_stats_writes_audit_row(self):
        stats = {"total": 30, "ok": 27, "fail": 3, "hit": 20, "claimed_out": 2,
                 "batch_hit": 25, "jina_hit": 2, "jina_fail": 1}
        welfare_enrich._log_stats(self.conn, stats, source_id=0, limit=30)
        row = self.conn.execute(
            "SELECT actor, action, detail FROM t_audit_log"
            " WHERE action='welfare_enrich_stats' ORDER BY id DESC").fetchone()
        self.assertIsNotNone(row, "stats 必须落 t_audit_log")
        import json
        detail = json.loads(row["detail"])
        self.assertEqual(detail["ok"], 27)
        self.assertEqual(detail["fail"], 3)
        self.assertEqual(detail["total"], 30)
        self.assertEqual(detail["limit"], 30)
        self.assertIn("fail_rate", detail, "失败率分母分子都要留（A-02 回退判据依据）")


class TestSearchLayerPriority(unittest.TestCase):
    """2026-09-30 真集成回归：搜索层战果优先富化 + 哨兵 URL 排除。

    此前 ai_search 条目按 est_value 沉底（token 额度锚价 ≈0.1），frontier 挖到
    的 24 条新鲜羊毛排不进富化队列、永远 ⏳ 估¥0——「真实体现」断在最后一环。
    """

    def setUp(self):
        fd, self.path = tempfile.mkstemp(suffix=".db")
        os.close(fd)
        init_db(self.path)
        self.conn = get_connection(self.path)
        self.s1 = _mk_source(self.conn, "福利板")

    def tearDown(self):
        self.conn.close()
        if os.path.exists(self.path):
            os.remove(self.path)

    def test_sentinel_url_excluded(self):
        _mk_topic_with_url(self.conn, "哨兵渠道占位羊毛", self.s1,
                           "manual://ai_search", est=999.0)
        self.conn.commit()
        rows = welfare_enrich.select_welfare_topics(self.conn, 0, 10)
        self.assertEqual(rows, [], "manual:// 哨兵假 URL 不得进富化候选")

    def test_ai_search_priority_over_ordinary(self):
        _mk_topic_with_url(self.conn, "普通高估值条目", self.s1,
                           "https://example.com/ord", est=500.0)
        _mk_topic_with_url(self.conn, "搜索层低估值羊毛", self.s1,
                           "https://example.com/ai", est=0.1,
                           discovery_channel="ai_search")
        self.conn.commit()
        rows = welfare_enrich.select_welfare_topics(self.conn, 0, 10)
        self.assertEqual([r["title"] for r in rows][0], "搜索层低估值羊毛",
                         "ai_search 未富化条目插队到普通价值序之前")

    def test_shadow_inconsistency_still_first(self):
        # R12 影子校验优先级不被 ai_search 插队破坏
        t_rec = _mk_topic_with_url(self.conn, "影子新召回条目", self.s1,
                                   "https://example.com/rec", est=10.0)
        self.conn.execute(
            "INSERT INTO t_wool_shadow (profile_id, topic_id, run_date, band, gate_wool)"
            " VALUES (?, ?, '2026-09-29', 'pass', 0)",
            (PROFILE_DEFAULT, t_rec),
        )
        _mk_topic_with_url(self.conn, "搜索层条目", self.s1,
                           "https://example.com/ai2", discovery_channel="ai_search")
        self.conn.commit()
        rows = welfare_enrich.select_welfare_topics(self.conn, 0, 10)
        self.assertEqual([r["title"] for r in rows][0], "影子新召回条目",
                         "影子不一致集（R12 tier0）仍居首")

    def test_fresh_ai_search_beats_est_when_null(self):
        # 内化修复回归：刚 harvest 的条目没跑评分（est=NULL）也必须排在
        # 有 est 的旧 ai_search 条目前面——按 created_at 新鲜度排序，
        # 根除"先 score 再富化"的时序依赖
        _mk_topic_with_url(self.conn, "旧ai_search高估值", self.s1,
                           "https://example.com/old-ai", est=50.0,
                           discovery_channel="ai_search")
        self.conn.execute(
            "UPDATE t_topic SET created_at='2026-09-28T00:00:00.000Z'"
            " WHERE title='旧ai_search高估值'")
        _mk_topic_with_url(self.conn, "新ai_search无估值", self.s1,
                           "https://example.com/new-ai", est=None,
                           discovery_channel="ai_search")
        self.conn.execute(
            "UPDATE t_topic SET created_at='2026-09-30T12:00:00.000Z'"
            " WHERE title='新ai_search无估值'")
        self.conn.commit()
        rows = welfare_enrich.select_welfare_topics(self.conn, 0, 10)
        self.assertEqual([r["title"] for r in rows][0], "新ai_search无估值",
                         "ai_search 队内新鲜度优先，新 harvest 不沉底")

    def test_quota_split_under_shadow_backlog(self):
        # 实测回归：影子积压 1080 条时单队 FIFO 让 ai_search 9 天排不到——
        # 分票后即便影子把半队占满，搜索层战果每轮必进富化
        for i in range(20):
            t = _mk_topic_with_url(self.conn, f"影子积压条目{i}", self.s1,
                                   f"https://example.com/shadow{i}", est=900.0 - i)
            self.conn.execute(
                "INSERT INTO t_wool_shadow (profile_id, topic_id, run_date, band, gate_wool)"
                " VALUES (?, ?, '2026-09-29', 'pass', 0)",
                (PROFILE_DEFAULT, t),
            )
        _mk_topic_with_url(self.conn, "搜索层战果羊毛", self.s1,
                           "https://example.com/ai3", est=0.1,
                           discovery_channel="ai_search")
        self.conn.commit()
        rows = welfare_enrich.select_welfare_topics(self.conn, 0, 6)
        titles = [r["title"] for r in rows]
        self.assertIn("搜索层战果羊毛", titles,
                      "影子积压下 ai_search 也必须拿到半队配额")
        self.assertEqual(len(rows), 6)


if __name__ == "__main__":
    unittest.main()
