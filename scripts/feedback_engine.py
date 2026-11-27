"""
info-gap-radar · M7 主动探索层 ② 反馈牵引引擎（feedback_engine.py）

核心思想：反馈不是装饰，是探索方向的舵。
    报告尾部"标记有用/无用"不再只是记录，而是立即驱动系统行为：
    - 正反馈（有用/薅到了）→ 话题来源信源提权提速 + 关键词反向挖掘建议
    - 负反馈（噪声/过期）  → 相关信源降权降速（不删除，只降）
                             + 条目本身 welfare_status='已失效'（digest 死词闸沉 💀，
                               2026-09-26 修复：此前负反馈不杀条目，下轮榜单照常上榜）
    - 话题本身复核窗口提前 → 值得动手的东西明天再验证一遍

反向挖掘（关键）：
    正反馈话题标题里提取品牌/产品实体 → 若库里没有"该实体相关"的信源，
    输出"候选新信源建议"（含实体关键词），用户确认后用 add-source 落地。
    这 = 你点了一条，系统帮你找一片同类矿点。

安全原则：本模块只做"建议 + 提权/降权"，绝不自动新增信源（外链入库
涉及 SSRF/安全审核，留给用户确认）。落 t_audit_log 留痕。

零依赖，纯 stdlib。
"""

from __future__ import annotations

import json
import re
from datetime import datetime, timedelta, timezone

import novelty
from db import PROFILE_DEFAULT

POSITIVE = {"useful", "有用", "薅到了", "已领取"}
NEGATIVE = {"noise", "无关", "过期", "已失效", "骗局"}

PRIORITY_MAX, PRIORITY_MIN = 10, 1
INTERVAL_MIN = 60  # 最短 1 小时
SOURCE_COOLDOWN_MINUTES = 1440  # P2-7：连续 3 次负反馈的信源冷却间隔（1 天一爬）
# 2026-09-27 第五轮 TDD：负反馈 ×1.3 累积原无上限（真实事故：20447232min ≈ 39 年）。
# 封顶 30 天——再差的源也保留月度复测机会（结构性零转化由 rent/wool-audit 判 PAUSE）。
MAX_SOURCE_INTERVAL_MINUTES = 43200


def _source_noise_streak(conn, source_id: int) -> int:
    """该信源最近连续负反馈次数（按 t_feedback 主键倒序，遇任一正反馈即清零）。

    调用时机：当前这条负反馈已写入 t_feedback 之后——streak 含当前这条，
    因此 streak>=3 = 当前+此前 2 条连续负反馈。
    """
    rows = conn.execute(
        """
        SELECT f.feedback FROM t_feedback f
        JOIN t_topic_source_rel r ON r.topic_id = f.topic_id
        WHERE r.source_id = ? AND f.topic_id IS NOT NULL
        ORDER BY f.id DESC LIMIT 10
        """,
        (source_id,),
    ).fetchall()
    streak = 0
    for r in rows:
        fb = r["feedback"]
        if fb in NEGATIVE:
            streak += 1
        elif fb in POSITIVE:
            break
    return streak


def _now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _resolve_topic(conn, ref) -> dict | None:
    """按 id 或 legacy_id（t062）解析话题。"""
    if isinstance(ref, str) and ref.lower().startswith("t") and ref[1:].isdigit():
        row = conn.execute(
            "SELECT id, legacy_id, title FROM t_topic WHERE legacy_id=? AND deleted=0",
            (ref,),
        ).fetchone()
        if row:
            return dict(row)
        return None
    try:
        tid = int(ref)
    except (TypeError, ValueError):
        return None
    row = conn.execute(
        "SELECT id, legacy_id, title FROM t_topic WHERE id=? AND deleted=0", (tid,),
    ).fetchone()
    return dict(row) if row else None


#: 反馈来源标记（t_audit_log.actor）。2026-10-08 起拆分：
#: agent 自查此前与用户真反馈同写 'user'，导致「反馈闭环」检查被自评噪声掩盖
#: （实测近30天反馈 71 条、真实用户 2 条，doctor 仍输出 OK——ADR 0020 缺陷二）。
ACTOR_USER = "user"
ACTOR_AGENT = "agent"


def apply_feedback(conn, ref, feedback: str = "useful", reason: str | None = None,
                   actor: str = ACTOR_USER) -> dict:
    """对话题打反馈并驱动信源重排。返回影响报告。

    actor：来源标记，默认 'user'（CLI/聊天通道均为用户本人）。agent 自查路径
    必须显式传 ACTOR_AGENT，否则会伪装成用户认可、同时污染金标 feedback 血统。
    """
    topic = _resolve_topic(conn, ref)
    if not topic:
        raise ValueError(f"话题不存在: {ref}（支持 id 或 t062 形式）")
    if actor not in (ACTOR_USER, ACTOR_AGENT):
        raise ValueError(f"未知 actor: {actor}（只允许 {ACTOR_USER}/{ACTOR_AGENT}）")

    fb = feedback if feedback in POSITIVE | NEGATIVE else "useful"
    positive = fb in POSITIVE

    # 1. 落 t_feedback（保留原始写法 + 归一化）
    conn.execute(
        """
        INSERT INTO t_feedback (profile_id, topic_id, legacy_item_id, feedback, reason, recorded_at)
        VALUES (?,?,?,?,?,?)
        """,
        (PROFILE_DEFAULT, topic["id"], topic["legacy_id"], fb, reason, _now_iso()),
    )
    fid = conn.execute("SELECT last_insert_rowid() AS i").fetchone()["i"]

    # 2. 来源信源提权/降权
    sources = conn.execute(
        """
        SELECT DISTINCT s.id, s.name, s.priority, s.crawl_interval_minutes
        FROM t_topic_source_rel r JOIN t_source s ON s.id=r.source_id
        WHERE r.topic_id=?
        """,
        (topic["id"],),
    ).fetchall()
    touched = []
    for s in sources:
        sid, sname = s["id"], s["name"]
        if positive:
            new_p = min(s["priority"] + 1, PRIORITY_MAX)
            new_i = max(int((s["crawl_interval_minutes"] or 240) * 0.7), INTERVAL_MIN)
            note = ""
        else:
            new_p = max(s["priority"] - 1, PRIORITY_MIN)
            new_i = min(int((s["crawl_interval_minutes"] or 240) * 1.3),
                        MAX_SOURCE_INTERVAL_MINUTES)
            note = ""
            # P2-7 连续 3 次负反馈 → 自动冷却（审查："连续 3 次 ❌ 的类型自动黑名单"）
            if _source_noise_streak(conn, sid) >= 3:
                new_p = PRIORITY_MIN
                new_i = SOURCE_COOLDOWN_MINUTES
                note = "🚫 连续3次负反馈→自动冷却"
        conn.execute(
            "UPDATE t_source SET priority=?, crawl_interval_minutes=? WHERE id=?",
            (new_p, new_i, sid),
        )
        touched.append({"name": sname, "priority": new_p, "interval": new_i, "note": note})
        if note:
            conn.execute(
                """
                INSERT INTO t_audit_log (profile_id, actor, action, target_type, target_id, detail)
                VALUES (?, 'system', 'source_cooldown', 'source', ?, ?)
                """,
                (PROFILE_DEFAULT, str(sid),
                 json.dumps({"trigger": "consecutive_negative>=3", "interval_minutes": new_i},
                            ensure_ascii=False)),
            )

    # 3. 条目级沉底（负反馈专属）：条目本身置 welfare_status='已失效'，
    #    digest._welfare_mark 死词闸立即沉 💀。调研员核验闭环的落点——
    #    只降源不杀条目的话，死条目下轮榜单照常复活（#672 事故根因）。
    item_action = None
    if not positive:
        conn.execute(
            "UPDATE t_topic SET welfare_status='已失效' WHERE id=?", (topic["id"],)
        )
        item_action = "条目置已失效（榜单沉底）"

    # 4. 关键词反向挖掘建议（正反馈时）
    suggestions: list[str] = []
    if positive:
        ents = novelty.extract_entities(topic["title"])
        for e in ents:
            hit = conn.execute(
                "SELECT 1 FROM t_source WHERE profile_id=? AND deleted=0 AND name LIKE ? LIMIT 1",
                (PROFILE_DEFAULT, f"%{e}%"),
            ).fetchone()
            if not hit:
                suggestions.append(e)
        # 话题复核窗口提前到明天
        due = (datetime.now(timezone.utc) + timedelta(days=1)).strftime("%Y-%m-%dT%H:%M:%SZ")
        conn.execute("UPDATE t_topic SET next_verify_due=? WHERE id=?", (due, topic["id"]))

    # 5. 审计留痕（actor 落库，区分用户真反馈与 agent 自查）
    conn.execute(
        """
        INSERT INTO t_audit_log (profile_id, actor, action, target_type, target_id, detail)
        VALUES (?, ?, 'feedback', 'topic', ?, ?)
        """,
        (PROFILE_DEFAULT, actor, str(topic["id"]),
         json.dumps({"feedback": fb, "reason": reason, "sources": len(touched),
                     "suggestions": suggestions, "item_action": item_action},
                    ensure_ascii=False)),
    )
    conn.commit()

    return {
        "feedback_id": fid,
        "topic": topic["legacy_id"] or topic["id"],
        "title": topic["title"],
        "action": "提权提速" if positive else "降权降速",
        "item_action": item_action,
        "sources_touched": touched,
        "keyword_suggestions": suggestions,
    }
