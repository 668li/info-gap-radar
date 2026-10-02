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


class TestFmtEst(unittest.TestCase):
    """2026-09-30 真集成回归：¥ 估值渲染保留有效数字（¥0.1 不再显示成估¥0）。"""

    def test_small_values_keep_precision(self):
        self.assertEqual(digest._fmt_est(0.1), "估¥0.1")
        self.assertEqual(digest._fmt_est(0.05), "估¥0.05")
        self.assertEqual(digest._fmt_est(2.0), "估¥2")

    def test_mid_and_large_values(self):
        self.assertEqual(digest._fmt_est(16), "估¥16")
        self.assertEqual(digest._fmt_est(10.5), "估¥10.5")
        self.assertEqual(digest._fmt_est(150.0), "估¥150", "整数百位不得被剥尾零")
        self.assertEqual(digest._fmt_est(1234.0), "估¥1234")

    def test_invalid_returns_dash(self):
        self.assertEqual(digest._fmt_est(None), "—")
        self.assertEqual(digest._fmt_est("abc"), "—")


class TestBetaHintRegex(unittest.TestCase):
    """2026-09-30 内测/公测/beta 族福利证据词回归：英文 waitlist/early access
    线报此前 0 命中（与 2026-09-25 英文羊毛断点同构），中文补 邀测/抢先体验。"""

    def test_chinese_beta_words_hit(self):
        for t in ("通义千问 Qwen3.5 开启内测申请", "DeepSeek V4 Flash公测上线",
                  "某模型邀测资格发放", "GPT-6 抢先体验名额限时开放"):
            self.assertTrue(digest._WELFARE_HINT_RE.search(t), t)

    def test_english_beta_words_hit(self):
        for t in ("Qwen beta waitlist is open", "Get early access to the new model",
                  "OpenAI open beta now live", "closed beta invite-only"):
            self.assertTrue(digest._WELFARE_HINT_RE.search(t), t)

    def test_plain_news_still_misses(self):
        for t in ("小米发布新款芯片", "某公司完成 B 轮融资"):
            self.assertFalse(digest._WELFARE_HINT_RE.search(t), t)

    def test_expanded_family_hits(self):
        # 2026-09-30 第二轮全族：资格族 + 发放族 + 紧迫词（紧迫词只进嗅探层）
        for t in ("Qwen 官方白名单申请开放", "智谱招募 GLM-5 体验官",
                  "某大模型众测送 Token", "智谱空投 1000 万 Token",
                  "百度智能云开学季赠金", "兑换码序列号发放",
                  "免费额度先到先得", "限量礼包领取",
                  "Claude insider program open", "xAI airdrop free credits",
                  "freebie: Gemini gift code", "starter pack for students"):
            self.assertTrue(digest._WELFARE_HINT_RE.search(t), t)


class TestJudgeDeadlineSynthesis(unittest.TestCase):
    """ADR 0013：判定器 deadline 合成 welfare_expiry（富化缺失时的唯一截止
    来源）。回归背景：#679 智谱体验卡 2026-09-09 截止，因 welfare_expiry 空，
    至 09-30 仍以 ⏳ 活在总榜；搜索层新条目几乎全部无富化，四要素里的截止
    从不参与三态标注与排序。"""

    TODAY = "2026-09-30"

    @staticmethod
    def _topic(judge: dict | None) -> dict:
        t = _mk_topic(1, title="限时羊毛", created="2026-09-30T00:00:00.000000Z")
        t["title"] = "限时羊毛送 3000 万 Tokens"
        t["summary"] = "限量领取"
        t["_judge"] = judge
        t["_signal_only"] = False
        return t

    def _pool(self, judge):
        urls = {1: "https://example.com/claim"}
        pool, _ = digest.ledger_pool([self._topic(judge)], urls, self.TODAY)
        return pool

    def test_past_deadline_sinks(self):
        pool = self._pool({"admit": 1, "confidence": 0.9, "reason": "羊毛",
                           "what": "代金券", "how": "官网领取", "amount": "¥300",
                           "deadline": "2026-09-09"})
        self.assertEqual(pool[0]["_mark"], "💀", "过期判定截止应直接沉底")

    def test_future_deadline_kept_and_filled(self):
        pool = self._pool({"admit": 1, "confidence": 0.9, "reason": "羊毛",
                           "what": "代金券", "how": "官网领取", "amount": "¥300",
                           "deadline": "2026-10-07"})
        self.assertEqual(pool[0]["_mark"], "⏳")
        self.assertEqual(pool[0]["welfare_expiry"], "2026-10-07")

    def test_hallucinated_date_never_applied(self):
        pool = self._pool({"admit": 1, "confidence": 0.9, "reason": "羊毛",
                           "what": "代金券", "how": "官网领取", "amount": "¥300",
                           "deadline": "9月30日"})
        self.assertIsNone(pool[0].get("welfare_expiry"), "非 ISO 形制的 LLM 产出不得合成")

    def test_year_hallucination_corrected(self):
        """2026-09-30 实证：判定器把「10月7日」抽成 2025-10-07，直接合成
        会把真羊毛误杀成 💀（Claude $100/$250 赠金翻车样本）。"""
        pool = self._pool({"admit": 1, "confidence": 0.9, "reason": "羊毛",
                           "what": "赠金", "how": "站内领取", "amount": "$100",
                           "deadline": "2025-10-07"})
        self.assertEqual(pool[0].get("welfare_expiry"), "2026-10-07",
                         "去年同月日应纠偏为今年")
        self.assertEqual(pool[0]["_mark"], "⏳")

    def test_far_past_hallucination_ignored(self):
        pool = self._pool({"admit": 1, "confidence": 0.9, "reason": "羊毛",
                           "what": "赠金", "how": "站内领取", "amount": "$100",
                           "deadline": "2024-03-01"})
        self.assertIsNone(pool[0].get("welfare_expiry"),
                          "远 past = 幻觉日期，宁可不合成也不误杀")
        self.assertEqual(pool[0]["_mark"], "⏳")

    def test_field_expiry_not_overwritten(self):
        pool = self._pool({"admit": 1, "confidence": 0.9, "reason": "羊毛",
                           "what": "代金券", "how": "官网领取", "amount": "¥300",
                           "deadline": "2026-10-07"})
        pool[0]["welfare_expiry"] = "2026-11-01"
        pool2, _ = digest.ledger_pool([pool[0]], {1: "https://example.com/claim"},
                                      self.TODAY)
        self.assertEqual(pool2[0]["welfare_expiry"], "2026-11-01", "富化真值不被判定覆盖")


class TestMergeOfferDups(unittest.TestCase):
    """ADR 0013 同优惠合并：厂商族+金额双一致 = 多源复读，只占一坑。
    回归背景：2026-09-30 日报 Claude $100/$250 赠金以 #2084/#2075 两条
    面目同列前排；豆包两项不同额度优惠则不该被误并。"""

    @staticmethod
    def _t(i, title, created="2026-09-30T01:00:00.000000Z"):
        t = _mk_topic(i, title="w", created=created)
        t["title"] = title
        t["summary"] = ""
        return t

    def test_same_offer_merged(self):
        items = [self._t(1, "Anthropic限时赠金：Claude Pro领$100、Max领$250云端编程积分"),
                 self._t(2, "Claude Code 老用户白送 $100/$250 云端额度：10-8 前领取")]
        kept, removed = digest.merge_offer_dups(items)
        self.assertEqual(len(kept), 1)
        self.assertEqual(len(removed), 1)
        self.assertEqual(kept[0]["_merged_n"], 2)
        self.assertEqual(removed[0]["_merged_into"], 1)

    def test_different_vendors_same_amount_not_merged(self):
        items = [self._t(1, "Claude Pro领$100 云端编程积分"),
                 self._t(2, "Azure学生订阅 $100 额度12个月")]
        kept, removed = digest.merge_offer_dups(items)
        self.assertEqual(len(kept), 2)
        self.assertEqual(removed, [])

    def test_same_vendor_different_amount_not_merged(self):
        items = [self._t(1, "Claude Pro领$100 云端编程积分"),
                 self._t(2, "Claude 每周免费额度重置功能开放至 10-22")]
        kept, _ = digest.merge_offer_dups(items)
        self.assertEqual(len(kept), 2)

    def test_no_key_items_untouched(self):
        items = [self._t(1, "某开源项目发布新版本"), self._t(2, "另一条讨论帖")]
        kept, removed = digest.merge_offer_dups(items)
        self.assertEqual(len(kept), 2)
        self.assertEqual(removed, [])


class TestHowtoSameSource(unittest.TestCase):
    """ADR 0014 FR-004：准入口径与渲染口径同源（量的就是显示的）。
    事故史：渲染 `_display_howto` 已吃 judge.how（ADR 0010 四要素反哺），
    准入 `_howto_is_real` 却只读 welfare_howto——实测同库可执行率
    38%→55% 的系统性低估。"""

    @staticmethod
    def _t(howto=None, judge_how=None):
        t = _mk_topic(1, title="限时羊毛", created="2026-09-30T00:00:00.000000Z")
        t["title"] = "限时羊毛送 3000 万 Tokens"
        t["summary"] = ""
        t["welfare_howto"] = howto
        t["platform_command"] = None
        t["reference_url"] = "https://a.example.cn/act/1"
        t["_judge"] = {"admit": 1, "how": judge_how}
        return t

    def test_judge_how_counts_as_real(self):
        t = self._t(howto=None, judge_how="Devpost报名后到YouCam控制台输入兑换码")
        self.assertTrue(digest._howto_is_real(t), "judge.how 实质路径应计入准入")

    def test_judge_how_preferred_over_field(self):
        # 双源并存时以渲染口径（judge.how 优先）为准——断言取的就是显示串
        t = self._t(howto="打开活动页点领取", judge_how="打开活动页点领取第二版")
        self.assertEqual(digest._display_howto(t), "打开活动页点领取第二版")
        self.assertTrue(digest._howto_is_real(t))

    def test_bare_url_judge_how_not_flowed(self):
        t = self._t(howto=None, judge_how="领取链接: https://x.example.cn")
        self.assertFalse(digest._howto_is_real(t), "换源不放水：裸链接照样判非")

    def test_template_judge_how_not_flowed(self):
        t = self._t(howto=None, judge_how="本帖使用社区公益推广，我申明并遵循社区要求")
        self.assertFalse(digest._howto_is_real(t), "模板句照样判非（既有 _HOWTO_TEMPLATE_RE 覆盖）")

    def test_no_source_at_all_rejected(self):
        t = self._t(howto=None, judge_how=None)
        self.assertFalse(digest._howto_is_real(t))


if __name__ == "__main__":
    unittest.main()
