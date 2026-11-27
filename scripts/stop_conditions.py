#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""停机条件仪表（ADR 0020 缺陷三）：把 README §六.8 的收敛判据变成可执行检查。

为什么有这个模块
----------------
2026-10-08 实测：停机条件四条**零自动化检测**（全scripts/ grep「停机条件」0 命中），
唯一不可自证的第④ 条（act）恰恰没有仪表。于是「够好了没有」只能靠人翻复盘文档手查，
而 act 那条只有用户能解锁——项目为证明自己有用而设的退出条件，恰好只有用户能推动，
用户又正因为它没用才不推动。这是闭环死锁。

ADR 0020 的处置：把退出闸从「只有用户能给」换成「系统自证」，并给它装仪表。
本模块负责计算，不负责判决——**每条都如实报当前值与是否达标**。

口径说明（都是踩过的坑，别改）：
  · 延迟统计**必须排除** `published_estimated` 回填行（ADR 0019）：条目没带时间时
    会把 fetched_at 回填成 published_at，不排除等于把「补抓积压」当成「到货慢」，
    测出来的是机器睡眠不是代码（2026-10-05 实测 p90=584min 全部来自断档）。
  · ②「7日无402」查的是**当天有判定且当天无 api_err 行**，不是看历史总账。
  · 每条 instrumented=False 的都必须在结果里显式标出来——**没有仪表的闸门不是闸门**，
    静默跳过等于把问题藏起来（ADR 0019「去重层掩盖 adapter 缺陷等于藏问题」）。
"""
from __future__ import annotations

import re
import sqlite3
import sys
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

#: 搜索层贡献达标线（每周进入主榜的 ai_search 话题数）。
SEARCH_HIT_TARGET = 3


def _p90(values: list[float]) -> float | None:
    if not values:
        return None
    s = sorted(values)
    idx = min(len(s) - 1, int(round(0.9 * (len(s) - 1))))
    return s[idx]


def _parse(value) -> datetime | None:
    """ISO 时间 → aware datetime。

    真库里 published_at 带 Z、fetched_at 可能是裸时间戳（SQLite default
    strftime 不带时区），两者直接相减会炸「naive vs aware」——统一补 UTC。
    """
    if not value:
        return None
    text = str(value).strip().replace("Z", "+00:00")
    try:
        dt = datetime.fromisoformat(text)
    except ValueError:
        return None
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def check_latency_p90(conn, hours: int = 24) -> dict:
    """① T0 到货延迟 p90（分钟）。排除 published_estimated 回填行。"""
    rows = conn.execute(
        """
        SELECT published_at, fetched_at FROM t_raw_item
        WHERE fetched_at >= datetime('now', ?)
          AND published_at IS NOT NULL
          AND (extra IS NULL OR json_extract(extra,'$.published_estimated') IS NULL)
        """,
        (f"-{hours} hour",),
    ).fetchall()
    mins = []
    for r in rows:
        p, f = _parse(r["published_at"]), _parse(r["fetched_at"])
        if not p or not f:
            continue
        d = (f - p).total_seconds() / 60.0
        if 0 <= d <= 60 * 24 * 30:      # 只收合理区间，回填/乱序的异常值剔除
            mins.append(d)
    p90 = _p90(mins)
    return {
        "id": "①", "name": "T0到货延迟p90", "instrumented": True,
        "value": f"{p90:.0f}min" if p90 is not None else "无样本",
        "target": "<10min", "ok": bool(p90 is not None and p90 < 10),
        "note": f"n={len(mins)}，已排除 published_estimated 回填行；"
                f"机器睡眠断档会污染此项（ADR 0019）",
    }


def check_judge_health(conn) -> dict:
    """② 判定器：近 7 日每天有判定且无 api_err 错误行。"""
    days = conn.execute(
        """
        SELECT substr(judged_at,1,10) d, COUNT(*) n FROM t_wool_judge
        WHERE judged_at >= date('now','-7 day') GROUP BY d ORDER BY d
        """,
    ).fetchall()
    if not days:
        return {"id": "②", "name": "判定器健康", "instrumented": True,
                "value": "近7日零判定", "target": "7日无402", "ok": False,
                "note": "补余额或换 key 后跑 radar.py wool-judge"}
    # api_err 行：判定失败的样本可能不落 t_wool_judge，改查审计表
    err = conn.execute(
        "SELECT COUNT(*) n FROM t_audit_log WHERE action LIKE '%judge%' "
        "AND created_at >= date('now','-7 day') AND detail LIKE '%api_err%'"
    ).fetchone()["n"]
    streak = len({r["d"] for r in days})
    latest = days[-1]["n"]
    return {
        "id": "②", "name": "判定器健康", "instrumented": True,
        "value": f"近{streak}日有判定（当日 {latest} 条）· api_err {err}",
        "target": "7日无402且单日≥300", "ok": streak >= 7 and err == 0 and latest >= 300,
        "note": "单日判定量按最近一日计；402=余额不足",
    }


def check_judge_precision(conn) -> dict:
    """③ 判定器 P/R。精度数字来自 gold.jsonl + gate_eval，本模块不做离线重放
    （重放要烧 LLM 额度，且结果会随模型换尺失效）。只报最近一次 gate_eval 报告。"""
    reports = sorted((Path(__file__).resolve().parent.parent / "reports")
                     .glob("gate_eval_judge_*.md"))
    if not reports:
        return {"id": "③", "name": "判定器精度", "instrumented": False,
                "value": "无 gate_eval_judge 报告", "target": "P≥80/R≥70", "ok": False,
                "note": "**未仪表化**：需人工跑 radar.py gate-eval --judge 出报告"}
    latest = reports[-1]
    text = latest.read_text(encoding="utf-8", errors="ignore")
    p = r = None
    # 报告格式：`- precision **100.0%**（...）`。只认带星号的加粗数值——
    # 裸数字正则会抓到「解析 154 行」「判定 149 条」这类计数（P8.0就是这么来的）。
    for line in text.splitlines():
        low = line.lower().strip()
        m = re.search(r"\*\*(\d+(?:\.\d+)?)%\*\*", line)
        if not m:
            continue
        if low.startswith("- precision"):
            p = float(m.group(1))
        elif low.startswith("- recall"):
            r = float(m.group(1))
    ok = p is not None and r is not None and p >= 80 and r >= 70
    return {
        "id": "③", "name": "判定器精度", "instrumented": True,
        "value": f"P{p}/R{r}" if (p is not None or r is not None) else "报告未解析出数值",
        "target": "P≥80/R≥70", "ok": ok,
        "note": f"读自 {latest.name}（换模型=换尺子，换后须重跑）",
    }


def check_search_contribution(conn) -> dict:
    """④ 搜索层贡献：近 7 日 ai_search 通道进入话题库且状态在期的条数。

    这是 ADR 0020 新增的退出闸——直接对准 2026-10-08 实测的失效模式：
    管道 825 条新条目只端出 1 条，而手动搜索 30 秒就能找到 $7,000 的活动。
    """
    n = conn.execute(
        """
        SELECT COUNT(*) n FROM t_topic
        WHERE discovery_channel='ai_search'
          AND created_at >= date('now','-7 day')
          AND deleted=0 AND welfare_status IN ('可领','信息不足')
        """
    ).fetchone()["n"]
    pending = conn.execute(
        """
        SELECT COUNT(*) n FROM t_topic
        WHERE discovery_channel='ai_search'
          AND created_at >= date('now','-7 day')
          AND deleted=0 AND welfare_status IS NULL
        """
    ).fetchone()["n"]
    return {
        "id": "④", "name": "搜索层贡献", "instrumented": True,
        "value": (f"近7日 {n} 条过漏斗" + (f"（另有 {pending} 条待富化）" if pending else "")),
        "target": f"每周≥{SEARCH_HIT_TARGET}条进主榜",
        "ok": n >= SEARCH_HIT_TARGET,
        "note": "严格口径：只数过了富化漏斗的（welfare_status 非空）；刚 harvest 未富化"
                "的不算数——没验证过的贡献不是贡献。EXA_API_KEY 未配置时恒为 0。",
    }


def check_pinned_credibility(conn) -> dict:
    """⑤ 置顶可信度：实抓核验过的条目里，不该出现已失效。

    直接对准 2026-09-30 用户实测「置顶 3 条全要花钱」那次翻车。

    口径说明：`已失效` 才算翻车证据；`信息不足` 是**未富化到位**的软状态，
    按宪法照常展示（标 ⏳ 待确认），不是错站——两者混算会把「待确认」误报成
    「过期失效」，指标就废了。2026-10-08 首版正是犯了这个错（8可领/40失效），
    拆开后真实失效为 0。
    """
    dead = conn.execute(
        """
        SELECT COUNT(*) n FROM t_topic
        WHERE welfare_status='已失效'
          AND last_verified_at >= date('now','-7 day') AND deleted=0
        """
    ).fetchone()["n"]
    ok_ = conn.execute(
        """
        SELECT COUNT(*) n FROM t_topic
        WHERE welfare_status='可领'
          AND last_verified_at >= date('now','-7 day') AND deleted=0
        """
    ).fetchone()["n"]
    unknown = conn.execute(
        """
        SELECT COUNT(*) n FROM t_topic
        WHERE welfare_status='信息不足'
          AND last_verified_at >= date('now','-7 day') AND deleted=0
        """
    ).fetchone()["n"]
    total = dead + ok_ + unknown
    ok = total > 0 and dead == 0
    return {
        "id": "⑤", "name": "置顶可信度", "instrumented": True,
        "value": (f"近7日实抓核验 {total} 条 · 可领 {ok_} · 待确认 {unknown}"
                  + (f" · 已失效 {dead}" if dead else " · 已失效 0")),
        "target": "已失效=0", "ok": ok,
        "note": "待确认（信息不足）不算错站——宪法照常展示；n=0 不算达标",
    }


ALL_CHECKS = (
    check_latency_p90,
    check_judge_health,
    check_judge_precision,
    check_search_contribution,
    check_pinned_credibility,
)


def evaluate(conn) -> dict:
    """跑全部闸门。返回 {items, ok_count, total, blind_spots}。

    blind_spots 列出「未仪表化」的闸——**没有仪表的闸门不是闸门**，
    显式报出来，避免它继续隐形。
    """
    items, blind = [], []
    for fn in ALL_CHECKS:
        try:
            res = fn(conn)
        except sqlite3.Error as e:
            res = {"id": "?", "name": fn.__name__, "instrumented": False,
                   "value": f"查询失败: {e}", "target": "-", "ok": False,
                   "note": "instrument 自身报错"}
        except Exception as e:  # noqa: BLE001
            # 闸门的闸：instrument 崩溃时不能掀翻整个 doctor——
            # 「闸门不可见比不达标更危险」（ADR 0019 同款教训）。
            res = {"id": "?", "name": fn.__name__, "instrumented": False,
                   "value": f"instrument 崩溃: {type(e).__name__}: {e}",
                   "target": "-", "ok": False, "note": "instrument 自身报错"}
        items.append(res)
        if not res.get("instrumented"):
            blind.append(res["id"] + res["name"])
    ok_count = sum(1 for r in items if r["ok"])
    return {
        "items": items,
        "ok_count": ok_count,
        "total": len(items),
        "met": ok_count == len(items),
        "blind_spots": blind,
    }