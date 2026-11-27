#!/usr/bin/env python3
"""
info-gap-radar · 信源结构性死亡熔断（2026-09-29 ADR 0009，30 天清单第 2 项）

第一性原理（Qwen 审查采纳项）：行为回报（act/反馈）是慢信号，要等用户；
信源死亡是快信号，当场就能测。123 源里混着改版失联页、关键词脱轨站、
常年零产出的僵尸——它们不产出羊毛，却持续消耗抓取预算与核验配额。
本模块在行为回报之前就把这些源熔断：降频或 PAUSE（不删、留痕、可复活），
目标把抓取注意力收敛到 30–50 个稳定产出的源。

四个快信号（对齐 2026-09-29 用户拍板的 30 天清单第 2 项）：
  S1 零新增     —— t_raw_item 最近产出距今天数（≥14 信号 / ≥21 硬死，单信号即 PAUSE）
  S2 连续失败   —— t_source.consecutive_fail_count ≥ 3（解析失败率代理，与 quality 对齐）
  S3 结构突变   —— fetcher 结构指纹 7 天内变过（改版/换模板/反爬换壳）
  S4 关键词脱轨 —— 无 keyword_filter 的源近 14 天 ≥10 条而 AI 词命中率 <5%

阶梯（先于行为回报触发，宁缓勿误杀）：
  1 个信号  → observe：只留痕不动配置
  2 个信号  → demote：间隔 ×2（天花板 1440 分钟，与 tune_intervals 对齐）
  ≥3 个信号 或 零新增≥21 天 → pause：status=PAUSED（rent 同款单向降权，可手动复活）

豁免：MANUAL / BROWSER_X / BROWSER_DISCOURSE / WEB_PAGE_WATCH（人工节奏与
合规红线管辖，同 tune_intervals 口径）；新源 14 天保护期（created_at 起算，
S1 豁免；S2/S3/S4 对新源照判——试抓没接住的失败源越早熔断越好）。

每日一次（CN 日界守卫，同 tune_intervals）；--dry-run 只算不写。
挂点：pipeline 6.92 步（失败不阻断）+ radar.py source-health 手动。

复活（ADR 0012 阶段 1）：本模块的 revive() 是 PAUSE 的**唯一**逆操作。
在此之前全仓只有单向降权（rent_policy.apply_pause / 本模块 run），
文档承诺的「可手动复活」无代码实现；2026-09-30 那次基于冻结时间戳的
rent_pause 误杀 25 个源（含独占话题率最高的 542/540/544/541/539）后，
只能手改 SQL 挽回。挂点：radar.py revive --ids ... --apply（默认 dry-run）。

与 rent_policy 的关系（ADR 0012 后已变更）：rent_policy 判据仍算「该不该
关注」，但**不再写 status**——降级为 advisory 只写 t_audit_log。原因是它的
输入字段 last_rent_paid 只在 purify.run() 里写，而 purify.run() 全仓唯一
调用点是手动 CLI，自动心跳不经过它，所以 rent 读到的是永不刷新的冻结时间戳
（2026-09-30 实测：判据称「距上次产出 44 天」，而这些源近 30 天实际产出
303–1662 条）。不可逆的降权权收归本模块的结构性信号。

零依赖 stdlib。
"""
from __future__ import annotations

import json
from datetime import date, datetime, timedelta, timezone

from db import PROFILE_DEFAULT

# ============ 阈值常量（改这里 + 配套测试，禁止散落硬编码） ============
DEATH_EVAL_ACTION = "source_death_eval"      # 每日一次守卫的审计动作
DEATH_PAUSE_ACTION = "source_death_pause"    # PAUSE 留痕
DEATH_DEMOTE_ACTION = "source_death_demote"  # 降频留痕
REVIVE_ACTION = "source_revive"              # 复活留痕（ADR 0012：PAUSE 的唯一逆操作）

ZERO_NEW_DAYS = 14            # S1 零新增信号阈值（天）
ZERO_NEW_HARD_DAYS = 21       # S1 硬死阈值（单信号即 PAUSE）
PROTECT_NEW_SOURCE_DAYS = 14  # 新源保护期：created_at 未满 N 天豁免 S1
FAIL_STREAK_LIMIT = 3         # S2 连续失败阈值（与 quality.FAIL_BACKOFF_THRESHOLD 对齐）
STRUCT_CHANGE_DAYS = 7        # S3 结构突变有效窗（天）
DRIFT_WINDOW_DAYS = 14        # S4 关键词脱轨观察窗（天）
DRIFT_MIN_ITEMS = 10          # S4 窗口内条目下限（样本不足不判）
DRIFT_HIT_RATIO = 0.05        # S4 AI 词命中率低于此值视为脱轨
DEMOTE_CEIL = 1440            # 降频天花板（分钟，与 tune_intervals._TUNE_CEIL 对齐）
DEMOTE_MULT = 2

EXEMPT_TYPES = ("MANUAL", "BROWSER_X", "BROWSER_DISCOURSE", "WEB_PAGE_WATCH")

# 复活时重置的抓取间隔：t_source.crawl_interval_minutes 是 NOT NULL DEFAULT 240，
# 不能置 NULL；240 同时是 fetcher 到期判定 `int(... or 240)` 的回落值，两者一致。
RESET_INTERVAL_MIN = 240

# ============ S5 晋升观察闸（2026-10-05，信源利用不均诊断修复#4） ============
# 熔断四信号抓不住「天天有新条目但零话题价值」的灌水形态：S1 看零新增（灌水源天天有
# 新条目，永不触发）；S4 对带 keyword_filter 的源跳过（scout 源普遍带词）。实测
# #1161 GNews·奖学金订阅(scout)：3 天 130 条、118 条终态不可关联、30 天关联率 0%，
# 仍 ACTIVE iv=120。本闸只管「晋升来源」的新源观察期：channel_type 为
# scout/discovered 的 ACTIVE 源，前 50 条的话题关联率 <10% → 间隔直接降到
# DEMOTE_CEIL（并同步 extra_config.base_interval 锚，防 quality 每日以基准重算打回）。
# 只降频不暂停（宁缓勿误杀，ADR 0009 阶梯精神）；已到底即幂等跳过。
SCOUT_DEMOTE_ACTION = "scout_observe_demote"
SCOUT_CHANNELS = ("scout", "discovered")
SCOUT_OBSERVE_MIN_ITEMS = 50    # 样本不足不判（同 S4 DRIFT_MIN_ITEMS 精神）
SCOUT_OBSERVE_MIN_RATIO = 0.10  # 前 50 条关联率低于此值视为灌水


def _days_since(iso_date: str | None, today: date) -> int | None:
    """ISO 时间串距今天数（取前 10 位日期部分）；None/畸形 → None。"""
    if not iso_date:
        return None
    try:
        return (today - date.fromisoformat(str(iso_date)[:10])).days
    except ValueError:
        return None


def _used_today(conn) -> bool:
    """每日一次守卫：CN 日界零点以来已有 death_eval 留痕即真。

    口径同 welfare_enrich._verify_used_today（CN 零点转 UTC；旧 `(now-8h)+T16:00`
    拼接在 CN 16:00 后会失效，2026-09-29 三处同修）。"""
    cn_tz = timezone(timedelta(hours=8))
    day_start = datetime.now(cn_tz).replace(hour=0, minute=0, second=0, microsecond=0)
    threshold = day_start.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S")
    row = conn.execute(
        "SELECT COUNT(*) AS c FROM t_audit_log WHERE action=? AND created_at >= ?",
        (DEATH_EVAL_ACTION, threshold)).fetchone()
    return row["c"] > 0


def evaluate(conn, today: date | None = None,
             signal_fn=None) -> list[dict]:
    """对全部 ACTIVE 源计算死亡信号（只读）。返回触发源列表：

    {id, name, source_type, interval, signals: [str], action: pause|demote|observe}
    按 pause > demote > observe 排序。

    signal_fn：S4 关键词脱轨的领域信号函数（title->bool）。缺省=guards.is_ai_signal
    （wool 行为逐字节不变）；引擎多领域注入用（specs/002，教育域传教育信号函数）。
    """
    today = today or date.today()
    rows = conn.execute(
        """SELECT id, name, source_type, crawl_interval_minutes, keyword_filter,
                  consecutive_fail_count, extra_config, created_at
           FROM t_source WHERE status='ACTIVE' AND deleted=0"""
    ).fetchall()
    since_drift = (datetime.now(timezone.utc) - timedelta(days=DRIFT_WINDOW_DAYS)
                   ).strftime("%Y-%m-%dT%H:%M:%S")
    try:
        import guards
    except Exception:
        guards = None
    if signal_fn is None and guards is not None:
        signal_fn = guards.is_ai_signal   # 缺省=wool 现行为（注入点，specs/002）
    out: list[dict] = []
    for r in rows:
        s = dict(r)
        if (s["source_type"] or "") in EXEMPT_TYPES:
            continue
        signals: list[str] = []
        hard = False
        # S1 零新增（新源保护期豁免）
        age = _days_since(s["created_at"], today)
        row = conn.execute(
            "SELECT MAX(fetched_at) AS m FROM t_raw_item WHERE source_id=?", (s["id"],)
        ).fetchone()
        if row and row["m"]:
            zero_days = _days_since(row["m"], today)
        else:
            # 从未产出：按源龄判（保护期内不判）
            zero_days = age if (age is not None and age >= PROTECT_NEW_SOURCE_DAYS) else None
        if zero_days is not None and zero_days >= ZERO_NEW_HARD_DAYS:
            hard = True
            signals.append(f"零新增{zero_days}天(≥{ZERO_NEW_HARD_DAYS}硬死)")
        elif zero_days is not None and zero_days >= ZERO_NEW_DAYS:
            signals.append(f"零新增{zero_days}天(≥{ZERO_NEW_DAYS})")
        # S2 连续失败
        if (s["consecutive_fail_count"] or 0) >= FAIL_STREAK_LIMIT:
            signals.append(f"连续失败{s['consecutive_fail_count']}次(≥{FAIL_STREAK_LIMIT})")
        # S3 结构突变（fetcher 采样，见 fetcher.structure_signature）
        try:
            cfg = json.loads(s["extra_config"] or "{}")
            if not isinstance(cfg, dict):
                cfg = {}
        except (ValueError, TypeError):
            cfg = {}
        chg = _days_since(cfg.get("structure_changed_at"), today)
        if chg is not None and 0 <= chg <= STRUCT_CHANGE_DAYS:
            signals.append(f"结构突变{chg}天前(≤{STRUCT_CHANGE_DAYS})")
        # S4 关键词脱轨（带 keyword_filter 的源不判：预过滤已把不命中条目挡在
        # 库外，AI 命中比值失真；词表不可用时保守跳过，不判脱轨）
        if signal_fn is not None and not (s["keyword_filter"] or "").strip():
            items = conn.execute(
                "SELECT title FROM t_raw_item WHERE source_id=? AND fetched_at >= ?",
                (s["id"], since_drift)).fetchall()
            if len(items) >= DRIFT_MIN_ITEMS:
                hits = sum(1 for it in items if signal_fn(it["title"]))
                if hits / len(items) < DRIFT_HIT_RATIO:
                    signals.append(f"关键词脱轨(AI命中{hits}/{len(items)})")
        if not signals:
            continue
        if hard or len(signals) >= 3:
            action = "pause"
        elif len(signals) == 2:
            action = "demote"
        else:
            action = "observe"
        out.append({"id": s["id"], "name": s["name"], "source_type": s["source_type"],
                    "interval": int(s["crawl_interval_minutes"] or 240),
                    "signals": signals, "action": action})
    order = {"pause": 0, "demote": 1, "observe": 2}
    out.sort(key=lambda c: (order[c["action"]], -len(c["signals"]), c["id"]))
    return out


def run(conn, dry_run: bool = False) -> dict:
    """评估 + 按阶梯执行熔断（每日一次守卫；dry_run 只算不写）。"""
    if not dry_run and _used_today(conn):
        return {"skipped": "今日已评估（每日一次守卫）"}
    cands = evaluate(conn)
    paused: list[dict] = []
    demoted: list[dict] = []
    observe: list[dict] = []
    for c in cands:
        if c["action"] == "pause":
            if not dry_run:
                cur = conn.execute(
                    "UPDATE t_source SET status='PAUSED' WHERE id=? AND status='ACTIVE'",
                    (c["id"],))
                if cur.rowcount:
                    conn.execute(
                        """INSERT INTO t_audit_log (profile_id, actor, action, target_type, target_id, detail)
                           VALUES (?, 'system', ?, 'source', ?, ?)""",
                        (PROFILE_DEFAULT, DEATH_PAUSE_ACTION, str(c["id"]),
                         json.dumps({"name": c["name"], "signals": c["signals"]},
                                    ensure_ascii=False)))
            paused.append(c)
        elif c["action"] == "demote":
            newv = min(DEMOTE_CEIL, c["interval"] * DEMOTE_MULT)
            if newv == c["interval"]:
                observe.append(c)  # 已到天花板，无空间可降——只观察
                continue
            if not dry_run:
                conn.execute(
                    "UPDATE t_source SET crawl_interval_minutes=? WHERE id=?",
                    (newv, c["id"]))
                conn.execute(
                    """INSERT INTO t_audit_log (profile_id, actor, action, target_type, target_id, detail)
                       VALUES (?, 'system', ?, 'source', ?, ?)""",
                    (PROFILE_DEFAULT, DEATH_DEMOTE_ACTION, str(c["id"]),
                     json.dumps({"name": c["name"], "signals": c["signals"],
                                 "from": c["interval"], "to": newv},
                                ensure_ascii=False)))
                c["to"] = newv
            demoted.append(c)
        else:
            observe.append(c)
    scanned = conn.execute(
        "SELECT COUNT(*) AS c FROM t_source WHERE status='ACTIVE' AND deleted=0").fetchone()["c"]
    if not dry_run:
        conn.execute(
            """INSERT INTO t_audit_log (profile_id, actor, action, target_type, target_id, detail)
               VALUES (?, 'system', ?, 'source', NULL, ?)""",
            (PROFILE_DEFAULT, DEATH_EVAL_ACTION,
             json.dumps({"scanned": scanned,
                         "observe": [{"id": c["id"], "signals": c["signals"]} for c in observe],
                         "demoted": [{"id": c["id"]} for c in demoted],
                         "paused": [{"id": c["id"]} for c in paused]},
                        ensure_ascii=False)))
        conn.commit()
    # S5 晋升观察闸（诊断修复#4）：挂在同一日界守卫之后，与死亡熔断同节奏（每日一次）
    scout_demoted = scout_observe(conn, dry_run=dry_run)
    return {"scanned": scanned, "observe": observe, "demoted": demoted,
            "paused": paused, "scout_demoted": scout_demoted, "dry": dry_run}


def _load_extra(raw: str | None) -> dict:
    """extra_config 宽容解析：非法/非 dict 一律空 dict（同 quality._load_extra 口径）。"""
    try:
        cfg = json.loads(raw or "{}")
    except (ValueError, TypeError):
        return {}
    return cfg if isinstance(cfg, dict) else {}


def scout_observe(conn, dry_run: bool = False) -> list[dict]:
    """S5 晋升观察闸：scout/discovered 晋升源「前 50 条关联率 <10%」→ 降频到底。

    只降频不暂停；间隔与 base_interval 锚一起写（quality.run_quality 每日以锚
    重算间隔，只改 crawl_interval_minutes 会被下一轮打回——2026-10-05 #1161
    修复时实测确认该回写路径）。幂等：已到 DEMOTE_CEIL 且锚已到位的源跳过。
    """
    rows = conn.execute(
        """SELECT id, name, crawl_interval_minutes, extra_config
           FROM t_source
           WHERE status='ACTIVE' AND deleted=0 AND channel_type IN (?, ?)""",
        SCOUT_CHANNELS).fetchall()
    out: list[dict] = []
    for r in rows:
        sid = int(r["id"])
        total = conn.execute(
            "SELECT COUNT(*) AS c FROM t_raw_item WHERE source_id=?", (sid,)
        ).fetchone()["c"]
        if total < SCOUT_OBSERVE_MIN_ITEMS:
            continue  # 样本不足不判
        linked = conn.execute(
            """SELECT COUNT(*) AS c FROM (
                   SELECT id FROM t_raw_item WHERE source_id=? ORDER BY id LIMIT ?
               ) h
               WHERE EXISTS (SELECT 1 FROM t_topic_source_rel rel WHERE rel.raw_item_id=h.id)""",
            (sid, SCOUT_OBSERVE_MIN_ITEMS)).fetchone()["c"]
        if linked / SCOUT_OBSERVE_MIN_ITEMS >= SCOUT_OBSERVE_MIN_RATIO:
            continue
        cur_iv = int(r["crawl_interval_minutes"] or 0)
        cfg = _load_extra(r["extra_config"])
        if cur_iv <= DEMOTE_CEIL and int(cfg.get("base_interval") or 0) >= DEMOTE_CEIL:
            continue  # 已到底且锚已同步：幂等跳过
        out.append({"id": sid, "name": r["name"], "head": linked,
                    "ratio": round(linked / SCOUT_OBSERVE_MIN_ITEMS, 3),
                    "from_interval": cur_iv})
    if dry_run:
        return out
    for c in out:
        cfg = _load_extra(conn.execute(
            "SELECT extra_config FROM t_source WHERE id=?", (c["id"],)).fetchone()["extra_config"])
        cfg["base_interval"] = DEMOTE_CEIL
        conn.execute(
            "UPDATE t_source SET crawl_interval_minutes=?, extra_config=? WHERE id=?",
            (DEMOTE_CEIL, json.dumps(cfg, ensure_ascii=False), c["id"]))
        conn.execute(
            """INSERT INTO t_audit_log (profile_id, actor, action, target_type, target_id, detail)
               VALUES (?, 'system', ?, 'source', ?, ?)""",
            (PROFILE_DEFAULT, SCOUT_DEMOTE_ACTION, str(c["id"]),
             json.dumps({"name": c["name"],
                         "signals": [f"晋升观察:前{SCOUT_OBSERVE_MIN_ITEMS}条关联率"
                                     f"{c['ratio']:.0%}(<{SCOUT_OBSERVE_MIN_RATIO:.0%})"],
                         "from": c["from_interval"], "to": DEMOTE_CEIL,
                         "base_anchor": DEMOTE_CEIL},
                        ensure_ascii=False)))
    if out:
        conn.commit()
    return out


def revive(conn, source_ids, reason: str = "", dry_run: bool = False) -> dict:
    """把 PAUSED 源复活为 ACTIVE（ADR 0012 阶段 1.1）。dry_run 只算不写。

    为什么需要这条路径：2026-09-30 之前全仓**没有**任何 status 从 PAUSED 改回
    ACTIVE 的代码——rent_policy.apply_pause 与 source_health.run 都是单向降权，
    文档里承诺的「可手动复活」是纯人工约定。于是那次基于冻结时间戳的
    rent_pause（25 个源，含独占话题率最高的 542/540/544/541/539）落库后，
    只能靠手改 SQL 挽回。

    复活时重置两样东西：
      - consecutive_fail_count=0：成功一次就清零是既有语义（ADR 0009），
        避免复活即因陈旧失败计数再被 S2 判死。
      - crawl_interval_minutes=RESET_INTERVAL_MIN：不沿用 PAUSE 前的值。
        quality.py 的间隔历史上有复利缺陷（ADR 0012 阶段 2.1 已修），存量值
        可能高达数十万分钟，直接继承等于让源复活后仍处于饿死状态。回到默认
        240 后由 fetcher.tune_intervals 重新按实测发文节奏学习。

    幂等：仅 status='PAUSED' 命中，非 PAUSED 记入 skipped 不报错（可安全重跑）。
    """
    ids = [int(i) for i in (source_ids or [])]
    if not ids:
        return {"revived": [], "skipped": [], "dry": dry_run}
    placeholders = ",".join("?" * len(ids))
    rows = conn.execute(
        f"SELECT id, name, status, consecutive_fail_count, crawl_interval_minutes "
        f"FROM t_source WHERE id IN ({placeholders})", ids,
    ).fetchall()
    found = {r["id"]: r for r in rows}
    revived: list[dict] = []
    skipped: list[dict] = []
    for sid in ids:
        r = found.get(sid)
        if r is None:
            skipped.append({"id": sid, "reason": "源不存在"})
        elif r["status"] != "PAUSED":
            skipped.append({"id": sid, "name": r["name"],
                            "reason": f"当前 status={r['status']}，非 PAUSED，无需复活"})
        else:
            revived.append({"id": sid, "name": r["name"],
                            "from_fail": r["consecutive_fail_count"],
                            "from_interval": r["crawl_interval_minutes"]})
    if not dry_run and revived:
        for c in revived:
            conn.execute(
                "UPDATE t_source SET status='ACTIVE', consecutive_fail_count=0, "
                "crawl_interval_minutes=? WHERE id=? AND status='PAUSED'",
                (RESET_INTERVAL_MIN, c["id"]))
            conn.execute(
                """INSERT INTO t_audit_log (profile_id, actor, action, target_type, target_id, detail)
                   VALUES (?, 'system', ?, 'source', ?, ?)""",
                (PROFILE_DEFAULT, REVIVE_ACTION, str(c["id"]),
                 json.dumps({"name": c["name"], "reason": reason,
                             "reset_interval": RESET_INTERVAL_MIN,
                             "from_fail": c["from_fail"],
                             "from_interval": c["from_interval"]},
                            ensure_ascii=False)))
        conn.commit()
    return {"revived": revived, "skipped": skipped, "dry": dry_run}


if __name__ == "__main__":
    import db as _db
    _db.force_utf8_stdio()
    conn = _db.get_connection()
    try:
        st = run(conn, dry_run=True)
        print(f"[source-health] 扫 {st['scanned']} ACTIVE 源 · "
              f"观察 {len(st['observe'])} / 降频 {len(st['demoted'])} / PAUSE {len(st['paused'])}（预览）")
        for c in st["paused"] + st["demoted"] + st["observe"][:10]:
            print(f"  [{c['id']}] {c['name']}: {' / '.join(c['signals'])} → {c['action']}")
    finally:
        conn.close()
