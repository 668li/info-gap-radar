"""
info-gap-radar · 检索响应层（M4）

提供信息差的检索/查询接口（CLI + 可导入函数 API），含意图识别、画像/圈层过滤、
按综合优先级排序，以及在结果稀缺时触发缺口补采（gap_fill）。

设计要点：
  - search()      : 纯函数式 API，返回话题 dict 列表，供其他模块或上层调用。
  - cmd_query()   : CLI 展示（python query.py "千问" [--circle X] [--top N] [--gap-fill]）。
  - gap_fill()    : 当检索结果不足时，把查询词映射到相关信源类目，向 t_fetch_task
                     入队 GAP_FILL 抓取任务，下次扫描周期补采。返回入队任务数。
  - 检索请求写入 t_query_log（含是否触发 gap_fill），供发现渠道审计。

零依赖：仅标准库（sqlite3 / json / argparse）+ 复用 entity.tokenize。

用法：
  python query.py "Kimi 免费额度"
  python query.py "学生优惠" --circle student_discounts --top 10
  python query.py "机器人 赛事" --gap-fill
"""

from __future__ import annotations

import argparse
import sqlite3
from pathlib import Path

from db import DEFAULT_DB_PATH, get_connection, PROFILE_DEFAULT
from entity import tokenize

ROOT = Path(__file__).resolve().parent.parent

GAP_FILL_THRESHOLD = 3  # 检索结果少于该数时触发缺口补采


def load_visible(conn, circle: str | None = None) -> list[dict]:
    """读取可见话题（排除 MERGED/DISCARDED），含综合分。"""
    sql = """
        SELECT id, legacy_id, title, status, comprehensive_score, info_gap_degree,
               circle_code, ai_vendor_welfare_type, discovery_channel, source_count
        FROM t_topic
        WHERE profile_id=? AND deleted=0
          AND status NOT IN ('MERGED', 'DISCARDED')
    """
    params: list = [PROFILE_DEFAULT]
    if circle:
        sql += " AND circle_code=? "
        params.append(circle)
    sql += " ORDER BY comprehensive_score DESC"
    return [dict(r) for r in conn.execute(sql, params).fetchall()]


def search(
    conn,
    query_text: str = "",
    circle: str | None = None,
    top_n: int = 20,
    min_comp: float = 0.0,
) -> list[dict]:
    """检索话题。无查询词时按综合优先级返回全量（受 circle/min_comp 过滤）。"""
    topics = load_visible(conn, circle)
    q = (query_text or "").strip()

    filtered = [t for t in topics if (t.get("comprehensive_score") or 0) >= min_comp]

    if not q:
        return filtered[:top_n]

    qt = tokenize(q)
    scored: list[tuple[int, dict]] = []
    for t in filtered:
        tt = tokenize((t["title"] or "") + " " + (t.get("ai_vendor_welfare_type") or ""))
        inter = len(qt & tt)
        sub = 1 if q.lower() in (t["title"] or "").lower() else 0
        if inter == 0 and sub == 0:
            continue
        matched = inter + sub * 2
        t2 = dict(t)
        t2["_match"] = matched
        scored.append((matched, t2))

    scored.sort(key=lambda x: (-x[0], -(x[1].get("comprehensive_score") or 0)))
    return [t for _, t in scored[:top_n]]


def gap_fill(conn, query_text: str, circle: str | None = None) -> int:
    """把查询词映射到相关信源类目，入队 GAP_FILL 抓取任务。返回入队任务数。"""
    q = (query_text or "").strip().lower()
    if not q:
        return 0
    qt = tokenize(q)

    # 取各类目及其信源名称 token
    cats = conn.execute(
        "SELECT category_code, name FROM t_source WHERE profile_id=? AND status='ACTIVE'",
        (PROFILE_DEFAULT,),
    ).fetchall()

    cat_tokens: dict[str, set[str]] = {}
    for r in cats:
        code = r["category_code"]
        toks = tokenize(r["name"] or "")
        cat_tokens.setdefault(code, set()).update(toks)
        cat_tokens[code].update(tokenize(code.replace("_", " ")))

    created = 0
    for code, toks in cat_tokens.items():
        if circle and code != circle:
            continue
        if not (qt & toks):
            continue
        # 该类目命中：入队至多 3 个信源的 GAP_FILL 任务
        srcs = conn.execute(
            "SELECT id FROM t_source WHERE profile_id=? AND category_code=? AND status='ACTIVE' LIMIT 3",
            (PROFILE_DEFAULT, code),
        ).fetchall()
        for s in srcs:
            conn.execute(
                """
                INSERT INTO t_fetch_task (profile_id, source_id, task_type, trigger_type, circle_code)
                VALUES (?,?, 'GAP_FILL', 'QUERY', ?)
                """,
                (PROFILE_DEFAULT, s["id"], code),
            )
            created += 1
    conn.commit()
    return created


def log_query(conn, query_text: str, circle: str | None, result_count: int, gap_fill_triggered: bool):
    conn.execute(
        """
        INSERT INTO t_query_log (profile_id, query_text, circle_filter, result_count, gap_fill_triggered)
        VALUES (?,?,?,?,?)
        """,
        (PROFILE_DEFAULT, query_text, circle, result_count, 1 if gap_fill_triggered else 0),
    )
    conn.commit()


def cmd_query(query_text: str, circle: str | None = None, top_n: int = 20, do_gap_fill: bool = False) -> int:
    conn = get_connection()
    try:
        results = search(conn, query_text, circle, top_n)
        triggered = False
        if do_gap_fill and len(results) < GAP_FILL_THRESHOLD:
            n = gap_fill(conn, query_text, circle)
            triggered = n > 0
            print(f"[query] 触发缺口补采：入队 GAP_FILL 任务 {n} 条")
        log_query(conn, query_text, circle, len(results), triggered)

        print(f"[query] 命中 {len(results)} 条" + (f"（gap_fill={triggered}）" if do_gap_fill else ""))
        if not results:
            print("  无匹配话题。")
            return 0
        for t in results:
            comp = t.get("comprehensive_score")
            stars = "★" * max(1, min(5, int((t.get('info_gap_degree') or 0) + 0.5)))
            comp_s = f"{comp:.2f}" if comp is not None else "—"
            tag = "⚫失效" if t["status"] == "EXPIRED" else ""
            print(f"  {t['legacy_id']} [综合{comp_s} · {stars}☆☆☆☆] {tag} {t['title']}")
        return len(results)
    finally:
        conn.close()


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("query", nargs="?", default="")
    ap.add_argument("--circle", default=None)
    ap.add_argument("--top", type=int, default=20)
    ap.add_argument("--gap-fill", action="store_true", help="结果不足时触发缺口补采")
    args = ap.parse_args()
    cmd_query(args.query, args.circle, args.top, args.gap_fill)


if __name__ == "__main__":
    main()
