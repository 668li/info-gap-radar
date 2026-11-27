#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""搜索层：把 docs/search-layer-runbook.md 的 agent 文字契约变成代码（ADR 0020缺陷一）。

为什么有这个模块
----------------
runbook 把搜索层写成「可审计硬闸门」（SKILL.md:13-14），但它一直只是**agent
手动的文字流程**——Python 管线自己跑不出来。后果是可度量的：

  · ADR 0013（2026-10-01）已记录：09-30 日报端上 19 条里 **18 条来自手动搜索层**，
    信源管道 194 条新入库只贡献 1 条且是误报。
  · 2026-10-08 复现：pipeline 825 条新条目 → 日报端上 1 条；会话里手动搜 30 秒
    → 找到 Anthropic Claude for Startups（官方估值 $7,000），话题库 0 命中。

被动爬虫只能爬「已经在源里的东西」，而本周最大的官方 AI 活动常常只存在于一篇
新闻稿里。搜索层补的就是这块，但它必须真的被调度。

本模块做四件事，全部复用现成资产、不重造轮子：
  1. 读 references/watchlist.json 的 ``search_playbook``（8 类目 30 词，已在册）
  2. 调 Exa Search API 逐词搜（出网守卫照抄 llm_providers.guarded）
  3. 用 **既有的** LLM 判定通道（llm_providers.chat_json，internai 主通道已实测可用）
     按runbook 判据筛「今天仍可领 + 明确领取路径 + 真金白银」
  4. 交给 **既有的** ``prospect.harvest`` 资产化入库 + ``prospect.record_query`` 留痕

设计约束（都是踩过的坑换来的，别改）：
  · **playbook 词不做词级去重**。prospect.record_query 的去重是为「探索性新词」
    设计的（搜过一次永久跳过）；但 playbook 是固定 recurring 词表——「AI 工具
    限免 今天」昨天的结果不等于今天的，永久去重会让搜索层变成一次性（第一天
    跑完、之后永远「已搜过」），恰好复现它要修的病。预算控制交给日界守卫，
    record_query 只作留痕。
  · **LLM 判读失败 → 一条都不 harvest**。宁缺毋滥：未判读的结果一旦入库就是污染，
    topic 池只能加不能减（ADR 0019「去重层掩盖 adapter 缺陷等于藏问题」的同款教训）。
  · **失败不阻断**：对齐 6.75/6 判定器的降级风格，抛异常由调用方兜。
  · **无key 不静默**：EXA_API_KEY 缺失时明确报「未配置凭证」，绝不假装跑过。
  · **每日一次**：日界守卫照抄 tune-intervals（radar.py:1522）已验证的模式。

用法::

    python scripts/search_layer.py                # 每日全量（30 词）
    python scripts/search_layer.py --dry-run      # 只列计划，不调 API
    python scripts/search_layer.py --limit 5      # 只跑前 5 个词（排障）
    python scripts/search_layer.py --force        # 忽略日界守卫
"""
from __future__ import annotations

import argparse
import json
import os
import sqlite3
import sys
import time
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

import db  # noqa: E402
import llm_providers  # noqa: E402
import prospect  # noqa: E402


def _retry_locked(fn, *, attempts: int = 6, base_delay: float = 15.0):
    """写库锁重试：InfoGapRadarWatch 计划任务每 2 分钟写一次库，搜索层全量
    跑 5-10 分钟必然跨越多个 watch 窗口——2026-10-10 实测在 record_query 上
    撞 `database is locked` 整轮报废。busy_timeout(60s) 挡不住 WAL 的快照
    升级冲突（瞬时 BUSY 不走 busy handler），只能靠应用层退避重试。"""
    for i in range(attempts):
        try:
            return fn()
        except sqlite3.OperationalError as e:
            if "locked" not in str(e).lower() or i == attempts - 1:
                raise
            delay = base_delay * (i + 1)
            print(f"[search_layer]   写库撞锁，{delay:.0f}s 后重试（{i + 1}/{attempts}）")
            time.sleep(delay)

# ---------------- 配置 ----------------

WATCHLIST = Path(__file__).resolve().parent.parent / "references" / "watchlist.json"

EXA_BASE = "https://api.exa.ai/search"
EXA_HOST = "api.exa.ai"
#: 出网守卫白名单（对齐 llm_providers.ALLOWED_HOSTS 的做法：不走它的白名单，
#: 因为那是「LLM 端点」白名单，搜索端点是另一个 host）。
ALLOWED_HOSTS = {EXA_HOST}

NUM_RESULTS = 6          # 每词取几条候选
TIMEOUT = 30             # 单次搜索超时（秒）
MAX_VARIANTS = 2         # 每词最多 2 次搜索变体（runbook 明文）
DAILY_KEY = "search_layer_last_run_date"
FINDINGS_PATH = Path(__file__).resolve().parent.parent / "reports" / "_today_search_layer.json"

#: 判读预算对齐 wool_judge（internai 是推理模型，reasoning_content 会吃掉
#: max_tokens：2026-10-03 起 wool_judge 用 2000+120s；本层输入更重——6 条
#: 搜索结果——2026-10-10 实测 1500/90s 下真实长摘要把 3× 重试都耗穿，批量
#: 判读失败。3000（重试 9000）/120s 是实测能过的组合）。
JUDGE_MAX_TOKENS = 3000
JUDGE_TIMEOUT = 120
#: 每次判读最多送几条命中：输入越长推理越长，6 条真实长摘要会引爆 token 预算。
HITS_PER_JUDGE = 4
#: 并发数。Exa/LLM 都是 I/O 等待，线程并行把 25 词从 ~8 分钟压到 ~2-3 分钟；
#: 不敢开更大——2026-10-05 金标校准 internai 并发下曾 101/151 批量失败。
MAX_WORKERS = 3

#: 判读提示词。判据逐条抄自 docs/search-layer-runbook.md C 段，
#: 不新增也不放宽——放宽判据就是重新制造「垃圾上桌」的历史问题。
JUDGE_SYSTEM = """你是「AI 羊毛」判读员。产品唯一使命：只收「今天仍可领、用户能白嫖到真金白银」的 AI 福利。

【必须全部满足才收】
1. 今天仍然可领取（未过期、未领完、未下架）
2. 有明确的领取路径（网址/入口/命令，能直接照着做）
3. 是真金白银的额度/算力/额度券/免费订阅，不是泛泛的资讯

【硬拒（任一命中即拒）】
- 要先花钱、要绑卡且到期自动续费
- 常青免费层（一直都在的免费档、新用户永久额度）
- 工具/课程/游戏/周边
- 纯新闻、纯模型发布、纯教程
- 已过期
- 旧闻重发（内容农场把往年活动翻新——核对原始出处年份）

【硬拒特别提醒】
- 绑卡自动续费的"免费 N 个月"一律拒：到期自动扣费不是羊毛。
- "需公司实体/需团队/需融资"的项目可以收，但要标注资格门槛。

只输出 JSON，不要任何解释文字。"""


# ---------------- 出网守卫 ----------------

def _guard(url: str) -> str:
    """搜索端点守卫：https + 域名白名单。DNS 公网校验复用 llm_providers.guarded
    的实现路径（它做 ipaddress 私网判定），这里只做它不适用的 host 集合。"""
    u = urllib.parse.urlparse(url)
    if u.scheme != "https":
        raise ValueError(f"搜索端点必须 https: {url!r}")
    if (u.hostname or "").lower() not in ALLOWED_HOSTS:
        raise ValueError(f"搜索端点不在白名单: {url!r}")
    return url


# ---------------- Exa 搜索 ----------------

def exa_key() -> str | None:
    return (os.environ.get("EXA_API_KEY") or "").strip() or None


def _opener() -> urllib.request.OpenerDirector:
    """api.exa.ai 从国内直连不稳定（2026-10-10 实测并发下全线 WinError 10060），
    一律走 RADAR_PROXY（与 fetcher 同一纪律：被墙源唯一通道）；未设代理则直连。"""
    proxy = (os.environ.get("RADAR_PROXY") or "").strip()
    if proxy:
        return urllib.request.build_opener(
            urllib.request.ProxyHandler({"http": proxy, "https": proxy}))
    return urllib.request.build_opener()


def exa_search(query: str, key: str, num_results: int = NUM_RESULTS,
               retries: int = 1) -> list[dict]:
    """调 Exa Search API，返回 [{title, url, published, highlights}]。

    失败抛异常——由上层决定跳过还是整体中止，绝不静默返回空列表冒充「搜过了没有结果」。
    瞬时网络抖动重试 1 次（10060 这类连接超时常为单次抖动）。
    """
    payload = {
        "query": query,
        "numResults": num_results,
        "type": "auto",
        "contents": {"highlights": True},
    }
    last_err: Exception | None = None
    for attempt in range(retries + 1):
        try:
            req = urllib.request.Request(
                _guard(EXA_BASE), data=json.dumps(payload).encode(),
                headers={"x-api-key": key, "Content-Type": "application/json"},
                method="POST",
            )
            with _opener().open(req, timeout=TIMEOUT) as r:
                data = json.loads(r.read())
            out = []
            for item in data.get("results") or []:
                url = (item.get("url") or "").strip()
                if not url:
                    continue
                hl = item.get("highlights") or []
                out.append({
                    "title": (item.get("title") or "").strip(),
                    "url": url,
                    "published": item.get("publishedDate") or "",
                    "summary": " ".join(hl)[:600],
                })
            return out
        except Exception as e:  # noqa: BLE001
            last_err = e
            if attempt < retries:
                time.sleep(3)
    raise last_err  # type: ignore[misc]


# ---------------- 判读 ----------------

def judge(hits: list[dict], term: str) -> list[dict]:
    """用既有 LLM 通道判读一批搜索结果，返回通过的 findings。

    判读失败 → 抛异常。**上层必须据此放弃该词的发现**（宁缺毋滥）。
    输入裁剪到 HITS_PER_JUDGE 条、摘要 160 字——推理模型的思考量随输入增长，
    2026-10-10 实测 6 条 × 300 字摘要把 4500 token 预算都耗穿。
    """
    hits = hits[:HITS_PER_JUDGE]
    if not hits:
        return []
    lines = []
    for i, h in enumerate(hits, 1):
        pub = f" 发布:{h['published'][:10]}" if h.get("published") else ""
        lines.append(
            f"[{i}] 标题: {h['title'][:80]}\n"
            f"    链接: {h['url']}{pub}\n"
            f"    摘要: {h['summary'][:160]}"
        )
    user = (
        f"搜索词: {term}\n\n以下是 {len(hits)} 条搜索结果。逐条判读，"
        f"只保留真正可领的 AI 羊毛。\n\n" + "\n".join(lines) +
        f"""

输出格式（严格 JSON，不要围栏，不要解释）：
{{"keep": [{{"i": 1, "title": "一句话中文概括（≤50字，含额度与截止）",
   "summary": "领取路径；价值；门槛（≤60字）"}}]}}
没有合格的就输出 {{"keep": []}}。"""
    )
    obj, _ = llm_providers.chat_json(
        system=JUDGE_SYSTEM, user=user,
        max_tokens=JUDGE_MAX_TOKENS, timeout=JUDGE_TIMEOUT,
    )
    keep = obj.get("keep") or []
    findings = []
    for k in keep:
        try:
            idx = int(k.get("i", 0))
            if not (1 <= idx <= len(hits)):
                continue
            src = hits[idx - 1]
            title = (k.get("title") or "").strip()
            if not title:
                continue
            findings.append({
                # 出处闸：沿用搜索结果里的原始 URL，不信 LLM 可能改写的链接
                "title": title,
                "url": src["url"],
                "summary": (k.get("summary") or "").strip(),
            })
        except (TypeError, ValueError):
            continue
    return findings


# ---------------- playbook ----------------

def load_playbook() -> list[tuple[str, str]]:
    """读 search_playbook → [(类目, 词)]。缺失返回空列表（不抛，doctor 会报）。"""
    try:
        data = json.loads(WATCHLIST.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return []
    pb = data.get("search_playbook") or {}
    out = []
    for cat, terms in pb.items():
        if cat.startswith("_"):
            continue
        for t in (terms or []):
            t = (t or "").strip()
            if t:
                out.append((cat, t))
    return out


# ---------------- 日界守卫 ----------------

def already_ran_today(conn) -> bool:
    row = conn.execute(
        "SELECT config_value FROM t_runtime_config "
        "WHERE profile_id=? AND config_key=?",
        (db.PROFILE_DEFAULT, DAILY_KEY),
    ).fetchone()
    if not row:
        return False
    try:
        return str(row[0]).strip() == datetime.now(timezone.utc).strftime("%Y-%m-%d")
    except (TypeError, AttributeError):
        return False


def mark_ran(conn) -> None:
    conn.execute(
        """
        INSERT INTO t_runtime_config (profile_id, config_key, config_value)
        VALUES (?,?,?)
        ON CONFLICT(profile_id, config_key)
        DO UPDATE SET config_value=excluded.config_value,
                      updated_at=strftime('%Y-%m-%dT%H:%M:%fZ','now')
        """,
        (db.PROFILE_DEFAULT, DAILY_KEY, datetime.now(timezone.utc).strftime("%Y-%m-%d")),
    )
    conn.commit()


# ---------------- 主流程 ----------------

def run(limit: int = 0, force: bool = False, dry_run: bool = False) -> dict:
    stat = {"terms": 0, "hits": 0, "kept": 0, "ingested": 0, "api_err": 0,
            "judge_err": 0}
    playbook = load_playbook()
    if not playbook:
        print("[search_layer] 读不到 search_playbook——references/watchlist.json 异常")
        return stat
    if limit:
        playbook = playbook[:limit]

    key = exa_key()
    if not key and not dry_run:
        print("[search_layer] EXA_API_KEY 未配置——搜索层本轮不执行（doctor 会显示该状态，"
              "不会假装跑过）")
        return stat

    if dry_run:
        print(f"[search_layer] 计划搜索 {len(playbook)} 个词（dry-run，不调 API）：")
        for cat, t in playbook:
            print(f"[search_layer]   [{cat}] {t}")
        return stat

    conn = db.get_connection()
    try:
        if not force and already_ran_today(conn):
            print("[search_layer] 今日已执行过（每日一次守卫），加 --force 可重跑")
            return stat

        t0 = time.time()

        def one(cat: str, term: str) -> dict:
            """单词的完整网络阶段：搜索 + 判读。**不碰 DB**——sqlite 连接
            不能跨线程，全部写库由主线程串行做。"""
            hits: list[dict] = []
            api_err = 0
            # 每词最多 2 次变体（runbook 明文：每词最多 2 次搜索变体）
            for q in (term, f"{term} 2026 优惠 领取"):
                try:
                    hits = exa_search(q, key)
                    if hits:
                        break
                except Exception as e:  # noqa: BLE001
                    api_err += 1
                    print(f"[search_layer]   搜索失败 [{term}] {type(e).__name__}: {e}")
                    break
            if not hits:
                return {"term": term, "hits": 0, "api_err": api_err,
                        "judge_err": 0, "kept": []}
            try:
                kept = judge(hits, term)
            except Exception as e:  # noqa: BLE001
                print(f"[search_layer]   判读失败 [{term}] {type(e).__name__}: {e}")
                return {"term": term, "hits": len(hits), "api_err": 0,
                        "judge_err": 1, "kept": []}
            return {"term": term, "hits": len(hits), "api_err": 0,
                    "judge_err": 0, "kept": kept}

        findings: list[dict] = []
        from concurrent.futures import ThreadPoolExecutor, as_completed
        with ThreadPoolExecutor(max_workers=MAX_WORKERS) as ex:
            futs = {ex.submit(one, cat, term): term for cat, term in playbook}
            for fut in as_completed(futs):
                r = fut.result()
                stat["terms"] += 1
                stat["hits"] += r["hits"]
                stat["api_err"] += r["api_err"]
                stat["judge_err"] += r["judge_err"]
                stat["kept"] += len(r["kept"])
                if r["kept"]:
                    findings.extend(r["kept"])
                # DB 写永远在主线程（sqlite 连接不跨线程）+ 带锁重试
                _retry_locked(lambda t=r["term"]: prospect.record_query(conn, t))

        # 宁缺毋滥：判读整体不可信时，本轮发现一条都不入库
        if stat["judge_err"] and not findings:
            print("[search_layer] 判读通道不可用且无发现——本轮不 harvest（宁缺毋滥）")
            _retry_locked(lambda: mark_ran(conn))
            return stat

        # 先落盘留痕，再入库：即使入库失败也能复盘搜到了什么
        FINDINGS_PATH.parent.mkdir(parents=True, exist_ok=True)
        FINDINGS_PATH.write_text(
            json.dumps(findings, ensure_ascii=False, indent=1), encoding="utf-8")

        if findings:
            res = _retry_locked(lambda: prospect.harvest(conn, findings))
            stat["ingested"] = res.get("ingested", 0)
            print(f"[search_layer] 回填: 发现 {len(findings)} → 入库 {stat['ingested']} "
                  f"(剧本 {res.get('scenario_tagged', 0)} / 新候选域 {res.get('candidates', 0)})")
            for f in findings[:5]:
                print(f"[search_layer]   · {f['title'][:64]}")
        else:
            print("[search_layer] 本轮无合格发现")

        _retry_locked(lambda: mark_ran(conn))
        elapsed = time.time() - t0
        print(f"[search_layer] 词 {stat['terms']} · 命中 {stat['hits']} · "
              f"留 {stat['kept']} · 入库 {stat['ingested']} · "
              f"API错 {stat['api_err']} · 判读错 {stat['judge_err']} · "
              f"耗时 {elapsed:.0f}s（{MAX_WORKERS} 并发）")
        return stat
    finally:
        conn.close()


def main() -> int:
    ap = argparse.ArgumentParser(description="搜索层（ADR 0020）：playbook 逐词搜 + LLM 判读 + 资产化")
    ap.add_argument("--limit", type=int, default=0, help="只跑前 N 个词（排障）")
    ap.add_argument("--force", action="store_true", help="忽略每日一次守卫")
    ap.add_argument("--dry-run", action="store_true", help="只列搜索计划，不调 API")
    args = ap.parse_args()
    run(limit=args.limit, force=args.force, dry_run=args.dry_run)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())