"""
info-gap-radar · M7 主动探索层 ③ 信号扩散探测（diffusion.py）

核心思想（主动出击）：不等信源更新。一个高价值信号被捕获后，系统主动
扩散搜索半径，沿三个方向定向探测：

  同类主体 same_vendor : 同赛道（circle_code）的其他信源——信号出现在 A，
                         同类 B/C 很可能也有矿，只是还没被发现/没被抓全。
  同类渠道 same_channel: 该信号首发渠道（discovery_channel）里还有哪些信源
                         没被充分挖（从未抓 / 抓得老 / 连续失败）。
  上游供给 upstream    : 支撑该信号的平台/算力/工具链配套红利（关键词嗅探）。

输出 = 扩散探测清单（该去挖哪些信源 + 为什么）。可选 --enqueue 把待探测
信源入队 t_fetch_task（PENDING），由下一轮 scan 执行；默认只报告不自动动。

零依赖，纯 stdlib。
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

import channels
from db import PROFILE_DEFAULT

# 上游供给关键词（嗅探支撑性信源）
_UPSTREAM_KEYS = ["算力", "超算", "云", "平台", "API", "模型", "token", "Token", "GPU", "开发"]

# 候选信源返回上限
_SAME_VENDOR_LIMIT = 3
_SAME_CHANNEL_LIMIT = 2
_UPSTREAM_LIMIT = 2


def _is_signal(t: dict) -> bool:
    """高价值信号：主赛道 / 个人化≥4.0 / 新奇≥0.7。"""
    tags = t.get("farm_tags") or ""
    if "可多号" in tags and "可循环" in tags:
        return True
    if (t.get("personal_score") or 0) >= 4.0:
        return True
    if (t.get("novelty_score") or 0) >= 0.7:
        return True
    return False


def _candidates(conn, sql: str, params: tuple) -> list[dict]:
    return [dict(r) for r in conn.execute(sql, params).fetchall()]


def _probe_same_vendor(conn, circle_code: str) -> list[dict]:
    """同类主体：同赛道信源，优先未抓/低优先级的（新矿点）。"""
    if not circle_code or circle_code == "general":
        return []
    return _candidates(
        conn,
        """
        SELECT id, name, priority, last_crawl_at, consecutive_fail_count
        FROM t_source
        WHERE profile_id=? AND deleted=0 AND category_code=?
          AND source_type<>'MANUAL' AND status='ACTIVE'
        ORDER BY (last_crawl_at IS NULL) DESC, priority DESC, last_crawl_at ASC
        LIMIT ?
        """,
        (PROFILE_DEFAULT, circle_code, _SAME_VENDOR_LIMIT),
    )


def _probe_same_channel(conn, discovery_channel: str) -> list[dict]:
    """同类渠道：首发渠道里没被充分挖的信源（连败/老）。"""
    if not discovery_channel or discovery_channel in ("user_reported", "live_stream"):
        return []
    ch = discovery_channel
    if ch not in channels.CHANNEL_TAXONOMY:
        ch = "official_vendor"
    cutoff = (datetime.now(timezone.utc) - timedelta(days=3)).strftime("%Y-%m-%dT%H:%M:%SZ")
    return _candidates(
        conn,
        """
        SELECT id, name, priority, last_crawl_at, consecutive_fail_count
        FROM t_source
        WHERE profile_id=? AND deleted=0 AND channel_type=?
          AND source_type<>'MANUAL' AND status='ACTIVE'
          AND (last_crawl_at IS NULL OR last_crawl_at < ? OR consecutive_fail_count >= 2)
        ORDER BY consecutive_fail_count DESC, priority DESC
        LIMIT ?
        """,
        (PROFILE_DEFAULT, ch, cutoff, _SAME_CHANNEL_LIMIT),
    )


def _probe_upstream(conn) -> list[dict]:
    """上游供给：支撑性信源（算力/平台/云/API/模型）。"""
    where = " OR ".join("s.name LIKE ?" for _ in _UPSTREAM_KEYS)
    params: list = []
    for k in _UPSTREAM_KEYS:
        params.append(f"%{k}%")
    return _candidates(
        conn,
        f"""
        SELECT id, name, priority, last_crawl_at, consecutive_fail_count
        FROM t_source s
        WHERE s.profile_id=? AND s.deleted=0 AND s.source_type<>'MANUAL' AND s.status='ACTIVE'
          AND ({where})
        ORDER BY s.priority DESC, (s.last_crawl_at IS NULL) DESC
        LIMIT ?
        """,
        (PROFILE_DEFAULT, *params, _UPSTREAM_LIMIT),
    )


def run_diffusion(conn, ref: str | None = None, enqueue: bool = False, top: int = 5) -> dict:
    """扫描高价值信号，产出扩散探测清单。返回结构化结果。"""
    # 信号话题集
    if ref:
        if isinstance(ref, str) and ref.lower().startswith("t") and ref[1:].isdigit():
            topics = conn.execute(
                "SELECT id, legacy_id, title, circle_code, discovery_channel,"
                " farm_tags, personal_score, novelty_score FROM t_topic"
                " WHERE legacy_id=? AND deleted=0", (ref,)).fetchall()
        else:
            topics = conn.execute(
                "SELECT id, legacy_id, title, circle_code, discovery_channel,"
                " farm_tags, personal_score, novelty_score FROM t_topic"
                " WHERE id=? AND deleted=0", (int(ref),)).fetchall()
    else:
        topics = conn.execute(
            """
            SELECT id, legacy_id, title, circle_code, discovery_channel,
                   farm_tags, personal_score, novelty_score
            FROM t_topic
            WHERE profile_id=? AND deleted=0 AND status NOT IN ('MERGED','DISCARDED')
            ORDER BY COALESCE(personal_score, 0) DESC LIMIT ?
            """,
            (PROFILE_DEFAULT, top * 3),
        ).fetchall()

    signals = [dict(t) for t in topics if _is_signal(dict(t))]
    probes = []
    seen_sources: set[int] = set()
    for sig in signals[:top]:
        sv = _probe_same_vendor(conn, sig.get("circle_code"))
        sc = _probe_same_channel(conn, sig.get("discovery_channel"))
        up = _probe_upstream(conn)
        dirs = {"same_vendor": sv, "same_channel": sc, "upstream": up}
        flat = [(s["id"], s["name"], d) for d, lst in dirs.items() for s in lst]
        probes.append({
            "topic": sig.get("legacy_id") or sig.get("id"),
            "title": sig.get("title"),
            "personal": sig.get("personal_score"),
            "directions": dirs,
            "flat": flat,
        })
        for sid, _, _ in flat:
            seen_sources.add(sid)

    if enqueue:
        for pid in seen_sources:
            conn.execute(
                """
                INSERT INTO t_fetch_task (profile_id, source_id, task_type, status, trigger_type)
                VALUES (?,?,'CRAWL','PENDING','DIFFUSION')
                """,
                (PROFILE_DEFAULT, pid),
            )
        conn.commit()

    return {"signals": len(signals), "probes": probes, "enqueued": len(seen_sources) if enqueue else 0}


def main(ref: str | None = None, enqueue: bool = False, top: int = 5):
    from db import get_connection
    conn = get_connection()
    try:
        r = run_diffusion(conn, ref=ref, enqueue=enqueue, top=top)
    finally:
        conn.close()

    print("=" * 64)
    print("M7-③ 信号扩散探测（主动出击：一个信号 → 定向挖一片）")
    print("=" * 64)
    print(f"扫描到高价值信号 {r['signals']} 个（主赛道 / 个人化≥4.0 / 新奇≥0.7）")
    for p in r["probes"]:
        print(f"\n◆ {p['topic']} {p['title'][:38]}  个人化 {p['personal']}")
        print("  [同类主体] 同赛道未挖信源：")
        for s in p["directions"]["same_vendor"]:
            print(f"    · {s['name'][:30]:30} pr={s['priority']} last={s['last_crawl_at'] or '从未抓'}")
        print("  [同类渠道] 首发渠道待挖信源：")
        for s in p["directions"]["same_channel"]:
            print(f"    · {s['name'][:30]:30} fail={s['consecutive_fail_count']}")
        print("  [上游供给] 支撑性信源：")
        for s in p["directions"]["upstream"]:
            print(f"    · {s['name'][:30]:30} pr={s['priority']}")
    print(f"\n{'已入队 t_fetch_task ' + str(r['enqueued']) + ' 条，下一轮 scan 执行' if r['enqueued'] else '（未入队，仅报告；加 --enqueue 自动入队）'}")
