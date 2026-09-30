#!/usr/bin/env python3
"""
backup.py — 数据资产每日备份（护城河防火灾件，2026-09-29 用户批准"可"）

备份对象（不可再生资产优先）：
  - data/radar_live.db        主库在线快照（sqlite backup API，WAL 下安全）——话题/反馈/
                              核验/审计全量真值，护城河的本体
  - data/gold.jsonl           金标注（ai/manual 标注只存在于本文件，库里没有）
  - data/gold_pending.jsonl   在途标注（存在才拷）
  - data/inbox/act_*.txt      act 收件箱（行为真值的第一落点）

落点 BACKUP_DIR（仓库外同级目录 info-gap-radar-backups/，按日期建 backup_<日期>/，
不进 git）；保留 BACKUP_RETENTION_DAYS 天。过期清理只匹配 backup_<YYYY-MM-DD> 命名
的本工具目录，其他内容一律不碰。每日一次守卫（CN 日界）：t_audit_log
action='data_backup' 当日已有留痕即跳过（心跳每 3h 调用不重复落盘）。

路径纪律：全部走模块常量（Mimosa 静态审计对齐——参数派生路径不做 I/O）；
改落点只改 BACKUP_DIR 常量。零依赖，纯 stdlib。
"""
from __future__ import annotations

import json
import re
import shutil
import sqlite3
from datetime import datetime, timedelta, timezone
from pathlib import Path

from db import PROFILE_DEFAULT

ROOT = Path(__file__).resolve().parent.parent
DATA_DIR = ROOT / "data"
LIVE_DB = DATA_DIR / "radar_live.db"
GOLD_PATH = DATA_DIR / "gold.jsonl"
PENDING_PATH = DATA_DIR / "gold_pending.jsonl"
INBOX_DIR = DATA_DIR / "inbox"

BACKUP_DIR = ROOT.parent / "info-gap-radar-backups"   # 仓库外；改落点只改这里
BACKUP_RETENTION_DAYS = 14
BACKUP_ACTION = "data_backup"
CN_TZ = timezone(timedelta(hours=8))
_DATE_IN_NAME = re.compile(r"^backup_(\d{4}-\d{2}-\d{2})$")


def _used_today(conn) -> bool:
    """每日一次守卫：CN 日界零点以来已有 data_backup 留痕即真。

    2026-09-29 修复：旧 `(now-8h)+T16:00` 拼接在 CN 16:00 后（UTC 08:00 后）
    把阈值推到未来，守卫失效、同日重复落盘——改用 CN 零点转 UTC 的正确口径
    （同 welfare_enrich._verify_used_today）。"""
    day_start = datetime.now(CN_TZ).replace(hour=0, minute=0, second=0, microsecond=0)
    threshold = day_start.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S")
    row = conn.execute(
        "SELECT COUNT(*) AS c FROM t_audit_log WHERE action=? AND created_at >= ?",
        (BACKUP_ACTION, threshold)).fetchone()
    return row["c"] > 0


def _snapshot_db(conn, dst: Path) -> int:
    """主库在线快照：backup API 在 WAL 模式下安全，快照含未 checkpoint 页。"""
    dest = sqlite3.connect(dst)
    try:
        conn.backup(dest)
    finally:
        dest.close()
    return dst.stat().st_size


def _copy_into(src: Path, dst_dir: Path) -> int:
    dst_dir.mkdir(parents=True, exist_ok=True)
    shutil.copy2(src, dst_dir / src.name)
    return src.stat().st_size


def _cleanup_expired() -> list[str]:
    """删除超过保留期的 backup_<日期> 目录——只匹配本工具命名，其他内容绝不碰。"""
    removed: list[str] = []
    if not BACKUP_DIR.exists():
        return removed
    cutoff = (datetime.now(CN_TZ) - timedelta(days=BACKUP_RETENTION_DAYS)).date()
    for child in BACKUP_DIR.iterdir():
        m = _DATE_IN_NAME.match(child.name)
        if not m or not child.is_dir():
            continue
        if datetime.strptime(m.group(1), "%Y-%m-%d").date() < cutoff:
            shutil.rmtree(child, ignore_errors=True)
            removed.append(child.name)
    return removed


def run_backup(conn, dry_run: bool = False) -> dict:
    """每日一次：主库快照 + 金标注/inbox 拷贝 → backup_<日期>/；随后清理过期目录。

    dry_run=True 只算体积不写盘。每日守卫命中返回 {"skipped": ...}。
    """
    if _used_today(conn):
        return {"skipped": "今日已备份（每日一次守卫）"}
    if not LIVE_DB.exists():
        raise FileNotFoundError(f"主库不存在: {LIVE_DB}")
    today = datetime.now(CN_TZ).strftime("%Y-%m-%d")
    target = BACKUP_DIR / f"backup_{today}"

    if dry_run:
        sizes = {"radar_live.db": LIVE_DB.stat().st_size}
        for f in (GOLD_PATH, PENDING_PATH):
            if f.exists():
                sizes[f.name] = f.stat().st_size
        if INBOX_DIR.exists():
            sizes["inbox/act_*.txt"] = sum(
                p.stat().st_size for p in INBOX_DIR.glob("act_*.txt"))
        return {"dry": True, "target": str(target), "files": sizes,
                "total": sum(sizes.values())}

    target.mkdir(parents=True, exist_ok=True)
    files: dict[str, int] = {"radar_live.db": _snapshot_db(conn, target / "radar_live.db")}
    for f in (GOLD_PATH, PENDING_PATH):
        if f.exists():
            files[f.name] = _copy_into(f, target)
    if INBOX_DIR.exists():
        inbox_dst = target / "inbox"
        for p in sorted(INBOX_DIR.glob("act_*.txt")):
            files[f"inbox/{p.name}"] = _copy_into(p, inbox_dst)
    removed = _cleanup_expired()
    total = sum(files.values())
    conn.execute(
        "INSERT INTO t_audit_log (profile_id, actor, action, target_type, target_id, detail) "
        "VALUES (?, 'agent', ?, 'dir', ?, ?)",
        (PROFILE_DEFAULT, BACKUP_ACTION, str(target),
         json.dumps({"files": files, "removed": removed}, ensure_ascii=False)))
    conn.commit()
    return {"target": str(target), "files": files, "total": total, "removed": removed}


if __name__ == "__main__":
    # 自检：对真库做 dry-run 预览（不写盘）
    import db
    conn = db.get_connection()
    try:
        st = run_backup(conn, dry_run=True)
    finally:
        conn.close()
    print(f"[backup] dry-run → {st['target']}")
    for name, size in st["files"].items():
        print(f"  - {name}: {size / 1048576:.1f} MB")
    print(f"[backup] 合计 {st['total'] / 1048576:.1f} MB（未写盘）")
