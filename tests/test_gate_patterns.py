#!/usr/bin/env python3
"""
tests/test_gate_patterns.py — gate_eval() 哈希覆盖的那 21 个闸门常量里，digest 侧 7 个
「形态正则」的行为锁定。

为什么单独一个文件：首轮（2026-10-05）夜间训练改完 _INFO_DENSE_RE 之后，
`grep -rn "_INFO_DENSE_RE" tests/` 是零命中——新分支全靠金标重放这一个仪器自证，
等于裸奔。本文件把这两条形态规则的行为钉死。

两条纪律：
1. 形态规则必须成族，不能逐标题打补丁。所以每个用例都断言「整族命中」或「整族不命中」，
   不是断言某一条标题。
2. 防标签膨胀：TestAgainstGoldSelect 会把闸门正则跑遍 data/gold.jsonl 的全部
   gold=select 行，断言一条都不许命中。金标长了它会自动变严——这是机械化的防过拟合。
"""
from __future__ import annotations

import json
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))

import digest  # noqa: E402

GOLD = ROOT / "data" / "gold.jsonl"


def _gold_rows() -> list[dict]:
    rows: list[dict] = []
    if not GOLD.exists():
        return rows
    for line in GOLD.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            rows.append(json.loads(line))
        except json.JSONDecodeError:
            continue
    return rows


class TestInfoDenseRe(unittest.TestCase):
    """_INFO_DENSE_RE —— 「有无具体量词信息」的嗅探层。"""

    def test_url_path_number_is_not_a_quantity(self):
        # 2026-10-05 首轮回归。摘要整条只有一个裸链接时，URL 路径里的 topic ID
        # 会让这条规则误判为「有具体量词」，从而豁免水帖闸。
        # 错例 r84576「点击升级200U套餐…佬们，咋办？」原样挂在 topic/2964473 后面。
        for blob in (
            "https://linux.do/t/topic/2964473",
            "摘要 https://linux.do/t/topic/2964473 就这一条",
            "https://linux.do/t/topic/12345678",
        ):
            self.assertIsNone(
                digest._INFO_DENSE_RE.search(blob),
                f"URL 路径里的数字不该被当成具体量词: {blob!r}",
            )

    def test_standalone_quantity_still_counts(self):
        # 反向断言：收窄只能少命中「链接里的数字」，不能把真量词一起收掉。
        for blob in ("立减 5000 元额度", "送 20000 积分", "满 10000 减 2000"):
            self.assertIsNotNone(
                digest._INFO_DENSE_RE.search(blob),
                f"真量词必须仍然被识别: {blob!r}",
            )


class TestExcludeRe(unittest.TestCase):
    """_EXCLUDE_RE —— 「口径外」排除表（游戏/课程/盗版/元信源/跨帖通知）。"""

    def test_discourse_embed_notification_blocked(self):
        # 2026-10-05 第二轮。错例出处：reports/_gate_backup/r003_gate_eval.md:30-32。
        # 三条原文照抄，不做改写——形态规则要钉的是真实形态。
        for t in (
            "Solidify 在 双非统计学硕士简历求拷打 中发帖 秋招一个月boss沟通了1000+，官网也投递了100+",
            "文刀 ( @ddv12138 ) 在 买云机器，套cf是什么意思 中发帖 有没有熟手知道这种买小鸡，要求套cf是什么意思",
            "@eviundo 在 中银香港银联卡平邮后续 中发帖 网友给力：中银香港银联卡邮寄了一个月还没收到是不是默认丢件了 - #2",
        ):
            self.assertIsNotNone(digest._EXCLUDE_RE.search(t), f"跨帖通知应落口径外: {t!r}")

    def test_discourse_family_covers_greylisting(self):
        # 同一族顺带拦下的灰产伴生帖。断言「整族」，证明这条不是为三条错例量身定做的。
        for t in (
            "小biu ( @biu12138 ) 在 GPT代充求推荐 中发帖 老板准备开四五个GPT pro5x",
            "Hao ( @haowang ) 在 哪里还能买到靠谱的 Microsoft 365 家庭版拼车 中发帖",
            "@yesokk 在 咸鱼代充claude订阅结束之后，显示需要手机取消，但卖家跑路了咋办 中发帖",
        ):
            self.assertIsNotNone(digest._EXCLUDE_RE.search(t), f"灰产伴生帖应落口径外: {t!r}")

    def test_real_welfare_titles_not_blocked(self):
        # 金标里真实的 select 原文照抄。新增任何排除分支，这一条会第一时间拦下它。
        for t in (
            "Manus 新产品发布 cue.im，限时免费",
            "腾讯云9月新用户百万Tokens（朋友圈渠道）",
            "SkyProduction限免活动第二期：MiniMax H3会员限时免费无限用！",
            "V2Echo iOS 客户端 TestFlight 内测招募｜前 50 名赠送 Pro 永久权益",
            "商汤 SenseNova Token Plan 公测：DeepSeek V4+多模型全免费",
        ):
            self.assertIsNone(digest._EXCLUDE_RE.search(t), f"真羊毛被误伤: {t!r}")


class TestInfoDenseRePolarity(unittest.TestCase):
    """极性对照：_INFO_DENSE_RE 是「嗅探有量词信息」的**正向**探测器，命中真羊毛
    正是它该做的事。把它当排除型规则一起断言为「一律不命中 select」是搞错了极性
    ——本类就是那次自我纠正留下的疤，别再删。"""

    def test_is_a_detector_not_a_blocklist(self):
        # 数据驱动，不手挑标题：在金标 select 里它本来就该命中一大片——命中 select
        # 是健康信号。若哪天这条开始「一条都不命中」，说明它被改成了排除器或写坏了。
        rows = [r for r in _gold_rows() if r.get("gold") == "select"]
        if not rows:
            self.skipTest(f"{GOLD.name} 里没有 select，跳过（无金标可比）")
        hits = [str(r.get("title") or "") for r in rows
                if digest._INFO_DENSE_RE.search(str(r.get("title") or ""))]
        self.assertGreater(
            len(hits), 0,
            "_INFO_DENSE_RE 在金标 select 标题里一条都不命中——它已被改坏或被当成排除器用",
        )


class TestAgainstGoldSelect(unittest.TestCase):
    """防标签膨胀：金标每长一条，这里自动变严一条。

    只管**排除型**正则。_INFO_DENSE_RE 是正向探测器，命中 select 是健康信号，
    对它做「一律不命中」的断言是搞错了极性——见 TestInfoDenseRe 的极性对照。
    """

    EXCLUSION_PATTERNS = {"_EXCLUDE_RE": digest._EXCLUDE_RE}

    def test_no_gold_select_title_is_matched(self):
        rows = _gold_rows()
        if not rows:
            self.skipTest(f"{GOLD.name} 不存在，跳过（无金标可比）")
        for name, rx in self.EXCLUSION_PATTERNS.items():
            for row in rows:
                if row.get("gold") != "select":
                    continue
                title = str(row.get("title") or "")
                self.assertIsNone(
                    rx.search(title),
                    f"{name} 命中了金标 select（不能收）：{title!r}",
                )


if __name__ == "__main__":
    unittest.main()