#!/usr/bin/env python3
"""
tests/test_welfare_enrich_verify.py — 真值核验差分回填回归（spec 2026-09-26 R10/R11）

锁定三态（spec R-11 验收）：
- 核验不了（unverified/空 observed）→ 零写入：福利字段不动、last_verified_at 不动，
  仅 t_audit_log 留痕 verify_unverified（SKILL.md 真值核验契约③：不许凭空打标）
- 有结论无变化 → welfare 字段零写入，last_verified_at 更新（核验动作即真值锚）
- 有结论有变化 → 变化字段 UPDATE + verify_diff 留痕 + 结论映射 feedback 飞轮
  （审查 P1-1：已失效→负反馈沉底；有用→正反馈提权）
- welfare_status 枚举拒绝自由文本（审查 P1-4：护住 select_welfare_topics 的
  '%失效%' 过滤口径）

fixture 用 tempfile 文件库（审查 P0-1）。零依赖：仅标准库 unittest。
"""
from __future__ import annotations

import os
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))

import db  # noqa: E402
import welfare_enrich  # noqa: E402


def _conn():
    fd, path = tempfile.mkstemp(suffix=".db")
    os.close(fd)
    db.init_db(path)
    return db.get_connection(path), path


class TestApplyVerification(unittest.TestCase):
    def setUp(self):
        self.conn, self.path = _conn()
        cur = self.conn.execute(
            "INSERT INTO t_topic (profile_id, title, summary, circle_code, status,"
            " discovery_channel, applicable_profiles, est_value_cny, welfare_status,"
            " created_at)"
            " VALUES (?, '某羊毛活动', '摘要', 'default', 'ACTIVE', 'user_reported',"
            " '[\"default\"],', 100.0, '可领', strftime('%Y-%m-%dT%H:%M:%fZ','now'))",
            (db.PROFILE_DEFAULT,),
        )
        self.tid = cur.lastrowid
        self.conn.commit()

    def tearDown(self):
        self.conn.close()
        if os.path.exists(self.path):
            os.remove(self.path)

    def _row(self):
        return self.conn.execute(
            "SELECT welfare_status, welfare_expiry, est_value_cny, last_verified_at"
            " FROM t_topic WHERE id=?", (self.tid,)).fetchone()

    def _audit_count(self, action):
        return self.conn.execute(
            "SELECT COUNT(*) c FROM t_audit_log WHERE action=?", (action,)).fetchone()["c"]

    def test_unverified_writes_nothing(self):
        res = welfare_enrich.apply_verification(self.conn, self.tid,
                                                {"unverified": True}, note="页面 404")
        self.assertTrue(res["unverified"])
        r = self._row()
        self.assertIsNone(r["last_verified_at"], "核验不了不许碰真值锚")
        self.assertEqual(r["welfare_status"], "可领")
        self.assertEqual(self._audit_count("verify_unverified"), 1)
        self.assertEqual(self._audit_count("verify_diff"), 0)

    def test_empty_observed_is_unverified(self):
        res = welfare_enrich.apply_verification(self.conn, self.tid, None)
        self.assertTrue(res["unverified"])

    def test_no_change_only_updates_anchor(self):
        res = welfare_enrich.apply_verification(self.conn, self.tid,
                                                {"welfare_status": "可领"}, note="实证在期")
        self.assertEqual(res["changed"], [])
        r = self._row()
        self.assertIsNotNone(r["last_verified_at"], "核验动作本身即真值锚")
        self.assertEqual(r["welfare_status"], "可领", "无变化：welfare 字段零写入")
        self.assertEqual(self._audit_count("verify_diff"), 1)

    def test_change_updates_and_feeds_back(self):
        res = welfare_enrich.apply_verification(self.conn, self.tid,
                                                {"welfare_status": "已领完"}, note="已被领完")
        self.assertEqual(res["changed"], ["welfare_status"])
        self.assertEqual(res["feedback"], "已失效")
        # 死态终值 = feedback 引擎的规范死标"已失效"（#672 沉底机制复用）：
        # 观测值"已领完"进 verify_diff 留痕，飞轮的规范写覆盖字段终值
        r = self._row()
        self.assertEqual(r["welfare_status"], "已失效")
        fb = self.conn.execute(
            "SELECT feedback FROM t_feedback WHERE topic_id=?", (self.tid,)).fetchone()
        self.assertIsNotNone(fb, "核验结论必须进反馈飞轮（审查 P1-1）")
        self.assertEqual(fb["feedback"], "已失效")
        audit = self.conn.execute(
            "SELECT detail FROM t_audit_log WHERE action='verify_diff' ORDER BY id DESC LIMIT 1"
        ).fetchone()
        self.assertIn("已领完", audit["detail"], "观测原值留痕不丢")

    def test_positive_feedback_on_confirm(self):
        res = welfare_enrich.apply_verification(self.conn, self.tid,
                                                {"welfare_status": "可领",
                                                 "welfare_expiry": "2026-10-01"},
                                                note="路径实证在期")
        self.assertEqual(res["feedback"], "有用")
        self.assertEqual(res["changed"], ["welfare_expiry"])

    def test_status_enum_rejects_free_text(self):
        res = welfare_enrich.apply_verification(self.conn, self.tid,
                                                {"welfare_status": "随便写的"})
        self.assertFalse(res["ok"])
        self.assertEqual(self._row()["welfare_status"], "可领", "非法枚举不落库")

    def test_value_cny_coerced_and_diffed(self):
        res = welfare_enrich.apply_verification(self.conn, self.tid,
                                                {"est_value_cny": "200"}, note="额度翻倍")
        self.assertEqual(res["changed"], ["est_value_cny"])
        self.assertEqual(self._row()["est_value_cny"], 200.0)

    def test_topic_not_found(self):
        res = welfare_enrich.apply_verification(self.conn, 99999, {"welfare_status": "可领"})
        self.assertFalse(res["ok"])


if __name__ == "__main__":
    unittest.main()
