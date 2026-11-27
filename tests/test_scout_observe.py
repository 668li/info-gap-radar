"""
tests/test_scout_observe.py — S5 晋升观察闸（source_health.scout_observe）回归

背景（2026-10-05 信源利用不均诊断修复#4）：熔断四信号抓不住「天天有新条目但
零话题价值」的灌水形态——#1161 GNews·奖学金订阅(scout) 3 天 130 条、118 条
终态不可关联仍 ACTIVE。本闸：scout/discovered 晋升源前 50 条关联率 <10% →
间隔降到 1440 并同步 base_interval 锚。

锁六件事：
  ① scout 源灌水（0% 关联）→ 降频 1440 + 锚同步 + SCOUT_DEMOTE_ACTION 留痕
  ② 关联率达标（≥10%）→ 不动
  ③ 样本不足 50 条 → 不判
  ④ 非 scout/discovered 渠道 → 不在管辖
  ⑤ 已到 1440 且锚已同步 → 幂等零改写
  ⑥ run() 集成：dry_run 列出但不写库；apply 真写

零依赖：仅标准库 unittest；DB 用临时库，绝不碰 radar_live.db。
"""
import json
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))

from db import init_db, get_connection, PROFILE_DEFAULT  # noqa: E402
import source_health  # noqa: E402


def _iso(dt: datetime) -> str:
    return dt.strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def _days_ago(n: float) -> datetime:
    return datetime.now(timezone.utc) - timedelta(days=n)


class ScoutObserveBase(unittest.TestCase):
    def setUp(self):
        self.path = tempfile.mktemp(suffix=".db")
        init_db(self.path)
        self.conn = get_connection(self.path)

    def tearDown(self):
        self.conn.close()

    def _mk_source(self, name: str, channel_type: str = "scout",
                   interval: int = 120, extra_config: str | None = None) -> int:
        cur = self.conn.execute(
            """INSERT INTO t_source (profile_id, name, biz_url, source_type,
                   crawl_interval_minutes, priority, status, keyword_filter,
                   consecutive_fail_count, extra_config, channel_type, created_at)
               VALUES (?, ?, ?, 'RSS', ?, 5, 'ACTIVE', ?, 0, ?, ?, ?)""",
            (PROFILE_DEFAULT, name, f"https://example.com/{name}", interval,
             "奖学金,助学金", extra_config, channel_type,
             _iso(_days_ago(3))))
        self.conn.commit()
        return cur.lastrowid

    def _mk_raw(self, source_id: int, seq: int, days_ago: float = 1.0) -> int:
        h = f"hash-{source_id}-{seq}-{datetime.now(timezone.utc).timestamp()}"
        cur = self.conn.execute(
            """INSERT INTO t_raw_item (profile_id, source_id, content_hash, title,
                   raw_content, fetched_at) VALUES (?, ?, ?, ?, '内容', ?)""",
            (PROFILE_DEFAULT, source_id, h, f"条目{seq}", _iso(_days_ago(days_ago))))
        return cur.lastrowid

    def _mk_rel(self, raw_item_id: int, source_id: int) -> None:
        # t_topic_source_rel.topic_id 有 FK → 先建真 topic
        cur = self.conn.execute(
            """INSERT INTO t_topic (profile_id, title, circle_code, status)
               VALUES (?, ?, 'general', 'open')""",
            (PROFILE_DEFAULT, f"测试话题-{raw_item_id}"))
        self.conn.execute(
            """INSERT INTO t_topic_source_rel (topic_id, raw_item_id, source_id)
               VALUES (?, ?, ?)""",
            (cur.lastrowid, raw_item_id, source_id))

    def _fill(self, sid: int, n: int, linked: int) -> None:
        """灌 n 条、前 n 条里 linked 条有关联。"""
        ids = [self._mk_raw(sid, i) for i in range(n)]
        for rid in ids[:linked]:
            self._mk_rel(rid, sid)
        self.conn.commit()

    def _row(self, sid: int) -> dict:
        r = self.conn.execute(
            "SELECT crawl_interval_minutes AS iv, extra_config AS cfg "
            "FROM t_source WHERE id=?", (sid,)).fetchone()
        return {"iv": r["iv"], "cfg": json.loads(r["cfg"] or "{}")}

    def _audits(self, sid: int) -> int:
        return self.conn.execute(
            "SELECT COUNT(*) AS c FROM t_audit_log WHERE action=? AND target_id=?",
            (source_health.SCOUT_DEMOTE_ACTION, str(sid))).fetchone()["c"]


class ScoutObserveTest(ScoutObserveBase):
    def test_flood_scout_demoted_with_anchor_and_audit(self):
        """① scout 灌水源：0% 关联 → 降 1440 + base_interval 锚 + 留痕。"""
        sid = self._mk_source("GNews·灌水订阅(scout)")
        self._fill(sid, 60, linked=0)
        out = source_health.scout_observe(self.conn)
        self.assertEqual([c["id"] for c in out], [sid])
        row = self._row(sid)
        self.assertEqual(row["iv"], source_health.DEMOTE_CEIL)
        self.assertEqual(row["cfg"]["base_interval"], source_health.DEMOTE_CEIL)
        self.assertEqual(self._audits(sid), 1)

    def test_healthy_scout_untouched(self):
        """② 前 50 条 10 条有关联（20% ≥ 10%）→ 不动。"""
        sid = self._mk_source("GNews·健康订阅(scout)")
        self._fill(sid, 50, linked=10)
        self.assertEqual(source_health.scout_observe(self.conn), [])
        self.assertEqual(self._row(sid)["iv"], 120)
        self.assertEqual(self._audits(sid), 0)

    def test_insufficient_sample_skipped(self):
        """③ 49 条 < 50 样本下限 → 不判。"""
        sid = self._mk_source("GNews·新转正(scout)")
        self._fill(sid, 49, linked=0)
        self.assertEqual(source_health.scout_observe(self.conn), [])

    def test_non_scout_channel_out_of_scope(self):
        """④ official_vendor 渠道 0% 关联也不归本闸管（死亡熔断四信号管辖）。"""
        sid = self._mk_source("某官方源", channel_type="official_vendor")
        self._fill(sid, 60, linked=0)
        self.assertEqual(source_health.scout_observe(self.conn), [])

    def test_idempotent_at_floor(self):
        """⑤ 已 1440 + 锚已同步 → 幂等跳过，零新增留痕。"""
        sid = self._mk_source("GNews·已到底(scout)", interval=1440,
                              extra_config=json.dumps({"base_interval": 1440}))
        self._fill(sid, 60, linked=0)
        self.assertEqual(source_health.scout_observe(self.conn), [])
        self.assertEqual(self._audits(sid), 0)

    def test_discovered_channel_in_scope(self):
        """discovered（discovery 自动转正）同在管辖，锚缺失也会被补上。"""
        sid = self._mk_source("discovered·某站", channel_type="discovered",
                              interval=240,
                              extra_config=json.dumps({"base_interval": 240}))
        self._fill(sid, 55, linked=2)  # 2/50 = 4% < 10%
        out = source_health.scout_observe(self.conn)
        self.assertEqual([c["id"] for c in out], [sid])
        row = self._row(sid)
        self.assertEqual(row["iv"], source_health.DEMOTE_CEIL)
        self.assertEqual(row["cfg"]["base_interval"], source_health.DEMOTE_CEIL)


class ScoutObserveRunIntegrationTest(ScoutObserveBase):
    def test_run_dry_run_lists_without_write(self):
        """⑥a run(dry_run=True)：scout_demoted 如实列出，但零写库。"""
        sid = self._mk_source("GNews·灌水订阅(scout)")
        self._fill(sid, 60, linked=0)
        st = source_health.run(self.conn, dry_run=True)
        self.assertEqual([c["id"] for c in st["scout_demoted"]], [sid])
        self.assertEqual(self._row(sid)["iv"], 120)
        self.assertEqual(self._audits(sid), 0)

    def test_run_apply_writes(self):
        """⑥b run(dry_run=False)：真写 1440 + 留痕。"""
        sid = self._mk_source("GNews·灌水订阅(scout)")
        self._fill(sid, 60, linked=0)
        st = source_health.run(self.conn, dry_run=False)
        self.assertEqual([c["id"] for c in st["scout_demoted"]], [sid])
        self.assertEqual(self._row(sid)["iv"], source_health.DEMOTE_CEIL)
        self.assertEqual(self._audits(sid), 1)


if __name__ == "__main__":
    unittest.main()
