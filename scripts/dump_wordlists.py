#!/usr/bin/env python3
"""
dump_wordlists.py — 词表外置对拍工具（specs/002 批 0-2 / ADR 0017）

三条命令：
  --emit   从活代码常量生成 wool.json ext 段（杜绝手抄 typo；JSON 生成后
           模块 import 期自回填，emit 变为幂等自洽——改词 = 改 JSON，emit 仅重建）
  --dump   打印全部受管常量的 repr（每行 "module.attr = repr"）——回填后的
           实况快照；RADAR_WORDLISTS_OFF=1 时=硬编码基线
  --check  双子进程对拍：OFF 基线 vs 实况，diff 非空即失败（退出码 1）——
           字节等价不变式的机器证明，批 4-5 接入 gate_version 前置条件

用法：python scripts/dump_wordlists.py --check
"""
from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))

EXT_PATH = ROOT / "engine" / "profiles" / "wool.json"

# 与 wordlists.MODULE_SPECS 同源（emit 用）；--dump/--check 按 spec 枚举受管属性
import wordlists  # noqa: E402


def _import_modules():
    import quality
    import score
    import entity
    import welfare_enrich
    return {m: sys.modules[m] for m in ("quality", "score", "entity",
                                        "welfare_enrich")}


def _snapshot() -> dict[str, str]:
    out: dict[str, str] = {}
    for mname, mod in _import_modules().items():
        for s in wordlists.MODULE_SPECS[mname]:
            val = getattr(mod, s["attr"])
            if s["kind"] == "patterns":
                val = getattr(mod, s["compiled"])   # 编译产物参与对拍
            out[f"{mname}.{s['attr']}"] = repr(val)
    return out


def _emit_ext() -> dict:
    """活代码常量 → ext 段（真源一次成型；此后 JSON 是唯一真源）。"""
    ext: dict[str, dict] = {}
    for mname, mod in _import_modules().items():
        block: dict = {}
        for s in wordlists.MODULE_SPECS[mname]:
            if s["kind"] == "patterns":
                block[s["key"]] = list(getattr(mod, s["attr"]))
            elif s["kind"] == "rules":
                block[s["key"]] = [[list(words), circle]
                                   for words, circle in getattr(mod, s["attr"])]
            else:
                block[s["key"]] = getattr(mod, s["attr"])
        ext[mname] = block
    return ext


def cmd_emit() -> None:
    os.environ["RADAR_WORDLISTS_OFF"] = "1"     # emit 捕获硬编码基线（不回填）
    data = json.loads(EXT_PATH.read_text(encoding="utf-8")) if EXT_PATH.exists() else {}
    data["ext"] = _emit_ext()
    EXT_PATH.parent.mkdir(parents=True, exist_ok=True)
    EXT_PATH.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n",
                        encoding="utf-8")
    n = sum(len(b) for b in data["ext"].values())
    print(f"[emit] ext 段写入 {EXT_PATH}（{n} 键）——重跑 --check 验证字节等价")


def cmd_dump() -> None:
    for line, rep in sorted(_snapshot().items()):
        print(f"{line} = {rep}")


def cmd_check() -> int:
    env = dict(os.environ, RADAR_WORDLISTS_OFF="1")
    base = subprocess.run(
        [sys.executable, str(Path(__file__).resolve()), "--dump"],
        capture_output=True, text=True, env=env, check=True).stdout
    live = subprocess.run(
        [sys.executable, str(Path(__file__).resolve()), "--dump"],
        capture_output=True, text=True, check=True).stdout
    if base == live:
        rows = len(base.strip().splitlines())
        print(f"[check] 字节等价 OK：{rows} 个受管属性，OFF 基线 == 实况回填")
        return 0
    print("[check] FAIL：回填后与硬编码基线不一致——")
    for b, l in zip(base.splitlines(), live.splitlines()):
        if b != l:
            print(f"  - {b.split(' = ')[0]}\n    OFF: {b[:120]}\n    LIVE: {l[:120]}")
    return 1


def main() -> int:
    ap = argparse.ArgumentParser(description="词表外置对拍工具")
    g = ap.add_mutually_exclusive_group(required=True)
    g.add_argument("--emit", action="store_true")
    g.add_argument("--dump", action="store_true")
    g.add_argument("--check", action="store_true")
    a = ap.parse_args()
    if a.emit:
        cmd_emit()
    elif a.dump:
        cmd_dump()
    else:
        return cmd_check()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
