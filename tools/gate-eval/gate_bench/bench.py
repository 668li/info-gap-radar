"""bench — 重放仪：金标注 × 确定性重放 → 指标 + 错例清单 + 报告。

工作流（与主仓一致，抽成四步）：
    export   从行为数据重算真值 + 抽难例（召回盲区）到待标文件
    label    agent 或人工补标待标文件
    import   已标注的并入金标注（幂等）
    evaluate 出报告

评测集构建的纪律（散在 report 之外，但必须说）：
  - 正例与负例都要有。只标正例 → 只有 recall，没法算 precision；
    只标负例 → 只有 precision，闸门全拒也能拿高分。
  - 负例优先取"被闸拒掉的真羊毛"（漏收）和"被闸门放行的噪声"（误放），
    这两类错例的信息量远高于随机抽样。
  - 不要拿"闸门幸存者"当唯一标注来源（见 lineage 模块规则③）。
"""
from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

from .dataset import (
    AUTO_SOURCES,
    KEEP_SOURCES,
    GoldItem,
    hard_candidates,
    load_gold,
    norm_title,
    stratify,
    write_jsonl,
)
from .judge import Judge, source_version
from .lineage import LineageConfig, label_from_events
from .metrics import Metrics, score


@dataclass
class Bench:
    """评测台。judge 可以是裸函数或带 version() 的对象。"""

    judge: Judge
    gold_path: str | Path
    pending_path: str | Path | None = None
    report_dir: str | Path | None = None
    #: 一次导出多少难例
    pending_cap: int = 120

    def _ver(self) -> str:
        fn = getattr(self.judge, "replay", self.judge)
        v = getattr(self.judge, "version", None)
        return v() if callable(v) else source_version(fn)

    def replay(self, item: dict) -> tuple[bool, list[str]]:
        fn = getattr(self.judge, "replay", self.judge)
        return fn(item)

    # ---------- export ----------
    def export(
        self,
        records: list[tuple[str, dict, list[dict]]],
        cfg: LineageConfig | None = None,
        pool: list[dict] | None = None,
    ) -> dict:
        """从行为数据导出金标注 + 抽难例。

        `records`: [(item_id, item_fields, events), ...]。事件流须已按时间升序。
        保留已有的人工/AI 标注（不被自动标注覆盖），并把它们从难例候选中排除。

        `pool`: **可选但强烈建议**——待挖难例的总体，通常远大于 `records`。
        必须包含那些**没有行为数据**的条目：召回盲区的主体恰恰在这里。
        只在 `records` 里挖难例会得到空集或全是已标的条目，因为被闸门拒掉的
        东西本来就不会产生行为数据——幸存者偏差的来源（见 lineage 规则③）。
        """
        existing, _ = load_gold(self.gold_path)
        kept = [it for it in existing if it.label_source in KEEP_SOURCES]
        kept_titles = {it.normalized_title for it in kept}

        auto: list[GoldItem] = []
        for item_id, fields, events in records:
            gold = label_from_events(events, cfg or LineageConfig())
            if not gold:
                continue
            if norm_title(fields.get("title")) in kept_titles:
                continue
            act = [e for e in events if e.get("kind") == "act"]
            src = "act" if act else "feedback"
            note = f"{src}:" + ";".join(
                str(e.get("value") or "") for e in (act or events)[:3])
            auto.append(GoldItem(
                case_id=str(item_id), fields=dict(fields), gold=gold,
                label_source=src, note=note))
        gold = sorted(kept + auto, key=lambda i: i.case_id)
        write_jsonl(self.gold_path, gold)

        # 难例：pool 全体中被闸拒的条目（pool 缺省退化为已标注条目，仅作兜底）
        scan_pool = pool if pool is not None else (
            [it.fields for it in existing] + [it.fields for it in auto])
        cands = hard_candidates(scan_pool, self.replay)
        # 已标注的待标项必须排除且**保留**——重导出不能冲掉未导入的人工标注
        prev_labeled: list[GoldItem] = []
        if self.pending_path:
            prev, _ = load_gold(self.pending_path)
            prev_labeled = [p for p in prev if p.gold]
        exclude = {it.normalized_title for it in gold} \
            | {p.normalized_title for p in prev_labeled}
        cands = [c for c in cands if norm_title(c["title"]) not in exclude]
        picked = stratify(cands, max(0, self.pending_cap - len(prev_labeled)))
        fresh = [GoldItem(
            case_id=f"r{i}", fields=c["fields"], gold="",
            note="拒因: " + "; ".join(c["reasons"])) for i, c in enumerate(picked)]
        pending = prev_labeled + fresh
        if self.pending_path:
            write_jsonl(self.pending_path, pending)

        return {"gold_total": len(gold), "kept": len(kept), "auto": len(auto),
                "candidates": len(cands), "pending": len(pending),
                "pending_labeled": len(prev_labeled),
                "pool_scanned": len(scan_pool), "gold_path": str(self.gold_path)}

    # ---------- import ----------
    def import_pending(self) -> dict:
        """已标注的并入金标注（按标题去重，幂等）。"""
        if not self.pending_path:
            raise ValueError("未配置 pending_path")
        gold, _ = load_gold(self.gold_path)
        pending, _ = load_gold(self.pending_path)
        gold_keys = {it.normalized_title for it in gold}
        moved, left = [], []
        for p in pending:
            if p.gold in ("select", "reject", "either"):
                if p.normalized_title in gold_keys:
                    continue
                if not p.label_source:
                    p.label_source = "ai"
                if not p.case_id:
                    p.case_id = f"g{len(gold) + len(moved) + 1:04d}"
                gold.append(p)
                gold_keys.add(p.normalized_title)
                moved.append(p)
            else:
                left.append(p)
        if moved:
            write_jsonl(self.gold_path, gold)
            write_jsonl(self.pending_path, left)
        return {"imported": len(moved), "pending_left": len(left), "gold_total": len(gold)}

    # ---------- evaluate ----------
    def evaluate(self, guard_msg: str = "") -> dict:
        """跑评测。无可判条目时抛 ValueError（首轮冷启动的正常状态）。"""
        items, lstats = load_gold(self.gold_path)
        judged = [i for i in items if i.judged]
        if not judged:
            raise ValueError(guard_msg or
                             "金标注无可判条目——先 export 抽难例，补标后 import")
        results = []
        for it in judged:
            try:
                passed, reasons = self.replay(it.fields)
                results.append((it, passed, reasons))
            except Exception as exc:
                results.append((it, None, [f"ERROR({type(exc).__name__})"]))
        m = score(items, results)
        report = render_report(self._ver(), m, lstats)
        out_path = ""
        if self.report_dir:
            d = Path(self.report_dir)
            d.mkdir(parents=True, exist_ok=True)
            stamp = datetime.now().strftime("%Y-%m-%d")
            out_path = str(d / f"gate_eval_{stamp}.md")
            Path(out_path).write_text(report, encoding="utf-8")
        return {"version": self._ver(), "metrics": m, "gold_stats": lstats,
                "report": report, "report_path": out_path}


def evaluate(judge: Judge, gold_path: str | Path) -> Metrics:
    """一行跑评测（不落报告）。"""
    items, _ = load_gold(gold_path)
    results = []
    for it in items:
        if not it.judged:
            continue
        fn = getattr(judge, "replay", judge)
        passed, reasons = fn(it.fields)
        results.append((it, passed, reasons))
    return score(items, results)


def _fmt(x: float | None) -> str:
    return "n/a" if x is None else f"{x:.1%}"


def render_report(version: str, m: Metrics, lstats: dict, note: str = "") -> str:
    lines = [
        f"# 闸门校准报告 · version={version}", "",
        f"- 判定器版本 `{version}`（逻辑一改版本自动变；跨版本数字不可直接比）",
        f"- 金标注解析 {lstats['loaded']} 行"
        f"（坏行 {lstats['bad_json']} / 缺标题 {lstats['missing_title']}"
        f" / 非法 gold {lstats['bad_gold']}）",
        f"- 判定 {m.judged} 条 = select {m.select_n} + reject {m.reject_n}；"
        f"either {m.either_n} 条不计指标",
        f"- 口径：precision=放行者中金标 select 占比 · recall=金标 select 中放行占比"
        f" · accuracy=(正确收+正确拒)/判定数",
    ]
    if m.errors:
        lines.append(f"- 调用错误 {m.errors} 条（不计指标）")
    if note:
        lines.append(f"- {note}")
    lines += ["", "## 指标", "",
              f"- precision **{_fmt(m.precision)}**（正确收 {m.tp} / 误放 {m.fp}）",
              f"- recall **{_fmt(m.recall)}**（正确收 {m.tp} / 漏收 {m.fn}）",
              f"- accuracy **{_fmt(m.accuracy)}**", ""]

    if m.precision is None and m.select_n:
        lines.append("> ⚠️ precision n/a：判定器没放过任何条目。全拒闸门不是好闸门"
                     "——看 recall。")
        lines.append("")
    beh = m.behavioral_only
    if beh.tp + beh.fn:
        lines += [f"仅行为真值（act/feedback）：precision "
                  f"{_fmt(beh.tp / (beh.tp + beh.fp) if (beh.tp + beh.fp) else None)}"
                  f" · recall {_fmt(beh.tp / beh.select_n if beh.select_n else None)}"
                  f" · n={beh.judged}", ""]

    lines += ["## 分血统（ai/manual 弱标注不得与行为真值混读）", "",
              "| label_source | n | 正确收 | 漏收 | 正确拒 | 误放 |",
              "|---|---|---|---|---|---|"]
    for s in sorted(m.by_source):
        d = m.by_source[s]
        lines.append(f"| {s} | {d['n']} | {d['tp']} | {d['fn']} | {d['tn']} | {d['fp']} |")

    lines += ["", f"## 漏收（gold=select 被拒）共 {len(m.misses)} 条", ""]
    for rec, reasons in m.misses:
        lines.append(f"- {rec.case_id or '?'} [{rec.label_source or '?'}] "
                     f"{rec.title[:60]} ← {'; '.join(reasons)}")
    if m.miss_by_reason:
        lines += ["", "### 漏收按拒因类别", ""]
        for cat, n in m.miss_by_reason.most_common():
            lines.append(f"- {cat}: {n}")

    lines += ["", f"## 误放（gold=reject 被放行）共 {len(m.leaks)} 条", ""]
    for rec, reasons in m.leaks:
        lines.append(f"- {rec.case_id or '?'} [{rec.label_source or '?'}] "
                     f"{rec.title[:60]}")
    return "\n".join(lines) + "\n"