"""
info-gap-radar · doctor — 一键体检（2026-09-09 迭代：可靠性工作流）

背景：2026-09-04/07/08 每日自动化连续缺勤 3 天无人知晓；TG 源因本机代理
未开启连败；NewsNow/rebang 瞬时限流全败但失败原因无处可查。本命令是
"雷达还活着吗、哪条腿瘸了"的单入口答案，供用户/每日自动化随时调用。

检查项（只读，除 PRAGMA 外不写库）：
  1. 心跳        —— t_runtime_config.radar_heartbeat 距今 >9h 报 CRIT（缺勤信号；
                    3 个 3h cadence 周期，2026-09-28 从 36h 收紧——36h 与 3h 调度
                    自相矛盾，缺 11 个周期才报警）
  2. 扫描记录    —— 最近一次 scan 距今 >28h WARN / >48h CRIT；近 7 天缺勤天数
  3. 失败源      —— ACTIVE 且连续失败 ≥3 次的信源，按类型归类
  4. 代理探活    —— RADAR_PROXY（默认 127.0.0.1:7897）端口是否在听；
                    TG 源在挂 + 代理不在 → 给出"开代理再扫"的明确指引
  5. 翻译缺口    —— 非中文标题且无译文缓存的话题数（海外源必须中文是底线）
  6. DB 完整性   —— PRAGMA quick_check
  7. 反馈闭环    —— 近 7 天反馈空转 HINT；近 30 天 0 反馈且 0 act = WARN
                    （2026-09-29 P0：act 破零装置上线（did N + 动作收件箱），
                      措辞从"仪器待重设计"改为"通道已修好，剩下的是使用"）
  7.5 act 收件箱 —— data/inbox/act_*.txt 滞留 >24h WARN（心跳解析步未生效的信号）
  8. 产出质量    —— 最近 24h 无全量榜 = INFO；近 3 个产榜日 alive 全为 0 = INFO
                    （2026-09-28 判决：留白/无产出是度量仪器待重设计，不判产品失败；
                      心跳只证明活着，本项仍证明有产出——宪法 §〇.3）
  9. 富化健康    —— welfare_enriched_at 近 7 天 = 0 → A 层供给断供 WARN
 10. 通道覆盖    —— fetcher 已实现但 0 注册源的抓取通道（"有引擎没车"审计，2026-09-25）
 11. 影子层      —— t_wool_shadow 最新 run_date 距今 >2 天 WARN（影子数据停摆=观察期
                    失明，防 REDDIT_JSON 式"有引擎没车"重演；2026-09-26 spec R07）
 12. 搜索层执行  —— 近 24h frontier 消费与 ai_search 产出双零 = WARN（搜索层从
                    agent 文字契约变可审计硬闸门；2026-09-30 真集成。执行类审计
                    按 test_constitution_gates 口径可 WARN，产出类才限 INFO）

零依赖 stdlib。退出码：有 CRIT → 1，否则 0（可接自动化判断）。
"""
from __future__ import annotations

import json
import os
import socket
import sqlite3
from datetime import datetime, timedelta, timezone

from db import PROFILE_DEFAULT

HEARTBEAT_KEY = "radar_heartbeat"
HEARTBEAT_STALE_H = 9.0    # 心跳超过此小时数 = 每日自动化疑似缺勤（3 个 3h cadence 周期）
SCAN_WARN_H = 28.0
SCAN_CRIT_H = 48.0
DEFAULT_PROXY = "127.0.0.1:7897"

OK, HINT, INFO, WARN, CRIT = "OK", "HINT", "INFO", "WARN", "CRIT"
_ICON = {OK: "✅", HINT: "💡", INFO: "ℹ️ ", WARN: "⚠️ ", CRIT: "❌"}

#: fetcher 已实现的抓取通道（通道覆盖审计的对照清单；新增通道必须同步登记+注册源）
# 2026-09-26 第三轮：移除 UPSTREAM_JSON（知乎/头条/华尔街见闻热榜解析，wool-only
# 定位前的遗产——无源无测试零调用，防膨胀宪法执行，审计留痕 t_audit_log）
_KNOWN_CHANNELS = {
    "RSS", "ATOM", "JSON_API", "GITHUB_TRENDING", "BILIBILI_POPULAR", "TOHUB",
    "REBANG", "NEWSNOW_API", "GITHUB_COMMITS", "HF_MODELS",
    "REDDIT_JSON", "V2EX_API", "DISCOURSE_JSON", "TELEGRAM_WEB",
    "INTEL_LIST", "GH_SEARCH", "BROWSER_X",
}
#: 允许 0 源的通道（附原因；审计不报）
_CHANNEL_ZERO_OK = {
    "REDDIT_JSON": "2026-09-25 实测 JSON API 即便专属 UA 走代理仍 403，Reddit 改走 RSS 通道接入",
    "SERP": "搜索降级形态，未单独配源",
}


def _parse_iso(s: str | None) -> datetime | None:
    if not s:
        return None
    try:
        return datetime.fromisoformat(str(s).replace("Z", "+00:00"))
    except ValueError:
        return None


def _hours_since(dt: datetime | None) -> float | None:
    if dt is None:
        return None
    return (datetime.now(timezone.utc) - dt).total_seconds() / 3600.0


def probe_proxy(addr: str, timeout: float = 0.8) -> bool:
    """TCP 探活代理端口（如 Clash 7897）。仅连一下，不发请求。"""
    # RADAR_PROXY 按 README 口径带 scheme（http://127.0.0.1:7897）——
    # 不剥掉的话 host 会变成 "http://127.0.0.1"，socket 必然解析失败，
    # 造成"代理在用却报未监听"的稳定误报（2026-09-26 实测修复）。
    if "://" in addr:
        addr = addr.split("://", 1)[1]
    host, _, port = addr.rpartition(":")
    if not host:
        return False
    try:
        with socket.create_connection((host, int(port)), timeout=timeout):
            return True
    except OSError:
        return False


def count_translation_gaps(conn) -> int:
    """非中文标题且无 t_translation 缓存的话题数（海外源必须中文底线）。"""
    rows = conn.execute(
        "SELECT t.title FROM t_topic t WHERE t.deleted=0 "
        "AND NOT EXISTS (SELECT 1 FROM t_translation tr WHERE tr.src = t.title)"
    ).fetchall()
    gaps = 0
    for (title,) in rows:
        if not title:
            continue
        zh = sum(1 for c in title if "\u4e00" <= c <= "\u9fff")
        if zh < max(2, int(len(title) * 0.25)):
            gaps += 1
    return gaps


def run_checks(conn, proxy_probe=None) -> list[dict]:
    """执行全部检查，返回 [{name, level, msg}]。proxy_probe 可注入（测试用）。"""
    checks: list[dict] = []
    now_iso = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")

    # 1. 心跳
    hb_raw = None
    try:
        from db import get_config
        hb_raw = get_config(conn, HEARTBEAT_KEY)
    except sqlite3.Error:
        pass
    hb_h = _hours_since(_parse_iso(hb_raw))
    if hb_raw is None:
        checks.append({"name": "心跳", "level": HINT,
                       "msg": "从未记录（本次 pipeline / digest 成功后开始累积）"})
    elif hb_h is not None and hb_h > HEARTBEAT_STALE_H:
        checks.append({"name": "心跳", "level": CRIT,
                       "msg": f"上次运行 {hb_raw[:16]}（距今 {hb_h:.0f}h > {HEARTBEAT_STALE_H:.0f}h）——每日自动化疑似连续缺勤"})
    else:
        checks.append({"name": "心跳", "level": OK,
                       "msg": f"上次运行 {hb_raw[:16]}（距今 {hb_h:.1f}h）" if hb_h is not None else "已记录"})

    # 2. 扫描记录（近 7 天缺勤天数）
    row = conn.execute(
        "SELECT MAX(started_at) m, COUNT(DISTINCT substr(started_at,1,10)) d "
        "FROM t_scan_log WHERE started_at >= date('now','-7 day')"
    ).fetchone()
    last_scan, days_7 = row["m"], row["d"] or 0
    scan_h = _hours_since(_parse_iso(last_scan))
    if last_scan is None:
        checks.append({"name": "扫描", "level": CRIT, "msg": "从未执行过 scan"})
    elif scan_h is not None and scan_h > SCAN_CRIT_H:
        checks.append({"name": "扫描", "level": CRIT,
                       "msg": f"最近一次 scan {last_scan[:16]}（距今 {scan_h:.0f}h）——采集断供"})
    elif scan_h is not None and scan_h > SCAN_WARN_H:
        checks.append({"name": "扫描", "level": WARN,
                       "msg": f"最近一次 scan {last_scan[:16]}（距今 {scan_h:.0f}h）"})
    else:
        checks.append({"name": "扫描", "level": OK,
                       "msg": f"最近 {last_scan[:16]} · 近 7 天跑了 {days_7} 天（缺勤 {7 - days_7} 天）"})

    # 3. 失败源
    bad = conn.execute(
        "SELECT id, name, source_type, channel_type, consecutive_fail_count, last_crawl_at "
        "FROM t_source WHERE status='ACTIVE' AND deleted=0 AND consecutive_fail_count >= 3 "
        "ORDER BY consecutive_fail_count DESC LIMIT 20"
    ).fetchall()
    if not bad:
        checks.append({"name": "失败源", "level": OK, "msg": "无连续失败 ≥3 的 ACTIVE 源"})
    else:
        tg_bad = [r for r in bad if r["source_type"] == "TELEGRAM_WEB"]
        detail = "; ".join(f"#{r['id']}{r['name'][:12]}×{r['consecutive_fail_count']}" for r in bad[:8])
        level = WARN if len(bad) <= 5 else CRIT
        msg = f"{len(bad)} 个源连续失败 ≥3：{detail}"
        if tg_bad:
            msg += f"（含 {len(tg_bad)} 个 TG 源，通常=代理未开）"
        checks.append({"name": "失败源", "level": level, "msg": msg})

    # 4. 代理探活（TG/部分海外源的命脉）
    addr = os.environ.get("RADAR_PROXY", DEFAULT_PROXY)
    probe = proxy_probe or probe_proxy
    up = probe(addr)
    checks.append({"name": "代理", "level": OK if up else HINT,
                   "msg": f"{addr} 在听" if up else
                   f"{addr} 未监听——TG/TOPHUB 等被墙源会全部失败；开代理（或设 RADAR_PROXY）后重跑 scan 即可恢复"})

    # 5. 翻译缺口
    gaps = count_translation_gaps(conn)
    checks.append({"name": "翻译缺口",
                   "level": OK if gaps <= 20 else WARN,
                   "msg": f"{gaps} 条非中文标题待译" + ("" if gaps <= 20 else "（每日自动化 AI 自译会补，连续多日增长才需介入）")})

    # 6. DB 完整性
    qc = conn.execute("PRAGMA quick_check").fetchone()[0]
    checks.append({"name": "DB", "level": OK if qc == "ok" else CRIT,
                   "msg": "quick_check ok" if qc == "ok" else str(qc)[:120]})

    # 6.5 簇雪球（ADR 0014）：近 24h 单成员统治簇告警（无数据不打印，不制造噪声）
    try:
        sb = conn.execute(
            "SELECT target_id, detail FROM t_audit_log "
            "WHERE action='cluster_snowball_warn' AND created_at >= datetime('now','-1 day') "
            "ORDER BY id DESC LIMIT 5"
        ).fetchall()
    except sqlite3.Error:
        sb = []
    if sb:
        parts = []
        for r in sb:
            try:
                d = json.loads(r["detail"] or "{}")
                parts.append(f"#{r['target_id']} 占比 {d.get('top_member_share', '?')}")
            except (ValueError, TypeError):
                parts.append(f"#{r['target_id']}")
        checks.append({"name": "簇雪球", "level": WARN,
                       "msg": f"近 24h {len(sb)} 处单成员统治簇（{' · '.join(parts)}"
                              f"{'…' if len(sb) >= 5 else ''}）——正文回声吸附，建议复核成员"})

    # 7. 反馈闭环（宪法 §〇.1：act 是唯一硬指标，断链必须可见）
    try:
        fb7 = conn.execute(
            "SELECT COUNT(*) n FROM t_feedback WHERE recorded_at >= date('now','-7 day')"
        ).fetchone()["n"]
        fb30 = conn.execute(
            "SELECT COUNT(*) n FROM t_feedback WHERE recorded_at >= date('now','-30 day')"
        ).fetchone()["n"]
        act30 = conn.execute(
            "SELECT COUNT(*) n FROM t_interaction WHERE event_type='act' "
            "AND created_at >= date('now','-30 day')"
        ).fetchone()["n"]
        if fb30 == 0 and act30 == 0:
            checks.append({"name": "反馈闭环", "level": WARN,
                           "msg": "近 30 天 0 反馈 0 真动手（act）——act 破零装置已上线"
                                  "（2026-09-29 P0）：看榜时 `radar.py did N` 一条命令，或"
                                  "在 data/inbox/act_今日.txt 行首标 ✅/❌/💾；记账通道修好了，"
                                  "剩下的是使用"})
        elif fb7 == 0:
            checks.append({"name": "反馈闭环", "level": HINT,
                           "msg": "近 7 天反馈 0 次——闭环空转，简报看完随手反馈一次"})
        else:
            checks.append({"name": "反馈闭环", "level": OK,
                           "msg": f"近 7 天反馈 {fb7} 次 · 近 30 天 act {act30} 次"})
    except sqlite3.Error:
        pass

    # 7.5 act 收件箱健康（2026-09-29 P0）：滞留 >24h 的收件箱=心跳解析步没在跑
    try:
        from pathlib import Path as _P
        import act_inbox as _ai
        stale = 0
        if _ai.INBOX_DIR.exists():
            cutoff = datetime.now().timestamp() - 24 * 3600
            stale = sum(1 for p in _ai.INBOX_DIR.glob("act_*.txt")
                        if p.stat().st_mtime < cutoff)
        if stale:
            checks.append({"name": "act收件箱", "level": WARN,
                           "msg": f"{stale} 个收件箱文件滞留超 24h——心跳 act-inbox 步未生效，"
                                  "手动跑 python scripts/radar.py act-inbox 排查"})
        else:
            checks.append({"name": "act收件箱", "level": OK, "msg": "无滞留（≤24h 内有心跳解析）"})
    except Exception:
        pass

    # 7.6 核验反哺健康（2026-09-29 P1）：真值回流的速率可见——核验 7 天零增长
    # = 反哺回路断供（核验步没跑/配额 0），假源无法被 rent 识别。
    try:
        verify7 = conn.execute(
            "SELECT COUNT(*) n FROM t_audit_log WHERE action='verify_diff' "
            "AND created_at >= date('now','-7 day')"
        ).fetchone()["n"]
        fake_srcs = conn.execute(
            "SELECT COUNT(*) n FROM t_source WHERE status='ACTIVE' "
            "AND verified_fake_count >= 3 AND verified_fake_count > verified_ok_count"
        ).fetchone()["n"]
        if verify7 == 0:
            checks.append({"name": "核验反哺", "level": WARN,
                           "msg": "近 7 天核验 0 次——真值回流断供，假源无法被 rent 识别"
                                  "（检查 pipeline 6.7 步 / RADAR_VERIFY_QUOTA 配额）"})
        else:
            msg = f"近 7 天核验 {verify7} 次"
            if fake_srcs:
                checks.append({"name": "核验反哺", "level": HINT,
                               "msg": msg + f" · {fake_srcs} 个 ACTIVE 源假核验占比超阈值"
                                            "（rent --apply 将提前 PAUSE）"})
            else:
                checks.append({"name": "核验反哺", "level": OK, "msg": msg})
    except sqlite3.Error:
        pass

    # 8. 产出质量（宪法 §〇.3：心跳≠健康；证据源=t_audit_log 的日报/总榜记录。
    #    2026-09-30 起日常产物=羊毛日报 digest_daily，总榜 digest_ledger 是按需
    #    刷新的累计视图——两类记录都算「产出」，alive 口径同源）
    try:
        import json as _json
        rows = conn.execute(
            "SELECT created_at, detail FROM t_audit_log "
            "WHERE action IN ('digest_daily','digest_ledger') "
            "ORDER BY id DESC LIMIT 30"
        ).fetchall()
        if not rows:
            checks.append({"name": "产出质量", "level": HINT,
                           "msg": "从未生成过日报/总榜（digest 默认产物）"})
        else:
            last_h = _hours_since(_parse_iso(rows[0]["created_at"]))
            if last_h is not None and last_h > 24.0:
                # 2026-09-28 判决：留白/无产出是度量仪器待重设计，不判产品失败
                # （不再 CRIT、不动退出码；证据仍记录在此供仪器重设计参考）
                checks.append({"name": "产出质量", "level": INFO,
                               "msg": f"最近一次日报/总榜 {rows[0]['created_at'][:16]}（距今 {last_h:.0f}h > 24h）——产出断供（仪器待重设计）"})
            else:
                per_day: dict[str, int] = {}
                for r in rows:  # 倒序遍历，每天首次遇到 = 当天最新一条
                    d = str(r["created_at"])[:10]
                    per_day.setdefault(d, (_json.loads(r["detail"]) or {}).get("alive") or 0)
                recent = sorted(per_day, reverse=True)[:3]
                zeros = sum(1 for d in recent if per_day[d] == 0)
                if len(recent) >= 3 and zeros >= 3:
                    checks.append({"name": "产出质量", "level": INFO,
                                   "msg": f"连续 {zeros} 个产出日 alive=0——留白（仪器待重设计，非产品失败；2026-09-28 判决）"})
                else:
                    latest = per_day[recent[0]] if recent else 0
                    checks.append({"name": "产出质量", "level": OK,
                                   "msg": f"最近一次日报 alive={latest}（距今 {last_h:.1f}h）；近 {len(recent)} 个产出日 {zeros} 天留白"})
    except sqlite3.Error as e:
        checks.append({"name": "产出质量", "level": HINT, "msg": f"检查跳过（{type(e).__name__}）"})

    # 9. 富化健康（linux.do 浏览器通道是 A 层正路，断供=登录态/代理问题的早期信号）
    try:
        enr = conn.execute(
            "SELECT COUNT(*) n FROM t_topic WHERE welfare_enriched_at >= date('now','-7 day')"
        ).fetchone()["n"]
        checks.append({"name": "富化健康", "level": WARN if enr == 0 else OK,
                       "msg": "近 7 天 0 条富化——A 层供给断供，查 linux.do 登录态（data/browser_state.json）与代理"
                              if enr == 0 else f"近 7 天富化 {enr} 条"})
    except sqlite3.Error:
        pass

    # 10. 通道覆盖审计（2026-09-25 事故根治：REDDIT_JSON 通道在 fetcher 里躺了半年、
    #     源注册表 0 个源——"有引擎没车"没人看见。有源渠道缺车在此现形。）
    try:
        known = _KNOWN_CHANNELS - set(_CHANNEL_ZERO_OK)
        rows = conn.execute(
            "SELECT source_type, COUNT(*) n FROM t_source WHERE deleted=0 GROUP BY source_type"
        ).fetchall()
        have = {r["source_type"]: r["n"] for r in rows}
        missing = sorted(ch for ch in known if have.get(ch, 0) == 0)
        if missing:
            checks.append({"name": "通道覆盖", "level": HINT,
                           "msg": f"{len(missing)} 个已实现通道 0 源：{'、'.join(missing)}——要么注册源，要么从清单移除（防'有引擎没车'）"})
        else:
            checks.append({"name": "通道覆盖", "level": OK, "msg": f"{len(known)} 个通道均有注册源"})
    except sqlite3.Error:
        pass
    # 11. 影子层新鲜度（2026-09-26 spec R07：影子数据停摆 = 观察期失明）
    try:
        row = conn.execute(
            "SELECT MAX(run_date) d, COUNT(*) n FROM t_wool_shadow WHERE profile_id=?",
            (PROFILE_DEFAULT,)).fetchone()
        if not row["d"]:
            checks.append({"name": "影子层", "level": HINT,
                           "msg": "t_wool_shadow 为空——影子筛选层从未运行（radar.py shadow-run）"})
        else:
            age_days = (datetime.now() - datetime.strptime(row["d"], "%Y-%m-%d")).days
            if age_days > 2:
                checks.append({"name": "影子层", "level": WARN,
                               "msg": f"最新影子数据 {row['d']}（{age_days} 天前）——影子层疑似停摆，观察期会失明"})
            else:
                checks.append({"name": "影子层", "level": OK,
                               "msg": f"最新影子数据 {row['d']} · 累计 {row['n']} 条"})
    except sqlite3.Error:
        pass
    # 12. 搜索层执行审计（2026-09-30 真集成：搜索层此前全凭 SKILL.md 文字契约，
    #     agent 偷懒系统就瞎——两个现成账本可数执行事实，无需新埋点）。
    #     阈值用 Python 同格式 ISO（SQLite datetime('now') 的空格分隔符与
    #     T/Z 格式字符串比较会错判同日先后）。
    try:
        since = (datetime.now(timezone.utc) - timedelta(hours=24)).strftime(
            "%Y-%m-%dT%H:%M:%S.%fZ")
        n_frontier = conn.execute(
            "SELECT COUNT(*) n FROM t_frontier_hypothesis WHERE profile_id=? AND last_run >= ?",
            (PROFILE_DEFAULT, since)).fetchone()["n"]
        n_ai = conn.execute(
            "SELECT COUNT(*) n FROM t_topic WHERE profile_id=? "
            "AND discovery_channel='ai_search' AND created_at >= ?",
            (PROFILE_DEFAULT, since)).fetchone()["n"]
        if n_frontier == 0 and n_ai == 0:
            checks.append({"name": "搜索层执行", "level": WARN,
                           "msg": "近 24h frontier 回填 0 次、ai_search 产出 0 条——搜索层未执行，"
                                  "按 SKILL.md 补一轮 prospect plan 搜索 + frontier result 回填再收工"})
        else:
            checks.append({"name": "搜索层执行", "level": OK,
                           "msg": f"近 24h frontier 回填 {n_frontier} 次 · ai_search 产出 {n_ai} 条"})
    except sqlite3.Error:
        pass
    return checks


def run() -> int:
    """CLI 入口：打印体检报告，返回退出码。"""
    from db import get_connection
    conn = get_connection()
    try:
        checks = run_checks(conn)
    finally:
        conn.close()
    crit = 0
    print("[doctor] 雷达体检 ·", datetime.now().strftime("%Y-%m-%d %H:%M"))
    for c in checks:
        if c["level"] == CRIT:
            crit += 1
        print(f"  {_ICON[c['level']]} {c['name']}：{c['msg']}")
    if crit:
        print(f"[doctor] {crit} 项 CRIT——每日自动化/采集链路需要人工介入")
    else:
        print("[doctor] 无 CRIT 项，链路健康")
    return 1 if crit else 0
