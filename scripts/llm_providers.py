"""LLM 提供方注册表——判定器与海外源自译共用的唯一真相（2026-10-03）。

起因：DeepSeek 于 2026-10-02 起 402 余额耗尽（2375 条只判 422），判定器与
自译同时静默停摆。教训=单提供方没有故障切换。本模块给出：

  ① 多提供方注册表（DeepSeek + 阶跃星辰），key 一律只从环境变量读，仓库零硬编码；
  ② 按 RADAR_LLM_PROVIDERS 顺序逐家尝试，402/429/5xx/超时自动切下一家；
  ③ 出网守卫：https + 端点域名白名单 + DNS 解析后逐 IP 拒私网/环回/保留地址
     （与 wool_judge 原守卫同纪律，Mimosa SSRF 建议口径不降级）；
  ④ JSON 松解析：```json 围栏 / 前后废话剥离；
  ⑤ 参量降级：提供方不支持 response_format/temperature 时去参重试一次。

判定精度约定：换提供方=换判定模型，gold 校准台（gate-eval）须在换模型后重跑
一次再谈 P/R——模型换了，尺子就换了。
"""
from __future__ import annotations

import ipaddress
import json
import os
import re
import socket
import threading
import time
import urllib.parse
import urllib.request

#: 提供方注册表（顺序即默认尝试顺序）。model 可用环境变量覆盖。
#: STEPFUN_BASE_URL 可切国际端点（api.stepfun.ai）；INTERNAI_BASE_URL 同理——
#: 覆盖端点一律仍受 ALLOWED_HOSTS 守卫。
_STEPFUN_BASE = os.environ.get("STEPFUN_BASE_URL",
                               "https://api.stepfun.com/v1").rstrip("/")
_INTERNAI_BASE = os.environ.get("INTERNAI_BASE_URL",
                                "https://discovery-api.intern-ai.org.cn/v1").rstrip("/")

SPECS: dict[str, dict] = {
    # 书生·InternAI 开放平台（上海AI实验室，OpenAI 兼容）：2026-10-03 用户接入，
    # 托管 deepseek-v4-flash——当前首选（deepseek/stepfun 两家账户均 402 欠费）
    "internai": {
        "url": _INTERNAI_BASE + "/chat/completions",
        "model": "deepseek-v4-flash-0731",
        "model_env": "INTERNAI_MODEL",
        "key_envs": ("INTERNAI_API_KEY",),
        "host": urllib.parse.urlparse(_INTERNAI_BASE).hostname
                or "discovery-api.intern-ai.org.cn",
        "portal": "platform.intern-ai.org.cn",
    },
    "deepseek": {
        "url": "https://api.deepseek.com/v1/chat/completions",
        "model": "deepseek-chat",
        "model_env": "DEEPSEEK_MODEL",
        "key_envs": ("DEEPSEEK_API_KEY",),
        "host": "api.deepseek.com",
        "portal": "platform.deepseek.com",
    },
    "stepfun": {
        # 阶跃星辰（StepFun）：OpenAI 兼容，官方文档 platform.stepfun.com
        "url": _STEPFUN_BASE + "/chat/completions",
        "model": "step-3.5-flash",
        "model_env": "STEPFUN_MODEL",
        "key_envs": ("STEP_API_KEY", "STEPFUN_API_KEY"),
        "host": urllib.parse.urlparse(_STEPFUN_BASE).hostname or "api.stepfun.com",
        "portal": "platform.stepfun.com",
    },
}

#: 全局允许的 API 主机（端点守卫第二道：spec 里的 host 必须在此集合内）。
ALLOWED_HOSTS = {"api.deepseek.com", "api.stepfun.com", "api.stepfun.ai",
                 "discovery-api.intern-ai.org.cn"}

DEFAULT_ORDER = "internai,deepseek,stepfun"
_FENCE_RE = re.compile(r"```(?:json)?\s*(.+?)```", re.S)
_TLS = threading.local()


# ---------------- 注册表查询 ----------------

def order() -> list[str]:
    """尝试顺序：RADAR_JLLM_PROVIDERS 覆盖（逗号分隔），未知名丢弃。"""
    raw = os.environ.get("RADAR_LLM_PROVIDERS") or DEFAULT_ORDER
    names = [n.strip() for n in raw.split(",") if n.strip()]
    return [n for n in names if n in SPECS] or [n for n in DEFAULT_ORDER.split(",") if n in SPECS]


def provider_key(name: str) -> str | None:
    """取该提供方的 key（按 key_envs 顺序取第一个已设置的）；无则 None。"""
    for env in SPECS[name]["key_envs"]:
        v = os.environ.get(env)
        if v:
            return v
    return None


def model_of(name: str) -> str:
    sp = SPECS[name]
    return os.environ.get(sp["model_env"]) or sp["model"]


def configured() -> list[str]:
    """已配置 key 的提供方，按尝试顺序。"""
    return [n for n in order() if provider_key(n)]


def active_summary() -> str:
    """人读一行：尝试顺序 + 各家模型（无 key 的标注待配置）。"""
    parts = []
    for n in order():
        mark = "" if provider_key(n) else "·无key"
        parts.append(f"{n}:{model_of(n)}{mark}")
    return " → ".join(parts)


def last_used() -> tuple[str, str] | None:
    """本线程最近一次成功调用的 (provider, model)——用于落库审计列。"""
    return getattr(_TLS, "last", None)


# ---------------- 出网守卫（SSRF） ----------------

def guarded(url: str, expect_host: str | None = None) -> str:
    """端点守卫：https + 域名白名单（spec 主机 ∩ ALLOWED_HOSTS）+ DNS 公网校验。"""
    u = urllib.parse.urlparse(url)
    if u.scheme != "https":
        raise ValueError(f"LLM API 端点必须 https: {url!r}")
    host = (u.hostname or "").lower()
    if host not in ALLOWED_HOSTS or (expect_host and host != expect_host):
        raise ValueError(f"LLM API 端点不在白名单: {url!r}")
    for _f, _s, _p, _c, sa in socket.getaddrinfo(host, 443, proto=socket.IPPROTO_TCP):
        ip = ipaddress.ip_address(sa[0])
        if (ip.is_private or ip.is_loopback or ip.is_link_local
                or ip.is_reserved or ip.is_multicast):
            raise ValueError(f"LLM API 解析到非公网地址: {ip}")
    return url


# ---------------- 调用 ----------------

def _post(url: str, key: str, payload: dict, timeout: int) -> str:
    req = urllib.request.Request(
        url, data=json.dumps(payload, ensure_ascii=False).encode(),
        headers={"Authorization": f"Bearer {key}", "Content-Type": "application/json"},
        method="POST")
    with urllib.request.urlopen(req, timeout=timeout) as r:
        j = json.loads(r.read())
    return str(j["choices"][0]["message"]["content"] or "").strip()


def _parse_json_loose(raw: str, allow_list: bool = False):
    """严格 JSON → ```json 围栏 → 首尾括号块。三级松解析，**类型严格**：
    默认只认 dict（判定器）；allow_list=True 只认 list（自译批）。
    类型不匹配宁可失败切下一家——对象包数组的形态会让批处理错位映射。"""
    want = (list,) if allow_list else (dict,)

    def _ok(v):
        return isinstance(v, want)

    attempts = [raw]
    m = _FENCE_RE.search(raw)
    if m:
        attempts.insert(0, m.group(1).strip())
    open_c, close_c = ("[", "]") if allow_list else ("{", "}")
    i, j = raw.find(open_c), raw.rfind(close_c)
    if i >= 0 and j > i:
        attempts.append(raw[i:j + 1])
    for s in attempts:
        try:
            out = json.loads(s)
            if _ok(out):
                return out
        except Exception:
            pass
    raise RuntimeError(f"返回非 JSON {'数组' if allow_list else '对象'}: {raw[:120]}")


def _param_unsupported(msg: str) -> bool:
    low = msg.lower()
    return ("response_format" in msg or "json_object" in msg or "temperature" in msg
            or ("400" in msg and ("unsupported" in low or "not support" in low
                                  or "invalid" in low)))


def _retry_bigger(url: str, key: str, payload: dict, raw: str | None,
                  max_tokens: int, timeout: int) -> str:
    """推理预算阶梯：把 max_tokens 提到 3 倍重试一次，同提供方。

    只在预算尚未到顶时重试（到顶再重试只是把同样的失败多烧一遍）。
    2026-10-04 生产实测 2000 仍不够个别复杂条目，故阶梯上限是 3×。
    """
    if payload.get("max_tokens", 0) >= max_tokens * 3:
        return raw or ""
    retry = dict(payload)
    retry["max_tokens"] = max_tokens * 3
    try:
        return _post(url, key, retry, timeout)
    except Exception:
        return raw or ""


def chat_json(system: str, user: str, max_tokens: int = 300, timeout: int = 60,
              provider: str | None = None, allow_list: bool = False):
    """调 LLM 取结构化 JSON。provider=None 时按注册表顺序故障切换。

    返回 (解析后 dict 或 list, 实际成功的 provider 名)。全部失败抛 RuntimeError，
    错误串按家拼接（保留每家最后错误，自检诊断需要）。allow_list=True 接受
    JSON 数组（自译批处理要的是字符串数组不是对象）。
    """
    names = [provider] if provider else configured()
    if not names:
        envs = " / ".join(e for n in order() for e in SPECS[n]["key_envs"])
        raise RuntimeError(f"无已配置的 LLM key（{envs}）")
    errors: list[str] = []
    for name in names:
        sp = SPECS[name]
        key = provider_key(name)
        if not key:
            errors.append(f"{name}: 未配置 key（{sp['key_envs'][0]}）")
            continue
        try:
            url = guarded(sp["url"], sp["host"])
        except Exception as e:
            errors.append(f"{name}: 端点守卫拒绝（{e}）")
            continue
        model = model_of(name)
        base = {"model": model, "max_tokens": max_tokens,
                "messages": [{"role": "system", "content": system},
                             {"role": "user", "content": user}]}
        ladder = ({"temperature": 0},) if allow_list else (
            # 数组模式（自译）不挂 json_object——它会把数组逼成对象；对象模式挂，
            # 不支持时下方按 _param_unsupported 去参重试一次
            {"temperature": 0, "response_format": {"type": "json_object"}}, {})
        for extra in ladder:
            payload = dict(base)
            payload.update(extra)
            try:
                raw = _post(url, key, payload, timeout)
                if not raw:
                    # 推理型模型典型病：max_tokens 被 reasoning_content 吃光，正文为空。
                    raw = _retry_bigger(url, key, payload, raw, max_tokens, timeout)
                    if not raw:
                        raise RuntimeError("返回 content 为空——疑似推理耗尽 max_tokens，"
                                           "调大 max_tokens 重试")
                try:
                    out = _parse_json_loose(raw, allow_list)
                except RuntimeError:
                    # **截断**型失败（2026-10-05 金标实测抓到）：正文非空但 JSON 断在
                    # 半路，形如 `{"admit": true, "confidence": 0.95, "`——同一病因
                    # （预算被推理吃光），但旧阶梯只认「空正文」，于是直接判失败切下一家，
                    # 而下一家是 402，样本被静默踢出指标。截断必须与空正文同等对待。
                    raw = _retry_bigger(url, key, payload, None, max_tokens, timeout)
                    out = _parse_json_loose(raw, allow_list)
                _TLS.last = (name, model)
                return out, name
            except Exception as e:
                msg = f"{type(e).__name__}: {e}"
                errors.append(f"{name}: {msg[:140]}")
                if extra and _param_unsupported(msg):
                    continue  # 去参重试一次（该提供方不支持 response_format/temperature）
                break
    raise RuntimeError("判定调用失败: " + " | ".join(errors[-3:]))


# ---------------- 自检诊断 ----------------

def diagnose(name: str, err: str) -> str:
    """单提供方失败 → 一行可行动中文诊断（无 key/402/401·403/网络/其他）。"""
    sp = SPECS[name]
    low = err.lower()
    if "402" in err or "insufficient balance" in low:
        return (f"{name} 不可用：402=余额不足，请到 {sp['portal']} 充值后重跑本命令"
                f"（最后错误={err[:120]}）")
    if "401" in err or "403" in err or "authentication" in low:
        return (f"{name} 不可用：key 无效或无权限，请到 {sp['portal']} 核对 "
                f"{sp['key_envs'][0]} 是否正确/未被删除（最后错误={err[:120]}）")
    if ("timed out" in low or "timeout" in low or "urlopen error" in low
            or "getaddrinfo" in low or "connection" in low):
        return (f"{name} 不可用：网络不通/超时——检查代理与 {sp['host']} 连通性后重试"
                f"（最后错误={err[:120]}）")
    if "未配置 key" in err:
        return f"{name}：{err}（到 {sp['portal']} 取 key 后设 {sp['key_envs'][0]}）"
    return f"{name} 不可用：{err[:200]}——排查后重跑本命令"


def probe_once(name: str, system: str, user: str,
               call) -> str | None:
    """对单个提供方做一次最小调用（call=注入的调用函数，便于测试 mock）。返回错误行；成功返回 None。"""
    try:
        call(name, system, user)
        return None
    except Exception as e:
        return diagnose(name, f"{type(e).__name__}: {e}")


def status_lines() -> list[str]:
    """零网络配置态：每家一行（可用 key/待配置），供 doctor 展示。"""
    lines = []
    for n in order():
        sp = SPECS[n]
        if provider_key(n):
            lines.append(f"{n}：已配置 key（model={model_of(n)}，到 {sp['portal']} 管理）")
        else:
            lines.append(f"{n}：未配置 key（设 {sp['key_envs'][0]}，到 {sp['portal']} 取）")
    return lines


def _sleep_once() -> None:
    time.sleep(1)
