"""gate-bench — 给任何二元判定器装上可重放的 precision/recall 仪。

设计前提：**能重放的判断才能改进**。所以本包只收"纯函数式判定器"——
给定条目字段、无网络无时钟无随机数，同一输入永远同一输出。带 I/O、带时钟、
带 LLM 调用的判定器用 `AsyncJudge` 适配（见 bench.py），单次失败按错误如实计数。

与主仓的关系：本包从 info-gap-radar/scripts/gate_eval.py 抽出，领域耦合
（羊毛词表 / SQLite / LLM 调用）全部下沉到 adapter，主仓那一侧只需实现
`Judge` 协议即可复用这里的全部度量逻辑。零依赖，纯 stdlib，Python ≥3.10。
"""
from __future__ import annotations

from .dataset import (
    GOLD_VALUES,
    GoldItem,
    load_gold,
    norm_title,
    reason_category,
    stratify,
)
from .judge import (
    Judge,
    JudgeProtocol,
    ReplayJudge,
    VersionedJudge,
    async_as_replay,
    rule_judge,
    source_version,
)
from .metrics import Metrics, score
from .lineage import (
    AUTO_SOURCES,
    KEEP_SOURCES,
    LineageConfig,
    behavior_labels_from_events,
    label_from_events,
)
from .bench import Bench, evaluate, render_report

__all__ = [
    "GOLD_VALUES",
    "GoldItem",
    "load_gold",
    "norm_title",
    "reason_category",
    "stratify",
    "Judge",
    "JudgeProtocol",
    "ReplayJudge",
    "VersionedJudge",
    "async_as_replay",
    "rule_judge",
    "source_version",
    "Metrics",
    "score",
    "AUTO_SOURCES",
    "KEEP_SOURCES",
    "LineageConfig",
    "behavior_labels_from_events",
    "label_from_events",
    "Bench",
    "evaluate",
    "render_report",
]

__version__ = "0.1.0"