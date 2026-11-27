#!/usr/bin/env python3
"""
gate_eval.py — 金标注校准台（ADR 0007；AIHOT gold 校准方法学对标）

判断器（纯度拒绝闸）的可重放评测：金标注 × 确定性重放 → precision / recall / 错例清单。

  重放目标（ADR 0007 决策①，只含拒绝闸，不含 B 层分层正则）：
    guards._hard_drop + digest._gate_reject + digest._main_news_reject + digest._has_chinese
  这些全是纯函数（词表/正则，无网络无时钟）——给定条目字段判定可完全复现，
  这正是"能重放的判断才能改进"的地基（tests/test_guards.py 即纯函数测试）。

血统规则（ADR 0007 决策③，不变式）：
  - act > feedback：同条目双标时 act（真实动手）胜出；
  - feedback 负反馈只有 骗局/无关/noise 是纯度负标注；过期/已失效 是生命周期判决，
    永不进 gold（防止「羊毛腐烂了」被标成「当初就不该收」）；
  - 仅被核验过的条目不作标注来源（闸门幸存者，进集只会虚高 precision）；
  - label_source 血统：act/feedback=行为真值；ai=agent 弱标注（待用户抽查）；
    manual=用户手标。报告按血统分组，ai 血统数字不得冒充行为真值。

工作流：radar.py gate-eval --export（导出真值+抽难例）→ agent 预标 data/gold_pending.jsonl
  → radar.py gate-eval --import（并入 gold.jsonl）→ radar.py gate-eval（出基线报告）。

路径纪律（Mimosa 静态审计对齐）：本模块全部文件 I/O 走模块常量（GOLD_PATH /
PENDING_PATH / REPORT_DIR），不设路径参数；测试以 monkeypatch 换常量指向临时目录
（同 test_wool_shadow 换 REPORT_DIR 的既有惯例）。零依赖，纯 stdlib。
"""
from __future__ import annotations

import hashlib
import json
import re
from collections import Counter
from datetime import datetime, timedelta, timezone
from pathlib import Path

import guards
import digest
import feedback_engine
import llm_providers
from db import PROFILE_DEFAULT

ROOT = Path(__file__).resolve().parent.parent
DATA_DIR = ROOT / "data"
REPORT_DIR = ROOT / "reports"
GOLD_PATH = DATA_DIR / "gold.jsonl"
PENDING_PATH = DATA_DIR / "gold_pending.jsonl"

GOLD_VALUES = ("select", "reject", "either")
AUTO_SOURCES = ("act", "feedback")
KEEP_SOURCES = ("ai", "manual")     # 再导出时原样保留（人工资产，自动标注不覆盖）
PENDING_CAP = 120                   # 待标难例单批上限（多放难例——AIHOT 校准纪律）
PENDING_SCAN_DAYS = 30
PENDING_RAW_SCAN = 3000             # raw 层单批重放扫描上限（防一次跑全库）
GOLD_MAX_SAMPLES = 40               # 影子层第④段消费 gold 的条数上限
CN_TZ = timezone(timedelta(hours=8))

# gate_version 的哈希范围 = 重放实际消费的全部词表/正则（ADR 0007 决策①）
_GATES_GUARDS = (
    "WELFARE_SOURCES", "WELFARE_CATS", "WELFARE_DEV_WHITELIST", "WELFARE_RELEVANT",
    "WELFARE_STRONG", "_WELFARE_NARRATIVE_NOISE", "COURSE_NOISE", "_AI_ASCII", "_AI_CJK",
    "WELFARE_OFFTOPIC", "_COURSE_DROP_TERMS", "_GAME_ENTERTAIN_TERMS", "_GAME_SECTOR_KEEP",
    "LIFE_NOISE_RE",
)
_GATES_DIGEST = (
    "_RISK_RE", "_WATER_RE", "_INFO_DENSE_RE", "_CJK_RE",
    "_NEWS_RE", "_EXCLUDE_RE", "_GIVEAWAY_SHAPE_RE",
)


def _norm_const(v) -> str:
    if isinstance(v, re.Pattern):
        return v.pattern
    if isinstance(v, (set, frozenset)):
        return repr(sorted(v))
    return repr(v)


def gate_version() -> str:
    """拒绝闸词表内容哈希（前 12 位）。词表一改版本自动变——评测留痕跨版本可比。"""
    parts = [f"guards.{n}={_norm_const(getattr(guards, n))}" for n in _GATES_GUARDS]
    parts += [f"digest.{n}={_norm_const(getattr(digest, n))}" for n in _GATES_DIGEST]
    return hashlib.sha256("\n".join(parts).encode("utf-8")).hexdigest()[:12]


def replay(item: dict) -> tuple[bool, list[str]]:
    """纯函数重放：返回 (闸门放行?, 拒因列表)。拒因收集不短路（错例信息量优先）。"""
    title = str(item.get("title") or "")
    t = {
        "title": title,
        "summary": str(item.get("summary") or ""),
        "title_zh": str(item.get("title_zh") or ""),
        "community_signal": str(item.get("community_signal") or ""),
    }
    reasons: list[str] = []
    if guards._hard_drop(title):
        reasons.append("hard_drop:game/course")
    for tag, fn in (("digest", digest._gate_reject), ("体裁", digest._main_news_reject)):
        r = fn(t)
        if r:
            reasons.append(f"{tag}:{r}")
    if not digest._has_chinese(t):
        reasons.append("未译铁律")
    return (not reasons), reasons


def reason_category(reason: str) -> str:
    """拒因首段类别（"digest:口径剔除（…）" → "digest:口径剔除"）——分组统计键。"""
    return reason.split("（")[0].strip() or "?"


def _norm_title(title: str) -> str:
    return " ".join(str(title or "").split()).lower()


def _today() -> str:
    return datetime.now(CN_TZ).strftime("%Y-%m-%d")


def _parse_jsonl_line(line: str, stats: dict, items: list[dict]) -> None:
    """单行解析进 items（纯字符串/JSON 操作，无 I/O）。坏行计数不炸。"""
    try:
        rec = json.loads(line)
    except json.JSONDecodeError:
        stats["bad_json"] += 1
        return
    if not isinstance(rec, dict) or not str(rec.get("title") or "").strip():
        stats["missing_title"] += 1
        return
    if rec.get("gold") not in GOLD_VALUES and rec.get("gold") != "":
        stats["bad_gold"] += 1
        return
    items.append(rec)


def load_gold() -> tuple[list[dict], dict]:
    """读金标注 GOLD_PATH（模块常量）。坏行跳过计数；gold 可为空串（待标态不在此文件）。"""
    stats = {"lines": 0, "bad_json": 0, "missing_title": 0, "bad_gold": 0, "loaded": 0}
    items: list[dict] = []
    if not GOLD_PATH.exists():
        return items, stats
    for line in GOLD_PATH.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line:
            continue
        stats["lines"] += 1
        _parse_jsonl_line(line, stats, items)
    stats["loaded"] = len(items)
    return items, stats


def load_pending() -> tuple[list[dict], dict]:
    """读待标文件 PENDING_PATH（模块常量），口径同 load_gold（gold 空串=未标）。"""
    stats = {"lines": 0, "bad_json": 0, "missing_title": 0, "bad_gold": 0, "loaded": 0}
    items: list[dict] = []
    if not PENDING_PATH.exists():
        return items, stats
    for line in PENDING_PATH.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line:
            continue
        stats["lines"] += 1
        _parse_jsonl_line(line, stats, items)
    stats["loaded"] = len(items)
    return items, stats


def _write_gold(records: list[dict]) -> None:
    """写金标注（GOLD_PATH 模块常量；测试 monkeypatch 常量换临时文件）。"""
    GOLD_PATH.parent.mkdir(parents=True, exist_ok=True)
    text = "".join(json.dumps(r, ensure_ascii=False) + "\n" for r in records)
    GOLD_PATH.write_text(text, encoding="utf-8")


def _write_pending(records: list[dict]) -> None:
    """写待标文件（PENDING_PATH 模块常量）。"""
    PENDING_PATH.parent.mkdir(parents=True, exist_ok=True)
    text = "".join(json.dumps(r, ensure_ascii=False) + "\n" for r in records)
    PENDING_PATH.write_text(text, encoding="utf-8")


def _title_zh(conn, title: str) -> str:
    row = conn.execute("SELECT dst FROM t_translation WHERE src = ?", (title,)).fetchone()
    return row["dst"] if row else ""


# ============ 行为真值导出 ============
def _behavior_labels(conn) -> dict[int, dict]:
    """act + feedback → topic_id 金标。血统规则见模块 docstring（ADR 0007 决策③）。"""
    labels: dict[int, dict] = {}
    for row in conn.execute(
        """SELECT i.topic_id, i.reason FROM t_interaction i
           JOIN t_topic t ON t.id = i.topic_id
           WHERE i.event_type = 'act' AND t.deleted = 0 AND i.topic_id IS NOT NULL"""
    ):
        labels[row["topic_id"]] = {
            "gold": "select", "label_source": "act",
            "note": f"act: {row['reason'] or ''}".strip(),
        }
    # 纯度负标 = NEGATIVE − 生命周期（过期/已失效是「羊毛腐烂了」，不是「当初就不该收」）
    neg_purity = feedback_engine.NEGATIVE - {"过期", "已失效"}
    last_fb: dict[int, str] = {}
    for row in conn.execute(
        """SELECT f.topic_id, f.feedback, f.reason FROM t_feedback f
           JOIN t_topic t ON t.id = f.topic_id
           WHERE t.deleted = 0 AND f.topic_id IS NOT NULL ORDER BY f.rowid"""
    ):
        # ADR 0010 L3 反馈闭环消毒（2026-09-30）：机器核验行（apply_verification
        # 写入、reason 带 verify: 前缀）是机器自评不是行为真值——「可领→有用」
        # 会把页面可达伪装成用户认可，污染 gold=select 侧（0930 实验：t1373/
        # t425/t168/t204 等污染源全部来自 auto-verify）。历史行保留不删（冻结
        # 删除政策），只在此消费端排除；人工真值通道 = act 回执 + feedback CLI。
        if (row["reason"] or "").startswith("verify:"):
            continue
        last_fb[row["topic_id"]] = row["feedback"]   # 同条目多反馈取最新（rowid 递增）
    for tid, fb in last_fb.items():
        if tid in labels:
            continue
        if fb in feedback_engine.POSITIVE:
            labels[tid] = {"gold": "select", "label_source": "feedback", "note": f"feedback:{fb}"}
        elif fb in neg_purity:
            labels[tid] = {"gold": "reject", "label_source": "feedback", "note": f"feedback:{fb}"}
    return labels


def _topic_rows(conn, topic_ids: list[int]) -> dict[int, dict]:
    out: dict[int, dict] = {}
    for i in range(0, len(topic_ids), 400):
        chunk = topic_ids[i:i + 400]
        marks = ",".join("?" * len(chunk))
        for row in conn.execute(
            f"""SELECT id, title, summary, origin_domain FROM t_topic
                WHERE id IN ({marks}) AND deleted = 0""", chunk
        ):
            out[row["id"]] = {
                "title": row["title"], "summary": row["summary"] or "",
                "source_name": row["origin_domain"] or "",
            }
    return out


def _pending_candidates(conn, exclude_titles: set[str]) -> list[dict]:
    """被现行拒绝闸拒掉的条目（召回盲区主体）——raw 层优先（它们从不成为 topic）。"""
    since = (datetime.now(timezone.utc) - timedelta(days=PENDING_SCAN_DAYS)).strftime(
        "%Y-%m-%dT%H:%M:%S")
    cand: list[dict] = []
    for row in conn.execute(
        """SELECT ri.id, ri.title, ri.raw_content, s.name AS sname
           FROM t_raw_item ri JOIN t_source s ON s.id = ri.source_id
           WHERE ri.fetched_at >= ? AND TRIM(ri.title) != ''
           ORDER BY ri.id DESC LIMIT ?""", (since, PENDING_RAW_SCAN),
    ):
        item = {"title": row["title"], "summary": (row["raw_content"] or "")[:300]}
        passed, reasons = replay(item)
        if passed:
            continue
        cand.append({"kind": "raw", "ref_id": row["id"], "title": row["title"],
                     "summary": item["summary"], "source_name": row["sname"] or "",
                     "reasons": reasons})
    for row in conn.execute(
        """SELECT t.id, t.title, t.summary, t.origin_domain FROM t_topic t
           WHERE t.deleted = 0 AND t.status NOT IN ('MERGED', 'EXPIRED')
           ORDER BY t.id DESC"""
    ):
        if _norm_title(row["title"]) in exclude_titles:
            continue
        item = {"title": row["title"], "summary": row["summary"] or ""}
        passed, reasons = replay(item)
        if passed:
            continue
        cand.append({"kind": "topic", "ref_id": row["id"], "title": row["title"],
                     "summary": item["summary"], "source_name": row["origin_domain"] or "",
                     "reasons": reasons})
    return cand


def _stratify(cands: list[dict], cap: int) -> list[dict]:
    """按拒因类别分层抽样（每类均摊、各类内最新优先，余量补最新）——防单类淹没。"""
    by_cat: dict[str, list[dict]] = {}
    for c in cands:
        by_cat.setdefault(reason_category(c["reasons"][0]), []).append(c)
    per = max(1, cap // max(1, len(by_cat)))
    picked: list[dict] = []
    seen: set[str] = set()
    for cat in sorted(by_cat):
        for c in by_cat[cat][:per]:
            key = _norm_title(c["title"])
            if key not in seen:
                seen.add(key)
                picked.append(c)
    for c in cands:
        if len(picked) >= cap:
            break
        key = _norm_title(c["title"])
        if key not in seen:
            seen.add(key)
            picked.append(c)
    return picked


def export(conn) -> dict:
    """导出金标注：行为真值重算（ai/manual 保留）+ 被拒难例抽样到待标文件。"""
    today = _today()
    existing, _ = load_gold()
    kept = [r for r in existing if r.get("label_source") in KEEP_SOURCES]
    kept_titles = {_norm_title(r["title"]) for r in kept}

    labels = _behavior_labels(conn)
    rows = _topic_rows(conn, list(labels)) if labels else {}
    auto: list[dict] = []
    for tid, meta in labels.items():
        row = rows.get(tid)
        if not row or _norm_title(row["title"]) in kept_titles:
            continue
        auto.append({
            "case_id": f"t{tid}", "title": row["title"], "summary": row["summary"],
            "source_name": row["source_name"], "category_id": None,
            "gold": meta["gold"], "label_source": meta["label_source"],
            "topic_id": tid, "labeled_at": today, "note": meta["note"],
        })
    gold_records = sorted(kept + auto, key=lambda r: str(r.get("case_id") or ""))
    _write_gold(gold_records)

    # 待标难例：已标注的 pending 条目保留（防重导出冲掉未导入的人工标注）
    prev_pending, _ = load_pending()
    labeled_prev = [r for r in prev_pending if r.get("gold") in GOLD_VALUES]
    exclude = kept_titles | {_norm_title(r["title"]) for r in gold_records} \
        | {_norm_title(r["title"]) for r in labeled_prev}
    cands = _pending_candidates(conn, exclude)
    picked = _stratify(cands, PENDING_CAP)
    pending_records = list(labeled_prev)
    for c in picked:
        pending_records.append({
            "case_id": ("t" if c["kind"] == "topic" else "r") + str(c["ref_id"]),
            "title": c["title"], "summary": c["summary"], "source_name": c["source_name"],
            "category_id": None, "gold": "", "label_source": "",
            "topic_id": c["ref_id"] if c["kind"] == "topic" else None,
            "labeled_at": "", "note": "拒因: " + "; ".join(c["reasons"]),
        })
    _write_pending(pending_records)
    return {
        "gold_path": str(GOLD_PATH), "pending_path": str(PENDING_PATH),
        "gold_total": len(gold_records), "kept": len(kept), "auto": len(auto),
        "pending_total": len(pending_records), "pending_new": len(picked),
        "candidates": len(cands),
    }


def import_pending() -> dict:
    """把待标文件中已标注条目并入金标注（按标题去重，幂等）。"""
    gold, _ = load_gold()
    pending, _ = load_pending()
    gold_keys = {_norm_title(r["title"]) for r in gold}
    today = _today()
    moved: list[dict] = []
    left: list[dict] = []
    for r in pending:
        if r.get("gold") in GOLD_VALUES:
            if _norm_title(r["title"]) in gold_keys:
                continue   # 已在 gold（重复导入幂等）
            if not r.get("label_source"):
                r["label_source"] = "ai"
            if not r.get("labeled_at"):
                r["labeled_at"] = today
            if not r.get("case_id"):
                r["case_id"] = f"g{len(gold) + len(moved) + 1:04d}"
            gold.append(r)
            gold_keys.add(_norm_title(r["title"]))
            moved.append(r)
        else:
            left.append(r)
    if moved:
        _write_gold(gold)
        _write_pending(left)
    return {"imported": len(moved), "pending_left": len(left), "gold_total": len(gold)}


# ============ 评测 ============
def _fmt_ratio(x) -> str:
    return "n/a" if x is None else f"{x:.1%}"


def evaluate(conn) -> dict:
    """金标注 × 重放 → precision/recall/accuracy + 错例清单。报告落 reports/，audit 留痕。"""
    version = gate_version()
    items, lstats = load_gold()
    labeled = [r for r in items if r.get("gold") in GOLD_VALUES]
    either = [r for r in labeled if r["gold"] == "either"]
    judged = [r for r in labeled if r["gold"] != "either"]
    if not judged:
        raise ValueError(
            "金标注无可判条目——先跑 radar.py gate-eval --export，补标后 gate-eval --import")
    sel = [r for r in judged if r["gold"] == "select"]
    rej = [r for r in judged if r["gold"] == "reject"]

    results: list[tuple[dict, bool, list[str]]] = []
    for rec in judged:
        item = {"title": rec["title"], "summary": rec.get("summary") or "",
                "title_zh": _title_zh(conn, rec["title"]),
                "community_signal": ""}
        if rec.get("topic_id"):
            row = conn.execute("SELECT community_signal FROM t_topic WHERE id = ?",
                               (rec["topic_id"],)).fetchone()
            if row and row["community_signal"]:
                item["community_signal"] = row["community_signal"]
        passed, reasons = replay(item)
        results.append((rec, passed, reasons))

    tp = sum(1 for rec, p, _ in results if rec["gold"] == "select" and p)
    fn_pairs = [(rec, reasons) for rec, p, reasons in results
                if rec["gold"] == "select" and not p]
    tn = sum(1 for rec, p, _ in results if rec["gold"] == "reject" and not p)
    fp_pairs = [(rec, reasons) for rec, p, reasons in results
                if rec["gold"] == "reject" and p]
    precision = tp / (tp + len(fp_pairs)) if (tp + len(fp_pairs)) else None
    recall = tp / len(sel) if sel else None
    accuracy = (tp + tn) / len(results) if results else None

    by_src: dict[str, dict] = {}
    for rec, p, _ in results:
        d = by_src.setdefault(rec.get("label_source") or "?",
                              {"n": 0, "tp": 0, "fn": 0, "tn": 0, "fp": 0})
        d["n"] += 1
        if rec["gold"] == "select":
            d["tp" if p else "fn"] += 1
        else:
            d["tn" if not p else "fp"] += 1
    fn_by_reason = Counter(reason_category(reasons[0]) for _, reasons in fn_pairs)

    today = _today()
    if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", today):
        raise ValueError(f"日期格式异常: {today!r}")   # 报告文件名只由已校验日期构成
    REPORT_DIR.mkdir(parents=True, exist_ok=True)
    out_path = REPORT_DIR / f"gate_eval_{today}.md"
    lines = [
        f"# 闸门纯度校准报告 · {today}",
        "",
        f"- gate_version=`{version}`（词表一改版本自动变，跨版本不可直接比数字）",
        f"- 金标注：{GOLD_PATH} · 解析 {lstats['loaded']} 行（坏行 {lstats['bad_json']}"
        f" / 缺标题 {lstats['missing_title']} / 非法 gold {lstats['bad_gold']}）",
        f"- 判定 {len(judged)} 条 = select {len(sel)} + reject {len(rej)}；"
        f"either（两可）{len(either)} 条不计入指标",
        f"- 指标口径：precision=闸放行者中金标 select 占比 · recall=金标 select 中闸放行占比 ·"
        f" accuracy=(正确收+正确拒)/判定数。二元词表闸无连续阈值，不做门槛扫描"
        f"（ADR 0007 决策⑤）；改词表 → 版本变 → 重跑对比",
        "",
        "## 指标", "",
        f"- precision **{_fmt_ratio(precision)}**（正确收 {tp} / 误放 {len(fp_pairs)}）",
        f"- recall **{_fmt_ratio(recall)}**（正确收 {tp} / 漏收 {len(fn_pairs)}）",
        f"- accuracy **{_fmt_ratio(accuracy)}**",
        "",
        "## 分血统（ai 弱标注数字不得与行为真值混读）", "",
        "| label_source | n | 正确收 | 漏收 | 正确拒 | 误放 |", "|---|---|---|---|---|---|",
    ]
    for s in sorted(by_src):
        d = by_src[s]
        lines.append(f"| {s} | {d['n']} | {d['tp']} | {d['fn']} | {d['tn']} | {d['fp']} |")
    lines += ["", f"## 漏收错例（gold=select 被闸拒——召回盲区）共 {len(fn_pairs)} 条", ""]
    for rec, reasons in fn_pairs:
        lines.append(f"- {rec.get('case_id') or '?'} [{rec.get('label_source') or '?'}] "
                     f"{str(rec['title'])[:60]} ← {'; '.join(reasons)}")
    if fn_by_reason:
        lines += ["", "### 漏收按拒因类别", ""]
        for cat, n in fn_by_reason.most_common():
            lines.append(f"- {cat}: {n}")
    lines += ["", f"## 误放错例（gold=reject 被闸放行——噪声漏网）共 {len(fp_pairs)} 条", ""]
    for rec, _ in fp_pairs:
        lines.append(f"- {rec.get('case_id') or '?'} [{rec.get('label_source') or '?'}] "
                     f"{str(rec['title'])[:60]}")
    lines += ["", f"## either（两可，不计指标）共 {len(either)} 条", ""]
    for rec in either:
        lines.append(f"- {rec.get('case_id') or '?'} {str(rec['title'])[:60]}")
    lines.append("")
    out_path.write_text("\n".join(lines), encoding="utf-8")

    detail = {
        "gate_version": version, "judged": len(judged), "select_n": len(sel),
        "reject_n": len(rej), "either_n": len(either),
        "precision": round(precision, 4) if precision is not None else None,
        "recall": round(recall, 4) if recall is not None else None,
        "accuracy": round(accuracy, 4) if accuracy is not None else None,
        "fn": len(fn_pairs), "fp": len(fp_pairs),
        "by_label_source": {s: dict(d) for s, d in by_src.items()},
    }
    conn.execute(
        "INSERT INTO t_audit_log (profile_id, actor, action, target_type, target_id, detail) "
        "VALUES (?, 'agent', 'gate_eval', 'report', ?, ?)",
        (PROFILE_DEFAULT, str(out_path), json.dumps(detail, ensure_ascii=False)),
    )
    conn.commit()
    return {
        "version": version, "report_path": str(out_path), "gold_stats": lstats,
        "metrics": {
            "judged": len(judged), "select_n": len(sel), "reject_n": len(rej),
            "either_n": len(either), "precision": precision, "recall": recall,
            "accuracy": accuracy, "fn_n": len(fn_pairs), "fp_n": len(fp_pairs),
        },
        "detail": detail,
    }


# ============ 影子层消费（wool_shadow.shadow_report ④ 段挂钩） ============
def judge_version() -> str:
    """判定器提示词版本（sha256 前 16 位）——提示词一改版本自动变，同 gate_version 纪律。"""
    import wool_judge
    return hashlib.sha256(wool_judge.JUDGE_SYSTEM.encode("utf-8")).hexdigest()[:16]


def _judge_user_text(rec: dict) -> str:
    """金标条目 → 判定器输入（标题+来源+补充，与 v2 校准实验同口径；金标无
    howto/expiry 字段，等价于生产的最差信息面）。"""
    user = f"标题：{rec['title']}\n来源：{rec.get('source_name') or '未知'}"
    if rec.get("summary"):
        user += f"\n补充：{str(rec['summary'])[:400]}"
    return user


def evaluate_judge(conn) -> dict:
    """LLM 判定器 × 金标集 → precision/recall/accuracy + 错例清单（ADR 0010）。

    与 evaluate()（词表闸重放）同一份考卷、同一套指标口径——两把尺子同台对比。
    区别：判定器走 API（temperature=0，每条一次调用，金标 148 条≈几毛钱），
    单条调用失败不计入指标、按错误数如实呈现。报告落 reports/gate_eval_judge_日期.md。
    版本=提示词哈希（judge_version），提示词一改数字重跑，跨版本不可直接比。"""
    import wool_judge
    from concurrent.futures import ThreadPoolExecutor, as_completed

    version = judge_version()
    items, lstats = load_gold()
    labeled = [r for r in items if r.get("gold") in GOLD_VALUES]
    either = [r for r in labeled if r["gold"] == "either"]
    judged = [r for r in labeled if r["gold"] != "either"]
    if not judged:
        raise ValueError(
            "金标注无可判条目——先跑 radar.py gate-eval --export，补标后 gate-eval --import")
    sel = [r for r in judged if r["gold"] == "select"]
    rej = [r for r in judged if r["gold"] == "reject"]

    def _work(rec: dict) -> tuple[dict, bool | None, str]:
        try:
            v = wool_judge.judge_one(_judge_user_text(rec))
            return rec, bool(v["admit"]), ""
        except Exception as e:
            # 失败原因必须留痕（2026-10-05 修）：此前 `except Exception: return rec, None`
            # 把异常整个吞掉，报告只写「API 失败 N 条」。拿到报告的人无从判断是限流、
            # 超时、格式不合法还是端点问题，于是这批样本被静默排除出指标——而剩下的
            # 少量样本照样算出漂亮的 P/R（n=1 正例也能得 P100）。**假绿比报错更贵。**
            return rec, None, f"{type(e).__name__}: {str(e)[:180]}"

    results: list[tuple[dict, bool | None, str]] = []
    with ThreadPoolExecutor(max_workers=4) as ex:
        futs = [ex.submit(_work, rec) for rec in judged]
        for f in as_completed(futs):
            results.append(f.result())
    results.sort(key=lambda p: str(p[0].get("case_id") or ""))
    err_reasons: dict[str, int] = {}
    for _, a, msg in results:
        if a is None:
            err_reasons[msg] = err_reasons.get(msg, 0) + 1
    n_err = sum(1 for _, a, _ in results if a is None)
    scored = [(rec, a) for rec, a, _ in results if a is not None]
    #: 样本被失败吃掉太多 → 指标不可当结论用（必须显式告警，别让人拿 P100 去汇报）
    thin_sample = n_err > 0 and (len(sel) - sum(
        1 for rec, a in scored if rec["gold"] == "select")) > 0 and len(scored) < len(judged) / 2

    tp = sum(1 for rec, a in scored if rec["gold"] == "select" and a)
    fn_pairs = [(rec,) for rec, a in scored if rec["gold"] == "select" and not a]
    tn = sum(1 for rec, a in scored if rec["gold"] == "reject" and not a)
    fp_pairs = [(rec,) for rec, a in scored if rec["gold"] == "reject" and a]
    precision = tp / (tp + len(fp_pairs)) if (tp + len(fp_pairs)) else None
    recall = tp / len(sel) if sel else None
    accuracy = (tp + tn) / len(scored) if scored else None

    by_src: dict[str, dict] = {}
    for rec, a in scored:
        d = by_src.setdefault(rec.get("label_source") or "?",
                              {"n": 0, "tp": 0, "fn": 0, "tn": 0, "fp": 0})
        d["n"] += 1
        if rec["gold"] == "select":
            d["tp" if a else "fn"] += 1
        else:
            d["tn" if not a else "fp"] += 1

    today = _today()
    if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", today):
        raise ValueError(f"日期格式异常: {today!r}")
    REPORT_DIR.mkdir(parents=True, exist_ok=True)
    out_path = REPORT_DIR / f"gate_eval_judge_{today}.md"
    lines = [
        f"# 判定器校准报告 · {today}",
        "",
        f"- judge_version=`{version}`（提示词 sha256 前 16 位，一改自动变，跨版本不可直接比）",
        f"- 模型：{llm_providers.active_summary()} · temperature=0 · 输入=标题+来源+补充（金标最差信息面）",
        f"- 金标注：{GOLD_PATH} · 解析 {lstats['loaded']} 行；判定 {len(scored)} 条"
        f"（select {len(sel)} + reject {len(rej)}）· API 失败 {n_err} 条不计指标；"
        f"either（两可）{len(either)} 条不计入",
        f"- 对照：同日词表闸基线见 gate_eval_{today}.md（同一份考卷）",
        "",
        "## 指标", "",
        f"- precision **{_fmt_ratio(precision)}**（正确收 {tp} / 误放 {len(fp_pairs)}）",
        f"- recall **{_fmt_ratio(recall)}**（正确收 {tp} / 漏收 {len(fn_pairs)}）",
        f"- accuracy **{_fmt_ratio(accuracy)}**",
    ]
    if thin_sample:
        lines += [
            "",
            f"> ⚠️ **本次指标不可当结论用**：{n_err}/{len(judged)} 条调用失败，"
            f"实际参与计分仅 {len(scored)} 条，select 正例只剩 "
            f"{sum(1 for rec, a in scored if rec['gold'] == 'select')} 条可判。"
            "样本被失败吃掉一半以上时，P/R 只描述幸存者——先修下面的失败原因再重跑。",
        ]
    lines += [
        "",
        "## 分血统（ai 弱标注数字不得与行为真值混读）", "",
        "| label_source | n | 正确收 | 漏收 | 正确拒 | 误放 |", "|---|---|---|---|---|---|",
    ]
    for s in sorted(by_src):
        d = by_src[s]
        lines.append(f"| {s} | {d['n']} | {d['tp']} | {d['fn']} | {d['tn']} | {d['fp']} |")
    lines += ["", f"## 漏收错例（gold=select 被拒——召回盲区）共 {len(fn_pairs)} 条", ""]
    for (rec,) in fn_pairs:
        lines.append(f"- {rec.get('case_id') or '?'} [{rec.get('label_source') or '?'}] "
                     f"{str(rec['title'])[:60]}")
    lines += ["", f"## 误放错例（gold=reject 被放行——噪声漏网）共 {len(fp_pairs)} 条", ""]
    for (rec,) in fp_pairs:
        lines.append(f"- {rec.get('case_id') or '?'} [{rec.get('label_source') or '?'}] "
                     f"{str(rec['title'])[:60]}")
    lines += ["", f"## either（两可，不计指标）共 {len(either)} 条", ""]
    for rec in either:
        lines.append(f"- {rec.get('case_id') or '?'} {str(rec['title'])[:60]}")
    if err_reasons:
        lines += ["", f"## API 失败原因分布（{n_err} 条，按 message 归并）", "",
                  "| 次数 | 原因 |", "|---|---|"]
        for msg, cnt in sorted(err_reasons.items(), key=lambda kv: -kv[1])[:15]:
            lines.append(f"| {cnt} | {msg.replace('|', '/')} |")
    lines.append("")
    out_path.write_text("\n".join(lines), encoding="utf-8")

    detail = {
        "judge_version": version, "model": wool_judge.JUDGE_MODEL,
        "judged": len(scored), "api_err": n_err, "select_n": len(sel),
        "reject_n": len(rej), "either_n": len(either),
        "precision": round(precision, 4) if precision is not None else None,
        "recall": round(recall, 4) if recall is not None else None,
        "accuracy": round(accuracy, 4) if accuracy is not None else None,
        "fn": len(fn_pairs), "fp": len(fp_pairs),
        "thin_sample": bool(thin_sample),
        "api_err_reasons": err_reasons,
        "by_label_source": {s: dict(d) for s, d in by_src.items()},
    }
    conn.execute(
        "INSERT INTO t_audit_log (profile_id, actor, action, target_type, target_id, detail) "
        "VALUES (?, 'agent', 'judge_eval', 'report', ?, ?)",
        (PROFILE_DEFAULT, str(out_path), json.dumps(detail, ensure_ascii=False)),
    )
    conn.commit()
    return {
        "version": version, "report_path": str(out_path), "api_err": n_err,
        "metrics": {
            "judged": len(scored), "select_n": len(sel), "reject_n": len(rej),
            "either_n": len(either), "precision": precision, "recall": recall,
            "accuracy": accuracy, "fn_n": len(fn_pairs), "fp_n": len(fp_pairs),
        },
        "detail": detail,
    }


def gold_samples(max_samples: int = GOLD_MAX_SAMPLES) -> list[tuple[str, bool]]:
    """金标注 → [(title, is_wool)]：select→True、reject→False、either 跳过。"""
    items, _ = load_gold()
    out: list[tuple[str, bool]] = []
    for rec in items:
        g = rec.get("gold")
        if g == "select":
            out.append((rec["title"], True))
        elif g == "reject":
            out.append((rec["title"], False))
        if len(out) >= max_samples:
            break
    return out


if __name__ == "__main__":
    # 自检：重放几类典型条目（不触库）
    samples = [
        {"title": "DeepSeek新用户500万免费Token（无需绑卡）", "summary": "注册即领"},
        {"title": "免费 Python 课程 udemy 限免", "summary": ""},
        {"title": "游戏板块游戏股今日大涨", "summary": "资金流入"},
        {"title": "炒币USDT出入金代充服务", "summary": ""},
        {"title": "Free GPU quota giveaway for students", "summary": ""},
        {"title": "Free GPU quota giveaway for students", "summary": "",
         "title_zh": "学生免费 GPU 额度（限免）"},
    ]
    for s in samples:
        passed, reasons = replay(s)
        print(f"pass={passed!s:5} reasons={reasons} | {s['title'][:40]}")
    print(f"gate_version={gate_version()}")
