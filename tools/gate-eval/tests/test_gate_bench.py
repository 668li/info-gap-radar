"""gate_bench 测试。跑：python -m unittest discover -s tests（在本目录下）"""
from __future__ import annotations

import json
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from gate_bench import (                                    # noqa: E402
    Bench,
    LineageConfig,
    ReplayJudge,
    VersionedJudge,
    rule_judge,
    source_version,
)
from gate_bench.dataset import (                            # noqa: E402
    GoldItem,
    load_gold,
    norm_title,
    reason_category,
    stratify,
    write_jsonl,
)
from gate_bench.lineage import (                            # noqa: E402
    label_from_events,
    survivor_free_ids,
)
from gate_bench.metrics import score                         # noqa: E402


def _cfg() -> LineageConfig:
    return LineageConfig(
        positive_feedback={"有用"},
        negative_feedback={"骗人", "无关", "过期"},
        lifecycle_feedback={"过期"},
    )


def _item(title: str, gold: str = "", src: str = "") -> GoldItem:
    return GoldItem(case_id=title, fields={"title": title}, gold=gold,
                    label_source=src)


class TestReasonCategory(unittest.TestCase):
    def test_splits_on_fullwidth_paren(self):
        self.assertEqual(reason_category("digest:口径剔除（缺领取路径）"), "digest:口径剔除")

    def test_no_paren_returns_whole(self):
        self.assertEqual(reason_category("hard_drop:game/course"), "hard_drop:game/course")

    def test_empty_falls_back(self):
        self.assertEqual(reason_category(""), "?")


class TestNormTitle(unittest.TestCase):
    def test_collapses_and_lowercases(self):
        self.assertEqual(norm_title("  Hello   WORLD  "), "hello world")

    def test_none_safe(self):
        self.assertEqual(norm_title(None), "")


class TestLineageRules(unittest.TestCase):
    """血统规则——每条对应一类具体的评估自欺。"""

    def test_rule1_act_beats_feedback(self):
        """规则①：真实动作胜过主观反馈——同条目双标时 act 胜出。"""
        events = [
            {"kind": "feedback", "value": "有用", "reason": ""},
            {"kind": "act", "value": "act", "reason": ""},
        ]
        self.assertEqual(label_from_events(events, _cfg()), "select")

    def test_rule1_act_first_order_independent(self):
        """事件顺序不该改变结论。"""
        events = [
            {"kind": "act", "value": "act", "reason": ""},
            {"kind": "feedback", "value": "过期", "reason": ""},
        ]
        self.assertEqual(label_from_events(events, _cfg()), "select")

    def test_rule2_lifecycle_never_purity_negative(self):
        """规则②：过期是生命周期判决，不是"当初就不该收"。"""
        events = [{"kind": "feedback", "value": "过期", "reason": ""}]
        self.assertEqual(label_from_events(events, _cfg()), "")

    def test_rule2_real_negative_still_counts(self):
        events = [{"kind": "feedback", "value": "骗人", "reason": ""}]
        self.assertEqual(label_from_events(events, _cfg()), "reject")

    def test_rule4_machine_selfverify_excluded(self):
        """规则④：机器自评（verify: 前缀）不是行为真值。"""
        events = [{"kind": "feedback", "value": "有用", "reason": "verify:页面可达"}]
        self.assertEqual(label_from_events(events, _cfg()), "")

    def test_no_events_returns_empty(self):
        self.assertEqual(label_from_events([], _cfg()), "")

    def test_rule3_survivor_helper(self):
        """规则③：幸存者集合 = 从未被闸拒过的 id。"""
        self.assertEqual(survivor_free_ids(["1", "2", "3"], ["2"]), {"1", "3"})


class TestRuleJudge(unittest.TestCase):
    def test_hits_collect_all_reasons(self):
        j = rule_judge([
            ("spam", lambda i: "spam" in i["title"]),
            ("nsfw", lambda i: "nsfw" in i["title"]),
        ])
        passed, reasons = j({"title": "spam nsfw deal"})
        self.assertFalse(passed)
        self.assertEqual(reasons, ["spam", "nsfw"])

    def test_clean_item_passes(self):
        j = rule_judge([("spam", lambda i: "spam" in i["title"])])
        self.assertEqual(j({"title": "good deal"}), (True, []))

    def test_broken_predicate_does_not_crash(self):
        """一条坏规则不能停摆整个闸门——降级为不命中。"""
        def boom(i):
            raise ValueError("bad rule")

        j = rule_judge([("boom", boom), ("spam", lambda i: "spam" in i["title"])])
        passed, reasons = j({"title": "spam deal"})
        self.assertFalse(passed)
        self.assertEqual(reasons, ["spam"])


class TestVersionedJudge(unittest.TestCase):
    def test_any_layer_rejects(self):
        v = VersionedJudge([
            ("L0", lambda i: (True, [])),
            ("L1", lambda i: (False, ["weak"])),
        ])
        passed, reasons = v({"title": "x"})
        self.assertFalse(passed)
        self.assertEqual(reasons, ["L1:weak"])

    def test_all_pass(self):
        v = VersionedJudge([("L0", lambda i: (True, []))])
        self.assertEqual(v({"title": "x"}), (True, []))

    def test_version_changes_with_layers(self):
        a = VersionedJudge([("L0", lambda i: (True, []))]).version()
        b = VersionedJudge([("L0", lambda i: (False, ["x"]))]).version()
        self.assertNotEqual(a, b)

    def test_requires_at_least_one_layer(self):
        with self.assertRaises(ValueError):
            VersionedJudge([])


class TestSourceVersion(unittest.TestCase):
    def test_stable_across_calls(self):
        def judge(item):
            return True, []

        self.assertEqual(source_version(judge), source_version(judge))

    def test_differs_for_different_logic(self):
        def a(item):
            return True, []

        def b(item):
            return False, ["x"]

        self.assertNotEqual(source_version(a), source_version(b))


class TestMetrics(unittest.TestCase):
    def _run(self, gold, passed):
        items = [_item(t, g, "act") for t, g in gold]
        results = [(it, p, []) for it, p in zip(items, passed)]
        return items, score(items, results)

    def test_basic_confusion(self):
        # gold: select select reject reject; judge passed: T F T F
        items, m = self._run(
            [("a", "select"), ("b", "select"), ("c", "reject"), ("d", "reject")],
            [True, False, True, False])
        self.assertEqual((m.tp, m.fn, m.fp, m.tn), (1, 1, 1, 1))
        self.assertAlmostEqual(m.precision, 0.5)
        self.assertAlmostEqual(m.recall, 0.5)
        self.assertAlmostEqual(m.accuracy, 0.5)

    def test_either_excluded_from_metrics(self):
        items, m = self._run([("a", "either"), ("b", "select")], [True, True])
        self.assertEqual(m.either_n, 1)
        self.assertEqual(m.judged, 1)

    def test_all_reject_judge_gives_none_precision(self):
        """全拒闸门 precision 是 n/a 不是 100%——否则会奖励"啥都不收"。"""
        items, m = self._run(
            [("a", "select"), ("b", "select"), ("c", "reject")],
            [False, False, False])
        self.assertIsNone(m.precision)
        self.assertEqual(m.recall, 0.0)

    def test_errors_not_counted_as_metrics(self):
        """调用失败是 API 抖动，不是判定器的错——不计指标，且不拉低 recall。"""
        items = [_item("a", "select", "act"), _item("b", "select", "act")]
        results = [(items[0], True, []), (items[1], None, ["ERROR(Timeout)"])]
        m = score(items, results)
        self.assertEqual(m.errors, 1)
        self.assertEqual(m.judged, 2)         # 标注总数仍可见
        self.assertEqual(m.scored_n, 1)        # 实际计分只有 1 条
        self.assertEqual((m.tp, m.fn), (1, 0))
        # 分母取计分条目：API 抖动不会让 recall 凭空变差
        self.assertAlmostEqual(m.recall, 1.0)

    def test_by_source_breakdown(self):
        items = [
            _item("a", "select", "act"),
            _item("b", "reject", "ai"),
            _item("c", "select", "ai"),
        ]
        results = [(items[0], True, []), (items[1], False, []), (items[2], False, ["r"])]
        m = score(items, results)
        self.assertEqual(m.by_source["act"]["tp"], 1)
        self.assertEqual(m.by_source["ai"]["fn"], 1)

    def test_miss_by_reason_groups(self):
        items = [_item("a", "select", "act"), _item("b", "select", "act")]
        results = [(items[0], False, ["L0:口径剔除（缺路径）"]),
                   (items[1], False, ["L0:口径剔除（缺时效）"])]
        m = score(items, results)
        self.assertEqual(dict(m.miss_by_reason), {"L0:口径剔除": 2})

    def test_behavioral_only_excludes_ai(self):
        items = [_item("a", "select", "act"), _item("b", "select", "ai")]
        results = [(items[0], True, []), (items[1], False, [])]
        m = score(items, results)
        beh = m.behavioral_only
        self.assertEqual(beh.judged, 1)
        self.assertEqual(beh.tp, 1)


class TestStratify(unittest.TestCase):
    def test_spreads_across_categories(self):
        """分层抽样：单一拒因类不能淹没其余——否则评测集退化成单点调试。"""
        cands = ([{"title": f"a{i}", "reasons": ["catA:x"]} for i in range(50)]
                 + [{"title": f"b{i}", "reasons": ["catB:y"]} for i in range(2)])
        picked = stratify(cands, 10)
        self.assertEqual(len(picked), 10)
        a = sum(1 for p in picked if p["reasons"][0].startswith("catA"))
        b = sum(1 for p in picked if p["reasons"][0].startswith("catB"))
        self.assertGreaterEqual(b, 2)      # 小类必须全进
        self.assertLessEqual(a, 8)

    def test_dedups_by_title(self):
        cands = [{"title": "Same Deal", "reasons": ["c:1"]},
                 {"title": "same  deal", "reasons": ["c:1"]}]
        self.assertEqual(len(stratify(cands, 10)), 1)

    def test_handles_no_reasons(self):
        self.assertEqual(len(stratify([{"title": "x"}], 5)), 1)


class TestGoldIO(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp()

    def test_roundtrip(self):
        p = Path(self.dir) / "gold.jsonl"
        write_jsonl(p, [_item("deal a", "select", "act"), _item("deal b", "", "")])
        items, stats = load_gold(p)
        self.assertEqual(stats["loaded"], 2)
        self.assertEqual(items[0].gold, "select")
        self.assertEqual(items[1].gold, "")

    def test_bad_lines_counted_not_fatal(self):
        """一份脏文件不该让整轮评测归零。"""
        p = Path(self.dir) / "gold.jsonl"
        p.write_text(
            '{"title":"ok","gold":"select"}\n'
            "not json\n"
            '{"gold":"select"}\n'                       # 缺标题
            '{"title":"bad gold","gold":"maybe"}\n',     # 非法 gold
            encoding="utf-8")
        items, stats = load_gold(p)
        self.assertEqual(len(items), 1)
        self.assertEqual(stats["bad_json"], 1)
        self.assertEqual(stats["missing_title"], 1)
        self.assertEqual(stats["bad_gold"], 1)

    def test_missing_file_is_empty_not_error(self):
        items, stats = load_gold(Path(self.dir) / "nope.jsonl")
        self.assertEqual(items, [])
        self.assertEqual(stats["loaded"], 0)


class TestBenchWorkflow(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp()
        self.gold = Path(self.dir) / "gold.jsonl"
        self.pend = Path(self.dir) / "pend.jsonl"
        self.judge = rule_judge([("spam", lambda i: "spam" in i["title"])])
        self.bench = Bench(
            judge=ReplayJudge(self.judge, version="v1"),
            gold_path=self.gold, pending_path=self.pend, pending_cap=10)

    def test_export_import_evaluate(self):
        recs = [
            ("1", {"title": "good one"}, [{"kind": "act", "value": "act", "reason": ""}]),
            ("2", {"title": "bad one"}, [{"kind": "feedback", "value": "骗人", "reason": ""}]),
        ]
        out = self.bench.export(recs, _cfg())
        self.assertEqual(out["gold_total"], 2)
        self.assertEqual(self.bench.import_pending()["imported"], 0)   # 无待标
        r = self.bench.evaluate()
        self.assertAlmostEqual(r["metrics"].recall, 1.0)

    def test_pool_surfaces_unjudged_hard_cases(self):
        """召回盲区主体是没有行为数据的那批——必须靠 pool 才能挖到。"""
        recs = [("1", {"title": "good"}, [{"kind": "act", "value": "act", "reason": ""}])]
        pool = [{"title": "good"},
                {"title": "spam deal A"}, {"title": "spam deal B"}]
        out = self.bench.export(recs, _cfg(), pool=pool)
        self.assertEqual(out["candidates"], 2)       # 两条被拒且未标注
        pend, _ = load_gold(self.pend)
        self.assertEqual(len(pend), 2)
        self.assertIn("拒因", pend[0].note)

    def test_pending_labels_flow_into_gold(self):
        """人工补标 → 并入 → 评测看到误伤。这正是待标文件的用途。"""
        recs = [("1", {"title": "good"}, [{"kind": "act", "value": "act", "reason": ""}])]
        self.bench.export(recs, _cfg(), pool=[{"title": "spam deal"}])
        pend, _ = load_gold(self.pend)
        pend[0].gold = "select"                       # 人工补标：其实是真羊毛
        pend[0].label_source = "manual"
        write_jsonl(self.pend, pend)
        out = self.bench.import_pending()
        self.assertEqual(out["imported"], 1)
        m = self.bench.evaluate()["metrics"]
        self.assertEqual(m.fn, 1)                    # 闸门误伤了这条真羊毛
        self.assertEqual(m.misses[0][0].label_source, "manual")
        self.assertEqual(dict(m.miss_by_reason), {"spam": 1})

    def test_fix_rule_then_miss_disappears(self):
        """补标 → 改规则 → 漏收消失。评测驱动改进的完整闭环。"""
        recs = [("1", {"title": "good"}, [{"kind": "act", "value": "act", "reason": ""}])]
        self.bench.export(recs, _cfg(), pool=[{"title": "spam deal"}])
        pend, _ = load_gold(self.pend)
        pend[0].gold = "select"                    # 人工判定：这条是真羊毛，误伤了
        write_jsonl(self.pend, pend)
        self.bench.import_pending()
        self.assertEqual(self.bench.evaluate()["metrics"].fn, 1)
        # 改规则：不再拦这条
        self.bench.judge = ReplayJudge(
            rule_judge([("spam", lambda i: "real spam" in i["title"])]), version="v2")
        m = self.bench.evaluate()["metrics"]
        self.assertEqual(m.fn, 0)
        self.assertEqual(m.tp, 2)
        self.assertEqual(m.precision, 1.0)

    def test_import_idempotent(self):
        recs = [("1", {"title": "spam deal"}, [{"kind": "act", "value": "act", "reason": ""}])]
        self.bench.export(recs, _cfg())
        first = self.bench.import_pending()["imported"]
        second = self.bench.import_pending()["imported"]
        self.assertEqual(first, second)

    def test_manual_survives_reexport(self):
        """人工标注是资产——自动重算不得覆盖。"""
        write_jsonl(self.gold, [_item("careful", "select", "manual")])
        self.bench.export(
            [("9", {"title": "careful"}, [{"kind": "feedback", "value": "过期", "reason": ""}])],
            _cfg())
        items, _ = load_gold(self.gold)
        self.assertEqual(len(items), 1)
        self.assertEqual(items[0].label_source, "manual")

    def test_reexport_keeps_labeled_pending(self):
        recs = [("1", {"title": "good"}, [{"kind": "act", "value": "act", "reason": ""}])]
        self.bench.export(recs, _cfg(), pool=[{"title": "spam deal"}])
        pend, _ = load_gold(self.pend)
        pend[0].gold = "select"
        write_jsonl(self.pend, pend)
        self.bench.export(recs, _cfg(), pool=[{"title": "spam deal"}])
        pend2, _ = load_gold(self.pend)
        self.assertEqual(pend2[0].gold, "select")    # 未导入的人工标注不丢

    def test_empty_gold_raises_with_guidance(self):
        with self.assertRaises(ValueError):
            self.bench.evaluate()

    def test_evaluate_version_changes_with_logic(self):
        recs = [("1", {"title": "good"}, [{"kind": "act", "value": "act", "reason": ""}])]
        self.bench.export(recs, _cfg())
        v1 = self.bench.evaluate()["version"]
        self.bench.judge = ReplayJudge(
            rule_judge([("spam", lambda i: False)]), version=None)
        self.assertNotEqual(v1, self.bench.evaluate()["version"])

    def test_judge_exception_counted_not_raised(self):
        recs = [("1", {"title": "good"}, [{"kind": "act", "value": "act", "reason": ""}])]
        self.bench.export(recs, _cfg())
        self.bench.judge = ReplayJudge(
            lambda i: (_ for _ in ()).throw(RuntimeError("api down")))
        m = self.bench.evaluate()["metrics"]
        self.assertEqual(m.errors, 1)
        self.assertIsNone(m.recall)

    def test_report_flags_all_reject_judge(self):
        """报告要显式警告全拒闸门——precision n/a 不是好消息。"""
        recs = [
            ("1", {"title": "a"}, [{"kind": "act", "value": "act", "reason": ""}]),
            ("2", {"title": "b"}, [{"kind": "act", "value": "act", "reason": ""}]),
        ]
        self.bench.export(recs, _cfg())
        self.bench.judge = ReplayJudge(
            rule_judge([("always", lambda i: True)]), version="v_reject_all")
        report = self.bench.evaluate()["report"]
        self.assertIn("precision n/a", report)
        self.assertIn("看 recall", report)

    def test_report_contains_error_count(self):
        recs = [("1", {"title": "a"}, [{"kind": "act", "value": "act", "reason": ""}])]
        self.bench.export(recs, _cfg())
        self.bench.judge = ReplayJudge(
            lambda i: (_ for _ in ()).throw(RuntimeError("x")))
        self.assertIn("调用错误", self.bench.evaluate()["report"])


if __name__ == "__main__":
    unittest.main()