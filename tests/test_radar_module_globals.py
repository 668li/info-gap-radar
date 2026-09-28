#!/usr/bin/env python3
"""
tests/test_radar_module_globals.py — radar.py 模块级名字健康（2026-09-27 事故回归锁）

事故：pipeline 富化步用 os.environ.get(RADAR_ENRICH_LIMIT) 但模块从未 import os，
「失败不阻断」try/except 把 NameError 静默吞掉 → 每轮 pipeline 富化被无声跳过
（2026-09-27 手动主跑抓到）。本测试用 AST 锁「用了 os.* 就必须 import os」，
防同类「被 except 吞掉的 NameError」复发。
"""
from __future__ import annotations

import ast
import os
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def _uses_name(tree: ast.AST, name: str) -> bool:
    """源码中是否存在 name.xxx 属性访问（模块全局名被使用）。"""
    for node in ast.walk(tree):
        if (isinstance(node, ast.Attribute)
                and isinstance(node.value, ast.Name) and node.value.id == name):
            return True
    return False


def _imports_name(tree: ast.AST, name: str) -> bool:
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            if any(alias.name == name or alias.name.startswith(name + ".")
                   for alias in node.names):
                return True
        elif isinstance(node, ast.ImportFrom) and node.module == name:
            return True
    return False


class TestRadarModuleGlobals(unittest.TestCase):
    def test_os_imported_when_used(self):
        src = (ROOT / "scripts" / "radar.py").read_text(encoding="utf-8")
        tree = ast.parse(src)
        if _uses_name(tree, "os"):
            self.assertTrue(
                _imports_name(tree, "os"),
                "radar.py 使用 os.* 但未 import os——pipeline 富化步会静默 NameError"
                "（2026-09-27 事故：'失败不阻断' 吞掉异常，富化每轮被跳过）")

    def test_radar_imports_clean(self):
        # 冒烟：radar 可导入且无语法级损坏
        import sys
        sys.path.insert(0, str(ROOT / "scripts"))
        import radar  # noqa: F401


if __name__ == "__main__":
    unittest.main()
