"""
info-gap-radar · 勇谚已知基线（P0-1）

目的：系统不知道勇谚已经知道什么——Trae/Cursor/Kimi/各大厂 IDE 与模型、AI 编程范式
这些他日常深度使用/研究的东西，命中即不算信息差，不能进认知跃迁席最显眼位置。

基线数据：references/known_baseline.json（products / concepts / deep_signal）。
匹配纯文本子串（大小写不敏感），零依赖。
"""
from __future__ import annotations

import json
import re
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
BL_PATH = ROOT / "references" / "known_baseline.json"


def _load() -> dict:
    if BL_PATH.exists():
        try:
            d = json.loads(BL_PATH.read_text(encoding="utf-8"))
            if isinstance(d, dict):
                return d
        except (json.JSONDecodeError, OSError):
            pass
    return {"products": [], "concepts": [], "deep_signal": []}


_DATA = _load()
PRODUCTS = [str(p).lower() for p in _DATA.get("products", [])]
CONCEPTS = [str(c).lower() for c in _DATA.get("concepts", [])]
_DEEP = [str(x).lower() for x in _DATA.get("deep_signal", [])]
_DEEP_RE = re.compile("|".join(re.escape(x) for x in _DEEP), re.I) if _DEEP else None


def is_known(title: str) -> bool:
    """标题命中任一已知**具体产品** → 你很可能已知道。

    只匹配 products（具体产品/服务名），不匹配 concepts（Agent/大模型/副业等
    泛化概念——懂概念≠知道具体新工具）也不匹配 companies（阿里/京东等母公司名——
    提公司≠知道其新出的具体产品）。这样既抓住 TRAE 类真·已知，又不误伤新工具。
    """
    if not title:
        return False
    t = title.lower()
    return any(p in t for p in PRODUCTS)


def is_known_basic(title: str) -> bool:
    """命中已知，且标题只是基础信息（发布/上线/是什么/免费），无深度信号。

    这类是'把常识当新闻'，从认知跃迁席移除。若含深度信号词（实测/营收/新玩法…）
    则视为'你对产品熟但这是新情报'——保留。
    """
    if not is_known(title):
        return False
    if _DEEP_RE is None:
        return True
    return not _DEEP_RE.search(title or "")


def known_label(title: str) -> str:
    """渲染用标签：仅当'真·已知（无深度信号）'才返回 '✅你可能已知'，否则空串。

    已知产品但含深度信号词（如新免费/新玩法）→ 视为新情报，不打已知标。
    """
    return "✅你可能已知" if is_known_basic(title) else ""
