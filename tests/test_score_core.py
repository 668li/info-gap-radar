#!/usr/bin/env python3
"""
tests/test_score_core.py — L1 回归测试（Karpathy Verifiability）

锁定 score_core.score_item 与原 purify.py 打分逻辑**逐字相等**，确保 L1 重构
"只换骨架、不改行为"。

双保险校验：
1. LEGACY_ORACLE：原 _score_raw + 已知/论坛惩罚 的内联冻结副本（逐字转录）。
   —— 即使未来 purify 删掉 _score_raw，此 oracle 仍是黄金参考。
2. 若 purify 仍存在 _score_raw / KNOWN_PENALTY / _signal_tags（重构前），
   则额外断言 score_core 与"真实旧代码"一致（校准）。重构后该分支自动跳过。

零依赖：仅标准库 unittest。
"""
from __future__ import annotations

import os
import sys
import unittest
from pathlib import Path

# 让脚本能 import 同级的 scripts/
ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))

import score_core  # noqa: E402

# ---- 可选：拉取真实旧代码做一次性校准（重构后 purge 自动跳过）----
try:
    import purify as _purify  # noqa: E402
    HAS_PURIFY_LEGACY = all(
        hasattr(_purify, a) for a in ("_score_raw", "KNOWN_PENALTY", "_signal_tags")
    )
except Exception:
    _purify = None
    HAS_PURIFY_LEGACY = False


# ============ 黄金参考：原 _score_raw + 惩罚 的冻结副本 ============
# 逐字转录自 purify.py（2026-08-17 版），任何改动须同步此 oracle 并注明原因。
SIGNAL_STRONG = (
    "融资", "收购", "并购", "上市", "IPO", "发布", "上线", "首发", "推出", "开源",
    "免费", "限免", "白嫖", "突破", "首创", "全球首", "首款", "曝光", "泄露", "独家",
    "内测", "公测", "新版", "更新", "升级", "倒闭", "裁员", "重组", "起诉", "禁令",
    "退出", "进军", "押注", "投资", "获投", "营收", "利润", "增长", "下滑", "涨价", "降价",
)
SIGNAL_DOMAIN = (
    "AI", "人工智能", "大模型", "智能", "机器人", "芯片", "算力", "算法", "模型", "GPT",
    "Claude", "OpenAI", "Google", "谷歌", "微软", "苹果", "华为", "小米", "英伟达", "特斯拉",
    "半导体", "量子", "自动驾驶", "新能源", "航天", "火箭", "开源", "编程", "代码", "软件", "硬件",
    "创业", "副业", "赚钱", "变现", "风口", "赛道", "出海", "跨境电商", "招聘", "岗位", "高薪", "就业",
    "认知", "思维", "方法论", "职场", "转型", "趋势", "白嫖", "薅", "福利", "额度",
)
NOISE_WORDS = (
    "明星", "演员", "歌手", "综艺", "电视剧", "电影", "票房", "演唱会", "偶像", "粉丝",
    "八卦", "绯闻", "塌房", "恋情", "分手", "出轨", "离婚", "结婚", "生子",
    "球赛", "比分", "夺冠", "球员", "俱乐部", "NBA", "世界杯", "奥运", "电竞", "战队",
    "皮肤", "抽卡", "副本", "主播", "吃鸡", "王者荣耀", "原神",
    "月饼", "券后", "秒杀", "拼团", "包邮", "零食", "美食", "菜谱", "穿搭", "美甲",
    "星座", "运势", "段子", "搞笑", "萌宠", "表情包",
)
SOURCE_HIGH = ("AI热点", "财联社", "华尔街见闻", "Readhub", "Product Hunt", "雪球", "36氪", "机器之心", "量子位", "人人都是产品经理", "Hacker News", "Show HN", "Lobsters", "GitHub", "今日热榜聚合", "免费服务", "免费API", "免费", "Linux", "TG·")
SOURCE_MID = ("少数派", "酷安", "爱范儿", "极客公园", "钛媒体", "V2EX", "B站", "IT之家", "掘金", "开源中国", "阮一峰", "Lilian", "Karpathy", "Simon Willison", "Import AI", "The Gradient", "Hugging Face", "Sebastian")
ENTERTAIN_SOURCES = ("微博", "抖音", "头条", "澎湃", "Toutiao", "Douyin", "Weibo", "小红书", "知乎")
KNOWN_PENALTY = 18


def legacy_score_raw(title, source_name, *, is_new, is_welfare):
    """原 _score_raw 的冻结副本。"""
    hay = title
    noise_hit = any(w in hay for w in NOISE_WORDS)
    strong_hit = sum(1 for w in SIGNAL_STRONG if w in hay)
    domain_hit = sum(1 for w in SIGNAL_DOMAIN if w in hay)
    src_weight = 20 if any(h in source_name for h in SOURCE_HIGH) else (
        10 if any(m in source_name for m in SOURCE_MID) else 0)
    score = 40
    score += min(30, strong_hit * 10)
    score += min(20, domain_hit * 4)
    score += src_weight
    if is_new:
        score += 10
    if is_welfare:
        score += 12
    if noise_hit:
        score -= 45
    if any(e in source_name for e in ENTERTAIN_SOURCES) and strong_hit == 0 and domain_hit == 0:
        score -= 40
    return max(0, min(100, score))


def legacy_score_item(title, source_name, *, is_new, is_welfare, is_known=False, forum_low=False):
    """原 run() 中 _score_raw + 已知惩罚 + 论坛惩罚 的冻结副本。

    关键：_score_raw 内部已钳制；run() 在之后施加已知/论坛惩罚且**不再二次钳制**
    （故返回值可能为负，run() 用 `s<30` 滤噪）。此 oracle 严格复刻该行为。
    """
    s = legacy_score_raw(title, source_name, is_new=is_new, is_welfare=is_welfare)
    if is_known:
        s -= KNOWN_PENALTY
    if forum_low:
        s -= 40
    return s


def legacy_signal_tags(title):
    return [w for w in SIGNAL_STRONG if w in title][:4]


# ============ 测试电池：覆盖各加分/减分项与边界 ============
CASES = [
    # (title, source_name, kwargs)
    ("OpenAI 发布全新开源大模型，免费额度", "TG·AI快讯", dict(is_new=True, is_welfare=True)),
    ("OpenAI 发布全新开源大模型，免费额度", "TG·AI快讯", dict(is_new=True, is_welfare=True, is_known=True)),
    ("某明星离婚绯闻曝光", "微博", dict(is_new=True, is_welfare=False)),
    ("某明星离婚绯闻曝光", "微博", dict(is_new=False, is_welfare=False, forum_low=True)),
    ("Trae 集成 Claude，你已知的老工具", "少数派", dict(is_new=False, is_welfare=False, is_known=True)),
    ("Linux.do 新增免费自托管服务", "Linux.do 社区", dict(is_new=False, is_welfare=True)),
    ("Linux.do 新增免费自托管服务", "Linux.do 社区", dict(is_new=False, is_welfare=True, forum_low=True)),
    ("融资 1 亿，收购竞对，发布新品", "36氪", dict(is_new=True, is_welfare=False)),
    ("融资 1 亿，收购竞对，发布新品，开源，突破", "36氪", dict(is_new=True, is_welfare=False)),
    ("普通日常更新，无信号", "某小众源", dict(is_new=False, is_welfare=False)),
    ("AI 芯片 算力 突破", "财联社", dict(is_new=False, is_welfare=False)),
    ("免费 限免 白嫖 福利", "免费服务列表", dict(is_new=False, is_welfare=True)),
    ("", "微博", dict(is_new=False, is_welfare=False)),
    ("游戏设计小游戏手游折扣", "某游戏源", dict(is_new=False, is_welfare=False)),
    ("游戏板块游戏股大涨", "雪球", dict(is_new=False, is_welfare=False)),
    ("课程培训网课 udemy", "某教育源", dict(is_new=False, is_welfare=False)),
    ("球赛夺冠 NBA 世界杯", "头条", dict(is_new=False, is_welfare=False)),
    ("月饼券后秒杀拼团", "某电商源", dict(is_new=False, is_welfare=False)),
    ("某论坛灌水帖无信号", "Linux.do 社区", dict(is_new=False, is_welfare=False, forum_low=True)),
    ("GitHub 新开源项目发布", "GitHub", dict(is_new=True, is_welfare=False)),
    ("Hacker News Show HN 新工具", "Hacker News", dict(is_new=True, is_welfare=False)),
    # 极端：全命中满分路径
    ("融资 并购 上市 IPO 发布 上线 首发 推出 开源 免费 限免 突破 首创 全球首 首款",
     "AI热点", dict(is_new=True, is_welfare=True, is_known=False, forum_low=False)),
    # 极端：已知 + 论坛低 + 噪声 叠满，应被钳到 0
    ("某明星八卦绯闻", "微博", dict(is_new=False, is_welfare=False, is_known=True, forum_low=True)),
]


class TestScoreCoreRegression(unittest.TestCase):
    def test_score_item_equals_legacy_oracle(self):
        for title, sname, kw in CASES:
            with self.subTest(title=title, src=sname, kw=kw):
                got = score_core.score_item(title, sname, **kw)
                exp = legacy_score_item(title, sname, **kw)
                self.assertEqual(got, exp,
                                 f"score_core({title!r},{sname!r},{kw})="
                                 f"{got} != legacy oracle {exp}")

    def test_score_item_in_range(self):
        # 注：原 run() 在惩罚后不再二次钳制，分值可负（随即被 `s<30` 滤噪）。
        # 故仅校验：整数、不超过 100（_score_raw 已钳顶）、不低于 -100（合理下界）。
        for title, sname, kw in CASES:
            s = score_core.score_item(title, sname, **kw)
            self.assertIsInstance(s, int)
            self.assertLessEqual(s, 100)
            self.assertGreaterEqual(s, -100)

    def test_signal_tags_matches_legacy(self):
        for title, sname, kw in CASES:
            self.assertEqual(score_core.signal_tags(title), legacy_signal_tags(title))

    def test_penalty_deltas(self):
        # 用中性基线（base=40、无任何信号/来源加成、未触顶钳制）验证各惩罚/加分的精确差值。
        base = dict(is_new=False, is_welfare=False)
        t, s = "项目进度同步", "某普通源"
        plain = score_core.score_item(t, s, **base)
        self.assertEqual(plain, 40, "中性基线应为 40")
        known = score_core.score_item(t, s, **{**base, "is_known": True})
        self.assertEqual(plain - known, KNOWN_PENALTY, "已知惩罚应为 18")
        forum = score_core.score_item(t, s, **{**base, "forum_low": True})
        self.assertEqual(plain - forum, 40, "论坛低惩罚应为 40")
        wel = score_core.score_item(t, s, **{**base, "is_welfare": True})
        self.assertEqual(wel - plain, 12, "福利加分应为 12")
        new = score_core.score_item(t, s, **{**base, "is_new": True})
        self.assertEqual(new - plain, 10, "新实体加分应为 10")

    @unittest.skipUnless(HAS_PURIFY_LEGACY, "purify 旧 _score_raw 已移除（重构后）")
    def test_against_live_purify_legacy(self):
        """校准：score_core 必须与重构前的真实 purify._score_raw 一致（惩罚后不再钳制）。"""
        for title, sname, kw in CASES:
            with self.subTest(title=title, src=sname, kw=kw):
                old = _purify._score_raw(title, sname, kw["is_new"], kw["is_welfare"])
                if kw.get("is_known"):
                    old -= _purify.KNOWN_PENALTY
                if kw.get("forum_low"):
                    old -= 40
                # 与原 run() 一致：不再二次钳制（old 可能为负）
                self.assertEqual(score_core.score_item(title, sname, **kw), old)


if __name__ == "__main__":
    unittest.main(verbosity=2)
