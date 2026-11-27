"""
tests/test_domain_killlist.py — 域级 kill-list 闸回归（2026-10-06 日报质量轮 P1-1/P1-2/P1-3/P2-4）

锁六件事：
  ① discovery.in_ad_blacklist 注册域匹配：yxflow 子域同罪、laozhang.ai 补录生效
  ② digest._gate_reject 第零闸：origin_domain/reference_url 命中 kill-list 拒之门外，
    频道标签（origin_domain='ai_search'）与正常官方域不误伤
  ③ source_scout 双口堵漏：extract_domains 子域绕过（id=1500 事故同款）在提取层被
    注册域匹配拦下；upsert_candidate 写入层兜底
  ④ nav_directory.ingest_entries 与全仓 kill-list 一张表：domain_skipped 可审计
  ⑤ digest L1 停摆收紧（_enforce_l1_down）+ 判定吞吐优先级（wool_judge._judge_priority/
    _prioritize：厂商∩福利词头先行）
    ⑥ digest._vendor_direct_evidence 双域同族校验：reference=官方域直证加分，
    「origin 填官方域 + reference 指 v2ex」搬运形态不加分（本轮诊断验收用例③），
    排序键前移一档
  ⑦ 条目第零闸与信源准入分表（2026-10-06 体验式审查纠偏）：巨头域只否决信源准入，
    条目闸只认 MIRROR_DOMAINS 真镜像——官方公告挂巨头域不得误杀

零网络零 LLM：纯函数为主；DB 用 tempfile 文件库（:memory: 死胎，同 test_gate_eval 惯例）。
"""
from __future__ import annotations

import os
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))

import db  # noqa: E402
from db import init_db, get_connection  # noqa: E402
import digest  # noqa: E402
import discovery  # noqa: E402
import nav_directory  # noqa: E402
import source_scout  # noqa: E402
import wool_judge  # noqa: E402


def _t(**kw) -> dict:
    """digest 闸门/排序用最小话题 dict（同 test_wool_judge 惯例）。"""
    t = {"id": 1, "title": "云平台免费领 Token 算力", "title_zh": None,
         "_tier": "A", "_mark": "⏳", "_is_new": False, "_admitted": False,
         "est_value_cny": None, "welfare_expiry": None,
         "welfare_howto": None, "platform_command": None,
         "ai_vendor_welfare_type": "免费额度", "welfare_status": None,
         "origin_domain": None, "reference_url": None,
         "last_verified_at": None, "created_at": "2026-10-06T00:00:00.000000Z"}
    t.update(kw)
    return t


class TestBlacklistRegistrableMatch(unittest.TestCase):
    """① 注册域匹配（子域同罪）+ laozhang.ai 补录。"""

    def test_yxflow_subdomains(self):
        self.assertTrue(discovery.in_ad_blacklist("chatgpt.yxflow.xyz"))
        self.assertTrue(discovery.in_ad_blacklist("yxflow.xyz"))
        self.assertTrue(discovery.in_ad_blacklist(
            "https://chatgpt.yxflow.xyz/pastel#/register?i=f4eVv"))

    def test_laozhang_new_entry(self):
        self.assertTrue(discovery.in_ad_blacklist("blog.laozhang.ai"))
        self.assertTrue(discovery.in_ad_blacklist("laozhang.ai"))
        self.assertTrue(discovery.in_ad_blacklist(
            "https://blog.laozhang.ai/en/posts/openai-api-auto-recharge-failed"))

    def test_normal_domains_pass(self):
        self.assertFalse(discovery.in_ad_blacklist("example.com"))
        self.assertFalse(discovery.in_ad_blacklist("www.anthropic.com"))
        self.assertFalse(discovery.in_ad_blacklist(""))


class TestDigestDomainGate(unittest.TestCase):
    """② _gate_reject 第零闸（域级 kill-list）。"""

    def test_yxflow_mirror_rejected(self):
        # 真库错例 t_raw_item 137332 同款：镜像站+邀请码
        r = digest._gate_reject(_t(title="GPT/Grok/Cloude国内镜像站",
                                   origin_domain="chatgpt.yxflow.xyz"))
        self.assertIn("kill-list", r)

    def test_laozhang_by_reference_url(self):
        r = digest._gate_reject(_t(
            title="OpenAI API 免费层说明",
            reference_url="https://blog.laozhang.ai/zh/posts/openai-api-free-tier"))
        self.assertIn("kill-list", r)

    def test_channel_tag_not_domain(self):
        # origin_domain='ai_search' 是频道标签不是域——不得误伤（真库 2072 等批量形态）
        self.assertIsNone(digest._gate_reject(
            _t(origin_domain="ai_search",
               reference_url="https://qingyuntop.ai/article/doubao-free-30-day")))

    def test_official_domain_passes(self):
        self.assertIsNone(digest._gate_reject(_t(
            origin_domain=None, reference_url="https://www.anthropic.com/news")))


class TestEntryGateGiantDomainExemption(unittest.TestCase):
    """⑦ 2026-10-06 体验式审查纠偏回归：条目第零闸不得用信源准入全表。

    真库 2074/2091/1413/1420 实锤：官方公告挂在巨头域上是正当出处，
    初版第零闸用 in_ad_blacklist 全表把它们当返佣镜像误杀。
    """

    def test_official_announcements_on_giant_domains_pass(self):
        for url in ("https://news.qq.com/rain/a/20260901A04P4M00",      # 2074 腾讯官方新闻稿
                    "https://serpapi.github.io/serpapi-india-hackathon",  # 2091 官方黑客松页
                    "https://zhuanlan.zhihu.com/p/2044198690726860697",   # 1413 魔搭活动专栏
                    "https://www.cloudflare.com/startups/"):              # 1420 官方活动页
            self.assertIsNone(digest._gate_reject(
                _t(origin_domain="ai_search", reference_url=url)), url)

    def test_entry_gate_still_kills_true_mirrors(self):
        for url in ("https://chatgpt.yxflow.xyz/pastel",
                    "https://blog.laozhang.ai/zh/posts/x"):
            r = digest._gate_reject(_t(origin_domain="ai_search", reference_url=url))
            self.assertIn("kill-list", r)

    def test_wrong_link_carriers_not_killed_by_zero_gate(self):
        # 3520.net/xmsumi.com/qingyuntop.ai：内容是真羊毛、链接指错站
        # （真库 2081/2073/2072，各仅 1 条）。处置=错站规则（降权+⏳入口待补链），
        # 不进条目杀名单——杀了会把最值钱的羊毛藏掉。锁定该决策防手滑。
        for url in ("https://www.3520.net/free-cargo/17899.html",
                    "https://www.xmsumi.com/detail/4102",
                    "https://qingyuntop.ai/article/doubao-free-30-day"):
            self.assertIsNone(digest._gate_reject(
                _t(origin_domain="ai_search", reference_url=url)), url)

    def test_source_intake_keeps_giant_veto(self):
        # 分表只改条目闸：信源准入的巨头域否决语义必须原样保留
        self.assertTrue(discovery.in_ad_blacklist("news.qq.com"))
        self.assertTrue(discovery.in_ad_blacklist("serpapi.github.io"))
        self.assertTrue(discovery.in_entry_killed("chatgpt.yxflow.xyz"))
        self.assertFalse(discovery.in_entry_killed("news.qq.com"))
        self.assertFalse(discovery.in_entry_killed(""))


class TestScoutPaths(unittest.TestCase):
    """③ scout 提取层 + 写入层双口堵漏。"""

    def test_extract_domains_filters_subdomain_via_registrable(self):
        # id=1500 事故同款：子域形态绕过精确匹配集——注册域匹配必须拦下
        hits = [{"title": "镜像站", "url": "https://chatgpt.yxflow.xyz/pastel"},
                {"title": "正常站", "url": "https://example-wool.com/free"}]
        out = source_scout.extract_domains(hits, existing_regs=set(), keywords=["免费"])
        self.assertEqual([a["domain"] for a in out], ["example-wool.com"])

    def test_upsert_candidate_hard_reject(self):
        fd, path = tempfile.mkstemp(suffix=".db")
        os.close(fd)
        try:
            init_db(path)
            conn = get_connection(path)
            try:
                ok = source_scout.upsert_candidate(
                    conn, "chatgpt.yxflow.xyz", {"title": "镜像站"}, ["免费"])
                self.assertFalse(ok)
                n = conn.execute(
                    "SELECT COUNT(*) c FROM t_source_candidate WHERE domain"
                    " LIKE '%yxflow%'").fetchone()["c"]
                self.assertEqual(n, 0)
            finally:
                conn.close()
        finally:
            os.unlink(path)


class TestNavDirectorySharedList(unittest.TestCase):
    """④ nav ingest 消费同一张 kill-list（domain_skipped 可审计）。"""

    def test_killlist_domain_lands_in_domain_skipped(self):
        entries = [
            {"name": "镜像站", "detail_url": "https://nav.example.cn/1",
             "offer_url": "https://chatgpt.yxflow.xyz/pastel", "category": "AI 工具"},
            {"name": "正经优惠", "detail_url": "https://nav.example.cn/2",
             "offer_url": "https://example-wool.com/free", "category": "AI 工具"},
        ]
        stats = nav_directory.ingest_entries(
            None, entries, site="nav.example.cn", write=False)
        self.assertEqual(
            [s["domain"] for s in stats["domain_skipped"]],
            ["chatgpt.yxflow.xyz"])
        self.assertEqual(stats["domains_proposed"], 1)
        self.assertIn("example-wool.com", stats["domains"])


class TestL1DownEnforcement(unittest.TestCase):
    """⑤a 判定器全挂日正文收紧：只留 ✅ 实抓确认，其余进附录。"""

    def test_only_verified_mark_stays(self):
        ok = _t(id=1, _mark="✅")
        wait = _t(id=2, _mark="⏳")
        appendix0 = [_t(id=3, _mark="⏳")]
        body, appendix, demoted = digest._enforce_l1_down([ok, wait], appendix0)
        self.assertEqual([t["id"] for t in body], [1])
        self.assertEqual([t["id"] for t in appendix], [2, 3])
        self.assertEqual(demoted, 1)

    def test_empty_body_when_no_verified(self):
        body, appendix, demoted = digest._enforce_l1_down(
            [_t(id=1, _mark="⏳")], [])
        self.assertEqual(body, [])
        self.assertEqual(demoted, 1)
        self.assertEqual(len(appendix), 1)


class TestJudgeThroughputPriority(unittest.TestCase):
    """⑤b 判定吞吐：厂商∩福利词头先花配额。"""

    def test_priority_key(self):
        self.assertEqual(wool_judge._judge_priority(
            _t(title="OpenAI 送学生 $100 编程积分")), 0)
        self.assertEqual(wool_judge._judge_priority(
            _t(title="豆包免费领 30 天会员")), 0)
        self.assertEqual(wool_judge._judge_priority(
            _t(title="Linux 内核调度器漫谈")), 1)

    def test_prioritize_stable_and_truncated(self):
        cands = [_t(id=1, title="内核调度器漫谈"),
                 _t(id=2, title="Gemini 学生免费用 12 个月"),
                 _t(id=3, title="另一篇技术随笔"),
                 _t(id=4, title="ChatGPT Plus 学生免费 4 个月")]
        out = wool_judge._prioritize(cands, 3)
        self.assertEqual([t["id"] for t in out], [2, 4, 1])  # 厂商∩福利先行，同原序


class TestVendorDirectEvidence(unittest.TestCase):
    """⑥ 双域同族校验：官方直证加分 + 搬运形态不加分 + 排序前移。"""

    def test_reference_on_official_domain(self):
        # 真库 2335/2336 形态：origin 是频道标签，reference 是官方活动页
        self.assertEqual(digest._vendor_direct_evidence(_t(
            origin_domain="ai_search",
            reference_url="https://developers.openai.com/open-source")), 1)
        self.assertEqual(digest._vendor_direct_evidence(_t(
            origin_domain="linux.do",
            reference_url="https://claude.ai/code")), 1)

    def test_transport_site_forging_origin_gets_nothing(self):
        # 诊断验收用例③：origin 填官方域、链接指 v2ex——不加分
        self.assertEqual(digest._vendor_direct_evidence(_t(
            origin_domain="anthropic.com",
            reference_url="https://www.v2ex.com/t/123456")), 0)

    def test_cross_family_contradiction_gets_nothing(self):
        self.assertEqual(digest._vendor_direct_evidence(_t(
            origin_domain="openai.com",
            reference_url="https://claude.ai/code")), 0)

    def test_same_family_both_domains(self):
        self.assertEqual(digest._vendor_direct_evidence(_t(
            origin_domain="anthropic.com",
            reference_url="https://claude.ai/code")), 1)

    def test_unmapped_domains_no_bonus(self):
        self.assertEqual(digest._vendor_direct_evidence(_t(
            origin_domain="linux.do",
            reference_url="https://post.smzdm.com/p/a95g3gq0/")), 0)

    def test_sort_key_moves_direct_evidence_up(self):
        official = _t(id=1, _tier="A", reference_url="https://claude.ai/code")
        plain = _t(id=2, _tier="A", reference_url="https://post.smzdm.com/p/x/")
        self.assertLess(digest._ledger_sort_key(official),
                        digest._ledger_sort_key(plain))


if __name__ == "__main__":
    unittest.main()
