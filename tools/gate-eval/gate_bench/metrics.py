"""metrics — 混淆矩阵与指标。

口径（与主仓 gate_eval.evaluate 一致，不重新发明）：
  precision = 闸放行者中金标 select 的占比   —— "它收进来的，有多少是对的"
  recall    = 金标 select 中闸放行的占比     —— "该收的，它漏了多少"
  accuracy  = (正确收 + 正确拒) / 判定数

两种 precision 必须分开看，这是本包最重要的一条纪律：
  **闸门放行的越少，precision 越高。** 全拒的闸门 precision 是 0/0（None），
  不是 100%。所以只看 precision 会得到"全部拒掉最准"的荒谬结论——
  必须和 recall 同时看，且 recall 塌了要说出来。
"""
from __future__ import annotations

from collections import Counter
from dataclasses import dataclass, field

from .dataset import GoldItem, reason_category


@dataclass
class Metrics:
    judged: int = 0
    select_n: int = 0
    reject_n: int = 0
    either_n: int = 0
    tp: int = 0
    fn: int = 0
    tn: int = 0
    fp: int = 0
    #: 实际计分的条目数（= tp+fn+tn+fp，排除调用失败）
    scored_n: int = 0
    #: 实际计分的 select 条数（recall 分母）
    select_scored: int = 0
    precision: float | None = None
    recall: float | None = None
    accuracy: float | None = None
    #: gold=select 被闸拒的错例（召回盲区）
    misses: list[tuple[GoldItem, list[str]]] = field(default_factory=list)
    #: gold=reject 被闸放行的错例（噪声漏网）
    leaks: list[tuple[GoldItem, list[str]]] = field(default_factory=list)
    #: 分血统统计：label_source -> 同结构计数
    by_source: dict[str, dict] = field(default_factory=dict)
    #: 调用错误数（LLM 抖动等）——不计入指标，如实呈现
    errors: int = 0

    @property
    def miss_by_reason(self) -> Counter:
        """漏收按拒因类别分布——直接告诉你该改哪条规则。"""
        return Counter(reason_category(rs[0]) for _, rs in self.misses if rs)

    @property
    def leak_by_source_name(self) -> Counter:
        return Counter(rec.fields.get("source_name", "?") for rec, _ in self.leaks)

    @property
    def behavioral_only(self) -> "Metrics":
        """只看行为真值（act/feedback）的指标——ai 弱标注不得混入。"""
        sel = ("act", "feedback")
        tp = sum(d["tp"] for s, d in self.by_source.items() if s in sel)
        fn = sum(d["fn"] for s, d in self.by_source.items() if s in sel)
        tn = sum(d["tn"] for s, d in self.by_source.items() if s in sel)
        fp = sum(d["fp"] for s, d in self.by_source.items() if s in sel)
        n = sum(d["n"] for s, d in self.by_source.items() if s in sel)
        m = Metrics(judged=n, select_n=tp + fn, reject_n=tn + fp,
                    tp=tp, fn=fn, tn=tn, fp=fp, scored_n=n, select_scored=tp + fn)
        m.precision = tp / (tp + fp) if (tp + fp) else None
        m.recall = tp / (tp + fn) if (tp + fn) else None
        m.accuracy = (tp + tn) / n if n else None
        return m

    def as_dict(self) -> dict:
        return {
            "judged": self.judged, "scored_n": self.scored_n,
            "select_n": self.select_n, "select_scored": self.select_scored,
            "reject_n": self.reject_n, "either_n": self.either_n,
            "precision": _r(self.precision), "recall": _r(self.recall),
            "accuracy": _r(self.accuracy),
            "tp": self.tp, "fn": self.fn, "tn": self.tn, "fp": self.fp,
            "errors": self.errors,
        }


def _r(x: float | None) -> float | None:
    return round(x, 4) if x is not None else None


def score(items: list[GoldItem], results: list[tuple[GoldItem, bool | None, list[str]]]
          ) -> Metrics:
    """算指标。`results` 的第二元素 None = 该条调用失败，不计入 tp/fn/tn/fp。"""
    m = Metrics()
    labeled = [i for i in items if i.gold in ("select", "reject", "either")]
    m.either_n = sum(1 for i in labeled if i.gold == "either")
    judged = [i for i in labeled if i.judged]
    m.judged = len(judged)
    m.select_n = sum(1 for i in judged if i.gold == "select")
    m.reject_n = sum(1 for i in judged if i.gold == "reject")

    by_src: dict[str, dict] = {}

    for rec, passed, reasons in results:
        if passed is None:
            m.errors += 1
            continue
        src = rec.label_source or "?"
        d = by_src.setdefault(src, {"n": 0, "tp": 0, "fn": 0, "tn": 0, "fp": 0})
        d["n"] += 1
        if rec.gold == "select":
            if passed:
                m.tp += 1
                d["tp"] += 1
            else:
                m.fn += 1
                d["fn"] += 1
                m.misses.append((rec, reasons))
        else:                                       # gold == "reject"
            if passed:
                m.fp += 1
                d["fp"] += 1
                m.leaks.append((rec, reasons))
            else:
                m.tn += 1
                d["tn"] += 1

    m.by_source = by_src
    # 分母一律取**实际计分**的条目数（scored），不是标注总数——
    # 否则 API 抖动会让 recall/accuracy 凭空变差，那是基础设施问题不是判定器问题。
    m.scored_n = m.tp + m.fn + m.tn + m.fp
    m.select_scored = m.tp + m.fn
    denom_p = m.tp + m.fp
    m.precision = m.tp / denom_p if denom_p else None
    m.recall = m.tp / m.select_scored if m.select_scored else None
    m.accuracy = (m.tp + m.tn) / m.scored_n if m.scored_n else None
    return m