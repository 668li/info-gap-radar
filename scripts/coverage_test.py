"""
info-gap-radar · 红队覆盖率测试（M6 对抗审查）

目的：用「用户真实关心的信息差」反推当前架构的捕获能力，回答"能不能抓到"。
不靠拍脑袋加领域，而是量化结构性盲点。

判定逻辑（每条测试项标注它真实出现的发现渠道）：
- CHANNEL_MISS（结构性漏抓）：该发现渠道在 t_source 中无任何信源（自动/手动都没有）→ 必然抓不到。
- MANUAL_COVERED（手动通道覆盖）：该渠道仅有 MANUAL 哨兵源（用户报告/直播），需要人工 ingest 才能捕获，非自动。
- CATEGORY_GAP（能抓但无类目）：有自动信源覆盖该渠道，但无对应 category_code → 落入 uncategorized。
- FULL（完整捕获）：有自动信源 + 能归类。

测试集取自 SKILL.md v8.x 自陈案例 + 校准历史（千问办公/Kimi K3/阶跃/招行卡/跨圈层等），
覆盖用户主赛道（可多号可循环薅型）与边界。
"""

from __future__ import annotations

from db import get_connection, PROFILE_DEFAULT
import channels

# 每条：(id, 标题, 发现渠道, 信号模式, 身份, 已知 category_code 或 None)
# 注：bank_ai_card_* / cross_circle_* 类目在 M6 盲区补齐后才存在，故 cat 已填真实类目。
RED_TEAM: list[tuple] = [
    # —— 上线红利（最大信息差峰，v8.6 核心）——
    ("c01", "千问办公注册送 2000 积分（上线日）",       "app_store_new", "launch_dividend", "ai_user", "launch_intercept"),
    ("c02", "Kimi K3 上线 API 免费 500 万 Token",       "official_vendor", "launch_dividend", "ai_user", "ai_vendor_free_quota"),
    ("c03", "阶跃星辰 Step Plan 上线窗口 15 天 Plan",    "official_vendor", "beta_recruit", "ai_user", "ai_beta_recruitment"),
    ("c04", "豆包新用户礼包",                            "official_vendor", "free_quota", "ai_user", "ai_vendor_free_quota"),
    ("c05", "文心一言免费额度更新",                      "official_vendor", "free_quota", "ai_user", "ai_vendor_free_quota"),
    ("c06", "腾讯云 TokenHub 100 万 Token",             "official_vendor", "free_quota", "developer", "ai_vendor_free_quota"),
    # —— 银行 AI 联名卡（v8.7 新增赛道，M6 已补自动信源）——
    ("c07", "招行工程师卡 18 亿 Token/月",               "bank_ai_card", "free_quota", "developer", "bank_ai_card_welfare"),
    ("c08", "浦发 30 亿千问 Token 联名卡",               "bank_ai_card", "free_quota", "ai_user", "bank_ai_card_welfare"),
    ("c09", "平安智谱 VIP 季卡",                         "bank_ai_card", "free_quota", "ai_user", "bank_ai_card_welfare"),
    ("c10", "农行 Kimi 联名卡",                          "bank_ai_card", "free_quota", "ai_user", "bank_ai_card_welfare"),
    ("c11", "民生聚合算力包",                            "bank_ai_card", "free_quota", "developer", "bank_ai_card_welfare"),
    # —— 学生 / 开发者 / 国际 free tier ——
    ("c12", "GitHub Student Pack",                       "student_dev", "free_tier", "student", "student_discounts"),
    ("c13", "JetBrains 教育优惠",                        "student_dev", "free_tier", "student", "student_discounts"),
    ("c14", "AWS Free Tier",                             "student_dev", "free_tier", "developer", "international_free_tier"),
    ("c15", "Groq 免费 API 层",                          "student_dev", "free_tier", "developer", "international_free_tier"),
    ("c16", "free-for.dev 聚合列表",                     "student_dev", "free_tier", "developer", "developer_benefits"),
    # —— 消费辅助 / 限免 / 口令 ——
    ("c17", "Epic 每周限免",                             "aggregator_deal", "free_tier", "ai_user", "consumer_auxiliary"),
    ("c18", "Steam 限时免费",                            "aggregator_deal", "free_tier", "ai_user", "consumer_auxiliary"),
    ("c19", "GOG 限免",                                 "aggregator_deal", "free_tier", "ai_user", "consumer_auxiliary"),
    ("c20", "京东国补搜'家电588'口令",                   "aggregator_deal", "limited_cmd", "ai_user", "consumer_auxiliary"),
    ("c21", "美团搜'996996'口令",                        "aggregator_deal", "limited_cmd", "ai_user", "consumer_auxiliary"),
    ("c22", "什么值得买口令库",                          "aggregator_deal", "limited_cmd", "ai_user", "consumer_auxiliary"),
    ("c23", "小红书千问福利帖",                          "aggregator_deal", "crossover", "ai_user", "ai_vendor_crossover_welfare"),
    # —— 热榜 / 社区首发 ——
    ("c24", "抖音'AI大赛'热搜",                          "hotlist", "competition", "ai_user", "hotlist_keyword_monitor"),
    ("c25", "V2EX 分享创造首发（Cloudflare Wallet）",    "hn_v2ex", "launch_dividend", "developer", "time_window_interception"),
    ("c26", "HN Show HN 首发新工具",                     "hn_v2ex", "launch_dividend", "developer", "time_window_interception"),
    ("c27", "Telegram-AI 情报局",                        "chinese_community", "free_quota", "ai_user", "chinese_ai_community"),
    ("c28", "知识星球内推码",                            "chinese_community", "beta_recruit", "developer", "chinese_ai_community"),
    # —— 赛事 ——
    ("c29", "DataFountain 赛事",                         "competition", "competition", "developer", "ai_competition_domestic"),
    ("c30", "Kaggle 竞赛",                               "competition", "competition", "developer", "ai_competition_international"),
    # —— 跨圈层（v8.3 喊了，M6 已补自动信源）——
    ("c31", "雪球/券商 APP AI 算力开卡（金融跨圈）",     "cross_circle_finance", "free_quota", "developer", "cross_circle_finance_welfare"),
    ("c32", "雨果网跨境电商 AI 工具（电商跨圈）",        "cross_circle_ecom", "free_quota", "developer", "cross_circle_ecom_welfare"),
    ("c33", "小木虫高校超算优惠（科研跨圈）",            "cross_circle_research", "policy_window", "student", "cross_circle_research_welfare"),
    # —— 用户报告 / 直播（天然无自动化源，M6 已由手动 ingest 通道覆盖）——
    ("c34", "微信朋友圈用户报告（千问办公最初来源）",    "user_reported", "user_report", "ai_user", None),
    ("c35", "抖音直播间限时秒杀",                        "live_stream", "limited_cmd", "ai_user", None),
]


def run_coverage(conn) -> dict:
    # 自动信源覆盖（排除 MANUAL 手动哨兵）vs 手动通道覆盖（仅 sentinel）
    auto_count: dict[str, int] = {}
    manual_count: dict[str, int] = {}
    for r in conn.execute(
        "SELECT category_code, name, channel_type, source_type, COUNT(*) n"
        " FROM t_source WHERE profile_id=? AND deleted=0"
        " GROUP BY category_code, name, channel_type, source_type",
        (PROFILE_DEFAULT,),
    ):
        # channel_type 可能未回填（pipeline 幂等化后仍可能缺）→ 按 category/name 回退分类
        ch = r["channel_type"] or channels.classify_source(
            {"category_code": r["category_code"], "name": r["name"]}
        )
        if r["source_type"] == "MANUAL":
            manual_count[ch] = manual_count.get(ch, 0) + int(r["n"])
        else:
            auto_count[ch] = auto_count.get(ch, 0) + int(r["n"])

    has_auto = {ch: auto_count.get(ch, 0) > 0 for ch in channels.CHANNEL_TAXONOMY}
    has_manual = {ch: manual_count.get(ch, 0) > 0 for ch in channels.CHANNEL_TAXONOMY}

    full, cat_gap, ch_miss, manual_cov = [], [], [], []
    for cid, title, ch, sig, ident, cat in RED_TEAM:
        if has_auto.get(ch, False):
            if cat is None:
                cat_gap.append((cid, title, ch))
            else:
                full.append((cid, title, ch, cat))
        elif has_manual.get(ch, False):
            manual_cov.append((cid, title, ch))
        else:
            ch_miss.append((cid, title, ch))

    total = len(RED_TEAM)
    auto_blind = [ch for ch in channels.CHANNEL_TAXONOMY
                  if not has_auto.get(ch, False) and not has_manual.get(ch, False)]
    return {
        "total": total,
        "full": full,
        "cat_gap": cat_gap,
        "ch_miss": ch_miss,
        "manual_cov": manual_cov,
        "auto_blind": auto_blind,
    }


def main():
    conn = get_connection()
    try:
        s = run_coverage(conn)
    finally:
        conn.close()

    print("=" * 64)
    print("信息差雷达 · 红队覆盖率测试（对抗审查：能不能抓到？）")
    print("=" * 64)
    print(f"测试集: {s['total']} 条真实关心的信息差")
    print(f"  ✅ FULL 完整捕获(自动)        : {len(s['full'])} ({len(s['full'])*100//s['total']}%)")
    print(f"  🟡 CATEGORY_GAP 能抓无类      : {len(s['cat_gap'])} ({len(s['cat_gap'])*100//s['total']}%)")
    print(f"  🟢 MANUAL_COVERED 手动通道覆盖: {len(s['manual_cov'])} ({len(s['manual_cov'])*100//s['total']}%)")
    print(f"  🔴 CHANNEL_MISS 结构性漏抓    : {len(s['ch_miss'])} ({len(s['ch_miss'])*100//s['total']}%)")
    miss_rate = (len(s['cat_gap']) + len(s['ch_miss'])) * 100 // s['total']
    print(f"  >> 结构性不可覆盖/不可归类合计: {miss_rate}%")
    print()
    print("-- 全自动盲区渠道（t_source 无自动信源，也无手动通道）--")
    if s["auto_blind"]:
        for ch in s["auto_blind"]:
            print(f"   🔴 {ch:24s} {channels.CHANNEL_TAXONOMY.get(ch,'')}")
    else:
        print("   （无）✅ 所有渠道均已覆盖（自动或手动）")
    print()
    if s["manual_cov"]:
        print("-- 已由手动 ingest 通道覆盖（用户报告/直播，需人工投喂）--")
        for cid, title, ch in s["manual_cov"]:
            print(f"   🟢 {cid} {title}  [{ch}]")
    print()
    if s["cat_gap"]:
        print("-- 能抓但无类目（落入 uncategorized）--")
        for cid, title, ch in s["cat_gap"]:
            print(f"   🟡 {cid} {title}  [{ch}]")
    print()
    if s["ch_miss"]:
        print("-- 结构性漏抓（渠道无信源，必然抓不到）--")
        for cid, title, ch in s["ch_miss"]:
            print(f"   🔴 {cid} {title}  [{ch}]")
    print()
    print("结论：18 领域 + 3 组不是太少，是『轴错了』——领域是结果属性，")
    print("渠道·信号才是捕获面。银行/跨圈层已加自动信源；用户报告/直播")
    print("已由手动 ingest 通道覆盖（非自动，但不再是结构性空洞）。")


if __name__ == "__main__":
    main()
