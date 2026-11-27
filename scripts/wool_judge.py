#!/usr/bin/env python3
"""
wool_judge.py — LLM 四要素判定器（ADR 0010，2026-09-30 换尺）

分层判定向的 L1 核心：L0 词表粗筛（digest/guards，只求高召回）放行的福利条目，
在本模块做语义判定——是否羊毛（存在可领取动作）、是否合规（灰产/游戏/课程/
非AI/先花钱/常青硬拒），并产出四要素 {what 领什么, how 怎么领, amount 领多少,
deadline 何时截止}。判定落 t_wool_judge（topic 级单条真相），digest 消费：

- admit=0 → 全榜移除（非羊毛/不合规，不享受附录全量保留——该政策保护「合规」）
- admit=1 → 主榜准入仍须真 howto+深链（2026-09-28 判决①不变），排序按四要素
  完整度 > 截止近 > 核验 > 新鲜（ADR 0010 元组序，✅可达降权）

接口纪律：
- 判定接在 pipeline 6.7 真值核验之后（6.75）——核验差分可能改写 howto/expiry，
  判定要看得见最新值；标题级判定已被实验证伪（时效类误判）。
- 无 key / 调用失败 / JSON 非法 → 该条跳过不写库，不阻断（下轮心跳补判）。
- 无判定条目在 digest 走旧路径（冷启动不空榜）。

用法：
    python scripts/radar.py wool-judge [--limit 200] [--redo] [--dry-run]
    python scripts/radar.py wool-judge --selfcheck   # 充值后秒级确认 key 可用（不写库）
"""
from __future__ import annotations

import ipaddress
import json
import os
import socket
import sqlite3
import time
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor

import llm_providers  # 多提供方注册表（402 故障切换；端点/鉴权/JSON 解析单一真相）

PROFILE_DEFAULT = "default"
# 提供方参数（端点/模型/key 环境变量）集中在 llm_providers.SPECS；此处两个常量
# 是 deepseek 默认值兼测试篡改点（_guarded_endpoint 每次调用现读本模块变量）。
DEEPSEEK_API_URL = llm_providers.SPECS["deepseek"]["url"]
JUDGE_MODEL = llm_providers.SPECS["deepseek"]["model"]
# 2026-10-03 接入推理型模型（internai/deepseek-v4-flash）后：max_tokens 要给
# reasoning_content 留预算（300 会被思考吃光导致 content 为空），超时同步放宽。
JUDGE_MAX_TOKENS = 2000
JUDGE_TIMEOUT = 120
DEFAULT_LIMIT = 200

# 判定四要素键（digest 排序按此计完整度，勿单边增删）
ELEMENT_KEYS = ("what", "how", "amount", "deadline")

# 规则级默认理由（2026-10-06 修复 D）：LLM 返回的 reason 缺失/为空时落库与
# 渲染统一用它——「判定器拒：未给出理由」这种既不诚实也不可行动的空话禁止
# 再出现（真库错例 #2707 曾以无理由拒被埋全量流；历史报告 _before_board_0014
# 里 7+ 条「未给出理由」实锤）。缺理由的语义是「LLM 侧没给（停摆/超时/字段
# 缺失）」，不是「真的没有理由」。
NO_REASON_FALLBACK = "LLM 未返回理由（停摆/超时）"

JUDGE_SYSTEM = """你是「AI 羊毛榜」的主榜准入判定员。用户口径（2026-09-25 定稿）：只有「白给的、新出的、快过期的」可领取 AI/开发者/工具福利才算羊毛。你要判定：是否羊毛（存在可领取动作）、是否合规，并抽取四要素。

admit=true 须同时满足：
1. 属 AI/开发者/工具/算力领域福利（免费额度/Token/算力/会员/工具权益/学生包/限时活动/内测·公测·抢先体验名额）
2. 合规：不灰产、不需先花钱、非常青永久项
3. 信息足以表明存在可领取动作——**内测/公测/抢先体验/白名单/体验官/众测/等候名单的申请、报名、预约、排队、领邀请码都算领取动作**（2026-09-30 用户口径：模型内测申请是核心信息差，不得因「需资格/需申请/能否入选未知」而拒）；空投/赠金/兑换码/学生包/insider 计划同理；但纯模型评测/讨论/发布新闻（无任何申请入口）仍不算

admit=false（硬拒，reason 注明拒因）：
- 灰产/风险：卖号/成品号/共享账号/代充/中转机场/代理IP/刷卡开卡/出入金
- 游戏、课程/教程（限免课程也拒）、街舞等口径外内容
- 非 AI 羊毛（2026-09-30 拍板整体出榜）：视频/音乐会员、外卖/打车/电商券、线下生活羊毛
- 需先花钱：购机补贴/开卡领券/充值激活/付费解锁
- 常青：一直都在的永久免费/每日签到/**新用户首月免费、新用户专享**（除非有明确的限时/限量/渠道活动信号——如「9月」「国庆」「X天」）
- 新闻/降价/排名/观点/讨论/投票/作品展示/求职/求助咨询
- 聚合站/导航站/榜单站（站点本身无领取动作）
- 信息不足：看不到具体可领取的动作

四要素（admit=true 时尽量抽全，原文没有的填 null，不得编造）：
- what：领什么（≤20字；资格类写「XX内测资格」「XX白名单名额」「XX体验官身份」；发放类写「XX空投额度」「XX赠金」）
- how：怎么领（关键路径 ≤40字；内测类写申请/报名路径）
- amount：量化权益（如「3000万Tokens」「¥300券」，不确定不写）
- deadline：截止日期 YYYY-MM-DD（原文明确给出才填，禁止猜测）

只输出 JSON：
{"admit": true/false, "confidence": 0到1的小数, "reason": "不超过25字", "what": ..., "how": ..., "amount": ..., "deadline": ...}"""


def _guarded_endpoint() -> str:
    """出网端点守卫：协议+域名白名单 + DNS 解析阻断私网/环回/链路本地。

    固定官方判定端点，防配置篡改与 DNS rebinding（ADR 0010 模块纪律，
    写法对齐 Mimosa SSRF 建议：解析后逐 IP 校验边界）。实现已上移
    llm_providers.guarded（自译共用同一守卫，避免两份漂移）。
    """
    return llm_providers.guarded(DEEPSEEK_API_URL,
                                 llm_providers.SPECS["deepseek"]["host"])


def _chat_json(system: str, user: str, max_tokens: int = JUDGE_MAX_TOKENS,
               timeout: int = JUDGE_TIMEOUT, provider: str | None = None) -> dict:
    """调 LLM 取结构化判定（多提供方故障切换，见 llm_providers）。

    provider=None：按 RADAR_LLM_PROVIDERS 顺序逐家尝试，402/429/5xx/超时
    自动切下一家（2026-10-03 DeepSeek 402 停摆事故的直接对策）。
    provider=名字：只打这一家（selfcheck 逐家探测用）。
    max_tokens/timeout 可压缩：selfcheck 用个位数 token + 短超时做最小连通性
    探测；判定主路径默认值不变。
    """
    out, _used = llm_providers.chat_json(system, user, max_tokens=max_tokens,
                                         timeout=timeout, provider=provider)
    return out


def _clean_str(v, cap: int = 200) -> str | None:
    """字符串清洗：非空截断，空/null → None。"""
    if v is None:
        return None
    s = str(v).strip()
    return s[:cap] if s else None


def judge_one(user_text: str) -> dict:
    """判定单条并校验/清洗输出。字段契约见 t_wool_judge 表注释。

    2026-10-06 修复 D：reason 缺失/为空时落规则级默认理由（NO_REASON_FALLBACK）
    ——拒绝路径无理由直接写库，会让全量流渲染出「判定器拒：未给出理由」这种
    空话（#2707 错例）。默认理由随行落库，历史 NULL 行由 digest 渲染层同源回落。
    """
    out = _chat_json(JUDGE_SYSTEM, user_text)
    admit = out.get("admit")
    if isinstance(admit, str):
        admit = admit.strip().lower() in ("true", "1", "yes")
    try:
        conf = max(0.0, min(1.0, float(out.get("confidence") or 0.0)))
    except (TypeError, ValueError):
        conf = 0.0
    return {
        "admit": 1 if admit else 0,
        "confidence": conf,
        "reason": _clean_str(out.get("reason"), 80) or NO_REASON_FALLBACK,
        "what": _clean_str(out.get("what"), 60),
        "how": _clean_str(out.get("how"), 120),
        "amount": _clean_str(out.get("amount"), 60),
        "deadline": _clean_str(out.get("deadline"), 10),
    }


SELFCHECK_SYSTEM = "API 连通性自检：只用 json 输出 {\"ok\":1}，别无他物。"


def selfcheck() -> int:
    """充值/换 key 后秒级确认判定器可用：逐家最小真实调用（max_tokens 个位数、
    超时 10s）。

    复用 _chat_json 全路径（端点守卫+鉴权+重试+故障切换），只是把
    max_tokens/timeout 压到探测级；**绝不写库**（调用方在 db.init_db 之前短路）。
    返回 0=至少一家可用；1=全不可用，stdout 每家一行可行动中文诊断
    （无 key/402 余额/401·403 鉴权/网络超时/其他原样）。
    """
    if not llm_providers.configured():
        # 按注册表**动态**列出缺哪几家（2026-10-05 修：文案曾硬编码 deepseek + stepfun，
        # internai 入列并排到首位后却不出现在提示里——而 Phase 0 卡住时用户要的正是
        # 「我到底该去哪个平台取哪个变量」这一句）
        print("未配置任何 LLM key（判定器不可用）——按尝试顺序，缺的是：")
        for name in llm_providers.order():
            sp = llm_providers.SPECS[name]
            print(f"  · {name}：设 {sp['key_envs'][0]}（到 {sp['portal']} 取 key）")
        print("（本命令不写库；配好任一家即可重跑）")
        return 1
    rc = 1
    for name in llm_providers.configured():
        try:
            # 512 而非个位数：推理型模型（internai/deepseek-v4-flash）会把小预算
            # 全花在 reasoning_content 上，正文为空——自检预算必须够思考完再输出
            _chat_json(SELFCHECK_SYSTEM, "回复一个字：好", max_tokens=512, timeout=15,
                       provider=name)
            print(f"判定器可用 model={llm_providers.model_of(name)}（provider={name}）")
            rc = 0
        except Exception as e:  # 自检要对一切失败形态给出诊断，不挑异常类型
            print(llm_providers.diagnose(name, f"{type(e).__name__}: {e}"))
    return rc


def _judge_priority(t: dict) -> int:
    """判定优先级键（2026-10-06 P1-3 判定吞吐恢复）：0=优先，1=普通。

    真库口径（本轮诊断）：近 7 天入库 1017 条仅 10% 被判定；internai 通道恢复
    后吞吐仍只有 3-9 条/日（10-05 判 3 vs 当日入库 80）——配额稀缺时**先判谁**
    决定了谁先拿到四要素与准入资格。厂商∩福利词头（标题命中厂商族 ∧ 福利
    信号词，词表唯一真相=entity.WOOL_VENDOR_FAMILY/_SIGNAL_WORDS）是大厂羊毛
    上桌的必要子集（09-30 一次收割 16+ 条真大厂羊毛即此形态），排队插到最前。
    判定器词表异常时降级为普通级（不阻断）。
    """
    title = str(t.get("title") or "")
    try:
        import entity
        fams = entity._vendor_fams(entity.tokenize(title))
        return 0 if (fams and entity._has_signal_word(title)) else 1
    except Exception:
        return 1


def _prioritize(cands: list[dict], limit: int) -> list[dict]:
    """候选判定顺序：厂商∩福利词头先行，同优先级内保持原序（稳定排序），
    再按 limit 截断——配额花在刀刃上。"""
    return sorted(cands, key=_judge_priority)[:limit]


def _candidates(conn: sqlite3.Connection, limit: int, redo: bool) -> list[dict]:
    """判定候选 = 当前榜存活池（digest.ledger_alive_top，同池同闸）中无判定的条目。"""
    import digest  # 榜单池在 digest（同 welfare_enrich 惰性导入惯例）
    alive = digest.ledger_alive_top(conn)
    if redo:
        return alive[:limit]
    judged = {r["topic_id"] for r in conn.execute("SELECT topic_id FROM t_wool_judge")}
    return _prioritize([t for t in alive if t["id"] not in judged], limit)


def judge_pool(conn: sqlite3.Connection, limit: int = DEFAULT_LIMIT,
               redo: bool = False, dry_run: bool = False,
               candidates: list[dict] | None = None) -> dict:
    """对候选池逐条判定落库。返回 stats（同 _log_stats 口径可入 t_audit_log）。

    ADR 0013：candidates 显式传入时用调用方名单（digest 判定前移——
    pipeline 6.75 先于搜索层 harvest， digest 自带的候选推导覆盖不到搜索层
    新条目），仍剔除已判定条目并按 limit 截断。

    失败可见性（2026-10-03 验收 §2.3，doctor 第 13 项同病灶）：单条失败不再
    静默——stats["error"] 记最后一次失败原因摘要（digest 判定前移的 CRIT 行
    直接消费），跑批结束 stdout 打一行「本轮 N 条失败：最后错误=…」，不新建表。
    """
    if candidates is not None:
        judged = set()
        if not redo:
            judged = {r["topic_id"] for r in conn.execute("SELECT topic_id FROM t_wool_judge")}
        cands = _prioritize([t for t in candidates if t["id"] not in judged], limit)
    else:
        cands = _candidates(conn, limit, redo)
    stats = {"candidates": len(cands), "judged": 0, "admit": 0, "reject": 0,
             "failed": 0, "error": None, "dry_run": dry_run, "providers": {}}
    if not cands:
        return stats

    def _work(t: dict) -> tuple[int, dict | None, str | None, str]:
        title = str(t.get("title") or "")
        user = f"标题：{title}\n来源：{t.get('origin_domain') or t.get('source_name') or '未知'}"
        if t.get("summary"):
            user += f"\n补充：{str(t['summary'])[:400]}"
        if t.get("welfare_howto"):
            user += f"\n领取路径：{str(t['welfare_howto'])[:200]}"
        if t.get("welfare_expiry"):
            user += f"\n登记截止：{t['welfare_expiry']}"
        try:
            verdict = judge_one(user)
            lm = llm_providers.last_used()   # 线程本地：谁判的谁记账
            stamp = f"{lm[0]}:{lm[1]}" if lm else JUDGE_MODEL
            return t["id"], verdict, None, stamp
        except Exception as e:
            return t["id"], None, f"{type(e).__name__}: {e}"[:200], JUDGE_MODEL

    with ThreadPoolExecutor(max_workers=4) as ex:
        for tid, verdict, err, stamp in ex.map(_work, cands):
            if verdict is None:
                stats["failed"] += 1
                stats["error"] = err
                continue
            stats["judged"] += 1
            stats["admit" if verdict["admit"] else "reject"] += 1
            stats["providers"][stamp.split(":", 1)[0]] = \
                stats["providers"].get(stamp.split(":", 1)[0], 0) + 1
            if not dry_run:
                conn.execute(
                    """INSERT OR REPLACE INTO t_wool_judge
                       (topic_id, admit, confidence, reason, what, how, amount, deadline, model)
                       VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                    (tid, verdict["admit"], verdict["confidence"], verdict["reason"],
                     verdict["what"], verdict["how"], verdict["amount"],
                     verdict["deadline"], stamp),
                )
    if not dry_run:
        conn.commit()
    if len(stats["providers"]) > 1:   # 单一来源不打扰（stdout 干净是既有契约）
        mix = " → ".join(f"{k}×{v}" for k, v in sorted(stats["providers"].items()))
        print(f"[wool-judge] 本轮判定来源混合：{mix}")
    if stats["failed"]:
        print(f"[wool-judge] 本轮 {stats['failed']} 条失败："
              f"最后错误={stats['error'] or '未知'}")
    return stats


def completeness(verdict: dict | None) -> int:
    """四要素完整度 0-4（digest 排序第一内容键；无判定=0，走旧键序不亏）。"""
    if not verdict:
        return 0
    return sum(1 for k in ELEMENT_KEYS if verdict.get(k))


def main() -> int:
    import argparse
    ap = argparse.ArgumentParser(description="LLM 四要素判定器（ADR 0010）")
    ap.add_argument("--limit", type=int, default=DEFAULT_LIMIT)
    ap.add_argument("--redo", action="store_true", help="重判已判定条目（提示词迭代后用）")
    ap.add_argument("--dry-run", action="store_true", help="只判不写库")
    args = ap.parse_args()
    import db
    db.init_db()
    conn = db.get_connection()
    try:
        stats = judge_pool(conn, limit=args.limit, redo=args.redo, dry_run=args.dry_run)
    finally:
        conn.close()
    print(f"[wool-judge] 候选 {stats['candidates']} · 判定 {stats['judged']}"
          f"（收 {stats['admit']} / 拒 {stats['reject']}）· 失败 {stats['failed']}"
          f"{' · dry-run 未写库' if stats['dry_run'] else ''}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
