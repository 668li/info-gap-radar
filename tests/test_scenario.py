"""
tests/test_scenario.py — L4 情景推演层单测

- recompute_weights 纯函数（无 DB）
- DB 集成用临时库，绝不碰 radar_live.db
"""
import os
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))

from db import init_db, get_connection, PROFILE_DEFAULT  # noqa: E402
import scenario  # noqa: E402
import manual  # noqa: E402


class TestRecomputeWeights(unittest.TestCase):
    def test_all_zero_equal_split(self):
        # 无任何印证 / 全 neutral → 各分支均分（保留并行，等现实打分）
        w = scenario.recompute_weights([(1, "neutral"), (2, "neutral"), (3, "neutral")])
        self.assertAlmostEqual(w[1], 1 / 3)
        self.assertAlmostEqual(w[2], 1 / 3)
        self.assertAlmostEqual(w[3], 1 / 3)

    def test_no_evidence_equal_split(self):
        w = scenario.recompute_weights([])
        self.assertEqual(w, {})

    def test_confirm_dominates(self):
        # 分支1 印证、分支2 冲突 → 分支1 权重=1，分支2=0
        w = scenario.recompute_weights([(1, "confirm"), (2, "conflict")])
        self.assertAlmostEqual(w[1], 1.0)
        self.assertAlmostEqual(w[2], 0.0)

    def test_conflict_floored_to_zero(self):
        # 某分支被打脸（净负）→ 截到 0，不消失以避免除零
        w = scenario.recompute_weights([(1, "confirm"), (2, "conflict"), (2, "conflict")])
        self.assertAlmostEqual(w[2], 0.0)
        self.assertGreater(w[1], 0.0)
        self.assertAlmostEqual(sum(w.values()), 1.0)

    def test_weights_sum_to_one(self):
        w = scenario.recompute_weights([(1, "confirm"), (1, "confirm"), (2, "confirm"), (3, "neutral")])
        self.assertAlmostEqual(sum(w.values()), 1.0)
        self.assertGreater(w[1], w[2])  # 两印证 > 一印证

    def test_scenario_level_ignored_for_branch(self):
        # branch_id=None 的信号只计数量，不参与分支权重
        w = scenario.recompute_weights([(None, "confirm"), (1, "confirm"), (2, "neutral")])
        self.assertAlmostEqual(w[1], 1.0)
        self.assertAlmostEqual(w[2], 0.0)

    def test_unknown_verdict_treated_neutral(self):
        w = scenario.recompute_weights([(1, "confirm"), (2, "weird")])
        self.assertAlmostEqual(w[1], 1.0)
        self.assertAlmostEqual(w[2], 0.0)


class TestScenarioDB(unittest.TestCase):
    def setUp(self):
        self.path = tempfile.mktemp(suffix=".db")
        init_db(self.path)
        self.conn = get_connection(self.path)

    def tearDown(self):
        self.conn.close()
        if os.path.exists(self.path):
            os.remove(self.path)

    def test_add_and_list(self):
        sid = scenario.add_scenario(self.conn, "AI 是否让一人公司崛起", thesis="AI 放大个体产能")
        self.assertEqual(sid, 1)
        b1 = scenario.add_branch(self.conn, sid, "真趋势", "个体产能×10")
        b2 = scenario.add_branch(self.conn, sid, "资本炒作", "仅主题炒作")
        self.assertEqual(b1, 1)
        self.assertEqual(b2, 2)
        rows = scenario.list_scenarios(self.conn)
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["branches"], 2)
        self.assertEqual(rows[0]["evidence"], 0)

    def test_tag_updates_weights(self):
        sid = scenario.add_scenario(self.conn, "AI 是否让一人公司崛起")
        b1 = scenario.add_branch(self.conn, sid, "真趋势")
        b2 = scenario.add_branch(self.conn, sid, "资本炒作")
        scenario.tag_evidence(self.conn, sid, "confirm", branch_id=b1, ref_kind="topic", ref_id="34")
        scenario.tag_evidence(self.conn, sid, "confirm", branch_id=b1, ref_kind="topic", ref_id="35")
        scenario.tag_evidence(self.conn, sid, "conflict", branch_id=b2, ref_kind="raw_item", ref_id="12")
        w = scenario.scenario_weights(self.conn, sid)
        self.assertAlmostEqual(w[b1], 1.0)
        self.assertAlmostEqual(w[b2], 0.0)
        # 剧本整体权重应被印证拉高（净印证为正 → >0.5）
        sc = scenario.list_scenarios(self.conn)[0]
        self.assertGreater(sc["weight"], 0.5)

    def test_tag_bad_verdict_rejected(self):
        sid = scenario.add_scenario(self.conn, "X")
        with self.assertRaises(ValueError):
            scenario.tag_evidence(self.conn, sid, "maybe")

    def test_scenario_level_evidence_counts_only(self):
        sid = scenario.add_scenario(self.conn, "X")
        b1 = scenario.add_branch(self.conn, sid, "真趋势")
        b2 = scenario.add_branch(self.conn, sid, "炒作")
        scenario.tag_evidence(self.conn, sid, "confirm", branch_id=None, ref_kind="manual", ref_id="note1")
        rows = scenario.list_scenarios(self.conn)
        self.assertEqual(rows[0]["evidence"], 1)  # 计入证据数
        w = scenario.scenario_weights(self.conn, sid)
        # 无分支级证据 → 两分支均分
        self.assertAlmostEqual(w[b1], 0.5)
        self.assertAlmostEqual(w[b2], 0.5)

    def test_review_structure(self):
        sid = scenario.add_scenario(self.conn, "AI 是否让一人公司崛起")
        b1 = scenario.add_branch(self.conn, sid, "真趋势")
        b2 = scenario.add_branch(self.conn, sid, "资本炒作")
        scenario.tag_evidence(self.conn, sid, "confirm", branch_id=b1)
        scenario.tag_evidence(self.conn, sid, "conflict", branch_id=b2)
        out = scenario.review(self.conn)
        self.assertEqual(len(out), 1)
        item = out[0]
        self.assertEqual(item["scenario"]["id"], sid)
        by_label = {b["label"]: b for b in item["branches"]}
        self.assertEqual(by_label["真趋势"]["confirm"], 1)
        self.assertEqual(by_label["资本炒作"]["conflict"], 1)

    def test_ingest_attach_flow(self):
        """二期①：ingest 投喂 → 贴剧本（ref=topic）→ review 计数与权重联动。域无关示例。"""
        sid = scenario.add_scenario(self.conn, "一人公司是否随 AI 崛起", thesis="AI 放大个体产能")
        b1 = scenario.add_branch(self.conn, sid, "剧本A：崛起", "产能×10")
        b2 = scenario.add_branch(self.conn, sid, "剧本B：内卷", "单价下行")
        res = manual.ingest(self.conn, "某开源 agent 框架 3 天 5k star，增速异常",
                            channel="user_reported", process=False)
        self.assertGreater(res["topic_id"], 0)
        scenario.tag_evidence(self.conn, sid, "confirm", branch_id=b1,
                              ref_kind="topic", ref_id=str(res["topic_id"]),
                              signal_text="某开源 agent 框架 3 天 5k star，增速异常")
        out = scenario.review(self.conn)
        self.assertEqual(len(out), 1)
        by_label = {b["label"]: b for b in out[0]["branches"]}
        self.assertEqual(by_label["剧本A：崛起"]["confirm"], 1)
        w = scenario.scenario_weights(self.conn, sid)
        self.assertAlmostEqual(w[b1], 1.0)
        self.assertAlmostEqual(w[b2], 0.0)
        self.assertGreater(out[0]["scenario"]["weight"], 0.5)  # 净印证为正 → 整体 >0.5


if __name__ == "__main__":
    unittest.main()
