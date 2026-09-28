"""
info-gap-radar · 报告生成（M6 report-service）

读取 t_topic，按《SKILL.md》输出格式生成 Markdown 信息差报告。
排序主键为 comprehensive_score（客观信息差 = 价值+紧迫+便利），信息差主导——
修正 v0 用 personal_score（薅型权重曾占 0.34）导致的"羊毛雷达"跑偏，
回归用户初心：突破算法圈层的真实信息差，不是白嫖清单。
缺失时回退 info_gap_degree，兼容老库。
对齐 SKILL.md 的层级：🔴 高优先级 ≥4.0 / 🟡 中 3.0-3.9 / 🟢 低 <3.0 / ⚫ 已失效。

IC-02 软处置：MERGED / DISCARDED 状态的话题不进入报告输出。

零依赖：仅标准库（sqlite3 / json / datetime / pathlib）。

用法：
  python report.py                      # 生成今日报告
  python report.py --date 2026-08-08   # 指定日期
  python report.py --top 20            # 限制输出条数
"""

from __future__ import annotations

import json
from datetime import datetime, timezone
from pathlib import Path

from db import DEFAULT_DB_PATH, get_connection, PROFILE_DEFAULT
import enrich
import baseline
import value_est

ROOT = Path(__file__).resolve().parent.parent
REPORT_DIR = ROOT / "reports"


def _is_main_track(farm_tags: str | None) -> bool:
    """主赛道口径必须与 persona.is_main_track 一致：可多号 且 可循环 且 无高门槛 且 无法律红线。"""
    t = farm_tags or ""
    return "可多号" in t and "可循环" in t and "高门槛" not in t and "法律红线" not in t


def _stars(degree: float | None) -> str:
    if degree is None:
        return "☆☆☆☆☆"
    d = float(degree)
    full = int(d + 0.5)
    full = max(1, min(5, full))
    return "★" * full + "☆" * (5 - full)


def _load_topics(conn) -> list[dict]:
    """
    读取可见话题（排除 MERGED / DISCARDED）。

    排序主键改为 comprehensive_score（客观信息差 = 价值+紧迫+便利）——
    信息差主导排序，修正"薅型权重抬升福利内容"的羊毛雷达跑偏；
    缺失时回退 info_gap_degree，兼容老库。
    """
    rows = conn.execute(
        """
        SELECT legacy_id, title, status, info_gap_degree, comprehensive_score,
               value_score, urgency_score, accessibility_score, source_count,
               identity_fit, farm_score, farm_tags, personal_score, novelty_score,
               applicable_profiles, ai_vendor_welfare_type, platform_command,
               discovery_channel, launch_date, last_verified, next_verify_due,
               reference_url, usefulness_note, est_value_cny
        FROM t_topic
        WHERE profile_id=? AND deleted=0
          AND status NOT IN ('MERGED', 'DISCARDED')
        ORDER BY
          CASE WHEN status='EXPIRED' THEN 1 ELSE 0 END,
          COALESCE(comprehensive_score, info_gap_degree) DESC
        """,
        (PROFILE_DEFAULT,),
    ).fetchall()
    return [dict(r) for r in rows]


def generate(report_date: str | None = None, top: int | None = None) -> str:
    REPORT_DIR.mkdir(parents=True, exist_ok=True)
    date_str = report_date or datetime.now(timezone.utc).strftime("%Y-%m-%d")
    conn = get_connection()
    try:
        topics = _load_topics(conn)

        high, mid, low, expired = [], [], [], []
        for t in topics:
            deg = t["personal_score"]
            if deg is None:
                deg = t["comprehensive_score"] if t["comprehensive_score"] is not None else t["info_gap_degree"]
            if t["status"] == "EXPIRED":
                expired.append(t)
                continue
            if deg is None:
                low.append(t)
            elif deg >= 4.0:
                high.append(t)
            elif deg >= 3.0:
                mid.append(t)
            else:
                low.append(t)

        if top:
            high, mid, low = high[:top], mid[:top], low[:top]

        lines: list[str] = []
        lines.append(f"# 信息差报告 — {date_str} | 用户画像: 技术圈/AI用户/学生 | 时区: Asia/Shanghai")
        lines.append("")
        lines.append("## 📊 报告摘要")
        lines.append(f"- 共 {len(topics)} 条 | 🔴 高优先级 {len(high)} 条 | 🟡 中优先级 {len(mid)} 条 | 🟢 低优先级 {len(low)} 条 | ⚫ 已失效 {len(expired)} 条")
        lines.append(f"- 🤖 AI厂商福利 {sum(1 for t in topics if t['ai_vendor_welfare_type'])} 条 | 🆕 用户报告 {sum(1 for t in topics if t['discovery_channel']=='user_reported')} 条 | 🚀 上线拦截 {sum(1 for t in topics if t['discovery_channel']=='launch_intercept')} 条")
        _mt = sum(1 for t in topics if _is_main_track(t.get("farm_tags")))
        _cap = sum(1 for t in topics if "多号需节制" in (t.get("farm_tags") or ""))
        _red = sum(1 for t in topics if "法律红线" in (t.get("farm_tags") or ""))
        lines.append(f"- 🔁 主赛道「可多号+可循环」{_mt} 条 | ⚠️ 多号需节制 {_cap} 条 | ⛔ 法律红线 {_red} 条")
        _novel = sum(1 for t in topics if (t.get("novelty_score") or 0) >= 0.7)
        lines.append(f"- 🧭 新奇话题（与历史不像/新实体/新信源）{_novel} 条 ← M7 主动探索")
        lines.append("")
        lines.append("> 说明：本报告由 info-gap-radar 本地数据库（radar.db）生成。")
        lines.append("> - **客观分**（M3，排序主键）= 价值×0.4 + 紧迫×0.4 + 获取便利度×0.2，衡量这条信息本身值不值钱——信息差主导。")
        lines.append("> - **个人化分**（M6+M7，展示参考）= 客观分×0.55 + 身份契合×0.12 + 薅型可行动性×0.15 + 新奇度×0.18，在信息差之上叠加对你个人的贴合度（薅型已降权——不再让\"能薅的\"压过\"真信息差\"）。")
        lines.append("> - 薅型标签中「可多号+可循环」为主赛道；「多号需节制」表示个人正常领取合规、但规模化养号可能触及法律，请自行把握规模。")
        lines.append("> - 🧭 新奇度 = 相似度新奇×0.5 + 实体新奇×0.3 + 信源新奇×0.2（M7 主动探索层：认得出没见过的东西）。")
        lines.append("> - 方括号内的 ★ 为独立『信息差度』维度。")
        lines.append("")

        def _block(title: str, items: list[dict]):
            if not items:
                return
            lines.append(title)
            lines.append("")
            for t in items:
                lid = t["legacy_id"] or "—"
                name = (t["title"] or "").strip()
                comp = t["comprehensive_score"]
                deg = t["info_gap_degree"]
                pers = t.get("personal_score")
                ftags = t.get("farm_tags") or ""
                status_tag = "⚫已失效" if t["status"] == "EXPIRED" else ("🆕" if t["status"] == "ACTIVE" and t["launch_date"] else "")
                if _is_main_track(ftags):
                    status_tag = ("🔁主赛道 " + status_tag).strip()
                if "法律红线" in ftags:
                    status_tag = ("⛔ " + status_tag).strip()
                head_score = f"个人化{pers:.2f}" if pers is not None else (f"综合{comp:.2f}" if comp is not None else "综合—")
                lines.append(f"### {lid} [{head_score} · 信息差度{_stars(deg)}] {status_tag} **{name}**")
                meta = []
                if comp is not None and (t["value_score"] is not None):
                    meta.append(f"📊 客观: 价值{t['value_score']:.1f}·紧迫{t['urgency_score']:.1f}·便利{t['accessibility_score']:.1f}→{comp:.2f}")
                if pers is not None:
                    _fit = t.get("identity_fit")
                    _fs = t.get("farm_score")
                    _nov = t.get("novelty_score")
                    parts = []
                    if _fit is not None and _fs is not None:
                        parts.append(f"身份契合{_fit:.2f}·薅型{_fs:.1f}")
                    if _nov is not None:
                        parts.append(f"新奇{_nov:.2f}")
                    meta.append(f"🎯 个人化: {'·'.join(parts)}→{pers:.2f}")
                if ftags:
                    meta.append(f"🏷 薅型: {ftags}")
                if t["ai_vendor_welfare_type"]:
                    meta.append(f"🤖 AI厂商福利: {t['ai_vendor_welfare_type']}")
                if t["discovery_channel"]:
                    meta.append(f"发现渠道: {t['discovery_channel']}")
                if t["source_count"]:
                    meta.append(f"独立来源: {t['source_count']}")
                kn = baseline.known_label(name)
                if kn:
                    meta.append(kn)
                ev = t.get("est_value_cny")
                if ev is not None:
                    meta.append(f"💰估≈{value_est.fmt_cny(ev)}")
                if meta:
                    lines.append("- " + " | ".join(meta))
                if t.get("reference_url"):
                    lines.append(f"- 🔗 直达链接: [{t['reference_url']}]({t['reference_url']})")
                if t["platform_command"]:
                    lines.append(f"- 🔢 获取路径: {t['platform_command']}")
                if t["applicable_profiles"]:
                    try:
                        prof = json.loads(t["applicable_profiles"])
                        lines.append(f"- 👤 适用画像: {', '.join(prof)}")
                    except (json.JSONDecodeError, TypeError):
                        pass
                # P2-A 背景补全：对你有何用（AI note 优先，否则启发式实时生成）
                lines.append(f"- 🎯 **对你有何用**：{enrich.display_usefulness(t)}")
                if t["last_verified"]:
                    lines.append(f"- 🕐 最近核实: {t['last_verified']}")
                lines.append("")

        _block("## 🔴 高优先级（个人化 ≥ 4.0）", high)
        _block("## 🟡 中优先级（个人化 3.0-3.9）", mid)
        _block("## 🟢 低优先级/长期（个人化 < 3.0）", low)
        _block("## ⚫ 已失效", expired)

        # 新采集线索（来自实时采集管道 t_raw_item）——证明采集管道已接通真实信源
        raw_rows = conn.execute(
            """
            SELECT r.title, r.url, s.name AS src
            FROM t_raw_item r JOIN t_source s ON r.source_id=s.id
            WHERE r.profile_id=? ORDER BY r.id DESC LIMIT 15
            """,
            (PROFILE_DEFAULT,),
        ).fetchall()
        if raw_rows:
            lines.append("## 🔭 本期新采集线索（实时采集管道 t_raw_item）")
            lines.append("")
            lines.append(f"- 最新抓取 {len(raw_rows)} 条（全量存于 t_raw_item，去重键 content_hash）。以下证明采集管道已接通真实信源并持续搬货：")
            for r in raw_rows:
                t = (r["title"] or r["url"] or "")[:90]
                lines.append(f"  - [{r['src']}] {t}")
            lines.append("")

        lines.append("---")
        lines.append("")
        lines.append("## 📊 反馈请求")
        lines.append("请标记本报告中对您有用的条目（回复编号即可），用于优化后续收集偏好。")
        lines.append("")

        content = "\n".join(lines)
        out_path = REPORT_DIR / f"信息差报告_{date_str}.md"
        out_path.write_text(content, encoding="utf-8")

        # 写 t_report 元信息
        conn.execute(
            """
            INSERT INTO t_report (profile_id, report_date, high_count, mid_count, low_count, expired_count, new_count, file_path)
            VALUES (?,?,?,?,?,?,?,?)
            """,
            (PROFILE_DEFAULT, date_str, len(high), len(mid), len(low), len(expired), 0, str(out_path)),
        )
        conn.commit()

        print(f"[report] 已生成: {out_path}")
        print(f"  高 {len(high)} | 中 {len(mid)} | 低 {len(low)} | 失效 {len(expired)}")
        return str(out_path)
    finally:
        conn.close()


def main():
    import argparse
    ap = argparse.ArgumentParser()
    ap.add_argument("--date", default=None)
    ap.add_argument("--top", type=int, default=None)
    args = ap.parse_args()
    path = generate(args.date, args.top)
    print(f"[report] 路径: {path}")


if __name__ == "__main__":
    main()
