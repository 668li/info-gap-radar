"""
info-gap-radar · 手动 ingest 通道（M6 盲区补齐）

`user_reported`（微信朋友圈等用户主动报告）与 `live_stream`（直播秒杀）无法被 fetcher 自动抓取，
是红队测出的硬盲区。本模块提供人工投喂入口：把一条用户发现的提示写入 t_raw_item，
复用既有 entity → score → report 管线，并可把它提升为话题，使其出现在报告里。

`ai_search`（AI 主动搜索突破）是 M7 主动探索的补充：AI 用自己的搜索能力发现
"尚未被算法推给用户"的新信息差（新活动/新上线/新跨界），批量注入系统。
它同样是手动 ingest 通道（无自动源），但与 user_reported 的区别是来源为 AI 搜索而非用户投喂。

设计要点：
- 三条「哨兵源」`manual://user_reported` / `manual://live_stream` / `manual://ai_search`，
  source_type='MANUAL'、status='MANUAL'，fetcher 永不自动抓取（crawl_source 提前返回，run_scan 也排除 MANUAL）。
- ingest 幂等：content_hash 去重；同标题话题精确匹配则关联，否则新建。
- 默认自动跑 score + report，使手动提示即时可见。

零依赖：仅标准库（sqlite3 / hashlib / datetime）。
"""

from __future__ import annotations

import hashlib
import json
from datetime import datetime, timezone

from db import DEFAULT_DB_PATH, get_connection, PROFILE_DEFAULT
import entity
import guards
import persona
import score
import report


# 手动渠道 → 话题圈层（让 query --circle 可过滤）
CHANNEL_TO_CIRCLE = {
    "user_reported": "manual_user_report",
    "live_stream": "manual_live_stream",
    "ai_search": "manual_ai_search",
}

# 手动渠道 → (哨兵 biz_url, 显示名)
SENTINELS = {
    "user_reported": ("manual://user_reported", "用户主动报告(手动通道)"),
    "live_stream": ("manual://live_stream", "直播秒杀(手动通道)"),
    "ai_search": ("manual://ai_search", "AI主动搜索突破(手动通道)"),
}

VALID_CHANNELS = set(SENTINELS.keys())


def _now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def ensure_sentinels(conn) -> None:
    """幂等创建两条手动哨兵源（status=MANUAL，永不被自动扫描）。"""
    for ch, (url, name) in SENTINELS.items():
        conn.execute(
            """
            INSERT OR IGNORE INTO t_source
              (profile_id, name, biz_url, source_type, circle_code, category_code,
               channel_type, frequency, crawl_interval_minutes, priority, status)
            VALUES (?,?,?, 'MANUAL', 'general', ?, ?, 'daily', 1440, 1, 'MANUAL')
            """,
            (PROFILE_DEFAULT, name, url, ch + "_welfare", ch),
        )
    conn.commit()


def _sentinel_id(conn, channel: str) -> int:
    ensure_sentinels(conn)
    row = conn.execute(
        "SELECT id FROM t_source WHERE profile_id=? AND biz_url=?",
        (PROFILE_DEFAULT, SENTINELS[channel][0]),
    ).fetchone()
    return int(row["id"]) if row else 0


def ingest(conn, text: str, url: str | None = None, channel: str = "user_reported",
           title: str | None = None, process: bool = True, task_id: int | None = None) -> dict:
    """人工投喂一条信息差。

    流程：确保哨兵源 → 写 t_raw_item（content_hash 去重）→ 提升/关联话题 → 可选 entity+score+report。
    task_id 提供时（AI 搜索编排回填），回填后自动 complete_task 并按 yield 调整探索方向权重。
    返回 {raw_id, topic_id, created_topic, channel}。
    """
    if channel not in VALID_CHANNELS:
        raise ValueError(f"未知手动渠道: {channel}（可选: {sorted(VALID_CHANNELS)}）")
    text = (text or "").strip()
    if not text:
        raise ValueError("投喂文本不能为空")

    sid = _sentinel_id(conn, channel)
    title = (title or text[:60]).strip()
    raw_url = url or SENTINELS[channel][0]
    h = hashlib.sha256(f"{title}|{raw_url}".encode("utf-8")).hexdigest()

    # 直达链接：仅 http/https 真实链接才写入 t_topic.reference_url（哨兵/占位不写）
    ref_url = None
    if url and url.startswith(("http://", "https://")):
        ref_url = url

    cur = conn.execute(
        """
        INSERT OR IGNORE INTO t_raw_item
          (profile_id, source_id, content_hash, title, raw_content, url,
           published_at, fetched_at, encoding, processed, adapter_name)
        VALUES (?,?,?,?,?,?,?,?, 'manual', 0, 'ManualIngest')
        """,
        (PROFILE_DEFAULT, sid, h, title, text, raw_url, _now_iso(), _now_iso()),
    )
    raw_id = cur.lastrowid
    if raw_id == 0:  # 去重命中已有条目
        row = conn.execute(
            "SELECT id FROM t_raw_item WHERE profile_id=? AND content_hash=?",
            (PROFILE_DEFAULT, h),
        ).fetchone()
        raw_id = int(row["id"]) if row else 0

    # 提升话题：精确标题匹配已有话题则关联；否则新建
    existing = conn.execute(
        "SELECT id FROM t_topic WHERE profile_id=? AND deleted=0 AND lower(title)=lower(?)",
        (PROFILE_DEFAULT, title),
    ).fetchone()
    if existing:
        tid = int(existing["id"])
        created = False
    else:
        circle = CHANNEL_TO_CIRCLE[channel]
        # 受众画像：旧版硬编码 '["default"]'，而 "default" 会被解析成 consumer(0.3)，
        # 等于把每条手动投喂都判成"只对普通消费者有用"——微电子/EDA 这类本专业内容
        # 因此被标成"跨圈·和你画像无关"（2026-09-10 事故）。改为按标题关键词推断。
        prof = persona.infer_profiles(f"{title} {text[:300]}")
        # 福利类型：entity.py 的自动聚合话题会走 guards.welfare_type_for_title，手动通道原先漏了，
        # 导致"免费完整授权"这类资源在简报里拿不到福利框架（2026-09-10 对齐两条通道）。
        # 2026-09-30 归类同尺：内测/公测/beta 族归「内测名额」。
        wt = guards.welfare_type_for_title(title)
        cur2 = conn.execute(
            """
            INSERT INTO t_topic
              (profile_id, title, summary, circle_code, status, info_gap_degree,
               discovery_channel, applicable_profiles, reference_url, ai_vendor_welfare_type)
            VALUES (?,?,?,?,'ACTIVE',3,?, ?, ?, ?)
            """,
            (PROFILE_DEFAULT, title, text[:500], circle, channel,
             json.dumps(prof, ensure_ascii=False) if prof else None, ref_url, wt),
        )
        tid = cur2.lastrowid
        created = True

    conn.execute(
        """
        INSERT OR IGNORE INTO t_topic_source_rel (topic_id, raw_item_id, source_id, relation_type)
        VALUES (?,?,?,'evidence')
        """,
        (tid, raw_id, sid),
    )
    conn.commit()

    result = {"raw_id": raw_id, "topic_id": tid, "created_topic": created, "channel": channel}
    if process:
        score.run_score(conn)   # 轻量全量重算（含新话题）
        report.generate()

    # AI 探索编排收尾：回填后完成任务，按 yield 调整方向权重
    if task_id:
        try:
            import explore
            res_task = explore.complete_task(
                conn, task_id,
                result_ref=f"raw_item:{raw_id}",
                yield_score=min(5.0, 3.0 + (0.5 if created else 0.0)),
            )
            result["task"] = res_task
        except (ImportError, ValueError) as e:
            result["task_error"] = str(e)

    return result


def apply_enrich(conn, topic_id: int, note: str, task_id: int | None = None) -> dict:
    """P2-A② AI 背景补全回填：把"对你有何用"落到 t_topic.usefulness_note。

    外部 AI 经 `explore list` 读取 enrich 任务（含话题 id）→ 调用本函数；
    可选 task_id 时自动 complete_task 并按 yield 调探索方向权重。
    返回 {topic_id, set, note, task?}。
    """
    import enrich
    return enrich.apply_enrich(conn, topic_id, note, task_id=task_id)


if __name__ == "__main__":
    c = get_connection()
    try:
        ensure_sentinels(c)
        print("[manual] 哨兵源已确保存在")
    finally:
        c.close()
