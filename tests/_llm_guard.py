"""测试用 LLM 凭证隔离（2026-10-05）。

**为什么需要它**：一批集成测试的密闭性靠「摘掉 `DEEPSEEK_API_KEY`，让判定器走
no_key 降级路径」实现。那在只有一家 provider 时是充分的，但 `llm_providers`
后来扩成三家（internai / deepseek / stepfun），只摘一个 key 就不再让
`configured()` 为空 —— 测试于是**真的发出 LLM 请求**（实测单测耗时从 0.5s 涨到
17.5s，输出里出现「判定 5（收 5 / 拒 0）」），判定结果随外部服务状态漂移，
断言分区就红了。

所以隔离必须**跟着注册表走**：摘掉 `SPECS` 里所有 provider 的 key 变量，
而不是写死一个名字。这样以后加第四家也不会再破。

用法：
    saved = pop_all_provider_keys()
    try:
        ...  # 断言「判定器不可用」这类降级行为
    finally:
        restore_provider_keys(saved)
"""
import os
import sys
from pathlib import Path

_ROOT = Path(__file__).resolve().parent.parent
if str(_ROOT / "scripts") not in sys.path:
    sys.path.insert(0, str(_ROOT / "scripts"))

import llm_providers  # noqa: E402


def all_key_envs() -> set[str]:
    """注册表里所有 provider 用到的 key 环境变量名。"""
    envs: set[str] = set()
    for spec in llm_providers.SPECS.values():
        envs.update(spec.get("key_envs") or ())
    return envs


def pop_all_provider_keys() -> dict:
    """摘掉全部 provider 的 key 环境变量，返回原值以便还原。"""
    saved: dict = {}
    for env in all_key_envs():
        value = os.environ.pop(env, None)
        if value is not None:
            saved[env] = value
    return saved


def restore_provider_keys(saved: dict) -> None:
    """还原 pop_all_provider_keys 摘掉的变量。"""
    for env, value in saved.items():
        os.environ[env] = value


def env_without_any_key() -> dict:
    """整份环境去掉全部 provider key（给 mock.patch.dict 用）。"""
    drop = all_key_envs()
    return {k: v for k, v in os.environ.items() if k not in drop}
