"""
info-gap-radar · 存量迁移（M1）

将既有 skill 的扁平 JSONL 数据迁移进新的关系型底座（radar.db）。
对应《系统设计》IC-05（一次性停机全量迁移）+ IC-02（重复/0 来源条目软处置）。

迁移来源：
  - data/state.jsonl         (69 条话题)        → t_topic
  - data/feedback.jsonl      (反馈)             → t_feedback
  - data/scan-log.jsonl      (扫描日志)         → t_scan_log
  - references/sources.json  (16 类信源配置)     → t_source

IC-02 软处置（按已裁决方案 A）：
  - t005 / t033 重复（GitHub Models 退役）：保留 t005 为主，t033 标 MERGED → merged_into_id(t005)
  - t045 / t063 重复（千问办公双渠道）：保留 t045 为主，t063 标 MERGED → merged_into_id(t045)
  - t031 / t032 为 0 来源条目：标 DISCARDED（物理保留，不进输出）

零依赖：仅标准库（sqlite3 / json / uuid / datetime / pathlib）。
"""

from __future__ import annotations

import json
import re
import sys
import uuid
from datetime import date, datetime, timezone
from pathlib import Path

from db import DEFAULT_DB_PATH, get_connection, PROFILE_DEFAULT
import channels
import manual
import welfare_enrich

ROOT = Path(__file__).resolve().parent.parent
STATE_FILE = ROOT / "data" / "state.jsonl"
FEEDBACK_FILE = ROOT / "data" / "feedback.jsonl"
SCANLOG_FILE = ROOT / "data" / "scan-log.jsonl"
SOURCES_FILE = ROOT / "references" / "sources.json"

# IC-02 软处置映射：从条 → 主条
MERGE_MAP = {
    "t033": "t005",  # t033 归并到 t005（主）
    "t063": "t045",  # t063 归并到 t045（主）
}
DISCARD_SET = {"t031", "t032"}  # 0 来源，标 DISCARDED

# state.jsonl status → t_topic.status
STATUS_MAP = {
    "active": "ACTIVE",
    "active_unverified": "ACTIVE",  # 未核实但仍是 active 态，细节进 extra_json
    "expired": "EXPIRED",
    "fading": "FADING",
}

# sources.json 自定义 type → 标准 source_type（供 fetcher 适配器选择）
TYPE_MAP = {
    "official_app": "HTML_LIST",
    "official_site": "HTML_LIST",
    "official_platform": "HTML_LIST",
    "aggregator": "HTML_LIST",
    "app_store_new": "HTML_LIST",
    "app_intel": "HTML_LIST",
    "official_social": "HTML_LIST",
    "launch_platform": "HTML_LIST",
    "open_source": "HTML_LIST",
    "rss": "RSS",
    "atom": "ATOM",
    "json_api": "JSON_API",
    "hn_api": "JSON_API",          # Hacker News Algolia API（front_page/show_hn/ai）
    "github_trending": "GITHUB_TRENDING",
    "v2ex_api": "V2EX_API",
    "serp": "SERP",
    "telegram": "TELEGRAM_WEB",   # t.me/s/ 预览页（历史 bug：曾错配 HTML_LIST 致两个 TG 源失效）
    # ADR 0012 阶段 4.3 新增三类结构化源
    "bluesky_search": "BLUESKY_SEARCH",  # api.bsky.app searchPosts（匿名 + 服务端关键词过滤）
    "arctic_reddit": "ARCTIC_REDDIT",    # arctic-shift Reddit 归档（免 key 无限流，支持增量）
    "free_registry": "FREE_REGISTRY",    # 结构化价格注册表 diff（免费判据按后缀不按 0 值）
    "nav_directory": "NAV_DIRECTORY",    # 导航站目录页（ADR 0018 导航即信源：目录→候选池）
}

FREQ_INTERVAL = {
    "daily": 240,
    "every_12h": 720,   # BROWSER_X 等风控敏感通道的低频档（ADR 0003）
    "weekly_monday": 1440,
    "weekly_rotation": 1440,
}


def _now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def _norm_url(u: str) -> str:
    u = (u or "").strip()
    if not u:
        return u
    if not re.match(r"^https?://", u, re.I):
        u = "https://" + u
    return u


def _json_dumps(obj) -> str:
    return json.dumps(obj, ensure_ascii=False)


def migrate_topics(conn) -> dict:
    """迁移 state.jsonl → t_topic，返回统计。"""
    stats = {"total": 0, "inserted": 0, "merged": 0, "discarded": 0, "skipped": 0}
    legacy_to_pk: dict[str, int] = {}

    if not STATE_FILE.exists():
        print(f"[migrate] 警告：{STATE_FILE} 不存在，跳过话题迁移")
        return stats

    lines = STATE_FILE.read_text(encoding="utf-8").splitlines()
    for line in lines:
        line = line.strip()
        if not line:
            continue
        try:
            rec = json.loads(line)
        except json.JSONDecodeError as e:
            stats["skipped"] += 1
            print(f"[migrate] 跳过无法解析的行: {e}")
            continue
        stats["total"] += 1
        lid = rec.get("id")
        name = rec.get("name", "")
        if not name:
            stats["skipped"] += 1
            continue

        # 扩展字段收集（非核心字段进 extra_json）
        core_keys = {
            "id", "name", "last_verified", "next_verify_due", "status",
            "source_count", "info_gap_degree", "user_feedback",
            "applicable_profiles", "ai_vendor_welfare_type",
            "platform_command", "discovery_channel", "launch_date",
        }
        extra = {k: v for k, v in rec.items() if k not in core_keys}

        status = STATUS_MAP.get(rec.get("status", "active"), "ACTIVE")
        if lid in DISCARD_SET:
            status = "DISCARDED"
            stats["discarded"] += 1
        elif lid in MERGE_MAP:
            status = "MERGED"
            stats["merged"] += 1

        cur = conn.execute(
            """
            INSERT INTO t_topic (
                profile_id, legacy_id, title, summary, circle_code, status,
                info_gap_degree, source_count, last_verified, next_verify_due,
                applicable_profiles, ai_vendor_welfare_type, platform_command,
                discovery_channel, launch_date, extra_json
            ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
            """,
            (
                PROFILE_DEFAULT,
                lid,
                name,
                rec.get("summary") or (extra.get("note", "")[:200] if extra.get("note") else None),
                "general",  # state.jsonl 无圈层字段，M5 扫描时细化
                status,
                rec.get("info_gap_degree"),
                rec.get("source_count", 0),
                rec.get("last_verified"),
                rec.get("next_verify_due"),
                _json_dumps(rec.get("applicable_profiles", [])),
                rec.get("ai_vendor_welfare_type"),
                rec.get("platform_command"),
                rec.get("discovery_channel"),
                rec.get("launch_date"),
                _json_dumps(extra),
            ),
        )
        legacy_to_pk[lid] = cur.lastrowid
        stats["inserted"] += 1

    # IC-02：回填 merged_into_id
    for from_lid, to_lid in MERGE_MAP.items():
        if from_lid in legacy_to_pk and to_lid in legacy_to_pk:
            conn.execute(
                "UPDATE t_topic SET merged_into_id=? WHERE legacy_id=?",
                (legacy_to_pk[to_lid], from_lid),
            )
            # 写状态变更事件
            conn.execute(
                "INSERT INTO t_topic_event (topic_id, event_type, from_status, to_status, operator, note) VALUES (?, 'MERGE', 'ACTIVE', 'MERGED', 'migration', ?)",
                (legacy_to_pk[from_lid], f"IC-02 软处置：归并至 {to_lid}"),
            )

    # DISCARDED 事件
    for lid in DISCARD_SET:
        if lid in legacy_to_pk:
            conn.execute(
                "INSERT INTO t_topic_event (topic_id, event_type, to_status, operator, note) VALUES (?, 'DISCARD', 'DISCARDED', 'migration', ?)",
                (legacy_to_pk[lid], "IC-02 软处置：0 来源条目，物理保留不进输出"),
            )

    return stats


def migrate_feedback(conn) -> int:
    if not FEEDBACK_FILE.exists():
        return 0
    n = 0
    for line in FEEDBACK_FILE.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            rec = json.loads(line)
        except json.JSONDecodeError:
            continue
        conn.execute(
            """
            INSERT INTO t_feedback (profile_id, legacy_item_id, feedback, reason, recorded_at)
            VALUES (?,?,?,?,?)
            """,
            (
                PROFILE_DEFAULT,
                rec.get("item_id"),
                rec.get("feedback"),
                rec.get("reason"),
                rec.get("timestamp") or rec.get("recorded_at"),
            ),
        )
        n += 1
    return n


def migrate_scan_log(conn) -> int:
    if not SCANLOG_FILE.exists():
        return 0
    n = 0
    for line in SCANLOG_FILE.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            rec = json.loads(line)
        except json.JSONDecodeError:
            continue
        batch_id = rec.get("scan_time", "").replace(":", "").replace("-", "").replace("T", "")[:14] or str(uuid.uuid4())[:14]
        conn.execute(
            """
            INSERT INTO t_scan_log (
                profile_id, batch_id, scan_version, trigger_type, status,
                total_sources, new_topics_count, channels_scanned, data_sources_used,
                frequency_adjustments, cross_circle_rotation_next, reverified_items,
                scan_notes, discovery_audit, started_at, finished_at
            ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
            """,
            (
                PROFILE_DEFAULT,
                batch_id,
                rec.get("scan_version"),
                "MANUAL",
                "SUCCESS",
                len(rec.get("channels_scanned", []) or []),
                rec.get("new_items", 0),
                _json_dumps(rec.get("channels_scanned", [])),
                _json_dumps(rec.get("data_sources_used", [])),
                _json_dumps(rec.get("frequency_adjustments", [])),
                rec.get("cross_circle_rotation_next"),
                _json_dumps(rec.get("reverified_items", [])),
                rec.get("scan_notes"),
                _json_dumps(rec.get("discovery_audit")) if rec.get("discovery_audit") else None,
                rec.get("scan_time"),
                rec.get("scan_time"),
            ),
        )
        n += 1
    return n


def migrate_sources(conn) -> int:
    """sources.json（嵌套类目）→ t_source（扁平）。按 biz_url 去重，保留首个出现。"""
    if not SOURCES_FILE.exists():
        print(f"[migrate] 警告：{SOURCES_FILE} 不存在，跳过信源迁移")
        return 0
    cfg = json.loads(SOURCES_FILE.read_text(encoding="utf-8"))
    seen_urls: dict[str, tuple] = {}   # url -> (category_code, cat, entry) 首个出现
    cats_of: dict[str, list] = {}      # url -> 所有出现过的 category（不丢信息）
    for category_code, cat in cfg.get("sources", {}).items():
        for entry in cat.get("entries", []):
            url = _norm_url(entry.get("url", ""))
            if not url:
                continue
            cats_of.setdefault(url, []).append(category_code)
            if url not in seen_urls:
                seen_urls[url] = (category_code, cat, entry)

    n = 0
    for url, (category_code, cat, entry) in seen_urls.items():
        frequency = cat.get("frequency", "daily")
        interval = FREQ_INTERVAL.get(frequency, 240)
        src_type = TYPE_MAP.get(entry.get("type", ""), "HTML_LIST")
        all_cats = cats_of[url]
        conn.execute(
            """
            INSERT INTO t_source (
                profile_id, name, biz_url, source_type, circle_code,
                category_code, frequency, crawl_interval_minutes,
                priority, keyword_filter, extra_config
            ) VALUES (?,?,?,?,?,?,?,?,?,?,?)
            """,
            (
                PROFILE_DEFAULT,
                entry.get("name", url),
                url,
                src_type,
                category_code,
                category_code,
                frequency,
                interval,
                cat.get("priority", 5),
                entry.get("keywords"),
                _json_dumps({"notes": entry.get("notes"), "src_type": entry.get("type"),
                             "all_categories": all_cats,
                             "applicable_profiles": entry.get("profiles")}),
            ),
        )
        n += 1
    return n


def seed_sources_incremental(conn) -> int:
    """增量入库：读 sources.json，仅插入 t_source 中尚不存在（按 biz_url 去重）的信源。

    与 migrate_sources 不同：本函数**不重置**任何表，可安全重复调用，
    用于在不破坏现有话题/采集数据的前提下补齐新信源（M6 盲区补齐）。
    新源的 channel_type 由 channels.classify_source 推导。
    """
    if not SOURCES_FILE.exists():
        print(f"[migrate] 警告：{SOURCES_FILE} 不存在，跳过增量信源")
        return 0
    cfg = json.loads(SOURCES_FILE.read_text(encoding="utf-8"))
    inserted = 0
    for category_code, cat in cfg.get("sources", {}).items():
        for entry in cat.get("entries", []):
            url = _norm_url(entry.get("url", ""))
            if not url:
                continue
            exists = conn.execute(
                "SELECT 1 FROM t_source WHERE profile_id=? AND biz_url=?",
                (PROFILE_DEFAULT, url),
            ).fetchone()
            if exists:
                continue
            frequency = cat.get("frequency", "daily")
            interval = FREQ_INTERVAL.get(frequency, 240)
            src_type = TYPE_MAP.get(entry.get("type", ""), "HTML_LIST")
            ch = channels.classify_source({"category_code": category_code, "name": entry.get("name", "")})
            conn.execute(
                """
                INSERT INTO t_source
                  (profile_id, name, biz_url, source_type, circle_code, category_code,
                   frequency, crawl_interval_minutes, priority, keyword_filter,
                   channel_type, extra_config)
                VALUES (?,?,?,?,?,?,?,?,?,?,?,?)
                """,
                (
                    PROFILE_DEFAULT,
                    entry.get("name", url),
                    url,
                    src_type,
                    category_code,
                    category_code,
                    frequency,
                    interval,
                    cat.get("priority", 5),
                    entry.get("keywords"),
                    ch,
                    _json_dumps({"notes": entry.get("notes"), "src_type": entry.get("type"),
                                "all_categories": [category_code],
                                "applicable_profiles": entry.get("profiles")}),
                ),
            )
            inserted += 1
    conn.commit()
    return inserted


#: cross_circle 圈子名 → channel_type（跨圈层渗透渠道）
CIRCLE_TO_CHANNEL = {
    "金融圈": "cross_circle_finance",
    "跨境电商圈": "cross_circle_ecom",
    "科研圈": "cross_circle_research",
    "医疗圈": "cross_circle_medical",
    "法律圈": "cross_circle_legal",
}


def seed_cross_circle_incremental(conn) -> int:
    """开放世界探索：消费 sources.json `sources.cross_circle` 嵌套结构。

    旧 seed_sources_incremental 只遍历类目顶层 entries，而 cross_circle 的 entries
    嵌套在 circles[*] 里，从未被入库——这是"跨圈层信源从未被抓"的结构根因之一。
    本函数把每个圈子的 entries（如雪球/脉脉/雨果网）按 URL 幂等增量入库，
    frequency='weekly_rotation'（周轮换，由 explore.run_open_domain_rotation 驱动）。
    """
    if not SOURCES_FILE.exists():
        return 0
    cfg = json.loads(SOURCES_FILE.read_text(encoding="utf-8"))
    cc = (cfg.get("sources") or {}).get("cross_circle") or {}
    circles = cc.get("circles") or {}
    if not circles:
        return 0
    inserted = 0
    for circle_name, circle in circles.items():
        ch = CIRCLE_TO_CHANNEL.get(circle_name, "cross_circle_unknown")
        for entry in circle.get("entries", []):
            url = _norm_url(entry.get("url", ""))
            if not url:
                continue
            exists = conn.execute(
                "SELECT 1 FROM t_source WHERE profile_id=? AND biz_url=?",
                (PROFILE_DEFAULT, url),
            ).fetchone()
            if exists:
                continue
            conn.execute(
                """
                INSERT INTO t_source
                  (profile_id, name, biz_url, source_type, circle_code, category_code,
                   frequency, crawl_interval_minutes, priority, keyword_filter,
                   channel_type, extra_config)
                VALUES (?,?,?,?, 'cross_circle', 'cross_circle',
                        'weekly_rotation', 1440, 8, ?, ?, ?)
                """,
                (
                    PROFILE_DEFAULT,
                    entry.get("name", url),
                    url,
                    TYPE_MAP.get(entry.get("type", ""), "HTML_LIST"),
                    entry.get("keywords"),
                    ch,
                    _json_dumps({"circle": circle_name, "src_type": entry.get("type"),
                                 "notes": entry.get("keywords")}),
                ),
            )
            inserted += 1
    conn.commit()
    return inserted


# ============ 存量清洗：welfare_expiry 相对词/散文 → ISO（2026-09-28 第八轮）============

def backfill_welfare_expiry(conn) -> dict:
    """把存量 welfare_expiry 里的相对词/中文散文换算为 ISO 绝对日期（幂等）。

    规格「截止时间进数据模型」：字段只允许空或 ISO（welfare_enrich.ensure_iso_expiry
    守卫）。存量事故：非空 27 条里 5 条「N天」相对词（#204/#493/#168/#674/#1373）
    在渲染层永不过期，另有「截止时间：2026年9月30日」类散文与 #1285 核验批注。
    换算基准：welfare_enriched_at 日期（相对词是富化抓正文时的观测，该时刻最接近
    文案起点；#204「3天」富化于 2026-09-25 → 2026-09-28），缺失回退 created_at。
    无从换算的散文/批注置 NULL（不猜——#1285 批注不得再变截止）。
    幂等：ISO/空行跳过，重跑零变更。返回 {"converted": {id: {...}}, "nulled": {id: raw}}。"""
    rows = conn.execute(
        "SELECT id, welfare_expiry, welfare_enriched_at, created_at FROM t_topic "
        "WHERE deleted = 0 AND welfare_expiry IS NOT NULL AND welfare_expiry != ''"
    ).fetchall()
    converted: dict[str, dict] = {}
    nulled: dict[str, str] = {}
    for r in rows:
        raw = r["welfare_expiry"]
        if welfare_enrich.is_iso_expiry(raw):
            continue  # 已是 ISO：幂等跳过
        base = None
        for ts in (r["welfare_enriched_at"], r["created_at"]):
            try:
                base = date.fromisoformat(str(ts)[:10])
                break
            except ValueError:
                continue
        iso = welfare_enrich.normalize_welfare_expiry(raw, base)
        if iso:
            conn.execute("UPDATE t_topic SET welfare_expiry = ? WHERE id = ?",
                         (iso, r["id"]))
            converted[str(r["id"])] = {"raw": raw, "iso": iso,
                                       "base": base.isoformat() if base else None}
        else:
            conn.execute("UPDATE t_topic SET welfare_expiry = NULL WHERE id = ?",
                         (r["id"],))
            nulled[str(r["id"])] = raw
    if converted or nulled:
        # 换算全程留痕（t_audit_log）：raw→iso/NULL 可回溯，原文仍在 welfare_struct
        conn.execute(
            "INSERT INTO t_audit_log (profile_id, actor, action, target_type, target_id, detail)"
            " VALUES (?, 'system', 'backfill_welfare_expiry', 'table', 't_topic', ?)",
            (PROFILE_DEFAULT, _json_dumps({"converted": converted, "nulled": nulled})),
        )
        conn.commit()
    return {"converted": converted, "nulled": nulled}


def reset_tables(conn):
    """迁移前清空可重建表（IC-05 一次性全量迁移语义）。"""
    conn.execute("PRAGMA foreign_keys = OFF")
    # 清除目标固化为内联字面语句（Mimosa 2026-09-26）：白名单表恒为这 8 张，
    # 不做循环拼接——每行一条字面 SQL，消除动态构造面。
    conn.execute("DELETE FROM t_topic_event")
    conn.execute("DELETE FROM t_topic_score")
    conn.execute("DELETE FROM t_topic_source_rel")
    conn.execute("DELETE FROM t_feedback")
    conn.execute("DELETE FROM t_scan_log")
    conn.execute("DELETE FROM t_raw_item")
    conn.execute("DELETE FROM t_topic")
    conn.execute("DELETE FROM t_source")
    conn.execute("PRAGMA foreign_keys = ON")


def main(force: bool = False):
    """破坏性重置迁移。force=False 时拒绝执行（2026-09-26 审查 P1-3 安全闸）。

    main() 无条件 reset_tables 清空 t_topic 等 8 表——裸跑一次即清库。
    pipeline 的空库首跑路径传 force=True（空库无可破坏）；人工重置必须 --force。
    """
    if not force:
        raise SystemExit(
            "[migrate] 拒绝执行：main() 是破坏性重置（清空 t_topic/t_source 等 8 表后重建）。\n"
            "  如确需重置：python scripts/migrate.py --force\n"
            "  日常增量维护请勿运行本命令（pipeline 已内置幂等增量 seed）。"
        )
    conn = get_connection()
    try:
        reset_tables(conn)
        ts = migrate_topics(conn)
        nf = migrate_feedback(conn)
        ns = migrate_scan_log(conn)
        nsrc = migrate_sources(conn)
        conn.commit()

        # 写迁移批次记录
        batch_id = "mig_" + _now_iso().replace("-", "").replace(":", "").replace(".", "")[:14]
        conn.execute(
            """
            INSERT INTO t_migrate_log (batch_id, source_file, total_records, inserted, merged, discarded, skipped, note)
            VALUES (?, 'state.jsonl+feedback+scan-log+sources.json', ?, ?, ?, ?, ?, ?)
            """,
            (
                batch_id,
                ts["total"] + nf + ns + nsrc,
                ts["inserted"] + nf + ns + nsrc,
                ts["merged"],
                ts["discarded"],
                ts["skipped"],
                f"topics={ts} feedback={nf} scanlog={ns} sources={nsrc}",
            ),
        )
        conn.commit()

        print("[migrate] 迁移完成")
        print(f"  话题 t_topic: 总 {ts['total']} | 插入 {ts['inserted']} | MERGED {ts['merged']} | DISCARDED {ts['discarded']} | 跳过 {ts['skipped']}")
        print(f"  反馈 t_feedback: {nf}")
        print(f"  扫描日志 t_scan_log: {ns}")
        print(f"  信源 t_source: {nsrc}")
        print(f"  批次: {batch_id}")

        # 校验 IC-02
        merged = conn.execute("SELECT legacy_id, merged_into_id FROM t_topic WHERE status='MERGED'").fetchall()
        discarded = conn.execute("SELECT legacy_id FROM t_topic WHERE status='DISCARDED'").fetchall()
        print(f"  [IC-02] MERGED: {[r['legacy_id'] for r in merged]} | DISCARDED: {[r['legacy_id'] for r in discarded]}")
        # 确保手动通道哨兵源存在（不被 reset_tables 清除后丢失）
        manual.ensure_sentinels(conn)
        print("[migrate] 手动通道哨兵源已确保存在")
    finally:
        conn.close()


if __name__ == "__main__":
    if "--backfill-expiry" in sys.argv:
        # 非破坏性存量清洗（2026-09-28 第八轮）：welfare_expiry 相对词/散文 → ISO/NULL，
        # 幂等可重跑；与 main() 的破坏性重置无关，不走 --force 闸。
        c = get_connection()
        try:
            res = backfill_welfare_expiry(c)
            print(f"[migrate] welfare_expiry 存量回填: 换算 {len(res['converted'])} 条 / 置空 {len(res['nulled'])} 条")
            for tid, v in res["converted"].items():
                print(f"  #{tid}: {v['raw']!r} -> {v['iso']}（基准 {v['base']}）")
            for tid, raw in res["nulled"].items():
                print(f"  #{tid}: {raw!r} -> NULL（散文/批注不猜）")
        finally:
            c.close()
    else:
        main(force="--force" in sys.argv)
