"""
radar_engine.pipeline —— 编排：items → 闸门 → 蒸馏 → 轻评分 → 日报

阶段职责（specs/002 契约②）：每阶段独立可测、独立可换（注册表）。
v1 评分只做两件事（够日报排序用，三轴完整移植在 ADR 0016 全量评审）：
  urgency：deadline 越近越高（5→1 档，ADR 0013「快过期才值得马上动手」的领域无关形）
  amount_signal：蒸出金额/名额 +1（无则 0）
日报双层（ADR 0011 口径的引擎版）：当日新知按源分组 + 空日诚实一行。
"""
from __future__ import annotations

from datetime import datetime, timezone

from .distill import FourElementDistiller
from .gate import build_gate_chain
from .profile import gate_version, profile_id

_URGENCY_BANDS = ((1, 5.0), (3, 4.0), (7, 3.0), (30, 2.0))   # ≤天数 → urgency


def _days_until(iso: str | None) -> int | None:
    if not iso:
        return None
    try:
        dt = datetime.strptime(iso, "%Y-%m-%d").replace(tzinfo=timezone.utc)
    except ValueError:
        return None
    return (dt - datetime.now(timezone.utc)).days


def urgency_of(extract: dict) -> float:
    days = _days_until((extract.get("deadline") or {}).get("value"))
    if days is None:
        return 1.0
    for ceiling, score in _URGENCY_BANDS:
        if days <= ceiling:
            return score
    return 1.0


def run_pipeline(items: list[dict], profile: dict, conn=None) -> dict:
    """items（{title,url,summary,source_name,_raw_id?} 列表）→ 报告。

    conn 提供时：①按 profile 读 t_interaction 给条目挂回执标注并沉底已办/负回执
    ②digest 行序带 did N 锚（回执记账入口）。rejected 带拒因——与 gate-eval
    错例口径同源，评测台直接可吃。
    """
    chain = build_gate_chain(profile, conn=conn)
    distiller = FourElementDistiller(profile)
    passed: list[dict] = []
    rejected: list[dict] = []
    for it in items:
        ok, reasons = chain.judge(it)
        if not ok:
            rejected.append({"title": (it.get("title") or "")[:80],
                             "reasons": reasons})
            continue
        rec = dict(it)
        rec["extract"] = distiller.extract(it)
        rec["urgency"] = urgency_of(rec["extract"])
        rec["amount_signal"] = 1 if (rec["extract"]["amount"]["value"]) else 0
        rec["rank"] = rec["urgency"] + rec["amount_signal"]
        passed.append(rec)
    passed.sort(key=lambda r: (-r["rank"], r.get("source_name") or ""))
    gate_obs = {}
    for name, gate in getattr(chain, "_gates", []):
        for attr in ("errors", "fallbacks", "judged", "cache_hits"):
            v = getattr(gate, attr, None)
            if v:
                gate_obs[f"{name}.{attr}"] = v
    if conn:
        from . import act as act_layer
        act_layer.annotate(passed, conn, profile_id(profile))
        conn.commit()                 # 回执/判定缓存/日报行序统一提交点
    report = {
        "profile": profile_id(profile),
        "gate_version": chain.version(),
        "gate_obs": gate_obs,
        "passed": passed,
        "rejected": rejected,
        "digest": render_digest(passed, profile, with_anchor=bool(conn)),
    }
    return report


def render_digest(passed: list[dict], profile: dict,
                  with_anchor: bool = False) -> str:
    """日报：按信源分组；空日诚实一行（ADR 0011「不拿存货凑数」的引擎版）。

    with_anchor=True 时每行带 [did N] 锚——回执记账入口（act.did 按行号解析）。
    沉底条目（已办/负回执）带标记但不删除——诚实呈现。
    """
    seats = (profile.get("digest") or {}).get("seats") or {}
    act_label = seats.get("act_now", "该动手")
    board_label = seats.get("board", "累计总榜")
    today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    header = (f"# {profile['display_name']} · {today}\n\n"
              f"> {profile['mission']}\n"
              f"> gate_version=`{gate_version(profile)}`（词表一改版本自动变）\n")
    if not passed:
        return header + f"\n今天没有新的{profile['display_name'][2:]}条目——诚实空日，不拿存货凑数。\n"
    by_src: dict[str, list[dict]] = {}
    for rec in passed:
        by_src.setdefault(rec.get("source_name") or "未知源", []).append(rec)
    lines = [header.rstrip(), "", f"## 🔥 {act_label}（{len(passed)} 条，按紧迫度+金额排序）", ""]
    for i, rec in enumerate(passed, 1):
        ex = rec["extract"]
        amount = ex["amount"]["value"] or "—"
        deadline = ex["deadline"]["value"] or "—"
        how = ex["how"]["value"] or "待富化"
        mark_map = {"act": "✅", "save": "💾", "claim_fail": "❌",
                    "inapplicable": "🚫", "touch": "👀"}
        evs = rec.get("receipts") or []
        marks = "".join(sym for ev, sym in mark_map.items() if ev in evs)
        anchor = f"[did {i}] " if with_anchor else ""
        sink_tag = " · 已沉底" if rec.get("sunk") else ""
        lines.append(f"{i}. {anchor}**{ex['what']['value'] or rec.get('title', '')[:60]}**"
                     f"{(' · ' + marks) if marks else ''}{sink_tag}")
        lines.append(f"   - 额度：{amount} · 截止：{deadline} · 紧迫 {rec['urgency']:.0f}")
        lines.append(f"   - 怎么办：{how}")
        if rec.get("url"):
            lines.append(f"   - 出处：{rec['url']}")
    lines += ["", f"## 📜 {board_label}", "",
              f"本视图只报**当日**入库条目（{len(passed)} 条 / {len(by_src)} 源）；"
              "累计全景请跑 `--board`（ADR 0011 口径，引擎版随 ADR 0016 落地）。"]
    return "\n".join(lines) + "\n"
