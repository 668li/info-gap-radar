"""
radar_engine.__main__ —— 引擎 CLI（specs/002 验收入口）

  python -m radar_engine --profile profiles/edu.json --source-ids 1161,1162   # 日报(带 did 锚)
  python -m radar_engine --profile profiles/edu.json --demo                   # 内置样例（零库零网）
  python -m radar_engine --profile profiles/edu.json --did 2                  # 行 2 记 ✅ 回执
  python -m radar_engine --profile profiles/edu.json --mark i123 touch        # 手动回执
  python -m radar_engine --profile profiles/edu.json --governance             # 信源治理报告(dry-run)
  python -m radar_engine --profile profiles/edu.json --eval gold.jsonl        # 闸门 P/R 基线
"""
from __future__ import annotations

import argparse
import json
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

_REPO_ROOT = Path(__file__).resolve().parent.parent.parent
for _p in (str(_REPO_ROOT / "scripts"),):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from .pipeline import run_pipeline                       # noqa: E402
from .profile import load_profile, profile_id            # noqa: E402


def _today_items_sqlite(db_path: str, source_ids: list[int]) -> list[dict]:
    """真库读条目——一律 db.get_connection 口径（禁裸 sqlite3.connect）。"""
    import db
    conn = db.get_connection(db_path) if db_path else db.get_connection()
    try:
        cut = (datetime.now(timezone.utc) - timedelta(days=1)).strftime(
            "%Y-%m-%dT%H:%M:%SZ")
        marks = ",".join("?" * len(source_ids))
        rows = conn.execute(
            f"""SELECT r.id AS raw_id, r.title, r.url, r.raw_content, s.name
                FROM t_raw_item r JOIN t_source s ON s.id = r.source_id
                WHERE r.source_id IN ({marks}) AND r.fetched_at >= ?
                  AND (r.fraud_flag IS NULL OR r.fraud_flag = 0)
                ORDER BY r.id DESC LIMIT 300""",
            (*source_ids, cut)).fetchall()
        return [{"_raw_id": r["raw_id"], "title": r["title"] or "",
                 "url": r["url"] or "",
                 "summary": (r["raw_content"] or "")[:400],
                 "source_name": r["name"] or "?"} for r in rows]
    finally:
        conn.close()


def _cmd_digest(profile, args) -> None:
    if args.demo:
        items = [
            {"title": "2026 年国家奖学金评审通知发布",
             "summary": "面向全日制本科生，每人 8000 元，申请截止 2026-10-20，"
                        "需向学院提交申请表与成绩单。",
             "url": "https://example.edu.cn/news/1", "source_name": "样例·教务处"},
            {"title": "XX 教育机构冬季培训营火热报名",
             "summary": "名师授课，早鸟优惠 2000 元，名额有限。",
             "url": "https://ads.example.com/x", "source_name": "样例·广告"},
            {"title": "今天食堂菜单更新",
             "summary": "二楼新增麻辣香锅窗口。", "url": "",
             "source_name": "样例·后勤"},
        ]
        report = run_pipeline(items, profile)
    else:
        ids = [int(x) for x in args.source_ids.split(",") if x.strip().isdigit()]
        if not ids:
            args.error("真库模式需要 --source-ids 或 --demo")
        import db
        conn = db.get_connection(args.db) if args.db else db.get_connection()
        try:
            items = _today_items_sqlite(args.db, ids)
            report = run_pipeline(items, profile, conn=conn)
            from . import act as act_layer
            act_layer.save_day_map(conn, profile_id(profile),
                                   datetime.now(timezone.utc).strftime("%Y-%m-%d"),
                                   report["passed"])
        finally:
            conn.close()
    if args.json:
        slim = {k: v for k, v in report.items() if k != "digest"}
        print(json.dumps(slim, ensure_ascii=False, indent=1))
    else:
        print(report["digest"])
        obs = report.get("gate_obs") or {}
        obs_s = (" · LLM: " + ", ".join(f"{k}={v}" for k, v in sorted(obs.items()))
                 if obs else "")
        print(f"[engine] 闸门：入 {len(report['passed'])} / 拒 {len(report['rejected'])}"
              f" · gate_version={report['gate_version']}{obs_s}")


def _cmd_did(profile, args) -> None:
    import db
    from . import act as act_layer
    conn = db.get_connection(args.db) if args.db else db.get_connection()
    try:
        out = act_layer.did(conn, profile_id(profile), args.did, args.date)
    finally:
        conn.close()
    state = "已记" if out.get("recorded") else "重复（幂等跳过）"
    print(f"[engine] did {args.did} ✅ {state}: {out['title']}")


def _cmd_mark(profile, args) -> None:
    import db
    from . import act as act_layer
    conn = db.get_connection(args.db) if args.db else db.get_connection()
    try:
        out = act_layer.record(conn, profile_id(profile), args.ref, args.event,
                               args.reason or "engine:mark")
    finally:
        conn.close()
    print(f"[engine] mark {args.ref} {args.event}: "
          f"{'已记' if out.get('recorded') else '重复（幂等跳过）'}")


def _cmd_governance(profile, args) -> None:
    import db
    from . import governance
    conn = db.get_connection(args.db) if args.db else db.get_connection()
    try:
        rep = governance.evaluate_sources(conn, profile, dry_run=True)
        print(f"# 信源治理报告 · {profile['display_name']}（dry-run，阶梯只报告不动库）")
        for t in rep["triggered"]:
            print(f"- [{t['action']}] #{t['id']} {t['name']}: {'; '.join(t['signals'])}")
        if not rep["triggered"]:
            print("- 无触发源")
    finally:
        conn.close()


def _cmd_eval(profile, args) -> None:
    from .eval_cli import evaluate_profile_gate
    out = evaluate_profile_gate(profile, args.eval)
    print(out["report"])


def main() -> None:
    ap = argparse.ArgumentParser(prog="radar_engine",
                                 description="通用信息差引擎（specs/002）")
    ap.add_argument("--profile", required=True, help="profile JSON 路径")
    sub = ap.add_mutually_exclusive_group()
    sub.add_argument("--demo", action="store_true", help="内置样例跑通（零库零网）")
    sub.add_argument("--did", type=int, default=None, metavar="N",
                     help="按当日引擎日报行序 N 记 ✅ 回执")
    sub.add_argument("--mark", default=None, metavar="REF",
                     help="手动回执（配 --event）")
    sub.add_argument("--governance", action="store_true",
                     help="信源治理报告（四信号阶梯，dry-run）")
    sub.add_argument("--eval", default=None, metavar="GOLD.jsonl",
                     help="闸门可评测性：金标 JSONL → P/R 报告")
    ap.add_argument("--event", default="touch",
                    choices=("act", "save", "touch", "dismiss", "claim_fail",
                             "inapplicable"),
                    help="--mark 的事件类型（默认 touch）")
    ap.add_argument("--reason", default=None, help="回执备注")
    ap.add_argument("--date", default=None, help="did 的日报日期（缺省今天）")
    ap.add_argument("--source-ids", default="",
                    help="逗号分隔 t_source.id（真库日报模式）")
    ap.add_argument("--db", default="", help="sqlite 路径（空=默认 live 库）")
    ap.add_argument("--json", action="store_true", help="日报输出 JSON")
    a = ap.parse_args()
    profile = load_profile(a.profile)
    if a.demo or (a.source_ids and a.did is None and not a.mark
                  and not a.governance and not a.eval):
        _cmd_digest(profile, a)
    elif a.did is not None:
        _cmd_did(profile, a)
    elif a.mark:
        _cmd_mark(profile, a)
    elif a.governance:
        _cmd_governance(profile, a)
    elif a.eval:
        _cmd_eval(profile, a)
    else:
        ap.error("需要 --demo/--source-ids/--did/--mark/--governance/--eval 之一")


if __name__ == "__main__":
    main()
