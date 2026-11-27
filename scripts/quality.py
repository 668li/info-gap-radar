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
import json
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

# ---- ADR 0012 阶段 2.1：间隔复利的基准锚与硬钳制 ----
#
# 缺陷：adjusted_interval() 过去以**当前** crawl_interval_minutes 为基数乘 tier
# 倍率，而 run_quality 每日全量重算（pipeline step 6）且无基准锚 ⇒ C/D 级源每轮
# 累乘。实测 2026-09-30 有 99 个源的 crawl_interval_minutes > 100,000 分钟，最大
# 2,764,800 分钟（5.25 年）——源被悄悄饿死到永远不再被抓，且没有任何审计留痕。
#
# 修法：把「基准」一次性锚进 extra_config.base_interval，之后每轮都以基准为
# 基数重算（幂等），再钳到 [INTERVAL_FLOOR, INTERVAL_CEIL]。
INTERVAL_FLOOR = 60      # 分钟；与 fetcher._TUNE_FLOOR 对齐
INTERVAL_CEIL = 1440     # 分钟；与 fetcher._TUNE_CEIL / source_health.DEMOTE_CEIL 对齐
DEFAULT_INTERVAL_MIN = 240
BASE_INTERVAL_KEY = "base_interval"
# 间隔变化超过此比例才写审计，避免每日全量重算刷屏
INTERVAL_AUDIT_RATIO = 0.20
INTERVAL_AUDIT_ACTION = "quality_interval_change"
# frequency → 基准分钟（与 migrate.FREQ_INTERVAL 同值；首次锚定时用）
FREQUENCY_BASE = {"daily": 240, "every_12h": 720, "weekly_monday": 1440,
                  "weekly_rotation": 1440}

# ---- ADR 0019 阶段 3：分层基准（T0/T1/T2）----
#
# ADR 0012 的基准锚解决了「间隔复利饿死」，但锚的**来源**仍是 frequency（一个粗粒度
# 声明），于是不同性质的信源共用同一批基准：热榜聚合与官网公告都是 240 分钟。
# 实测证据：近 7 天 top10 源占入库量 58%，其中微博热搜/今日热榜这类 7 天灌 1,100+
# 条却与 AI 羊毛无关；而 15 个官网盯梢源全历史产出 0 条真羊毛。两者都不该和
# 策展频道按同一节奏抓。
#
# 分层只调频不删源（2026-10-04 用户拍板）——删源是不可逆降权，在金标只有 6 条正例
# 的规模下没有统计依据（ADR 0012 已定：能做的只有降频，不是暂停）。
#
# T0 与 T1 同为 60 分钟不是偷懒：T0 的分钟级节奏由 tg_watch 的独立间隔
# （T0_INTERVAL_MIN=2 分钟，计划任务每 2 分钟唤醒）驱动，这里的 60 只是
# 「分钟层停摆时」的全量扫描兜底。
TIER_BASE_INTERVAL_MIN = {"T0": 60, "T1": 60, "T2": 1440}
TIER_KEY = "tier"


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
    """以**基准**间隔计算目标间隔，并钳到 [INTERVAL_FLOOR, INTERVAL_CEIL]。

    base_interval 必须传基准（extra_config.base_interval），不能传当前值——
    传当前值就是 ADR 0012 修掉的复利缺陷。钳制是第二道保险：即使基准本身
    离谱（历史脏数据 / 手工改坏），也不会再产出「5 年一抓」这种饿死值。
    """
    base = int(base_interval or DEFAULT_INTERVAL_MIN)
    mult = TIER_INTERVAL_MULT.get(tier, 1.0)
    if fails >= FAIL_BACKOFF_THRESHOLD:
        mult *= FAIL_BACKOFF_MULT
    return max(INTERVAL_FLOOR, min(INTERVAL_CEIL, int(base * mult)))


def _load_extra(raw: str | None) -> dict:
    """解析 t_source.extra_config；非法/非 dict 一律降级为空 dict（不抛）。"""
    try:
        cfg = json.loads(raw or "{}")
    except (ValueError, TypeError):
        return {}
    return cfg if isinstance(cfg, dict) else {}


def resolve_base_interval(cfg: dict, frequency: str | None, fallback: int) -> int:
    """取基准间隔：显式分层 > 已锚基准 > frequency 兜底。

    ADR 0019 阶段 3：分层标记优先于既有锚。显式分层是一次有据可依的决策
    （T0=策展频道 / T1=官方公告 / T2=热榜聚合兜底），它的优先级高于 frequency
    这种粗粒度声明。分层被撤掉时回落到原有锚，不留任何半吊子状态。

    本函数**不改 cfg**：调用方 run_quality 负责把返回值写回 cfg 作为新锚，
    写回后每轮重算都以它为基数——ADR 0012 的幂等性由此保持。
    """
    tier_base = TIER_BASE_INTERVAL_MIN.get(cfg.get(TIER_KEY))
    if tier_base is not None:
        return tier_base
    anchored = cfg.get(BASE_INTERVAL_KEY)
    if anchored is not None:
        try:
            return max(INTERVAL_FLOOR, min(INTERVAL_CEIL, int(anchored)))
        except (TypeError, ValueError):
            pass  # 锚损坏 → 重新落一个
    return max(INTERVAL_FLOOR, min(INTERVAL_CEIL,
                                   int(FREQUENCY_BASE.get(frequency or "", fallback))))


def run_quality(conn, reset: bool = False) -> dict:
    """全量重算信源质量，写 t_source_quality + 回写 t_source 的 tier 与 crawl_interval。"""
    if reset:
        conn.execute("DELETE FROM t_source_quality")
        conn.commit()

    now = datetime.now(timezone.utc)
    sources = conn.execute(
        """
        SELECT id, name, source_type, category_code, crawl_interval_minutes,
               consecutive_fail_count, last_crawl_at, status, frequency, extra_config
        FROM t_source
        WHERE profile_id=? AND deleted=0 AND source_type <> 'MANUAL'
        ORDER BY id
        """,
        (PROFILE_DEFAULT,),
    ).fetchall()

    tier_counter = Counter()
    interval_changes = 0
    anchored = 0          # 本轮新落下 base_interval 锚的源数
    skipped_paused = 0    # PAUSED 源只算分不写间隔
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

        # ADR 0012 阶段 2.1/2.2：基准锚 + 只对 ACTIVE 写间隔
        cfg = _load_extra(s.get("extra_config"))
        base = resolve_base_interval(cfg, s.get("frequency"), DEFAULT_INTERVAL_MIN)
        if cfg.get(BASE_INTERVAL_KEY) != base:
            cfg[BASE_INTERVAL_KEY] = base
            anchored += 1
        new_interval = adjusted_interval(base, tier, int(s["consecutive_fail_count"] or 0))
        old_interval = int(s["crawl_interval_minutes"] or 0)

        if s["status"] == "ACTIVE":
            if new_interval != old_interval:
                interval_changes += 1
                # 变化超阈值才留痕：每日全量重算时小幅抖动不该刷屏 t_audit_log
                if old_interval and abs(new_interval - old_interval) / old_interval > INTERVAL_AUDIT_RATIO:
                    conn.execute(
                        """INSERT INTO t_audit_log
                               (profile_id, actor, action, target_type, target_id, detail)
                           VALUES (?, 'system', ?, 'source', ?, ?)""",
                        (PROFILE_DEFAULT, INTERVAL_AUDIT_ACTION, str(sid),
                         json.dumps({"name": s["name"], "tier": tier,
                                     "from": old_interval, "to": new_interval,
                                     "base": base},
                                    ensure_ascii=False)),
                    )
            conn.execute(
                "UPDATE t_source SET quality_tier=?, crawl_interval_minutes=?, "
                "extra_config=? WHERE id=?",
                (tier, new_interval, json.dumps(cfg, ensure_ascii=False), sid),
            )
        else:
            # PAUSED 源：tier 照算（看板要用），间隔与 extra_config 一律不动
            skipped_paused += 1
            conn.execute(
                "UPDATE t_source SET quality_tier=? WHERE id=?", (tier, sid))

    conn.commit()
    return {
        "sources": len(sources),
        "tiers": dict(tier_counter),
        "interval_changes": interval_changes,
        "anchored": anchored,
        "skipped_paused": skipped_paused,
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
    (("学生", "student", "教育", "校园", "学生包", "student pack", "开学季"), "student_discounts"),
    (("赛事", "挑战赛", "大赛", "hackathon", "竞赛", "比赛"), "ai_competition_domestic"),
    # 2026-09-30 补：内测/公测/beta 族归内测招募圈（此前「XX公测」标题落 general）；
    # 第二轮并入资格/身份族（白名单/体验官/众测/insider）
    (("内测", "公测", "邀测", "灰度", "抢先体验", "白名单", "体验官", "内测员",
      "众测", "尝鲜", "种子用户", "testflight", "beta", "waitlist", "early access",
      "insider", "canary", "preview program", "early adopter"),
     "ai_beta_recruitment"),
    # 第二轮：开发者计划/初创包归开发者福利圈
    (("开发者", "developer", "github", "云", "算力", "gpu", "ide",
      "开发者计划", "startup program", "初创"), "developer_benefits"),
    # 第二轮：空投/赠金/码族发放形态归免费额度圈
    (("token", "额度", "免费", "free", "api", "空投", "赠金", "抵扣金", "体验金",
      "兑换码", "激活码", "序列号", "大礼包", "礼包", "代金券", "airdrop", "credits"),
     "ai_vendor_free_quota"),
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




# ---- 词表外置回填（specs/002 批 1-2 / ADR 0017）：ext 缺失=no-op，malformed=fail-loud ----
try:
    import wordlists as _wordlists
    _wordlists.backfill(__name__)
except ImportError:
    pass


if __name__ == "__main__":
    main()
