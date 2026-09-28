"""源羊毛转化率审计（2026-09-25 P0-A）：回答"接了这么多源真的有用吗"。

指标：每个 ACTIVE 源累计喂养的话题数 vs 其中带福利字段的话题数（羊毛话题）。
处置建议分三档：
  - 零转化 + 话题高产 + 非羊毛定位源 → 「建议 PAUSE」（结构性无用，旧定位遗产）
  - 零转化 + 线报/免费清单类源       → 「建议缓刑」（羊毛字段标注瓶颈，补打标后复测）
  - 有转化                          → 「保留」（看转化率与绝对量）

用法：
  python scripts/radar.py wool-audit              # 全表
  python scripts/radar.py wool-audit --min-topics 3   # 只看话题数>=3 的源

注意：羊毛=话题带任一福利字段（ai_vendor_welfare_type / welfare_howto /
est_value_cny / welfare_status）。字段稀疏（标注瓶颈）会把"有羊毛但没标注"
计成 0——TG 线报类源先补标注（purify.tag_welfare_by_title）再下结论。
"""

from __future__ import annotations

from db import PROFILE_DEFAULT

# 线报/免费清单类：主题上该出羊毛，零转化优先怀疑标注瓶颈而非源无用
_PROBATION_TYPES = ("TELEGRAM_WEB", "GITHUB_COMMITS")
# 结构性非羊毛定位：热榜财经/纯资讯/目录类，零转化即建议停
_STRUCTURAL_TYPES = ("REBANG", "RSS", "JSON_API", "ATOM", "BILIBILI_POPULAR", "NEWSNOW_API")


def run_audit(conn, min_topics: int = 0) -> list[dict]:
    rows = conn.execute(
        """
        SELECT s.id, s.name, s.source_type, s.priority,
               COUNT(DISTINCT t.id) AS topics,
               SUM(CASE WHEN t.ai_vendor_welfare_type IS NOT NULL
                          OR t.welfare_howto IS NOT NULL
                          OR t.est_value_cny IS NOT NULL
                          OR t.welfare_status IS NOT NULL
                        THEN 1 ELSE 0 END) AS wool
        FROM t_source s
        JOIN t_raw_item ri ON ri.source_id = s.id
        JOIN t_topic_source_rel rel ON rel.raw_item_id = ri.id
        JOIN t_topic t ON t.id = rel.topic_id AND t.deleted=0
        WHERE s.status='ACTIVE' AND s.deleted=0
        GROUP BY s.id
        """
    ).fetchall()
    out: list[dict] = []
    for r in rows:
        topics, wool = int(r["topics"]), int(r["wool"] or 0)
        if topics < min_topics:
            continue
        rate = wool / topics * 100 if topics else 0.0
        if wool > 0:
            action = "保留"
        elif r["source_type"] in _PROBATION_TYPES:
            action = "缓刑·补标注"
        elif r["source_type"] in _STRUCTURAL_TYPES and topics >= 5:
            action = "建议PAUSE"
        else:
            action = "低产观察"
        out.append({
            "id": r["id"], "name": r["name"], "source_type": r["source_type"],
            "topics": topics, "wool": wool, "rate": rate, "action": action,
        })
    out.sort(key=lambda x: (-x["wool"], -x["topics"]))
    return out


def print_audit(rows: list[dict]) -> None:
    print(f"{'id':<5}{'源名':<36}{'类型':<18}{'话题':>6}{'羊毛':>6}{'转化率':>8}  建议")
    print("-" * 100)
    for r in rows:
        print(f"{r['id']:<5}{r['name'][:34]:<36}{r['source_type']:<18}"
              f"{r['topics']:>6}{r['wool']:>6}{r['rate']:>7.1f}%  {r['action']}")
    n_zero = sum(1 for r in rows if r["wool"] == 0)
    print("-" * 100)
    print(f"共 {len(rows)} 源 · 零羊毛转化 {n_zero} 个"
          f"（建议PAUSE {sum(1 for r in rows if r['action']=='建议PAUSE')}"
          f" / 缓刑补标注 {sum(1 for r in rows if r['action']=='缓刑·补标注')}）")
