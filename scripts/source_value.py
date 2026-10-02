#!/usr/bin/env python3
"""
source_value.py — 单源价值度量（2026-09-30 ADR 0012 阶段 3）

为什么需要这个模块：2026-09-30 之前的信源决策只有两个依据，都是坏的。
  - 条目数：把「量大但复读」的源排在前面。实测 TG·linux.do镜像 30 天 953 条
    但独占话题率只有 0.29；V2EX 最新话题 686 条而独占率 0.72。排序完全反了。
  - quality_tier：92 个源同为 A 档，头部毫无区分度，等于没有信号。

第一性原理：一个信源的价值不是它发了多少条，而是**删掉它之后我们会少多少条
别人没发过的信息**。这就是「独占话题率」（marginal contribution）——
ICWSM 2009 的 Sidelines 论文把这件事形式化为 inclusion 维度，并证明「取最热门
的条目」比「取最大边际多样性贡献」的多样性更低。

本模块给三个可落地的量（全部只读，不写库）：

  ① 独占率 novelty —— 真·增量价值。依赖 t_topic_source_rel（见下方前置条件）。
  ② 收缩精度 prec_hat —— 这个源交出去的东西有多少真是羊毛。用经验贝叶斯收缩，
     避免「k=0/n=33 就该杀」这种小样本误判。
  ③ Wilson 95% 区间 —— 区分「看起来是 0 精度」和「统计上低于 5%」。这一个
     显示规则就能阻止下一次误杀。

⚠️ 关键统计事实（决定了为什么不能只看点估计）：
   金标集 149 条里 6 条正例，正例率 4.03%。要判死一个源（95% 置信上界 < 5%）
   需要约 100 个标注，而当前 38 个源里没有一个到 100。所以**基于人标的单源判死
   在统计上做不出来**——能做的只有降频，不是暂停。这就是 rent_policy 降级为
   advisory（阶段 1.3）的统计依据。

前置条件（ADR 0012 阶段 2.4 已解除）：过去 run_link 循环里无条件
`processed=1`，条目只有一轮机会，73.7% 的 raw_item 永久搁浅，独占率因此系统性
偏高——别的源还没轮到匹配，一个话题就被算成「独占」。阶段 2.4 解除了陷阱并
回填了 16,426 条存量。

零依赖 stdlib。
"""
from __future__ import annotations

import json
import math
import os
from datetime import datetime, timedelta, timezone

from db import PROFILE_DEFAULT

# ============ 参数（改这里 + 配套测试，禁止散落硬编码） ============
NOVELTY_WINDOW_DAYS = 30      # 独占率统计窗口（天）
EVIDENCE_GATE = 10            # 参与话题数低于此值标「证据不足」，不许冲榜
N30_MIN = 1                   # 近 30 天条目数下限：0 条的源不参与排名
WILSON_Z = 1.96                # 95% 置信
# 经验贝叶斯先验：由 2026-09-30 金标全集拟合（6 正例 / 149 条），
# 而非 Jeffreys Beta(0.5,0.5)——后者等于假装每源 50% 命中，与 4% 基率矛盾。
GOLD_BASE_RATE = 0.0403
PRIOR_STRENGTH = 6.0          # 先验等效样本量（≈ 正例数 6 条的保守取整）


# ============ 统计原语 ============

def wilson_interval(k: int, n: int, z: float = WILSON_Z) -> tuple[float, float] | None:
    """Wilson score 区间（闭式，仅需 math.sqrt，stdlib 无 Beta 分位数）。

    为什么用 Wilson 而不是 Jeffreys-Beta：Jeffreys 的区间要算正则化不完全
    Beta 函数，stdlib 不提供，得手写连分式（~60 行 + 调参）。Wilson 对稀疏
    小样本是标准替代，且在 n 小时表现更好（不会像 Wald 区间那样给出 [0,0]）。
    n=0 返回 None（无样本，不该显示区间，更不该显示 0）。
    """
    if n <= 0:
        return None
    p = k / n
    denom = 1.0 + z * z / n
    center = (p + z * z / (2 * n)) / denom
    margin = (z / denom) * math.sqrt(p * (1 - p) / n + z * z / (4 * n * n))
    return (max(0.0, center - margin), min(1.0, center + margin))


def shrunk_precision(k: int, n: int, base_rate: float = GOLD_BASE_RATE,
                     strength: float = PRIOR_STRENGTH) -> float:
    """经验贝叶斯收缩后的精度点估计 = (α+k) / (α+β+n)，α=β=strength×rate。

    标签不足时自动退回全局基率 0.0403——这正是正确行为：38 个源里最大样本量
    33 条且几乎全是 k=0，裸比例会给出「0% 精度」这种过度自信的结论。
    """
    a = strength * base_rate
    b = strength * (1.0 - base_rate)
    return (a + k) / (a + b + n)


def novelty_rate(n_solo: int, n_touch: int) -> float | None:
    """Laplace 收缩的独占率 = (n_solo+0.5) / (n_touch+1.0)；无样本返回 None。

    为什么必须收缩：实测 883（V2EX·deals）只有 10 条却独占 9 条，裸比例 0.9，
    在裸比例排序下它排全库第一——但 n_touch=10 的抽样噪声完全可以造出这个数。
    收缩把「小样本极值」拉回中间，同时不改变大样本的行为（n 大时 +0.5/+1 可忽略）。
    """
    if n_touch <= 0:
        return None
    return (n_solo + 0.5) / (n_touch + 1.0)


# ============ 数据聚合 ============

def source_metrics(conn, window_days: int = NOVELTY_WINDOW_DAYS,
                   min_stories: int = EVIDENCE_GATE) -> list[dict]:
    """按源聚合增量价值指标（只读）。返回按独占率降序的列表。

    每项：{id, name, source_type, status, interval, n30, n_touch, n_solo,
           novelty, n_corroborated, evidence_ok}

    n_corroborated = 参与「≥3 个独立源互证」的话题数。与 n_solo 分开统计是
    必需的：一个话题 17 个源 76 条是互证，一个话题 3 个源 147 条是复读。只看
    条目数分不出这两者，这是实测踩到的具体坑（GLM Coding Plan 76/17 对
    chatgpt 500刀 147/3）。
    """
    since = (datetime.now(timezone.utc) - timedelta(days=window_days)
             ).strftime("%Y-%m-%dT%H:%M:%S")

    # 一个话题被几个不同源提到（与 rel 同一时间窗——避免同一张表里混两个口径：
    # 「窗内独占」与「历史上有别的源发过」不是一回事，混用会让独占率不可解释）
    per_topic = """
        SELECT r.topic_id AS topic_id, COUNT(DISTINCT r.source_id) AS ns
        FROM t_topic_source_rel r
        JOIN t_raw_item i ON i.id = r.raw_item_id
        WHERE i.fetched_at >= ?
        GROUP BY r.topic_id
    """
    rows = conn.execute(
        f"""
        WITH rel AS (
            SELECT r.topic_id AS topic_id, r.source_id AS source_id
            FROM t_topic_source_rel r
            JOIN t_raw_item i ON i.id = r.raw_item_id
            WHERE i.fetched_at >= ?
        ),
        tn AS ({per_topic})
        SELECT s.id AS id, s.name AS name, s.source_type AS source_type,
               s.status AS status, s.crawl_interval_minutes AS interval,
               COUNT(DISTINCT rel.topic_id) AS n_touch,
               COUNT(DISTINCT CASE WHEN tn.ns = 1 THEN rel.topic_id END) AS n_solo,
               COUNT(DISTINCT CASE WHEN tn.ns >= 3 THEN rel.topic_id END) AS n_corroborated
        FROM t_source s
        JOIN rel ON rel.source_id = s.id
        LEFT JOIN tn ON tn.topic_id = rel.topic_id
        WHERE s.deleted = 0
        GROUP BY s.id
        """,
        (since, since),  # rel 与 tn 各自绑定同一个窗口参数
    ).fetchall()

    n30 = {r["source_id"]: r["n"] for r in conn.execute(
        "SELECT source_id, COUNT(*) AS n FROM t_raw_item "
        "WHERE fetched_at >= ? GROUP BY source_id", (since,))}

    out: list[dict] = []
    for r in rows:
        touch = int(r["n_touch"] or 0)
        solo = int(r["n_solo"] or 0)
        out.append({
            "id": r["id"],
            "name": r["name"],
            "source_type": r["source_type"],
            "status": r["status"],
            "interval": r["interval"],
            "n30": int(n30.get(r["id"], 0)),
            "n_touch": touch,
            "n_solo": solo,
            "novelty": novelty_rate(solo, touch),
            "n_corroborated": int(r["n_corroborated"] or 0),
            "evidence_ok": touch >= min_stories,
        })
    out.sort(key=lambda x: (-rank_key(x), -x["n_touch"]))
    return out


def rank_key(m: dict) -> float:
    """排榜键 = 独占率 × 证据权重。

    为什么必须乘证据权重：Laplace 收缩把 1/1 拉回 0.75，看起来只比全库最强的
    Lobsters(0.75) 略低——裸排序会让一批 n_touch=1 的源占满榜单，而 1 个样本
    的独占率纯粹是抽样噪声。乘 min(1, n_touch/EVIDENCE_GATE) 后，n_touch=1 的
    源有效键只有 0.075，被真源（0.75）远远甩开，同时不改变大样本源的相对次序
    （n_touch ≥ 闸值时权重为 1）。
    """
    nov = m["novelty"] or 0.0
    weight = min(1.0, m["n_touch"] / EVIDENCE_GATE) if EVIDENCE_GATE > 0 else 1.0
    return nov * weight


def _gold_path() -> str:
    """金标文件路径（项目既有约定：运行时数据走模块常量，Mimosa 静态审计对齐）。"""
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    return os.path.join(root, "data", "gold.jsonl")


def gold_by_source(conn) -> tuple[dict, dict]:
    """把 data/gold.jsonl 映射到 source_id，返回 ({sid: (k, n)}, 映射留痕)。

    为什么不用 topic 级判定结果直接聚合：t_wool_judge 是 LLM 判定（噪声标注者），
    gold.jsonl 是人工复核（金标）。两者角色不同，不能混。

    两条映射路径，缺一不可：
      ① source_name 精确匹配（唯一命中时）——覆盖大多数金标行。
      ② topic_id → t_topic_source_rel → 所有贡献该话题的源。
        2026-09-30 实测 149 条金标里 38 个 source_name 大半是**搜索通道名**
        （ai_search / v2ex.com / linux.do / aihot.news，合计 23 条落不到源上），
        但其中 34 条带 topic_id，能经证据关联找回源。没有这条路径，这 34 条
        人工标注就白标了。

    **匹配不到或重名都留痕不静默丢弃**——静默丢标签会让源级精度凭空变好看。

    ⚠️ 2026-09-30 已知局限：金标 149 条高度集中在少数源（TG·linux.do镜像 33 条
    且 k=0），所以「源级精度」目前只有两三个源拿得到样本，其余全是先验值。
    这是标注覆盖的缺口，不是本模块的缺陷——显示规则已确保这种情况不会被误读
    成「该源精度就是 4%」（Wilson 区间会给 [0.00,0.79] 这样的宽区间）。
    """
    path = _gold_path()
    stats = {"total": 0, "by_name": 0, "by_topic": 0, "mapped_rows": 0,
             "unmatched_names": {}, "ambiguous_names": {}}
    if not os.path.exists(path):
        return {}, stats
    by_name: dict[str, list[int]] = {}
    for r in conn.execute(
        "SELECT id, name FROM t_source WHERE profile_id=? AND deleted=0",
        (PROFILE_DEFAULT,)
    ):
        by_name.setdefault(r["name"] or "", []).append(r["id"])

    per: dict[int, list[int]] = {}

    def _credit(sid: int, is_select: bool) -> None:
        per.setdefault(sid, []).append(1 if is_select else 0)

    with open(path, encoding="utf-8") as fh:
        for line in fh:
            line = line.strip()
            if not line:
                continue
            try:
                row = json.loads(line)
            except ValueError:
                continue
            stats["total"] += 1
            is_select = row.get("gold") == "select"
            name = row.get("source_name") or ""
            cands = by_name.get(name, [])
            if len(cands) == 1:
                _credit(cands[0], is_select)
                stats["by_name"] += 1
                stats["mapped_rows"] += 1
            elif len(cands) > 1:
                stats["ambiguous_names"][name] = len(cands)
            else:
                stats["unmatched_names"][name] = stats["unmatched_names"].get(name, 0) + 1

            # 路径②：topic_id 兜底（同一行两条路径都命中会重复计入，故只在①未命中时走）
            if not cands and row.get("topic_id"):
                tids = [r["source_id"] for r in conn.execute(
                    "SELECT DISTINCT source_id FROM t_topic_source_rel WHERE topic_id=?",
                    (int(row["topic_id"]),))]
                for sid in tids:
                    _credit(sid, is_select)
                if tids:
                    stats["by_topic"] += 1
                    stats["mapped_rows"] += 1

    return ({sid: (sum(v), len(v)) for sid, v in per.items()}, stats)


def build_report(conn, window_days: int = NOVELTY_WINDOW_DAYS,
                 min_stories: int = EVIDENCE_GATE) -> dict:
    """把独占率与源级精度合成一份报告（只读）。"""
    metrics = source_metrics(conn, window_days, min_stories)
    labels, gold_stats = gold_by_source(conn)
    for m in metrics:
        k, n = labels.get(m["id"], (0, 0))
        m["n_labeled"] = n
        m["prec_hat"] = shrunk_precision(k, n)
        ci = wilson_interval(k, n)
        m["ci95"] = None if ci is None else (round(ci[0], 4), round(ci[1], 4))
    return {"metrics": metrics, "gold": gold_stats,
            "window_days": window_days, "evidence_gate": min_stories}


def render_table(report: dict, limit: int = 30, only_active: bool = False) -> str:
    """把报告渲染成终端表格（无 Web UI——宪法级非目标）。"""
    ms = [m for m in report["metrics"]
          if not only_active or m["status"] == "ACTIVE"]
    g = report["gold"]
    lines = [
        f"独占率窗口 {report['window_days']} 天 · 证据闸 n_touch≥{report['evidence_gate']}"
        f" · 精度先验基率 {GOLD_BASE_RATE:.2%}"
        f" · 金标已映射 {g['mapped_rows']}/{g['total']} 条"
        f"（按源名 {g['by_name']} / 按话题关联 {g['by_topic']}）",
        "注：精度=经验贝叶斯收缩后点估计；区间=未收缩的 Wilson 原始区间。"
        "样本少时点估计被拉向基率，可能落在区间之外——这不是矛盾，"
        "而正是「小样本不该下硬结论」的体现。",
        "",
        f"{'id':>4} {'状态':7} {'类型':17} {'n30':>5} {'n_touch':>7} {'n_solo':>6} "
        f"{'独占率':>7} {'互证':>5} {'精度':>6} {'95%区间':>14} {'n标':>4}  名称",
    ]
    for m in ms[:limit]:
        nov = f"{m['novelty']:.2f}" if m["novelty"] is not None else "-"
        ci = f"[{m['ci95'][0]:.2f},{m['ci95'][1]:.2f}]" if m["ci95"] else "     无标注"
        # 两类「不足」含义不同，分开标：⚠=样本量不足以评独占率；无标注=没有人工金标
        flag = "" if m["evidence_ok"] else " ⚠样本不足"
        if not m["n_labeled"]:
            flag += "（精度=基率）"
        lines.append(
            f"{m['id']:>4} {m['status']:7} {str(m['source_type'])[:17]:17} "
            f"{m['n30']:>5} {m['n_touch']:>7} {m['n_solo']:>6} {nov:>7} "
            f"{m['n_corroborated']:>5} {m['prec_hat']:>6.3f} {ci:>14} "
            f"{m['n_labeled']:>4}  {m['name'][:28]}{flag}"
        )
    if not ms:
        lines.append("（无源满足条件）")
    return "\n".join(lines)


if __name__ == "__main__":
    import argparse

    import db

    db.force_utf8_stdio()
    ap = argparse.ArgumentParser(description="单源价值度量（ADR 0012 阶段 3）")
    ap.add_argument("--limit", type=int, default=30)
    ap.add_argument("--window", type=int, default=NOVELTY_WINDOW_DAYS)
    ap.add_argument("--active", action="store_true", help="只看 ACTIVE 源")
    args = ap.parse_args()
    conn = db.get_connection()
    try:
        rep = build_report(conn, window_days=args.window)
        print(render_table(rep, limit=args.limit, only_active=args.active))
        g = rep["gold"]
        if g["unmatched_names"] or g["ambiguous_names"]:
            print("\n金标映射留痕（不静默丢弃）：")
            print("  说明：下列 source_name 未匹配到源名，但其中带 topic_id 的已由"
                  "证据关联路径找回；只有既无源名也无话题关联的才真正丢失。")
            for nm, c in list(g["unmatched_names"].items())[:5]:
                print(f"  源名未匹配 {nm!r}: {c} 条")
            for nm, c in list(g["ambiguous_names"].items())[:5]:
                print(f"  源名重名 {nm!r}: 匹配到 {c} 个 source_id，本条不计入")
    finally:
        conn.close()
