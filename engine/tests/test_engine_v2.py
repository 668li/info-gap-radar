"""
engine/tests/test_engine_v2.py —— 引擎 v2 回归（specs/002 契约⑤⑥⑦）

锁十件事：
  ① LLMJudgeGate：admit 真假两路；异常/配额超限→放行兜底+计数（gate-bench 口径：
     API 抖动不是判定器的错）；版本=prompt 文件 sha256，改文件即变
  ② prompt 外置：相对路径对 profile 目录解析；缺文件抛 FileNotFoundError
  ③ 链式串联：edu profile wordlist+llm 双闸；gate_obs 上报
  ④ act.record 幂等（reason 前缀查重）；事件枚举来自 interaction 唯一真源
  ⑤ act.did：日报行序锚→回执；无行序记录报错；重复幂等
  ⑥ act.annotate：act/save/负回执沉底、👀 touch 永不沉（未观测≠负样本）
  ⑦ profile 隔离：t_interaction.profile_id 引擎域独立
  ⑧ governance：S4 信号函数注入生效；dry-run 零写库（无 PAUSED）；revive 透传幂等
  ⑨ eval 接 gate-bench：金标→P/R 报告，ai 血统注记
  ⑩ 测试零真网：wool_judge._chat_json 全程 mock（环境若有真 key 也不许打 API）

DB 用临时库（init_db），绝不碰 radar_live.db。
"""
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ENG = Path(__file__).resolve().parent.parent
ROOT = ENG.parent
sys.path.insert(0, str(ENG))
sys.path.insert(0, str(ROOT / "scripts"))

import wool_judge                       # noqa: E402
from db import init_db, get_connection  # noqa: E402
import db as db_mod                     # noqa: E402
import interaction                      # noqa: E402

from radar_engine.llm_gate import LLMJudgeGate          # noqa: E402
from radar_engine.gate import build_gate_chain          # noqa: E402
from radar_engine import act as act_layer               # noqa: E402
from radar_engine import governance                     # noqa: E402
from radar_engine.eval_cli import evaluate_profile_gate # noqa: E402
from radar_engine.profile import load_profile           # noqa: E402

PROFILES = ENG / "profiles"


def _edu():
    return load_profile(PROFILES / "edu.json")


def setUpModule():
    """零真网铁律：环境若有 DEEPSEEK_API_KEY 也不许打 API——判定调用全 mock。"""
    _patcher = mock.patch.object(
        wool_judge, "_chat_json",
        side_effect=RuntimeError("tests: llm calls are mocked"))
    _patcher.start()
    unittest.case._engine_llm_patch = _patcher


def tearDownModule():
    if hasattr(unittest.case, "_engine_llm_patch"):
        unittest.case._engine_llm_patch.stop()


class _TempDb:
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="eng2_")
        self.path = os.path.join(self.tmp, "t.db")
        init_db(self.path)
        self.conn = get_connection(self.path)
        self._orig = db_mod.get_connection.__defaults__
        db_mod.get_connection.__defaults__ = (self.path,)

    def tearDown(self):
        db_mod.get_connection.__defaults__ = self._orig
        self.conn.close()


class TestLLMGate(unittest.TestCase):
    def _gate(self, prompt_text="判定员提示词", max_daily=10):
        d = tempfile.mkdtemp()
        pf = Path(d) / "p.txt"
        pf.write_text(prompt_text, encoding="utf-8")
        prof = _edu()
        prof["_source_path"] = str(Path(d) / "edu.json")
        prof["gate"]["llm_judge"] = {"prompt_file": "p.txt", "max_daily": max_daily}
        return LLMJudgeGate(prof), d

    def test_admit_true_passes_false_rejects(self):
        gate, _ = self._gate()
        with mock.patch.object(wool_judge, "_chat_json",
                               return_value={"admit": True, "reason": "ok"}):
            self.assertEqual(gate.judge({"title": "奖学金公告"}), (True, []))
        with mock.patch.object(wool_judge, "_chat_json",
                               return_value={"admit": False, "reason": "无可申请动作"}):
            ok, reasons = gate.judge({"title": "已截止活动回顾"})
            self.assertFalse(ok)
            self.assertEqual(reasons, ["llm:无可申请动作"])
        self.assertEqual(gate.judged, 2)

    def test_api_failure_falls_back_and_counts(self):
        """API 抖动不是判定器的错：放行兜底，errors/fallbacks 如实计数。"""
        gate, _ = self._gate()
        with mock.patch.object(wool_judge, "_chat_json",
                               side_effect=RuntimeError("402 underfunded")):
            ok, reasons = gate.judge({"title": "x"})
        self.assertTrue(ok)
        self.assertEqual(reasons, [])
        self.assertEqual(gate.errors, 1)
        self.assertEqual(gate.fallbacks, 1)

    def test_quota_exceeded_falls_back(self):
        gate, _ = self._gate(max_daily=1)
        with mock.patch.object(wool_judge, "_chat_json",
                               return_value={"admit": True}):
            gate.judge({"title": "a"})
            ok, _ = gate.judge({"title": "b"})     # 超配额：兜底放行
        self.assertTrue(ok)
        self.assertEqual(gate.fallbacks, 1)
        self.assertEqual(gate.judged, 1)

    def test_version_tracks_prompt_file(self):
        gate1, d = self._gate(prompt_text="v1 判据")
        v1 = gate1.version()
        gate2, _ = self._gate(prompt_text="v2 判据（改了）")
        self.assertNotEqual(v1, gate2.version())

    def test_missing_prompt_file_raises(self):
        d = tempfile.mkdtemp()
        prof = _edu()
        prof["_source_path"] = str(Path(d) / "edu.json")
        prof["gate"]["llm_judge"] = {"prompt_file": "nope.txt"}
        with self.assertRaises(FileNotFoundError):
            LLMJudgeGate(prof)

    def test_chain_includes_llm_plugin(self):
        chain = build_gate_chain(_edu())
        self.assertEqual([n for n, _ in chain._gates], ["wordlist", "llm"])


class TestAct(_TempDb, unittest.TestCase):
    def test_record_idempotent_by_reason_prefix(self):
        r1 = act_layer.record(self.conn, "edu", "i501", "act",
                              "engine:edu:2026-10-02#3")
        r2 = act_layer.record(self.conn, "edu", "i501", "act",
                              "engine:edu:2026-10-02#3")
        self.assertTrue(r1["recorded"])
        self.assertFalse(r2["recorded"])
        n = self.conn.execute("SELECT COUNT(*) c FROM t_interaction").fetchone()["c"]
        self.assertEqual(n, 1)

    def test_unknown_event_rejected(self):
        with self.assertRaises(ValueError):
            act_layer.record(self.conn, "edu", "i1", "like_it", "r")

    def test_profile_isolation(self):
        act_layer.record(self.conn, "edu", "i1", "act", "r1")
        got = act_layer.receipts_for(self.conn, "wool", ["i1"])
        self.assertEqual(got, {})                     # wool 看不到 edu 的回执
        got2 = act_layer.receipts_for(self.conn, "edu", ["i1"])
        self.assertEqual(got2.get("i1"), ["act"])

    def test_did_uses_day_map(self):
        passed = [{"_raw_id": 901, "title": "A", "sunk": False},
                  {"_raw_id": 902, "title": "B", "sunk": False}]
        act_layer.save_day_map(self.conn, "edu", "2026-10-02", passed)
        out = act_layer.did(self.conn, "edu", 2, "2026-10-02")
        self.assertTrue(out["recorded"])
        self.assertEqual(out["title"], "B")
        with self.assertRaises(ValueError):
            act_layer.did(self.conn, "edu", 9, "2026-10-02")

    def test_annotate_sinks_acted_not_touch(self):
        act_layer.record(self.conn, "edu", "i901", "act", "done-1")
        act_layer.record(self.conn, "edu", "i903", "touch", "seen")
        passed = [{"_raw_id": 901, "title": "a"},
                  {"_raw_id": 902, "title": "b"},
                  {"_raw_id": 903, "title": "c"}]
        act_layer.annotate(passed, self.conn, "edu")
        self.assertTrue(passed[-1]["sunk"])           # act 沉底到尾
        self.assertEqual(passed[-1]["_raw_id"], 901)
        touch_rec = next(it for it in passed if it["_raw_id"] == 903)
        self.assertFalse(touch_rec["sunk"])           # 👀 touch 永不沉（未观测≠负样本）
        self.assertIn("touch", touch_rec["receipts"])

    def test_annotate_sinks_negative(self):
        act_layer.record(self.conn, "edu", "i902", "claim_fail", "x")
        passed = [{"_raw_id": 901, "title": "a"}, {"_raw_id": 902, "title": "b"}]
        act_layer.annotate(passed, self.conn, "edu")
        self.assertEqual(passed[-1]["_raw_id"], 902)


class TestGovernance(_TempDb, unittest.TestCase):
    def _source(self, sid=601, name="教育源", keyword_filter=""):
        self.conn.execute(
            """INSERT INTO t_source (id, profile_id, name, biz_url, source_type,
               status, keyword_filter) VALUES (?, 'edu', ?, 'https://x.org',
               'RSS', 'ACTIVE', ?)""", (sid, name, keyword_filter))
        self.conn.commit()

    def test_s4_signal_injection(self):
        """S4 用注入的领域信号函数：教育词表全脱轨才报信号。"""
        self._source()
        import source_health
        # 14 天内 10 条纯噪声标题 + 自定义信号函数全不命中 → 脱轨信号
        for i in range(10):
            self.conn.execute(
                "INSERT INTO t_raw_item (profile_id, source_id, content_hash,"
                " title, raw_content, url, fetched_at)"
                " VALUES ('edu', 601, ?, ?, '正文', 'https://x.org/i',"
                " '2026-10-01T00:00:00')",
                (f"h{i:064d}", f"噪声标题{i}"))
        self.conn.commit()
        rows = source_health.evaluate(self.conn, signal_fn=lambda t: "奖学金" in t)
        hit = [r for r in rows if r["id"] == 601]
        self.assertTrue(hit and any("脱轨" in s for s in hit[0]["signals"]))
        # 换教育信号函数且标题带领域词 → 不脱轨
        for i in range(10):
            self.conn.execute(
                "UPDATE t_raw_item SET title=? WHERE source_id=601 AND title=?",
                (f"奖学金通知{i}", f"噪声标题{i}"))
        self.conn.commit()
        fn = governance.domain_signal_fn(_edu())
        rows2 = source_health.evaluate(self.conn, signal_fn=fn)
        self.assertFalse(any(r["id"] == 601 and any("脱轨" in s for s in r["signals"])
                             for r in rows2))

    def test_evaluate_sources_dry_run_never_pauses(self):
        """纪律保真：引擎治理缺省 dry-run，阶梯只报告不动 status。"""
        self._source(sid=602, name="死源")
        rep = governance.evaluate_sources(self.conn, _edu())
        self.assertTrue(rep["dry_run"])
        row = self.conn.execute("SELECT status FROM t_source WHERE id=602").fetchone()
        self.assertEqual(row["status"], "ACTIVE")

    def test_revive_passthrough_idempotent(self):
        self.conn.execute(
            "UPDATE t_source SET status='PAUSED' WHERE id=601")
        self._source(sid=601)  # 已在上面插入；确保存在
        self.conn.execute(
            "INSERT OR IGNORE INTO t_source (id, profile_id, name, biz_url,"
            " source_type, status) VALUES (601, 'edu', 'p', 'https://p.org',"
            " 'RSS', 'PAUSED')")
        self.conn.commit()
        out = governance.revive_sources(self.conn, [601], reason="t", dry_run=False)
        self.assertIn("revived", json.dumps(out))
        out2 = governance.revive_sources(self.conn, [601], reason="t2", dry_run=False)
        self.assertIn("skipped", json.dumps(out2))    # 幂等：非 PAUSED 进 skipped


class TestEval(_TempDb, unittest.TestCase):
    def test_gate_evaluable_via_gate_bench(self):
        gold = "\n".join(json.dumps(r, ensure_ascii=False) for r in [
            {"case_id": "1", "title": "国家奖学金申请公告", "summary": "申请截止 10 月",
             "gold": "select", "label_source": "ai"},
            {"case_id": "2", "title": "食堂菜单更新", "summary": "麻辣香锅",
             "gold": "reject", "label_source": "ai"},
            {"case_id": "3", "title": "培训机构促销", "summary": "立即购课",
             "gold": "reject", "label_source": "ai"},
        ]) + "\n"
        p = Path(self.tmp) / "gold.jsonl"
        p.write_text(gold, encoding="utf-8")
        out = evaluate_profile_gate(_edu(), str(p))
        m = out["metrics"]
        self.assertEqual(m.judged, 3)
        self.assertIn("precision", out["report"])
        self.assertIn("ai 血统不得与行为真值混读", out["report"])


if __name__ == "__main__":
    unittest.main()
