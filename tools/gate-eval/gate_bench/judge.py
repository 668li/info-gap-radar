"""judge — 判定器适配层。

本包不关心"怎么判"，只关心"判得准不准"。所以接入方只需提供两件事：

    def replay(item: dict) -> tuple[bool, list[str]]:
        ...   # (放行?, 拒因列表)

拒因列表不要求短路——**错例信息量优先**，一次跑出全部拒因，
才能看出"这条为什么被拒"而不是"它被拒了，不知道为什么"。

版本指纹（`version()`）同样由接入方提供：判定逻辑改了，数字必须重跑，
跨版本数字直接比是自欺。默认实现是"函数源码哈希"，多数场景够用。
"""
from __future__ import annotations

import hashlib
import inspect
import textwrap
from typing import Callable, Protocol

#: 判定器签名：(条目字段) -> (放行?, 拒因列表)
Judge = Callable[[dict], "tuple[bool, list[str]]"]


class JudgeProtocol(Protocol):
    """对象式判定器：需要自身状态（模型句柄、缓存、连接池）时实现这个。"""

    def replay(self, item: dict) -> tuple[bool, list[str]]:
        ...

    def version(self) -> str:
        ...


def source_version(fn: Callable) -> str:
    """函数源码 sha256 前 12 位——判定逻辑一改，版本自动变。

    用 inspect.getsource 而非代码对象哈希：前者对可读性友好（人能看到改了什么），
    且对装饰器/闭包稳定。拿不到源码时（REPL、C 扩展）回落到 repr，仍是稳定的。
    """
    try:
        src = textwrap.dedent(inspect.getsource(fn))
    except (OSError, TypeError):
        src = repr(fn)
    return hashlib.sha256(src.encode("utf-8")).hexdigest()[:12]


class ReplayJudge:
    """把裸函数包成带 version() 的对象式判定器。"""

    def __init__(self, fn: Judge, version: str | None = None):
        self._fn = fn
        self._version = version

    def replay(self, item: dict) -> tuple[bool, list[str]]:
        return self._fn(item)

    __call__ = replay

    def version(self) -> str:
        return self._version or source_version(self._fn)


class VersionedJudge:
    """多个判定器合成一个：逐个跑，任一拒则拒，拒因合并。

    用于分层架构——粗筛层 + 精判层 + 消毒层各自可独立校准，
    合成后当整体校准。拒因带层名前缀，分层归因直接可用。
    """

    def __init__(self, layers: list[tuple[str, Judge]]):
        if not layers:
            raise ValueError("至少要一层判定器")
        self._layers = list(layers)

    def replay(self, item: dict) -> tuple[bool, list[str]]:
        reasons: list[str] = []
        for name, fn in self._layers:
            try:
                passed, rs = fn(item)
            except Exception as exc:            # 一层炸了不能静默当放行
                reasons.append(f"{name}:ERROR({type(exc).__name__})")
                continue
            if not passed:
                reasons.extend(f"{name}:{r}" for r in rs)
        return (not reasons), reasons

    __call__ = replay          # 与裸函数判定器同形，bench 两种都吃

    def version(self) -> str:
        parts = [f"{name}={source_version(fn)}" for name, fn in self._layers]
        return hashlib.sha256("\n".join(parts).encode("utf-8")).hexdigest()[:12]


def async_as_replay(fn: Callable[[dict], dict], key: str = "admit") -> Callable:
    """把"返回 dict 的判定器"接成 replay 协议。

    LLM 判定器（返回 {"admit": bool, ...}）用这个。调用失败抛异常，
    由 bench 层计入错误数而非计入误放——**API 抖动不是判定器的错**，
    混进指标会让数字失真。
    """
    def _wrapped(item: dict) -> tuple[bool, list[str]]:
        out = fn(item)
        return bool(out.get(key)), [str(v) for v in (out.get("reasons") or [])]
    return _wrapped


def rule_judge(rules: list[tuple[str, Callable[[dict], bool]]]) -> Judge:
    """由若干条独立规则合成判定器——写规则式闸门的最短路径。

    每条规则 = (规则名, 谓词)。谓词返回 True = 该规则命中 = 拒。
    规则名进拒因，所以出报告时能直接看到是哪条规则在误伤。
    """
    def _judge(item: dict) -> tuple[bool, list[str]]:
        hit = [name for name, pred in rules if _safe_pred(pred, item)]
        return (not hit), hit
    return _judge


def _safe_pred(pred: Callable[[dict], bool], item: dict) -> bool:
    try:
        return bool(pred(item))
    except Exception:
        return False          # 谓词炸了当不命中：宁可漏拒，不让一条坏规则停摆全闸