"""
tests/test_constitution_gates.py — 宪法 §〇.3 反幻觉三闸回归（2026-09-25）

覆盖：
  - doctor 产出质量（从未产榜 HINT / 24h 断供 INFO / 连续 3 产榜日 alive=0 INFO / 正常 OK——2026-09-28 判决：仪器待重设计，不判产品失败）
  - doctor 反馈闭环（30 天 0 反馈 0 act = WARN，措辞=仪器待重设计；有反馈 = OK）
  - value_est 估值锚（references/value_anchor.json 唯一落点加载 + anchor_info + 折算数学）
  - digest 榜单排序（ADR 0004：est 高分不再置顶、截止近/新鲜度生效）与渲染（估¥ 前缀/--did 短码/反馈模板/无出处汇总）

零依赖：仅标准库 unittest；DB 用临时库，绝不碰 radar_live.db；不发起真实网络请求。
"""
import json
import os
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))

from db import init_db, get_connection, PROFILE_DEFAULT  # noqa: E402
import doctor  # noqa: E402
import value_est  # noqa: E402
import digest  # noqa: E402


def _utc_iso(dt: datetime) -> str:
    return dt.strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def _levels(checks):
    return {c["name"]: c["level"] for c in checks}


class _TempDbCase(unittest.TestCase):
    def setUp(self):
        self.path = tempfile.mktemp(suffix=".db")
        init_db(self.path)
        self.conn = get_connection(self.path)

    def tearDown(self):
        self.conn.close()
        if os.path.exists(self.path):
            os.remove(self.path)


class DoctorOutputQuality(_TempDbCase):
    def _ledger(self, created: datetime, alive: int):
        self.conn.execute(
            "INSERT INTO t_audit_log (profile_id, actor, action, target_type, target_id, detail, created_at)"
            " VALUES (?, 'system', 'digest_ledger', 'report', 'r', ?, ?)",
            (PROFILE_DEFAULT, json.dumps({"alive": alive, "shown": alive}), _utc_iso(created)),
        )
        self.conn.commit()

    def _daily(self, created: datetime, alive: int):
        """日报记录（2026-10-06 起 doctor 的「留白」判定只看日报，不看总榜）。

        理由：总榜是按需刷新的累计视图，一天没刷总榜不代表这天没出货；日报才是
        每日产品。此前 doctor 把两者合并进同一个日期键，且总榜总在日报 6 分钟后
        写（audit id 更大、倒序先遇到），于是**日报 alive=0 被总榜结构性掩盖**，
        体检在「今天一单没出」的日子照样打 ✅。
        """
        self.conn.execute(
            "INSERT INTO t_audit_log (profile_id, actor, action, target_type, target_id, detail, created_at)"
            " VALUES (?, 'system', 'digest_daily', 'report', 'r', ?, ?)",
            (PROFILE_DEFAULT, json.dumps({"alive": alive, "shown": alive}), _utc_iso(created)),
        )
        self.conn.commit()

    def _backfill(self, entries, daily: bool = True):
        """按时间正序插入（id 随时间递增，倒序查询时 rows[0]=最新一条）。"""
        writer = self._daily if daily else self._ledger
        for created, alive in sorted(entries):
            writer(created, alive)

    def test_no_ledger_hint(self):
        checks = doctor.run_checks(self.conn, proxy_probe=lambda a: True)
        self.assertEqual(_levels(checks)["产出质量"], doctor.HINT)

    def test_fresh_daily_ok(self):
        self._daily(datetime.now(timezone.utc) - timedelta(hours=2), alive=5)
        checks = doctor.run_checks(self.conn, proxy_probe=lambda a: True)
        self.assertEqual(_levels(checks)["产出质量"], doctor.OK)

    def test_ledger_only_is_hint_not_ok(self):
        """只有总榜、没有日报时**不能报 OK**——我们并不知道日报出了几单。"""
        self._ledger(datetime.now(timezone.utc) - timedelta(hours=2), alive=5)
        checks = doctor.run_checks(self.conn, proxy_probe=lambda a: True)
        self.assertEqual(_levels(checks)["产出质量"], doctor.HINT)
        self.assertIn("没有日报", next(
            c["msg"] for c in checks if c["name"] == "产出质量"))

    def test_ledger_does_not_mask_blank_daily(self):
        """核心回归：总榜 alive>0 不能掩盖同一天日报 alive=0。"""
        now = datetime.now(timezone.utc)
        self._daily(now - timedelta(hours=1), 0)
        self._ledger(now - timedelta(minutes=30), 24)   # 总榜总在日报之后跑
        checks = doctor.run_checks(self.conn, proxy_probe=lambda a: True)
        self.assertEqual(_levels(checks)["产出质量"], doctor.INFO)
        msg = next(c["msg"] for c in checks if c["name"] == "产出质量")
        self.assertIn("日报 alive=0", msg)
        self.assertIn("总榜 alive=24", msg)

    def test_stale_ledger_info(self):
        # 2026-09-28 判决（ADR 0004）：24h 断供是度量仪器待重设计，降 INFO 不进退出码
        self._ledger(datetime.now(timezone.utc) - timedelta(hours=30), alive=5)
        checks = doctor.run_checks(self.conn, proxy_probe=lambda a: True)
        self.assertEqual(_levels(checks)["产出质量"], doctor.INFO)

    def test_three_blank_days_info(self):
        # 连续留白同理降 INFO：留白 ≠ 产品失败
        now = datetime.now(timezone.utc)
        self._backfill([(now - timedelta(days=i, hours=1), 0) for i in range(3)])
        checks = doctor.run_checks(self.conn, proxy_probe=lambda a: True)
        self.assertEqual(_levels(checks)["产出质量"], doctor.INFO)
        self.assertIn("仪器待重设计", next(
            c["msg"] for c in checks if c["name"] == "产出质量"))

    def test_blank_then_alive_ok(self):
        now = datetime.now(timezone.utc)
        self._backfill([
            (now - timedelta(hours=2), 4),
            (now - timedelta(days=1, hours=1), 0),
            (now - timedelta(days=2, hours=1), 0),
        ])
        checks = doctor.run_checks(self.conn, proxy_probe=lambda a: True)
        self.assertEqual(_levels(checks)["产出质量"], doctor.OK)


class DoctorFeedbackLoop(_TempDbCase):
    """ADR 0020 缺陷二守卫：判据按 t_audit_log.actor 拆分真用户反馈与 agent 自查。

    旧判据 `fb30==0 and act30==0` 会被 agent 自评灌满的 fb30 掩盖，导致唯一
    不可自证的 act=1 被输出成 OK。改后：只有 actor='user' 的反馈才算用户反馈。
    """

    def _mk_topic(self, tid: int = 1):
        self.conn.execute(
            "INSERT INTO t_topic (id, profile_id, title, created_at) VALUES (?,?,?,?)",
            (tid, PROFILE_DEFAULT, "topic", _utc_iso(datetime.now(timezone.utc))),
        )
        self.conn.commit()

    def _add_feedback(self, topic_id: int, actor: str, reason: str = "有用"):
        """走真实路径落 feedback + 审计行（审计行带 actor，是新判据的数据源）。"""
        now = _utc_iso(datetime.now(timezone.utc))
        self.conn.execute(
            "INSERT INTO t_feedback (profile_id, topic_id, feedback, reason,"
            " recorded_at, created_at) VALUES (?,?, 'useful', ?, ?, ?)",
            (PROFILE_DEFAULT, topic_id, reason, now, now),
        )
        self.conn.execute(
            "INSERT INTO t_audit_log (profile_id, actor, action, target_type, target_id,"
            " detail, created_at) VALUES (?,?, 'feedback', 'topic', ?, ?, ?)",
            (PROFILE_DEFAULT, actor, str(topic_id),
             '{"feedback": "useful", "reason": "%s"}' % reason, now),
        )
        self.conn.commit()

    def _loop_level(self):
        checks = doctor.run_checks(self.conn, proxy_probe=lambda a: True)
        return _levels(checks)["反馈闭环"], next(
            c["msg"] for c in checks if c["name"] == "反馈闭环")

    def test_no_feedback_no_act_warn(self):
        checks = doctor.run_checks(self.conn, proxy_probe=lambda a: True)
        self.assertEqual(_levels(checks)["反馈闭环"], doctor.WARN)

    def test_agent_only_feedback_still_warns(self):
        """新守卫：光有 agent 自查不算闭环活着——这正是旧判据漏掉的情形。"""
        self._mk_topic()
        self._add_feedback(1, "agent", "verify: 机器核验")
        level, _ = self._loop_level()
        self.assertEqual(level, doctor.WARN)

    def test_recent_feedback_ok(self):
        self._mk_topic()
        self._add_feedback(1, "user", "有用")
        level, _ = self._loop_level()
        self.assertEqual(level, doctor.OK)

    def test_act_counts_as_loop_alive(self):
        """act 本身即最强参与信号：有 act 就不能判 WARN。"""
        self._mk_topic()
        now = datetime.now(timezone.utc)
        self.conn.execute(
            "INSERT INTO t_interaction (profile_id, topic_id, event_type, created_at)"
            " VALUES (?,?, 'act', ?)",
            (PROFILE_DEFAULT, 1, _utc_iso(now - timedelta(days=10))),
        )
        self.conn.commit()
        level, _ = self._loop_level()
        self.assertNotEqual(level, doctor.WARN)

    def test_actor_split_is_visible_in_message(self):
        """真伪比例必须出现在文案里——比例藏起来就等于绿灯。"""
        self._mk_topic()
        self._add_feedback(1, "user", "有用")
        self._add_feedback(1, "agent", "verify: x")
        _, msg = self._loop_level()
        self.assertIn("真用户反馈 1 条", msg)
        self.assertIn("agent 自查 1 条", msg)
        self.assertIn("观察指标", msg)


class ValueAnchor(unittest.TestCase):
    def test_anchor_loaded_from_references(self):
        price, as_of = value_est.anchor_info()
        self.assertIsInstance(price, float)
        self.assertGreater(price, 0)
        self.assertTrue(as_of, "锚文件必须带校准日期")

    def test_token_math_derives_from_anchor(self):
        price, _ = value_est.anchor_info()
        self.assertAlmostEqual(
            value_est.estimate_value_cny("送 500万 tokens 免费额度"),
            price * 5.0, delta=max(price * 5.0 * 0.01, 0.01))
        self.assertAlmostEqual(
            value_est.estimate_value_cny("免费领 1亿 tokens"),
            price * 100.0, delta=max(price * 100.0 * 0.01, 0.01))

    def test_prize_pool_not_valued(self):
        # 奖池是彩票期望值不是能薅到的钱——不标假 ¥（2026-09-25 用户纠错）
        self.assertIsNone(value_est.estimate_value_cny(
            "GOAI世界人工智能开源大赛：500万奖金池+全场大奖100万元"))

    def test_anchor_file_is_single_source(self):
        data = json.loads((ROOT / "references" / "value_anchor.json").read_text(encoding="utf-8"))
        self.assertIn("price_per_1m_cny", data)
        self.assertIn("as_of", data)


class LedgerProvenanceGate(unittest.TestCase):
    def _t(self, **kw):
        t = {"id": 1, "title": "x", "title_zh": None, "_tier": "A", "_mark": "✅",
             "_is_new": False, "est_value_cny": 300.0, "comprehensive_score": 1.0,
             "welfare_expiry": None, "welfare_howto": None, "platform_command": None,
             "ai_vendor_welfare_type": "免费额度", "welfare_status": None,
             "origin_domain": None, "reference_url": None}
        t.update(kw)
        return t

    def test_est_high_score_no_longer_tops(self):
        # ADR 0004：est_value 退出排序——¥105900 幻觉估值不得再压过截止近的条目
        whale = self._t(est_value_cny=105900.0, welfare_expiry=None,
                        created_at="2026-09-01T00:00:00.000000Z")
        small = self._t(est_value_cny=3.0, welfare_expiry="2026-09-30",
                        created_at="2026-09-20T00:00:00.000000Z")
        ranked = sorted([whale, small], key=digest._ledger_sort_key)
        self.assertIs(ranked[0], small)

    def test_expiry_proximity_first(self):
        # 截止近优先：未过期且日期越近越前；无截止/解析不了排其后
        sooner = self._t(welfare_expiry="2026-09-30", est_value_cny=None,
                         created_at="2026-09-28T00:00:00.000000Z")
        later = self._t(welfare_expiry="2026-12-31", est_value_cny=None,
                        created_at="2026-09-28T00:00:00.000000Z")
        none = self._t(welfare_expiry=None, created_at="2026-09-28T00:00:00.000000Z")
        ranked = sorted([later, none, sooner], key=digest._ledger_sort_key)
        self.assertIs(ranked[0], sooner)
        self.assertIs(ranked[1], later)
        self.assertIs(ranked[2], none)

    def test_relative_expiry_no_proximity_rank(self):
        # 「N天」相对词不猜日期（不误杀）——失去截止近资格，与无截止同组
        # （键位 2=截止键：2026-09-28 核验进管线后在 1 位插入了核验权重键）
        rel = self._t(welfare_expiry="9天", created_at="2026-09-28T00:00:00.000000Z")
        none = self._t(welfare_expiry=None, created_at="2026-09-28T00:00:00.000000Z")
        self.assertEqual(digest._ledger_sort_key(rel)[2],
                         digest._ledger_sort_key(none)[2])

    def test_freshness_breaks_ties(self):
        # 同层级、同截止状态：新收录优先
        old = self._t(welfare_expiry=None, created_at="2026-08-01T00:00:00.000000Z")
        new = self._t(welfare_expiry=None, created_at="2026-09-28T00:00:00.000000Z")
        ranked = sorted([old, new], key=digest._ledger_sort_key)
        self.assertIs(ranked[0], new)

    def test_tier_still_leads(self):
        # 源层级仍是第一键：A 层在 B 层前，即使 B 层截止更近、更新
        a = self._t(_tier="A", welfare_expiry=None,
                    created_at="2026-08-01T00:00:00.000000Z")
        b = self._t(_tier="B", welfare_expiry="2026-09-30",
                    created_at="2026-09-28T00:00:00.000000Z")
        ranked = sorted([b, a], key=digest._ledger_sort_key)
        self.assertIs(ranked[0], a)

    def test_render_estimate_prefix_and_did_shortcode(self):
        t = self._t(_has_provenance=True, reference_url="https://x.example/a")
        lines = digest._render_ledger("2026-09-25", [t], [t], [], 0, 0, {}, {}, 0, 0, 0)
        text = "\n".join(lines)
        self.assertIn("估¥300", text)
        self.assertNotIn("] — ¥300", text)
        # act 破零（2026-09-29 P0）：did N 的 N=主榜行号（旧文案把 topic id 当
        # 序号传，照跑必报「序号超界」——死链文案不得回归）
        self.assertIn("radar.py did 1", text)
        self.assertNotIn("digest --did 1", text)
        self.assertIn("反馈模板", text)
        self.assertIn("value_anchor.json", text)
        self.assertIn("act-inbox", text)

    def test_render_unsourced_summary(self):
        lines = digest._render_ledger("2026-09-25", [], [], [], 0, 0, {}, {}, 0, 0, 7)
        self.assertIn("7 条 A 层无出处", "\n".join(lines))


class WoolPurityAIGate(unittest.TestCase):
    """2026-09-25 用户口径锁定：英文羊毛要能进（词表根治）+ 工具/课程要挡住。

    背景：entity/digest 词表原为纯中文，TG 线报英文羊毛 raw 抓到但 100% 静默丢弃；
    修复后涌入口打开，同日用户定口径"这些工具和课程，我不满意……一定过滤"——
    非AI工具限免与课程硬拒，AI 羊毛放行。
    """

    def test_entity_signal_recognizes_english(self):
        import entity
        self.assertTrue(entity._has_signal_word("AOMEI Backupper Pro [FREE for a limited time]"))
        self.assertTrue(entity._has_signal_word("Free Course: ChatGPT Guide"))
        self.assertFalse(entity._has_signal_word("Suspecting court of using AI, man injected prompts"))

    def test_gate_rejects_course_even_ai(self):
        import digest as dg
        r = dg._gate_reject({"title": "Free Course: ChatGPT for Product Management Udemy", "summary": ""})
        self.assertIsNotNone(r)
        self.assertIn("课程", r)

    def test_gate_rejects_non_ai_tool_giveaway(self):
        import digest as dg
        r = dg._gate_reject({"title": "AOMEI Backupper Pro 7.3.0 [FREE for a limited time]", "summary": ""})
        self.assertIsNotNone(r)
        self.assertIn("非AI工具", r)

    def test_gate_passes_ai_giveaway(self):
        import digest as dg
        self.assertIsNone(dg._gate_reject(
            {"title": "Kling AI Pro 1-Year Subscription FREE Giveaway", "summary": ""}))
        self.assertIsNone(dg._gate_reject(
            {"title": "Free API credits for DeepSeek V4 (limited time)", "summary": ""}))

    def test_ai_signal_word_boundaries(self):
        import guards
        self.assertTrue(guards.is_ai_signal("Kling AI Pro free"))
        self.assertTrue(guards.is_ai_signal("送 DeepSeek API 额度"))
        # 词边界：email/maintain 里的 "ai" 不算 AI 信号
        self.assertFalse(guards.is_ai_signal("Backup your email for free, maintain 3 copies"))

    def test_gate_rejects_account_selling_jargon(self):
        """2026-09-30 用户实测打脸轮：#1926 成品号出售帖曾入主榜置顶（宪法风险类失守）。"""
        import digest as dg
        r = dg._gate_reject({"title": "智友社上新啦， Manus Pro 稳定特殊渠道月卡独享成品号 1（5000 积分，质保首登）",
                             "summary": ""})
        self.assertIsNotNone(r)
        self.assertIn("风险", r)

    def test_gate_rejects_paid_proxy_trial(self):
        """2026-09-30 用户实测打脸轮：#1928 付费住宅IP代理试用曾入主榜置顶（机场类灰产边缘）。"""
        import digest as dg
        r = dg._gate_reject({"title": "国庆福利✅ 免费试用✅ 真实住宅 IP · 高匿名 · 防关联 · 稳定高速",
                             "summary": ""})
        self.assertIsNotNone(r)
        self.assertIn("风险", r)

    def test_gate_rejects_pingti_free_tool(self):
        """2026-09-30 用户实测打脸轮：#1935 平替工具帖曾入主榜置顶（非AI工具限免形态漏网）。"""
        import digest as dg
        r = dg._gate_reject({"title": "平替超级右键专业版 99% 的功能，并且立志于解锁所有高级功能都免费的右键菜单工具",
                             "summary": ""})
        self.assertIsNotNone(r)
        self.assertIn("非AI工具", r)

    def test_pingti_ai_tool_survives(self):
        """平替形态词不误杀 AI 羊毛：带 AI 信号的工具/模型平替帖放行。"""
        import digest as dg
        self.assertIsNone(dg._gate_reject(
            {"title": "开源平替 Claude Code 的命令行 agent，免费额度领起来", "summary": ""}))


class LedgerMinValueFloor(unittest.TestCase):
    """2026-09-30 用户拍板：「500万token 这种弱智的很少的就不要给我」。

    MIN_WOOL_VALUE_CNY=2：est <¥2 不入池（500万token≈¥0.5 消失）；est=None
    （没法估）不受线管辖；高价值照常入池。"""

    def _t(self, **kw) -> dict:
        t = {"id": 1, "title": "AI 平台送 token 额度", "title_zh": None,
             "_tier": "A", "_is_new": False}
        t.update(kw)
        return t

    def test_low_value_excluded(self):
        import digest as dg
        pool, stats = dg.ledger_pool([self._t(est_value_cny=0.5)], {}, "2026-09-30")
        self.assertEqual(pool, [])
        self.assertEqual(stats["lowvalue"], 1)

    def test_unestimated_survives(self):
        import digest as dg
        t = self._t(est_value_cny=None, ai_vendor_welfare_type="免费额度")
        pool, stats = dg.ledger_pool([t], {}, "2026-09-30")
        self.assertEqual(len(pool), 1)
        self.assertEqual(stats["lowvalue"], 0)

    def test_valuable_survives(self):
        import digest as dg
        t = self._t(est_value_cny=300.0, ai_vendor_welfare_type="免费额度")
        pool, _ = dg.ledger_pool([t], {}, "2026-09-30")
        self.assertEqual(len(pool), 1)


class ChannelCoverageAudit(_TempDbCase):
    """2026-09-25 事故根治回归：REDDIT_JSON 通道躺半年 0 源没人看见——有引擎没车必须现形。"""

    def test_zero_source_channel_flagged(self):
        import sqlite3 as _sq
        # 空库：所有已知通道都 0 源 → 必须报 HINT（REDDIT_JSON 等在豁免单里不报）
        checks = doctor.run_checks(self.conn, proxy_probe=lambda a: True)
        cov = next(c for c in checks if c["name"] == "通道覆盖")
        self.assertEqual(cov["level"], doctor.HINT)
        self.assertIn("GH_SEARCH", cov["msg"])

    def test_all_channels_covered_ok(self):
        for ch in doctor._KNOWN_CHANNELS - doctor._CHANNEL_ZERO_OK.keys():
            self.conn.execute(
                "INSERT INTO t_source (profile_id, name, biz_url, source_type) VALUES ('default', ?, ?, ?)",
                (ch, f"https://x.example/{ch}", ch))
        self.conn.commit()
        checks = doctor.run_checks(self.conn, proxy_probe=lambda a: True)
        cov = next(c for c in checks if c["name"] == "通道覆盖")
        self.assertEqual(cov["level"], doctor.OK)


class SearchLayerAudit(_TempDbCase):
    """2026-09-30 真集成回归：搜索层执行从文字契约变 doctor 可审计硬闸门。

    口径约束：执行类审计可 WARN（同反馈闭环），不许 CRIT（宪法闸：产出/执行
    缺失不是 CRIT 级事故）；空库双零 = WARN（还没人搜过是事实）。
    """

    def test_empty_db_warn(self):
        checks = doctor.run_checks(self.conn, proxy_probe=lambda a: True)
        audit = next(c for c in checks if c["name"] == "搜索层执行")
        self.assertEqual(audit["level"], doctor.WARN)
        self.assertIn("搜索层未执行", audit["msg"])

    def test_recent_activity_ok(self):
        now = datetime.now(timezone.utc)
        self.conn.execute(
            "INSERT INTO t_frontier_hypothesis (profile_id, kind, text, origin, status,"
            " attempts, last_run, created_at) VALUES (?, 'query', '测试假设', 'cross',"
            " 'pending', 1, ?, ?)",
            (PROFILE_DEFAULT, _utc_iso(now - timedelta(hours=2)), _utc_iso(now)))
        self.conn.execute(
            "INSERT INTO t_topic (profile_id, title, discovery_channel, created_at)"
            " VALUES (?, '测试羊毛', 'ai_search', ?)",
            (PROFILE_DEFAULT, _utc_iso(now - timedelta(hours=3))))
        self.conn.commit()
        checks = doctor.run_checks(self.conn, proxy_probe=lambda a: True)
        audit = next(c for c in checks if c["name"] == "搜索层执行")
        self.assertEqual(audit["level"], doctor.OK)
        self.assertIn("frontier 回填 1 次", audit["msg"])
        self.assertIn("ai_search 产出 1 条", audit["msg"])

    def test_stale_activity_still_warn(self):
        # 24h 窗口外的活动不算执行（防旧账充数）
        self.conn.execute(
            "INSERT INTO t_frontier_hypothesis (profile_id, kind, text, origin, status,"
            " attempts, last_run, created_at) VALUES (?, 'query', '旧假设', 'cross',"
            " 'pending', 1, ?, ?)",
            (PROFILE_DEFAULT, _utc_iso(datetime.now(timezone.utc) - timedelta(hours=30)),
             _utc_iso(datetime.now(timezone.utc) - timedelta(hours=30))))
        self.conn.commit()
        checks = doctor.run_checks(self.conn, proxy_probe=lambda a: True)
        audit = next(c for c in checks if c["name"] == "搜索层执行")
        self.assertEqual(audit["level"], doctor.WARN)


class GithubSearchAdapter(unittest.TestCase):
    def test_parse_github_search(self):
        import fetcher, json as _json
        payload = _json.dumps({"items": [
            {"full_name": "a/free-llm", "description": "free api list", "html_url": "https://github.com/a/free-llm",
             "pushed_at": "2026-09-25T10:00:00Z", "stargazers_count": 42},
            {"full_name": "", "description": "no name"},
        ]})
        items = fetcher.parse_github_search(payload, "https://api.github.com/search/repositories?q=x")
        self.assertEqual(len(items), 1)
        self.assertEqual(items[0]["url"], "https://github.com/a/free-llm")
        self.assertIn("a/free-llm", items[0]["title"])
        self.assertIn("⭐42", items[0]["summary"])

    def test_parse_github_search_bad_payload(self):
        import fetcher
        self.assertEqual(fetcher.parse_github_search("not json", "u"), [])


if __name__ == "__main__":
    unittest.main()
