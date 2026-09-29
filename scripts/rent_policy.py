#!/usr/bin/env python3
"""
rent_policy.py — 源交租金策略（对抗式分析第 3 刀）

第一性原理（芒格"葡萄干法则" + 卡帕西可验证性）：
    系统把最多工程量砸在"接更多源"，但从不问"这个源还在不在交租"。
    一个信源必须持续产出对勇谚有用的东西（福利 / S级 / A级），才配占用抓取预算。
    连续 grace_days 天"零交租"的 ACTIVE 信源 → 自动 PAUSE（不删、可手动复活）。

设计取舍（安全优先）：
    - 只跟踪、不滥杀：purify 只负责记录 last_rent_paid（被动）；本模块只"评估+执行 PAUSE"。
    - 豁免从未交租(NULL)的源：避免首跑把刚接入/从未热身的源误杀。只有当一个源
      至少交过一次租、之后又沉默超过宽限期，才判定为"真死"。
    - 仅 ACTIVE→PAUSED 单向降权；绝不动已 PAUSED/归档源，留痕迹到 t_audit_log。
    - 默认 dry-run 预览，必须显式 --apply 才真 PAUSE（给用户 veto 机会）。

零依赖 stdlib。
"""
from __future__ import annotations

from datetime import date

from db import PROFILE_DEFAULT


def _days_since(iso_date: str | None, today: date) -> int:
    """距今天数；NULL → 9999（豁免）。兼容 datetime/date 字符串（取前 10 位）。"""
    if not iso_date:
        return 9999
    try:
        return (today - date.fromisoformat(str(iso_date)[:10])).days
    except ValueError:
        return 9999


# 假源提前 PAUSE 阈值（2026-09-29 P1 核验反哺）：核验是真值回流，fake 占比
# 高的源在"零交租宽限期"之前就该停——它不是没产出，是在产假货。
FAKE_MIN_COUNT = 3
FAKE_MIN_RATIO = 0.5


def evaluate(conn, grace_days: int = 14) -> list[dict]:
    """评估应交租（待 PAUSE）的 ACTIVE 信源。只读，不修改。

    两类候选：
    - 零交租：至少交过一次租、之后沉默超 grace_days（原判定，NULL 豁免防误杀）。
    - 假货源（2026-09-29 P1 核验反哺）：核验计数 fake ≥ FAKE_MIN_COUNT 且
      fake/(ok+fake) > FAKE_MIN_RATIO——不豁免 last_rent_paid（假货不因热身期
      免检），reason 字段区分两类，审计留痕各归其位。
    """
    today = date.today()
    rows = conn.execute(
        """SELECT id, name, channel_type, priority, last_rent_paid, created_at,
                  verified_ok_count, verified_fake_count
           FROM t_source WHERE profile_id=? AND status='ACTIVE'""",
        (PROFILE_DEFAULT,),
    ).fetchall()
    out: list[dict] = []
    for sid, name, ch, prio, lrp, created, v_ok, v_fake in rows:
        v_ok = v_ok or 0
        v_fake = v_fake or 0
        if v_fake >= FAKE_MIN_COUNT and v_fake > FAKE_MIN_RATIO * (v_ok + v_fake):
            out.append(dict(
                id=sid, name=name, channel_type=ch, priority=prio,
                last_rent_paid=lrp, age_days=_days_since(lrp, today),
                reason=f"假货源：核验 {v_fake} 假 / {v_ok} 真（fake 占比超阈值）",
            ))
            continue
        if lrp is None:
            continue  # 从未交租 → 豁免（防首跑误杀）
        age = _days_since(lrp, today)
        if age > grace_days:
            out.append(dict(
                id=sid, name=name, channel_type=ch, priority=prio,
                last_rent_paid=lrp, age_days=age,
                reason=f"零交租：距上次产出 {age} 天（宽限 {grace_days} 天）",
            ))
    out.sort(key=lambda x: -x["age_days"])
    return out


def apply_pause(conn, ids: list[int], reasons: dict | None = None) -> int:
    """将候选信源（仅 ACTIVE）置 PAUSED，并写审计留痕。返回暂停条数。

    reasons: id → 候选理由（零交租/假货源），随审计留痕；缺省用零交租文案。
    """
    if not ids:
        return 0
    n = 0
    for sid in ids:
        cur = conn.execute(
            "UPDATE t_source SET status='PAUSED' WHERE id=? AND status='ACTIVE'", (sid,)
        )
        if cur.rowcount:
            n += 1
            detail = (reasons or {}).get(sid) or "连续多日未交付福利/S/A 租金，自动 PAUSE"
            conn.execute(
                """INSERT INTO t_audit_log (profile_id, actor, action, target_type, target_id, detail)
                   VALUES (?, 'system', 'rent_pause', 'source', ?, ?)""",
                (PROFILE_DEFAULT, str(sid), detail),
            )
    conn.commit()
    return n
