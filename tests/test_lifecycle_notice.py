"""tests/test_lifecycle_notice.py — 生命周期通知闸回归（2026-09-30 Top1 打脸轮）

#1807「免费虚拟主机项目停止服务通知」靠"截止 10-06"连日赢下「截止近」键置顶——
坏消息的截止日不是羊毛的紧迫性，是负紧迫性。本文件锁：

  ① 停服/关停/停运的通知形态与标题收尾形态 → _gate_reject 拒绝（生命周期通知）
  ② 末班车羊毛（停止服务「前」领取类）不误杀——紧迫性来自真羊毛，不在坏消息
  ③ #1807 真实样本回归（用户实测打脸的原始 case）

零依赖：仅标准库 unittest；纯函数测试，不碰数据库。
"""
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))

import digest  # noqa: E402


class TestLifecycleNoticeGate(unittest.TestCase):
    def test_real_case_1807_rejected(self):
        """#1807 真实样本：停服通知必须被拒（用户实测置顶打脸的原始 case）。"""
        reason = digest._gate_reject({"title": "免费虚拟主机项目停止服务通知"})
        self.assertIsNotNone(reason)
        self.assertIn("生命周期", reason)

    def test_notice_forms_rejected(self):
        """通知/公告形态与标题收尾形态全部拒绝。"""
        for title in (
            "XX网盘停止运营公告",
            "某服务关停通知",
            "Nodeloc 免费虚拟主机停运",
            "XX 活动终止服务",
            "XX 停服维护公告",
            "XX 终止支持告示",
        ):
            reason = digest._gate_reject({"title": title})
            self.assertIsNotNone(reason, f"应拒未拒: {title}")
            self.assertIn("生命周期", reason)

    def test_last_chance_wool_not_rejected(self):
        """末班车羊毛（停止服务「前」领取）不误杀——紧迫性来自真羊毛，不在坏消息。"""
        for title in (
            "停止服务前快来领 1000 万 token",
            "XX 停止运营前注册送 1 万积分",
            "停止收费！XX 全场免费开放",
        ):
            self.assertIsNone(
                digest._gate_reject({"title": title}),
                f"末班车羊毛被误杀: {title}",
            )


if __name__ == "__main__":
    unittest.main()
