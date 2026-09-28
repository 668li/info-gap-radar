#!/usr/bin/env python3
"""
tests/test_migrate_guard.py — migrate.main() 破坏性重置安全闸回归（审查 P1-3）

锁定：main() 不带 force 必须在触碰数据库之前 raise SystemExit
（此前裸跑一次即清空 t_topic 等 8 表；pipeline 空库路径已改传 force=True）。
零依赖：仅标准库 unittest。
"""
from __future__ import annotations

import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))

import migrate  # noqa: E402


class TestMigrateForceGate(unittest.TestCase):
    def test_main_without_force_aborts(self):
        with self.assertRaises(SystemExit):
            migrate.main()

    def test_main_without_force_message_mentions_flag(self):
        try:
            migrate.main()
        except SystemExit as e:
            self.assertIn("--force", str(e))


if __name__ == "__main__":
    unittest.main()
