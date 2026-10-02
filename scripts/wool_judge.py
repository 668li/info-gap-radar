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

PROFILE_DEFAULT = "default"
DEEPSEEK_API_URL = "https://api.deepseek.com/v1/chat/completions"
JUDGE_MODEL = "deepseek-chat"
JUDGE_TIMEOUT = 60
DEFAULT_LIMIT = 200

# 判定四要素键（digest 排序按此计完整度，勿单边增删）
ELEMENT_KEYS = ("what", "how", "amount", "deadline")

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
    写法对齐 Mimosa SSRF 建议：解析后逐 IP 校验边界）。"""
    _u = urllib.parse.urlparse(DEEPSEEK_API_URL)
    if _u.scheme != "https" or _u.hostname != "api.deepseek.com":
        raise ValueError(f"判定 API 端点被篡改: {DEEPSEEK_API_URL!r}")
    for _family, _stype, _proto, _canonname, sa in socket.getaddrinfo(
            _u.hostname, 443, proto=socket.IPPROTO_TCP):
        ip = ipaddress.ip_address(sa[0])
        if (ip.is_private or ip.is_loopback or ip.is_link_local
                or ip.is_reserved or ip.is_multicast):
            raise ValueError(f"判定 API 解析到非公网地址: {ip}")
    return DEEPSEEK_API_URL


def _chat_json(system: str, user: str) -> dict:
    """调 DeepSeek 取结构化判定（temperature=0，json_object，失败重试一次）。"""
    key = os.environ.get("DEEPSEEK_API_KEY")
    if not key:
        raise RuntimeError("DEEPSEEK_API_KEY 未设置")
    payload = json.dumps({
        "model": JUDGE_MODEL, "temperature": 0, "max_tokens": 300,
        "response_format": {"type": "json_object"},
        "messages": [{"role": "system", "content": system},
                     {"role": "user", "content": user}],
    }).encode()
    url = _guarded_endpoint()
    req = urllib.request.Request(
        url, data=payload,
        headers={"Authorization": f"Bearer {key}", "Content-Type": "application/json"},
        method="POST")
    last_err = None
    for _ in range(2):
        try:
            with urllib.request.urlopen(req, timeout=JUDGE_TIMEOUT) as r:
                j = json.loads(r.read())
            out = json.loads(j["choices"][0]["message"]["content"].strip())
            if isinstance(out, dict):
                return out
            last_err = f"返回非对象: {type(out).__name__}"
        except Exception as e:
            last_err = f"{type(e).__name__}: {e}"
            time.sleep(1)
    raise RuntimeError(f"判定调用失败: {last_err}")


def _clean_str(v, cap: int = 200) -> str | None:
    """字符串清洗：非空截断，空/null → None。"""
    if v is None:
        return None
    s = str(v).strip()
    return s[:cap] if s else None


def judge_one(user_text: str) -> dict:
    """判定单条并校验/清洗输出。字段契约见 t_wool_judge 表注释。"""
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
        "reason": _clean_str(out.get("reason"), 80),
        "what": _clean_str(out.get("what"), 60),
        "how": _clean_str(out.get("how"), 120),
        "amount": _clean_str(out.get("amount"), 60),
        "deadline": _clean_str(out.get("deadline"), 10),
    }


def _candidates(conn: sqlite3.Connection, limit: int, redo: bool) -> list[dict]:
    """判定候选 = 当前榜存活池（digest.ledger_alive_top，同池同闸）中无判定的条目。"""
    import digest  # 榜单池在 digest（同 welfare_enrich 惰性导入惯例）
    alive = digest.ledger_alive_top(conn)
    if redo:
        return alive[:limit]
    judged = {r["topic_id"] for r in conn.execute("SELECT topic_id FROM t_wool_judge")}
    return [t for t in alive if t["id"] not in judged][:limit]


def judge_pool(conn: sqlite3.Connection, limit: int = DEFAULT_LIMIT,
               redo: bool = False, dry_run: bool = False,
               candidates: list[dict] | None = None) -> dict:
    """对候选池逐条判定落库。返回 stats（同 _log_stats 口径可入 t_audit_log）。

    ADR 0013：candidates 显式传入时用调用方名单（digest 判定前移——
    pipeline 6.75 先于搜索层 harvest， digest 自带的候选推导覆盖不到搜索层
    新条目），仍剔除已判定条目并按 limit 截断。
    """
    if candidates is not None:
        judged = set()
        if not redo:
            judged = {r["topic_id"] for r in conn.execute("SELECT topic_id FROM t_wool_judge")}
        cands = [t for t in candidates if t["id"] not in judged][:limit]
    else:
        cands = _candidates(conn, limit, redo)
    stats = {"candidates": len(cands), "judged": 0, "admit": 0, "reject": 0,
             "failed": 0, "dry_run": dry_run}
    if not cands:
        return stats

    def _work(t: dict) -> tuple[int, dict | None]:
        title = str(t.get("title") or "")
        user = f"标题：{title}\n来源：{t.get('origin_domain') or t.get('source_name') or '未知'}"
        if t.get("summary"):
            user += f"\n补充：{str(t['summary'])[:400]}"
        if t.get("welfare_howto"):
            user += f"\n领取路径：{str(t['welfare_howto'])[:200]}"
        if t.get("welfare_expiry"):
            user += f"\n登记截止：{t['welfare_expiry']}"
        try:
            return t["id"], judge_one(user)
        except Exception:
            return t["id"], None

    with ThreadPoolExecutor(max_workers=4) as ex:
        for tid, verdict in ex.map(_work, cands):
            if verdict is None:
                stats["failed"] += 1
                continue
            stats["judged"] += 1
            stats["admit" if verdict["admit"] else "reject"] += 1
            if not dry_run:
                conn.execute(
                    """INSERT OR REPLACE INTO t_wool_judge
                       (topic_id, admit, confidence, reason, what, how, amount, deadline, model)
                       VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                    (tid, verdict["admit"], verdict["confidence"], verdict["reason"],
                     verdict["what"], verdict["how"], verdict["amount"],
                     verdict["deadline"], JUDGE_MODEL),
                )
    if not dry_run:
        conn.commit()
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
