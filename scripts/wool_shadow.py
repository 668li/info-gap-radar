#!/usr/bin/env python3
"""
wool_shadow.py — 羊毛影子筛选层（spec 2026-09-26 R07-R09；审查 P0-2/P0-3 修正版）

影子模式：只记录、不投递。对入库条目给出与现行词面闸门独立的可计算排序分，
落库 t_wool_shadow 供 shadow-report 对比。观察期 ≥7 天后由用户拍板是否转正
（spec Q1），在此之前本模块无任何投递路径。

设计：
- 分词 tokenize()：ASCII 词 + CJK bigram（与 digest._title_tokens 同思路，独立实现
  避免循环导入；两实现的等价性由 tests/test_wool_shadow.py 锁定）
- 排序：BM25（k1=1.5 b=0.75 教科书常数），查询=种子词集（复用 guards 词表常量，
  不另造词表；词表契约变更时 fail-fast，不静默退化）
- 三段路由（审查 P0-2 修正：绝对语义，不做分位配额——配额制在零分主导语料上会
  塌缩成"全 pass"，且强制丢弃配额与 README §三"宁多勿漏"矛盾）：
    discard  = score == 0（与种子词零交集，BM25 语义下的"无任何羊毛/AI 词汇"）
    pass     = score > 0 且达到正分子集的 P_PASS 分位阈值
    uncertain= 其余正分（富化/核验预算只打这一段——spec R12 的选取依据）
  语料过小或无正分 → 全 uncertain（安全默认：不静默丢弃，防"英文羊毛静默丢弃
  半年"重演）
- 基线闸门 baseline_gate()：digest._WELFARE_HINT_RE 在 title+summary[:300] 的命中
  （审查 P0-3 修正：这是 digest 判"有无福利证据"的实际谓词；此前误用
  guards._welfare_type_candidate——那是打标签粗判，不是 B 层词面闸门）
- run_shadow 滚动窗口重算（审查 P1-8）：每次跑近 N 天 + 从未影子化的存量条目，
  (profile_id, topic_id, run_date) 唯一索引幂等；分位阈值随当批语料重算，不冻结

纯 stdlib；LLM 不进本模块（spec A-04）。

CLI（经 radar.py）：shadow-run / shadow-report
"""
from __future__ import annotations

import json
import math
import re
from collections import Counter
from datetime import datetime, timedelta, timezone
from pathlib import Path

import guards
from db import PROFILE_DEFAULT

K1, B = 1.5, 0.75
P_PASS = 0.80            # 正分子集内 pass 阈值分位
MIN_CORPUS = 5           # 语料低于此数：全 uncertain（分位数无意义）
BACKLOG_CAP = 800        # 从未影子化的存量条目单批补算上限（防一次跑全库）
CN_TZ = timezone(timedelta(hours=8))

SCRIPT_DIR = Path(__file__).resolve().parent
REPORT_DIR = SCRIPT_DIR.parent / "reports"   # 报告固定落 reports/（写法同 report.py）

_TOKEN_ASCII = re.compile(r"[a-z][a-z0-9]+")
_TOKEN_CJK = re.compile(r"[\u4e00-\u9fff]+")

# 已知样本（spec R-08 召回证据）：前 4 条刻意**不含** _WELFARE_HINT_RE 任何强福利词
# （审查 P0-3：含强福利词的样本 gate 恒命中，结构上产不出"闸门漏、影子收"证据）——
# 它们靠实体词（api/gpu/token/算力/credits 语境）被 BM25 召回。后 2 条是闸门正样本
# 对照；末 2 条噪声对照（其一"抽奖"是现行闸门的已知误报源）。
KNOWN_SAMPLES: list[tuple[str, bool]] = [
    ("Anthropic grants $50 API credits to university labs", True),
    ("Google Cloud provides 2000 GPU-hour quota to student developers", True),
    ("OpenRouter gives new accounts $5 of model API credits", True),
    ("云工开物面向高校开放 1000 卡时算力支持", True),
    ("DeepSeek 新用户 500 万免费 Token（无需绑卡）", True),
    ("JetBrains IDE 100% off promo code for students", True),
    ("如何提高英语口语水平？", False),
    ("某明星演唱会门票抽奖现场", False),
]


def tokenize(text: str | None) -> list[str]:
    """ASCII 词 + CJK bigram（单字段落单字）；BM25 需要词频，返回 list 非集合。"""
    low = (text or "").lower()
    toks = _TOKEN_ASCII.findall(low)
    for seg in _TOKEN_CJK.findall(low):
        if len(seg) >= 2:
            toks.extend(seg[i:i + 2] for i in range(len(seg) - 1))
        else:
            toks.append(seg)
    return toks


def _seed_query_tokens() -> list[str]:
    """种子词集 = guards 既有词表的 tokenize 展开（不另造词表，DRY）。"""
    for attr in ("WELFARE_STRONG", "_AI_ASCII", "_AI_CJK", "WELFARE_RELEVANT"):
        if not hasattr(guards, attr):
            raise RuntimeError(
                f"guards.{attr} 缺失——词表契约被改动，影子层种子词失效"
                "（fail-fast，禁止静默退化成空查询）")
    seeds: list[str] = []
    for w in guards.WELFARE_STRONG + guards._AI_ASCII + guards._AI_CJK + guards.WELFARE_RELEVANT:
        seeds.extend(tokenize(w))
    return sorted(set(seeds))


def bm25_scores(query: list[str], docs: list[list[str]]) -> list[float]:
    """标准 BM25：idf = ln(1 + (N-df+0.5)/(df+0.5))；query 词与 doc 无交集计 0 分。"""
    n = len(docs)
    if n == 0:
        return []
    tf_list = [Counter(d) for d in docs]
    df: Counter = Counter()
    for tf in tf_list:
        df.update(tf.keys())
    avg_len = (sum(len(d) for d in docs) / n) or 1.0
    out = []
    for tf, d in zip(tf_list, docs):
        s = 0.0
        for q in set(query):
            f = tf.get(q)
            if not f:
                continue
            idf = math.log(1 + (n - df[q] + 0.5) / (df[q] + 0.5))
            s += idf * (f * (K1 + 1)) / (f + K1 * (1 - B + B * len(d) / avg_len))
        out.append(s)
    return out


def _pass_threshold(positive_scores: list[float]) -> float:
    """正分子集的 P_PASS 分位阈值（只在正分里取分位，零分不参与——审查 P0-2）。"""
    ranked = sorted(positive_scores)
    return ranked[int(P_PASS * (len(ranked) - 1))]


def assign_bands(scores: list[float]) -> list[str]:
    """三段路由：discard=零分；pass=正分且 ≥ 正分子集阈值；其余 uncertain。

    语料 < MIN_CORPUS 或无正分 → 全 uncertain（不静默丢弃）。
    """
    n = len(scores)
    if n < MIN_CORPUS:
        return ["uncertain"] * n
    positives = [s for s in scores if s > 0]
    if not positives:
        return ["uncertain"] * n
    hi = _pass_threshold(positives)
    return ["pass" if s >= hi else ("uncertain" if s > 0 else "discard") for s in scores]


def baseline_gate(title: str | None, summary: str | None) -> int:
    """现行 B 层词面闸门快照（审查 P0-3 修正口径）：digest._WELFARE_HINT_RE 在
    title+summary[:300] 上的命中——digest 判"有无福利证据"的实际谓词。"""
    from digest import _WELFARE_HINT_RE  # 惰性导入：digest 模块重（正则编译面大）
    text = (title or "") + " " + (summary or "")[:300]
    return int(bool(_WELFARE_HINT_RE.search(text)))


def _shadow_candidates(conn, days: int) -> list:
    """重算对象 = 近 N 天新入库 + 从未影子化的存量（滚动窗口，审查 P1-8）。"""
    since = (datetime.now(timezone.utc) - timedelta(days=days)).strftime("%Y-%m-%dT%H:%M:%S")
    return conn.execute(
        """
        SELECT t.id, t.title, t.summary, t.profile_id
        FROM t_topic t
        WHERE t.deleted = 0
          AND t.status NOT IN ('MERGED', 'DISCARDED', 'EXPIRED')
          AND (t.created_at >= ? OR t.id NOT IN
               (SELECT DISTINCT topic_id FROM t_wool_shadow))
        ORDER BY t.id DESC
        LIMIT ?
        """,
        (since, BACKLOG_CAP),
    ).fetchall()


def run_shadow(conn, days: int = 3) -> dict:
    """对重算对象算 BM25 → 三段路由 → 落库（同日重跑覆盖，幂等）。"""
    rows = _shadow_candidates(conn, days)
    if not rows:
        return {"total": 0, "inserted": 0, "pass": 0, "uncertain": 0, "discard": 0}
    docs = [tokenize((r["title"] or "") + " " + (r["summary"] or "")[:300]) for r in rows]
    scores = bm25_scores(_seed_query_tokens(), docs)
    bands = assign_bands(scores)
    run_date = datetime.now(CN_TZ).strftime("%Y-%m-%d")
    for r, s, b in zip(rows, scores, bands):
        conn.execute(
            """
            INSERT OR REPLACE INTO t_wool_shadow
              (profile_id, topic_id, run_date, shadow_score, band, gate_wool)
            VALUES (?,?,?,?,?,?)
            """,
            (r["profile_id"] or PROFILE_DEFAULT, r["id"], run_date,
             s, b, baseline_gate(r["title"], r["summary"])),
        )
    conn.commit()
    return {"total": len(rows), "inserted": len(rows),
            "pass": bands.count("pass"), "uncertain": bands.count("uncertain"),
            "discard": bands.count("discard")}


def _deny_hit(title: str | None) -> str | None:
    """deny 模拟（B 改道，2026-09-26 第二轮审查）：旁路跑现行 deny 词表，只观测
    不改 band。命中返回首个命中词（OFFTOPIC > NARRATIVE > COURSE 顺序）。"""
    t = (title or "").lower()
    for table in (guards.WELFARE_OFFTOPIC, guards._WELFARE_NARRATIVE_NOISE,
                  guards.COURSE_NOISE):
        for w in table:
            if w in t:
                return w
    return None


def shadow_report(conn, date_str: str | None = None) -> str:
    """生成「现行闸门 vs 影子层」对比报告（spec R-08），返回报告文件路径。

    判据口径（2026-09-26 第二轮审查 C-d）：主统计只认「当日新增」条目
    （date(created_at,'+8h')=run_date）。同日多次 shadow-run（心跳 pipeline 每轮
    必跑）下，当日条目每批必被重算（3 天滚动窗口覆盖）→ 同日 REPLACE → 报告拉到的
    当日段天然等于最后一批判定 = 日终态，日间可比；backlog 存量补算行单列计数，
    不混入判据（批间分位阈值不同，混批不可比——审查 P1-8 同源问题）。
    ②③ 段用落库 gate_wool 快照列，不现场重算（live 正则若变更，历史报告不漂移）。
    ⑤ deny 模拟段：旁路观测「若影子层接 deny，pass 段剔除多少」，观察期口径不动。
    date_str 严格 YYYY-MM-DD；报告固定落 reports/。
    """
    date_str = date_str or datetime.now(CN_TZ).strftime("%Y-%m-%d")
    if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", date_str):
        raise ValueError(f"date_str 必须是 YYYY-MM-DD: {date_str!r}")
    rows = conn.execute(
        """
        SELECT ws.topic_id, ws.shadow_score, ws.band, ws.gate_wool,
               t.title, t.summary,
               date(t.created_at, '+8 hours') AS cn_created
        FROM t_wool_shadow ws
        JOIN t_topic t ON t.id = ws.topic_id
        WHERE ws.run_date = ? AND ws.profile_id = ?
        ORDER BY ws.shadow_score DESC
        """,
        (date_str, PROFILE_DEFAULT),
    ).fetchall()
    criterion = [r for r in rows if r["cn_created"] == date_str]
    n_backlog = len(rows) - len(criterion)
    lines = [
        f"# 影子筛选对比报告 · {date_str}",
        "",
        f"- 判据口径 = 当日新增条目（date(created_at,'+8h')=run_date，同日多批后即日终态，"
        f"日间可比）；基线快照 = digest._WELFARE_HINT_RE 落库列 gate_wool（不现场重算）；"
        f"影子 = BM25 种子词排序三段路由（k1={K1} b={B} P_PASS={P_PASS}）",
        f"- 存量补算 {n_backlog} 条（run_date={date_str} 但 created_at 非当日——一次性"
        f"backlog 清洗，批间阈值不可比，不计入判据）",
        f"- 判据段 {len(criterion)} 条 · 当日全部影子行 {len(rows)} 条",
        "",
    ]
    if criterion:
        n_pass = sum(1 for r in criterion if r["band"] == "pass")
        n_unc = sum(1 for r in criterion if r["band"] == "uncertain")
        n_dis = sum(1 for r in criterion if r["band"] == "discard")
        lines += ["## ① 三段分布（判据口径）", "",
                  f"pass={n_pass} · uncertain={n_unc} · discard={n_dis}", ""]
        # ② 影子新召回：影子为正（pass/uncertain）且现行闸门快照未命中 —— R-08 核心证据
        recalled = [r for r in criterion
                    if r["band"] in ("pass", "uncertain")
                    and (r["gate_wool"] or 0) == 0]
        lines += [f"## ② 影子新召回（现行闸门漏、影子收）共 {len(recalled)} 条", ""]
        for r in recalled[:40]:
            en = " `EN`" if not re.search(r"[\u4e00-\u9fff]", r["title"] or "") else ""
            lines.append(f"- #{r['topic_id']} [{r['band']} {r['shadow_score']:.2f}]{en} {r['title']}")
        lines.append("")
        # ③ 现行命中影子丢弃：词面快照命中但 BM25 零分（闸门误报候选）
        missed = [r for r in criterion if r["band"] == "discard"
                  and (r["gate_wool"] or 0) == 1]
        lines += [f"## ③ 现行命中影子丢弃（词面命中、零种子交集）共 {len(missed)} 条", ""]
        for r in missed[:20]:
            lines.append(f"- #{r['topic_id']} {r['title']}")
        lines.append("")
    else:
        lines += ["（判据段无条目——当日无新增或未跑 shadow-run）", ""]
    # ④ 已知样本召回（R-08 验收：闸门漏、影子收的证据必须可复现）。
    # ADR 0006：优先金标注 gold.jsonl（select→✓ / reject→✗），无金标注回退内置样本。
    import gate_eval  # 惰性导入（会拖入 digest 全量正则；本函数非 pipeline 热路径）
    gold = gate_eval.gold_samples()
    if gold:
        samples = gold
        src_note = f"金标注 gold.jsonl {len(gold)} 条（select→✓ reject→✗）"
    else:
        samples = KNOWN_SAMPLES
        src_note = ("内置 KNOWN_SAMPLES（金标注缺失或为空——"
                    "跑 radar.py gate-eval --export 生成）")
    lines += [f"## ④ 已知样本召回（来源：{src_note}）", "",
              "| 样本 | is_wool | 现行闸门 | 影子分 | 影子带 |", "|---|---|---|---|---|"]
    q = _seed_query_tokens()
    sample_titles = [t for t, _ in samples]
    sample_scores = bm25_scores(q, [tokenize(t) for t in sample_titles])
    sample_bands = assign_bands(sample_scores)
    for (title, is_wool), s, b in zip(samples, sample_scores, sample_bands):
        gate = baseline_gate(title, "")
        lines.append(f"| {title[:44]} | {'✓' if is_wool else '✗'} | "
                     f"{'命中' if gate else '漏'} | {s:.2f} | {b} |")
    lines.append("")
    # ⑤ deny 模拟（B 改道）：旁路观测转正后接 deny 的纯度收益，不动 band 落库值
    pass_rows = [r for r in criterion if r["band"] == "pass"]
    denied = [(r, _deny_hit(r["title"])) for r in pass_rows]
    denied = [(r, w) for r, w in denied if w]
    lines += [f"## ⑤ deny 模拟：若影子层接 OFFTOPIC/NARRATIVE/COURSE deny，"
              f"判据 pass 段 {len(pass_rows)} 条将剔除 {len(denied)} 条", ""]
    for r, w in denied[:20]:
        lines.append(f"- #{r['topic_id']} [deny:{w}] {r['title']}")
    lines.append("")

    REPORT_DIR.mkdir(parents=True, exist_ok=True)
    out_path = REPORT_DIR / f"shadow_{date_str}.md"   # 文件名只由已校验日期构成
    out_path.write_text("\n".join(lines), encoding="utf-8")
    conn.execute(
        "INSERT INTO t_audit_log (profile_id, actor, action, target_type, target_id, detail) "
        "VALUES (?, 'agent', 'shadow_report', 'report', ?, ?)",
        (PROFILE_DEFAULT, str(out_path), json.dumps(
            {"criterion": len(criterion), "backlog": n_backlog,
             "run_date": date_str}, ensure_ascii=False)),
    )
    conn.commit()
    return str(out_path)


if __name__ == "__main__":
    # 自检：样本打分（不触库）
    _q = _seed_query_tokens()
    _docs = [tokenize(t) for t, _ in KNOWN_SAMPLES]
    _scores = bm25_scores(_q, _docs)
    for (title, is_wool), s, b in zip(KNOWN_SAMPLES, _scores, assign_bands(_scores)):
        print(f"gate={baseline_gate(title, '')} score={s:6.2f} band={b:9} wool={is_wool} | {title}")
