"""radar_engine —— 通用信息差引擎（specs/002；换领域=换 profile，不改引擎）"""
from __future__ import annotations

from .profile import (
    ProfileError,
    distill_fields,
    gate_version,
    load_profile,
    profile_id,
    validate,
)
from .gate import (
    Gate,
    GateChain,
    GATE_PLUGINS,
    ProfilePluginError,
    WordlistGate,
    build_gate_chain,
)
from .distill import FourElementDistiller
from .pipeline import render_digest, run_pipeline, urgency_of

__all__ = [
    "ProfileError", "distill_fields", "gate_version", "load_profile",
    "profile_id", "validate",
    "Gate", "GateChain", "GATE_PLUGINS", "ProfilePluginError", "WordlistGate",
    "build_gate_chain",
    "FourElementDistiller",
    "render_digest", "run_pipeline", "urgency_of",
]

__version__ = "0.1.0"
