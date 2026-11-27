"""
tests/test_receipt_loop.py — 四态回执闭环（2026-09-29 ADR 0009）回归

30 天清单第 1 项：极简行为账本 + Markdown 回执工程。锁五件事：
  ① 四态符号 → 事件映射：✅act / ❌claim_fail / 🚫inapplicable / 👀touch / 💾save
  ② 失败备注：❌ 行 #id 后第一个 | 前的自由文本随 reason 留痕（定向硬负样本燃料）；
     无备注行不会把标题误当备注
  ③ 行级幂等：重复扫描 / 加备注 / 改符号都不重复计分（前缀查重）
  ④ 榜面回执：_render_ledger 顶部有固定回执四态行；置顶段标题按实际条数
    （2026-10-06 修复 C：写 3 实际 1 的错例不得再发生）
  ⑤ interaction 事件表自洽：EVENT_TYPES/REWARD/POSITIVE/NEGATIVE 四集合一致，
     touch 无奖励语义（未观测 ≠ 负样本，2026-09-29 用户拍板）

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


def _mk_source(conn, name: str) -> int:
    cur = conn.execute(
        "INSERT INTO t_source (profile_id, name, biz_url, source_type,"
        " crawl_interval_minutes, priority, status)"
        " VALUES (?, ?, 'https://example.com', 'rss', 240, 5, 'ACTIVE')",
        (PROFILE_DEFAULT, name),
    )
    return cur.lastrowid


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


def _row(t_id: int, title: str) -> dict:
    return {"id": t_id, "title": title, "title_zh": None, "_mark": "✅", "_is_new": True}


class TestReceiptLoop(unittest.TestCase):
    def setUp(self):
        self.path = tempfile.mktemp(suffix=".db")
        init_db(self.path)
        self.conn = get_connection(self.path)
        self._orig_defaults = db.get_connection.__defaults__
        db.get_connection.__defaults__ = (self.path,)
        self.sid = _mk_source(self.conn, "测试信源R")
        self.t1 = _mk_topic(self.conn, "回执福利甲", self.sid)
        self.t2 = _mk_topic(self.conn, "回执福利乙", self.sid)
        self.conn.commit()
        self._orig_inbox_dir = act_inbox.INBOX_DIR
        self._tmp_inbox = Path(tempfile.mkdtemp(prefix="inbox_r_"))
        act_inbox.INBOX_DIR = self._tmp_inbox

    def tearDown(self):
        act_inbox.INBOX_DIR = self._orig_inbox_dir
        db.get_connection.__defaults__ = self._orig_defaults
        self.conn.close()

    # ---------- ① 四态符号映射 ----------

    def test_mark_events_mapping(self):
        self.assertEqual(act_inbox.MARK_EVENTS["✅"], "act")
        self.assertEqual(act_inbox.MARK_EVENTS["❌"], "claim_fail")
        self.assertEqual(act_inbox.MARK_EVENTS["🚫"], "inapplicable")
        self.assertEqual(act_inbox.MARK_EVENTS["👀"], "touch")
        self.assertEqual(act_inbox.MARK_EVENTS["💾"], "save")

    def test_interaction_event_sets_consistent(self):
        self.assertEqual(set(interaction.REWARD), set(interaction.EVENT_TYPES))
        self.assertNotIn("touch", interaction.NEGATIVE_EVENTS)  # 未观测不是负样本
        self.assertIn("claim_fail", interaction.NEGATIVE_EVENTS)
        self.assertIn("inapplicable", interaction.NEGATIVE_EVENTS)
        self.assertEqual(interaction.REWARD["touch"], 0.0)
        self.assertEqual(interaction.REWARD["claim_fail"], -1.0)

    # ---------- ② 解析：四态 + 备注 ----------

    def _rewrite(self, path, fn):
        lines = path.read_text(encoding="utf-8").splitlines()
        path.write_text("\n".join(fn(lines)) + "\n", encoding="utf-8")

    def test_parse_inapplicable_and_touch(self):
        act_inbox.write_inbox("2026-09-29", [_row(self.t1, "福利甲"), _row(self.t2, "福利乙")])
        p = act_inbox.inbox_path("2026-09-29")
        self._rewrite(p, lambda lines: [
            f"🚫{ln}" if ln.startswith(f"#{self.t1} |") else
            (f"👀{ln}" if ln.startswith(f"#{self.t2} |") else ln)
            for ln in lines])
        stats = act_inbox.parse_inbox(self.conn)
        self.assertEqual(stats["recorded"], 2)
        ev1 = self.conn.execute(
            "SELECT event_type FROM t_interaction WHERE topic_id=?", (self.t1,)
        ).fetchone()
        self.assertEqual(ev1["event_type"], "inapplicable")
        ev2 = self.conn.execute(
            "SELECT event_type FROM t_interaction WHERE topic_id=?", (self.t2,)
        ).fetchone()
        self.assertEqual(ev2["event_type"], "touch")

    def test_fail_note_captured(self):
        """❌#id 已领完 | … → claim_fail，原因随 reason 留痕（硬负样本燃料）。"""
        act_inbox.write_inbox("2026-09-29", [_row(self.t1, "福利甲")])
        p = act_inbox.inbox_path("2026-09-29")
        p.write_text(f"❌#{self.t1} 已领完 | 福利甲 | ✅\n", encoding="utf-8")
        stats = act_inbox.parse_inbox(self.conn)
        self.assertEqual(stats["recorded"], 1)
        ev = self.conn.execute(
            "SELECT event_type, reason FROM t_interaction WHERE topic_id=?", (self.t1,)
        ).fetchone()
        self.assertEqual(ev["event_type"], "claim_fail")
        self.assertTrue(str(ev["reason"]).endswith("|已领完"), ev["reason"])

    def test_plain_row_has_no_note(self):
        """无备注行不会把「标题 | 状态」误吞成备注（备注区间=#id 后第一个 | 前）。"""
        act_inbox.write_inbox("2026-09-29", [_row(self.t1, "福利甲")])
        p = act_inbox.inbox_path("2026-09-29")
        self._rewrite(p, lambda lines: [
            f"❌{ln}" if ln.startswith(f"#{self.t1} |") else ln for ln in lines])
        stats = act_inbox.parse_inbox(self.conn)
        self.assertEqual(stats["recorded"], 1)
        ev = self.conn.execute(
            "SELECT reason FROM t_interaction WHERE topic_id=?", (self.t1,)
        ).fetchone()
        self.assertEqual(ev["reason"], f"inbox:act_2026-09-29:{self.t1}")

    # ---------- ③ 行级幂等 ----------

    def test_idempotent_across_symbol_change(self):
        """落库后改符号（💾→✅）不重复计分——同一行只记一次。"""
        act_inbox.write_inbox("2026-09-29", [_row(self.t1, "福利甲")])
        p = act_inbox.inbox_path("2026-09-29")
        self._rewrite(p, lambda lines: [
            f"💾{ln}" if ln.startswith(f"#{self.t1} |") else ln for ln in lines])
        first = act_inbox.parse_inbox(self.conn)
        self.assertEqual(first["recorded"], 1)
        self._rewrite(p, lambda lines: [
            f"✅{ln}" if ln.startswith(f"#{self.t1} |") else ln for ln in lines])
        second = act_inbox.parse_inbox(self.conn)
        self.assertEqual(second["recorded"], 0)
        self.assertEqual(second["dup_skipped"], 1)
        n = self.conn.execute(
            "SELECT COUNT(*) n FROM t_interaction WHERE topic_id=?", (self.t1,)
        ).fetchone()["n"]
        self.assertEqual(n, 1)

    def test_idempotent_with_note_appended(self):
        """先无备注落库、再加备注重扫 → 前缀查重不重复。"""
        act_inbox.write_inbox("2026-09-29", [_row(self.t1, "福利甲")])
        p = act_inbox.inbox_path("2026-09-29")
        self._rewrite(p, lambda lines: [
            f"❌{ln}" if ln.startswith(f"#{self.t1} |") else ln for ln in lines])
        act_inbox.parse_inbox(self.conn)
        p.write_text(f"❌#{self.t1} 条件不符 | 福利甲 | ✅\n", encoding="utf-8")
        second = act_inbox.parse_inbox(self.conn)
        self.assertEqual(second["recorded"], 0)
        self.assertEqual(second["dup_skipped"], 1)
        n = self.conn.execute(
            "SELECT COUNT(*) n FROM t_interaction WHERE topic_id=?", (self.t1,)
        ).fetchone()["n"]
        self.assertEqual(n, 1)

    # ---------- ④ 榜面回执 ----------

    def test_render_ledger_receipt(self):
        t = {"id": self.t1, "title": "福利甲", "title_zh": "福利甲", "_mark": "✅",
             "_is_new": True, "_tier": "A"}
        lines = digest._render_ledger("2026-09-29", [t], [t], [], 0, 0, {}, {})
        text = "\n".join(lines)
        self.assertIn("回执四态", text)
        # 标题诚实（2026-10-06 修复 C）：置顶 1 条写 1，不再写死 3
        self.assertIn("今天先领这 1 个", text)
        for sym in ("✅", "❌", "🚫", "👀"):
            self.assertIn(sym, text)

    def test_receipt_line_constant_shared(self):
        for sym in ("✅", "❌", "🚫", "👀"):
            self.assertIn(sym, act_inbox.RECEIPT_LINE)
        self.assertIn("did N", act_inbox.RECEIPT_LINE)
        # 收件箱文件头带四态说明
        act_inbox.write_inbox("2026-09-29", [_row(self.t1, "福利甲")])
        text = act_inbox.inbox_path("2026-09-29").read_text(encoding="utf-8")
        self.assertIn("🚫=不适用", text)
        self.assertIn("👀=仅触达", text)


if __name__ == "__main__":
    unittest.main()
