"""T0 分钟层：策展频道高频增量抓取（ADR 0019）。

为什么有这个模块
----------------
实测（data/radar_live.db，2026-10-04）：TELEGRAM_WEB 来源的羊毛条目平均到货延迟
**2.9h ≈ 恰好一个 3 小时轮询周期**——说明瓶颈是**抓取节奏**，不是协议、不是源质量。
更狠的证据在 `fetcher.py:827`：历史实测扫描间隔均值 27.9h、最长 322h，凡 24h 内
滚出页一的线报**永久漏掉且不可发现**。

为什么不走 MTProto（2026-10-04 双轮 GitHub 调研结论）
----------------------------------------------------
Telethon 2026-02 归档、Pyrogram 官方库停更、Pyrogram 活跃 fork Kurigram 仅 834 star、
Nitter 被 X 起诉关停、snscrape 2023-11 停更、RSSHub 是 AGPL-3.0 + Node 常驻且实测其
telegram 路由**没有** `before=` 翻页、不取 data-post、无编辑检测——比我们现有实现还
简陋。唯一宽松许可的 rss-bridge TelegramBridge（Unlicense）做的事（翻页 + permalink
GUID）本仓已实现。结论：stdlib-only 路线上没有现成轮子可摘，且引入依赖等于把命押在
已归档的库上。故自建本薄层，**复用 fetcher.crawl_source 全部现成件**，一行抓取逻辑
都不重写：解析 `parse_telegram_web`、回捞 `telegram_web_backfill`、水位线
`t_fetch_watermark`、落库去重 `_store_items`、按域节流 `fetch_http` 内建。

调度方式
--------
不做常驻进程（本仓全仓无守护进程，常驻进程是新增的运维面）。Windows 计划任务的
最小重复间隔就是 1 分钟——官方 RepetitionPattern.Interval 文档明写 "the minimum
time allowed is 1 minute"，`schtasks /create /sc minute /mo 1` 的 `/mo` 有效范围
1–1439。所以用计划任务每 `T0_TASK_MINUTES` 分钟唤醒跑一轮几秒的增量轮询：
崩溃自愈、无常驻维护成本、开销可忽略。

退避
----
连续失败按 `consecutive_fail_count` 指数退避（`base * 2^min(fails, BACKOFF_CAP)`），
避免高频轮询把 t.me 打爆。退避状态复用 t_source 既有字段，不新增 schema。
"""
from __future__ import annotations

import json
import sqlite3
import time
from datetime import datetime, timezone

import db  # noqa: F401  （与仓内其它模块同惯例：显式确保包路径可导入）
import fetcher
from db import PROFILE_DEFAULT

#: t_source.extra_config 里的分层键（T0/T1/T2，ADR 0019 阶段 3）
TIER_KEY = "tier"
TIER_T0 = "T0"

#: 撞锁重试等待（秒）。3h 主跑的 pipeline 有分钟级长写事务（批量入库），实测
#: 持锁可超 busy_timeout=60s（db.py timeout 注释）——watch 轮已等满 60s 才炸，
#: 再原地等 45s 重试一次，把「整轮 exit=1、损失一个 2min 轮次」换回补齐
#: （2026-10-05 诊断：6/239 轮 locked 全集中在主跑窗 22:53~23:11）。
LOCK_RETRY_WAIT_SEC = 45


def _is_locked_error(exc: BaseException) -> bool:
    """SQLite busy/locked 类错误判别（'database is locked' / 'table is locked'）。"""
    return isinstance(exc, sqlite3.OperationalError) and "locked" in str(exc).lower()


#: 同一源两次抓取的最小间隔（分钟）。
#:
#: **刻意小于任务唤醒周期**：实测计划任务唤醒间隔有抖动（1.7~2.0 分钟交替），
#: 若把按源间隔也设成 2 分钟，则约一半的轮次会因「距上次 1.7min < 间隔 2min」
#: 整轮空转（2026-10-04 首夜日志实测），有效节奏退化成 4 分钟。设成 1 分钟
#: 可保证每轮都推进，节流交给退避与按域节流，不靠这道闸。
T0_INTERVAL_MIN = 1
T0_TASK_MINUTES = 2

#: 失败退避：effective = T0_INTERVAL_MIN * 2^min(consecutive_fail_count, BACKOFF_CAP)
BACKOFF_CAP = 3          # 最长 2min * 8 = 16min
#: 失败达到此值就不再抓（重活留给 3h 主心跳的 source_health 熔断处理）
FAIL_CEILING = 10

SEED_ACTION = "tier_assign"

_SOURCE_COLUMNS = ("id, name, biz_url, source_type, last_crawl_at, "
                   "crawl_interval_minutes, consecutive_fail_count, extra_config")


# ---------------- 小工具 ----------------

def _now() -> datetime:
    return datetime.now(timezone.utc)


def _parse_iso(s: str | None) -> datetime | None:
    if not s:
        return None
    try:
        return datetime.fromisoformat(s.replace("Z", "+00:00"))
    except ValueError:
        return None


def load_extra(raw: str | None) -> dict:
    """解析 t_source.extra_config；非法/非 dict 一律降级为空 dict（不抛）。

    与 quality._load_extra 同纪律：extra_config 里已有 structure_hash / base_interval
    等键，任何写回都必须合并而不是覆盖。
    """
    try:
        cfg = json.loads(raw or "{}")
    except (ValueError, TypeError):
        return {}
    return cfg if isinstance(cfg, dict) else {}


def tier_of(source: dict) -> str | None:
    """取源的分层标记（None = 未分层）。"""
    return (load_extra(source.get("extra_config")) or {}).get(TIER_KEY)


def effective_interval_min(source: dict) -> int:
    """本源当前生效的抓取间隔（分钟）= 基准 × 失败指数退避。"""
    fails = int(source.get("consecutive_fail_count") or 0)
    return T0_INTERVAL_MIN * (2 ** min(fails, BACKOFF_CAP))


# ---------------- 分层标记 ----------------

def set_tier(conn, source_id: int, tier: str | None) -> bool:
    """把源标记为某分层（合并写 extra_config，不覆盖既有键）。返回是否真变了。

    `tier` 传 None / "" / "none" 表示**撤掉标记**（恢复按 frequency 锚定），
    而不是写入一个叫 "none" 的分层。
    """
    row = conn.execute(
        "SELECT name, extra_config FROM t_source WHERE id=?", (source_id,)
    ).fetchone()
    if row is None:
        raise ValueError(f"源 {source_id} 不存在")
    cfg = load_extra(row["extra_config"])
    target = None if (tier or "").strip().lower() in ("", "none") else tier
    if cfg.get(TIER_KEY) == target:
        return False
    if target is None:
        cfg.pop(TIER_KEY, None)
    else:
        cfg[TIER_KEY] = target
    conn.execute(
        "UPDATE t_source SET extra_config=? WHERE id=?",
        (json.dumps(cfg, ensure_ascii=False), source_id),
    )
    conn.execute(
        """INSERT INTO t_audit_log
               (profile_id, actor, action, target_type, target_id, detail)
           VALUES (?, 'system', ?, 'source', ?, ?)""",
        (PROFILE_DEFAULT, SEED_ACTION, str(source_id),
         json.dumps({"name": row["name"], "tier": target or "none"},
                    ensure_ascii=False)),
    )
    return True


def seed_t0(conn, limit: int = 8, apply: bool = False) -> dict:
    """按真库证据挑 T0 策展频道：admit=1 真羊毛归属数优先，近 7 天产出兜底。

    证据来源与 ADR 0019 一致——羊毛实测产在人工策展的 TG 频道与社区，官方盯梢层
    全历史 0 产出。所以 T0 只从 TELEGRAM_WEB 里选，且**不删任何源**：未入选的保持
    原调度，只是拿不到分钟层。

    默认只预览（dry-run），`apply=True` 才写库——分层标记会改变抓取节奏，属需留痕
    的提权动作。
    """
    rows = conn.execute(
        """
        SELECT s.id, s.name, s.biz_url,
               (SELECT COUNT(*) FROM t_topic_source_rel r
                  JOIN t_wool_judge j ON j.topic_id = r.topic_id
                 WHERE r.source_id = s.id AND j.admit = 1) AS admitted,
               (SELECT COUNT(*) FROM t_raw_item ri
                 WHERE ri.source_id = s.id
                   AND julianday(ri.fetched_at) >= julianday('now','-7 days')) AS yield7
        FROM t_source s
        WHERE s.source_type='TELEGRAM_WEB' AND s.status='ACTIVE' AND s.deleted=0
        ORDER BY admitted DESC, yield7 DESC, s.id
        """
    ).fetchall()
    picked: list[dict] = []
    for r in rows:
        d = dict(r)
        if d["admitted"] == 0 and d["yield7"] == 0:
            continue  # 既无真羊毛归属又无产出，没有进 T0 的理由
        picked.append(d)
        if len(picked) >= max(int(limit), 1):
            break
    changed = 0
    if apply:
        for d in picked:
            if set_tier(conn, int(d["id"]), TIER_T0):
                changed += 1
        conn.commit()
    return {"candidates": picked, "changed": changed, "dry": not apply,
            "scanned": len(rows)}


# ---------------- 分层标记（续）----------------

#: T2 兜底层的判定：热榜站与通用聚合站。它们与 AI 羊毛弱相关但抓取量大（实测
#: 今日热榜 7 天 1123 条、微博热搜 1128 条，多为财经/娱乐榜），按 240 分钟抓既稀释
#: 判定器配额也稀释日报。
#:
#: **只认 hotlist，不认 aggregator_deal**——后者覆盖的是 TG「限免/免费AI」这类频道，
#: 它们恰恰是羊毛正相关源（见 seed_t0 的真羊毛归属排名），降到 1440 分钟是误伤。
T2_CHANNEL_TYPES = frozenset({"hotlist"})
T2_SOURCE_TYPES = frozenset({"TOHUB", "REBANG"})


def seed_t2(conn, apply: bool = False) -> dict:
    """按信源性质挑 T2 兜底层（热榜/聚合站），默认只预览。

    判据是**信源性质**而非产出量：产出量会被「什么内容」影响，性质不会。
    标 T2 只是把基准间隔从 240 拉到 1440 分钟（quality.TIER_BASE_INTERVAL_MIN），
    不 PAUSE、不删除，随时可回退。
    """
    rows = conn.execute(
        "SELECT id, name, biz_url, source_type, channel_type, extra_config "
        "FROM t_source WHERE status='ACTIVE' AND deleted=0 ORDER BY id"
    ).fetchall()
    picked: list[dict] = []
    for r in rows:
        d = dict(r)
        if tier_of(d) == TIER_T0:
            continue  # 已进分钟层的源不降频
        if (d.get("channel_type") in T2_CHANNEL_TYPES
                or d.get("source_type") in T2_SOURCE_TYPES):
            picked.append(d)
    changed = 0
    if apply:
        for d in picked:
            if set_tier(conn, int(d["id"]), "T2"):
                changed += 1
        conn.commit()
    return {"candidates": picked, "changed": changed, "dry": not apply,
            "scanned": len(rows)}


def show_tiers(conn) -> list[dict]:
    """列出全部分层标记（T0/T1/T2 与未分层），供 radar.py tier --show。"""
    rows = conn.execute(
        "SELECT id, name, source_type, channel_type, crawl_interval_minutes, "
        "consecutive_fail_count, extra_config FROM t_source "
        "WHERE deleted=0 ORDER BY id"
    ).fetchall()
    return [{**dict(r), "tier": tier_of(dict(r)) or "-"} for r in rows]


# ---------------- 分钟层主循环 ----------------

def t0_sources(conn, source_ids: list[int] | None = None) -> list[dict]:
    """取本轮候选源：显式 ids 时只取这些，否则取全部标记为 T0 的 ACTIVE 源。

    全程静态 SQL：id 过滤在 Python 侧做（候选集是几十条量级），不拼 `IN` 子句。
    """
    if source_ids:
        wanted = {int(i) for i in source_ids}
        rows = conn.execute(
            "SELECT " + _SOURCE_COLUMNS
            + " FROM t_source WHERE deleted=0 ORDER BY id"
        ).fetchall()
        return [dict(r) for r in rows if int(r["id"]) in wanted]
    rows = conn.execute(
        "SELECT " + _SOURCE_COLUMNS
        + " FROM t_source WHERE status='ACTIVE' AND deleted=0 ORDER BY id"
    ).fetchall()
    out = []
    for r in rows:
        d = dict(r)
        if tier_of(d) == TIER_T0:
            out.append(d)
    return out


def due_sources(conn, source_ids: list[int] | None = None,
                now: datetime | None = None) -> tuple[list[dict], list[dict]]:
    """按各源自身间隔 + 失败退避筛出本轮到期源。

    返回 (到期源, 未到期源)——未到期源带 reason，供 CLI 如实报告「跳过几个、为什么」。
    """
    now = now or _now()
    due: list[dict] = []
    wait: list[dict] = []
    for s in t0_sources(conn, source_ids):
        fails = int(s.get("consecutive_fail_count") or 0)
        if fails >= FAIL_CEILING:
            wait.append({**s, "reason": f"连续失败 {fails} 次，本层不再抓"})
            continue
        last = _parse_iso(s.get("last_crawl_at"))
        if last is not None:
            iv = effective_interval_min(s)
            waited = (now - last).total_seconds() / 60.0
            if waited < iv:
                wait.append({**s, "reason": f"距上次 {waited:.1f}min < 间隔 {iv}min"})
                continue
        due.append(s)
    return due, wait


def _crawl_with_lock_retry(conn, source: dict, stats: dict) -> list[dict]:
    """crawl_source 撞「database is locked」时原地等待重试一次。

    只兜 SQLite busy 类错误（主跑 pipeline 长写事务），其余 OperationalError
    原样上抛——把网络/解析故障与锁竞争混在一起会掩盖后者。已在事务里攒下的
    本轮先前源的成功写入**不回滚**：SQLITE_BUSY 下语句级原子，事务仍然完好，
    回滚反而丢掉本轮已抓成果。
    """
    try:
        return fetcher.crawl_source(conn, source)
    except sqlite3.OperationalError as e:
        if not _is_locked_error(e):
            raise
    stats.setdefault("locked_retry", []).append(
        f"[{source['id']}] {source['name']}")
    time.sleep(LOCK_RETRY_WAIT_SEC)
    try:
        return fetcher.crawl_source(conn, source)
    except sqlite3.OperationalError as e2:
        if not _is_locked_error(e2):
            raise
        return [{"_error": f"撞锁重试仍失败: {e2}"}]


def _commit_with_lock_retry(conn) -> None:
    """批末 commit 撞锁时原地等待重试一次（同一失败类，见 LOCK_RETRY_WAIT_SEC）。"""
    for attempt in range(2):
        try:
            conn.commit()
            return
        except sqlite3.OperationalError as e:
            if not _is_locked_error(e) or attempt:
                raise
        time.sleep(LOCK_RETRY_WAIT_SEC)


def watch_once(conn, source_ids: list[int] | None = None,
               dry_run: bool = False) -> dict:
    """跑一轮 T0 增量：只抓本轮到期的源，其余如实报告为未到期。"""
    due, wait = due_sources(conn, source_ids)
    stats: dict = {
        "candidates": len(due) + len(wait),
        "due": len(due),
        "skipped": wait,
        "crawled": 0,
        "new_items": 0,
        "fail": 0,
        "errors": [],
        "dry": dry_run,
    }
    if dry_run:
        return stats
    for s in due:
        res = _crawl_with_lock_retry(conn, s, stats)
        first = res[0] if res else None
        if isinstance(first, dict) and (first.get("_error") or first.get("_skipped")):
            stats["fail"] += 1
            stats["errors"].append(
                f"[{s['id']}] {s['name']}: "
                f"{first.get('_error') or first.get('_skipped')}")
            continue
        stats["crawled"] += 1
        if isinstance(first, dict):
            stats["new_items"] += int(first.get("inserted") or 0)
    _commit_with_lock_retry(conn)
    return stats