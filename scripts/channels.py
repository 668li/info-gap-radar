"""
info-gap-radar · 渠道·信号扫描轴（M6 重构，第一步）

第一性原理：一条信息差 = 身份相关 × 时效窗口 × 渠道隔离 × 可行动。
其中"从哪冒出来、何时冒出来、谁先看见"是**渠道与信号属性**，与"领域(长什么样)"正交。
原设计把 category_code（领域/信号模式标签）当成扫描轴，导致新奇、私域、跨身份价值结构性漏抓。

本模块把扫描主轴从"领域"改为"渠道·信号"：
- CHANNEL_TAXONOMY：去哪捞（发现渠道），才是真正的捕获面。
- SIGNAL_PATTERNS：捞什么形态（上线红利/内测/限时口令/赛事/政策窗口/限免/用户报告）。
- CATEGORY 退化为事后软标签（允许 uncategorized）。

零依赖：仅标准库。
"""

from __future__ import annotations

from db import get_connection, PROFILE_DEFAULT

# ---- 渠道·信号扫描轴（去哪捞）----
# 取自 SKILL.md §扫描频率与渠道。标记为 [无源] 的表示当前 t_source 中尚无自动化信源。
CHANNEL_TAXONOMY: dict[str, str] = {
    "official_vendor":       "厂商官方公众号/APP/微博/抖音",
    "app_store_new":         "应用商店 AI 分类新品榜",
    "product_hunt":          "Product Hunt 当日新上线",
    "github_signal":         "GitHub Trending / Release / RSSHub",
    "hn_v2ex":               "HN Show HN / V2EX 分享创造",
    "chinese_community":     "Telegram / 知识星球 / B站 / 公众号",
    "aggregator_deal":       "什么值得买 / 口令库 / 小红书",
    "competition":           "赛氪 / 牛客 / DataFountain / Kaggle / Devpost",
    "student_dev":           "GitHub Student Pack / JetBrains / free-for.dev / 国际 free tier",
    "hotlist":               "抖音 / 微博 / 百度热搜",
    # ---- 以下为结构性盲区（当前 t_source 无对应信源）----
    "user_reported":         "微信朋友圈 / 用户主动报告（人工，[无源]）",
    "cross_circle_finance":  "跨圈-金融（雪球 / 脉脉 / 券商 APP，[无源]）",
    "cross_circle_ecom":     "跨圈-跨境电商（雨果网 / 知无不言，[无源]）",
    "cross_circle_research": "跨圈-科研（小木虫 / 高校超算中心，[无源]）",
    "cross_circle_medical":  "跨圈-医疗圈（[无源]）",
    "cross_circle_legal":    "跨圈-法律圈（[无源]）",
    "live_stream":           "抖音 / 淘宝 / 快手直播（[无源]）",
    "bank_ai_card":          "银行 APP/公众号 AI 联名卡（招行/浦发/平安/农行/民生，[无源]）",
}

# ---- 信号模式（捞什么形态）----
SIGNAL_PATTERNS: dict[str, str] = {
    "launch_dividend": "新品/新版本上线 7 天内注册红利（信息差峰值窗口）",
    # 2026-09-30 beta 全族：白名单/体验官/众测/waitlist 都是同形态信息差（用户：千问内测不知道）
    "beta_recruit":    "内测 / 公测 / 白名单 / 体验官 / 众测 / 邀请制名额 / waitlist",
    "free_quota":      "免费额度 / Token / API 优惠",
    "crossover":       "AI 厂商跨界福利（千问1元柠檬水等）",
    "limited_cmd":     "平台隐藏口令 / 限时优惠码",
    "competition":     "赛事 / hackathon / 招募",
    "policy_window":   "政策申报 / 算力券 / 人才补贴窗口",
    "free_tier":       "永久免费层 / 限免",
    "user_report":     "用户报告优先（渠道盲区证据）",
}

# category_code → 主导渠道。launch_intercept 按信源名细分（应用商店/PH/GitHub/官方）。
CATEGORY_TO_CHANNEL: dict[str, str] = {
    "ai_vendor_free_quota":        "official_vendor",
    "ai_vendor_crossover_welfare": "aggregator_deal",
    "ai_beta_recruitment":         "official_vendor",
    "launch_intercept":            "app_store_new",   # 由 classify_source 按名细化
    "rsshub_pipeline":             "github_signal",
    "time_window_interception":    "hn_v2ex",
    "chinese_ai_community":        "chinese_community",
    "consumer_auxiliary":          "aggregator_deal",
    "ai_competition_domestic":     "competition",
    "ai_competition_enterprise":   "competition",
    "ai_competition_international":"competition",
    "developer_benefits":          "student_dev",
    "student_discounts":           "student_dev",
    "international_free_tier":     "student_dev",
    "hotlist_keyword_monitor":     "hotlist",
    # ---- M6 盲区补齐新增类目 → 渠道 ----
    "bank_ai_card_welfare":        "bank_ai_card",
    "cross_circle_finance_welfare": "cross_circle_finance",
    "cross_circle_ecom_welfare":   "cross_circle_ecom",
    "cross_circle_research_welfare":"cross_circle_research",
    "cross_circle_medical_welfare": "cross_circle_medical",
    "cross_circle_legal_welfare":   "cross_circle_legal",
    # ---- L2 跨圈层新增（Reddit 系 / 中文社区系，零投喂） ----
    "global_entrepreneur":        "global_entrepreneur",  # 英文全球创业者/副业圈
    "zh_community":                "chinese_community",  # 中文消费者/创作者社区
}


def classify_source(row: dict) -> str:
    """纯函数：根据 category_code + name 推断 channel_type。不触碰 DB。"""
    cat = (row.get("category_code") or "").strip()
    name = (row.get("name") or "").lower()
    base = CATEGORY_TO_CHANNEL.get(cat, "official_vendor")
    if cat == "launch_intercept":
        if any(k in name for k in ("app store", "应用商店", "应用市场", "华为", "小米", "oppo", "vivo", "应用宝")):
            return "app_store_new"
        if "product hunt" in name:
            return "product_hunt"
        if "github" in name:
            return "github_signal"
        return "official_vendor"
    return base


def backfill_channel_types(conn=None, close=True) -> int:
    """回填 t_source.channel_type（仅更新为 NULL 的）。返回更新条数。"""
    own = conn is None
    if own:
        conn = get_connection()
    updated = 0
    try:
        rows = conn.execute(
            "SELECT id, category_code, name, channel_type FROM t_source WHERE profile_id=? AND deleted=0",
            (PROFILE_DEFAULT,),
        ).fetchall()
        for r in rows:
            if r["channel_type"]:
                continue
            ch = classify_source({"category_code": r["category_code"], "name": r["name"]})
            conn.execute("UPDATE t_source SET channel_type=? WHERE id=?", (ch, r["id"]))
            updated += 1
        conn.commit()
    finally:
        if own and close:
            conn.close()
    return updated


def channel_coverage(conn=None) -> dict[str, int]:
    """统计每个渠道当前有多少信源（识别结构性盲区）。

    channel_type 为空时回退到 classify_source()，保证未回填也能正确度量。
    """
    own = conn is None
    if own:
        conn = get_connection()
    try:
        counts: dict[str, int] = {k: 0 for k in CHANNEL_TAXONOMY}
        for r in conn.execute(
            "SELECT category_code, name, channel_type FROM t_source WHERE profile_id=? AND deleted=0",
            (PROFILE_DEFAULT,),
        ):
            ch = r["channel_type"] or classify_source({"category_code": r["category_code"], "name": r["name"]})
            counts[ch] = counts.get(ch, 0) + 1
        return counts
    finally:
        if own:
            conn.close()


if __name__ == "__main__":
    n = backfill_channel_types()
    print(f"[channels] 回填 channel_type: {n} 条")
    cov = channel_coverage()
    print("== 渠道覆盖率（有信源的渠道）==")
    for ch, c in cov.items():
        flag = "" if c > 0 else "  ← 结构性盲区[无源]"
        print(f"  {ch:24s} {c:3d}{flag}")
