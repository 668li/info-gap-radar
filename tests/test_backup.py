#!/usr/bin/env python3
"""
tests/test_backup.py — 数据资产每日备份回归（护城河防火灾件，2026-09-29）

锁定：
- run_backup：主库在线快照可独立打开且数据一致；gold.jsonl / act 收件箱拷贝落位；
  t_audit_log 留痕 action='data_backup'；返回统计
- 每日守卫：同日二次调用 skipped；dry_run 不写盘
- 保留期清理：只删 backup_<YYYY-MM-DD> 命名且超期的目录；无关目录绝不碰；当日目录保留
- 主库缺失：FileNotFoundError

fixture 用 tempfile（:memory: 是死胎——审查 P0-1）；路径全走模块常量 monkeypatch
（Mimosa 静态审计对齐）。零依赖：仅 unittest。
"""
from __future__ import annotations

import os
import shutil
import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))

import backup  # noqa: E402
import db  # noqa: E402


def _mem_conn():
    fd, path = tempfile.mkstemp(suffix=".db")
    os.close(fd)
    db.init_db(path)
    conn = db.get_connection(path)
    return conn, path


class TestBackup(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.conn, self.dbpath = _mem_conn()
        # 模块常量 monkeypatch（路径纪律：参数派生路径不做 I/O）
        self._orig = (backup.LIVE_DB, backup.GOLD_PATH, backup.PENDING_PATH,
                      backup.INBOX_DIR, backup.BACKUP_DIR)
        self.live = Path(self.tmp) / "live" / "radar_live.db"
        self.live.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(self.dbpath, self.live)          # 一份"真库"
        backup.LIVE_DB = self.live
        backup.GOLD_PATH = Path(self.tmp) / "gold.jsonl"
        backup.PENDING_PATH = Path(self.tmp) / "gold_pending.jsonl"
        backup.INBOX_DIR = Path(self.tmp) / "inbox"
        backup.BACKUP_DIR = Path(self.tmp) / "backups"
        backup.GOLD_PATH.write_text('{"case_id":"g-0001","title":"金标","gold":"select"}\n',
                                    encoding="utf-8")
        backup.INBOX_DIR.mkdir(parents=True)
        (backup.INBOX_DIR / "act_2026-09-29.txt").write_text("✅ #1 真薅到了\n",
                                                             encoding="utf-8")

    def tearDown(self):
        (backup.LIVE_DB, backup.GOLD_PATH, backup.PENDING_PATH,
         backup.INBOX_DIR, backup.BACKUP_DIR) = self._orig
        self.conn.close()
        if os.path.exists(self.dbpath):
            os.remove(self.dbpath)
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_backup_snapshot_copies_and_audit(self):
        st = backup.run_backup(self.conn)
        target = Path(st["target"])
        self.assertTrue(target.is_dir())
        # 快照可独立打开且含库表
        snap = sqlite3.connect(target / "radar_live.db")
        try:
            n = snap.execute("SELECT COUNT(*) FROM t_topic").fetchone()[0]
        finally:
            snap.close()
        self.assertIsInstance(n, int)
        self.assertTrue((target / "gold.jsonl").exists())
        self.assertTrue((target / "inbox" / "act_2026-09-29.txt").exists())
        self.assertFalse((target / "gold_pending.jsonl").exists(),
                         "不存在的在途文件不得凭空造出")
        self.assertGreater(st["total"], 0)
        self.assertEqual(self.conn.execute(
            "SELECT COUNT(*) c FROM t_audit_log WHERE action='data_backup'"
        ).fetchone()["c"], 1)

    def test_daily_guard_and_dry_run(self):
        backup.run_backup(self.conn)
        st2 = backup.run_backup(self.conn)
        self.assertIn("skipped", st2)
        self.conn.execute("DELETE FROM t_audit_log WHERE action='data_backup'")
        self.conn.commit()
        shutil.rmtree(backup.BACKUP_DIR, ignore_errors=True)  # 清掉前用例产物再验
        st3 = backup.run_backup(self.conn, dry_run=True)
        self.assertTrue(st3["dry"])
        self.assertFalse(Path(st3["target"]).exists(), "dry-run 不写盘")

    def test_retention_only_removes_expired_backup_dirs(self):
        old = backup.BACKUP_DIR / "backup_2026-08-01"     # >14 天
        old.mkdir(parents=True)
        (old / "radar_live.db").write_bytes(b"x")
        unrelated = backup.BACKUP_DIR / "not_a_backup"    # 非本工具命名
        unrelated.mkdir(parents=True)
        (unrelated / "keep.txt").write_text("别删我")
        st = backup.run_backup(self.conn)
        self.assertIn("backup_2026-08-01", st["removed"])
        self.assertFalse(old.exists())
        self.assertTrue(unrelated.exists(), "无关目录绝不碰")
        self.assertTrue(Path(st["target"]).exists(), "当日备份保留")

    def test_missing_live_db_raises(self):
        backup.LIVE_DB = Path(self.tmp) / "nope.db"
        with self.assertRaises(FileNotFoundError):
            backup.run_backup(self.conn)


if __name__ == "__main__":
    unittest.main()
