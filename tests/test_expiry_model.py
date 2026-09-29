#!/usr/bin/env python3
"""
tests/test_expiry_model.py — 截止时间进数据模型（2026-09-28 第八轮）

锁定四条验收：
A. 相对词不再原样入库：富化写入路径把「3天」换算为绝对日期（ISO YYYY-MM-DD）
B. 写入守卫：welfare_expiry 只允许空或 ISO；散文/批注一律拒绝（防 #1285 复发）
C. 状态随时间迁移：welfare_expiry<今天 且 status=可领 → 已失效；幂等
D. 存量清洗：migrate.backfill_welfare_expiry 把相对词/散文换算为 ISO/置空；幂等

fixture 用 tempfile 文件库（同 test_welfare_enrich_verify 惯例）。
零依赖：仅标准库 unittest。
"""
from __future__ import annotations

import os
import sys
import tempfile
import unittest
from datetime import date, timedelta
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))

import db  # noqa: E402
import migrate  # noqa: E402
import welfare_enrich  # noqa: E402


def _conn():
    fd, path = tempfile.mkstemp(suffix=".db")
    os.close(fd)
    db.init_db(path)
    return db.get_connection(path), path


def _insert_topic(conn, welfare_expiry=None, welfare_status=None,
                  welfare_enriched_at=None,
                  created_at="2026-09-20T08:00:00.000Z"):
    cur = conn.execute(
        "INSERT INTO t_topic (profile_id, title, summary, circle_code, status,"
        " created_at, welfare_expiry, welfare_status, welfare_enriched_at)"
        " VALUES (?, '某羊毛', '摘要', 'default', 'ACTIVE', ?, ?, ?, ?)",
        (db.PROFILE_DEFAULT, created_at, welfare_expiry, welfare_status,
         welfare_enriched_at),
    )
    conn.commit()
    return cur.lastrowid


def _ex(expiry: str) -> dict:
    """最小富化抽取结果（write_enrichment 只消费 expiry/howto 两键）。"""
    return {"expiry": expiry, "howto": "领取链接: https://x.example/a",
            "codes": [], "links": [], "limitations": [], "claimed_out": False,
            "claimed_out_phrases": [], "has_valid_info": True, "has_claim_path": True}


class TestRelativeToAbsolute(unittest.TestCase):
    """验收 A：相对词不再原样入库——「3天」→ 绝对日期（富化日+N）"""

    BASE = date(2026, 9, 28)

    def test_normalize_three_days(self):
        self.assertEqual(
            welfare_enrich.normalize_welfare_expiry("3天", self.BASE), "2026-10-01")

    def test_extract_output_shape_converts(self):
        # 富化抽取的真实形态（extract_expiry 命中「3天内」）进写入层变 ISO
        ex = welfare_enrich.extract_welfare("注册送额度，3天内有效，先到先得。")
        self.assertEqual(ex["expiry"], "3天内")
        self.assertEqual(
            welfare_enrich._expiry_for_write(ex["expiry"], self.BASE), "2026-10-01")

    def test_write_path_stores_absolute_not_relative(self):
        # 真实写库路径：write_enrichment 落库 ISO，原文「3天」只留在 welfare_struct 留证
        conn, path = _conn()
        try:
            tid = _insert_topic(conn)
            expected = (welfare_enrich._cn_today() + timedelta(days=3)).isoformat()
            welfare_enrich.write_enrichment(conn, tid, "正文…3天", _ex("3天"), "可领")
            row = conn.execute(
                "SELECT welfare_expiry, welfare_status, welfare_struct"
                " FROM t_topic WHERE id=?", (tid,)).fetchone()
            self.assertEqual(row["welfare_expiry"], expected)
            self.assertNotEqual(row["welfare_expiry"], "3天", "相对词不得原样入库")
            self.assertIn("3天", row["welfare_struct"], "原文证据保留在 struct")
        finally:
            conn.close()
            if os.path.exists(path):
                os.remove(path)

    def test_write_path_rejects_prose_to_null(self):
        # 散文/批注（#1285 形态）在写入层置 NULL，绝不原样入库
        conn, path = _conn()
        try:
            tid = _insert_topic(conn)
            ann = "领取后1年有效（无全局截止，2026-09-27 官方页核验）"
            welfare_enrich.write_enrichment(conn, tid, "正文", _ex(ann), "可领")
            row = conn.execute(
                "SELECT welfare_expiry FROM t_topic WHERE id=?", (tid,)).fetchone()
            self.assertIsNone(row["welfare_expiry"])
        finally:
            conn.close()
            if os.path.exists(path):
                os.remove(path)


class TestExpiryGuard(unittest.TestCase):
    """验收 B：welfare_expiry 只允许空或 ISO；散文/批注一律拒绝"""

    def test_guard_accepts_empty_and_iso(self):
        self.assertIsNone(welfare_enrich.ensure_iso_expiry(None))
        self.assertIsNone(welfare_enrich.ensure_iso_expiry("  "))
        self.assertEqual(welfare_enrich.ensure_iso_expiry("2026-09-30"), "2026-09-30")

    def test_guard_rejects_prose_and_bad_dates(self):
        for raw in ("3天", "截止至2025年2月", "随时可领",
                    "领取后1年有效（无全局截止，2026-09-27 官方页核验）",
                    "2026-13-99"):
            with self.assertRaises(ValueError, msg=raw):
                welfare_enrich.ensure_iso_expiry(raw)

    def test_verify_rejects_prose_expiry_whole_call(self):
        # 核验通道与 welfare_status 枚举拒绝同口径：整单拒绝，零写入、零留痕
        conn, path = _conn()
        try:
            tid = _insert_topic(conn, welfare_status="可领")
            res = welfare_enrich.apply_verification(
                conn, tid,
                {"welfare_expiry": "领取后1年有效（无全局截止，2026-09-27 官方页核验）"},
                note="核验批注混入")
            self.assertFalse(res["ok"])
            self.assertIn("welfare_expiry", res["reason"])
            row = conn.execute(
                "SELECT welfare_expiry, welfare_status, last_verified_at"
                " FROM t_topic WHERE id=?", (tid,)).fetchone()
            self.assertIsNone(row["welfare_expiry"], "散文截止不落库")
            self.assertEqual(row["welfare_status"], "可领", "拒绝时不得写任何字段")
            self.assertIsNone(row["last_verified_at"], "拒绝时不更新真值锚")
            n = conn.execute(
                "SELECT COUNT(*) c FROM t_audit_log WHERE action='verify_diff'"
            ).fetchone()["c"]
            self.assertEqual(n, 0)
        finally:
            conn.close()
            if os.path.exists(path):
                os.remove(path)

    def test_verify_accepts_iso_expiry(self):
        conn, path = _conn()
        try:
            tid = _insert_topic(conn, welfare_status="可领")
            res = welfare_enrich.apply_verification(
                conn, tid, {"welfare_expiry": "2026-10-15"}, note="实证在期")
            self.assertTrue(res["ok"])
            self.assertEqual(res["changed"], ["welfare_expiry"])
        finally:
            conn.close()
            if os.path.exists(path):
                os.remove(path)


class TestStatusMigration(unittest.TestCase):
    """验收 C：welfare_expiry<今天 且 status=可领 → 已失效；幂等"""

    TODAY = "2026-09-28"

    def _scenario(self, conn):
        return {
            "past": _insert_topic(conn, welfare_expiry="2026-09-01",
                                  welfare_status="可领"),
            "future": _insert_topic(conn, welfare_expiry="2026-10-31",
                                    welfare_status="可领"),
            "already_dead": _insert_topic(conn, welfare_expiry="2026-09-01",
                                          welfare_status="已失效"),
            "no_status": _insert_topic(conn, welfare_expiry="2026-09-01",
                                       welfare_status=None),
            "relative": _insert_topic(conn, welfare_expiry="3天",
                                      welfare_status="可领"),
            "empty": _insert_topic(conn, welfare_expiry=None,
                                   welfare_status="可领"),
        }

    def test_migrates_only_claimable_past_iso(self):
        conn, path = _conn()
        try:
            ids = self._scenario(conn)
            n = welfare_enrich.migrate_expired_status(conn, today=self.TODAY)
            self.assertEqual(n, 1, "只迁「可领+已过 ISO 截止」一条")
            st = {k: conn.execute(
                "SELECT welfare_status FROM t_topic WHERE id=?",
                (tid,)).fetchone()["welfare_status"] for k, tid in ids.items()}
            self.assertEqual(st["past"], "已失效")
            self.assertEqual(st["future"], "可领", "未到期不动")
            self.assertEqual(st["already_dead"], "已失效", "死态不重写")
            self.assertIsNone(st["no_status"], "非「可领」态不动")
            self.assertEqual(st["relative"], "可领", "非 ISO 值不比（回填层职责）")
            self.assertEqual(st["empty"], "可领", "空截止不动")
        finally:
            conn.close()
            if os.path.exists(path):
                os.remove(path)

    def test_idempotent_rerun_zero_change(self):
        conn, path = _conn()
        try:
            ids = self._scenario(conn)
            self.assertEqual(
                welfare_enrich.migrate_expired_status(conn, today=self.TODAY), 1)
            self.assertEqual(
                welfare_enrich.migrate_expired_status(conn, today=self.TODAY), 0,
                "重跑零变更（幂等）")
            st = {k: conn.execute(
                "SELECT welfare_status FROM t_topic WHERE id=?",
                (tid,)).fetchone()["welfare_status"] for k, tid in ids.items()}
            self.assertEqual(st["past"], "已失效")
            self.assertEqual(st["already_dead"], "已失效", "原本已失效保持不变")
            self.assertEqual(st["future"], "可领", "重跑不得误伤未到期")
            self.assertEqual(st["empty"], "可领")
        finally:
            conn.close()
            if os.path.exists(path):
                os.remove(path)


class TestLegacyBackfill(unittest.TestCase):
    """验收 D：存量清洗注册进 migrate——相对词/散文 → ISO/NULL，幂等"""

    def test_registered_in_migrate(self):
        self.assertTrue(callable(getattr(migrate, "backfill_welfare_expiry", None)),
                        "存量清洗必须注册在 scripts/migrate.py（验收 D）")

    def test_backfill_converts_relative_prose_and_nulls_annotations(self):
        # 样本取自活库真实形态：#204「3天」/#425「截止时间：2026年9月30日」/
        # #149「过期时间 9月6日」/#1285 批注/#1072 垃圾数字
        conn, path = _conn()
        try:
            t_rel = _insert_topic(conn, welfare_expiry="3天",
                                  welfare_enriched_at="2026-09-25T05:39:11Z")
            t_abs = _insert_topic(conn, welfare_expiry="截止时间：2026年9月30日",
                                  welfare_enriched_at="2026-09-25T16:33:53Z")
            t_md = _insert_topic(conn, welfare_expiry="过期时间 9月6日",
                                 welfare_enriched_at="2026-09-25T16:35:16Z")
            t_ann = _insert_topic(
                conn,
                welfare_expiry="领取后1年有效（无全局截止，2026-09-27 官方页核验）")
            t_garbage = _insert_topic(conn, welfare_expiry="1723/48/61")
            t_iso = _insert_topic(conn, welfare_expiry="2026-09-01")

            res = migrate.backfill_welfare_expiry(conn)
            self.assertEqual(res["converted"][str(t_rel)]["iso"], "2026-09-28",
                             "「3天」= 富化日 2026-09-25 + 3")
            self.assertEqual(res["converted"][str(t_rel)]["base"], "2026-09-25")
            self.assertEqual(res["converted"][str(t_abs)]["iso"], "2026-09-30")
            self.assertEqual(res["converted"][str(t_md)]["iso"], "2026-09-06")
            self.assertIn(str(t_ann), res["nulled"], "#1285 批注置 NULL 不猜")
            self.assertIn(str(t_garbage), res["nulled"])
            self.assertNotIn(str(t_iso), res["converted"], "ISO 行幂等跳过")
            row = conn.execute("SELECT welfare_expiry FROM t_topic WHERE id=?",
                               (t_iso,)).fetchone()
            self.assertEqual(row["welfare_expiry"], "2026-09-01")

            row = conn.execute("SELECT welfare_expiry FROM t_topic WHERE id=?",
                               (t_rel,)).fetchone()
            self.assertEqual(row["welfare_expiry"], "2026-09-28", "换算真实落库")

            # 幂等：重跑零变更
            res2 = migrate.backfill_welfare_expiry(conn)
            self.assertEqual(res2["converted"], {})
            self.assertEqual(res2["nulled"], {})

            # 审计留痕：raw→iso/NULL 可回溯
            n = conn.execute(
                "SELECT COUNT(*) c FROM t_audit_log WHERE"
                " action='backfill_welfare_expiry'").fetchone()["c"]
            self.assertEqual(n, 1)
        finally:
            conn.close()
            if os.path.exists(path):
                os.remove(path)


if __name__ == "__main__":
    unittest.main()
