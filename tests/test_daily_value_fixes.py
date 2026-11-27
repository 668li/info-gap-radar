"""tests/test_daily_value_fixes.py — 2026-10-06 日报价值轮五项修复回归。

锁五件事（修复清单 A-E，验收口径逐条对齐）：
  A 错站规则：判定/领取说明提到官方域而 reference_url 落第三方站（真库
    2081/2073/2072 形态）→ 强制 ⏳ + 入口待补链 + 退出置顶/动手席；
    官方域直证条目（2084/2087/2335 形态）不受影响。
  B 快过期固定位：welfare_expiry 在 72h 内且仍存活的条目无条件进日报
    （不受「只报当天」口径限制）；无符合条目时空位诚实说明；缺 expiry 数据不进位。
  C 标题诚实：「今天先看/领这 N 个」按实际条数渲染（1/0/3 三用例）。
  D 判定器拒必须给理由：无理由路径落规则级默认理由（wool_judge 落库 +
    digest 全量流渲染同源回落），「未给出理由」禁止再现。
  E 门槛三字段：限美加 / 需付费前提 / 需公司实体或参赛——真库锚
    2085/2084/1420/1428 命中，误标形态（无需付费/模型名 Max/双轨认证）不命中。

零网络零 LLM（_llm_guard 同款密闭）；DB 用 tempfile 文件库。
"""
from __future__ import annotations

import os
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))
sys.path.insert(0, str(ROOT / "tests"))

from db import init_db, get_connection, PROFILE_DEFAULT  # noqa: E402
import _llm_guard  # noqa: E402
import db  # noqa: E402
import digest  # noqa: E402
import wool_judge  # noqa: E402

DATE = "2026-10-01"


def _t(**kw) -> dict:
    """digest 池闸/排序用最小话题 dict（同 test_domain_killlist 惯例）。"""
    t = {"id": 1, "title": "云平台免费领 Token 算力", "title_zh": None,
         "summary": "云厂商活动页说明：登录控制台领取算力券",
         "_tier": "A", "_mark": "⏳", "_is_new": False, "_admitted": False,
         "est_value_cny": None, "welfare_expiry": None,
         "welfare_howto": "打开活动页→点领取", "platform_command": None,
         "ai_vendor_welfare_type": "免费额度", "welfare_status": None,
         "origin_domain": "ai_search", "reference_url": "https://act.example.cn/1",
         "last_verified_at": None, "created_at": "2026-10-01T00:00:00.000000Z"}
    t.update(kw)
    return t


class TestWrongSite(unittest.TestCase):
    """A 错站规则：真库三错例形态 + 官方直证对照。"""

    def test_zhipu_2081_form(self):
        # 真库 2081：标题/howto 写着 bigmodel.cn，链接落 3520.net 线报站
        t = _t(id=2081, welfare_status="可领", _mark="✅",
               title="智谱双节注册礼：实名注册 bigmodel.cn 直领 3 亿 GLM-5.3-Flash tokens",
               welfare_howto="注册bigmodel.cn并完成实名认证",
               reference_url="https://www.3520.net/free-cargo/17899.html")
        pool, _ = digest.ledger_pool([t], {}, DATE)
        self.assertTrue(t["_wrong_site"])
        self.assertEqual(t["_mark"], "⏳")       # ✅ 被压回 ⏳
        self.assertFalse(digest._seat_worthy(t))  # 退出置顶/动手席

    def test_carrier_domains_2073_2072_form(self):
        # 真库 2073/2072：链接落 xmsumi.com / qingyuntop.ai 载体域
        for url in ("https://www.xmsumi.com/detail/4102",
                    "https://qingyuntop.ai/article/doubao-free-30-day"):
            t = _t(title="豆包开学季免费领会员", reference_url=url)
            digest.ledger_pool([t], {}, DATE)
            self.assertTrue(t["_wrong_site"], url)
            self.assertFalse(digest._seat_worthy(t), url)

    def test_official_reference_not_flagged(self):
        # 官方直证对照（真库 2084/2087/2335/2085/1420/1428）：链接在官方域不判错站
        for url in ("https://claude.ai/code",
                    "https://gemini.google/students/",
                    "https://www.anthropic.com/open-source",
                    "https://developers.openai.com/community/students",
                    "https://www.cloudflare.com/startups/"):
            t = _t(title="Anthropic限时赠金：Claude Pro领$100、Max领$250，10月7日截止领取"
                   if "claude" in url else "厂商官方活动免费领",
                   reference_url=url)
            digest.ledger_pool([t], {}, DATE)
            self.assertFalse(t.get("_wrong_site", False), url)

    def test_cross_family_official_reference_not_wrong_site(self):
        # 链接是官方域（哪怕交叉族）不判错站——出处是官方页就不叫错站
        t = _t(title="智谱活动 bigmodel.cn 实名领 token",
               reference_url="https://claude.ai/code")
        digest.ledger_pool([t], {}, DATE)
        self.assertFalse(t.get("_wrong_site", False))

    def test_missing_reference_not_flagged(self):
        # reference 缺失/非 http 不判错站（出处闸另有强制 ⏳ 处置，不重复定罪）
        t = _t(reference_url=None)
        digest.ledger_pool([t], {}, DATE)
        self.assertFalse(t.get("_wrong_site", False))

    def test_dead_entry_keeps_skull_mark(self):
        # 💀 已失效条目不再改标（不杀条目不删数据，死条保持死相）
        t = _t(welfare_status="已过期", welfare_expiry="2026-09-01",
               title="智谱 bigmodel.cn 活动", welfare_howto="注册bigmodel.cn",
               reference_url="https://www.3520.net/x.html")
        digest.ledger_pool([t], {}, DATE)
        self.assertEqual(t["_mark"], "💀")


class TestExpiringSoonSlot(unittest.TestCase):
    """B 快过期固定位：72h 内截止的旧存货无条件进日报。"""

    def setUp(self):
        self.tmpdir = tempfile.mkdtemp(prefix="value_fixes_db_")
        self.path = os.path.join(self.tmpdir, "t.db")
        init_db(self.path)
        self.conn = get_connection(self.path)
        self._orig_defaults = db.get_connection.__defaults__
        db.get_connection.__defaults__ = (self.path,)
        self._saved_keys = _llm_guard.pop_all_provider_keys()
        self._orig_report_dir = digest.REPORT_DIR
        digest.REPORT_DIR = Path(tempfile.mkdtemp(prefix="value_fixes_report_"))
        import act_inbox
        self._orig_inbox = act_inbox.INBOX_DIR
        act_inbox.INBOX_DIR = Path(tempfile.mkdtemp(prefix="value_fixes_inbox_"))

    def tearDown(self):
        db.get_connection.__defaults__ = self._orig_defaults
        self.conn.close()
        digest.REPORT_DIR = self._orig_report_dir
        import act_inbox
        act_inbox.INBOX_DIR = self._orig_inbox
        _llm_guard.restore_provider_keys(self._saved_keys)

    def _mk_topic(self, title: str, created_at: str,
                  expiry: str | None = None) -> int:
        cur = self.conn.execute(
            "INSERT INTO t_topic (profile_id, title, summary, circle_code, status,"
            " discovery_channel, applicable_profiles, ai_vendor_welfare_type,"
            " welfare_howto, welfare_status, reference_url, welfare_expiry, created_at)"
            " VALUES (?, ?, '云厂商活动页：登录控制台领取', 'default', 'ACTIVE',"
            " 'user_reported', '[\"default\"]', '免费额度', '打开活动页→点领取',"
            " '可领', 'https://act.example.cn/x', ?, ?)",
            (PROFILE_DEFAULT, title, expiry, created_at))
        return cur.lastrowid

    def test_old_inventory_expiring_in_72h_enters_slot(self):
        # 旧存货（非今日窗口）72h 内截止 → 必须进快过期位（修复 B 的核心口径）
        old_id = self._mk_topic("云平台A限时福利 3000 万 Token（10月2日截止）",
                                "2026-09-28T10:00:00.000Z", expiry="2026-10-02")
        self.conn.commit()
        out = digest.generate_daily(date_str=DATE)
        text = Path(out).read_text(encoding="utf-8")
        self.assertIn("快过期", text)
        self.assertIn(f"#{old_id}", text.split("## ⏰")[1].split("## 📎")[0])

    def test_empty_slot_honest_note(self):
        # 无符合条目 → 固定位空置 + 诚实说明（含覆盖率口径）
        self._mk_topic("云平台A限时福利 3000 万 Token（无截止数据）",
                       "2026-09-28T10:00:00.000Z", expiry=None)
        self.conn.commit()
        out = digest.generate_daily(date_str=DATE)
        text = Path(out).read_text(encoding="utf-8")
        self.assertIn("今日无 72h 内截止且仍存活的条目", text)
        self.assertIn("缺失截止数据的条目", text)

    def test_entry_without_expiry_never_in_slot(self):
        # 缺 expiry 数据的条目不进位（deadline 完整率低，不造假）
        self._mk_topic("云平台A限时福利 3000 万 Token（10月2日截止）",
                       "2026-09-28T10:00:00.000Z", expiry="2026-10-02")
        no_exp = self._mk_topic("云平台B限时福利 5000 万 Token",
                                "2026-09-28T11:00:00.000Z", expiry=None)
        self.conn.commit()
        out = digest.generate_daily(date_str=DATE)
        text = Path(out).read_text(encoding="utf-8")
        slot = text.split("## ⏰")[1].split("## 📎")[0]
        self.assertNotIn(f"#{no_exp}", slot)

    def test_expired_outside_72h_not_in_slot(self):
        # 72h 之外（4 天后截止）不进位——窗口口径不被悄悄放宽
        self._mk_topic("云平台A限时福利 3000 万 Token（10月10日截止）",
                       "2026-09-28T10:00:00.000Z", expiry="2026-10-10")
        self.conn.commit()
        out = digest.generate_daily(date_str=DATE)
        text = Path(out).read_text(encoding="utf-8")
        self.assertIn("今日无 72h 内截止且仍存活的条目", text)


class TestTitleHonesty(unittest.TestCase):
    """C 标题诚实：1/0/3 条三用例，标题数=实际数。"""

    def _t(self, n: int) -> dict:
        return _t(id=n, _mark="✅", welfare_status="可领")

    def test_daily_one_item(self):
        lines = digest._render_daily(
            DATE, [self._t(1)], [], [("源A", [self._t(1)])], [self._t(1)],
            [], {}, {}, 1)
        text = "\n".join(lines)
        self.assertIn("今天先看这 1 个", text)
        self.assertNotIn("今天先看这 3 个", text)

    def test_daily_three_items(self):
        ts = [self._t(i) for i in (1, 2, 3)]
        lines = digest._render_daily(
            DATE, ts, [], [("源A", ts)], ts, [], {}, {}, 3)
        self.assertIn("今天先看这 3 个", "\n".join(lines))

    def test_daily_zero_items_honest(self):
        lines = digest._render_daily(
            DATE, [], [], [], [], [], {}, {}, 0)
        text = "\n".join(lines)
        self.assertIn("今天没有新羊毛", text)
        self.assertNotIn("今天先看这", text)

    def test_ledger_top_count_matches(self):
        for n in (0, 1, 3):
            top = [self._t(i) for i in range(1, n + 1)]
            lines = digest._render_ledger(DATE, top, top, [], 0, 0, {}, {})
            self.assertIn(f"今天先领这 {n} 个", "\n".join(lines))


class TestJudgeRejectReason(unittest.TestCase):
    """D 判定器拒必须给理由：无理由路径落默认理由（落库 + 渲染同源）。"""

    def test_judge_one_no_reason_gets_default(self):
        # 模拟 LLM 返回 admit=false 且无 reason 字段 → 落库前补默认理由
        orig = wool_judge._chat_json
        try:
            wool_judge._chat_json = lambda *a, **k: {"admit": False, "confidence": 0.8}
            v = wool_judge.judge_one("标题：某条目")
            self.assertEqual(v["reason"], wool_judge.NO_REASON_FALLBACK)
            self.assertEqual(v["admit"], 0)
        finally:
            wool_judge._chat_json = orig

    def test_stream_label_never_says_wei_gei_li_you(self):
        # 历史落库的 NULL reason 行（修复前已入库的）：渲染回落同一默认理由，
        # 「未给出理由」空话禁止再现
        t = _t(id=2707, _judge={"admit": 0, "confidence": 0.9, "reason": None,
                                "what": None, "how": None, "amount": None,
                                "deadline": None})
        pool, stats = digest.ledger_pool([t], {}, DATE)
        self.assertEqual(len(pool), 0)
        labels = [s["label"] for s in stats["stream"] if s["id"] == 2707]
        self.assertEqual(len(labels), 1)
        self.assertNotIn("未给出理由", labels[0])
        self.assertIn(wool_judge.NO_REASON_FALLBACK[:12], labels[0])


class TestEligibilityTags(unittest.TestCase):
    """E 门槛三字段：真库锚命中 + 误标形态不命中。"""

    def test_real_db_anchors(self):
        # 真库锚（验收 E）：2085 限美加 / 2084 需付费前提 / 1420·1428 需公司实体或参赛
        cases = [
            (["限美加"], "OpenAI送美加大学生$100 Codex编程积分：免费计划即可领、无需绑卡"),
            (["需付费前提"], "Anthropic限时赠金：Claude Pro领$100、Max领$250云端编程积分，10月7日截止领取"),
            (["需公司实体或参赛"], "Cloudflare for Startups：最高 $350,000 额度（1年），Workers AI 报销至 $5"),
            (["需公司实体或参赛"], "阿里云云工开物×挑战杯：参赛大学生每人 300 元/年 免费算力券"),
        ]
        for want, title in cases:
            t = _t(title=title)
            got = digest._eligibility_tags(t)
            for w in want:
                self.assertIn(w, got, title)

    def test_false_positive_shapes_rejected(self):
        # 防误标膨胀（真库实测误伤形态）：无需付费 / 模型名 Max / 双轨认证 / 顺延说明
        for title, summary in (
                ("Notion AI 免费试用", "官方帮助页确认所有 Free/Plus 工作区成员无需付费即可试用 Notion AI"),
                ("Qoder周年×Qwen3.8-Max：送800-2000次免费调用", "新注册用户/现有付费用户领800次免费调用"),
                ("豆包向全量用户免费送 30 天标准套餐权益", "已付费用户权益自动顺延"),
                ("科大讯飞星火免费额度", "个人认证20万Token/企业认证100万Token免费"),
                ("美国政府发布 AI 政策报告", "")):  # 裸「美国」不限美加
            t = _t(title=title, summary=summary)
            self.assertEqual(digest._eligibility_tags(t), [], title)

    def test_footnote_renders_in_row(self):
        # 尾注真实落到榜行（A 入口待补链 + E 门槛并排）
        t = _t(id=2085, _mark="⏳", welfare_status="可领",
               title="OpenAI送美加大学生$100 Codex编程积分",
               reference_url="https://developers.openai.com/community/students")
        digest.ledger_pool([t], {}, DATE)
        self.assertIn("限美加", digest._entry_footnotes(t))
        self.assertFalse(t.get("_wrong_site", False))  # 官方域不判错站


if __name__ == "__main__":
    unittest.main()
