"""
radar_engine.profile —— Profile 契约（引擎全部领域知识的唯一入口）

设计纪律（specs/002）：
  - 引擎代码零领域词：词表/公理注记/四要素语义/席位文案全部在 profile JSON
  - stdlib-only：JSON 不用 YAML
  - profile 变更可指纹：gate 段内容 sha256（同 tools/gate-eval 的版本纪律——
    词表一改版本自动变，跨版本 P/R 不可直接比）
"""
from __future__ import annotations

import hashlib
import json
from pathlib import Path

#: 必需键——缺任一即拒绝加载（宁缺毋滥：半个 profile 会产出半残日报）
REQUIRED = ("profile", "display_name", "mission",
            "gate.strong_signals", "gate.hard_drops",
            "distill.fields.what", "distill.fields.how",
            "distill.fields.amount", "distill.fields.deadline")


class ProfileError(ValueError):
    """profile 非法（缺必需键/类型错）。"""


def _get(d: dict, dotted: str):
    cur = d
    for part in dotted.split("."):
        if not isinstance(cur, dict) or part not in cur:
            return None
        cur = cur[part]
    return cur


def validate(profile: dict) -> dict:
    """校验必需键存在且类型正确；不合法抛 ProfileError（带缺哪个键）。"""
    if not isinstance(profile, dict):
        raise ProfileError("profile 根必须是对象")
    for key in REQUIRED:
        if _get(profile, key) is None:
            raise ProfileError(f"缺少必需键: {key}")
    for key in ("gate.strong_signals", "gate.hard_drops"):
        v = _get(profile, key)
        if not isinstance(v, list) or not v:
            raise ProfileError(f"{key} 必须是非空列表")
    fields = _get(profile, "distill.fields")
    for f in ("what", "how", "amount", "deadline"):
        if not isinstance(fields.get(f), dict) or "label" not in fields[f]:
            raise ProfileError(f"distill.fields.{f} 必须是带 label 的对象")
    return profile


def load_profile(path: str | Path) -> dict:
    """从 JSON 文件加载并校验 profile。"""
    p = Path(path)
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
    except json.JSONDecodeError as exc:
        raise ProfileError(f"profile JSON 解析失败 ({p}): {exc}") from exc
    data["_source_path"] = str(p.resolve())
    return validate(data)


def profile_id(profile: dict) -> str:
    return str(profile["profile"])


def gate_version(profile: dict) -> str:
    """闸门词表内容指纹（sha256 前 12 位）——词表一改版本自动变。"""
    payload = json.dumps({
        "strong": profile["gate"].get("strong_signals"),
        "weak": profile["gate"].get("weak_signals"),
        "hard": profile["gate"].get("hard_drops"),
    }, ensure_ascii=False, sort_keys=True)
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()[:12]


def distill_fields(profile: dict) -> dict:
    """四要素字段语义（引擎 distill 层消费）。"""
    return profile["distill"]["fields"]
