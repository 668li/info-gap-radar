"""
radar_engine.eval_cli —— 闸门可评测性（specs/002 验收④；调研判定：全市场零先例之一）

把引擎判定链接到 tools/gate-bench（金标注 × 确定性重放 → P/R）——
任何 profile 的闸门改完词表/提示词，一条命令出基线。金标格式与主仓
gate-eval 同款 JSONL（case_id/title/summary/gold/label_source），血统纪律同源：
ai 弱标注数字不得冒充行为真值。
"""
from __future__ import annotations

import sys
from pathlib import Path

_REPO_ROOT = Path(__file__).resolve().parent.parent.parent
for _p in (str(_REPO_ROOT / "tools" / "gate-eval"),):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from gate_bench import evaluate as bench_evaluate  # noqa: E402
from gate_bench import render_report  # noqa: E402

from .gate import build_gate_chain
from .profile import profile_id


def evaluate_profile_gate(profile: dict, gold_path: str) -> dict:
    """profile 闸门（词表+LLM 全链）× 金标 → 指标 + 报告文本。

    LLM 闸在金标重放中同样受配额约束——评测请把 max_daily 调到 ≥ 金标量，
    或暂时只挂 wordlist 插件（版本指纹会不同，报告里如实记录）。
    """
    chain = build_gate_chain(profile)
    m = bench_evaluate(lambda fields: chain.judge(fields), gold_path)
    report = render_report(chain.version(), m, {"loaded": m.judged + m.either_n,
                                                "bad_json": 0, "missing_title": 0,
                                                "bad_gold": 0},
                           note=f"profile={profile_id(profile)}"
                                f"（引擎闸链评测；ai 血统不得与行为真值混读）")
    return {"metrics": m, "report": report}
