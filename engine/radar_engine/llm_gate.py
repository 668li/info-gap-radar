"""
radar_engine.llm_gate —— LLMJudgeGate：可评测的 LLM 判定闸（specs/002 契约⑤）

调研判定（2026-10-02）：全市场零先例之一——所有竞品的 LLM 蒸馏都是不可评测黑盒
（TrendRadar v6.5 还要关键词回退）。本闸把主仓 ADR 0010 的判定器纪律带进引擎：

  - **提示词外置**：profile.gate.llm_judge.prompt_file 指向文本文件，领域判据
    全在文件里，引擎代码零领域词；wool 提示词从 wool_judge.JUDGE_SYSTEM 逐字迁出
  - **版本指纹** = prompt 文件 sha256（judge_version 纪律：一改版本自动变，
    跨版本 P/R 不可直接比——tools/gate-eval 同款）
  - **调用委托** wool_judge._chat_json(prompt, user)：领域无关原语，SSRF 端点
    守卫 + 重试 + DEEPSEEK_API_KEY 同源，本模块零 API 管线
  - **失败语义**（gate-bench 口径）：无 key / 调用失败 / 配额超限 → **放行并留痕**
    （词表闸结论兜底），错误计数挂 gate 实例（pipeline 上报）——API 抖动不是
    判定器的错，混进拒因会让 P/R 失真
  - **每日配额**：max_daily 条/天，超限待判——成本纪律，防开放世界刷爆账单
"""
from __future__ import annotations

import hashlib
import sys
from datetime import datetime, timezone
from pathlib import Path

_ENGINE_ROOT = Path(__file__).resolve().parent.parent
_REPO_ROOT = _ENGINE_ROOT.parent
for _p in (str(_REPO_ROOT / "scripts"),):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import wool_judge  # noqa: E402  （复用 _chat_json 的 SSRF 守卫与重试，不复制管线）

#: 单轮连续失败熔断阈值（连续 N 错→停调 API，剩余即时兜底，下轮自动重试）
ERROR_BREAKER_N = 10


def _resolve_prompt(profile: dict, cfg: dict) -> str:
    """prompt_file 解析：绝对路径直用；相对路径先对 profile 所在目录、再对
    engine/prompts/ 兜底。文件缺失即抛——判据静默缺失=黑盒回归。"""
    raw = cfg.get("prompt_file") or ""
    if not raw:
        raise ValueError("gate.llm_judge.prompt_file 未配置")
    p = Path(raw)
    if not p.is_absolute():
        base = profile.get("_source_path")
        cand = Path(base).parent / raw if base else None
        if cand and cand.exists():
            return cand.read_text(encoding="utf-8")
        p = _ENGINE_ROOT / "prompts" / raw
    if not p.exists():
        raise FileNotFoundError(f"判定提示词不存在: {p}")
    return p.read_text(encoding="utf-8")


class LLMJudgeGate:
    """Gate 协议实现：judge(item)->(pass, reasons)；version()=prompt sha256。

    reasons 语义（与词表闸对齐）：拒=admit=false（reason 取判定器输出）；
    放行恒 reasons=[]。不可用/超限走「放行+留痕+计数」三件事（实例属性
    errors/fallbacks 供 pipeline 上报，Chain 层不丢信息）。
    提供 conn 时启用跨运行判定缓存（llm_cache，三维键 profile/prompt版本/model）
    ——评测重放路径不传 conn，保证判定器现判。
    """

    def __init__(self, profile: dict, conn=None):
        cfg = (profile["gate"].get("llm_judge") or {})
        if not cfg:
            raise ValueError("gate.plugins 引用了 llm 但未配置 gate.llm_judge")
        self._prompt = _resolve_prompt(profile, cfg)
        self._vid = hashlib.sha256(self._prompt.encode("utf-8")).hexdigest()[:16]
        model = cfg.get("model")
        if model:   # 单进程 CLI 内覆盖判定模型（wool_judge 默认 deepseek-chat）
            wool_judge.JUDGE_MODEL = str(model)
        self.max_daily = int(cfg.get("max_daily") or 200)
        self._day = self._today()
        self._used = 0
        #: 观测计数（pipeline 上报用）——不计入拒因，gate-bench 口径
        self.errors = 0
        self.fallbacks = 0
        self.judged = 0
        self.cache_hits = 0
        #: 单轮熔断：连续 ERROR_BREAKER_N 次调用失败 → 本轮停调 API
        #: （key 欠费/限流日：102 次×完整重试能烧穿数分钟——熔断后剩余即时兜底，
        #:  下轮自动重试。计数如实，metrics 不失真）
        self._consec_errors = 0
        self._api_down = False
        #: 判定缓存（三维键含本 gate 的 profile/prompt 版本/model；conn 缺省=不缓存）
        self._conn = conn
        self._cache = {}
        self._cache_key = ""
        if conn is not None:
            from . import llm_cache
            from .profile import profile_id
            self._cache_key = llm_cache.cache_key(
                profile_id(profile), self._vid, str(wool_judge.JUDGE_MODEL))
            self._cache = llm_cache.load(conn, self._cache_key)

    @staticmethod
    def _today() -> str:
        return datetime.now(timezone.utc).strftime("%Y-%m-%d")

    def _quota_ok(self) -> bool:
        today = self._today()
        if today != self._day:            # 日界滚动
            self._day, self._used = today, 0
        return self._used < self.max_daily

    def _user_text(self, item: dict) -> str:
        user = f"标题：{item.get('title') or ''}\n来源：{item.get('source_name') or '未知'}"
        if item.get("summary"):
            user += f"\n补充：{str(item['summary'])[:400]}"
        return user

    def judge(self, item: dict) -> tuple[bool, list[str]]:
        if self._api_down or not self._quota_ok():
            self.fallbacks += 1
            return True, []               # 配额超限/单轮熔断：词表闸兜底，待判
        h = None
        if self._conn is not None:
            from . import llm_cache
            h = llm_cache.content_hash(item)
            cached = self._cache.get(h)
            if cached is not None:        # 三维键命中：profile/提示词版本/model 隔离
                self.cache_hits += 1
                admit = cached.get("admit")
                if isinstance(admit, str):
                    admit = admit.strip().lower() in ("true", "1", "yes")
                if admit:
                    return True, []
                reason = str(cached.get("reason") or "llm_reject")[:40]
                return False, [f"llm:{reason}"]
        try:
            out = wool_judge._chat_json(self._prompt, self._user_text(item))
        except Exception:
            self.errors += 1
            self.fallbacks += 1
            self._consec_errors += 1
            if self._consec_errors >= ERROR_BREAKER_N:
                self._api_down = True     # 本轮熔断：剩余即时兜底，下轮自动重试
            return True, []               # 无 key/网络抖动：同上，如实计数
        self._consec_errors = 0
        self._used += 1
        self.judged += 1
        if self._conn is not None:
            self._cache[h] = out
            from . import llm_cache
            llm_cache.store(self._conn, self._cache_key, self._cache)
        admit = out.get("admit")
        if isinstance(admit, str):
            admit = admit.strip().lower() in ("true", "1", "yes")
        if admit:
            return True, []
        reason = str(out.get("reason") or "llm_reject")[:40]
        return False, [f"llm:{reason}"]

    def version(self) -> str:
        return self._vid
