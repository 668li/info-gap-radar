#!/usr/bin/env python3
"""
tests/test_guards.py — L2 护栏插件层回归测试（Karpathy Verifiability）

锁定 guards.py 的硬剔除 / 福利闸门 / 已知命中 行为：
- _hard_drop：课程直接沉底；娱乐游戏沉底；游戏板块/股/行业等投资信号放行。
- _welfare_eligible：cat36 与开发者白名单源直接放行；课程/消费无关域拒绝；
  须命中用户相关域才进福利区。
- run_guards：ItemCtx 装配 + 短路语义（drop 后不再跑后续护栏）。
- _known_hits：去重保序。

零依赖：仅标准库 unittest。
"""
from __future__ import annotations

import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))

import guards  # noqa: E402


class TestHardDrop(unittest.TestCase):
    def test_course_direct_drop(self):
        for t in ("免费 Python 课程 udemy 限免", "网课微课补习", "bootcamp 培训 masterclass"):
            self.assertTrue(guards._hard_drop(t), f"应沉底: {t!r}")

    def test_game_entertain_drop(self):
        for t in ("游戏设计小游戏开发教程", "手游折扣 game 攻略", "做游戏 玩游戏 gaming"):
            self.assertTrue(guards._hard_drop(t), f"应沉底: {t!r}")

    def test_epic_free_game_drop(self):
        # 2026-09-27 第五轮 TDD（#1761 事故）：Epic「喜加N」免费领取漏过游戏闸
        # ——「游戏免费领取」不匹配任何既有复合词。补「喜加/游戏免费/免费游戏」。
        for t in ("Epic 喜加二：《Astrea》《钢铁指挥官》游戏免费领取",
                  "Steam 游戏免费领取 限时",
                  "喜加一：某 3A 大作免费领"):
            self.assertTrue(guards._hard_drop(t), f"应沉底: {t!r}")

    def test_game_sector_kept(self):
        for t in ("游戏板块游戏股今日大涨", "手游行业游戏ETF 异动", "游戏出海 游戏产业"):
            self.assertFalse(guards._hard_drop(t), f"投资信号应放行: {t!r}")

    def test_normal_kept(self):
        self.assertFalse(guards._hard_drop("OpenAI 发布开源模型"))
        self.assertFalse(guards._hard_drop(None))


class TestWelfareEligible(unittest.TestCase):
    def test_cat36_passthrough(self):
        self.assertTrue(guards._welfare_eligible("Linux.do 社区", "某帖子", 36))

    def test_dev_whitelist_passthrough(self):
        self.assertTrue(guards._welfare_eligible("免费服务列表", "Add X 免费 API", None))
        self.assertTrue(guards._welfare_eligible("免费API", "New 免费额度服务", None))

    def test_course_noise_rejected(self):
        # 非白名单源 + 提 course/课程 → 拒
        self.assertFalse(guards._welfare_eligible("TG·免费X", "免费 Python 课程 udemy", None))

    def test_offtopic_rejected(self):
        # 含 vpn/英语 等无关域 → 拒（即使提 AI）
        self.assertFalse(guards._welfare_eligible("TG·免费X", "免费 AI vpn 工具", None))

    def test_relevant_passes(self):
        # 命中相关域（AI/编程/自托管…）→ 进福利区
        self.assertTrue(guards._welfare_eligible("TG·免费X", "免费 自托管 docker 面板", None))
        self.assertTrue(guards._welfare_eligible("TG·免费X", "Add 免费 AI 模型 API", None))

    def test_irrelevant_rejected(self):
        # 既不白名单也不相关域 → 拒
        self.assertFalse(guards._welfare_eligible("TG·免费X", "免费 宠物零食 限时领", None))


class TestWelfareTypeCandidate(unittest.TestCase):
    """2026-09-06 用户怒点回归锁定：单字「送」曾把娱乐热搜/灰色新闻误标成福利，
    经 persona L2 先验加权后爬上 digest「该动手」席位第 1。此闸门必须守住。"""

    def test_accident_titles_rejected(self):
        # 当日事故三连：单字"送"触发误标 → 必须全部拒绝
        for t in ("沙溢胡可送两儿子去英国读书", "无需送检500元买到检测报告",
                  "鹿晗给汪苏泷送花篮了"):
            self.assertFalse(guards._welfare_type_candidate(t), f"不应判福利: {t!r}")

    def test_narrative_noise_veto(self):
        # 娱乐/家庭叙事一票否决（即使含"免费"）
        self.assertFalse(guards._welfare_type_candidate("某明星官宣免费代言婚礼综艺"))

    def test_real_welfare_kept(self):
        for t in ("DeepSeek新用户500万免费Token（无需绑卡）",
                  "智谱AI新用户2000万Token+GLM-4-Flash永久免费",
                  "千问办公新用户注册赠2000积分（90天有效）",
                  "AndroMeld 互通方案 [送码]",
                  "硅基流动：9B以下模型永久免费+学生认证送50元"):
            self.assertTrue(guards._welfare_type_candidate(t), f"真福利应保留: {t!r}")

    def test_bare_song_not_enough(self):
        # 单字"送"不是信号（发送/送检/送花篮），必须搭配强福利词
        self.assertFalse(guards._welfare_type_candidate("微信鸿蒙版支持聊天发送实况图片"))
        self.assertFalse(guards._welfare_type_candidate("上号看到送重置了 直接爽飞了"))

    def test_empty(self):
        self.assertFalse(guards._welfare_type_candidate(""))
        self.assertFalse(guards._welfare_type_candidate(None))


class TestDenyWordlistPrecision(unittest.TestCase):
    """2026-09-26 第三轮（用户授权全权负责，按对抗审查推荐值执行）：
    deny 词表精度修复。
    - COURSE_NOISE 的「认证」曾一杆打死「实名认证/认证专享」类领取动作
      （#1491 龙猫实名认证送 1000 万 Token、#1425 硅基流动认证专享 16 元被
      deny 模拟段逮到误伤）——收窄为「认证考试/资格认证」。
    - 比赛类进 WELFARE_OFFTOPIC：「奖池不算收益」口径落地到福利区准入
      （比赛帖不再占富化预算/digest 福利席位；不硬拒全库，普通区保留）。
    """

    def test_realname_auth_not_blocked(self):
        # 实名认证是领取动作不是考证书——TG 源（非白名单/非cat36）不得被「认证」误伤
        self.assertTrue(guards._welfare_eligible(
            "TG·免费X", "免费龙猫LongCat AI 开放平台 实名认证送1000万Token", None))
        self.assertTrue(guards._welfare_eligible(
            "TG·免费X", "硅基流动「认证专享礼」实名领16元 AI 算力代金券", None))

    def test_cert_exam_still_blocked(self):
        # 考证书语义仍然硬挡
        self.assertFalse(guards._welfare_eligible(
            "TG·免费X", "免费 AWS 认证考试题库 AI 刷题工具", None))
        self.assertFalse(guards._welfare_eligible(
            "TG·免费X", "华为资格认证免费 AI 题库", None))

    def test_contest_blocked_from_welfare_zone(self):
        # 奖池不算收益：比赛/竞赛帖不进福利置顶区
        for t in ("天池AI大赛·具身大模型挑战赛 报名进行中",
                  "2026全球AI创新创业大赛 总奖金30万",
                  "中国(广西)-东盟AI安全攻防竞赛 开放报名",
                  "Kaggle 冬季赛 奖金池 220 万美元"):
            self.assertFalse(guards._welfare_eligible("TG·免费X", t, None),
                             f"比赛不应进福利区: {t!r}")

    def test_shadow_deny_hit_synced(self):
        # 影子 deny 模拟段与词表自动同步：真羊毛不命中、考证书/比赛命中
        import wool_shadow
        self.assertIsNone(wool_shadow._deny_hit(
            "硅基流动「认证专享礼」实名领16元 AI 算力代金券"))
        self.assertEqual(wool_shadow._deny_hit("免费 AWS 认证考试题库"), "认证考试")
        self.assertEqual(wool_shadow._deny_hit("天池AI大赛报名"), "大赛")


class TestKnownHits(unittest.TestCase):
    def test_hits_dedup_order(self):
        known = [("trae", "Trae"), ("cursor", "Cursor"), ("trae", "Trae")]
        hits = guards._known_hits("Trae 和 Cursor 对比", known)
        self.assertEqual(hits, ["Trae", "Cursor"])  # 去重保序

    def test_no_hit(self):
        self.assertEqual(guards._known_hits("OpenAI 新模型", [("trae", "Trae")]), [])

    def test_empty(self):
        self.assertEqual(guards._known_hits("", []), [])


class TestRunGuards(unittest.TestCase):
    def test_drop_short_circuits(self):
        # 课程标题：硬剔除 drop=True，后续福利/已知不应跑（但语义上仍正确）
        ctx = guards.ItemCtx(title="免费 Python 课程", sname="TG·免费X", cat_id=None, is_new=False)
        guards.run_guards(ctx, [("trae", "Trae")])
        self.assertTrue(ctx.drop)
        self.assertEqual(ctx.drop_reason, "hard_drop:game/course")

    def test_welfare_and_known_filled(self):
        known = [("trae", "Trae")]
        ctx = guards.ItemCtx(title="Trae 又更新了你知道吗", sname="少数派", cat_id=None, is_new=False)
        guards.run_guards(ctx, known)
        self.assertFalse(ctx.drop)
        self.assertFalse(ctx.is_welfare)
        self.assertTrue(ctx.is_known)
        self.assertEqual(ctx.known_concepts, ["Trae"])

    def test_welfare_filled(self):
        ctx = guards.ItemCtx(title="Linux.do 新增免费自托管服务", sname="Linux.do 社区", cat_id=36, is_new=False)
        guards.run_guards(ctx, [])
        self.assertFalse(ctx.drop)
        self.assertTrue(ctx.is_welfare)


if __name__ == "__main__":
    unittest.main(verbosity=2)
