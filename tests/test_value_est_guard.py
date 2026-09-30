#!/usr/bin/env python3
"""
tests/test_value_est_guard.py — 估值量纲守卫 + 富化选取对齐（2026-09-28 优化轮）

三个事故驱动的回归锁：
1. 文本现金价封顶：estimate_value_cny 把标题里任何 ¥/元数字当估值——
   「限时补贴价 10.59 万元起」→ est ¥105900 挂榜（#1733 汽车补贴事故）。
   规则：文本现金匹配 >¥10000 视为商品价格拒估；token 数学估值不受此限
   （token 锚口径自带量纲）。
2. 富化 CLI 默认跨源：enrich-welfare 默认 source_id=750 单源，R-12 不确定集
   漏斗只在 source_id=0 生效——自动化心跳用 CLI，等于漏斗从未在心跳里跑过
   （2026-09-27 实测：默认档候选仅 6 条 vs 跨源 30 条）。
3. 富化选取 deny 过滤：比赛/越界域（WELFARE_OFFTOPIC）条目占 R-12 tier①
   优先位吃富化预算（昨日 top15 被比赛帖占 7 席）——选取后过滤，课程词
   不在过滤集（真羊毛标题可含「教程」）。
"""
from __future__ import annotations

import os
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))

import value_est  # noqa: E402
import welfare_enrich  # noqa: E402
import wool_shadow  # noqa: E402
from db import init_db, get_connection, PROFILE_DEFAULT  # noqa: E402


class TestTextCnyCap(unittest.TestCase):
    def test_product_price_rejected(self):
        # #1733 真实标题形态：车价补贴≠羊毛价值
        self.assertIsNone(value_est.estimate_value_cny(
            "上汽 MG 07 旅行车谍照曝光：现款限时补贴价 10.59 万元起"))
        self.assertIsNone(value_est.estimate_value_cny(
            "广西追加4.2亿元购车补贴"))

    def test_normal_cash_wool_kept(self):
        self.assertEqual(value_est.estimate_value_cny("新用户送 500 元代金券"), 500.0)
        self.assertEqual(value_est.estimate_value_cny("实名认证领 16 元券"), 16.0)

    def test_enterprise_tier_excluded(self):
        """2026-09-30 用户打脸轮（#176 事故）：多档金额 max 取到企业档虚标 ¥500。

        学生认证送50元+企业认证送500元 → 只认个人可及档 = ¥50。"""
        ev = value_est.estimate_value_cny(
            "硅基流动：9B以下模型永久免费+学生认证送50元+企业认证送500元")
        self.assertEqual(ev, 50.0)

    def test_token_math_uncapped(self):
        # 30 亿 token ≈ ¥300（锚 0.1/1M）——token 口径不受现金封顶影响
        self.assertEqual(value_est.estimate_value_cny("开通即送 30 亿 Token"), 300.0)


class TestEnrichCliDefaults(unittest.TestCase):
    def test_default_source_is_cross(self):
        ap = welfare_enrich.build_arg_parser()
        args = ap.parse_args(["--limit", "5"])
        self.assertEqual(args.source_id, 0,
                         "CLI 默认必须跨源（R-12 漏斗只在 source_id=0 生效）")

    def test_radar_cli_default_is_cross(self):
        import radar
        # radar.py 的子解析器在 main() 内联构建；这里直接校验源码常量防漂移
        src = (ROOT / "scripts" / "radar.py").read_text(encoding="utf-8")
        self.assertIn('p_ew.add_argument("--source-id", type=int, default=0', src)


class TestEnrichDenyFilter(unittest.TestCase):
    def setUp(self):
        fd, self.path = tempfile.mkstemp(suffix=".db")
        os.close(fd)
        init_db(self.path)
        self.conn = get_connection(self.path)
        self.sid = self.conn.execute(
            "INSERT INTO t_source (profile_id, name, biz_url, source_type,"
            " crawl_interval_minutes, priority, status)"
            " VALUES (?, 's', 'https://s.example.com', 'rss', 240, 5, 'ACTIVE')",
            (PROFILE_DEFAULT,)).lastrowid

    def tearDown(self):
        self.conn.close()
        if os.path.exists(self.path):
            os.remove(self.path)

    def _mk_topic(self, title):
        tid = self.conn.execute(
            "INSERT INTO t_topic (profile_id, title, circle_code, status,"
            " discovery_channel, applicable_profiles, created_at)"
            " VALUES (?, ?, 'default', 'ACTIVE', 'user_reported', '[\"default\"],',"
            " strftime('%Y-%m-%dT%H:%M:%fZ','now'))",
            (PROFILE_DEFAULT, title)).lastrowid
        raw = self.conn.execute(
            "INSERT INTO t_raw_item (profile_id, source_id, content_hash, title,"
            " raw_content, url, fetched_at)"
            " VALUES (?, ?, ?, ?, '内容', 'https://x.example.com/t/1',"
            " strftime('%Y-%m-%dT%H:%M:%fZ','now'))",
            (PROFILE_DEFAULT, self.sid, f"h{tid}", title)).lastrowid
        self.conn.execute(
            "INSERT INTO t_topic_source_rel (topic_id, raw_item_id, source_id)"
            " VALUES (?, ?, ?)", (tid, raw, self.sid))
        return tid

    def test_competition_filtered_from_candidates(self):
        comp = self._mk_topic("2026全球AI创新创业大赛：总奖金30万")
        ok = self._mk_topic("DeepSeek 新用户 500 万免费 Token 领取教程")
        relay = self._mk_topic("LinkAGI：给 Codex、Claude Code 用的 AI API 中转")
        self.conn.commit()
        rows = welfare_enrich.select_welfare_topics(self.conn, 0, 10)
        ids = [r["id"] for r in rows]
        self.assertNotIn(comp, ids, "比赛帖（OFFTOPIC）不得占富化预算")
        self.assertIn(ok, ids, "含『教程』的真羊毛不得被课程词误杀")
        self.assertIn(relay, ids, "『中转』类真羊毛不得被 OFFTOPIC 整表误杀（首轮过杀教训）")

    def test_shadow_mismatch_priority_survives_filter(self):
        # tier① 判定不一致的优先位在过滤后仍应生效
        wool = self._mk_topic("硅基流动新用户注册即得 14 元免费额度")
        comp = self._mk_topic("天池AI大赛·具身大模型挑战赛")
        self.conn.execute(
            "INSERT INTO t_wool_shadow (profile_id, topic_id, run_date,"
            " shadow_score, band, gate_wool) VALUES (?,?,?,?,?,?)",
            (PROFILE_DEFAULT, wool, "2026-09-28", 5.0, "pass", 0))
        self.conn.commit()
        rows = welfare_enrich.select_welfare_topics(self.conn, 0, 10)
        self.assertEqual(rows[0]["id"], wool, "过滤后影子新召回仍是第一优先")
        self.assertNotIn(comp, [r["id"] for r in rows])


if __name__ == "__main__":
    unittest.main()
