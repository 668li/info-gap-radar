#!/usr/bin/env python3
"""
tests/test_frontier.py — 假设前沿引擎单测（2026-09-25 破茧集成）

锁定口径：
- generate：四策略限量生成 + 幂等去重（对前沿表/人工手册/prospect 已搜词三重去重）
- plan：ε-greedy——探索（attempts=0）与利用（有奖励且到期）双侧，dead 永不出现
- record_result：EWMA 奖励 + 空手淘汰（连续空手且低奖励 → dead）；命中写审计
- seed_candidates：站点假设复用既有闸门与转正路径（L4 闸门/probe/_promote），
  无 feed → no_feed（盯梢建议，不自动改 watchlist）；网络探测全部 mock，绝不真联网
- prospect.plan 集成：前沿假设排在勘探计划最前，带 hypothesis_id

零依赖：stdlib unittest；DB 用临时库，绝不碰 radar_live.db。
"""
from __future__ import annotations

import os
import random
import sys
import tempfile
import unittest
import unittest.mock
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))

import db
from db import init_db, get_connection, set_config, PROFILE_DEFAULT  # noqa: E402
import frontier  # noqa: E402
import prospect  # noqa: E402


def _insert_hyp(conn, kind="query", text="测试假设", origin="cross", **kw):
    conn.execute(
        """
        INSERT INTO t_frontier_hypothesis
          (profile_id, kind, text, origin, parent, status, reward, attempts, last_run, created_at)
        VALUES (?,?,?,?,?, ?, ?, ?, ?, '2026-09-01T00:00:00.000000Z')
        """,
        (PROFILE_DEFAULT, kind, text, origin, kw.get("parent", ""),
         kw.get("status", "pending"), kw.get("reward", 0), kw.get("attempts", 0),
         kw.get("last_run")),
    )
    conn.commit()
    return conn.execute(
        "SELECT id FROM t_frontier_hypothesis WHERE profile_id=? AND kind=? AND text=?",
        (PROFILE_DEFAULT, kind, text),
    ).fetchone()["id"]


class TestGenerate(unittest.TestCase):
    def setUp(self):
        self.path = tempfile.mktemp(suffix=".db")
        init_db(self.path)
        self.conn = get_connection(self.path)
        # ADR 0006（2026-09-29 P2）：默认冻结会短路 plan/pipeline——本文件测的是
        # 派单/生成机制语义，须显式解冻；冻结语义由 test_freeze_gate.py 锁定。
        set_config(self.conn, db.FREEZE_NO_REWARD_KEY, "off")

    def tearDown(self):
        self.conn.close()
        if os.path.exists(self.path):
            os.remove(self.path)

    def test_cross_generates_from_ontology(self):
        import json as _json
        ont = _json.loads(frontier.ONTOLOGY_FILE.read_text(encoding="utf-8"))
        stats = frontier.generate(self.conn, rng=__import__("random").Random(42))
        self.assertGreater(stats["cross"], 0)
        rows = self.conn.execute(
            "SELECT kind, text FROM t_frontier_hypothesis WHERE kind LIKE 'query%'"
        ).fetchall()
        vendors = tuple(v.lower() for v in (ont["vendors_zh"] + ont["vendors_en"]))
        # 至少一条查询以本体厂商开头（组合空间真实接上了本体数据）
        self.assertTrue(any(r["text"].lower().startswith(vendors) for r in rows))

    def test_idempotent_same_seed(self):
        import random
        frontier.generate(self.conn, rng=random.Random(7))
        n1 = self.conn.execute("SELECT COUNT(*) n FROM t_frontier_hypothesis").fetchone()["n"]
        stats2 = frontier.generate(self.conn, rng=random.Random(7))
        n2 = self.conn.execute("SELECT COUNT(*) n FROM t_frontier_hypothesis").fetchone()["n"]
        self.assertEqual(n1, n2)
        self.assertEqual(stats2["total"], 0, "同种子重跑应全部命中去重，不再新增")

    def test_dedup_against_prospect_searched(self):
        import random
        frontier.generate(self.conn, rng=random.Random(7))
        row = self.conn.execute(
            "SELECT text FROM t_frontier_hypothesis WHERE kind='query' LIMIT 1"
        ).fetchone()
        text = row["text"]
        self.conn.execute("DELETE FROM t_frontier_hypothesis")
        self.conn.commit()
        prospect.record_query(self.conn, text)  # 已搜词基线：不许再生成
        frontier.generate(self.conn, rng=random.Random(7))
        hit = self.conn.execute(
            "SELECT id FROM t_frontier_hypothesis WHERE text=?", (text,)
        ).fetchone()
        self.assertIsNone(hit, f"已搜词 {text!r} 不应再生成")

    def test_funeral_from_paused_source(self):
        self.conn.execute(
            """
            INSERT INTO t_source (profile_id, name, biz_url, source_type, status, channel_type)
            VALUES (?, '死掉线报站', 'https://dead.example.com', 'RSS', 'PAUSED', 'tg_channel')
            """,
            (PROFILE_DEFAULT,),
        )
        self.conn.commit()
        stats = frontier.generate(self.conn)
        self.assertGreaterEqual(stats["funeral"], 1)
        row = self.conn.execute(
            "SELECT text, parent FROM t_frontier_hypothesis WHERE origin='funeral'"
        ).fetchone()
        self.assertIn("死掉线报站", row["parent"])


class TestPlan(unittest.TestCase):
    def setUp(self):
        self.path = tempfile.mktemp(suffix=".db")
        init_db(self.path)
        self.conn = get_connection(self.path)
        # 10 条全新探索 + 1 条高奖励到期 + 1 条高奖励未到期 + 1 条 dead
        for i in range(10):
            _insert_hyp(self.conn, text=f"探索假设{i}", origin="cross")
        _insert_hyp(self.conn, text="到期利用", reward=1.2, attempts=3,
                    last_run="2026-09-01T00:00:00.000000Z")
        _insert_hyp(self.conn, text="未到期利用", reward=2.0, attempts=3,
                    last_run="2099-01-01T00:00:00.000000Z")
        _insert_hyp(self.conn, text="死假设", status="dead", reward=0.0, attempts=3)
        self.conn.commit()

    def tearDown(self):
        self.conn.close()
        if os.path.exists(self.path):
            os.remove(self.path)

    def test_eps_greedy_mix(self):
        out = frontier.plan(self.conn, n=5)
        self.assertEqual(len(out), 5)
        ids = [h["id"] for h in out]
        self.assertEqual(len(ids), len(set(ids)), "plan 不得重复挑同一条")
        texts = {h["text"] for h in out}
        self.assertIn("到期利用", texts, "有奖励且到期的假设应被利用侧选中")
        self.assertNotIn("未到期利用", texts, "未到期的假设不得重复烧钱")
        self.assertNotIn("死假设", texts, "dead 永不出现")
        # 探索侧（attempts=0）应占约 EPS_SHARE
        n_explore = sum(1 for h in out if h["origin"] == "cross")
        self.assertGreaterEqual(n_explore, 1)

    def test_exploitation_reward_order(self):
        _insert_hyp(self.conn, text="更高奖励到期", reward=3.0, attempts=5,
                    last_run="2026-09-01T00:00:00.000000Z")
        out = frontier.plan(self.conn, n=8)
        texts = [h["text"] for h in out]
        self.assertIn("更高奖励到期", texts)

    def test_site_kind_never_in_plan(self):
        # site 假设由 seed_candidates 实证探测消费，不得当搜索词发给搜索员
        _insert_hyp(self.conn, kind="site", text="newsite.example.com",
                    parent="免费 API 聚合导航")
        for i in range(3):
            _insert_hyp(self.conn, text=f"普通假设{i}")
        out = frontier.plan(self.conn, n=8)
        self.assertNotIn("newsite.example.com", {h["text"] for h in out},
                         "site 假设不得出现在搜索计划里")

    def test_backfill_when_exploitation_empty(self):
        for i in range(12, 14):  # 补足探索池，保证 12 条可挑
            _insert_hyp(self.conn, text=f"探索假设{i}", origin="cross")
        out = frontier.plan(self.conn, n=12)
        self.assertEqual(len(out), 12, "利用侧不足时探索侧应回填")
        ids = [h["id"] for h in out]
        self.assertEqual(len(ids), len(set(ids)))


class TestRecordResult(unittest.TestCase):
    def setUp(self):
        self.path = tempfile.mktemp(suffix=".db")
        init_db(self.path)
        self.conn = get_connection(self.path)
        self.hid = _insert_hyp(self.conn, text="查一查")

    def tearDown(self):
        self.conn.close()
        if os.path.exists(self.path):
            os.remove(self.path)

    def test_ewma_and_peak_immunity(self):
        # 对抗审查 P1-4：曾产过毛（peak≥0.5）的方向不判死，只随 EWMA 衰减休眠
        r1 = frontier.record_result(self.conn, self.hid, 2, evidence="https://x.example/a")
        self.assertEqual(r1["reward"], 0.6)
        self.assertEqual(r1["status"], "pending")
        r2 = frontier.record_result(self.conn, self.hid, 0)  # 0.7*0.6=0.42<0.5 但 peak=0.6
        self.assertEqual(r2["reward"], 0.42)
        self.assertEqual(r2["status"], "pending", "历史产出过≥2条的方向不因一次空手判死")
        r3 = frontier.record_result(self.conn, self.hid, 0)
        self.assertEqual(r3["status"], "pending", "峰值免死是永久的（休眠而非死亡）")

    def test_record_result_guards(self):
        # P2-9：site 假设不走 result 回填
        site_id = _insert_hyp(self.conn, kind="site", text="s.example.com",
                              parent="免费 API 聚合导航")
        with self.assertRaises(ValueError):
            frontier.record_result(self.conn, site_id, 0)
        # P2-10：wool>0 必须带 evidence（宪法 §〇.3 出处闸）
        with self.assertRaises(ValueError):
            frontier.record_result(self.conn, self.hid, 1, evidence="")

    def test_zero_from_birth_dies_at_two(self):
        hid = _insert_hyp(self.conn, text="两次空手")
        r1 = frontier.record_result(self.conn, hid, 0)
        self.assertEqual(r1["status"], "pending")
        r2 = frontier.record_result(self.conn, hid, 0)
        self.assertEqual(r2["status"], "dead")

    def test_hit_writes_audit(self):
        frontier.record_result(self.conn, self.hid, 1, evidence="https://x.example/deal")
        row = self.conn.execute(
            "SELECT detail FROM t_audit_log WHERE action='frontier_hit'"
        ).fetchone()
        self.assertIsNotNone(row, "羊毛命中必须写审计（出处闸）")
        self.assertIn("https://x.example/deal", row["detail"])

    def test_missing_id_raises(self):
        with self.assertRaises(ValueError):
            frontier.record_result(self.conn, 99999, 0)


class TestSeedCandidates(unittest.TestCase):
    """网络探测全部 mock——测试绝不真联网。

    is_safe_host 也要 mock：它对域名做真实 DNS 解析（SSRF 防护，fail-closed），
    测试用的 example.com 子域不存在解析，会误判不安全。
    """

    def setUp(self):
        self.path = tempfile.mktemp(suffix=".db")
        init_db(self.path)
        self.conn = get_connection(self.path)

    def tearDown(self):
        self.conn.close()
        if os.path.exists(self.path):
            os.remove(self.path)

    def test_promote_via_existing_path(self):
        hid = _insert_hyp(self.conn, kind="site", text="wool.example.com",
                          parent="免费 API 聚合导航")
        with unittest.mock.patch.object(frontier, "is_safe_host", return_value=True), \
             unittest.mock.patch.object(frontier.discovery, "probe_url", return_value=True), \
             unittest.mock.patch.object(frontier.discovery, "probe_feed",
                                        return_value=("RSS", "https://wool.example.com/feed")), \
             unittest.mock.patch.object(frontier.discovery, "_fetch_text",
                                        return_value="<title>免费 API 额度聚合</title><item><title>免费领token</title></item>"):
            stats = frontier.seed_candidates(self.conn)
        self.assertEqual(stats["promoted"], 1)
        st = self.conn.execute(
            "SELECT status FROM t_frontier_hypothesis WHERE id=?", (hid,)
        ).fetchone()["status"]
        self.assertEqual(st, "promoted")
        src = self.conn.execute(
            "SELECT biz_url, channel_type FROM t_source WHERE biz_url=?",
            ("https://wool.example.com/feed",),
        ).fetchone()
        self.assertIsNotNone(src, "转正必须走 discovery._promote 同一出口")
        self.assertEqual(src["channel_type"], "discovered")
        audit = self.conn.execute(
            "SELECT id FROM t_audit_log WHERE action='frontier_site_promoted'"
        ).fetchone()
        self.assertIsNotNone(audit)

    def test_no_feed_goes_to_suggest_watch(self):
        _insert_hyp(self.conn, kind="site", text="nofeed.example.com",
                    parent="免费 API 聚合导航")
        with unittest.mock.patch.object(frontier, "is_safe_host", return_value=True), \
             unittest.mock.patch.object(frontier.discovery, "probe_url", return_value=True), \
             unittest.mock.patch.object(frontier.discovery, "probe_feed",
                                        return_value=(None, None)):
            stats = frontier.seed_candidates(self.conn)
        self.assertEqual(stats["no_feed"], 1)
        s = frontier.status(self.conn)
        self.assertEqual(len(s["suggest_watch"]), 1, "无 feed 站点应作为盯梢建议呈现")

    def test_unreachable_dies_at_two(self):
        hid = _insert_hyp(self.conn, kind="site", text="dead.example.com",
                          parent="免费 API 聚合导航")
        with unittest.mock.patch.object(frontier, "is_safe_host", return_value=True), \
             unittest.mock.patch.object(frontier.discovery, "probe_url", return_value=False):
            frontier.seed_candidates(self.conn)
            st1 = self.conn.execute(
                "SELECT status FROM t_frontier_hypothesis WHERE id=?", (hid,)
            ).fetchone()["status"]
            self.assertEqual(st1, "pending", "首次不可达只计次，不判死")
            frontier.seed_candidates(self.conn)
        st2 = self.conn.execute(
            "SELECT status FROM t_frontier_hypothesis WHERE id=?", (hid,)
        ).fetchone()["status"]
        self.assertEqual(st2, "dead", "连续两次不可达判 dead")

    def test_blacklist_and_gate(self):
        _insert_hyp(self.conn, kind="site", text="baidu.com", parent="搜索巨头")
        _insert_hyp(self.conn, kind="site", text="course.example.com",
                    parent="Udemy 免费课程分享站")
        # 黑名单在 DNS 检查前短路；课程站需 mock is_safe_host 通过 DNS 关，
        # 才能走到 L4 闸门（闸门在网络探测之前，无需 mock probe）。
        with unittest.mock.patch.object(frontier, "is_safe_host", return_value=True):
            stats = frontier.seed_candidates(self.conn)
        self.assertEqual(stats["dead"], 1)
        self.assertEqual(stats["gated"], 1, "课程站必须被 L4 闸门拦下")


class TestProspectIntegration(unittest.TestCase):
    def setUp(self):
        self.path = tempfile.mktemp(suffix=".db")
        init_db(self.path)
        self.conn = get_connection(self.path)
        # ADR 0006：本类测派单机制语义，须显式解冻（冻结语义由 test_freeze_gate 锁定）
        set_config(self.conn, db.FREEZE_NO_REWARD_KEY, "off")

    def tearDown(self):
        self.conn.close()
        if os.path.exists(self.path):
            os.remove(self.path)

    def test_plan_includes_frontier_first(self):
        _insert_hyp(self.conn, text="前沿假设X", origin="cooccur")
        items = prospect.plan(self.conn, limit_tasks=2, include_known=False)
        self.assertTrue(items, "plan 不应为空")
        self.assertEqual(items[0]["kind"], "frontier", "前沿假设应排最前")
        self.assertIn("hypothesis_id", items[0])
        self.assertEqual(items[0]["query"], "前沿假设X")


class TestRegisterDomainOnly(unittest.TestCase):
    """2026-09-26 回测补的正路：只登记域名不造假羊毛（harvest 污染事故的根治）。"""

    def setUp(self):
        self.path = tempfile.mktemp(suffix=".db")
        init_db(self.path)
        self.conn = get_connection(self.path)

    def tearDown(self):
        self.conn.close()
        if os.path.exists(self.path):
            os.remove(self.path)

    def test_registers_and_audits(self):
        res = prospect.register_domain_only(self.conn, "newsite.example.com", "新羊毛站")
        self.assertTrue(res["registered"])
        row = self.conn.execute(
            "SELECT name, status FROM t_source_candidate WHERE id=?", (res["id"],)
        ).fetchone()
        self.assertEqual(row["name"], "新羊毛站")
        audit = self.conn.execute(
            "SELECT id FROM t_audit_log WHERE action='domain_registered'"
        ).fetchone()
        self.assertIsNotNone(audit, "域名登记必须写审计留痕")

    def test_blacklist_and_invalid_rejected(self):
        self.assertFalse(prospect.register_domain_only(self.conn, "baidu.com")["registered"])
        self.assertFalse(prospect.register_domain_only(self.conn, "不是域名")["registered"])
        self.assertEqual(
            self.conn.execute("SELECT COUNT(*) n FROM t_source_candidate").fetchone()["n"], 0)

    def test_idempotent(self):
        r1 = prospect.register_domain_only(self.conn, "dup.example.com")
        r2 = prospect.register_domain_only(self.conn, "dup.example.com")
        self.assertTrue(r1["registered"])
        self.assertFalse(r2["registered"], "重复登记应幂等拒绝")


class TestUpsertCandidateBlacklist(unittest.TestCase):
    def test_blacklist_blocked(self):
        path = tempfile.mktemp(suffix=".db")
        init_db(path)
        conn = get_connection(path)
        try:
            # 回测发现 cloudflare.com（AD_BLACKLIST 成员）曾被 _upsert_candidate 放入
            self.assertEqual(prospect._upsert_candidate(conn, "cloudflare.com"), 0)
        finally:
            conn.close()
            os.remove(path)


class TestAdversarialFixes(unittest.TestCase):
    """2026-09-26 对抗式审查（project-critic）修复的回归锁定。"""

    def setUp(self):
        self.path = tempfile.mktemp(suffix=".db")
        init_db(self.path)
        self.conn = get_connection(self.path)

    def tearDown(self):
        self.conn.close()
        if os.path.exists(self.path):
            os.remove(self.path)

    def test_plan_prefers_data_driven_origins(self):
        # P0-1：cooccur/funeral 等新鲜假设必须排在 cross 前面（FIFO 饿死修复）
        for i in range(8):
            _insert_hyp(self.conn, text=f"叉积假设{i}", origin="cross")
        _insert_hyp(self.conn, text="数据外推假设", origin="cooccur", parent="高频品牌")
        out = frontier.plan(self.conn, n=3)
        self.assertEqual(out[0]["origin"], "cooccur", "数据驱动假设应排最前")

    def test_cross_respects_searched_baseline(self):
        # P1-3：已搜词基线必须对叉积生效（此前测试假绿）
        import random
        import json as _json
        ont = _json.loads(frontier.ONTOLOGY_FILE.read_text(encoding="utf-8"))
        frontier.generate(self.conn, rng=random.Random(7))
        row = self.conn.execute(
            "SELECT text FROM t_frontier_hypothesis WHERE origin='cross' LIMIT 1"
        ).fetchone()
        self.conn.execute("DELETE FROM t_frontier_hypothesis WHERE origin='cross'")
        self.conn.commit()
        prospect.record_query(self.conn, row["text"])
        frontier.generate(self.conn, rng=random.Random(7))
        hit = self.conn.execute(
            "SELECT id FROM t_frontier_hypothesis WHERE text=?", (row["text"],)
        ).fetchone()
        self.assertIsNone(hit, f"已搜词 {row['text']!r} 不得再生（含叉积）")

    def test_cross_backpressure(self):
        # P0-1 生成侧背压：积压超阈值时 S1 暂停，让位给数据驱动假设
        for i in range(frontier.CROSS_BACKPRESSURE + 1):
            _insert_hyp(self.conn, text=f"积压叉积{i:03d}", origin="cross")
        stats = frontier.generate(self.conn, rng=random.Random(1))
        self.assertEqual(stats["cross"], 0, "积压超阈值时叉积应停止生成")
        self.assertGreater(stats["meta"], 0, "其他策略不受背压影响")

    def test_meta_not_truncated(self):
        # P1-6：元查询不做切片，全量入池（幂等自限）
        frontier.generate(self.conn, rng=random.Random(1))
        import json as _json
        ont = _json.loads(frontier.ONTOLOGY_FILE.read_text(encoding="utf-8"))
        n_meta = self.conn.execute(
            "SELECT COUNT(*) n FROM t_frontier_hypothesis WHERE origin='meta'"
        ).fetchone()["n"]
        self.assertEqual(n_meta, len(ont["meta_queries_zh"]) + len(ont["meta_queries_en"]))

    def test_unknown_brand_extraction(self):
        # P0-2：已知集差集——本体外的新品牌进入搜索空间 + 提请补本体
        cur = self.conn.execute(
            """
            INSERT INTO t_source (profile_id, name, biz_url, source_type, channel_type)
            VALUES (?, '测试哨兵源', 'manual://test', 'RSS', 'ai_search')
            """,
            (PROFILE_DEFAULT,),
        )
        sid = cur.lastrowid
        # 夹具日期必须相对 now（曾写死 2026-09-20/21——共现窗口 COOCCUR_WINDOW_DAYS
        # =14 天，2026-10-04 起样本自然过期，测试变成定时炸弹）。用 3 天前/2 天前。
        from datetime import datetime, timedelta, timezone as _tz
        d1 = (datetime.now(_tz.utc) - timedelta(days=3)).strftime("%Y-%m-%dT%H:%M:%S.000000Z")
        d2 = (datetime.now(_tz.utc) - timedelta(days=2)).strftime("%Y-%m-%dT%H:%M:%S.000000Z")
        self.conn.execute(
            f"""
            INSERT INTO t_raw_item (profile_id, source_id, content_hash, title, raw_content, url, fetched_at)
            VALUES
              (?, ?, 'hash-1', 'Zhipu 竞品 NewBrand 推出免费额度活动', 'NewBrand 免费额度', 'https://x.example/1', '{d1}'),
              (?, ?, 'hash-2', 'NewBrand 官方公告：注册送 token 福利', 'NewBrand 送 token', 'https://x.example/2', '{d2}')
            """,
            (PROFILE_DEFAULT, sid, PROFILE_DEFAULT, sid),
        )
        self.conn.commit()
        stats = frontier.generate(self.conn, rng=random.Random(1))
        self.assertGreaterEqual(stats["cooccur"], 1)
        hit = self.conn.execute(
            "SELECT text, parent FROM t_frontier_hypothesis WHERE text='NewBrand free credits'"
        ).fetchone()
        self.assertIsNotNone(hit, "本体外新品牌应生成同族查询")
        sug = self.conn.execute(
            "SELECT detail FROM t_audit_log WHERE action='ontology_suggestion'"
        ).fetchone()
        self.assertIsNotNone(sug, "新品牌必须写 ontology_suggestion 审计提请人工补本体")

    def test_feed_title_gates_site(self):
        # P2-12：site 闸门必须吃 feed 实文，发现时标题无关也能拦
        _insert_hyp(self.conn, kind="site", text="game.example.com",
                    parent="免费 API 聚合导航")
        with unittest.mock.patch.object(frontier, "is_safe_host", return_value=True), \
             unittest.mock.patch.object(frontier.discovery, "probe_url", return_value=True), \
             unittest.mock.patch.object(frontier.discovery, "probe_feed",
                                        return_value=("RSS", "https://game.example.com/feed")), \
             unittest.mock.patch.object(frontier.discovery, "_fetch_text",
                                        return_value="<title>免费游戏下载站 攻略大全</title>"):
            stats = frontier.seed_candidates(self.conn)
        self.assertEqual(stats["gated"], 1, "feed 实文暴露游戏站时必须被闸拦下")


if __name__ == "__main__":
    unittest.main()
