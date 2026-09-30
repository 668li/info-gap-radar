"""
info-gap-radar · L0 可验证奖励收集层（卡帕西视角优化）

核心思想（Verifiability 框架）：
    系统评分长期卡在 Software 1.0，因为"对勇谚有用"这件事**不可自动验证**，
    只能靠人工愤怒来修正。本层把勇谚对条目的**真实动作**落成客观事件，
    构成可验证奖励信号（verifiable reward）：

      impression : 条目在报告中曝光（purify 自动记录，作分母）
      click/open : 点开 / 展开
      save       : 收藏（客观正信号）
      act        : 实操 / 动手（最强正信号）
      dismiss    : 划走 / 标无关（负信号）
      claim_fail : 领取失败（❌ 回执：真负样本，校准台定向硬负样本燃料，ADR 0009）
      inapplicable: 不适用（🚫 回执：是羊毛但与我无关，ADR 0009）
      touch      : 仅触达（👀 回执：看过未动作 = 未观测，无奖励语义，ADR 0009）

这些事件**不直接改当前评分**（避免未经验证就动核心），仅作统计，
为未来 RLVR 式闭环（L1/L3）积累数据地基。

零依赖，纯 stdlib。
"""
from __future__ import annotations

import sqlite3

from db import PROFILE_DEFAULT

EVENT_TYPES = ("impression", "click", "open", "save", "act", "dismiss",
               "claim_fail", "inapplicable", "touch")
POSITIVE_EVENTS = {"click", "open", "save", "act"}
NEGATIVE_EVENTS = {"dismiss", "claim_fail", "inapplicable"}

# 未来接入评分时的奖励权重（M0 仅统计，不消费）；impression 作分母不计分。
# touch=0.0 是有意设计：未观测不是负样本（2026-09-29 用户拍板，把它当负样本
# 训练是毒药），只作无偏抽样留痕。ADR 0009 四态回执。
REWARD = {
    "impression": 0.0,
    "click": 0.3,
    "open": 0.2,
    "save": 1.0,
    "act": 1.0,
    "dismiss": -1.0,
    "claim_fail": -1.0,
    "inapplicable": -0.5,
    "touch": 0.0,
}


def _resolve(conn, ref) -> tuple[int | None, str | None]:
    """ref → (topic_id, legacy_item_id)。支持 t062 / 整数 topic_id / 整数 raw_item id。"""
    # 1) 话题（复用 feedback_engine 的解析，避免重复实现）
    try:
        from feedback_engine import _resolve_topic  # noqa: WPS433 (lazy import 防环)
        t = _resolve_topic(conn, ref)
        if t:
            return t["id"], t["legacy_id"]
    except Exception:
        pass
    # 2) 原始条目 id（支持 i1234 / 1234 形式）——经 t_topic_source_rel 反查话题。
    #    注意 t_raw_item 无 topic_id 列（话题关联只在关系表）：旧实现按不存在的
    #    列查询必然 OperationalError——act 链路第 4 处断链，2026-09-29 P0 修复。
    try:
        rid = int(str(ref).lstrip("iI"))
    except (TypeError, ValueError):
        return None, None
    try:
        row = conn.execute(
            """SELECT r.topic_id FROM t_topic_source_rel r
               WHERE r.raw_item_id=? AND r.topic_id IS NOT NULL
               ORDER BY r.topic_id LIMIT 1""",
            (rid,),
        ).fetchone()
    except sqlite3.Error:
        return None, None
    if row:
        return row["topic_id"], f"i{rid}"
    return None, None


def record_event(conn, ref, event_type: str, reason: str | None = None) -> dict:
    """记录一条交互事件。ref 解析不到则抛 ValueError。"""
    if event_type not in EVENT_TYPES:
        raise ValueError(f"未知事件类型: {event_type}（可选: {', '.join(EVENT_TYPES)}）")
    tid, legacy = _resolve(conn, ref)
    if tid is None and legacy is None:
        raise ValueError(f"无法解析引用: {ref}（支持 t062 / topic_id / raw_item_id）")
    conn.execute(
        """INSERT INTO t_interaction (profile_id, topic_id, legacy_item_id, event_type, reason)
           VALUES (?,?,?,?,?)""",
        (PROFILE_DEFAULT, tid, legacy, event_type, reason),
    )
    conn.commit()
    return {"topic_id": tid, "legacy_item_id": legacy, "event": event_type}


def log_impressions(conn, items: list[tuple]) -> int:
    """批量记录 impression 事件。items = [(topic_id, legacy_item_id), ...]。返回插入条数。"""
    n = 0
    for tid, legacy in items:
        conn.execute(
            """INSERT INTO t_interaction (profile_id, topic_id, legacy_item_id, event_type)
               VALUES (?,?,?, 'impression')""",
            (PROFILE_DEFAULT, tid, legacy),
        )
        n += 1
    if n:
        conn.commit()
    return n


def aggregate(conn, top_n: int = 15, by: str = "topic") -> list[dict]:
    """聚合可验证奖励信号。by='topic' 或 'source'。COUNT(DISTINCT topic_id) 防多源重复计数。"""
    if by == "source":
        rows = conn.execute(
            """SELECT s.name,
                      COUNT(DISTINCT CASE WHEN i.event_type='impression' THEN i.topic_id END) AS imp,
                      COUNT(DISTINCT CASE WHEN i.event_type IN ('save','act') THEN i.topic_id END) AS pos,
                      COUNT(DISTINCT CASE WHEN i.event_type IN ('dismiss','claim_fail','inapplicable')
                                          THEN i.topic_id END) AS neg
               FROM t_interaction i
               JOIN t_topic_source_rel r ON r.topic_id = i.topic_id
               JOIN t_source s ON s.id = r.source_id
               WHERE i.topic_id IS NOT NULL
               GROUP BY s.id ORDER BY pos DESC, imp DESC LIMIT ?""",
            (top_n,),
        ).fetchall()
    else:
        rows = conn.execute(
            """SELECT t.legacy_id, t.title,
                      SUM(CASE WHEN i.event_type='impression' THEN 1 ELSE 0 END) AS imp,
                      SUM(CASE WHEN i.event_type IN ('save','act') THEN 1 ELSE 0 END) AS pos,
                      SUM(CASE WHEN i.event_type IN ('dismiss','claim_fail','inapplicable')
                               THEN 1 ELSE 0 END) AS neg
               FROM t_interaction i
               JOIN t_topic t ON t.id = i.topic_id
               WHERE i.topic_id IS NOT NULL
               GROUP BY i.topic_id ORDER BY pos DESC, imp DESC LIMIT ?""",
            (top_n,),
        ).fetchall()
    return [dict(r) for r in rows]
