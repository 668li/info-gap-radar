#!/usr/bin/env python3
"""
tests/test_verify_pipeline.py — 真值核验进管线回归（2026-09-28 第九轮，ADR 0005）

锁定验收点（全程 mock 抓取链，不实网）：
- A  pipeline 挂核验步：radar.py pipeline 分支调 run_verification（env 参数化）
- 选取：digest 榜单池同闸同序（ledger_alive_top）；核验新鲜窗内跳过（配额不重复消耗）
- 配额：当日 t_audit_log verify_* 计数达 quota 即停（含手动 verify CLI 共享预算）
- 降级：实抓无领取路径 → welfare_status='信息不足'，且不走飞轮（飞轮负反馈会把
  条目置「已失效」沉底=误杀）；「已领完」死证如山仍走飞轮（沿用 R10/R11 锁定语义）
- 不误杀：抓取链全兜底失败 → {"unverified":True} 仅留痕，字段零写入、真值锚不动
- C 排序权重：_ledger_sort_key 已核验且新鲜 > 已核验超窗 > 未核验（源层级之后）

fixture 用 tempfile 文件库（同 test_welfare_enrich_verify 惯例）。零依赖：仅标准库 unittest。
"""
from __future__ import annotations

import os
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))

import db  # noqa: E402
import digest  # noqa: E402
import welfare_enrich  # noqa: E402


def _conn():
    fd, path = tempfile.mkstemp(suffix=".db")
    os.close(fd)
    db.init_db(path)
    return db.get_connection(path), path


def _iso(dt):
    return dt.strftime("%Y-%m-%dT%H:%M:%S.%fZ")


#: fixture 时间戳必须**相对当下**，不能写死绝对日期。
#: 2026-10-05 实测教训：本文件 fixture 曾写死 `last_verified_at="2026-09-28T02:00:00Z"`，
#: 而核验新鲜窗是 `welfare_enrich.VERIFY_FRESH_DAYS = 7` 天。跨过 2026-10-05 02:00 UTC
#: 之后该条目滑出窗外，"窗内已核验跳过"断言必然变红——**写死日期的测试是定时炸弹，
#: 它会在没人改任何代码的那天突然失败**（那次它就跨了 13 小时就爆）。
#:
#: 注意区分：下面这个模块级 NOW 只服务于**走真实时钟**的用例（run_verification
#: 内部取 datetime.now）。`TestVerifiedSortWeight` 有自己注入的 NOW 且把 now= 传进
#: `_ledger_sort_key`，那类用例不受墙钟影响——但**方法内写 NOW 会解析到模块级这个**，
#: 类属性不在作用域里（2026-10-05 批量替换时踩过），必须写 `self.NOW`。
NOW = datetime.now(timezone.utc)


def _insert_topic(conn, title="Kimi 免费额度限时领取", welfare_status="可领",
                  created_at=None, last_verified_at=None,
                  welfare_howto=None):
    """榜单池必收的最小 A 层话题（ai_vendor_welfare_type 触发 has_fields）。"""
    created_at = created_at or _iso(NOW - timedelta(days=1))
    cur = conn.execute(
        "INSERT INTO t_topic (profile_id, title, summary, circle_code, status,"
        " discovery_channel, applicable_profiles, ai_vendor_welfare_type,"
        " welfare_status, welfare_howto, last_verified_at, created_at)"
        " VALUES (?, ?, '限时活动，额度有限', 'default', 'ACTIVE', 'user_reported',"
        " '[\"default\"],', ?, ?, ?, ?, ?)",
        (db.PROFILE_DEFAULT, title, "免费额度", welfare_status, welfare_howto,
         last_verified_at, created_at),
    )
    conn.commit()
    return cur.lastrowid


def _row(conn, tid):
    return conn.execute("SELECT * FROM t_topic WHERE id=?", (tid,)).fetchone()


# 实抓正文样本（extract_welfare 纯函数判定，不联网）
BODY_CLAIM = "活动说明：点击领取。\n领取链接: https://example.com/claim\n兑换码: KIMI2026"
BODY_NO_PATH = "本页面介绍某模型的最新技术架构与性能数据，供研究参考。"
BODY_CLAIMED_OUT = "活动已领完，谢谢参与。"


def _fake_obtain_factory(bodies, fail):
    def fake_obtain(conn, tid, title, ltk, cached):
        if tid in fail:
            return False, "probe 失败; jina 失败", None, None
        return True, "", {"body": bodies.get(tid, ""), "title": title}, "probe"
    return fake_obtain


class TestRunVerification(unittest.TestCase):
    """核验步主流程：选取/配额/降级/不误杀（抓取链全 mock）"""

    def setUp(self):
        self.conn, self.path = _conn()

    def tearDown(self):
        self.conn.close()
        if os.path.exists(self.path):
            os.remove(self.path)

    def _run(self, topn=10, quota=12, bodies=None, fail=(), dry_run=False):
        bodies = bodies or {}
        with mock.patch.object(welfare_enrich, "INTER_POST_GAP", 0), \
             mock.patch.object(welfare_enrich, "fetch_bodies", lambda ltks: {}), \
             mock.patch.object(welfare_enrich, "_obtain_body",
                               _fake_obtain_factory(bodies, set(fail))):
            return welfare_enrich.run_verification(self.conn, topn=topn,
                                                   quota=quota, dry_run=dry_run)

    def test_selection_topn_and_fresh_skip(self):
        t1 = _insert_topic(self.conn, created_at=_iso(NOW - timedelta(days=1)))
        t2 = _insert_topic(self.conn, created_at=_iso(NOW - timedelta(days=2)))
        # 核验新鲜窗内（刚核验过）→ 跳过，不重复消耗抓取
        t3 = _insert_topic(self.conn, created_at=_iso(NOW - timedelta(days=3)),
                           last_verified_at=_iso(NOW - timedelta(hours=1)))
        res = self._run(topn=10, bodies={})
        s = res["stats"]
        self.assertEqual(s["selected"], 2, "窗内已核验跳过，只选未核验 2 条")
        self.assertEqual(s["skipped_fresh"], 1)
        self.assertEqual(s["verified"], 2)
        v3 = _row(self.conn, t3)["last_verified_at"]
        self.assertEqual(v3, _iso(NOW - timedelta(hours=1)), "跳过条目真值锚不被改写")
        for tid in (t1, t2):
            self.assertIsNotNone(_row(self.conn, tid)["last_verified_at"])

    def test_topn_caps_selection(self):
        tids = [_insert_topic(self.conn, created_at=f"2026-09-2{8 - i}T01:00:00.000000Z")
                for i in range(4)]
        res = self._run(topn=2, bodies={})
        self.assertEqual(res["stats"]["selected"], 2)
        self.assertEqual(res["stats"]["verified"], 2)
        self.assertEqual(res["stats"]["candidates"], 4)

    def test_quota_caps_within_round(self):
        tids = [_insert_topic(self.conn) for _ in range(3)]
        bodies = {tid: BODY_CLAIM for tid in tids}
        res = self._run(topn=10, quota=2, bodies=bodies)
        s = res["stats"]
        self.assertEqual(s["selected"], 3)
        self.assertEqual(s["verified"], 2, "配额 2 → 只核验 2 条")
        n = self.conn.execute(
            "SELECT COUNT(*) c FROM t_audit_log WHERE action='verify_diff'").fetchone()["c"]
        self.assertEqual(n, 2)

    def test_daily_quota_counts_prior_verifications(self):
        # 手动 verify CLI 的当日留痕同口径占用共享日预算（宁紧勿松）
        tid = _insert_topic(self.conn)
        self.conn.execute(
            "INSERT INTO t_audit_log (profile_id, actor, action, target_type, target_id, detail)"
            " VALUES (?, 'agent', 'verify_diff', 'topic', ?, '{}')",
            (db.PROFILE_DEFAULT, str(tid)))
        self.conn.commit()
        res = self._run(topn=10, quota=1, bodies={tid: BODY_CLAIM})
        self.assertEqual(res["stats"]["verified"], 0, "当日配额已用尽 → 本轮零核验")
        self.assertIsNone(_row(self.conn, tid)["last_verified_at"])

    def test_downgrade_information_insufficient_without_kill(self):
        tid = _insert_topic(self.conn, welfare_status="可领")
        res = self._run(topn=10, bodies={tid: BODY_NO_PATH})
        r = _row(self.conn, tid)
        self.assertEqual(r["welfare_status"], "信息不足", "核验不过 → 降级「信息不足」")
        self.assertIsNotNone(r["last_verified_at"], "降级同样盖真值锚")
        fb = self.conn.execute(
            "SELECT COUNT(*) c FROM t_feedback WHERE topic_id=?", (tid,)).fetchone()["c"]
        self.assertEqual(fb, 0, "自动降级不走飞轮（飞轮负反馈会置「已失效」=误杀）")
        self.assertEqual(res["stats"]["downgraded"], 1)

    def test_fetch_fail_keeps_fields(self):
        # 验收 B「不误杀」路径：抓取链全兜底失败 → 仅留痕，字段零写入
        tid = _insert_topic(self.conn, welfare_status="可领")
        res = self._run(topn=10, bodies={}, fail={tid})
        r = _row(self.conn, tid)
        self.assertEqual(r["welfare_status"], "可领", "核验失败保持原状")
        self.assertIsNone(r["last_verified_at"], "失败不碰真值锚")
        self.assertIsNone(r["welfare_expiry"])
        n = self.conn.execute(
            "SELECT COUNT(*) c FROM t_audit_log WHERE action='verify_unverified'"
        ).fetchone()["c"]
        self.assertEqual(n, 1, "失败留痕（下轮心跳可重试）")
        self.assertEqual(res["stats"]["fetch_fail"], 1)

    def test_claimed_out_feeds_flywheel(self):
        # 死证如山：「已领完」仍走飞轮（终值「已失效」沉底，R10/R11 锁定语义）
        tid = _insert_topic(self.conn, welfare_status="可领")
        res = self._run(topn=10, bodies={tid: BODY_CLAIMED_OUT})
        self.assertEqual(res["stats"]["claimed_out"], 1)
        self.assertEqual(_row(self.conn, tid)["welfare_status"], "已失效")
        fb = self.conn.execute(
            "SELECT feedback FROM t_feedback WHERE topic_id=?", (tid,)).fetchone()
        self.assertIsNotNone(fb)
        self.assertEqual(fb["feedback"], "已失效")

    def test_confirm_updates_anchor_and_feeds_positive(self):
        tid = _insert_topic(self.conn, welfare_status="可领")
        res = self._run(topn=10, bodies={tid: BODY_CLAIM})
        s = res["stats"]
        self.assertEqual(s["verified"], 1)
        self.assertEqual(s["confirmed"], 1)
        r = _row(self.conn, tid)
        self.assertEqual(r["welfare_status"], "可领", "同状态零改写")
        self.assertIsNotNone(r["last_verified_at"], "核验动作本身即真值锚")
        fb = self.conn.execute(
            "SELECT feedback FROM t_feedback WHERE topic_id=?", (tid,)).fetchone()
        self.assertEqual(fb["feedback"], "有用")

    def test_no_change_only_updates_anchor(self):
        # 观测与存储完全一致 → 零字段写入、只盖真值锚（差分核验 R10 契约）
        ex = welfare_enrich.extract_welfare(BODY_CLAIM)
        howto = welfare_enrich.build_howto(BODY_CLAIM, ex["links"], ex["codes"])
        tid = _insert_topic(self.conn, welfare_status="可领", welfare_howto=howto)
        res = self._run(topn=10, bodies={tid: BODY_CLAIM})
        self.assertEqual(res["results"][0]["changed"], [])
        self.assertEqual(res["stats"]["unchanged"], 1)

    def test_dry_run_writes_nothing(self):
        tid = _insert_topic(self.conn, welfare_status="可领")
        res = self._run(topn=10, bodies={tid: BODY_NO_PATH}, dry_run=True)
        r = _row(self.conn, tid)
        self.assertEqual(r["welfare_status"], "可领")
        self.assertIsNone(r["last_verified_at"])
        n = self.conn.execute(
            "SELECT COUNT(*) c FROM t_audit_log WHERE action LIKE 'verify%'"
            " OR action='auto_verify_stats'").fetchone()["c"]
        self.assertEqual(n, 0, "dry-run 零写库")

    def test_pipeline_has_verify_step(self):
        # 验收 A 前半：核验步确实挂在 pipeline（防「失败不阻断」静默摘除复发）
        src = (ROOT / "scripts" / "radar.py").read_text(encoding="utf-8")
        self.assertIn("welfare_enrich.run_verification", src,
                      "pipeline 必须调用 run_verification（ADR 0005）")
        self.assertIn("RADAR_VERIFY_TOPN", src)
        self.assertIn("RADAR_VERIFY_QUOTA", src)


class TestLedgerAliveTop(unittest.TestCase):
    """核验步选取入口：与渲染同池同闸（💀 不进、纯度闸照走）"""

    def setUp(self):
        self.conn, self.path = _conn()

    def tearDown(self):
        self.conn.close()
        if os.path.exists(self.path):
            os.remove(self.path)

    def test_alive_top_pool_and_order(self):
        t_new = _insert_topic(self.conn, title="Kimi 免费额度限时领取",
                              created_at=_iso(NOW - timedelta(days=1)))
        t_old = _insert_topic(self.conn, title="豆包免费算力限时开放",
                              welfare_status=None,
                              created_at=_iso(NOW - timedelta(days=2)))
        t_dead = _insert_topic(self.conn, title="通义千问红包限时领取",
                               welfare_status="已失效",
                               created_at=_iso(NOW - timedelta(days=3)))
        alive = digest.ledger_alive_top(self.conn)
        ids = [t["id"] for t in alive]
        self.assertNotIn(t_dead, ids, "💀 已失效不进核验选取")
        self.assertIn(t_new, ids)
        self.assertIn(t_old, ids)
        self.assertEqual(ids.index(t_new) < ids.index(t_old), True,
                         "同层同截止：新收录优先（ADR 0004 新鲜度键）")
        self.assertEqual(digest.ledger_alive_top(self.conn, 1)[0]["id"], t_new)


class TestVerifiedSortWeight(unittest.TestCase):
    """验收 C：排序核验权重（源层级之后，ADR 0005）"""

    NOW = datetime(2026, 9, 28, 12, 0, 0, tzinfo=timezone.utc)

    def _t(self, **kw):
        t = {"id": 1, "title": "x", "_tier": "A", "welfare_expiry": None,
             "created_at": "2026-09-28T00:00:00.000000Z", "last_verified_at": None}
        t.update(kw)
        return t

    def _rank(self, *items):
        return sorted(items, key=lambda t: digest._ledger_sort_key(t, now=self.NOW))

    def test_fresh_verified_beats_unverified(self):
        v = self._t(last_verified_at=_iso(self.NOW - timedelta(hours=1)))
        u = self._t()
        ranked = self._rank(u, v)
        self.assertIs(ranked[0], v, "已核验且新鲜优先于未核验")

    def test_order_fresh_then_stale_then_none(self):
        fresh = self._t(last_verified_at=_iso(self.NOW - timedelta(hours=1)))
        stale = self._t(last_verified_at=_iso(self.NOW - timedelta(days=27)))
        none = self._t()
        ranked = self._rank(none, stale, fresh)
        self.assertIs(ranked[0], fresh)
        self.assertIs(ranked[1], stale, "超窗核验仍先于未核验（历史可信度）")
        self.assertIs(ranked[2], none)

    def test_newer_verification_first_among_fresh(self):
        v_new = self._t(last_verified_at=_iso(self.NOW - timedelta(hours=1)))
        v_old = self._t(last_verified_at="2026-09-27T02:00:00Z")
        ranked = self._rank(v_old, v_new)
        self.assertIs(ranked[0], v_new, "同级内核验越新越前")

    def test_tier_still_leads_verified(self):
        b_fresh = self._t(_tier="B", last_verified_at=_iso(self.NOW - timedelta(hours=1)))
        a_none = self._t(_tier="A")
        ranked = self._rank(b_fresh, a_none)
        self.assertIs(ranked[0], a_none, "源层级仍是第一键（权重在源层级之后）")

    def test_fresh_window_boundary(self):
        # ADR 0010：元组序改为 (tier, -completeness, exp, vkey, fresh)——vkey 移到索引 3
        edge = self._t(last_verified_at="2026-09-21T12:00:00Z")     # 恰 7 天 → 新鲜
        out = self._t(last_verified_at="2026-09-21T11:59:59Z")      # 超 1 秒 → 超窗
        self.assertEqual(digest._ledger_sort_key(edge, now=self.NOW)[3][0], 0)
        self.assertEqual(digest._ledger_sort_key(out, now=self.NOW)[3][0], 1)

    def test_unverified_key_group(self):
        # 未核验组键恒 (2, 0)——相对词测试（constitution_gates）按索引取截止键时不受干扰
        self.assertEqual(digest._ledger_sort_key(self._t(), now=self.NOW)[3], (2, 0))

    def test_completeness_slot_is_index_one(self):
        # ADR 0010：索引 1 = 四要素完整度（负数），无判定=0；核验键不再占索引 1
        self.assertEqual(digest._ledger_sort_key(self._t(), now=self.NOW)[1], 0)

    def test_window_constant_synced(self):
        # 两处常量各留一份避免模块环，值漂移会让排序口径与配额跳过口径分叉
        self.assertEqual(digest._VERIFY_FRESH_DAYS, welfare_enrich.VERIFY_FRESH_DAYS)


if __name__ == "__main__":
    unittest.main()
