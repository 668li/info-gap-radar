"""
tests/test_act_loop.py — act 破零装置（2026-09-29 P0）全链路回归

判决来源（2026-09-29 三镜头对抗审查会合点）：act=0 是唯一硬指标的零。
探索证实 act 机制是三处断链叠加的死链：generate_ledger 不写 digest_history、
渲染把 topic id 当 --did 序号、record_event 丢 reason。本文件锁断链修复：

  ① generate_ledger 落 history（ledger→save_ledger_history）→ record_did 全链路
     「主榜行号 → t_interaction act 落库」
  ② record_event 的 reason 真正落库（旧实现静默丢失）
  ③ 动作收件箱：write_inbox 行格式 / parse_inbox 标记解析（四态回执 ✅/❌/🚫/👀/💾，ADR 0009）
  ④ 收件箱幂等：同一行重复解析只记一次（reason 查重）
  ⑤ 收件箱乱行容错：坏 topic id / 纯 emoji 行 / 无 #id 行不中断不误记

零依赖：仅标准库 unittest；DB 用临时库，绝不碰 radar_live.db。
"""
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))

from db import init_db, get_connection, PROFILE_DEFAULT  # noqa: E402
import db  # noqa: E402
import digest  # noqa: E402
import act_inbox  # noqa: E402
import interaction  # noqa: E402


def _mk_topic(conn, title: str, source_id: int) -> int:
    cur = conn.execute(
        "INSERT INTO t_topic (profile_id, title, summary, circle_code, status,"
        " discovery_channel, applicable_profiles, created_at)"
        " VALUES (?, ?, '摘要', 'default', 'ACTIVE', 'user_reported', '[\"default\"]',"
        " strftime('%Y-%m-%dT%H:%M:%fZ','now'))",
        (PROFILE_DEFAULT, title),
    )
    raw = conn.execute(
        "INSERT INTO t_raw_item (profile_id, source_id, content_hash, title, raw_content,"
        " fetched_at) VALUES (?, ?, ?, ?, '内容', strftime('%Y-%m-%dT%H:%M:%fZ','now'))",
        (PROFILE_DEFAULT, source_id, f"hash{title}{source_id}", title),
    )
    conn.execute(
        "INSERT INTO t_topic_source_rel (topic_id, raw_item_id, source_id) VALUES (?, ?, ?)",
        (cur.lastrowid, raw.lastrowid, source_id),
    )
    return cur.lastrowid


def _mk_source(conn, name: str) -> int:
    cur = conn.execute(
        "INSERT INTO t_source (profile_id, name, biz_url, source_type,"
        " crawl_interval_minutes, priority, status)"
        " VALUES (?, ?, 'https://example.com', 'rss', 240, 5, 'ACTIVE')",
        (PROFILE_DEFAULT, name),
    )
    return cur.lastrowid


def _row(t_id: int, title: str) -> dict:
    """主榜条目 dict（generate_ledger 传给收件箱/历史的最小形态）。"""
    return {"id": t_id, "title": title, "title_zh": None, "_mark": "✅", "_is_new": True}


class TestActLoop(unittest.TestCase):
    def setUp(self):
        self.path = tempfile.mktemp(suffix=".db")
        init_db(self.path)
        self.conn = get_connection(self.path)
        self._orig_defaults = db.get_connection.__defaults__
        db.get_connection.__defaults__ = (self.path,)
        self.sid = _mk_source(self.conn, "测试信源A")
        self.t1 = _mk_topic(self.conn, "可行动福利甲", self.sid)
        self.t2 = _mk_topic(self.conn, "可行动福利乙", self.sid)
        self.t3 = _mk_topic(self.conn, "可行动福利丙", self.sid)
        self.conn.commit()
        # 重定向收件箱目录到临时区（不碰真实 data/inbox）
        self._orig_inbox_dir = act_inbox.INBOX_DIR
        self._tmp_inbox = Path(tempfile.mkdtemp(prefix="inbox_"))
        act_inbox.INBOX_DIR = self._tmp_inbox

    def tearDown(self):
        act_inbox.INBOX_DIR = self._orig_inbox_dir
        db.get_connection.__defaults__ = self._orig_defaults
        self.conn.close()

    # ---------- 断链①：ledger → history → record_did ----------

    def test_ledger_history_enables_did(self):
        """generate_ledger 落 main 席位后，record_did(主榜行号) 全链路落 act。"""
        main_rows = [_row(self.t1, "福利甲"), _row(self.t2, "福利乙")]
        digest.save_ledger_history(self.conn, "2026-09-29", main_rows)
        res = digest.record_did("main", 2, date_str="2026-09-29")
        self.assertEqual(res["topic_id"], self.t2)
        row = self.conn.execute(
            "SELECT event_type, reason FROM t_interaction WHERE topic_id=?", (self.t2,)
        ).fetchone()
        self.assertEqual(row["event_type"], "act")
        self.assertIn("digest:2026-09-29:main#2", row["reason"] or "")

    def test_ledger_history_roundtrip_shape(self):
        """history 与旧四席同构：topic_ids + titles，record_did 的标题取自同序 titles。"""
        main_rows = [_row(self.t1, "福利甲"), _row(self.t2, "福利乙")]
        digest.save_ledger_history(self.conn, "2026-09-29", main_rows)
        history = digest._load_history(self.conn)
        entry = history["2026-09-29"]["main"]
        self.assertEqual(entry["topic_ids"], [self.t1, self.t2])
        self.assertEqual(entry["titles"], ["福利甲", "福利乙"])

    def test_did_out_of_range_still_rejected(self):
        """行号超界保持拒绝（映射语义修复不放松校验）。"""
        digest.save_ledger_history(self.conn, "2026-09-29", [_row(self.t1, "福利甲")])
        with self.assertRaises(ValueError):
            digest.record_did("main", 2, date_str="2026-09-29")

    # ---------- 断链③：reason 落库 ----------

    def test_record_event_persists_reason(self):
        """record_event 的 reason 真正落库（旧实现接受参数但 INSERT 不写）。"""
        interaction.record_event(self.conn, self.t1, "act", reason="unittest:reason-x")
        row = self.conn.execute(
            "SELECT reason FROM t_interaction WHERE topic_id=?", (self.t1,)
        ).fetchone()
        self.assertEqual(row["reason"], "unittest:reason-x")

    # ---------- 动作收件箱 ----------

    def test_write_inbox_line_format(self):
        n = act_inbox.write_inbox("2026-09-29", [_row(self.t1, "福利甲"), _row(self.t2, "福利乙")])
        self.assertEqual(n, 2)
        text = (act_inbox.inbox_path("2026-09-29")).read_text(encoding="utf-8")
        self.assertIn(f"#{self.t1} | 福利甲 | ✅", text)
        self.assertIn(f"#{self.t2} | 福利乙 | ✅", text)

    def test_parse_inbox_records_marks(self):
        act_inbox.write_inbox("2026-09-29", [_row(self.t1, "福利甲"), _row(self.t2, "福利乙")])
        p = act_inbox.inbox_path("2026-09-29")
        lines = p.read_text(encoding="utf-8").splitlines()
        out = []
        for ln in lines:
            if ln.startswith(f"#{self.t1} |"):
                out.append(f"✅{ln}")
            elif ln.startswith(f"#{self.t2} |"):
                out.append(f"❌{ln}")
            else:
                out.append(ln)
        p.write_text("\n".join(out) + "\n", encoding="utf-8")

        stats = act_inbox.parse_inbox(self.conn)
        self.assertEqual(stats["recorded"], 2)
        ev = dict(self.conn.execute(
            "SELECT event_type, reason FROM t_interaction WHERE topic_id=?", (self.t1,)
        ).fetchone())
        self.assertEqual(ev["event_type"], "act")
        # ADR 0009：幂等键改行级（reason 不带 event 段）；❌ 由 dismiss 改判 claim_fail
        self.assertEqual(ev["reason"], f"inbox:act_2026-09-29:{self.t1}")
        ev2 = self.conn.execute(
            "SELECT event_type FROM t_interaction WHERE topic_id=?", (self.t2,)
        ).fetchone()
        self.assertEqual(ev2["event_type"], "claim_fail")

    def test_parse_inbox_idempotent(self):
        """同一行重复解析只记一次（reason 查重）——心跳 8 轮/天不重复计分。"""
        act_inbox.write_inbox("2026-09-29", [_row(self.t1, "福利甲")])
        p = act_inbox.inbox_path("2026-09-29")
        lines = p.read_text(encoding="utf-8").splitlines()
        p.write_text("\n".join(f"💾{ln}" if ln.startswith(f"#{self.t1} |") else ln
                               for ln in lines) + "\n", encoding="utf-8")
        first = act_inbox.parse_inbox(self.conn)
        second = act_inbox.parse_inbox(self.conn)
        self.assertEqual(first["recorded"], 1)
        self.assertEqual(second["recorded"], 0)
        self.assertEqual(second["dup_skipped"], 1)
        n = self.conn.execute(
            "SELECT COUNT(*) n FROM t_interaction WHERE topic_id=?", (self.t1,)
        ).fetchone()["n"]
        self.assertEqual(n, 1)

    def test_parse_inbox_tolerates_bad_lines(self):
        """乱行容错：坏 topic / 无 id / 纯 emoji 不中断、不误记。"""
        act_inbox.write_inbox("2026-09-29", [_row(self.t1, "福利甲")])
        p = act_inbox.inbox_path("2026-09-29")
        lines = p.read_text(encoding="utf-8").splitlines()
        lines += ["✅", "❌ 随手写的没有id", "✅#999999 | 不存在的话题 | ⏳"]
        p.write_text("\n".join(lines) + "\n", encoding="utf-8")
        stats = act_inbox.parse_inbox(self.conn)
        self.assertEqual(stats["bad"], 3)
        self.assertEqual(stats["recorded"], 0)

    def test_parse_inbox_missing_dir(self):
        """收件箱目录不存在（首跑/清理后）安全返回零统计。"""
        act_inbox.INBOX_DIR = self._tmp_inbox / "not_exist"
        try:
            stats = act_inbox.parse_inbox(self.conn)
            self.assertEqual(stats["files"], 0)
            self.assertEqual(stats["recorded"], 0)
        finally:
            act_inbox.INBOX_DIR = self._tmp_inbox


if __name__ == "__main__":
    unittest.main()
