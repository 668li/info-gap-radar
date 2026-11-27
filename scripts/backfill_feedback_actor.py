#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""一次性回填：把历史反馈审计行的 actor 从 'user' 纠正为 'agent'（ADR 0020 缺陷二）。

为什么需要它
------------
2026-10-08 之前 `feedback_engine.apply_feedback` 把 actor **硬编码为 'user'**，
agent 自查（机器核验行、调研员复核、回归自查、回测清理）与用户亲手反馈在
`t_audit_log` 里完全不可区分。后果是可度量的：

  · 「反馈闭环」doctor 检查判据是 `fb30 == 0 and act30 == 0`，fb30 被自评灌到 71，
    于是唯一不可自证的硬指标 act=1 被输出成 OK —— 仪表给死锁发绿灯。
  · `gate_eval` 把 t_feedback 当金标 `label_source='feedback'` 血统消费，
    自评会伪装成用户认可进入考卷。

本脚本**只纠正能按 reason 确证为 agent 的行**，一律不动其余：
「实测薅到…」这类真实用户反馈走 CLI `--reason`、无机器前缀，必须原样保留。

用法（默认只预览，加 --apply 才写库）::

    python scripts/backfill_feedback_actor.py            # 预览
    python scripts/backfill_feedback_actor.py --apply    # 落库

一次性脚本，不进代码路径（同 CLAUDE.md「存量库缺列由一次性 SQL 升级脚本补齐」纪律）。
"""
from __future__ import annotations

import argparse
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

import db  # noqa: E402

#: 能确证为 agent 产出的 reason 片段 → 目标 actor。
#: 只收机器前缀与 agent 自述前缀；不含 'digest:%'（那是用户 CLI 席位反馈）、
#: 不含 'digest:--fb:%'（用户 CLI 条目反馈）、不收 NULL（历史不确定，保守留存）。
AGENT_REASON_MARKERS = (
    "verify:",        # 机器实抓核验行（welfare_enrich）
    "调研员",          # 调研员复核结论
    "自查",            # 回归自查结论
    "非羊毛：",         # 回测清理（聚合站导航页等）
)


def classify(detail: str | None) -> str:
    """返回 'agent' / 'keep'——keep 表示不动（可能是真实用户反馈，也可能不确定）。"""
    text = detail or ""
    return "agent" if any(m in text for m in AGENT_REASON_MARKERS) else "keep"


def main() -> int:
    ap = argparse.ArgumentParser(description="回填历史反馈审计行的 actor（默认预览）")
    ap.add_argument("--apply", action="store_true", help="真正写库（缺省只预览）")
    args = ap.parse_args()

    conn = db.get_connection()
    try:
        rows = conn.execute(
            "SELECT id, detail FROM t_audit_log WHERE action='feedback' AND actor='user'"
        ).fetchall()
        buckets: dict[str, list[int]] = {"agent": [], "keep": []}
        for r in rows:
            buckets[classify(r["detail"])].append(r["id"])

        print(f"[backfill] 扫描 {len(rows)} 条历史反馈审计行（actor='user'）")
        print(f"[backfill]   → 重标为 agent: {len(buckets['agent'])} 条")
        print(f"[backfill]   → 原样保留      : {len(buckets['keep'])} 条")
        if buckets["keep"]:
            print("[backfill] 保留样例（多为真实用户反馈，不得动）：")
            for r in conn.execute(
                "SELECT detail FROM t_audit_log WHERE action='feedback' AND actor='user' "
                "AND id IN (%s) LIMIT 4" % ",".join(str(i) for i in buckets["keep"][:40])
            ):
                print(f"[backfill]     {r['detail'][:78]}")

        if not args.apply:
            print("[backfill] 预览模式，未写库（加 --apply 生效）")
            return 0

        if not buckets["agent"]:
            print("[backfill] 无需回填")
            return 0
        ids = buckets["agent"]
        conn.execute(
            "UPDATE t_audit_log SET actor='agent' WHERE action='feedback' "
            "AND actor='user' AND id IN (%s)" % ",".join(str(i) for i in ids)
        )
        conn.commit()
        print(f"[backfill] 已回填 {len(ids)} 条 → actor='agent'")
        for r in conn.execute(
            "SELECT actor, COUNT(*) n FROM t_audit_log WHERE action='feedback' GROUP BY actor"
        ):
            print(f"[backfill]   现在 {r['actor']}: {r['n']}")
        return 0
    finally:
        conn.close()


if __name__ == "__main__":
    raise SystemExit(main())