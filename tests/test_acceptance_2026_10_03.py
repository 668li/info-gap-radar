"""
tests/test_acceptance_2026_10_03.py — 日报验收标准（2026-10-03）三条落地回归

对应 docs/日报验收标准_2026-10-03.md：
  §1.1 估值带算式 + 人话结论    → TestFmtEstCell / TestVerdictTiers
  §1.2 锚唯一落点、代码不抄数值  → TestAnchorSingleSource
  §1.3 顶部固定「更正声明」      → TestCorrectionNoteBlock
  §1.4 「—」区分两种缺失         → TestFmtEstCell.test_no_anchor
  §5   #1371 估值口径（¥125→¥4）→ TestValueEst1371
  §2.1 正文只收可领取            → TestDailyClaimableSplit
  §2.2 附录/全量流默认折叠       → TestCollapsedSections
  §5   doctor 判定器熔断告警     → TestDoctorJudgeGate（见 test_constitution_gates 口径）

零依赖：仅标准库 unittest；DB 用临时库，绝不碰 radar_live.db。
"""
from __future__ import annotations

import json
import os
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))
# tests/ 也要在 path 上：_llm_guard 是同目录辅助模块，
# 只有 `discover -s tests` 才会自动把它加进来，显式跑 tests.X 时不会
sys.path.insert(0, str(ROOT / "tests"))

from db import init_db, get_connection, PROFILE_DEFAULT  # noqa: E402
import _llm_guard  # noqa: E402
import db  # noqa: E402
import digest  # noqa: E402
import value_est  # noqa: E402
import act_inbox  # noqa: E402

ANCHOR_PATH = ROOT / "references" / "value_anchor.json"


def _t(**kw) -> dict:
    """榜单条目最小 dict（渲染字段齐备，同 test_ledger_admission 口径）。"""
    t = {"id": 1, "legacy_id": None, "title": "云平台免费领 Token 算力",
         "title_zh": None, "_tier": "A", "_mark": "⏳", "_is_new": False,
         "_admitted": False, "_claimable": False,
         "est_value_cny": None, "welfare_expiry": None,
         "welfare_howto": None, "platform_command": None,
         "ai_vendor_welfare_type": "免费额度", "welfare_status": None,
         "origin_domain": None, "reference_url": None,
         "last_verified_at": None, "created_at": "2026-10-04T00:00:00.000000Z"}
    t.update(kw)
    return t


class TestFmtEstCell(unittest.TestCase):
    """§1.1/§1.4：价值列唯一渲染入口的四条路径。"""

    def test_token_path_has_formula_and_verdict(self):
        t = _t(title="DeepSeek 送 500 万免费 Token（无需绑卡）", est_value_cny=0.5)
        cell = digest._fmt_est_cell(t)
        self.assertEqual(cell, "估¥0.5（500万 token × ¥0.1/百万）· 顺手领，别指望值钱")

    def test_token_price_read_from_anchor_file(self):
        """算式里的 ¥ 单价必须等于锚文件现价（宪法 §〇.3：不许代码里抄数值）。"""
        price = json.loads(ANCHOR_PATH.read_text(encoding="utf-8"))["price_per_1m_cny"]
        t = _t(title="微信AI小程序成长计划：1亿Token腾讯混元额度", est_value_cny=10.0)
        self.assertIn(f"× ¥{price:g}/百万", digest._fmt_est_cell(t))
        self.assertIn("1亿 token", digest._fmt_est_cell(t))

    def test_cash_path_no_token_dimension(self):
        t = _t(title="新用户送 500 元代金券", est_value_cny=500.0)
        cell = digest._fmt_est_cell(t)
        self.assertEqual(cell, "估¥500（面值，非 token 折算）· 这个是真金白银")

    def test_judge_amount_fallback(self):
        t = _t(est_value_cny=None,
               _judge={"admit": 1, "how": None, "amount": "6000万Tokens",
                       "deadline": None, "what": None})
        self.assertEqual(digest._fmt_est_cell(t),
                         "6000万Tokens（原文量化权益，非 ¥ 折算）")

    def test_no_anchor_placeholder(self):
        """§1.4：est 与 amount 同时为空 → 恰为「—（无锚可算）」，不得是裸「—」。"""
        t = _t(est_value_cny=None, _judge={"admit": 0, "amount": None})
        self.assertEqual(digest._fmt_est_cell(t), "—（无锚可算）")
        self.assertEqual(digest._fmt_est_cell(_t(est_value_cny=None)), "—（无锚可算）")
        self.assertNotEqual(digest._fmt_est_cell(_t(est_value_cny=None)), "—")

    def test_garbage_est_falls_to_placeholder(self):
        t = _t(est_value_cny="abc")
        self.assertEqual(digest._fmt_est_cell(t), "—（无锚可算）")

    def test_old_fmt_est_contract_kept(self):
        """既有 9 条 _fmt_est 断言的口径不得被新入口改坏。"""
        self.assertEqual(digest._fmt_est(0.1), "估¥0.1")
        self.assertEqual(digest._fmt_est(2.0), "估¥2")
        self.assertEqual(digest._fmt_est(10.5), "估¥10.5")
        self.assertEqual(digest._fmt_est(150.0), "估¥150")
        self.assertEqual(digest._fmt_est(None), "—")


class TestVerdictTiers(unittest.TestCase):
    """分档口径（fix_spec 改动 2a + 验收 §1.1）：取第一个 ev < 阈值档。

    即阈值档自带该档**以下**的语义：¥0.5 < ¥1 → 顺手领；¥9.9 < ¥10 → 小额；
    ¥99.9 < ¥100 → 值一顿饭；再往上 → 真金白银。阈值表本身是审计建议值、
    用户未拍板（日报验收标准 Q3），改 VERDICT_TIERS 即可全榜换口径。
    """

    def test_tiers_take_first_below_threshold(self):
        self.assertEqual(digest._verdict_for(0.5), "顺手领，别指望值钱")
        self.assertEqual(digest._verdict_for(9.9), "小额，值个奶茶")
        self.assertEqual(digest._verdict_for(99.9), "值一顿饭")
        self.assertEqual(digest._verdict_for(100.0), "这个是真金白银")
        self.assertEqual(digest._verdict_for(99999.0), "这个是真金白银")


class TestAnchorSingleSource(unittest.TestCase):
    """§1.2：更正声明里的旧锚价/倍数必须来自锚文件 basis，代码不写副本。"""

    def setUp(self):
        self.anchor = json.loads(ANCHOR_PATH.read_text(encoding="utf-8"))

    def test_old_price_and_multiple_come_from_basis(self):
        note = value_est.anchor_correction_note()
        basis = self.anchor["basis"]
        self.assertIn(f"¥{self.anchor['price_per_1m_cny']:g}/百万", note)
        # 旧锚价与倍数逐字来自 basis（不硬编码）；声明必须完整呈现两个数
        #（2026-10-03 核验：原断言对「高估 20 倍」只校验了单个「倍」字，近乎空转）
        self.assertIn("旧锚 ¥2/百万", basis, "锚文件 basis 应含旧锚价原文")
        self.assertIn("高估 20 倍", basis, "锚文件 basis 应含作废倍数原文")
        self.assertIn("¥2/百万", note, "更正声明应呈现旧锚价")
        self.assertIn("高估约 20 倍", note, "更正声明应呈现作废倍数")

    def test_fallback_when_basis_unparsable(self):
        orig = value_est._ANCHOR_PATH
        try:
            value_est._ANCHOR_PATH = Path(tempfile.gettempdir()) / "no_such_anchor.json"
            note = value_est.anchor_correction_note()
        finally:
            value_est._ANCHOR_PATH = orig
        self.assertIn("references/value_anchor.json", note)
        self.assertFalse(note.startswith("⚠️ 更正声明"), "读不到锚文件必须降级，不得抛错")

    def test_no_stale_price_fallback_when_anchor_missing(self):
        """§1.2：锚读取失败必须「无锚可算」，不得回退已作废旧锚（2026-10-03 核验）。"""
        orig = value_est._ANCHOR_PATH
        try:
            value_est._ANCHOR_PATH = Path(tempfile.gettempdir()) / "no_such_anchor.json"
            value_est._load_anchor()
            self.assertIsNone(value_est.anchor_info()[0], "锚缺失时价格必须是 None，不得回退旧锚")
            self.assertIsNone(value_est.estimate_value_cny("送 500万 tokens 免费额度"))
            self.assertIsNone(value_est.token_breakdown("送 500万 tokens"))
        finally:
            value_est._ANCHOR_PATH = orig
            value_est._load_anchor()


class TestCorrectionNoteBlock(unittest.TestCase):
    """§1.3：日报与总榜顶部固定更正声明，紧跟锚说明行，含四个要素。"""

    def _daily_lines(self):
        return digest._render_daily("2026-10-04", [], [], [], [], [], {},
                                    {"success_count": 1, "total_sources": 1,
                                     "started_at": "2026-10-04T01:00:00"}, 0)

    def test_daily_note_on_fifth_line(self):
        lines = self._daily_lines()
        self.assertTrue(lines[3].startswith("> 💰 估值锚"), lines[3])
        self.assertTrue(lines[4].startswith("> ⚠️ 更正声明："), lines[4])
        for frag in ("20 倍", "500 万 token", "¥0.5", "不回改"):
            self.assertIn(frag, lines[4])

    def test_ledger_note_right_after_anchor_line(self):
        lines = digest._render_ledger("2026-10-04", [], [], [], 0, 0, {}, {}, 0, 0, 0)
        idx = next(i for i, ln in enumerate(lines) if ln.startswith("> 💰 估值锚"))
        self.assertTrue(lines[idx + 1].startswith("> ⚠️ 更正声明："), lines[idx + 1])
        for frag in ("20 倍", "500 万 token", "¥0.5", "不回改"):
            self.assertIn(frag, lines[idx + 1])


class TestValueEst1371(unittest.TestCase):
    """§5 遗留①：#1371 商家口价压过 token 通道（估 ¥125，锚算应为 ¥4）。"""

    TITLE = "WorkBuddy 开学福利，可白嫖 4000 万 Token，接近 125 元"

    def test_est_is_token_channel_value(self):
        self.assertEqual(value_est.estimate_value_cny(self.TITLE), 4.0)

    def test_token_breakdown_matches(self):
        self.assertEqual(value_est.token_breakdown(self.TITLE), (4.0, "4000万 token"))

    def test_negative_context_still_vetoes(self):
        """负语境否决同源：拿别人的年收入折算不算羊毛价值。"""
        self.assertIsNone(value_est.estimate_value_cny("他年薪 100 万 token"))


class TestClaimableGate(unittest.TestCase):
    """§2.1：_is_claimable 三态判定。"""

    def test_claimable_requires_real_or_judged(self):
        self.assertTrue(digest._is_claimable(_t(_mark="✅")))
        self.assertTrue(digest._is_claimable(
            _t(_mark="⏳", _judge={"admit": 1}, _admitted=True)))
        self.assertFalse(digest._is_claimable(_t(_mark="💀", _judge={"admit": 1},
                                                 _admitted=True)))
        self.assertFalse(digest._is_claimable(
            _t(_mark="⏳", _judge={"admit": 0}, _admitted=True)))
        self.assertFalse(digest._is_claimable(
            _t(_mark="⏳", _judge={"admit": 1}, _admitted=False)))
        self.assertFalse(digest._is_claimable(_t(_mark="⏳")))


class TestCollapsedSections(unittest.TestCase):
    """§2.2：附录与全量流默认折叠，文案不得再声称附录是「合规条目」。"""

    def test_ledger_appendix_folded(self):
        bad = _t(id=2, _mark="⏳", _claimable=False)
        lines = digest._render_ledger("2026-10-04", [], [], [], 0, 0, {}, {}, 0, 0, 0,
                                      appendix=[bad])
        text = "\n".join(lines)
        self.assertIn("## 📎 附录", text)
        self.assertIn("<details>", text)
        self.assertIn("<summary>", text)
        self.assertNotIn("合规条目全量保留可见", text)
        head = next(ln for ln in lines if ln.startswith("## 📎 附录"))
        self.assertIn("默认折叠", head)

    def test_ledger_stream_folded(self):
        lines = digest._render_ledger("2026-10-04", [], [], [], 0, 0, {}, {}, 0, 0, 0,
                                      stream=[{"id": 9, "title": "被拦条目",
                                               "label": "闸门拒：闲聊"}])
        i = next(i for i, ln in enumerate(lines) if ln.startswith("## 🌊"))
        seg = lines[i:i + 8]
        self.assertIn("<details>", seg)
        self.assertIn("<summary>", "\n".join(seg))
        self.assertLess(seg.index("<details>"), next(
            k for k, ln in enumerate(seg) if ln.startswith("- #9")))

    def test_daily_stream_folded(self):
        lines = digest._render_daily(
            "2026-10-04", [], [], [], [], [{"id": 9, "title": "被拦条目",
                                            "label": "闸门拒：闲聊"}], {}, {}, 3)
        i = next(i for i, ln in enumerate(lines) if ln.startswith("## 🌊"))
        seg = lines[i:i + 8]
        self.assertIn("<details>", seg)
        self.assertLess(seg.index("<details>"), next(
            k for k, ln in enumerate(seg) if ln.startswith("- #9")))

    def test_daily_appendix_folded(self):
        lines = digest._render_daily("2026-10-04", [], [], [], [], [], {}, {}, 0,
                                     appendix=[_t(id=3, _mark="⏳")])
        i = next(i for i, ln in enumerate(lines) if ln.startswith("## 📎 附录"))
        seg = lines[i:i + 8]
        self.assertIn("默认折叠", lines[i])
        self.assertIn("<details>", seg)
        self.assertLess(seg.index("<details>"), next(
            k for k, ln in enumerate(seg) if ln.startswith("| ⏳")))


class TestDailyClaimableSplit(unittest.TestCase):
    """§2.1 端到端：苹果资讯/V2EX 闲聊不进正文，可领羊毛进正文。"""

    DATE = "2026-10-04"
    TS = "2026-10-04T02:00:00.000Z"

    def setUp(self):
        self.tmpdir = tempfile.mkdtemp(prefix="acceptance_daily_")
        self.path = os.path.join(self.tmpdir, "acc.db")
        init_db(self.path)
        self.conn = get_connection(self.path)
        self._orig_defaults = db.get_connection.__defaults__
        db.get_connection.__defaults__ = (self.path,)
        self._saved_llm_keys = _llm_guard.pop_all_provider_keys()
        self._orig_report_dir = digest.REPORT_DIR
        digest.REPORT_DIR = Path(tempfile.mkdtemp(prefix="acceptance_report_"))
        self._orig_inbox_dir = act_inbox.INBOX_DIR
        act_inbox.INBOX_DIR = Path(tempfile.mkdtemp(prefix="acceptance_inbox_"))

    def tearDown(self):
        db.get_connection.__defaults__ = self._orig_defaults
        self.conn.close()
        digest.REPORT_DIR = self._orig_report_dir
        act_inbox.INBOX_DIR = self._orig_inbox_dir
        _llm_guard.restore_provider_keys(self._saved_llm_keys)

    def _mk(self, title, status=None):
        cur = self.conn.execute(
            "INSERT INTO t_topic (profile_id, title, summary, circle_code, status,"
            " discovery_channel, applicable_profiles, ai_vendor_welfare_type,"
            " welfare_howto, welfare_status, reference_url, created_at)"
            " VALUES (?, ?, '活动页说明', 'default', 'ACTIVE', 'user_reported',"
            " '[\"default\"]', '免费额度', '打开活动页→点领取', ?,"
            " 'https://act.example.cn/1', ?)",
            (PROFILE_DEFAULT, title, status, self.TS))
        return cur.lastrowid

    def test_three_kinds_split(self):
        """正文只收可领；闲聊与资讯进折叠附录；被拦的苹果新闻进「今日全量流」。

        注意苹果新闻的落点：口径闸 _BIG_SPEND_RE（iPhone/购机类，需先消费）
        在池之前就把它拦了，所以它不进附录而进「🌊 今日全量流」——信息不失踪，
        但绝不与真羊毛同权上正文（出榜审计 F6 记录它还有 report.py 这条旁路）。
        """
        claimable = self._mk("云平台送 6000 万免费 Token（活动页可领）", "可领")
        chat = self._mk("20X 到期退订转 plus，赠送的 62500 可以继续用吧", None)
        news = self._mk("Anthropic 发布 Claude 新能力 开发者可免费调用", None)
        apple = self._mk("苹果折叠 iPhone Duo 正式亮相 发布会看点回顾", None)
        self.conn.commit()
        out = digest.generate_daily(date_str=self.DATE)
        text = Path(out).read_text(encoding="utf-8")
        body = text.split("## 📎 附录")[0]
        appendix = text.split("## 📎 附录")[1] if "## 📎 附录" in text else ""
        self.assertIn(f"#{claimable}", body)
        for tid in (chat, news, apple):
            self.assertNotIn(f"#{tid}", body, f"非可领取条目不得进正文: #{tid}")
        self.assertIn(f"#{chat}", appendix)
        self.assertIn(f"#{news}", appendix)
        # 被拦的苹果新闻：不在正文、不在附录，但信息不失踪
        self.assertIn(f"#{apple}", text)
        self.assertIn(f"#{apple}", text.split("## 🌊")[-1])

    def test_appendix_and_stream_folded_by_default(self):
        self._mk("云平台送 6000 万免费 Token（活动页可领）", "可领")
        self._mk("20X 到期退订转 plus，赠送的 62500 可以继续用吧", None)
        self.conn.commit()
        text = Path(digest.generate_daily(date_str=self.DATE)).read_text(encoding="utf-8")
        self.assertIn("## 📎 附录", text)
        self.assertIn("<details>", text)
        self.assertIn("<summary>▶ 展开查看", text)
        i = next(i for i, ln in enumerate(text.splitlines())
                 if ln.startswith("## 📎 附录"))
        seg = text.splitlines()[i:i + 6]
        self.assertIn("<details>", seg)
        self.assertIn("<summary>", "\n".join(seg))

    def test_top_line_has_correction_note(self):
        """验收命令 3：真实产物的第 4/5 行。"""
        self._mk("云平台送 6000 万免费 Token（活动页可领）", "可领")
        self.conn.commit()
        text = Path(digest.generate_daily(date_str=self.DATE)).read_text(encoding="utf-8")
        lines = text.splitlines()
        self.assertTrue(lines[3].startswith("> 💰 估值锚"), lines[3])
        self.assertTrue(lines[4].startswith("> ⚠️ 更正声明："), lines[4])
        for frag in ("20 倍", "500 万 token", "¥0.5", "不回改"):
            self.assertIn(frag, lines[4])

    def test_value_cell_has_formula_in_report(self):
        """验收 1：真实产物价值列出现算式与人话结论。"""
        self._mk("云平台送 6000 万免费 Token（活动页可领）", "可领")
        self.conn.commit()
        text = Path(digest.generate_daily(date_str=self.DATE)).read_text(encoding="utf-8")
        self.assertIn("6000万 token × ¥0.1/百万", text)
        self.assertIn("小额，值个奶茶", text)


class TestDoctorJudgeGate(unittest.TestCase):
    """§2.3：判定器停摆必须被 doctor 看见（不再静默）。"""

    def _checks(self, hours: float):
        import doctor
        from unittest import mock
        tmpdir = tempfile.mkdtemp(prefix="acceptance_doctor_")
        path = os.path.join(tmpdir, "doctor.db")
        init_db(path)
        conn = get_connection(path)
        try:
            conn.execute(
                "INSERT INTO t_topic (profile_id, title, circle_code, status,"
                " applicable_profiles, created_at)"
                " VALUES (?, '夹具话题', 'default', 'ACTIVE', '[\"default\"]',"
                " '2026-10-03T00:00:00Z')", (PROFILE_DEFAULT,))
            tid = conn.execute("SELECT last_insert_rowid()").fetchone()[0]
            conn.execute(
                "INSERT INTO t_wool_judge (topic_id, admit, model, judged_at)"
                " VALUES (?, 1, 'test', '2026-10-03T00:00:00Z')", (tid,))
            conn.commit()
            with mock.patch.object(doctor, "_hours_since", return_value=hours):
                checks = doctor.run_checks(conn)
        finally:
            conn.close()
        return {c["name"]: c for c in checks}

    def test_crit_when_judge_stale(self):
        import doctor
        got = self._checks(72.0)
        self.assertIn("L1判定器", got)
        self.assertEqual(got["L1判定器"]["level"], doctor.CRIT)
        self.assertIn("判定器", got["L1判定器"]["msg"])

    def test_fresh_judge_is_ok(self):
        import doctor
        got = self._checks(1.0)
        self.assertEqual(got["L1判定器"]["level"], doctor.OK)


if __name__ == "__main__":
    unittest.main()