"""
info-gap-radar · 评分引擎（羊毛价值分，2026-09-25 铁律版）

唯一排序口径（README §三，2026-09-28 ADR 0004 重修）：源层级 > 截止近 > 新鲜度，
由 digest._ledger_sort_key 落实；est_value 退出排序、只作展示。本模块生产配套的
"综合分"（价值/紧迫/便利三维加权和，1-5）与 ¥ 估值锚（value_est → t_topic.est_value_cny）。

三维量化（零依赖、可解释启发式）：
  - 价值(value)        : 信息差强度 = 信源获取成本稀缺度（_SOURCE_SCARCITY：L2-L4 过墙/
                         登录态/深水高，L0 大众热榜低）。认知密度轴已删（技术长文≠羊毛）。
  - 紧迫(urgency)      : 按 next_verify_due / launch_date 距今天数映射
                         （≤1天=5, ≤3天=4, ≤7天=3, ≤30天=2, 长期=1）；EXPIRED=1；
                         无窗口按 限时/新闻/常青 三分。
  - 获取便利度(access) : 按 ai_vendor_welfare_type 映射，extra_json.risk_control_strength 下调。
权重取自 t_weight_config(config_name='current')，默认 0.4/0.4/0.2。

历史包袱（2026-09-25 删除，见 README §一铁律）：个人化五轴（identity_fit / novelty /
direction）、认知密度 _DEPTH_RE、M6/M7 个人化叙事全部作废——「错过它，我会少薅到
真金白银吗」是唯一判据。t_topic_score / t_topic 的 identity_fit / novelty_score /
direction_* 列不再写入（评分时显式置 NULL），--legacy 四席简报据此优雅降级（空席合法）。
farm（薅型可行动性）保留：它为 value_est 提供福利语境，属羊毛维度不是认知维度。

落库：
  - t_topic_score  : 每次评分写一条快照（保留历史）。
  - t_topic        : 回填 value/urgency/accessibility/comprehensive/farm_*/est_value_cny；
                     personal_score = comprehensive_score（列保留作"已评分"标记与向后兼容）。

用法：
  python score.py            # 对全部可见话题打分
  python score.py --reset    # 清空快照与回填后重跑
"""

from __future__ import annotations

import argparse
import json
import re
from datetime import datetime, timezone

import persona
import value_est
import guards
from db import get_connection, PROFILE_DEFAULT, canonical_domain, registrable_domain

#: P0-b 首现加成：话题证据 raw_item 的 URL 注册域 ∈ t_anomaly_signal(status='new')
#: （首次出现的平台/域名），客观分（综合优先级）额外 +0.25（封顶 5.0）。
#: 新平台首现 = 行动时间差的起点，是信息差本体，羊毛口径下保留。
FIRST_APPEAR_BONUS = 0.25


def _parse_dt(s: str | None):
    if not s:
        return None
    s = s.strip().replace("Z", "+00:00")
    try:
        dt = datetime.fromisoformat(s)
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt


def _days_until(s: str | None) -> float | None:
    dt = _parse_dt(s)
    if dt is None:
        return None
    now = datetime.now(timezone.utc)
    return (dt - now).total_seconds() / 86400.0


def _parse_extra(topic: dict) -> dict:
    ej = topic.get("extra_json")
    if not ej:
        return {}
    try:
        return json.loads(ej) if isinstance(ej, str) else (ej or {})
    except (json.JSONDecodeError, TypeError):
        return {}


#: 获取成本分层。信息差 = 行动时间差 + 行动路径差，因此**稀缺度按信源类型的获取难度**
#: 给分，而不是按内容看起来多热闹：L2-L4（浏览器过墙/登录态/社区深水/手动勘探）→ 高稀缺；
#: L0（大众热榜聚合）→ 低稀缺。
_SOURCE_SCARCITY = {
    # 浏览器通道（过 Cloudflare / 有头窗口）——最难付的成本，独家福利富矿
    "BROWSER_DISCOURSE": 1.00,
    "DISCOURSE_JSON": 0.95,
    "MANUAL": 0.90,
    "ATOM": 0.85,
    "V2EX_API": 0.80,
    "RSS": 0.75,
    "JSON_API": 0.75,
    "GITHUB_TRENDING": 0.72,
    "GITHUB_COMMITS": 0.70,
    "HF_MODELS": 0.70,
    "ARXIV": 0.85,
    # 官方页盯梢（2026-09-25）：厂商活动页/竞赛官网/changelog 的一手变化，仅次于过墙通道
    "WEB_PAGE_WATCH": 0.92,
    # 社区 / 视频平台
    "TELEGRAM_WEB": 0.60,
    "BILIBILI_POPULAR": 0.55,
    # 一手官方页面（权威但不稀缺）
    "HTML_LIST": 0.40,
    # L0 大众热榜聚合：人人都能刷到，信息差最低
    "NEWSNOW_API": 0.30,
    "REBANG": 0.25,
    "TOHUB": 0.25,
}
_DEFAULT_SCARCITY = 0.35  # 未登记类型按"偏大众"处理，避免未知源白拿高分

#: 时效信号（无明确截止窗口时用于区分"限时 vs 常青"）
_PERISHABLE_RE = re.compile(r"限时|截止|最后一天|今晚|今日内|明天|即将|本周|仅剩|先到先得|名额")
_NEWSY_RE = re.compile(r"快讯|电，|电\s|\d+月\d+日|收评|午评|盘前|盘中|消息称|据悉|宣布|回应")


def derive_value(topic: dict, scarcity: float | None = None) -> float:
    """价值 = 信息差强度（信源获取成本稀缺度），夹取 1-5。

    - 有迁移保留的 info_gap_degree（老库归档）→ 直接沿用，向后兼容；
    - 否则由稀缺度派生：`1.6 + 1.9 × scarcity`。过墙深水（scarcity≈1）≈3.5，
      大众热榜（scarcity≈0.25）≈2.1——"没人肯爬的地方"高于"人人能刷的热榜"。
    - 认知密度轴已删（2026-09-25 铁律）：技术长文不因为"有营养"就是羊毛。
    - 生活/情感/消费噪声（guards.is_life_noise）→ 价值打 0.55 折：
      **获取成本高 ≠ 有价值**，社区水帖不因为难爬就变成信息差。
    """
    d = topic.get("info_gap_degree")
    if d is not None:
        return float(max(1.0, min(5.0, d)))
    if scarcity is None:
        scarcity = _DEFAULT_SCARCITY
    raw = 1.6 + 1.9 * scarcity
    if guards.is_life_noise(topic.get("title")):
        raw *= 0.55
    return float(max(1.0, min(5.0, raw)))


def derive_urgency(topic: dict) -> float:
    """紧迫：按截止/核实窗口映射；无窗口时按"限时型 / 新闻型 / 常青型"三分。

    限时型（先到先得/截止/今晚）=4.0，新闻型（快讯/电讯/日期电头）=2.0，
    常青型（项目/长文）=1.0——与羊毛口径一致：快过期的才值得马上动手。
    """
    if topic.get("status") == "EXPIRED":
        return 1.0
    due = topic.get("next_verify_due") or topic.get("launch_date")
    days = _days_until(due)
    if days is None:
        title = f"{topic.get('title') or ''} {str(topic.get('summary') or '')[:120]}"
        if _PERISHABLE_RE.search(title):
            return 4.0
        if _NEWSY_RE.search(title):
            return 2.0
        return 1.0  # 常青内容：不用急着动手
    if days <= 1:
        return 5.0
    if days <= 3:
        return 4.0
    if days <= 7:
        return 3.0
    if days <= 30:
        return 2.0
    return 1.0


# 福利类型 → 基础获取便利度
_WELFARE_ACCESS = {
    "免费额度": 4.0,
    "永久免费": 5.0,
    "跨界福利": 4.0,
    "内测名额": 2.0,
    "赛事": 3.0,
}


def derive_accessibility(topic: dict) -> float:
    """获取便利度：福利类型为主，风控强度下调。"""
    w = topic.get("ai_vendor_welfare_type") or ""
    base = None
    for k, v in _WELFARE_ACCESS.items():
        if k in w:
            base = v
            break
    if base is None:
        base = 4.0
    # 风控强度下调（extra_json.risk_control_strength 1-5）
    ej = _parse_extra(topic)
    rcs = ej.get("risk_control_strength")
    if isinstance(rcs, (int, float)):
        if rcs >= 4:
            base = min(base, 2.0)
        elif rcs >= 3:
            base = min(base, 3.0)
        elif rcs >= 1:
            base = min(base, 4.0)
    return float(base)


def _load_weights(conn):
    """读取三维权重；缺列/缺行都退回默认，保证老库也能跑。"""
    try:
        w = conn.execute(
            """
            SELECT value_weight, urgency_weight, accessibility_weight
            FROM t_weight_config WHERE config_name='current' ORDER BY id DESC LIMIT 1
            """
        ).fetchone()
    except Exception:
        w = None
    if not w:
        return 0.4, 0.4, 0.2
    return (
        w["value_weight"] if w["value_weight"] is not None else 0.4,
        w["urgency_weight"] if w["urgency_weight"] is not None else 0.4,
        w["accessibility_weight"] if w["accessibility_weight"] is not None else 0.2,
    )


def run_score(conn) -> dict:
    """对全部可见话题计算羊毛综合分并落库。返回统计。

    个人化五轴已废（2026-09-25）：identity_fit / novelty_score / direction_* 显式置 NULL，
    personal_score = comprehensive_score（"已评分"标记 + 向后兼容列）。
    """
    wv, wu, wa = _load_weights(conn)
    topics = conn.execute(
        """
        SELECT id, legacy_id, title, summary, status, info_gap_degree,
               next_verify_due, launch_date, applicable_profiles,
               ai_vendor_welfare_type, platform_command, extra_json
        FROM t_topic
        WHERE profile_id=? AND deleted=0
          AND status NOT IN ('MERGED', 'DISCARDED')
        """,
        (PROFILE_DEFAULT,),
    ).fetchall()

    # P0-b 首现加成预载：
    # 1) 反常信号(new) 的注册域集合（detect_anomaly 已在 pipeline 3.5 阶段写入）
    anomaly_rows = conn.execute(
        "SELECT signal_value FROM t_anomaly_signal WHERE signal_type='domain' AND status='new'"
    ).fetchall()
    anomaly_new = {
        registrable_domain(canonical_domain(r["signal_value"]) or "")
        for r in anomaly_rows if r["signal_value"]
    }
    # 2) 话题 → 证据 raw_item URL 注册域集合（一次查出，避免 N+1）
    ev_rows = conn.execute(
        """
        SELECT rel.topic_id AS tid, ri.url AS url
        FROM t_topic_source_rel rel
        JOIN t_raw_item ri ON ri.id = rel.raw_item_id
        WHERE ri.url IS NOT NULL AND ri.url != ''
        """
    ).fetchall()
    topic_domains: dict[int, set] = {}
    for r in ev_rows:
        d = canonical_domain(r["url"])
        if not d:
            continue
        topic_domains.setdefault(r["tid"], set()).add(registrable_domain(d))

    # 3) 话题 → 证据信源类型的最大稀缺度（价值轴输入）
    src_rows = conn.execute(
        """
        SELECT rel.topic_id AS tid, s.source_type AS st
        FROM t_topic_source_rel rel
        JOIN t_raw_item ri ON ri.id = rel.raw_item_id
        JOIN t_source s ON s.id = ri.source_id
        """
    ).fetchall()
    topic_scarcity: dict[int, float] = {}
    for r in src_rows:
        sc = _SOURCE_SCARCITY.get(r["st"], _DEFAULT_SCARCITY)
        tid = r["tid"]
        if sc > topic_scarcity.get(tid, -1.0):
            topic_scarcity[tid] = sc

    stats = {"scored": 0, "main_track": 0, "first_appearance": 0, "has_value": 0}
    comp_values: list[float] = []
    for t in topics:
        td = dict(t)
        v = derive_value(td, topic_scarcity.get(td["id"]))
        u = derive_urgency(td)
        a = derive_accessibility(td)
        comp = round(v * wv + u * wu + a * wa, 3)
        comp_values.append(comp)

        # —— P0-b 首现加成：证据 URL 注册域命中反常信号(new) → 客观分加权 ——
        is_first = bool(topic_domains.get(td["id"], set()) & anomaly_new)
        if is_first:
            comp = round(min(5.0, comp + FIRST_APPEAR_BONUS), 3)
            stats["first_appearance"] += 1

        # 薅型可行动性（羊毛维度，保留）：喂 value_est 的福利语境 + farm_tags 展示
        farm = persona.detect_farm(td)
        fscore = farm["score"]
        ftags = ",".join(farm["tags"])
        if persona.is_main_track(farm):
            stats["main_track"] += 1

        # P0-2：真实价值估算（¥），存入 t_topic.est_value_cny——排序字典序的第一键
        ev = value_est.estimate_value_cny(
            td.get("title", ""), ftags, td.get("ai_vendor_welfare_type") or ""
        )
        if ev:
            stats["has_value"] += 1

        igd = td.get("info_gap_degree")
        conn.execute(
            """
            INSERT INTO t_topic_score (
                topic_id, profile_id, value_score, urgency_score,
                accessibility_score, comprehensive_score,
                farm_score, personal_score, info_gap_degree
            ) VALUES (?,?,?,?,?,?,?,?,?)
            """,
            (td["id"], PROFILE_DEFAULT, v, u, a, comp, fscore, comp, igd),
        )
        conn.execute(
            """
            UPDATE t_topic
            SET value_score=?, urgency_score=?, accessibility_score=?, comprehensive_score=?,
                farm_score=?, farm_tags=?, personal_score=?, est_value_cny=?,
                identity_fit=NULL, novelty_score=NULL,
                direction_fit=NULL, direction_tags=NULL
            WHERE id=?
            """,
            (v, u, a, comp, fscore, ftags, comp, ev, td["id"]),
        )
        stats["scored"] += 1

    conn.commit()
    # 区分度自检：客观分唯一值个数（防止评分退化成常量、排序失锚）
    if comp_values:
        uniq = len(set(comp_values))
        stats["comp_unique"] = uniq
        stats["comp_top"] = round(max(comp_values), 2)
        stats["comp_low"] = round(min(comp_values), 2)
        top1 = max(set(comp_values), key=comp_values.count)
        stats["comp_flat_share"] = round(comp_values.count(top1) / len(comp_values), 3)
    return stats


def reset_score(conn):
    """清空评分快照与 t_topic 回填列，便于重跑。"""
    conn.execute("PRAGMA foreign_keys = OFF")
    conn.execute("DELETE FROM t_topic_score")
    conn.execute(
        "UPDATE t_topic SET value_score=NULL, urgency_score=NULL, accessibility_score=NULL,"
        " comprehensive_score=NULL, identity_fit=NULL, farm_score=NULL, farm_tags=NULL,"
        " personal_score=NULL, novelty_score=NULL, direction_fit=NULL, direction_tags=NULL"
    )
    conn.execute("PRAGMA foreign_keys = ON")
    conn.commit()


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--reset", action="store_true")
    args = ap.parse_args()
    conn = get_connection()
    try:
        if args.reset:
            reset_score(conn)
            print("[score] 已重置评分快照与回填列")
        stat = run_score(conn)
        rows = conn.execute(
            """
            SELECT legacy_id, title, comprehensive_score, farm_score, farm_tags, est_value_cny
            FROM t_topic WHERE personal_score IS NOT NULL
            ORDER BY personal_score DESC LIMIT 8
            """
        ).fetchall()
        print(f"[score] 已评分 {stat['scored']} 条话题"
              f"（可多号+可循环 {stat['main_track']} 条，首现加成 {stat['first_appearance']} 条，"
              f"¥估值锚定 {stat['has_value']} 条）")
        if stat.get("comp_unique"):
            print(f"  综合分区分度: 不同取值 {stat['comp_unique']} 个 | 区间 "
                  f"{stat['comp_low']}~{stat['comp_top']} | 最大同值占比 {stat['comp_flat_share']:.1%}")
        print("  Top8 按综合分（排序字典序的末位 tiebreaker；榜首由 ¥估值/路径/富化/截止决定）:")
        for r in rows:
            tags = r["farm_tags"] or "-"
            ev = f"¥{r['est_value_cny']:.0f}" if r["est_value_cny"] else "—"
            print(f"   {r['legacy_id']} {r['title'][:24]:24} | {r['comprehensive_score']:.2f}"
                  f" | 薅 {r['farm_score']:.1f} {tags:10} | {ev}")
    finally:
        conn.close()




# ---- 词表外置回填（specs/002 批 1-2 / ADR 0017）：ext 缺失=no-op，malformed=fail-loud ----
try:
    import wordlists as _wordlists
    _wordlists.backfill(__name__)
except ImportError:
    pass


if __name__ == "__main__":
    main()
