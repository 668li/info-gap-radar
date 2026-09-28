"""
scripts/scenario.py — L4 情景推演层（用户「AI 杠杆操作系统」手册落地）

把手册的 L4 工作流（提假设 → 挂互斥剧本 → 信号贴剧本标冲突/印证 → 月度复盘）
落成可查询系统。

设计要点（卡帕西 Verifiability）：
- 权重重算 `recompute_weights` 是纯函数，零 DB / 零 LLM 依赖，可单测锁定。
- 本层"情景推演"与 radar 自身 L4（探索闭环 / 自动发现新信源）是不同概念，勿混。
- 纯 stdlib；"自动标冲突/印证"需 LLM，本期不做内嵌，仅留 ref_* 字段与未来 auto-tag 钩子。
"""
from __future__ import annotations

from db import get_connection, PROFILE_DEFAULT

# confirm 给正分、conflict 给负分、neutral 不计
VERDICT_SCORE = {"confirm": 1.0, "conflict": -1.0, "neutral": 0.0}
VALID_VERDICTS = tuple(VERDICT_SCORE.keys())


# ---------- 纯函数（可单测，无 DB 依赖） ----------

def recompute_weights(verdicts: list[tuple[int | None, str]]) -> dict[int, float]:
    """由 ``(branch_id, verdict)`` 列表重算各互斥剧本权重，归一化到 [0,1] 且和为 1。

    - ``branch_id`` 为 None 的信号视为"贴在整个剧本层面"，只计数量、不参与分支权重。
    - confirm=+1 / conflict=-1 / neutral=0。
    - 某分支净分为负 → 截到 0（被打脸的剧本权重趋零，但不消失以避免除零）。
    - 所有分支正分合计为 0（无任何印证或全被打脸）→ 各分支均分（保留并行，等现实打分）。
    """
    scores: dict[int, float] = {}
    for bid, v in verdicts:
        if bid is None:
            continue
        scores[bid] = scores.get(bid, 0.0) + VERDICT_SCORE.get(v, 0.0)
    pos = {b: max(0.0, s) for b, s in scores.items()}
    total = sum(pos.values())
    if total <= 0:
        n = len(pos) or 1
        return {b: 1.0 / n for b in pos}
    return {b: s / total for b, s in pos.items()}


# ---------- DB 操作 ----------

def add_scenario(conn, title: str, thesis: str | None = None,
                 profile_id: str = PROFILE_DEFAULT) -> int:
    """建一个议题/未来剧本，返回 id。"""
    cur = conn.execute(
        "INSERT INTO t_scenario (profile_id, title, thesis) VALUES (?, ?, ?)",
        (profile_id, title, thesis),
    )
    conn.commit()
    return int(cur.lastrowid)


def add_branch(conn, scenario_id: int, label: str, position: str | None = None,
               profile_id: str = PROFILE_DEFAULT) -> int:
    """往剧本挂一个互斥剧本，返回 id。建完即时把各分支权重均分（保持并行，等现实打分）。"""
    cur = conn.execute(
        "INSERT INTO t_scenario_branch (scenario_id, profile_id, label, position) VALUES (?, ?, ?, ?)",
        (scenario_id, profile_id, label, position),
    )
    _apply_weights(conn, scenario_id, profile_id)
    conn.commit()
    return int(cur.lastrowid)


def tag_evidence(conn, scenario_id: int, verdict: str, *,
                branch_id: int | None = None, ref_kind: str = "manual",
                ref_id: str | None = None, signal_text: str | None = None,
                profile_id: str = PROFILE_DEFAULT) -> int:
    """把一条信号贴到剧本（可指定具体互斥分支），标 confirm/conflict/neutral。返回 evidence id。"""
    if verdict not in VERDICT_SCORE:
        raise ValueError(f"verdict 必须是 {list(VALID_VERDICTS)} 之一，收到 {verdict!r}")
    cur = conn.execute(
        "INSERT INTO t_scenario_evidence "
        "(scenario_id, branch_id, profile_id, ref_kind, ref_id, signal_text, verdict) "
        "VALUES (?, ?, ?, ?, ?, ?, ?)",
        (scenario_id, branch_id, profile_id, ref_kind, ref_id, signal_text, verdict),
    )
    _apply_weights(conn, scenario_id, profile_id)  # 贴标即重算并落库
    conn.commit()
    return int(cur.lastrowid)


def _evidence_verdicts(conn, scenario_id: int, profile_id: str) -> list[tuple[int | None, str]]:
    rows = conn.execute(
        "SELECT branch_id, verdict FROM t_scenario_evidence WHERE scenario_id=? AND profile_id=?",
        (scenario_id, profile_id),
    ).fetchall()
    return [(r["branch_id"], r["verdict"]) for r in rows]


def scenario_weights(conn, scenario_id: int, profile_id: str = PROFILE_DEFAULT) -> dict[int, float]:
    """返回该剧本各分支的当前权重（**所有现有分支都有 key**，无证据分支=0.0）。

    边界：仅部分分支有证据时，`recompute_weights` 只返回有证据分支——这里补全缺失分支为 0.0，
    避免 review/digest 渲染 KeyError。
    没有任何分支级证据（只有 scenario 级贴标）→ 在现有分支间均分，保持多剧本并行等现实打分。
    """
    bids = [b["id"] for b in _branches(conn, scenario_id, profile_id)]
    if not bids:
        return {}
    w = recompute_weights(_evidence_verdicts(conn, scenario_id, profile_id))
    if w:
        return {b: w.get(b, 0.0) for b in bids}
    return {b: 1.0 / len(bids) for b in bids}


def _apply_weights(conn, scenario_id: int, profile_id: str) -> None:
    """重算并写回：各分支权重 → t_scenario_branch.weight；剧本整体权重 → t_scenario.weight。"""
    weights = scenario_weights(conn, scenario_id, profile_id)
    for bid, w in weights.items():
        conn.execute("UPDATE t_scenario_branch SET weight=? WHERE id=?", (w, bid))
    # 剧本整体权重 = 证据丰度信号：有印证→趋 1，全冲突→趋 0，无证据→0.5（中性未定）
    rows = conn.execute(
        "SELECT verdict FROM t_scenario_evidence WHERE scenario_id=? AND profile_id=?",
        (scenario_id, profile_id),
    ).fetchall()
    n = len(rows)
    if n == 0:
        overall = 0.5
    else:
        net = sum(VERDICT_SCORE[r["verdict"]] for r in rows)
        overall = max(0.0, min(1.0, 0.5 + net / (2.0 * n)))
    conn.execute(
        "UPDATE t_scenario SET weight=?, updated_at=(strftime('%Y-%m-%dT%H:%M:%fZ','now')) WHERE id=?",
        (overall, scenario_id),
    )


def _branches(conn, scenario_id: int, profile_id: str) -> list[dict]:
    rows = conn.execute(
        "SELECT id, label, position, weight FROM t_scenario_branch "
        "WHERE scenario_id=? AND profile_id=? ORDER BY weight DESC",
        (scenario_id, profile_id),
    ).fetchall()
    return [dict(r) for r in rows]


def list_scenarios(conn, profile_id: str = PROFILE_DEFAULT, active_only: bool = False) -> list[dict]:
    """列剧本，附分支数 / 证据数。active_only 只看进行中。"""
    sql = (
        "SELECT s.id, s.title, s.thesis, s.status, s.weight, s.created_at, "
        "(SELECT COUNT(*) FROM t_scenario_branch b WHERE b.scenario_id=s.id) AS branches, "
        "(SELECT COUNT(*) FROM t_scenario_evidence e WHERE e.scenario_id=s.id) AS evidence "
        "FROM t_scenario s WHERE s.profile_id=?"
    )
    args: list = [profile_id]
    if active_only:
        sql += " AND s.status='active'"
    sql += " ORDER BY s.weight DESC, s.created_at DESC"
    return [dict(r) for r in conn.execute(sql, tuple(args)).fetchall()]


def review(conn, profile_id: str = PROFILE_DEFAULT) -> list[dict]:
    """月度复盘视图：每个 active 剧本 + 其各分支权重 + confirm/conflict 计数。"""
    out: list[dict] = []
    for s in list_scenarios(conn, profile_id, active_only=True):
        weights = scenario_weights(conn, s["id"], profile_id)
        branches = []
        for b in _branches(conn, s["id"], profile_id):
            c = conn.execute(
                "SELECT COUNT(*) n FROM t_scenario_evidence "
                "WHERE scenario_id=? AND branch_id=? AND verdict='confirm'",
                (s["id"], b["id"]),
            ).fetchone()["n"]
            cf = conn.execute(
                "SELECT COUNT(*) n FROM t_scenario_evidence "
                "WHERE scenario_id=? AND branch_id=? AND verdict='conflict'",
                (s["id"], b["id"]),
            ).fetchone()["n"]
            branches.append({
                "id": b["id"], "label": b["label"], "weight": weights.get(b["id"], 0.0),
                "confirm": c, "conflict": cf,
            })
        out.append({"scenario": s, "branches": branches})
    return out
