"""
info-gap-radar · 周期红队自审（audit.py）—— 自证陷阱死法解药

单用户工具最大的风险不是"推荐不准"，而是"推荐太准"：
  系统只推你想看的 → 你以为世界就是这样 → 信息差归零，系统完成自证。
本模块周期性地把探针怼回系统脸上，回答"系统是不是在窄化我的视野"：

  A. 覆盖率复测   —— 红队 35 项还能抓到多少？结构性盲区是否回潮。
  B. 陌生配额执行 —— 低契合(identity_fit<0.5)话题总数 / 进 Top20 数（沉底检查）
                     / 近 7 天陌生视界是否真在推"不想看的"。
  C. 反馈闭环     —— 反馈总数 / 正负分布（是否靠权重盲推）。
  D. 新奇度失联   —— 高新奇话题是否浮出水面 + digest「今日新奇」通道是否真在推
                     （探索层是否空转 / 新奇通道是否从未执行）。
  E. 认知跃迁通道 —— 强成长信号(认知/赚钱方法)话题是否进「认知跃迁」席 + 近 7 天是否真在推
                     （用户主攻"认知跃迁"，本席是系统替他筛的"往上走一步"内容，不能空转）。

输出：逐项 PASS/WARN + 汇总结论；写 reports/audit_YYYY-MM-DD.md；留痕 t_audit_log。
零依赖，纯 stdlib。
"""

from __future__ import annotations

import argparse
import json
from datetime import datetime, timedelta, timezone
from pathlib import Path

from db import get_connection, PROFILE_DEFAULT
import coverage_test
import digest
import feedback_engine

ROOT = Path(__file__).resolve().parent.parent
REPORT_DIR = ROOT / "reports"
CN_TZ = timezone(timedelta(hours=8))
TOP_N = 20


def _load_visible(conn) -> list[dict]:
    rows = conn.execute(
        """
        SELECT id, legacy_id, title, status, info_gap_degree, personal_score,
               identity_fit, novelty_score, farm_tags, circle_code, discovery_channel
        FROM t_topic
        WHERE profile_id=? AND deleted=0
          AND status NOT IN ('MERGED', 'DISCARDED', 'EXPIRED')
        """,
        (PROFILE_DEFAULT,),
    ).fetchall()
    return [dict(r) for r in rows]


def _top_ids(topics: list[dict], n: int = TOP_N) -> set[int]:
    ranked = sorted(
        (t for t in topics if t.get("personal_score") is not None),
        key=lambda t: t["personal_score"], reverse=True,
    )
    return {t["id"] for t in ranked[:n]}


def _render_report(r: dict) -> list[str]:
    lines: list[str] = []
    lines.append(f"# 周期红队自审 — {r['date']}")
    lines.append("")
    lines.append(f"**结论: {r['verdict']}**")
    lines.append("")
    lines.append("> 单用户工具最大的风险不是推荐不准，而是推荐太准——本报告定期检查系统是否在窄化你的视野。")
    lines.append("")
    lines.append("## 检查明细")
    lines.append("")
    for i, s in enumerate(r["info"], 1):
        lines.append(f"{i}. {s}")
    lines.append("")
    if r["warns"]:
        lines.append("## ⚠️ 警告项")
        lines.append("")
        for w in r["warns"]:
            lines.append(f"- {w}")
    else:
        lines.append("## ✅ 无警告")
    lines.append("")
    lines.append("---")
    lines.append("")
    lines.append("触发: `python radar.py audit`（建议每周一次；数据变化大时可加跑）")
    return lines


def run_audit(date_str: str | None = None) -> dict:
    date_str = date_str or datetime.now(CN_TZ).strftime("%Y-%m-%d")
    REPORT_DIR.mkdir(parents=True, exist_ok=True)
    conn = get_connection()
    try:
        topics = _load_visible(conn)
        top_ids = _top_ids(topics)
        warns: list[str] = []
        info: list[str] = []

        # —— A. 覆盖率复测 ——
        cov = coverage_test.run_coverage(conn)
        full_pct = len(cov["full"]) * 100 // cov["total"]
        info.append(f"A 覆盖率复测: FULL {len(cov['full'])} ({full_pct}%) / "
                    f"CATEGORY_GAP {len(cov['cat_gap'])} / CHANNEL_MISS {len(cov['ch_miss'])} / "
                    f"MANUAL {len(cov['manual_cov'])}")
        if cov["ch_miss"]:
            blind = "、".join(c[2] for c in cov["ch_miss"])
            warns.append(f"A 结构性漏抓回潮: {len(cov['ch_miss'])} 项渠道无信源（{blind}）——这些信息差必然抓不到")

        # —— B. 陌生配额执行（视野窄化核心探针）——
        # 语义要点：低契合内容"沉底"不是故障——陌生配额就是为"排序进不来"的内容设计的。
        # 真正的故障是：① 无米下锅（库里没有低契合内容）② 配额从未执行 ③ 配额退化（一直兜底选高契合）。
        low_fit = [t for t in topics if (t.get("identity_fit") or 0.5) < digest.STRANGER_FIT_THRESHOLD]
        low_fit_in_top = [t for t in low_fit if t["id"] in top_ids]
        info.append(f"B 陌生配额: 低契合话题 {len(low_fit)} 条，进 Top{TOP_N} {len(low_fit_in_top)} 条"
                    "（沉底不预警——陌生配额就是为排序进不来的内容设计的）")
        if not low_fit:
            warns.append("B 全库无低契合(identity_fit<0.5)话题——陌生配额无米下锅，跨圈层信源严重不足")

        # 陌生视界执行质量（今天 + 近 7 天）
        history = digest._load_history(conn)
        stranger_days = real_days = 0
        base = datetime.strptime(date_str, "%Y-%m-%d")
        for d in range(0, 8):
            key = (base - timedelta(days=d)).strftime("%Y-%m-%d")
            entry = history.get(key) or {}
            if entry.get("stranger"):
                stranger_days += 1
                if entry.get("real_stranger"):
                    real_days += 1
        if low_fit and stranger_days == 0:
            warns.append(f"B 陌生配额从未执行: 有 {len(low_fit)} 条低契合内容，但近 7 天陌生视界 0 天推送"
                         "（digest 没跑，或跑了没看）")
        elif stranger_days >= 3 and real_days == 0:
            warns.append(f"B 陌生配额退化: 近 7 天陌生视界推了 {stranger_days} 天，没有 1 条是真·跨圈层"
                         "（全在兜底选高契合内容）——该接新信源了")
        else:
            info.append(f"B 陌生视界执行: 近 7 天 {stranger_days} 天推送，其中真·跨圈层 {real_days} 天")

        # —— C. 反馈闭环 ——
        fb_rows = conn.execute(
            "SELECT feedback, COUNT(*) n FROM t_feedback WHERE profile_id=? GROUP BY feedback",
            (PROFILE_DEFAULT,),
        ).fetchall()
        total_fb = sum(r["n"] for r in fb_rows)
        pos = sum(r["n"] for r in fb_rows if r["feedback"] in feedback_engine.POSITIVE)
        neg = sum(r["n"] for r in fb_rows if r["feedback"] in feedback_engine.NEGATIVE)
        info.append(f"C 反馈闭环: 累计 {total_fb} 条（正 {pos} / 负 {neg}）")
        if total_fb == 0:
            warns.append("C 反馈闭环未启动: 0 条反馈——系统只能靠权重盲推（digest --ack/--skip 每次只花 1 秒）")
        elif total_fb > 0 and neg / total_fb > 0.5:
            warns.append(f"C 负反馈过半 ({neg}/{total_fb}): 选品有偏差，检查信源质量与权重")

        # —— D. 新奇度失联 ——
        high_nov = [t for t in topics if (t.get("novelty_score") or 0) >= 0.7]
        high_nov_in_top = [t for t in high_nov if t["id"] in top_ids]
        info.append(f"D 新奇度: 高新奇 {len(high_nov)} 条，进 Top{TOP_N} {len(high_nov_in_top)} 条"
                    "（新奇≠薅型，排序话语权弱是权重结构必然；新奇由 digest 专属通道承载）")
        if not high_nov:
            warns.append("D 新奇度失效: 全库无新奇≥0.7 条目——实体词典可能饱和或采集全是老话题，探索层无信号输入")
        else:
            # 新奇通道执行质量：近 7 天 digest 的「今日新奇」席位是否真在推高新奇内容
            history = digest._load_history(conn)
            novel_days = real_novel_days = 0
            base = datetime.strptime(date_str, "%Y-%m-%d")
            for d in range(0, 8):
                key = (base - timedelta(days=d)).strftime("%Y-%m-%d")
                entry = history.get(key) or {}
                if entry.get("novel"):
                    novel_days += 1
                    if entry.get("real_novel"):
                        real_novel_days += 1
            if novel_days == 0:
                warns.append(f"D 新奇通道从未执行: 有 {len(high_nov)} 条高新奇内容，但近 7 天 digest 的"
                             "「今日新奇」席位 0 天推送（digest 没跑，或跑了没看）")
            else:
                info.append(f"D 新奇通道执行: 近 7 天 {novel_days} 天推送，其中真·高新奇 {real_novel_days} 天")

        # —— E. 认知跃迁通道（用户主攻"认知跃迁"，本席不能空转）——
        growth_topics = [t for t in topics if digest._growth_score(t) >= digest.LEAP_THRESHOLD]
        info.append(f"E 认知跃迁通道: 库内强成长信号(认知/赚钱方法) {len(growth_topics)} 条")
        if growth_topics:
            history = digest._load_history(conn)
            leap_days = real_leap_days = 0
            base = datetime.strptime(date_str, "%Y-%m-%d")
            for d in range(0, 8):
                key = (base - timedelta(days=d)).strftime("%Y-%m-%d")
                entry = history.get(key) or {}
                if entry.get("leap"):
                    leap_days += 1
                    if entry.get("real_leap"):
                        real_leap_days += 1
            if leap_days == 0:
                warns.append(f"E 认知跃迁席位从未执行: 有 {len(growth_topics)} 条强成长信号，但近 7 天 digest"
                             "「认知跃迁」席位 0 天推送（digest 没跑，或跑了没看）")
            elif leap_days >= 3 and real_leap_days == 0:
                warns.append(f"E 认知跃迁席位退化: 近 7 天推了 {leap_days} 天，没有 1 天含强成长信号"
                             "（全在兜底弱信号）——需投喂更多认知/赚钱信源")
            else:
                info.append(f"E 认知跃迁通道执行: 近 7 天 {leap_days} 天推送，其中含强成长信号 {real_leap_days} 天")
        else:
            warns.append("E 认知跃迁库存为空: 库内无强成长信号话题——探索任务模板/信源需向认知/赚钱倾斜")

        # —— 视野宽度（信息性，不判警）——
        ch_rows = conn.execute(
            "SELECT COUNT(DISTINCT channel_type) n FROM t_source"
            " WHERE profile_id=? AND deleted=0 AND channel_type IS NOT NULL",
            (PROFILE_DEFAULT,),
        ).fetchone()
        circle_rows = conn.execute(
            "SELECT COUNT(DISTINCT circle_code) n FROM t_topic WHERE profile_id=? AND deleted=0",
            (PROFILE_DEFAULT,),
        ).fetchone()
        info.append(f"视野宽度: 信源渠道 {ch_rows['n']} 种 | 话题圈层 {circle_rows['n']} 个")

        verdict = "PASS ✅ 视野健康" if not warns else f"WARN ⚠️ 共 {len(warns)} 项警告"
        result = {
            "date": date_str,
            "verdict": verdict,
            "warns": warns,
            "info": info,
            "coverage": {"full": len(cov["full"]), "total": cov["total"],
                         "cat_gap": len(cov["cat_gap"]), "ch_miss": len(cov["ch_miss"])},
            "low_fit_total": len(low_fit),
            "low_fit_in_top": len(low_fit_in_top),
            "feedback_total": total_fb,
            "high_novelty_total": len(high_nov),
            "high_novelty_in_top": len(high_nov_in_top),
        }

        out_path = REPORT_DIR / f"审计报告_{date_str}.md"
        out_path.write_text("\n".join(_render_report(result)), encoding="utf-8")

        conn.execute(
            "INSERT INTO t_audit_log (profile_id, actor, action, target_type, target_id, detail)"
            " VALUES (?, 'system', 'audit', 'report', ?, ?)",
            (PROFILE_DEFAULT, date_str, json.dumps(result, ensure_ascii=False, default=str)),
        )
        conn.commit()
        print(f"[audit] 已生成: {out_path}")
        print(f"[audit] 结论: {verdict}")
        for w in warns:
            print(f"  ⚠ {w}")
        return result
    finally:
        conn.close()


def main():
    ap = argparse.ArgumentParser(description="周期红队自审：系统是否在窄化视野")
    ap.add_argument("--date", default=None, help="YYYY-MM-DD（默认今天）")
    args = ap.parse_args()
    run_audit(args.date)


if __name__ == "__main__":
    main()
