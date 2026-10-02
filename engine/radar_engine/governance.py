"""
radar_engine.governance —— 信源治理（specs/002 契约⑦；护城河闭环的引擎侧）

移植判定（2026-10-02 移植清单调研）：
  - source_health 四信号阶梯/revive **整体复用**——唯一焊点 S4 的领域信号函数
    已注入化（source_health.evaluate(signal_fn=...)，缺省=guards.is_ai_signal
    行为逐字节不变）；引擎按 profile 生成领域信号函数注入
  - source_value 的 wilson/shrunk_precision/novelty_rate 纯统计复用；
    **先验基率 0.0403 是羊毛金标拟合值**——profile.score.prior_base_rate 参数化，
    教育域换域必须用教育金标重拟合，不许照抄
  - rent advisory 纪律原样保真：**永不写 t_source.status、revive 是唯一逆操作**
    （2026-09-30 25 源误杀判例），本模块所有评估缺省 dry-run
"""
from __future__ import annotations

import sys
from pathlib import Path

_REPO_ROOT = Path(__file__).resolve().parent.parent.parent
for _p in (str(_REPO_ROOT / "scripts"),):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import source_health  # noqa: E402
import source_value  # noqa: E402


def domain_signal_fn(profile: dict):
    """profile.gate.strong_signals → 领域信号函数（S4 注入用）。

    词表闸同源：标题命中任一强信号词即"领域内"。wool profile 不传此函数时
    走缺省 guards.is_ai_signal（AI 词表含正则边界，语义更细）——两套并存，
    由 profile.scout.signal_fn_hint 决定（缺省内置）。
    """
    words = [w.lower() for w in
             (profile.get("gate", {}).get("strong_signals") or [])]

    def _fn(title: str) -> bool:
        t = (title or "").lower()
        return any(w in t for w in words)
    return _fn


def evaluate_sources(conn, profile: dict, today=None,
                     dry_run: bool = True) -> dict:
    """信源死亡评估（四信号阶梯）。缺省 dry_run——阶梯降级只出报告不动库。

    返回 {triggered: [...], dry_run}；engine CLI 的 --governance 消费。
    """
    use_builtin = (profile.get("scout", {}).get("signal_fn_hint") == "builtin")
    fn = None if use_builtin else domain_signal_fn(profile)
    triggered = source_health.evaluate(conn, today=today, signal_fn=fn)
    return {"triggered": triggered, "dry_run": True}


def revive_sources(conn, source_ids: list[int], reason: str = "",
                   dry_run: bool = True) -> dict:
    """复活通道透传（PAUSE 唯一逆操作；幂等仅命中 PAUSED）。缺省 dry-run。"""
    return source_health.revive(conn, source_ids, reason=reason, dry_run=dry_run)


def source_value_stats(conn, profile: dict, window_days: int = 30) -> dict:
    """信源价值度量（独占率 + EB 收缩 precision），透传 source_value.source_metrics。

    **换域警告**：source_value.GOLD_BASE_RATE=0.0403 是 2026-09-30 羊毛金标全集
    拟合值（6 正例/149 条），内嵌在 shrunk_precision 缺省参数里。教育域用本函数
    出数可以（独占率/n30 与域无关），但 prec_hat 列在用教育金标重拟合先验前
    **不得采信**——本函数在返回值里显式携带该警告。
    """
    metrics = source_value.source_metrics(conn, window_days=window_days)
    return {
        "metrics": metrics,
        "prior_warning": "prec_hat 基于 wool 金标先验(0.0403)，换域须重拟合后方可采信",
        "window_days": window_days,
    }
