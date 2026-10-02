"""
radar_engine.gate —— 判定链：可插拔闸门 + 版本指纹

复用两块已验证资产（specs/002 契约①）：
  - GUARD_CHAIN 可插拔模式（scripts/guards.py）：新判据=注册新 Gate，主循环零改动
  - tools/gate-eval 判定器协议：judge(item)->(pass, reasons)，拒因不短路——
    错例信息量优先；版本指纹=词表 sha256（词表一改版本自动变，跨版本 P/R 不可直接比）

v1 只带 WordlistGate（词表闸）。LLMJudgeGate 是同一协议的下一实现
（提示词外置 profile，文件 sha256 = 版本），接入不改本文件任何已有代码。
"""
from __future__ import annotations

import hashlib
import re
from typing import Callable, Protocol

from .profile import gate_version

#: Gate 协议：judge(item) -> (放行?, 拒因列表)。拒因不短路（错例信息量优先）。
Judge = Callable[[dict], "tuple[bool, list[str]]"]


class Gate(Protocol):
    def judge(self, item: dict) -> "tuple[bool, list[str]]": ...
    def version(self) -> str: ...


class WordlistGate:
    """词表闸：硬拒 > 强信号。弱信号单独命中=放行但留痕（供排序降权用）。

    判据全部来自 profile.gate——本类零领域词：
      hard_drops     命中即拒（领域 out_of_scope 的执行层）
      strong_signals 命中其一即过闸（领域 in_scope 的执行层）
      weak_signals   单独命中=放行但 reasons 留 "weak:..."（引擎不拒，排序层自己用）

    conn 参数为管线统一签名保留（词表闸无状态，忽略）——LLMJudgeGate 用它
    接判定缓存，build_gate_chain 对所有插件统一传 conn。
    """

    def __init__(self, profile: dict, conn=None):
        g = profile["gate"]
        self._strong = tuple(g.get("strong_signals") or ())
        self._weak = tuple(g.get("weak_signals") or ())
        self._hard = [re.compile(p) if len(p) > 3 and ("|" in p or "*" in p or "[" in p)
                      else p for p in (g.get("hard_drops") or ())]
        self._vid = gate_version(profile)

    def _hard_hits(self, text: str) -> list[str]:
        hits = []
        for p in self._hard:
            if isinstance(p, re.Pattern):
                if p.search(text):
                    hits.append(f"hard:{p.pattern[:24]}")
            elif p in text:
                hits.append(f"hard:{p}")
        return hits

    def judge(self, item: dict) -> tuple[bool, list[str]]:
        text = f"{item.get('title') or ''} {item.get('summary') or ''}"
        reasons: list[str] = []
        reasons.extend(self._hard_hits(text))
        hit_strong = [w for w in self._strong if w in text]
        hit_weak = [w for w in self._weak if w in text]
        if not hit_strong:
            reasons.append("no_strong_signal")
        if hit_weak and not hit_strong:
            reasons.append(f"weak_only:{','.join(hit_weak[:3])}")
        return (not reasons), reasons

    def version(self) -> str:
        return self._vid


class GateChain:
    """多闸串联：任一拒则拒，拒因合并带闸名前缀（分层归因直接可用）。"""

    def __init__(self, gates: list[tuple[str, Gate]]):
        if not gates:
            raise ValueError("至少要一层闸")
        self._gates = list(gates)

    def judge(self, item: dict) -> tuple[bool, list[str]]:
        reasons: list[str] = []
        for name, gate in self._gates:
            try:
                passed, rs = gate.judge(item)
            except Exception as exc:      # 一层炸了不能静默当放行
                reasons.append(f"{name}:ERROR({type(exc).__name__})")
                continue
            if not passed:
                reasons.extend(f"{name}:{r}" for r in rs)
        return (not reasons), reasons

    def version(self) -> str:
        parts = [f"{name}={gate.version()}" for name, gate in self._gates]
        return hashlib.sha256("\n".join(parts).encode("utf-8")).hexdigest()[:12]


#: 闸门注册表——profile 用 "plugin" 键选择实现（specs/002 契约④）。
#: LLMJudgeGate 惰性导入（llm_gate 拉起 wool_judge/sys.path，词表闸零依赖不该陪绑）。
GATE_PLUGINS = {"wordlist": WordlistGate}


def _plugin_class(name: str):
    if name == "llm":
        from .llm_gate import LLMJudgeGate
        return LLMJudgeGate
    return GATE_PLUGINS.get(name)


def build_gate_chain(profile: dict, conn=None) -> GateChain:
    """从 profile.gate.plugins 构建判定链（缺省=单个 wordlist 闸）。

    conn 提供时传给所有插件（LLMJudgeGate 用它接判定缓存；词表闸忽略）——
    评测重放路径不传 conn，判定器现判（重放纪律）。
    """
    plugins = (profile["gate"].get("plugins")
               or [{"plugin": "wordlist"}])
    gates: list[tuple[str, Gate]] = []
    for spec in plugins:
        name = spec.get("plugin")
        cls = _plugin_class(name)
        if cls is None:
            raise ProfilePluginError(f"未知闸门插件: {name!r}（已注册: wordlist/llm）")
        gates.append((name, cls(profile, conn=conn)))
    return GateChain(gates)


class ProfilePluginError(ValueError):
    """profile 引用了未注册插件。"""
