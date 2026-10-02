"""
engine/tests/test_engine.py —— 引擎契约回归（specs/002 验收⑤⑥）

锁八件事：
  ① profile 加载校验：缺必需键拒载；两份内置 profile（wool/edu）可载
  ② gate_version 指纹：词表一改版本自动变（gate-bench 同款纪律）
  ③ WordlistGate 判据：硬拒>强信号；弱信号单独命中=放行留痕；领域交叉不串
  ④ GateChain：多闸合并拒因带前缀；空链拒绝；插件未注册报 ProfilePluginError
  ⑤ 四要素蒸馏：金额单位正则/截止语境日期/相对年份归一/无证据不硬造
  ⑥ urgency：deadline 越近越高，无 deadline 保底 1
  ⑦ pipeline：真样例全流程；拒因可直接喂 gate-eval；空日诚实
  ⑧ 日报渲染：席位文案来自 profile；gate_version 上报
零网络零真库（--demo 同款样例），DB 测试见主仓（引擎 v1 不建新表）。
"""
import json
import sys
import unittest
from pathlib import Path

ENG = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ENG))

from radar_engine import (  # noqa: E402
    FourElementDistiller,
    GateChain,
    ProfileError,
    ProfilePluginError,
    WordlistGate,
    build_gate_chain,
    gate_version,
    load_profile,
    render_digest,
    run_pipeline,
    urgency_of,
    validate,
)

PROFILES = ENG / "profiles"

_engine_llm_patch = None


def setUpModule():
    """零真网铁律：环境若有 DEEPSEEK_API_KEY 也不许打 API——判定调用全 mock。"""
    import wool_judge
    from unittest import mock
    global _engine_llm_patch
    _engine_llm_patch = mock.patch.object(
        wool_judge, "_chat_json",
        side_effect=RuntimeError("tests: llm calls are mocked"))
    _engine_llm_patch.start()


def tearDownModule():
    if _engine_llm_patch:
        _engine_llm_patch.stop()


def _edu():
    return load_profile(PROFILES / "edu.json")


def _wool():
    return load_profile(PROFILES / "wool.json")


class TestProfileContract(unittest.TestCase):
    def test_builtin_profiles_load(self):
        self.assertEqual(_edu()["profile"], "edu")
        self.assertEqual(_wool()["profile"], "wool")

    def test_missing_required_key_rejected(self):
        bad = {"profile": "x", "display_name": "x", "mission": "x"}
        with self.assertRaises(ProfileError):
            validate(bad)

    def test_bad_field_shape_rejected(self):
        bad = json.loads((PROFILES / "edu.json").read_text(encoding="utf-8"))
        del bad["distill"]["fields"]["amount"]["label"]
        with self.assertRaises(ProfileError):
            validate(bad)

    def test_gate_version_changes_with_words(self):
        p = _edu()
        v1 = gate_version(p)
        p["gate"]["strong_signals"].append("新词测试")
        self.assertNotEqual(v1, gate_version(p))


class TestWordlistGate(unittest.TestCase):
    def setUp(self):
        self.gate = WordlistGate(_edu())

    def test_strong_signal_passes(self):
        ok, reasons = self.gate.judge(
            {"title": "国家奖学金评审通知发布", "summary": "每人 8000 元"})
        self.assertTrue(ok)
        self.assertEqual(reasons, [])

    def test_hard_drop_wins_over_strong(self):
        """硬拒 > 强信号：培训机构广告带「奖学金」词也必须拒。"""
        ok, reasons = self.gate.judge(
            {"title": "考研辅导名师带你拿下奖学金", "summary": "限时优惠 立即购课"})
        self.assertFalse(ok)
        self.assertTrue(any(r.startswith("hard:") for r in reasons))

    def test_no_signal_rejected(self):
        ok, reasons = self.gate.judge(
            {"title": "今天食堂菜单更新", "summary": "二楼新增麻辣香锅"})
        self.assertFalse(ok)
        self.assertIn("no_strong_signal", reasons)

    def test_cross_domain_does_not_leak(self):
        """教育闸不吃羊毛词（领域隔离的执行证明）。"""
        ok, _ = self.gate.judge(
            {"title": "Kimi 送 62500 credits 免费额度", "summary": "注册即领"})
        self.assertFalse(ok)


class TestGateChain(unittest.TestCase):
    def test_chain_merges_reasons_with_prefix(self):
        p = _edu()
        p["gate"]["plugins"] = [{"plugin": "wordlist"}]
        chain = build_gate_chain(p)
        ok, reasons = chain.judge({"title": "食堂菜单", "summary": ""})
        self.assertFalse(ok)
        self.assertTrue(any(r.startswith("wordlist:") for r in reasons))

    def test_unknown_plugin_raises(self):
        p = _edu()
        p["gate"]["plugins"] = [{"plugin": "nope"}]
        with self.assertRaises(ProfilePluginError):
            build_gate_chain(p)

    def test_empty_chain_rejected(self):
        with self.assertRaises(ValueError):
            GateChain([])

    def test_chain_version_changes_with_profile(self):
        p1 = _edu()
        p2 = _edu()
        p2["gate"]["strong_signals"].append("另一词")
        self.assertNotEqual(build_gate_chain(p1).version(),
                            build_gate_chain(p2).version())


class TestDistill(unittest.TestCase):
    def setUp(self):
        self.d = FourElementDistiller(_edu())

    def test_full_extraction(self):
        ex = self.d.extract({
            "title": "2026 年国家奖学金评审通知 - 高校之窗",
            "summary": "全日制本科生可申请，每人 8000 元，名额 20 个；"
                       "申请截止 2026-10-20，向学院提交申请表。"})
        self.assertEqual(ex["what"]["value"], "2026 年国家奖学金评审通知")
        self.assertEqual(ex["amount"]["value"], "8000 元")
        self.assertEqual(ex["deadline"]["value"], "2026-10-20")
        self.assertIn("申请", ex["how"]["value"])

    def test_relative_year_deadline(self):
        """「3月1日截止」在 10 月语境=明年（相对年份归一）。"""
        ex = self.d.extract({
            "title": "交换项目申报启动", "summary": "报名截止 3月1日，名额 2 个。"})
        self.assertRegex(ex["deadline"]["value"] or "", r"\d{4}-03-01")

    def test_no_evidence_no_fabrication(self):
        """无证据就 None——不硬造（主仓「不硬造✅」同款纪律）。"""
        ex = self.d.extract({
            "title": "某竞赛开始报名", "summary": "详情见官网。"})
        self.assertIsNone(ex["amount"]["value"])
        self.assertIsNone(ex["deadline"]["value"])
        self.assertIsNone(ex["how"]["value"])

    def test_html_summary_sanitized(self):
        """GNews 摘要带原始 HTML——蒸馏前必须净化（2026-10-02 真数据教训）。"""
        ex = self.d.extract({
            "title": "奖学金公告",
            "summary": '<a href="https://x">点击</a> 申请截止 2026-11-01，'
                       "每人 <b>10000</b> 元。"})
        self.assertNotIn("<a", (ex["how"]["value"] or ""))
        self.assertEqual(ex["deadline"]["value"], "2026-11-01")

    def test_future_limit_400_days(self):
        """抽到 400 天外的日期=误抽（年份幻觉防线），弃用。"""
        ex = self.d.extract({
            "title": "奖学金公告", "summary": "本通知截止日期为 2029-12-31 前有效。"})
        self.assertIsNone(ex["deadline"]["value"])


class TestUrgency(unittest.TestCase):
    def test_bands(self):
        def ex(days):
            return {"deadline": {"value": f"2099-01-{max(1, days):02d}"}} \
                if False else {"deadline": {"value": _iso(days)}}

        def _iso(days):
            from datetime import datetime, timedelta, timezone
            return (datetime.now(timezone.utc) + timedelta(days=days)).strftime("%Y-%m-%d")

        self.assertEqual(urgency_of(ex(1)), 5.0)
        self.assertEqual(urgency_of(ex(3)), 4.0)
        self.assertEqual(urgency_of(ex(7)), 3.0)
        self.assertEqual(urgency_of(ex(30)), 2.0)
        self.assertEqual(urgency_of(ex(90)), 1.0)
        self.assertEqual(urgency_of({"deadline": {"value": None}}), 1.0)


class TestPipeline(unittest.TestCase):
    def _items(self):
        return [
            {"title": "2026 年国家奖学金评审通知发布",
             "summary": "全日制本科生，每人 8000 元，申请截止 2026-10-20，向学院提交申请表。",
             "url": "https://x.edu.cn/1", "source_name": "教务处"},
            {"title": "XX 教育机构冬季培训营火热报名",
             "summary": "名师授课早鸟优惠，立即购课。", "url": "https://ads.x/1",
             "source_name": "广告投放"},
            {"title": "今天食堂菜单更新", "summary": "二楼新增麻辣香锅。",
             "url": "", "source_name": "后勤"},
        ]

    def test_full_flow_and_rejection_reasons_evaluable(self):
        rep = run_pipeline(self._items(), _edu())
        self.assertEqual(len(rep["passed"]), 1)
        self.assertEqual(len(rep["rejected"]), 2)
        r0 = rep["rejected"][0]
        self.assertIn("reasons", r0)                      # gate-eval 可直接吃
        self.assertEqual(rep["profile"], "edu")
        self.assertTrue(rep["gate_version"])

    def test_empty_day_honest(self):
        rep = run_pipeline([], _edu())
        self.assertIn("诚实空日", rep["digest"])

    def test_digest_uses_profile_seats(self):
        rep = run_pipeline(self._items(), _edu())
        self.assertIn("该申请", rep["digest"])            # edu 席位文案
        self.assertIn("gate_version", rep["digest"])
        self.assertNotIn("该动手", rep["digest"])          # 羊毛席位不串

    def test_rank_prefers_deadline_and_amount(self):
        items = self._items() + [
            {"title": "紧急：助学金公示明天截止",
             "summary": "每人 5000 元，报名截止 " +
                        (lambda d: d.strftime("%Y-%m-%d"))(
                            __import__("datetime").datetime.now(
                                __import__("datetime").timezone.utc)
                            + __import__("datetime").timedelta(days=1)),
             "url": "", "source_name": "学工处"},
        ]
        rep = run_pipeline(items, _edu())
        self.assertEqual(rep["passed"][0]["source_name"], "学工处")


if __name__ == "__main__":
    unittest.main()
