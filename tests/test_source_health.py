"""
tests/test_source_health.py — 信源结构性死亡熔断（2026-09-29 ADR 0009）回归

30 天清单第 2 项：信源快信号熔断，先于行为回报止损抓取预算。锁六件事：
  ① structure_signature：剥文本稳定（正文变指纹不变）、骨架变指纹变、脚本样式不计入
  ② fetcher._update_structure_hash：首采/不变/突变三态 + extra_config 读改写保留既有键
  ③ evaluate 四信号：零新增（14 观察档 / 21 硬死档 + 新源 14 天保护）、连续失败、
     结构突变、关键词脱轨（带 keyword_filter 的源豁免 S4）
  ④ 阶梯：1 信号 observe / 2 信号 demote / ≥3 或硬死 pause；豁免类型不判；降频天花板
  ⑤ run 落库：PAUSED/间隔×2/审计留痕；dry-run 零写入
  ⑥ 每日一次守卫：已有留痕（created_at 任意未来值 ≥ 阈值）即 skipped 且零改动

零依赖：仅标准库 unittest；DB 用临时库，绝不碰 radar_live.db。
"""
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))

from db import init_db, get_connection, PROFILE_DEFAULT  # noqa: E402
import db  # noqa: E402
import fetcher  # noqa: E402
import source_health  # noqa: E402


def _iso(dt: datetime) -> str:
    return dt.strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def _days_ago(n: float) -> datetime:
    return datetime.now(timezone.utc) - timedelta(days=n)


class StructureSignatureTest(unittest.TestCase):
    def test_text_change_stable(self):
        """正文/标题变了但标签骨架相同 → 指纹不变。"""
        a = "<div class='x'><h1>标题A</h1><ul><li>item1</li><li>item2</li></ul></div>"
        b = "<div class='x'><h1>完全不同的标题</h1><ul><li>别的条目一</li><li>别的条目二</li></ul></div>"
        self.assertEqual(fetcher.structure_signature(a), fetcher.structure_signature(b))

    def test_structure_change_detected(self):
        a = "<div><ul><li>a</li></ul></div>"
        b = "<table><tr><td>a</td></tr></table>"
        self.assertNotEqual(fetcher.structure_signature(a), fetcher.structure_signature(b))

    def test_script_and_comments_ignored(self):
        a = "<div><script>var x=1;</script><!-- 注释 --><p>t</p></div>"
        b = "<div><script>totally different js</script><!-- other --><p>t</p></div>"
        self.assertEqual(fetcher.structure_signature(a), fetcher.structure_signature(b))


class StructureHashStoreTest(unittest.TestCase):
    def setUp(self):
        self.path = tempfile.mktemp(suffix=".db")
        init_db(self.path)
        self.conn = get_connection(self.path)
        self.sid = self.conn.execute(
            "INSERT INTO t_source (profile_id, name, biz_url, source_type, status)"
            " VALUES (?, '指纹源', 'https://example.com', 'HTML_LIST', 'ACTIVE')",
            (PROFILE_DEFAULT,),
        ).lastrowid
        self.conn.commit()

    def tearDown(self):
        self.conn.close()

    def _cfg(self):
        row = self.conn.execute(
            "SELECT extra_config FROM t_source WHERE id=?", (self.sid,)).fetchone()
        import json
        return json.loads(row["extra_config"] or "{}")

    def test_first_unchanged_changed(self):
        fetcher._update_structure_hash(self.conn, self.sid, "aaaa")
        cfg = self._cfg()
        self.assertEqual(cfg["structure_hash"], "aaaa")
        self.assertNotIn("structure_changed_at", cfg)  # 首采不算突变
        fetcher._update_structure_hash(self.conn, self.sid, "aaaa")
        self.assertNotIn("structure_changed_at", self._cfg())  # 不变不算突变
        fetcher._update_structure_hash(self.conn, self.sid, "bbbb")
        cfg = self._cfg()
        self.assertEqual(cfg["structure_hash"], "bbbb")
        self.assertIn("structure_changed_at", cfg)  # 突变留时间戳

    def test_preserves_other_keys(self):
        self.conn.execute(
            "UPDATE t_source SET extra_config=? WHERE id=?",
            ('{"search_query": "AI 羊毛"}', self.sid))
        self.conn.commit()
        fetcher._update_structure_hash(self.conn, self.sid, "aaaa")
        cfg = self._cfg()
        self.assertEqual(cfg["search_query"], "AI 羊毛")
        self.assertEqual(cfg["structure_hash"], "aaaa")


class SourceHealthBase(unittest.TestCase):
    def setUp(self):
        self.path = tempfile.mktemp(suffix=".db")
        init_db(self.path)
        self.conn = get_connection(self.path)
        self._orig_defaults = db.get_connection.__defaults__
        db.get_connection.__defaults__ = (self.path,)

    def tearDown(self):
        db.get_connection.__defaults__ = self._orig_defaults
        self.conn.close()

    def _mk_source(self, name: str, source_type: str = "RSS", created_days_ago: int = 40,
                   interval: int = 240, keyword_filter: str | None = None,
                   extra_config: str | None = None, fail_count: int = 0) -> int:
        cur = self.conn.execute(
            """INSERT INTO t_source (profile_id, name, biz_url, source_type,
                   crawl_interval_minutes, priority, status, keyword_filter,
                   consecutive_fail_count, extra_config, created_at)
               VALUES (?, ?, ?, ?, ?, 5, 'ACTIVE', ?, ?, ?, ?)""",
            (PROFILE_DEFAULT, name, f"https://example.com/{name}", source_type,
             interval, keyword_filter, fail_count, extra_config,
             _iso(_days_ago(created_days_ago))))
        self.conn.commit()
        return cur.lastrowid

    def _mk_raw(self, source_id: int, days_ago: float, title: str) -> int:
        h = f"hash-{source_id}-{days_ago}-{title}-{datetime.now(timezone.utc).timestamp()}"
        cur = self.conn.execute(
            """INSERT INTO t_raw_item (profile_id, source_id, content_hash, title,
                   raw_content, fetched_at) VALUES (?, ?, ?, ?, '内容', ?)""",
            (PROFILE_DEFAULT, source_id, h, title, _iso(_days_ago(days_ago))))
        self.conn.commit()
        return cur.lastrowid

    def _cand(self, sid: int) -> dict:
        for c in source_health.evaluate(self.conn):
            if c["id"] == sid:
                return c
        raise StopIteration(sid)


class SourceHealthEvaluateTest(SourceHealthBase):
    def test_zero_new_observe(self):
        sid = self._mk_source("零新增源", created_days_ago=40)
        self._mk_raw(sid, 15, "某福利条目")
        c = self._cand(sid)
        self.assertEqual(c["action"], "observe")
        self.assertEqual(len(c["signals"]), 1)
        self.assertIn("零新增", c["signals"][0])

    def test_zero_new_hard_pause(self):
        sid = self._mk_source("硬死源", created_days_ago=40)
        self._mk_raw(sid, 25, "某福利条目")
        c = self._cand(sid)
        self.assertEqual(c["action"], "pause")

    def test_never_produced_after_protect(self):
        """接入满保护期（≥14 天）仍零产出 → 按源龄判零新增（<21 天为 observe）。"""
        sid = self._mk_source("空转源", created_days_ago=16)
        c = self._cand(sid)
        self.assertEqual(c["action"], "observe")
        self.assertIn("零新增", c["signals"][0])

    def test_never_produced_hard_dead(self):
        """接入 ≥21 天零产出 → 硬死 pause（上了一个月还一条没抓到的源不值得再等）。"""
        sid = self._mk_source("空转老源", created_days_ago=30)
        c = self._cand(sid)
        self.assertEqual(c["action"], "pause")

    def test_new_source_protected(self):
        """新源 14 天保护期：未满龄零产出不判。"""
        sid = self._mk_source("保护期新源", created_days_ago=5)
        with self.assertRaises(StopIteration):
            self._cand(sid)

    def test_fail_streak_signal(self):
        sid = self._mk_source("失败源", created_days_ago=40, fail_count=3)
        self._mk_raw(sid, 1, "新条目")
        c = self._cand(sid)
        self.assertEqual(c["action"], "observe")
        self.assertIn("连续失败", c["signals"][0])

    def test_two_signals_demote(self):
        sid = self._mk_source("双信号源", created_days_ago=40, fail_count=3)
        self._mk_raw(sid, 15, "旧条目")
        c = self._cand(sid)
        self.assertEqual(c["action"], "demote")
        self.assertEqual(len(c["signals"]), 2)

    def test_structure_change_signal(self):
        cfg = '{"structure_changed_at": "%s"}' % _iso(_days_ago(3))
        sid = self._mk_source("改版源", created_days_ago=40, extra_config=cfg)
        self._mk_raw(sid, 1, "新条目")
        c = self._cand(sid)
        self.assertTrue(any("结构突变" in s for s in c["signals"]))

    def test_keyword_drift(self):
        sid = self._mk_source("脱轨源", created_days_ago=40)
        for i in range(12):
            self._mk_raw(sid, 3, f"美食菜谱推荐{i}")
        c = self._cand(sid)
        self.assertTrue(any("关键词脱轨" in s for s in c["signals"]))

    def test_no_drift_with_keyword_filter(self):
        """带 keyword_filter 的源不判 S4（预过滤使比值失真）。"""
        sid = self._mk_source("带过滤源", created_days_ago=40, keyword_filter="AI")
        for i in range(12):
            self._mk_raw(sid, 3, f"美食菜谱推荐{i}")
        with self.assertRaises(StopIteration):
            self._cand(sid)

    def test_exempt_type_skipped(self):
        sid = self._mk_source("人工源", source_type="MANUAL", created_days_ago=40)
        with self.assertRaises(StopIteration):
            self._cand(sid)

    def test_healthy_source_absent(self):
        sid = self._mk_source("健康源", created_days_ago=40)
        self._mk_raw(sid, 1, "免费 Claude 额度羊毛")
        with self.assertRaises(StopIteration):
            self._cand(sid)


class SourceHealthRunTest(SourceHealthBase):
    def _seed(self):
        self.dead = self._mk_source("死源", created_days_ago=40)
        self._mk_raw(self.dead, 25, "旧条目")
        self.demote = self._mk_source("双信号源", created_days_ago=40, fail_count=3)
        self._mk_raw(self.demote, 15, "旧条目二")

    def test_dry_run_zero_write(self):
        self._seed()
        st = source_health.run(self.conn, dry_run=True)
        self.assertTrue(st["dry"])
        self.assertEqual(len(st["paused"]), 1)
        self.assertEqual(len(st["demoted"]), 1)
        self.assertEqual(self.conn.execute(
            "SELECT status FROM t_source WHERE id=?", (self.dead,)).fetchone()["status"],
            "ACTIVE")
        self.assertEqual(self.conn.execute(
            "SELECT crawl_interval_minutes FROM t_source WHERE id=?",
            (self.demote,)).fetchone()["crawl_interval_minutes"], 240)
        self.assertEqual(self.conn.execute(
            "SELECT COUNT(*) c FROM t_audit_log").fetchone()["c"], 0)

    def test_apply_pause_demote_and_audit(self):
        self._seed()
        st = source_health.run(self.conn, dry_run=False)
        self.assertEqual(self.conn.execute(
            "SELECT status FROM t_source WHERE id=?", (self.dead,)).fetchone()["status"],
            "PAUSED")
        self.assertEqual(self.conn.execute(
            "SELECT crawl_interval_minutes FROM t_source WHERE id=?",
            (self.demote,)).fetchone()["crawl_interval_minutes"], 480)
        actions = {r["action"]: r["c"] for r in self.conn.execute(
            "SELECT action, COUNT(*) c FROM t_audit_log GROUP BY action").fetchall()}
        self.assertEqual(actions.get(source_health.DEATH_PAUSE_ACTION), 1)
        self.assertEqual(actions.get(source_health.DEATH_DEMOTE_ACTION), 1)
        self.assertEqual(actions.get(source_health.DEATH_EVAL_ACTION), 1)
        self.assertEqual(len(st["paused"]), 1)

    def test_demote_ceiling_becomes_observe(self):
        """已在天花板的源无降频空间 → 回落 observe，间隔不动。"""
        sid = self._mk_source("天花板源", created_days_ago=40, interval=1440, fail_count=3)
        self._mk_raw(sid, 15, "旧条目")
        st = source_health.run(self.conn, dry_run=False)
        self.assertEqual(st["demoted"], [])
        self.assertEqual(len(st["observe"]), 1)
        self.assertEqual(self.conn.execute(
            "SELECT crawl_interval_minutes FROM t_source WHERE id=?",
            (sid,)).fetchone()["crawl_interval_minutes"], 1440)

    def test_daily_guard_skips_when_evaluated(self):
        self._seed()
        self.conn.execute(
            """INSERT INTO t_audit_log (profile_id, actor, action, target_type,
                   target_id, detail, created_at)
               VALUES (?, 'system', ?, 'source', NULL, '历史留痕', '9999-12-31T00:00:00.000000Z')""",
            (PROFILE_DEFAULT, source_health.DEATH_EVAL_ACTION))
        self.conn.commit()
        st = source_health.run(self.conn, dry_run=False)
        self.assertIn("skipped", st)
        self.assertEqual(self.conn.execute(
            "SELECT status FROM t_source WHERE id=?", (self.dead,)).fetchone()["status"],
            "ACTIVE")


if __name__ == "__main__":
    unittest.main()
