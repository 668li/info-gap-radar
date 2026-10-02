"""
wordlists.py — 词表外置加载器（specs/002 批 0-2 / ADR 0017）

数据源 = engine/profiles/wool.json 的 ext 段（specs/002 定位：profile 是领域知识
唯一入口）。各模块在**自定义常量之后、模块尾部**调用 wordlists.backfill(__name__)：
ext 有对应键则回填（覆盖硬编码默认值），无则 no-op。

失败语义（fail-loud 与仓库哲学一致）：
  - wool.json / ext 段 / 模块键 缺失 → no-op（零行为变化，逐批接入的前提）
  - JSON malformed / 类型错 / 字段缺失 → raise（宁可炸启动，不许静默半回填）
  - RADAR_WORDLISTS_OFF=1 → 全局逃生口（对拍基线与事故回退用）

字节等价不变式（dump_wordlists.py --check 证明）：
  回填后的模块属性 repr 必须与硬编码原值逐字节相等——词表换了存储位置，没换内容。
  批 1-2 的表不在 gate_eval.gate_version 哈希范围；批 4-5（guards/digest 判定词）
  接入时，本不变式就是 gate_version 字节等价的前提（tuple 顺序敏感——JSON 数组
  必须按原序存储）。
"""
from __future__ import annotations

import json
import os
import re
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
EXT_PATH = ROOT / "engine" / "profiles" / "wool.json"

# ---- 回填类型（value handler）----
# tuple_str    : JSON array → tuple[str]          （顺序敏感；guards 词表族）
# list_str     : JSON array → list[str]           （welfare_enrich 词表族原生 list）
# dict_str     : JSON object → dict[str,str]      （键序=JSON 序）
# dict_num     : JSON object → dict[str, float|int]（数值原样，不强制转型）
# rules        : JSON [[words...], circle] → list[(tuple[str], str)]（quality.KEYWORD_CIRCLE）
# patterns     : JSON array[pattern] → (tuple 原串, re.compile("|".join)) 双回填
_TYPES = {}


def _t_tuple_str(mod, attr, val):
    for v in val:
        if not isinstance(v, str):
            raise ValueError(f"{attr}: 非字符串元素 {v!r}")
    setattr(mod, attr, tuple(val))


def _t_list_str(mod, attr, val):
    for v in val:
        if not isinstance(v, str):
            raise ValueError(f"{attr}: 非字符串元素 {v!r}")
    setattr(mod, attr, list(val))


def _t_dict_str(mod, attr, val):
    if not isinstance(val, dict) or not all(isinstance(k, str) and isinstance(v, str)
                                            for k, v in val.items()):
        raise ValueError(f"{attr}: 需要 dict[str,str]")
    setattr(mod, attr, dict(val))


def _t_dict_num(mod, attr, val):
    if not isinstance(val, dict) or not all(isinstance(k, str)
                                            and isinstance(v, (int, float))
                                            for k, v in val.items()):
        raise ValueError(f"{attr}: 需要 dict[str,num]")
    setattr(mod, attr, dict(val))


def _t_num(mod, attr, val):
    if not isinstance(val, (int, float)) or isinstance(val, bool):
        raise ValueError(f"{attr}: 需要数值")
    setattr(mod, attr, val)


def _t_rules(mod, attr, val):
    out = []
    for pair in val:
        if (not isinstance(pair, list) or len(pair) != 2
                or not isinstance(pair[0], list) or not isinstance(pair[1], str)):
            raise ValueError(f"{attr}: 需要 [[words...], circle] 对")
        out.append((tuple(pair[0]), pair[1]))
    setattr(mod, attr, out)


def _t_patterns(mod, attr, val):
    """attr = 原串数组名（→ tuple）；同时回填 f"{attr去除下划线前缀后}" 的编译
    正则不行——编译目标名由 spec 显式给出（见 MODULE_SPECS 第四元组位）。"""
    for v in val:
        if not isinstance(v, str):
            raise ValueError(f"{attr}: 正则串必须为 str")
    setattr(mod, attr, tuple(val))


_T_HANDLERS = {"tuple_str": _t_tuple_str, "list_str": _t_list_str,
               "dict_str": _t_dict_str, "dict_num": _t_dict_num,
               "num": _t_num, "rules": _t_rules, "patterns": _t_patterns}


def _spec(kind, **kw):
    return {"kind": kind, **kw}


#: 模块回填注册表（批 1-2；批 4-5 的 guards/digest 词表接入时在此登记）
MODULE_SPECS: dict[str, list[dict]] = {
    "quality": [
        _spec("dict_str", attr="WELFARE_CIRCLE", key="welfare_circle"),
        _spec("dict_str", attr="DISCOVERY_CIRCLE", key="discovery_circle"),
        _spec("rules", attr="KEYWORD_CIRCLE", key="keyword_circle"),
    ],
    "score": [
        _spec("dict_num", attr="_WELFARE_ACCESS", key="welfare_access"),
        _spec("dict_num", attr="_SOURCE_SCARCITY", key="source_scarcity"),
        _spec("num", attr="_DEFAULT_SCARCITY", key="default_scarcity"),
    ],
    "entity": [
        _spec("dict_str", attr="WOOL_VENDOR_FAMILY", key="vendor_family"),
    ],
    "welfare_enrich": [
        _spec("list_str", attr="LIMIT_WORDS", key="limit_words"),
        _spec("list_str", attr="CLAIMED_OUT_WORDS", key="claimed_out_words"),
        _spec("list_str", attr="ACTION_WORDS", key="action_words"),
        _spec("tuple_str", attr="_CLAIM_PATH_WORDS", key="claim_path_words"),
        _spec("tuple_str", attr="_ENRICH_DENY_WORDS", key="enrich_deny_words"),
        _spec("patterns", attr="_EXPIRY_ALT", key="expiry_patterns",
              compiled="EXPIRY_RE"),
    ],
}


def _load_ext() -> dict:
    """读 ext 段。文件/段缺失 → {}（no-op 通道）；malformed → raise。"""
    if os.environ.get("RADAR_WORDLISTS_OFF") == "1":
        return {}
    if not EXT_PATH.exists():
        return {}
    try:
        data = json.loads(EXT_PATH.read_text(encoding="utf-8"))
    except json.JSONDecodeError as exc:
        raise RuntimeError(f"词表外置文件 JSON 损坏 ({EXT_PATH}): {exc}") from exc
    ext = data.get("ext")
    if ext is None:
        return {}
    if not isinstance(ext, dict):
        raise RuntimeError(f"ext 段必须是对象: {type(ext).__name__}")
    return ext


def backfill(module_name: str, ext: dict | None = None) -> dict:
    """按 MODULE_SPECS[module_name] 回填模块属性。返回报告（供测试/审计）。

    ext 未传则自读 EXT_PATH（RADAR_WORDLISTS_OFF=1 或文件缺失 → no-op）。
    """
    import sys
    mod = sys.modules.get(module_name)
    if mod is None:
        raise RuntimeError(f"backfill 目标模块未导入: {module_name}")
    spec = MODULE_SPECS.get(module_name)
    if not spec:
        return {"module": module_name, "applied": [], "skipped": ["no_spec"]}
    if ext is None:
        ext = _load_ext().get(module_name) or {}
    applied: list[str] = []
    for s in spec:
        key = s["key"]
        if key not in ext:
            continue
        handler = _T_HANDLERS[s["kind"]]
        val = ext[key]
        handler(mod, s["attr"], val)
        if s["kind"] == "patterns" and s.get("compiled"):
            setattr(mod, s["compiled"],
                    re.compile("|".join(val)))
        applied.append(s["attr"])
    return {"module": module_name, "applied": applied, "skipped": []}
