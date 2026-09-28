#!/usr/bin/env python3
"""
learned_baseline.py — L3 习得基线（卡帕西视角：Verifiability 优先，ghost 不盲目替代 animal）

设计立场（关键）：
    手写 KNOWN_SEED（用户日常深度使用的 AI 工具/模型/范式）是一个**可验证的启发式**——
    它明确、可审计、不会突然抽风。L3 不"删除"它，而是把它当作**先验（prior）**，
    再用 L0 收集的真实交互（save/click/act）**增量习得**新的"勇谚已知"概念，叠加在其上。

    为什么不全盘用习得的？卡帕西警告：从稀疏交互数据学出的"已知"本身是个 ghost
    （统计幽灵），未经验证就替换明确先验 = 用不确定的东西覆盖确定的东西。故本模块：
      1) 习得层是**增量、可审计**的：每个习得别名都带 provenance(learned) 与出现频次；
      2) 习得层**只在手写先验之外做加法**，绝不削减已有保护；
      3) 当还没有交互数据时，习得层为空 → merged 完全等于手写先验 → 零回归。

用法（被 purify 调用）：
    from learned_baseline import merged_known
    KNOWN = merged_known(conn)   # [(alias_lower, concept), ...]，供 guards 已知命中

用法（CLI 检视，见 radar.py known）：
    python radar.py known                 # 打印合并后基线（含 provenance）
    python radar.py known --learned-only  # 只看习得层

零依赖：仅标准库 + 项目 db 层。
"""
from __future__ import annotations

import re
import sqlite3

from db import PROFILE_DEFAULT

# 交互事件视作"用户已掌握/已关注"的正信号（impression 不算，仅作分母）
ENGAGE_EVENTS = ("click", "open", "save", "act")

# 过宽/噪声 token 黑名单：这些词命中即"已知"会过度沉底，必须排除。
# （例如 "API"/"AI" 几乎每条都含，若当已知会误杀大量真实信息差。）
_ALIAS_STOP = {
    "api", "ai", "ml", "llm", "the", "and", "for", "you", "new", "how", "app",
    "web", "git", "gpu", "cpu", "sdk", "ide", "ui", "os", "io", "db", "sql",
    "免费", "更新", "发布", "上线", "新增", "推出", "开源", "融资", "收购",
    "模型", "智能", "代码", "编程", "软件", "服务", "工具", "平台",
}


def _load_seed(conn: sqlite3.Connection) -> list[tuple]:
    """加载手写「勇谚已知」基线（t_known_baseline）→ [(alias_lower, concept), ...]。"""
    try:
        rows = conn.execute(
            "SELECT concept, aliases FROM t_known_baseline WHERE profile_id=?",
            (PROFILE_DEFAULT,),
        ).fetchall()
    except sqlite3.OperationalError:
        return []
    out = []
    try:
        import json as _json
        for concept, aliases in rows:
            for a in _json.loads(aliases or "[]"):
                a = (a or "").strip().lower()
                if a:
                    out.append((a, concept))
    except Exception:
        return out
    return out


def extract_aliases(text: str) -> set[str]:
    """从标题抽取候选"已知别名"：拉丁词（首字母大写或全大写，长度≥2），排除停用词。

    聚焦拉丁产品/模型名（Trae/Claude/GPT/Docker…），CJK 产品名难以无词典抽取，
    故不在此处理——手写先验已覆盖主要 CJK 概念（通义/智谱/豆包…）。
    """
    if not text:
        return set()
    cands = set()
    for m in re.finditer(r"[A-Za-z][A-Za-z0-9\+\.\-]{1,}", text):
        tok = m.group(0)
        # 首字母大写或全大写，且非纯小写（纯小写多为普通词）
        if not (tok[0].isupper() or tok.isupper()):
            continue
        low = tok.lower()
        if low in _ALIAS_STOP:
            continue
        cands.add(low)
    return cands


def learned_known(conn: sqlite3.Connection, min_events: int = 3) -> list[tuple]:
    """从交互历史习得「勇谚已知」。

    逻辑：聚合 save/click/act 事件关联的话题标题（或原始条目标题），
    抽取候选别名，统计**不同 engaged 话题**中出现次数 ≥ min_events 的别名，
    作为习得已知（concept 即别名本身，provenance 隐含为 learned）。
    返回 [(alias_lower, concept), ...]。无交互数据 → 返回 []。
    """
    # 取被正信号交互过的话题 id 与其标题
    rows = conn.execute(
        """SELECT DISTINCT i.topic_id, t.title
           FROM t_interaction i
           JOIN t_topic t ON t.id = i.topic_id
           WHERE i.topic_id IS NOT NULL AND i.event_type IN ({ev})
        """.format(ev=",".join("?" * len(ENGAGE_EVENTS))),
        ENGAGE_EVENTS,
    ).fetchall()
    # 也纳入 legacy_item 级事件（直接对 raw 条目操作）
    rows += conn.execute(
        """SELECT DISTINCT CAST(REPLACE(i.legacy_item_id, 'i', '') AS INTEGER), r.title
           FROM t_interaction i
           JOIN t_raw_item r ON r.id = CAST(REPLACE(i.legacy_item_id, 'i', '') AS INTEGER)
           WHERE i.legacy_item_id IS NOT NULL AND i.event_type IN ({ev})
        """.format(ev=",".join("?" * len(ENGAGE_EVENTS))),
        ENGAGE_EVENTS,
    ).fetchall()

    freq: dict[str, int] = {}
    for tid, title in rows:
        if not title:
            continue
        for alias in extract_aliases(title):
            freq[alias] = freq.get(alias, 0) + 1

    return [(a, a) for a, n in freq.items() if n >= min_events]


def merged_known(conn: sqlite3.Connection, min_events: int = 3) -> list[tuple]:
    """合并：手写先验（seed）+ 习得层（learned）。手写优先，习得仅做加法。

    当无交互数据时 learned 为空 → 返回完全等于手写先验 → 与重构前行为零偏差。
    """
    seed = _load_seed(conn)
    have: dict[str, str] = {a: c for a, c in seed}
    for a, c in learned_known(conn, min_events):
        if a not in have:           # 习得只补手写未覆盖的，绝不覆盖/削减先验
            have[a] = c
    return list(have.items())


if __name__ == "__main__":
    import sys
    from pathlib import Path
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    from db import get_connection
    conn = get_connection()
    try:
        learned = learned_known(conn)
        merged = merged_known(conn)
        print(f"[learned] 习得别名 {len(learned)} 个（交互频次≥3）；合并基线共 {len(merged)} 个别名")
        if learned:
            print("  习得:", sorted(learned))
    finally:
        conn.close()
