"""
tests/test_prospect.py — 杠杆化主动搜索层单测

- 搜索词去重持久化（record_query / searched_queries）
- plan()：explore 待办任务 + 剧本派生词 + 已知基线反向词三类齐备
- harvest()：发现 → 新话题 + 剧本贴标 + 候选源入池 + 任务回填（temp 库）
- status() 健康度

零依赖：仅标准库 unittest；DB 用临时库，绝不碰 radar_live.db。
"""
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))

import db
from db import init_db, get_connection, set_config, PROFILE_DEFAULT  # noqa: E402
import prospect  # noqa: E402
import scenario  # noqa: E402


class TestSearchedQueries(unittest.TestCase):
    def setUp(self):
        self.path = tempfile.mktemp(suffix=".db")
        init_db(self.path)
        self.conn = get_connection(self.path)
        # ADR 0006（2026-09-29 P2）：默认冻结会短路 plan/pipeline——本文件测的是
        # 派单/生成机制语义，须显式解冻；冻结语义由 test_freeze_gate.py 锁定。
        set_config(self.conn, db.FREEZE_NO_REWARD_KEY, "off")

    def tearDown(self):
        self.conn.close()
        if os.path.exists(self.path):
            os.remove(self.path)

    def test_record_dedup(self):
        self.assertTrue(prospect.record_query(self.conn, "Trae 竞品 新工具"))
        self.assertFalse(prospect.record_query(self.conn, "Trae 竞品 新工具"))  # 重复 → False
        self.assertTrue(prospect.record_query(self.conn, "一人公司 最新进展"))
        self.assertEqual(prospect.searched_queries(self.conn), ["Trae 竞品 新工具", "一人公司 最新进展"])


class TestPlan(unittest.TestCase):
    def setUp(self):
        self.path = tempfile.mktemp(suffix=".db")
        init_db(self.path)
        self.conn = get_connection(self.path)
        # ADR 0006：本类测派单机制语义，须显式解冻（冻结语义由 test_freeze_gate 锁定）
        set_config(self.conn, db.FREEZE_NO_REWARD_KEY, "off")
        # 预置：1 条 pending explore 任务 + 1 个剧本 + 1 条已知基线
        self.conn.execute(
            "INSERT INTO t_explore_task (profile_id, task_type, query_text, status, budget, created_at, expires_at)"
            " VALUES (?, 'term', '围绕「Devtools」搜索新动态', 'pending', 3, '2026-08-21T00:00:00.000000Z',"
            " '2026-08-28T00:00:00.000000Z')",
            (PROFILE_DEFAULT,),
        )
        self.sid = scenario.add_scenario(self.conn, "AI 是否让一人公司崛起", thesis="AI 放大个体产能")
        self.conn.execute(
            "INSERT INTO t_known_baseline (profile_id, concept, aliases, category, created_at)"
            " VALUES (?, 'Trae', '', 'ai_ide', '2026-08-01T00:00:00.000000Z')",
            (PROFILE_DEFAULT,),
        )
        self.conn.commit()

    def tearDown(self):
        self.conn.close()
        if os.path.exists(self.path):
            os.remove(self.path)

    def test_plan_has_all_kinds(self):
        items = prospect.plan(self.conn, limit_tasks=8, include_known=True)
        kinds = {it["kind"].split(":")[0] for it in items}
        self.assertIn("explore", kinds)      # 待办任务
        self.assertIn("scenario", kinds)     # 剧本派生
        self.assertIn("known_reverse", kinds)  # 已知基线反向
        task_item = next(it for it in items if it.get("task_id"))
        self.assertEqual(task_item["task_id"], 1)

    def test_scenario_query_uses_short_seed(self):
        items = prospect.plan(self.conn, limit_tasks=0, include_known=False)
        self.assertTrue(items)
        for it in items:
            self.assertLessEqual(len(it["query"]), 30)  # 搜索词短而聚焦


class TestHarvest(unittest.TestCase):
    def setUp(self):
        self.path = tempfile.mktemp(suffix=".db")
        init_db(self.path)
        self.conn = get_connection(self.path)
        self.sid = scenario.add_scenario(self.conn, "一人公司 AI 化", thesis="AI 放大个体")
        self.bid = scenario.add_branch(self.conn, self.sid, "剧本A：成")
        scenario.add_branch(self.conn, self.sid, "剧本B：败")
        # 预置一条 pending 任务（供 task_id 回填）
        self.conn.execute(
            "INSERT INTO t_explore_task (profile_id, task_type, query_text, status, budget, created_at, expires_at)"
            " VALUES (?, 'term', '一人公司 AI 化 最新进展', 'pending', 3, '2026-08-21T00:00:00.000000Z',"
            " '2026-08-28T00:00:00.000000Z')",
            (PROFILE_DEFAULT,),
        )
        self.conn.commit()

    def tearDown(self):
        self.conn.close()
        if os.path.exists(self.path):
            os.remove(self.path)

    def test_harvest_full_loop(self):
        findings = [{
            "title": "某单人 AI 工作室月入 5 万案例",
            "url": "https://example.com/case-1",
            "summary": "单人 + AI agent 跑通产品，月入 5 万",
            "task_id": 1,
            "scenario_id": self.sid, "branch_id": self.bid, "verdict": "confirm",
            "new_source_domain": "example.com", "new_source_name": "Example 案例站",
        }]
        stat = prospect.harvest(self.conn, findings)
        self.assertEqual(stat["ingested"], 1)
        self.assertEqual(stat["scenario_tagged"], 1)
        self.assertEqual(stat["candidates"], 1)
        self.assertEqual(stat["tasks_done"], 1)
        # 验证：话题已建
        n_topic = self.conn.execute(
            "SELECT COUNT(*) n FROM t_topic WHERE profile_id=? AND deleted=0",
            (PROFILE_DEFAULT,),
        ).fetchone()["n"]
        self.assertGreaterEqual(n_topic, 1)
        # 剧本权重被 confirm 拉向剧本A
        w = scenario.scenario_weights(self.conn, self.sid)
        self.assertAlmostEqual(w[self.bid], 1.0)
        # 任务已 done + yield 回填
        t = self.conn.execute("SELECT status, yield_score FROM t_explore_task WHERE id=1").fetchone()
        self.assertEqual(t["status"], "done")
        self.assertGreaterEqual(t["yield_score"], 3.0)
        # 候选源已入池（domain 去重 → 二次 harvest 不重复）
        n2 = prospect.harvest(self.conn, findings)
        self.assertEqual(n2["candidates"], 0)  # 幂等：同域名不重复入池
        self.assertEqual(stat["candidates"], 1)

    def test_harvest_scenario_tag_conflict(self):
        findings = [{
            "title": "调研显示 90% 单人项目失败",
            "summary": "某报告称单人项目失败率 90%",
            "scenario_id": self.sid, "verdict": "conflict",
        }]
        prospect.harvest(self.conn, findings)
        w = scenario.scenario_weights(self.conn, self.sid)
        # 无分支级冲突证据？conflict 贴 scenario 级 → 分支均分
        self.assertAlmostEqual(w[self.bid], 0.5)

    def test_status_shape(self):
        s = prospect.status(self.conn)
        self.assertIn("pending_tasks", s)
        self.assertIn("candidates_pending", s)
        self.assertIn("scenarios_active", s)


if __name__ == "__main__":
    unittest.main()
