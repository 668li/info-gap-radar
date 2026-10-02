#!/usr/bin/env python3
"""
rent_policy.py — 源交租金**建议**（对抗式分析第 3 刀；ADR 0012 降级为 advisory）

第一性原理（芒格"葡萄干法则" + 卡帕西可验证性）：
    系统把最多工程量砸在"接更多源"，但从不问"这个源还在不在交租"。
    一个信源应该持续产出对勇谚有用的东西（福利 / S级 / A级），才配占用抓取预算。
    连续 grace_days 天"零交租"的 ACTIVE 信源 → 值得人工看一眼。

⚠️ ADR 0012 把它从执行者降级为顾问（本模块**不再写 t_source.status**）。

降级原因（一句话）：它的输入字段在自动化流程里从不写入，所以它测的不是信源
健康，是一个冻结的时间戳。last_rent_paid 的唯一写入点在 purify.run() 内
（purify.py:662），而 purify.run() 全仓唯一调用点是 radar.py:443 的手动 CLI
子命令——自动心跳 scheduled_heartbeat.ps1 的 7 条命令（pipeline / doctor /
enrich-welfare / digest --search / scan --respect-interval / act-inbox）
无一经过它，digest 走的是 purify.build_translation() 而非 run()。

实测后果（2026-09-30T03:38:02Z 的 25 次 rent_pause）：判据写「距上次产出
44 天」，而这 25 个源近 30 天实际产出 303–1662 条；被误杀的包含全库独占
话题率最高的 542 少数派(0.79) / 540 Lobsters(0.75) / 544 V2EX(0.72) /
541 V2EX热门(0.70) / 539 ProductHunt(0.69)。不可逆的降权权收归
source_health（结构性信号），复活通道见 source_health.revive()。

判据本身保留——"核验 5 假/0 真"那条是有效的（828 被它正确判停）。
只是它不该由自己单方面拍板不可逆的 PAUSE。advisory 结论写 t_audit_log
（action='rent_advice' / actor='advisory'），供人工复核与看板消费。

设计取舍：
    - 只跟踪、不滥杀：last_rent_paid 由 purify 记录（被动）；本模块只评估 + 留痕。
    - 豁免从未交租(NULL)的源：避免首跑把刚接入/从未热身的源误判。
    - 绝不改 status：PAUSE 由 source_health 依据可实测的结构信号决定。

零依赖 stdlib。
"""
from __future__ import annotations

from datetime import date

from db import PROFILE_DEFAULT

# advisory 留痕的审计动作与 actor（ADR 0012）
RENT_ADVICE_ACTION = "rent_advice"
RENT_ADVICE_ACTOR = "advisory"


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
    """评估值得关注的 ACTIVE 信源（只读，不修改任何 t_source 字段）。

    两类候选：
    - 零交租：至少交过一次租、之后沉默超 grace_days（NULL 豁免防误杀）。
    - 假货源（2026-09-29 P1 核验反哺）：核验计数 fake ≥ FAKE_MIN_COUNT 且
      fake/(ok+fake) > FAKE_MIN_RATIO——不豁免 last_rent_paid（假货不因热身期
      免检），reason 字段区分两类，审计留痕各归其位。

    ⚠️ 零交租这条判据的输入 last_rent_paid 在自动化里不刷新（见模块 docstring），
    所以它报的 age_days 是「距上次手动跑 purify 的天数」，不是「距上次产出的天数」。
    假货源那条不依赖 last_rent_paid，仍然可信。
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


def log_advice(conn, cands: list[dict], dry_run: bool = False) -> int:
    """把评估结论写 t_audit_log 留痕，**不改 t_source.status**。返回留痕条数。

    ADR 0012 阶段 1.3 替换了原来的 apply_pause()：那份实现会执行
    `UPDATE t_source SET status='PAUSED'`，是不可逆降权，而判据的输入
    （last_rent_paid）在自动化流程里不刷新。2026-09-30 实战中它一次性 PAUSE
    了 25 个源，其中 5 个是全库独占话题率最高的源，而它们近 30 天仍在大量产出。

    现改为：结论照算、照留痕（action='rent_advice' / actor='advisory'），
    是否降权由人工或 source_health 的结构性信号决定。要真 PAUSE 用
    `radar.py source-health`（结构信号）或显式 `radar.py source-mode` 调整。

    cands: evaluate() 的返回项（需含 id / name / reason）。
    """
    if not cands:
        return 0
    if not dry_run:
        for c in cands:
            conn.execute(
                """INSERT INTO t_audit_log (profile_id, actor, action, target_type, target_id, detail)
                   VALUES (?, ?, ?, 'source', ?, ?)""",
                (PROFILE_DEFAULT, RENT_ADVICE_ACTOR, RENT_ADVICE_ACTION,
                 str(c["id"]),
                 f"建议关注（未改状态）：{c['name']} — {c.get('reason', '')}"),
            )
        conn.commit()
    return len(cands)

