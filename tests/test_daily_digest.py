"""羊毛日报（generate_daily，2026-09-30 用户标准）测试。

用户标准（原话口径）：总榜=多次全流程跑出来的累计资产；日报=「集中在这一天
所发生的事情，找到这一天出现的信息——很多论坛今天发了什么羊毛就拿出来；
没有的话，就直接诚实给我报告」。锁定行为：
  ① 当日窗口：created_at 落在 CN 日界窗口（day_window）内的话题才进日报，
    旧存货不再每天重复端上来；
  ② 空日诚实：无新羊毛时文件明说「今天没有新羊毛」，不出置顶席；
  ③ 按信源分组：有 rel 的话题归入供证信源组，无 rel 的归「手动投喂」；
  ④ act 记账锚随日报：save_ledger_history / 动作收件箱行序 = 日报表行序
    （did N = 日报第 N 行）；
  ⑤ 总榜纯视图：generate_ledger 同日刷新不再覆盖 history/收件箱记账锚。
"""
from __future__ import annotations

import os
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

DATE = "2026-10-01"
# date_str=2026-10-01 → CN 窗口 [2026-09-30T16:00, 2026-10-01T16:00) UTC
TODAY_TS = "2026-09-30T17:30:00.000Z"
OLD_TS = "2026-09-28T10:00:00.000Z"


class TestDailyDigest(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.mkdtemp(prefix="daily_digest_db_")
        self.path = os.path.join(self.tmpdir, "daily_test.db")
        init_db(self.path)
        self.conn = get_connection(self.path)
        # generate_daily 内部 get_connection() 无参 → patch 默认参数指向 temp 库
        # （否则会连到真实 radar_live.db；tests/test_ledger_admission.py 同款防护）
        self._orig_defaults = db.get_connection.__defaults__
        db.get_connection.__defaults__ = (self.path,)
        # 判定前移（ADR 0013）会调真 DeepSeek API——测试必须密闭
        self._had_key = os.environ.pop("DEEPSEEK_API_KEY", None)
        self._orig_report_dir = digest.REPORT_DIR
        digest.REPORT_DIR = Path(tempfile.mkdtemp(prefix="daily_report_"))
        self._orig_inbox_dir = act_inbox.INBOX_DIR
        act_inbox.INBOX_DIR = Path(tempfile.mkdtemp(prefix="daily_inbox_"))

    def tearDown(self):
        db.get_connection.__defaults__ = self._orig_defaults
        self.conn.close()
        digest.REPORT_DIR = self._orig_report_dir
        act_inbox.INBOX_DIR = self._orig_inbox_dir
        if self._had_key is not None:
            os.environ["DEEPSEEK_API_KEY"] = self._had_key

    def _mk_source(self, name: str) -> int:
        cur = self.conn.execute(
            "INSERT INTO t_source (profile_id, name, biz_url, source_type,"
            " crawl_interval_minutes, priority, status)"
            " VALUES (?, ?, 'https://example.com', 'rss', 240, 5, 'ACTIVE')",
            (PROFILE_DEFAULT, name),
        )
        return cur.lastrowid

    def _mk_topic(self, title: str, created_at: str,
                  source_id: int | None = None) -> int:
        cur = self.conn.execute(
            "INSERT INTO t_topic (profile_id, title, summary, circle_code, status,"
            " discovery_channel, applicable_profiles, ai_vendor_welfare_type,"
            " welfare_howto, reference_url, created_at)"
            " VALUES (?, ?, '云厂商活动页说明：登录控制台领取算力券', 'default', 'ACTIVE',"
            " 'user_reported', '[\"default\"]', '免费额度', '打开活动页→点领取', ?, ?)",
            (PROFILE_DEFAULT, title, f"https://act.example.cn/{abs(hash(title)) % 99999}",
             created_at),
        )
        if source_id is not None:
            raw = self.conn.execute(
                "INSERT INTO t_raw_item (profile_id, source_id, content_hash, title,"
                " raw_content, fetched_at) VALUES (?, ?, ?, ?, '内容', ?)",
                (PROFILE_DEFAULT, source_id, f"hash{title}{source_id}", title, created_at),
            )
            self.conn.execute(
                "INSERT INTO t_topic_source_rel (topic_id, raw_item_id, source_id)"
                " VALUES (?, ?, ?)",
                (cur.lastrowid, raw.lastrowid, source_id),
            )
        return cur.lastrowid

    def test_daily_only_today(self):
        """① 当日窗口：旧存货不进日报，今天的照端。"""
        new_id = self._mk_topic("云平台A免费领 3000 万 Token 算力", TODAY_TS)
        old_id = self._mk_topic("云平台B免费领 3000 万 Token 算力", OLD_TS)
        self.conn.commit()
        out = digest.generate_daily(date_str=DATE)
        text = Path(out).read_text(encoding="utf-8")
        self.assertIn(f"#{new_id}", text)
        self.assertNotIn(f"#{old_id}", text)
        self.assertIn("今天先看这 3 个", text)
        self.assertIn("今天新羊毛", text)

    def test_empty_day_honest(self):
        """② 空日诚实：明说没有新羊毛，不拿存货凑数。"""
        old_id = self._mk_topic("云平台B免费领 3000 万 Token 算力", OLD_TS)
        self.conn.commit()
        out = digest.generate_daily(date_str=DATE)
        text = Path(out).read_text(encoding="utf-8")
        self.assertIn("今天没有新羊毛", text)
        self.assertNotIn("今天先看这 3 个", text)
        self.assertNotIn(f"#{old_id}", text)

    def test_group_by_source(self):
        """③ 按信源分组：有 rel 归信源组，无 rel 归手动投喂。"""
        sid = self._mk_source("测试论坛A")
        self._mk_topic("云平台A免费领 3000 万 Token 算力", TODAY_TS, source_id=sid)
        self._mk_topic("云平台C免费领 5000 万 Token 算力", TODAY_TS)
        self.conn.commit()
        out = digest.generate_daily(date_str=DATE)
        text = Path(out).read_text(encoding="utf-8")
        self.assertIn("### 测试论坛A（1 条）", text)
        self.assertIn("### 手动投喂（1 条）", text)

    def test_did_and_inbox_follow_daily(self):
        """④ act 记账锚随日报：did N / 收件箱行序 = 日报表行序。"""
        sid = self._mk_source("测试论坛A")
        t1 = self._mk_topic("云平台A免费领 3000 万 Token 算力", TODAY_TS, source_id=sid)
        t2 = self._mk_topic("云平台C免费领 5000 万 Token 算力", TODAY_TS, source_id=sid)
        self.conn.commit()
        digest.generate_daily(date_str=DATE)
        res = digest.record_did("main", 1, DATE)
        self.assertEqual(res["topic_id"], t1)
        inbox = (act_inbox.INBOX_DIR / f"act_{DATE}.txt").read_text(encoding="utf-8")
        self.assertIn(f"#{t1} |", inbox)
        self.assertIn(f"#{t2} |", inbox)
        self.assertLess(inbox.index(f"#{t1} |"), inbox.index(f"#{t2} |"))

    def test_board_does_not_clobber_daily_anchor(self):
        """⑤ 总榜纯视图：同日刷新不覆盖日报的 history/收件箱记账锚。"""
        sid = self._mk_source("测试论坛A")
        t1 = self._mk_topic("云平台A免费领 3000 万 Token 算力", TODAY_TS, source_id=sid)
        self._mk_topic("云平台B免费领 3000 万 Token 算力", OLD_TS, source_id=sid)
        self.conn.commit()
        digest.generate_daily(date_str=DATE)
        digest.generate_ledger(date_str=DATE)
        hist = digest._load_history(self.conn).get(DATE, {}).get("main", {})
        self.assertEqual(hist.get("topic_ids"), [t1])
        self.assertTrue((digest.REPORT_DIR / f"羊毛总榜_{DATE}.md").exists())
        self.assertTrue((digest.REPORT_DIR / f"羊毛日报_{DATE}.md").exists())


if __name__ == "__main__":
    unittest.main()
