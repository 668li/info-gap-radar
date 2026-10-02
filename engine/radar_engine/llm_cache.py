"""
radar_engine.llm_cache —— LLM 判定跨运行缓存（ADR 0017；消"每轮日报重判全量"成本）

存储 = **复用 t_runtime_config**（引擎不建新表，v1 契约延续）：键
`engine_judge_cache:<profile>:<prompt_version>:<model>`，值 {content_hash: verdict}。
三维隔离缺一不可：profile（域隔离）/ prompt 版本（提示词一改=旧判定全失效）/ model
（换模型=换判定器）。

纪律：
  - 缓存只做加速，永不阻断——读写任何异常都降级为"照常调 API"
  - content_hash = 判定输入文本的 sha256（标题+补充原文，与 llm_gate._user_text 同源）
  - 容量 FIFO 修剪 CACHE_MAX，防 t_runtime_config 单键无限膨胀
  - 评测路径（--eval / gate-bench 重放）**不过缓存**——重放纪律要求判定器现判
"""
from __future__ import annotations

import hashlib
import json
import sys
from pathlib import Path

_REPO_ROOT = Path(__file__).resolve().parent.parent.parent
for _p in (str(_REPO_ROOT / "scripts"),):
    if _p not in sys.path:
        sys.path.insert(0, _p)

CACHE_MAX = 2000


def content_hash(item: dict) -> str:
    """判定输入指纹——llm_gate._user_text 消费的字段（title/summary）原文哈希。"""
    blob = f"{item.get('title') or ''}\n{item.get('summary') or ''}"
    return hashlib.sha256(blob.encode("utf-8")).hexdigest()


def cache_key(profile_id: str, prompt_version: str, model: str) -> str:
    return f"engine_judge_cache:{profile_id}:{prompt_version}:{model}"


def load(conn, key: str) -> dict:
    """读缓存。任何异常（无表/坏 JSON）→ {}——缓存坏了照常调 API。"""
    try:
        from db import get_config
        raw = get_config(conn, key)
        if not raw:
            return {}
        data = json.loads(raw)
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def store(conn, key: str, cache: dict) -> None:
    """写缓存（FIFO 修剪）。只入内存字典+set_config，commit 由调用方统一。"""
    try:
        if len(cache) > CACHE_MAX:
            trimmed = dict(list(cache.items())[-CACHE_MAX:])
            cache.clear()
            cache.update(trimmed)
        from db import set_config
        set_config(conn, key, json.dumps(cache, ensure_ascii=False))
    except Exception:
        pass    # 缓存写失败不阻断判定主链路
