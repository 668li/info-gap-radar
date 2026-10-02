#!/usr/bin/env python3
"""
free_registry.py — 免费模型注册表 diff 通道（2026-09-30 ADR 0012 阶段 4.1/4.2）

第一性原理：这个项目存在至今最大的失败模式不是「漏报」，而是**误报**——
用户实测置顶三条全部要花钱，闸门连补三次（成品号/平替/住宅 IP）仍漏。
根因是「是否免费」一直靠 LLM 语义判断，而语义判断面对「本地产不花钱」
和「白给你调用额度」这类细微差别时不可靠。

所以把架构反过来：**轮询结构化价格注册表做 diff，只有出现「新免费模型」时
才去查公告找佐证**。新闻源从「判定者」降级为「佐证与溯源」。

⚠️ 本模块最关键的一条纪律：**免费判据按后缀，不按 0 值。**

  OpenRouter      零价模型 id 带 `:free` 后缀  → 按后缀判
  Vercel Gateway  零价模型 id 带 `-free` 后缀  → 按后缀判
  models.dev      `cost.input==0` 的模型里，**大部分是「你自己跑不花钱」的
                   本地/自托管条目**（如 cloudflare/@cf/*-lora），不是白给额度。
                   按 0 值判定会把自托管模型误报成「免费额度」——这正是
                   置顶翻车那一类错误的机理。

  所以 models.dev 走独立的 self_host_only 判定：本地 provider 前缀白名单
  命中即打 `self_host_only=True`，默认不计入「真免费额度」。

三个端点全部免 API key、返回 JSON、2026-09-30 实测有活数据。快照存
t_runtime_config（沿用 backup.py / source_health 的 key-value 用法，不新增表）。

出网守卫：协议 + host 白名单 + DNS 解析后逐 IP 阻断私网/环回/链路本地，
写法对齐 wool_judge._guarded_endpoint（ADR 0010 模块纪律 / Mimosa SSRF 建议）。

零依赖 stdlib。
"""
from __future__ import annotations

import ipaddress
import json
import socket
import urllib.parse
import urllib.request
from datetime import datetime, timezone

import db

# ============ 注册表定义（改这里 + 配套测试，禁止散落硬编码） ============
OPENROUTER_URL = "https://openrouter.ai/api/v1/models"
VERCEL_GATEWAY_URL = "https://ai-gateway.vercel.sh/v1/models"
MODELS_DEV_URL = "https://models.dev/api.json"

#: 出网 host 白名单——只允许这三个注册表。_fetch_json 拿到任何不在表里的
#: host 都直接拒绝（防配置被改成本机/内网地址）。
ALLOWED_HOSTS = ("openrouter.ai", "ai-gateway.vercel.sh", "models.dev")

#: models.dev 里「本地/自托管不计费」的 provider 标识。命中即判 self_host_only，
#: 不计入真·免费额度。扩充这个表等于扩充「什么不算白给额度」的知识。
SELF_HOST_MARKERS = (
    "local", "llama", "ollama", "lmstudio", "lm-studio", "vllm", "llamafile",
    "localai", "jan", "gpt4all", "lmsys", "kobold", "text-generation-webui",
    # models.dev 里 cloudflare/@cf/* 这批 0 价条目是 Workers AI 上的自托管权重，
    # 「你自己跑不花钱」而非「白给额度」——2026-09-30 外部调研点名的反例。
    "cloudflare", "@cf",
)

#: 免费后缀判据（ADR 0012 阶段 4.2 的核心，勿改成数值比较）
OPENROUTER_FREE_SUFFIX = ":free"
VERCEL_FREE_SUFFIX = "-free"

#: 快照在 t_runtime_config 里的键前缀
SNAPSHOT_KEY_PREFIX = "free_registry_snapshot_"

HTTP_TIMEOUT = 20
UA = "Mozilla/5.0 (info-gap-radar free-registry; +local)"


def _now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def _guarded_url(url: str) -> str:
    """出网端点守卫：协议 + host 白名单 + DNS 解析后逐 IP 阻断非公网。

    与 wool_judge._guarded_endpoint 同款纪律。URL 全部来自本模块常量
    （不接受调用方传参），这层是纵深防御：常量被改坏、配置文件被篡改、
    或将来有人复用这个函数时，私网/环回/元数据地址都进不来。
    """
    u = urllib.parse.urlparse(url)
    if u.scheme != "https":
        raise ValueError(f"注册表端点必须 https: {url!r}")
    if u.hostname not in ALLOWED_HOSTS:
        raise ValueError(f"注册表 host 不在白名单: {u.hostname!r}")
    for _f, _s, _p, _c, sa in socket.getaddrinfo(
            u.hostname, 443, proto=socket.IPPROTO_TCP):
        ip = ipaddress.ip_address(sa[0])
        if (ip.is_private or ip.is_loopback or ip.is_link_local
                or ip.is_reserved or ip.is_multicast):
            raise ValueError(f"注册表解析到非公网地址: {ip}")
    return url


def _fetch_json(url: str) -> dict | list:
    """取 JSON。端点过 _guarded_url 守卫；TLS 校验关闭与 fetcher.fetch_http
    同款（公开端点在部分网络下证书链不完整），守卫已确保不会打到内网。"""
    safe = _guarded_url(url)
    req = urllib.request.Request(safe, headers={"User-Agent": UA})
    import ssl
    ctx = ssl.create_default_context()
    ctx.check_hostname = False
    ctx.verify_mode = ssl.CERT_NONE
    with urllib.request.urlopen(req, timeout=HTTP_TIMEOUT, context=ctx) as resp:
        raw = resp.read(8_000_000)
    return json.loads(raw.decode("utf-8", errors="replace"))


# ============ 三个 extractor：各自的免费判据 ============

def extract_openrouter(payload: dict) -> dict[str, dict]:
    """OpenRouter `{data:[{id, pricing:{...}, context_length}]}`。

    判据：`id.endswith(':free')`。**不比较 pricing 是否为 0** —— 0 值在
    本注册表里语义不够硬（可能含本地 provider），后缀才是厂商自己的语义声明。
    """
    out: dict[str, dict] = {}
    for m in (payload or {}).get("data") or []:
        if not isinstance(m, dict):
            continue
        mid = m.get("id") or ""
        if not mid.endswith(OPENROUTER_FREE_SUFFIX):
            continue
        out[mid] = {
            "provider": mid.split("/")[0] if "/" in mid else "openrouter",
            "context": m.get("context_length"),
            "registry": "openrouter",
            "free_by": "id 后缀 :free",
        }
    return out


def extract_vercel_gateway(payload: dict) -> dict[str, dict]:
    """Vercel AI Gateway `{data:[{id, pricing:{input,output}}]}`。判据 `-free` 后缀。"""
    out: dict[str, dict] = {}
    for m in (payload or {}).get("data") or []:
        if not isinstance(m, dict):
            continue
        mid = m.get("id") or ""
        if not mid.endswith(VERCEL_FREE_SUFFIX):
            continue
        out[mid] = {
            "provider": mid.split("/")[0] if "/" in mid else "vercel-ai-gateway",
            "registry": "vercel_gateway",
            "free_by": "id 后缀 -free",
        }
    return out


def is_self_host_only(provider: str) -> bool:
    """models.dev 的 provider 是否属于「本地/自托管不计费」类。"""
    p = (provider or "").lower()
    return any(marker in p for marker in SELF_HOST_MARKERS)


def extract_models_dev(payload: dict) -> dict[str, dict]:
    """models.dev `{provider_id: {models:{model_id:{cost:{input,output}}}}}`。

    这里**必须**比 0 值（该注册表没有后缀语义），但比完要用 `is_self_host_only`
    把「本地自托管」摘出去——只摘出去还不够，命中时额外打 self_host_only=True
    留在快照里，便于日后人工复核。
    """
    out: dict[str, dict] = {}
    for pid, prov in (payload or {}).items():
        if not isinstance(prov, dict):
            continue
        for mid, spec in (prov.get("models") or {}).items():
            if not isinstance(spec, dict):
                continue
            cost = spec.get("cost")
            if not isinstance(cost, dict):
                continue
            try:
                zero = (float(cost.get("input", 1)) == 0.0
                        and float(cost.get("output", 1)) == 0.0)
            except (TypeError, ValueError):
                continue
            if not zero:
                continue
            out[f"{pid}/{mid}"] = {
                "provider": pid,
                "context": spec.get("limit"),
                "registry": "models_dev",
                "free_by": "cost.input==0 且 cost.output==0",
                "self_host_only": is_self_host_only(pid),
            }
    return out


EXTRACTORS = {
    "openrouter": (OPENROUTER_URL, extract_openrouter),
    "vercel_gateway": (VERCEL_GATEWAY_URL, extract_vercel_gateway),
    "models_dev": (MODELS_DEV_URL, extract_models_dev),
}


# ============ 快照与 diff ============

def load_snapshot(conn, registry: str) -> dict:
    """读上次快照。走 db.get_config（幂等 upsert 的既有封装，不手写 SQL）。"""
    raw = db.get_config(conn, SNAPSHOT_KEY_PREFIX + registry)
    if not raw:
        return {}
    try:
        return (json.loads(raw) or {}).get("models") or {}
    except (ValueError, TypeError):
        return {}


def save_snapshot(conn, registry: str, snap: dict, commit: bool = True) -> None:
    """写快照。

    commit=False 时**不提交**，让快照与调用方的其他写入同处一个事务。这对
    fetcher 适配器是必需的：ADR 0008 的 F1 试抓靠 `conn.rollback()` 整体回滚，
    而 db.set_config 内部会 commit —— 若试抓把快照落库，真实运行就看不到
    「新增」了（试抓已消费）。commit=True 供独立 CLI 使用。

    config_key 是 VARCHAR(40)；`free_registry_snapshot_`（23）+ 最长注册表名
    `vercel_gateway`（14）= 37 字，留有余量。改前缀时注意这个上限。
    """
    payload = json.dumps({"saved_at": _now_iso(), "models": snap},
                         ensure_ascii=False, sort_keys=True)
    key = SNAPSHOT_KEY_PREFIX + registry
    if commit:
        db.set_config(conn, key, payload)
        return
    conn.execute(
        """
        INSERT INTO t_runtime_config (profile_id, config_key, config_value)
        VALUES (?, ?, ?)
        ON CONFLICT(profile_id, config_key)
        DO UPDATE SET config_value=excluded.config_value,
                      updated_at=strftime('%Y-%m-%dT%H:%M:%fZ','now')
        """,
        (PROFILE_DEFAULT, key, payload),
    )


def diff_new_free(current: dict[str, dict], previous: dict[str, dict],
                  include_self_host: bool = False) -> list[dict]:
    """返回「本轮新出现的免费模型」（按 key 集合差）。

    排除 self_host_only（默认）：models.dev 里的本地条目数量极大且与「白给
    额度」无关，混进来会把日报淹掉。要看它们时显式开 include_self_host。
    """
    prev_keys = set(previous or {})
    out = []
    for mid, info in (current or {}).items():
        if mid in prev_keys:
            continue
        if info.get("self_host_only") and not include_self_host:
            continue
        out.append({"id": mid, **info})
    out.sort(key=lambda x: x["id"])
    return out


def poll(conn, registries: tuple[str, ...] = tuple(EXTRACTORS),
         dry_run: bool = False, include_self_host: bool = False,
         emit_baseline: bool = False, commit_snapshots: bool = True) -> dict:
    """轮询各注册表，返回新增免费模型清单。快照在非 dry-run 时落库。

    冷启动守卫（无 emit_baseline 时）：某注册表**首次**轮询（此前无快照）只建
    基线、不产条目。必须这么做的理由：models.dev 现有 637 个零价条目，
    OpenRouter 16 个，Vercel 3 个——首轮若全当「新增」，一次就把日报灌进
    646 条，全是存量而非情报。基线之后每轮只报真正新上架的。

    端点消失 / 畸形返回 / 限流都不抛异常中断——该注册表本轮记为 degraded，
    **不动它的旧快照**。这是必须的：若失败时把快照清空，下一轮所有条目都会
    变成「新增」，日报被历史垃圾淹没（2026-09-30 GDELT 429 的教训）。

    commit_snapshots=False 时快照只写进当前事务不提交，供 fetcher 适配器用
    （试抓 rollback 要能把快照一起撤销，见 save_snapshot 的说明）。
    """
    result: dict = {"ok": [], "degraded": [], "new": [], "dry": dry_run,
                    "baselined": []}
    for name in registries:
        url, extractor = EXTRACTORS[name]
        try:
            current = extractor(_fetch_json(url))
        except Exception as e:  # noqa: BLE001 — 单注册表失败不该中断整轮
            result["degraded"].append(
                {"registry": name, "error": f"{type(e).__name__}: {e}"})
            continue
        previous = load_snapshot(conn, name)
        if not previous and not emit_baseline:
            result["baselined"].append({"registry": name, "total_free": len(current)})
            if not dry_run:
                save_snapshot(conn, name, current, commit=commit_snapshots)
            continue
        fresh = diff_new_free(current, previous, include_self_host)
        result["ok"].append({"registry": name, "total_free": len(current),
                             "new_free": len(fresh)})
        result["new"].extend(fresh)
        if not dry_run:
            save_snapshot(conn, name, current, commit=commit_snapshots)
    if not dry_run and commit_snapshots:
        conn.commit()
    result["new"].sort(key=lambda x: (x.get("registry", ""), x["id"]))
    return result


def to_items(new_models: list[dict]) -> list[dict]:
    """把新免费模型转成 t_raw_item 条目（供 _store_items 落库）。

    标题显式带「新免费」与注册表名，让下游词表闸（guards / score_core）直接
    命中信号词，无需为这个通道单开特例。
    """
    items: list[dict] = []
    for m in new_models:
        reg = m.get("registry", "registry")
        ctx = m.get("context")
        tail = f"，{ctx:,} tokens 上下文" if isinstance(ctx, int) and ctx else ""
        title = f"【新免费】{m['id']} 上架 {reg} 零价档{tail}"
        summary = (
            f"注册表 {reg} 检测到新上架的零价模型。\n"
            f"模型 id：{m['id']}\n"
            f"provider：{m.get('provider', '-')}\n"
            f"免费判据：{m.get('free_by', '-')}\n"
            f"上下文：{ctx if ctx else '未标注'}\n"
            f"自托管条目：{'是（仅本地不计费，非免费额度）' if m.get('self_host_only') else '否'}\n\n"
            f"去该注册表确认额度与限流：{EXTRACTORS.get(reg, ('-',))[0]}"
        )
        items.append({
            "title": title,
            "url": EXTRACTORS.get(reg, ("-",))[0],
            "published": None,
            "summary": summary,
            "extra": json.dumps({"free_registry": reg, "model_id": m["id"],
                                 "self_host_only": bool(m.get("self_host_only"))},
                                ensure_ascii=False),
        })
    return items


if __name__ == "__main__":
    import argparse

    import db

    db.force_utf8_stdio()
    ap = argparse.ArgumentParser(description="免费模型注册表 diff（ADR 0012 阶段 4）")
    ap.add_argument("--dry-run", action="store_true", help="只算不写快照")
    ap.add_argument("--include-self-host", action="store_true",
                    help="含 models.dev 的本地自托管条目（默认排除）")
    ap.add_argument("--registry", action="append", default=None,
                    choices=sorted(EXTRACTORS), help="只查指定注册表（可重复）")
    ap.add_argument("--emit-baseline", action="store_true",
                    help="首次轮询也把全部零价条目当新增（默认只建基线不发条目）")
    args = ap.parse_args()
    conn = db.get_connection()
    try:
        rep = poll(conn,
                   registries=tuple(args.registry) if args.registry else tuple(EXTRACTORS),
                   dry_run=args.dry_run, include_self_host=args.include_self_host,
                   emit_baseline=args.emit_baseline)
        for b in rep["baselined"]:
            print(f"[free-registry] {b['registry']:16} 冷启动基线 {b['total_free']:4d} 个"
                  f"（本轮只建基线，不产条目；要全量输出加 --emit-baseline）")
        for ok in rep["ok"]:
            print(f"[free-registry] {ok['registry']:16} 零价 {ok['total_free']:4d} 个 · "
                  f"本轮新增 {ok['new_free']}")
        for bad in rep["degraded"]:
            print(f"[free-registry] {bad['registry']:16} 降级（旧快照保持不变）：{bad['error']}")
        if rep["new"]:
            print(f"\n新增免费模型 {len(rep['new'])} 个：")
            for it in to_items(rep["new"]):
                print(f"  · {it['title']}")
        elif not rep["baselined"]:
            print("\n本轮无新增免费模型。")
        if args.dry_run:
            print("（dry-run：未写快照）")
    finally:
        conn.close()
