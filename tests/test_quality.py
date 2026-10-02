"""
tests/test_quality.py — 信源质量四维评分 + 间隔调度（2026-09-30 ADR 0012 阶段 2.1/2.2）

本文件此前**不存在**——quality.py 是 pipeline step 6 的每日全量重算，零单测。
ADR 0012 修掉它的间隔复利缺陷时一并补上。

缺陷背景：adjusted_interval() 过去以**当前** crawl_interval_minutes 为基数乘
tier 倍率，而 run_quality 每日重算且无基准锚 ⇒ C/D 级源每轮累乘。实测
2026-09-30 有 99 个源间隔 > 100,000 分钟，最大 2,764,800 分钟（5.25 年），
源被悄悄饿死，且全程无审计留痕。

锁六件事：
  ① 基准锚幂等：连续多轮 run_quality，C/D 级源间隔不再累乘
  ② 锚只落一次且持久化到 extra_config.base_interval
  ③ 硬钳制：荒谬锚（5.25 年）被夹到 INTERVAL_CEIL，脏锚不外泄
  ④ PAUSED 源只算 tier，不改间隔（ADR 0012 阶段 2.2）
  ⑤ 变化超阈值写审计，小幅抖动不刷屏
  ⑥ 纯函数边界：resolve_base_interval 的锚缺失/锚损坏/锚合法三态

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
import quality  # noqa: E402


class ResolveBaseIntervalTest(unittest.TestCase):
    """纯函数层：resolve_base_interval / adjusted_interval 的边界。"""

    def test_unanchored_falls_back_to_frequency(self):
        """没锚过 → 按 frequency 落基准；未知 frequency 走 fallback。"""
        self.assertEqual(
            quality.resolve_base_interval({}, "daily", 240), 240)
        self.assertEqual(
            quality.resolve_base_interval({}, "every_12h", 240), 720)
        self.assertEqual(
            quality.resolve_base_interval({}, "weekly_monday", 240), 1440)
        self.assertEqual(
            quality.resolve_base_interval({}, "不存在的频率", 240), 240)

    def test_anchored_value_wins_over_frequency(self):
        """锚过就用锚，frequency 变化不改基准（否则外部改 frequency 会静默改调度）。"""
        cfg = {quality.BASE_INTERVAL_KEY: 360}
        self.assertEqual(quality.resolve_base_interval(cfg, "weekly_monday", 240), 360)

    def test_dirty_anchor_is_clamped(self):
        """历史脏锚（5.25 年）夹到 CEIL，绝不把饿死值固化成基准。"""
        cfg = {quality.BASE_INTERVAL_KEY: 2_764_800}
        self.assertEqual(quality.resolve_base_interval(cfg, "daily", 240),
                         quality.INTERVAL_CEIL)

    def test_corrupt_anchor_rebuilds(self):
        """锚损坏（非数字）→ 重新落一个，不抛异常。"""
        self.assertEqual(
            quality.resolve_base_interval({quality.BASE_INTERVAL_KEY: "不是数字"},
                                          "daily", 240), 240)

    def test_adjusted_interval_clamps_both_ends(self):
        """adjusted_interval 自身也钳制：脏基准 ×2 也不越界。"""
        self.assertEqual(quality.adjusted_interval(1, "D", 0),
                         quality.INTERVAL_FLOOR)
        self.assertEqual(quality.adjusted_interval(1_000_000, "D", 0),
                         quality.INTERVAL_CEIL)
        # 失败退避倍率叠加上限仍受钳制保护
        self.assertEqual(quality.adjusted_interval(1_000, "D", 9),
                         quality.INTERVAL_CEIL)


class QualityIntervalAnchoringTest(unittest.TestCase):
    """DB 层：run_quality 的落库行为。"""

    def setUp(self):
        self.tmpdir = tempfile.mkdtemp(prefix="quality_db_")
        self.path = os.path.join(self.tmpdir, "quality_test.db")
        init_db(self.path)
        self.conn = get_connection(self.path)
        self._orig_defaults = db.get_connection.__defaults__
        db.get_connection.__defaults__ = (self.path,)

    def tearDown(self):
        db.get_connection.__defaults__ = self._orig_defaults
        self.conn.close()
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def _mk(self, name: str, interval: int = 240, status: str = "ACTIVE",
            frequency: str = "daily", extra_config: str | None = None,
            fail_count: int = 0) -> int:
        cur = self.conn.execute(
            """INSERT INTO t_source (profile_id, name, biz_url, source_type,
                   crawl_interval_minutes, priority, status, frequency,
                   consecutive_fail_count, extra_config)
               VALUES (?, ?, ?, 'RSS', ?, 5, ?, ?, ?, ?)""",
            (PROFILE_DEFAULT, name, f"https://example.com/{name}", interval,
             status, frequency, fail_count, extra_config))
        self.conn.commit()
        return cur.lastrowid

    def _interval(self, sid: int) -> int:
        return int(self.conn.execute(
            "SELECT crawl_interval_minutes FROM t_source WHERE id=?", (sid,)
        ).fetchone()["crawl_interval_minutes"])

    def _extra(self, sid: int) -> dict:
        raw = self.conn.execute(
            "SELECT extra_config FROM t_source WHERE id=?", (sid,)).fetchone()["extra_config"]
        return quality._load_extra(raw)

    def _force_tier(self, sid: int, tier: str) -> None:
        """把 quality_tier 钉死，让分数波动不影响本用例要测的间隔逻辑。"""
        self.conn.execute("UPDATE t_source SET quality_tier=? WHERE id=?", (tier, sid))
        self.conn.commit()

    def test_repeated_runs_do_not_compound(self):
        """核心回归：跑五轮，间隔不漂移。

        修复前：240 → 360 → 540 → 810 → 1215（D 级 ×2 每轮），
        而 run_quality 由 pipeline step 6 每日全量重算，等于源被指数饿死。
        修复后：以 extra_config.base_interval 为基数，每轮结果恒等。

        不断言具体数值——新源算 C 还是 D 档取决于四维分数，变了会误伤本用例
        要锁的性质（幂等）。数值区间与钳制另有用例覆盖。
        """
        sid = self._mk("累乘源", interval=240)
        seen = []
        for _ in range(5):
            quality.run_quality(self.conn)
            seen.append(self._interval(sid))
        self.assertEqual(len(set(seen)), 1, f"间隔在多轮间漂移：{seen}")
        self.assertGreaterEqual(seen[0], quality.INTERVAL_FLOOR)
        self.assertLessEqual(seen[0], quality.INTERVAL_CEIL)

    def test_base_interval_anchored_once_and_persisted(self):
        """锚只落一次，且持久化在 extra_config 里（不在内存/不在临时变量）。"""
        sid = self._mk("锚源", interval=999)
        r1 = quality.run_quality(self.conn)
        self.assertEqual(r1["anchored"], 1)
        self.assertEqual(self._extra(sid)[quality.BASE_INTERVAL_KEY], 240)
        r2 = quality.run_quality(self.conn)
        self.assertEqual(r2["anchored"], 0, "第二轮不该重复落锚")

    def test_anchor_preserves_existing_extra_config_keys(self):
        """锚不能踩掉既有键（structure_hash / search_query 是别人写的）。"""
        sid = self._mk("带配置源", extra_config='{"search_query":"AI 羊毛","structure_hash":"abcd"}')
        quality.run_quality(self.conn)
        cfg = self._extra(sid)
        self.assertEqual(cfg["search_query"], "AI 羊毛")
        self.assertEqual(cfg["structure_hash"], "abcd")
        self.assertIn(quality.BASE_INTERVAL_KEY, cfg)

    def test_paused_source_tier_updated_but_interval_untouched(self):
        """阶段 2.2：PAUSED 源只算 tier（看板要看），间隔与 extra_config 一律不动。"""
        sid = self._mk("已暂停源", interval=777, status="PAUSED",
                       extra_config=json_str({"keep": "me"}))
        before = self._extra(sid)
        quality.run_quality(self.conn)
        self.assertEqual(self._interval(sid), 777, "PAUSED 源间隔被改写了")
        self.assertEqual(self._extra(sid), before, "PAUSED 源 extra_config 被改写了")
        row = self.conn.execute(
            "SELECT quality_tier FROM t_source WHERE id=?", (sid,)).fetchone()
        self.assertIsNotNone(row["quality_tier"], "PAUSED 源仍应算出 tier")

    def test_dirty_interval_gets_pulled_back_into_range(self):
        """存量脏值（复利污染出的 5.25 年）在首轮就被拉回钳制区间。"""
        sid = self._mk("饿死源", interval=2_764_800)
        quality.run_quality(self.conn)
        got = self._interval(sid)
        self.assertLess(got, 1_000, f"荒谬间隔没被拉回：{got}")
        self.assertGreaterEqual(got, quality.INTERVAL_FLOOR)
        self.assertLessEqual(got, quality.INTERVAL_CEIL)

    def test_audit_written_only_on_large_change(self):
        """超阈值留痕；小幅抖动不刷屏（每日全量重算不能一天写几百条审计）。"""
        self._mk("大变动源", interval=2_764_800)
        quality.run_quality(self.conn)
        n_after_big = self.conn.execute(
            "SELECT COUNT(*) c FROM t_audit_log WHERE action=?",
            (quality.INTERVAL_AUDIT_ACTION,)).fetchone()["c"]
        self.assertEqual(n_after_big, 1)
        row = self.conn.execute(
            "SELECT actor, target_type, detail FROM t_audit_log WHERE action=?",
            (quality.INTERVAL_AUDIT_ACTION,)).fetchone()
        self.assertEqual(row["actor"], "system")
        self.assertEqual(row["target_type"], "source")
        self.assertIn("2764800", row["detail"])  # from 值留痕
        self.assertIn("大变动源", row["detail"])

        # 第二轮无变化 ⇒ 不新增审计
        quality.run_quality(self.conn)
        n_after_idle = self.conn.execute(
            "SELECT COUNT(*) c FROM t_audit_log WHERE action=?",
            (quality.INTERVAL_AUDIT_ACTION,)).fetchone()["c"]
        self.assertEqual(n_after_idle, n_after_big)

    def test_result_reports_paused_skip_count(self):
        """返回值要能看出「算了多少、跳了多少」，否则看板会误读。"""
        self._mk("活跃", status="ACTIVE")
        self._mk("停用A", status="PAUSED")
        self._mk("停用B", status="PAUSED")
        r = quality.run_quality(self.conn)
        self.assertEqual(r["sources"], 3)
        self.assertEqual(r["skipped_paused"], 2)


def json_str(d: dict) -> str:
    import json
    return json.dumps(d, ensure_ascii=False)


class BetaCircleFallbackTest(unittest.TestCase):
    """2026-09-30 内测/公测/beta 族圈层兜底：此前「XX公测」无福利类型关联时
    落 general，内测招募圈（ai_beta_recruitment）永远吃不到关键词流量。"""

    def test_beta_titles_map_to_beta_circle(self):
        for t in ("千问办公QwenWork公测：注册送积分", "某模型内测资格开放申请",
                  "Qwen beta waitlist open", "TestFlight 内测招募",
                  "Qwen 官方白名单申请开放", "智谱招募 GLM-5 体验官",
                  "Claude insider program open"):
            topic = {"title": t, "summary": "",
                     "ai_vendor_welfare_type": None, "discovery_channel": None}
            self.assertEqual(quality._heuristic_circle(topic), "ai_beta_recruitment", t)

    def test_existing_priorities_unchanged(self):
        # 原关键词优先级不回退：免费token仍归 free_quota，赛事仍归竞赛圈
        base = {"summary": "", "ai_vendor_welfare_type": None, "discovery_channel": None}
        self.assertEqual(quality._heuristic_circle(
            {**base, "title": "DeepSeek送1000万免费Token"}), "ai_vendor_free_quota")
        self.assertEqual(quality._heuristic_circle(
            {**base, "title": "天池AI大赛报名开启"}), "ai_competition_domestic")

    def test_airdrop_family_maps_to_free_quota_circle(self):
        # 2026-09-30 第二轮：空投/赠金/兑换码归免费额度圈（内测圈之后兜住；
        # 「开学季」归学生圈优先，不在此列）
        base = {"summary": "", "ai_vendor_welfare_type": None, "discovery_channel": None}
        for t in ("智谱空投 1000 万 Token", "智谱新客赠金活动注册领取",
                  "某平台兑换码序列号发放"):
            self.assertEqual(quality._heuristic_circle({**base, "title": t}),
                             "ai_vendor_free_quota", t)


if __name__ == "__main__":
    unittest.main()
