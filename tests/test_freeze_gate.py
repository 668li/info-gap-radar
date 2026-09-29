"""
tests/test_freeze_gate.py — ADR 0006 冻结开关（2026-09-29 P2）回归

判决来源（2026-09-29 三镜头对抗审查会合点）：act=0 时奖励分母为零，
frontier 生成/播种、MAB 排序、explore 派单只是装饰（实证：explore 五周
零完成、frontier 假设 95% 永久 pending）。本文件锁冻结语义：

  ① db.frozen_no_reward：默认冻结（键未写即冻结）；显式 off 解冻
  ② prospect.plan 冻结短路：返回空列表、不消费 explore 待办
  ③ prospect.plan 解冻恢复：pending 任务重新进入派单
  ④ frontier.run_pipeline_phase 冻结短路：frozen 标记 + 零统计（无网络探测）

零依赖：仅标准库 unittest；DB 用临时库，绝不碰 radar_live.db、不触网。
"""
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))

from db import init_db, get_connection, set_config, PROFILE_DEFAULT  # noqa: E402
import db  # noqa: E402
import prospect  # noqa: E402
import frontier  # noqa: E402


class TestFreezeGate(unittest.TestCase):
    def setUp(self):
        self.path = tempfile.mktemp(suffix=".db")
        init_db(self.path)
        self.conn = get_connection(self.path)
        self._orig_defaults = db.get_connection.__defaults__
        db.get_connection.__defaults__ = (self.path,)

    def tearDown(self):
        db.get_connection.__defaults__ = self._orig_defaults
        self.conn.close()

    def _mk_task(self, query: str = "搜索词甲") -> int:
        cur = self.conn.execute(
            "INSERT INTO t_explore_task (profile_id, task_type, query_text, status)"
            " VALUES (?, 'term', ?, 'pending')",
            (PROFILE_DEFAULT, query),
        )
        self.conn.commit()
        return cur.lastrowid

    # ---------- ① 开关语义 ----------

    def test_default_frozen(self):
        """键未写=冻结（默认开），符合「act 破零前默认冻」的 ADR 0006 判决。"""
        self.assertTrue(db.frozen_no_reward(self.conn))

    def test_explicit_off_unfreezes(self):
        """显式写 off 才解冻（解冻权在用户，agent 不得自行解锁）。"""
        set_config(self.conn, db.FREEZE_NO_REWARD_KEY, "off")
        self.assertFalse(db.frozen_no_reward(self.conn))

    def test_explicit_on_keeps_frozen(self):
        set_config(self.conn, db.FREEZE_NO_REWARD_KEY, "on")
        self.assertTrue(db.frozen_no_reward(self.conn))

    # ---------- ②③ prospect.plan（explore 派单） ----------

    def test_prospect_plan_frozen_short_circuits(self):
        """冻结时派单返回空、待办任务不被消费。"""
        self._mk_task("不该被派的任务")
        items = prospect.plan(self.conn, include_known=False)
        self.assertEqual(items, [])
        n_pending = self.conn.execute(
            "SELECT COUNT(*) n FROM t_explore_task WHERE status='pending'"
        ).fetchone()["n"]
        self.assertEqual(n_pending, 1)

    def test_prospect_plan_unfrozen_dispatches(self):
        """解冻后 pending 任务恢复进入派单（机制入口原样保留）。"""
        set_config(self.conn, db.FREEZE_NO_REWARD_KEY, "off")
        self._mk_task("解冻后的搜索任务")
        items = prospect.plan(self.conn, include_known=False)
        self.assertTrue(any("解冻后的搜索任务" in it["query"] for it in items))

    # ---------- ④ frontier.run_pipeline_phase ----------

    def test_frontier_pipeline_phase_frozen(self):
        """冻结时 pipeline 步短路：零生成/零播种、无网络探测、带 frozen 标记。"""
        res = frontier.run_pipeline_phase(self.conn)
        self.assertTrue(res.get("frozen"))
        self.assertEqual(res["generate"]["total"], 0)
        self.assertEqual(res["seed"]["checked"], 0)
        n = self.conn.execute(
            "SELECT COUNT(*) n FROM t_frontier_hypothesis"
        ).fetchone()["n"]
        self.assertEqual(n, 0)


if __name__ == "__main__":
    unittest.main()
