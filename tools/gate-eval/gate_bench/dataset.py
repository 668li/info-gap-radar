"""dataset — 金标注集的读写、归一与分层抽样。

标注值三态：
  select  = 该进
  reject  = 不该进
  either  = 两可，**不计入指标**（把两可强行判成某一边会污染 P/R，
           但丢掉它会让评测集偏离真实分布——所以留着，只是不算账）

血统（label_source）四档，决定报告里的数字能不能互相比较：
  act / feedback = 行为真值（人真的动手了 / 真的给了负反馈）
  ai             = 弱标注（模型预标，未抽查）——**不得冒充行为真值**
  manual         = 人工手标
"""
from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from pathlib import Path

GOLD_VALUES = ("select", "reject", "either")

AUTO_SOURCES = ("act", "feedback")
KEEP_SOURCES = ("ai", "manual")   # 人工资产，自动标注永不覆盖


@dataclass
class GoldItem:
    """一条金标注。字段与领域无关——`fields` 承载任意判定器需要的输入。"""

    case_id: str
    fields: dict
    gold: str = ""                 # "" = 待标态；GOLD_VALUES 之一 = 已标
    label_source: str = ""
    labeled_at: str = ""
    note: str = ""

    @property
    def title(self) -> str:
        """标题是唯一定位键（跨源去重用），缺标题视为坏行。"""
        return str(self.fields.get("title") or "")

    @property
    def judged(self) -> bool:
        return self.gold in GOLD_VALUES and self.gold != "either"

    @property
    def normalized_title(self) -> str:
        return norm_title(self.title)

    def to_record(self) -> dict:
        """落盘形状：fields 平铺进顶层（人可读，agent 可手改）。"""
        rec = dict(self.fields)
        rec.update({
            "case_id": self.case_id, "gold": self.gold,
            "label_source": self.label_source, "labeled_at": self.labeled_at,
            "note": self.note,
        })
        return rec

    @classmethod
    def from_record(cls, rec: dict) -> "GoldItem":
        skip = {"case_id", "gold", "label_source", "labeled_at", "note"}
        return cls(
            case_id=str(rec.get("case_id") or ""),
            fields={k: v for k, v in rec.items() if k not in skip},
            gold=str(rec.get("gold") or ""),
            label_source=str(rec.get("label_source") or ""),
            labeled_at=str(rec.get("labeled_at") or ""),
            note=str(rec.get("note") or ""),
        )


def norm_title(title: str) -> str:
    """标题归一：压空白 + 小写。跨源去重键（同一件事被多个源转载只标一次）。"""
    return " ".join(str(title or "").split()).lower()


def reason_category(reason: str) -> str:
    """拒因首段类别——分组统计键。

    "digest:口径剔除（…）" → "digest:口径剔除"。取首个全角括号为界，
    这样同一类拒因下的不同细则不会被算成不同类。
    """
    return reason.split("（")[0].strip() or "?"


def parse_jsonl(text: str, stats: dict) -> list[GoldItem]:
    """解析 JSONL。坏行计数不抛——一份脏文件不该让整轮评测归零。"""
    items: list[GoldItem] = []
    for line in text.splitlines():
        line = line.strip()
        if not line:
            continue
        stats["lines"] += 1
        try:
            rec = json.loads(line)
        except json.JSONDecodeError:
            stats["bad_json"] += 1
            continue
        if not isinstance(rec, dict) or not str(rec.get("title") or "").strip():
            stats["missing_title"] += 1
            continue
        if rec.get("gold") not in GOLD_VALUES and rec.get("gold") != "":
            stats["bad_gold"] += 1
            continue
        items.append(GoldItem.from_record(rec))
    stats["loaded"] = len(items)
    return items


def new_stats() -> dict:
    return {"lines": 0, "bad_json": 0, "missing_title": 0, "bad_gold": 0, "loaded": 0}


def load_gold(path: str | Path) -> tuple[list[GoldItem], dict]:
    """读金标注文件。文件不存在 = 空集（首轮冷启动的正常状态，不是错误）。"""
    stats = new_stats()
    p = Path(path)
    if not p.exists():
        return [], stats
    return parse_jsonl(p.read_text(encoding="utf-8"), stats), stats


def write_jsonl(path: str | Path, items: list[GoldItem]) -> None:
    p = Path(path)
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(
        "".join(json.dumps(it.to_record(), ensure_ascii=False) + "\n" for it in items),
        encoding="utf-8")


def stratify(candidates: list[dict], cap: int, reason_key: str = "reasons") -> list[dict]:
    """按拒因类别分层抽样（每类均摊、各类内最新优先，余量补最新）。

    不分层的话，单一拒因类会淹没其余所有——抽样出的难例变成"验证一个已知
    问题"，评测集退化成单点调试。均摊保证每类都进考卷。

    输入候选需带 `title` 与 reason_key（缺则用 "?" 归类）。
    """
    by_cat: dict[str, list[dict]] = {}
    for c in candidates:
        reasons = c.get(reason_key) or []
        cat = reason_category(reasons[0]) if reasons else "?"
        by_cat.setdefault(cat, []).append(c)

    per = max(1, cap // max(1, len(by_cat)))
    picked: list[dict] = []
    seen: set[str] = set()
    for cat in sorted(by_cat):
        for c in by_cat[cat][:per]:
            key = norm_title(c.get("title"))
            if key not in seen:
                seen.add(key)
                picked.append(c)
    for c in candidates:                       # 余量按原序（调用方保证最新优先）
        if len(picked) >= cap:
            break
        key = norm_title(c.get("title"))
        if key not in seen:
            seen.add(key)
            picked.append(c)
    return picked


def hard_candidates(items: list, judge) -> list[dict]:
    """取出判定器拒掉的条目 —— 召回盲区的主体。

    评测集只收"已判条目"会漏掉整个召回盲区：被拒的东西没人标注，
    于是 recall 分母里根本没有它们，漏收率永远看不见。"""
    out: list[dict] = []
    for it in items:
        fields = it.fields if isinstance(it, GoldItem) else it
        passed, reasons = judge(fields)
        if passed:
            continue
        out.append({"title": fields.get("title", ""), "reasons": reasons,
                    "fields": fields})
    return out