"""
info-gap-radar · 信源质量量化 + 话题圈层标签（M5）

两块职责，零依赖（仅标准库：sqlite3 / json / datetime / re）：

① 信源质量量化（t_source_quality 四维评分）
   对每条 ACTIVE 信源计算：
     - freshness_score   时效健康度：上次成功抓取距今 vs crawl_interval，叠加连续失败惩罚
     - coverage_score    覆盖度：本信源贡献了多少「不同话题」的证据（越多越有价值）
     - accuracy_score    准确度：RSS/ATOM 结构化源基线更高，连续失败降分，有贡献加成
     - diversity_score   多样性：本信源独占（仅它发现）的话题比例，越高代表互补价值越大
   综合 composite = 0.30×fresh + 0.30×cov + 0.25×acc + 0.15×div
   → quality_tier（A/B/C/D）→ 写回 t_source.quality_tier，并据 tier 调整 t_source.crawl_interval_minutes
     （A/B 维持；C ×1.5；D ×2.0；连续失败≥3 再 ×2.0 回退）。
   这就是「分层调度」：低质/高失败信源被降频，高质量信源保持高频。

② 话题圈层标签（t_topic.circle_code）
   以话题关联信源（t_topic_source_rel → t_source.category_code）的「类目多数」作为圈层；
   未关联话题（28 条存量 legacy）用 ai_vendor_welfare_type / discovery_channel / 标题关键词嗅探兜底。
   之后 query --circle X 即可按圈层过滤（M4 的过滤器此前因全 general 而失效）。

用法：
  python quality.py                # 全量重算信源质量 + 重打话题圈层
  python quality.py --reset        # 清空 t_source_quality 后重算
  python quality.py --circle-only  # 仅重打话题圈层（不动信源质量）
"""

from __future__ import annotations

import argparse
import re
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path

from db import DEFAULT_DB_PATH, get_connection, PROFILE_DEFAULT

ROOT = Path(__file__).resolve().parent.parent

# ---- 评分权重与阈值 ----
W_FRESH = 0.30
W_COVER = 0.30
W_ACC = 0.25
W_DIV = 0.15

TIER_A = 0.75
TIER_B = 0.55
TIER_C = 0.35

COVERAGE_TARGET = 5  # 贡献 5 个不同话题即满分覆盖度

# tier → crawl_interval 倍率
TIER_INTERVAL_MULT = {"A": 1.0, "B": 1.0, "C": 1.5, "D": 2.0}
FAIL_BACKOFF_THRESHOLD = 3
FAIL_BACKOFF_MULT = 2.0


def _now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def _parse_iso(s: str | None) -> datetime | None:
    if not s:
        return None
    try:
        dt = datetime.fromisoformat(s.replace("Z", "+00:00"))
    except ValueError:
        # 兼容历史畸形格式（如缺秒/点的 %H:%M:%fZ）
        m = re.match(r"(\d{4}-\d{2}-\d{2}T\d{2}:\d{2}):(\d{2})(\d{3,})?Z", s)
        if not m:
            return None
        frac = (m.group(3) or "0")[:6].ljust(6, "0")
        try:
            dt = datetime.fromisoformat(f"{m.group(1)}:{m.group(2)}.{frac}+00:00")
        except ValueError:
            return None
    return dt


# ---------------- ① 信源质量四维评分 ----------------

def _distinct_topics(conn, source_id: int) -> int:
    r = conn.execute(
        "SELECT COUNT(DISTINCT topic_id) n FROM t_topic_source_rel WHERE source_id=?",
        (source_id,),
    ).fetchone()
    return int(r["n"]) if r else 0


def score_freshness(source: dict, now: datetime) -> float:
    """时效健康度 0-1：最近抓取得分高；从未抓取给中性 0.4；连续失败降分。"""
    last = _parse_iso(source.get("last_crawl_at"))
    fails = int(source.get("consecutive_fail_count") or 0)
    if last is None:
        base = 0.4
    else:
        age_h = (now - last).total_seconds() / 3600.0
        interval = int(source.get("crawl_interval_minutes") or 240)
        if age_h <= interval:
            base = 1.0
        elif age_h <= 2 * interval:
            base = 0.7
        elif age_h <= 4 * interval:
            base = 0.4
        else:
            base = 0.2
    base -= 0.1 * min(fails, 5)
    return max(0.0, min(1.0, base))


def score_coverage(conn, source_id: int) -> float:
    """覆盖度 0-1：贡献的不同话题数 / 目标值。"""
    n = _distinct_topics(conn, source_id)
    if n == 0:
        return 0.1  # 抓过但还没产出话题，给低分而非零
    return min(1.0, n / COVERAGE_TARGET)


def score_accuracy(source: dict, has_contributed: bool) -> float:
    """准确度 0-1：结构化源（RSS/ATOM）基线更高；连续失败降分；有贡献加成。"""
    base = 0.9 if source.get("source_type") in ("RSS", "ATOM") else 0.7
    fails = int(source.get("consecutive_fail_count") or 0)
    base -= 0.15 * min(fails, 3)
    if has_contributed:
        base += 0.1
    return max(0.0, min(1.0, base))


def score_diversity(conn, source_id: int, distinct_topics: int) -> float:
    """多样性 0-1：本信源独占（仅它关联）的话题占其总话题的比例。"""
    if distinct_topics == 0:
        return 0.0
    excl = conn.execute(
        """
        SELECT COUNT(*) n FROM (
            SELECT topic_id FROM t_topic_source_rel WHERE source_id=?
            GROUP BY topic_id
            HAVING COUNT(DISTINCT source_id) = 1
        )
        """,
        (source_id,),
    ).fetchone()["n"]
    return min(1.0, excl / distinct_topics)


def tier_of(composite: float) -> str:
    if composite >= TIER_A:
        return "A"
    if composite >= TIER_B:
        return "B"
    if composite >= TIER_C:
        return "C"
    return "D"


def adjusted_interval(base_interval: int | None, tier: str, fails: int) -> int:
    base = int(base_interval or 240)
    mult = TIER_INTERVAL_MULT.get(tier, 1.0)
    if fails >= FAIL_BACKOFF_THRESHOLD:
        mult *= FAIL_BACKOFF_MULT
    return int(base * mult)


def run_quality(conn, reset: bool = False) -> dict:
    """全量重算信源质量，写 t_source_quality + 回写 t_source 的 tier 与 crawl_interval。"""
    if reset:
        conn.execute("DELETE FROM t_source_quality")
        conn.commit()

    now = datetime.now(timezone.utc)
    sources = conn.execute(
        """
        SELECT id, name, source_type, category_code, crawl_interval_minutes,
               consecutive_fail_count, last_crawl_at
        FROM t_source
        WHERE profile_id=? AND deleted=0 AND source_type <> 'MANUAL'
        ORDER BY id
        """,
        (PROFILE_DEFAULT,),
    ).fetchall()

    tier_counter = Counter()
    interval_changes = 0
    for s in sources:
        s = dict(s)  # sqlite3.Row 无 .get，转 dict 统一访问
        sid = int(s["id"])
        distinct = _distinct_topics(conn, sid)
        has_contributed = distinct > 0

        fresh = score_freshness(s, now)
        cov = score_coverage(conn, sid)
        acc = score_accuracy(s, has_contributed)
        div = score_diversity(conn, sid, distinct)
        composite = W_FRESH * fresh + W_COVER * cov + W_ACC * acc + W_DIV * div
        tier = tier_of(composite)
        tier_counter[tier] += 1

        # 保留最新一张快照：先删后插（t_source_quality 无 source 唯一约束）
        conn.execute("DELETE FROM t_source_quality WHERE source_id=?", (sid,))
        conn.execute(
            """
            INSERT INTO t_source_quality (
                source_id, profile_id, freshness_score, coverage_score,
                accuracy_score, diversity_score, quality_tier,
                window_start, window_end, computed_at
            ) VALUES (?,?,?,?,?,?,?,?,?,?)
            """,
            (
                sid, PROFILE_DEFAULT, round(fresh, 4), round(cov, 4),
                round(acc, 4), round(div, 4), tier,
                s["last_crawl_at"], _now_iso(), _now_iso(),
            ),
        )

        # 分层调度：回写 tier + 调整抓取间隔
        new_interval = adjusted_interval(
            s["crawl_interval_minutes"], tier, int(s["consecutive_fail_count"] or 0)
        )
        if new_interval != int(s["crawl_interval_minutes"] or 0):
            interval_changes += 1
        conn.execute(
            "UPDATE t_source SET quality_tier=?, crawl_interval_minutes=? WHERE id=?",
            (tier, new_interval, sid),
        )

    conn.commit()
    return {
        "sources": len(sources),
        "tiers": dict(tier_counter),
        "interval_changes": interval_changes,
    }


# ---------------- ② 话题圈层标签 ----------------

# ai_vendor_welfare_type → circle_code 兜底映射
WELFARE_CIRCLE = {
    "免费额度": "ai_vendor_free_quota",
    "跨界福利": "ai_vendor_crossover_welfare",
    "内测名额": "ai_beta_recruitment",
    "赛事": "ai_competition_domestic",
}
# discovery_channel → circle_code 兜底映射
DISCOVERY_CIRCLE = {
    "user_reported": "launch_intercept",
    "launch_intercept": "launch_intercept",
    "cross_circle": "consumer_auxiliary",
    "time_window": "time_window_interception",
    "active_scan": "general",
}

# 标题/摘要关键词 → circle_code（兜底，按优先级匹配）
KEYWORD_CIRCLE = [
    (("学生", "student", "教育", "校园"), "student_discounts"),
    (("赛事", "挑战赛", "大赛", "hackathon", "竞赛", "比赛"), "ai_competition_domestic"),
    (("开发者", "developer", "github", "云", "算力", "gpu", "ide"), "developer_benefits"),
    (("token", "额度", "免费", "free", "api"), "ai_vendor_free_quota"),
    (("国补", "口令", "会员", "限免", "福利码", "信用卡"), "consumer_auxiliary"),
]


def _heuristic_circle(t: dict) -> str:
    """未关联话题的圈层兜底：福利类型 → 发现渠道 → 关键词嗅探 → general。"""
    w = (t.get("ai_vendor_welfare_type") or "").strip()
    if w and w in WELFARE_CIRCLE:
        return WELFARE_CIRCLE[w]
    d = (t.get("discovery_channel") or "").strip()
    if d and d in DISCOVERY_CIRCLE:
        return DISCOVERY_CIRCLE[d]
    text = ((t.get("title") or "") + " " + (t.get("summary") or "")).lower()
    for kws, circle in KEYWORD_CIRCLE:
        if any(k in text for k in kws):
            return circle
    return "general"


def tag_circles(conn) -> dict:
    """以关联信源类目大多数为圈层；未关联话题走启发式。返回统计。"""
    # 关联话题：聚合 (topic_id, category_code) 的关联数
    rows = conn.execute(
        """
        SELECT r.topic_id AS tid, s.category_code AS cat, COUNT(*) n
        FROM t_topic_source_rel r
        JOIN t_source s ON s.id = r.source_id
        WHERE r.topic_id IN (
            SELECT id FROM t_topic
            WHERE profile_id=? AND deleted=0
              AND status NOT IN ('MERGED', 'DISCARDED')
        )
        GROUP BY r.topic_id, s.category_code
        """,
        (PROFILE_DEFAULT,),
    ).fetchall()

    by_topic: dict[int, list[tuple[str, int]]] = {}
    for r in rows:
        by_topic.setdefault(int(r["tid"]), []).append((r["cat"], int(r["n"])))

    tagged_by_source = 0
    for tid, cats in by_topic.items():
        cats.sort(key=lambda x: -x[1])  # 关联数最多的类目为圈层
        dominant = cats[0][0]
        conn.execute("UPDATE t_topic SET circle_code=? WHERE id=?", (dominant, tid))
        tagged_by_source += 1

    # 未关联话题：启发式兜底
    no_rel = conn.execute(
        """
        SELECT id, title, summary, ai_vendor_welfare_type, discovery_channel
        FROM t_topic
        WHERE profile_id=? AND deleted=0
          AND status NOT IN ('MERGED', 'DISCARDED')
          AND NOT EXISTS (SELECT 1 FROM t_topic_source_rel r WHERE r.topic_id = t_topic.id)
        """,
        (PROFILE_DEFAULT,),
    ).fetchall()
    tagged_by_heuristic = 0
    for t in no_rel:
        circle = _heuristic_circle(dict(t))
        conn.execute("UPDATE t_topic SET circle_code=? WHERE id=?", (circle, t["id"]))
        tagged_by_heuristic += 1

    conn.commit()
    return {
        "tagged_by_source": tagged_by_source,
        "tagged_by_heuristic": tagged_by_heuristic,
        "total": tagged_by_source + tagged_by_heuristic,
    }


def run_quality_and_circles(conn, reset: bool = False, circle_only: bool = False) -> dict:
    """M5 主入口：可选仅圈层、或质量+圈层全跑。"""
    out: dict = {}
    if not circle_only:
        out["quality"] = run_quality(conn, reset=reset)
    out["circles"] = tag_circles(conn)
    return out


def main():
    ap = argparse.ArgumentParser(description="info-gap-radar 信源质量 + 圈层标签 (M5)")
    ap.add_argument("--reset", action="store_true", help="清空 t_source_quality 后重算质量")
    ap.add_argument("--circle-only", action="store_true", help="仅重打话题圈层（不动信源质量）")
    args = ap.parse_args()
    conn = get_connection()
    try:
        stat = run_quality_and_circles(conn, reset=args.reset, circle_only=args.circle_only)
        if not args.circle_only:
            q = stat["quality"]
            print(f"[quality] 信源质量: {q['sources']} 条 | tier 分布 {q['tiers']} | 间隔调整 {q['interval_changes']} 条")
        c = stat["circles"]
        print(f"[quality] 圈层标签: 关联命中 {c['tagged_by_source']} | 启发式兜底 {c['tagged_by_heuristic']} | 合计 {c['total']}")
    finally:
        conn.close()


if __name__ == "__main__":
    main()
