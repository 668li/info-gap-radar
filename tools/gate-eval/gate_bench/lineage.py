"""lineage — 行为真值标注与血统规则。

这一层是整套方法学里**最容易被做错、也最容易被跳过**的部分。
大部分人做 LLM 评估时，直接拿模型的自我判断当标签，然后报告一个漂亮数字——
那个数字和真实效果没有关系。以下四条规则，每一条都对应一类具体的自欺：

1. **act > feedback（真实动作 > 主观反馈）**
   人说"这个有用"和人真的动手用了，不是一回事。同一条目双标时以动作为准。
   规则：同条目多事件，act 胜出。

2. **生命周期判决 ≠ 质量判决**
   一条内容过期/下架了，不等于当初不该收。把它标成 reject 等于说
   "我们的闸门当初就该拦住它"——那是**事后诸葛**，会把 recall 虚低。
   规则：过期类反馈不进纯度负标注集。

3. **闸门幸存者不作标注来源**
   只从"已经被闸门放行的条目"里取真值，会让 precision 天然虚高——
   被拒的那些根本没机会产生行为数据，这是幸存者偏差的结构性来源。
   规则：标注来源须包含**被拒条目**（召回盲区）。

4. **机器自评不是行为真值**
   自动核验/自动确认写回的"用户确认"是机器自己给自己打分。
   规则：`exclude_reason_prefixes` 把这类事件挡在 gold 之外。

血统标记（label_source）：act/feedback=行为真值；ai=模型弱标注；
manual=人工手标。报告按血统分组，弱标注数字不得与行为真值混读。
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Callable, Iterable

from .dataset import AUTO_SOURCES, KEEP_SOURCES, GoldItem  # noqa: F401  (re-export)


@dataclass
class LineageConfig:
    """血缘规则配置。默认值对应上述四条纪律，按需覆写。"""

    #: 视为"该收"的动作事件类型
    act_events: frozenset = frozenset({"act"})
    #: 视为"不该收"的负反馈取值
    negative_feedback: frozenset = frozenset()
    #: 视为"该收"的正反馈取值
    positive_feedback: frozenset = frozenset()
    #: 生命周期类反馈——从纯度负标注中排除（规则②）
    lifecycle_feedback: frozenset = frozenset()
    #: 机器自评类事件的原因前缀——排除（规则④）
    exclude_reason_prefixes: tuple = ("verify:", "auto:", "machine:")

    def is_purity_negative(self, feedback: str) -> bool:
        return (feedback in self.negative_feedback
                and feedback not in self.lifecycle_feedback)


def label_from_events(events: Iterable[dict], cfg: LineageConfig) -> str:
    """单条目的行为真值：'select' / 'reject' / ''（无真值）。

    `events` 是该条目的全部事件，每条至少含 kind / value / reason。
    排序须由调用方保证（同 kind 内 act 优先、事件按时间升序）。
    """
    act_hit = False
    last_fb: str | None = None
    for ev in events:
        if _excluded(ev, cfg):
            continue
        kind = ev.get("kind")
        if kind == "act" and ev.get("value") in cfg.act_events:
            act_hit = True                          # 规则①：act 一票通过
        elif kind == "feedback":
            last_fb = str(ev.get("value") or "")
    if act_hit:
        return "select"
    if last_fb is None:
        return ""
    if last_fb in cfg.positive_feedback:
        return "select"
    if cfg.is_purity_negative(last_fb):
        return "reject"                            # 规则②：生命周期不进这里
    return ""


def _excluded(ev: dict, cfg: LineageConfig) -> bool:
    reason = str(ev.get("reason") or "")
    return any(reason.startswith(p) for p in cfg.exclude_reason_prefixes)   # 规则④


def behavior_labels_from_events(
    records: Iterable[tuple[str, Iterable[dict]]],
    cfg: LineageConfig,
) -> dict[str, str]:
    """多条目批量：key 为条目 id，返回 {id: gold}。无真值的条目不出现在结果里。"""
    out: dict[str, str] = {}
    for key, events in records:
        gold = label_from_events(events, cfg)
        if gold:
            out[str(key)] = gold
    return out


def survivor_free_ids(
    all_ids: Iterable[str],
    rejected_ids: Iterable[str],
) -> set[str]:
    """规则③：返回"从未被闸门拒过"的 id 集合。

    只用这批 id 的行为数据算 precision，会系统性虚高——它们缺了所有
    "该被拒却被放行"的样本。评测集构建时应显式包含 rejected_ids 一侧。
    """
    rejected = {str(i) for i in rejected_ids}
    return {str(i) for i in all_ids if str(i) not in rejected}