"""
radar_engine.act —— 行动回执层（specs/002 契约⑥；调研判定：全市场零先例之二）

复用主仓已验证资产（保真移植，specs/002 契约②）：
  - scripts/interaction.py 的 EVENT_TYPES / POSITIVE_EVENTS / NEGATIVE_EVENTS /
    REWARD 权重表（**touch=0.0 是有意设计：未观测≠负样本**，2026-09-29 拍板）
  - scripts/act_inbox.py 的行级幂等协议（reason 前缀查重）
  - legacy_item_id="i<raw_id>" 是既有约定（interaction._resolve 同款）——
    引擎条目未成话题时也能挂回执，主管线 entity 跑通后自动升到 topic 维度

与主仓的两处刻意差异（都不动主仓一行）：
  1. 直插 t_interaction 且 **profile_id 来自 profile**（interaction.record_event
     硬编码 'default' 且 ref 解析不到就抛——引擎条目独立成域，不能炸）
  2. 沉底效果先在**引擎自身日报**生效（rank 层消费本 profile 回执）；
     主管线 t_feedback→priority 的负反馈双写通道是羊毛域闭环，不在引擎 v1 范围
"""
from __future__ import annotations

import json
from datetime import datetime, timezone

import sys
from pathlib import Path

_REPO_ROOT = Path(__file__).resolve().parent.parent.parent
for _p in (str(_REPO_ROOT / "scripts"),):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import interaction  # noqa: E402  （枚举与 REWARD 权重表唯一真源）

#: 引擎默认回执符号→事件（profile.act.marks 可覆写；与 act_inbox.MARK_EVENTS 同形）
DEFAULT_MARKS = {"✅": "act", "❌": "claim_fail", "🚫": "inapplicable",
                 "👀": "touch", "💾": "save"}
#: 沉底事件集：已办与负回执都沉（👀 touch 永不沉——未观测不是负样本）
SINK_EVENTS = frozenset({"act", "save", "dismiss", "claim_fail", "inapplicable"})


def record(conn, profile_id: str, item_key: str, event: str,
           reason: str) -> dict:
    """记录一条回执（幂等）。item_key = "i<raw_id>"（legacy 约定）或 "t<topic_id>"。

    幂等协议（act_inbox 同款）：同 reason 前缀（base 或 base|备注）只记一次。
    事件类型用 interaction.EVENT_TYPES 校验；枚举与 REWARD 唯一真源在主仓。
    """
    if event not in interaction.EVENT_TYPES:
        raise ValueError(f"未知事件类型: {event}（可选: {', '.join(interaction.EVENT_TYPES)}）")
    dup = conn.execute(
        "SELECT 1 FROM t_interaction WHERE profile_id=? AND (reason=? OR substr(reason,1,?)=?)",
        (profile_id, reason, len(reason), reason)).fetchone()
    if dup:
        return {"recorded": False, "event": event, "reason": reason}
    legacy = item_key if item_key.startswith("i") else None
    topic_id = int(item_key[1:]) if item_key.startswith("t") else None
    conn.execute(
        """INSERT INTO t_interaction (profile_id, topic_id, legacy_item_id, event_type, reason)
           VALUES (?,?,?,?,?)""",
        (profile_id, topic_id, legacy, event, reason))
    conn.commit()
    return {"recorded": True, "event": event, "reason": reason}


def receipts_for(conn, profile_id: str, item_keys: list[str]) -> dict[str, list[str]]:
    """批量查回执：item_key → 已发生的事件列表（日报标注与沉底用）。"""
    out: dict[str, list[str]] = {}
    for key in item_keys:
        rows = conn.execute(
            "SELECT event_type FROM t_interaction WHERE profile_id=? AND legacy_item_id=?",
            (profile_id, key)).fetchall()
        if rows:
            out[key] = [r["event_type"] for r in rows]
    return out


def annotate(passed: list[dict], conn, profile_id: str) -> list[dict]:
    """给当日通过条目挂回执标注并计算沉底（原地修改，返回同列表）。

    rank 修正：沉底条目统一排到最后（保序），其余不动——主榜仍按紧迫度，
    已办/负回执不删（诚实呈现）但不再占据注意力。
    """
    keys = [f"i{it['_raw_id']}" for it in passed if it.get("_raw_id")]
    got = receipts_for(conn, profile_id, keys) if keys else {}
    fresh, sunk = [], []
    for it in passed:
        key = f"i{it['_raw_id']}" if it.get("_raw_id") else None
        evs = got.get(key, [])
        it["receipts"] = evs
        it["sunk"] = any(e in SINK_EVENTS for e in evs)
        (sunk if it["sunk"] else fresh).append(it)
    passed[:] = fresh + sunk
    return passed


def save_day_map(conn, profile_id: str, date: str, passed: list[dict]) -> None:
    """当日日报行序持久化（did N 的锚）——t_runtime_config，键含日期。"""
    lines = [{"n": i, "raw_id": it.get("_raw_id"),
              "title": (it.get("title") or "")[:80], "sunk": it.get("sunk", False)}
             for i, it in enumerate(passed, 1)]
    from db import set_config   # 复用主仓运行时配置读写（幂等 upsert）
    set_config(conn, f"engine_digest_lines:{profile_id}:{date}",
               json.dumps(lines, ensure_ascii=False), profile_id)


def did(conn, profile_id: str, n: int, date: str | None = None) -> dict:
    """did N：按当日引擎日报行序记 act 回执（radar.py did N 的引擎版）。"""
    from db import get_config
    date = date or datetime.now(timezone.utc).strftime("%Y-%m-%d")
    raw = get_config(conn, f"engine_digest_lines:{profile_id}:{date}", profile_id)
    if not raw:
        raise ValueError(f"{date} 无引擎日报行序记录（先跑 digest 模式）")
    lines = json.loads(raw)
    hit = next((l for l in lines if l["n"] == n), None)
    if not hit:
        raise ValueError(f"行 {n} 不存在（当日共 {len(lines)} 行）")
    reason = f"engine:{profile_id}:{date}#{n}"
    out = record(conn, profile_id, f"i{hit['raw_id']}", "act", reason)
    return {"n": n, "title": hit["title"], **out}
