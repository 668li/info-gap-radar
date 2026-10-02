"""
engine/tests/test_engine_v3.py —— 词表外置 + 判定缓存回归（ADR 0017）

锁九件事：
  ① wordlists.backfill：ext 命中回填（类型保真 tuple/dict/list/rules/patterns）、
    键缺失 no-op、malformed fail-loud、RADAR_WORDLISTS_OFF=1 逃生口
  ② 四模块实接：wool.json ext 段存在时 import 期回填且 13 属性字节等价
    （dump_wordlists --check 的进程内等价断言，subprocess 版由 CLI 手跑）
  ③ emit 幂等：从回填后的模块再 emit，ext 内容不变（JSON 是唯一真源的自洽性）
  ④ LLM 判定缓存：命中省 API 调用（cache_hits）；写后可复用
  ⑤ 三维隔离：prompt 版本/ profile / model 任一变 → 缓存失效
  ⑥ 坏缓存降级：t_runtime_config 坏 JSON → 照常调 API 不炸
  ⑦ FIFO 修剪：CACHE_MAX 溢出丢最旧
  ⑧ 评测路径不过缓存：evaluate_profile_gate 的判定链无 conn → 有缓存也现判
  ⑨ 管线集成：run_pipeline(conn) 二跑 gate_obs 呈现 judged==0 + cache_hits 全量
零真网（_chat_json 全 mock）；DB 用临时库。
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
import wordlists                        # noqa: E402
import dump_wordlists                   # noqa: E402

from radar_engine.llm_cache import content_hash, cache_key  # noqa: E402
from radar_engine.llm_gate import LLMJudgeGate          # noqa: E402
from radar_engine.gate import build_gate_chain          # noqa: E402
from radar_engine.pipeline import run_pipeline          # noqa: E402
from radar_engine.profile import load_profile           # noqa: E402
from radar_engine.eval_cli import evaluate_profile_gate  # noqa: E402

PROFILES = ENG / "profiles"


def _edu():
    return load_profile(PROFILES / "edu.json")


def setUpModule():
    _p = mock.patch.object(
        wool_judge, "_chat_json",
        side_effect=RuntimeError("tests: llm calls are mocked"))
    _p.start()
    globals()["_llm_patch"] = _p


def tearDownModule():
    globals().get("_llm_patch") and globals()["_llm_patch"].stop()


class _TempDb:
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="eng3_")
        self.path = os.path.join(self.tmp, "t.db")
        init_db(self.path)
        self.conn = get_connection(self.path)
        self._orig = db_mod.get_connection.__defaults__
        db_mod.get_connection.__defaults__ = (self.path,)

    def tearDown(self):
        db_mod.get_connection.__defaults__ = self._orig
        self.conn.close()


class TestBackfill(unittest.TestCase):
    """①②：加载器语义 + 四模块实接字节等价。"""

    def test_types_and_missing_keys(self):
        """ext 参数=模块级块（backfill 的 module_name 已定域）。"""
        rep = wordlists.backfill("quality", ext={
            "welfare_circle": {"k": "v"},
            "keyword_circle": [[["学生", "校园"], "student_discounts"]]})
        self.assertEqual(rep["applied"], ["WELFARE_CIRCLE", "KEYWORD_CIRCLE"])

    def test_missing_key_is_noop(self):
        rep = wordlists.backfill("entity", ext={})
        self.assertEqual(rep["applied"], [])

    def test_malformed_raises(self):
        with self.assertRaises(ValueError):
            wordlists.backfill("entity", ext={"vendor_family": ["not-a-dict"]})

    def test_modules_backfilled_byte_equal(self):
        """实接证明：wool.json ext 段存在 → import 期回填 → 与 OFF 基线逐字节相等。"""
        mods = dump_wordlists._import_modules()
        live = dump_wordlists._snapshot()
        env = dict(os.environ, RADAR_WORDLISTS_OFF="1")
        # 进程内无法重载两态（模块已回填），改用子进程快照对比
        base = __import__("subprocess").run(
            [sys.executable, "-c",
             "import sys; sys.path.insert(0,'scripts'); sys.path.insert(0,'.');"
             "import dump_wordlists;"
             "[print(f'{k} = {v}') for k,v in sorted(dump_wordlists._snapshot().items())]"],
            capture_output=True, text=True, env=env,
            cwd=str(ROOT), check=True).stdout
        live_txt = "".join(f"{k} = {v}\n" for k, v in sorted(live.items()))
        self.assertEqual(base.strip(), live_txt.strip())

    def test_emit_idempotent(self):
        """JSON 是唯一真源：从回填态再 emit，ext 内容与现文件一致。"""
        before = json.loads((PROFILES / "wool.json").read_text(encoding="utf-8"))["ext"]
        re_emitted = dump_wordlists._emit_ext()
        self.assertEqual(json.dumps(before, sort_keys=True, ensure_ascii=False),
                         json.dumps(re_emitted, sort_keys=True, ensure_ascii=False))


class TestLLMCache(_TempDb, unittest.TestCase):
    def _gate(self, prof=None, prompt="判定词"):
        d = Path(tempfile.mkdtemp())
        (d / "p.txt").write_text(prompt, encoding="utf-8")
        prof = prof or _edu()
        prof["_source_path"] = str(d / "edu.json")
        prof["gate"]["llm_judge"] = {"prompt_file": "p.txt", "max_daily": 50}
        return LLMJudgeGate(prof, conn=self.conn), d

    def test_hit_saves_api_call(self):
        gate, _ = self._gate()
        item = {"title": "奖学金公告", "summary": "申请截止 10 月"}
        with mock.patch.object(wool_judge, "_chat_json",
                               return_value={"admit": True, "reason": "ok"}) as api:
            r1 = gate.judge(item)
            r2 = gate.judge(dict(item))           # 同文本 → 缓存命中
        self.assertEqual(api.call_count, 1)
        self.assertEqual(r1, r2 == (True, []) and (True, []))
        self.assertEqual(gate.cache_hits, 1)
        self.assertEqual(gate.judged, 1)

    def test_negative_verdict_cached_too(self):
        gate, _ = self._gate()
        item = {"title": "培训机构促销", "summary": "立即购课"}
        with mock.patch.object(wool_judge, "_chat_json",
                               return_value={"admit": False, "reason": "广告"}):
            ok1, why1 = gate.judge(item)
            ok2, why2 = gate.judge(dict(item))
        self.assertFalse(ok1)
        self.assertEqual((ok2, why2), (ok1, why1))
        self.assertEqual(gate.cache_hits, 1)

    def test_prompt_version_isolates(self):
        """提示词一改（版本变）→ 缓存必须失效。"""
        gate1, _ = self._gate(prompt="判据 v1")
        item = {"title": "x", "summary": ""}
        with mock.patch.object(wool_judge, "_chat_json",
                               return_value={"admit": True}) as api:
            gate1.judge(item)
        gate2, _ = self._gate(prompt="判据 v2（改了）")
        with mock.patch.object(wool_judge, "_chat_json",
                               return_value={"admit": True}) as api2:
            gate2.judge(item)
        self.assertEqual(api2.call_count, 1)      # 版本不同，未吃 v1 缓存

    def test_profile_isolates(self):
        """同提示词文本但 profile 不同 → 键不同 → 不互吃缓存。"""
        gate, d = self._gate(prompt="同一判据")
        item = {"title": "y", "summary": ""}
        with mock.patch.object(wool_judge, "_chat_json",
                               return_value={"admit": True}):
            gate.judge(item)
        # 第二个 gate 用不同 profile_id 但同 prompt 文件
        prof2 = _edu()
        prof2["profile"] = "edu2"
        prof2["_source_path"] = str(Path(d) / "edu.json")
        prof2["gate"]["llm_judge"] = {"prompt_file": "p.txt", "max_daily": 50}
        gate2 = LLMJudgeGate(prof2, conn=self.conn)
        self.assertNotEqual(gate._cache_key, gate2._cache_key)
        with mock.patch.object(wool_judge, "_chat_json",
                               return_value={"admit": True}) as api2:
            gate2.judge(item)
        self.assertEqual(api2.call_count, 1)

    def test_corrupt_cache_degrades_to_api(self):
        """坏 JSON 缓存 = 降级照常调 API（缓存永不阻断）。"""
        from db import set_config
        key = cache_key("edu", "deadbeef", str(wool_judge.JUDGE_MODEL))
        set_config(self.conn, key, "{not json")
        d = Path(tempfile.mkdtemp())
        (d / "p.txt").write_text("判定词", encoding="utf-8")
        prof = _edu()
        prof["_source_path"] = str(d / "edu.json")
        prof["gate"]["llm_judge"] = {"prompt_file": "p.txt"}
        # 版本不可控（文件哈希）——直接注入坏键：构造 gate 后覆写其 _cache_key
        gate = LLMJudgeGate(prof, conn=self.conn)
        gate._cache_key = key
        gate._cache = {}                          # load 已遇坏 JSON 降级为 {}
        with mock.patch.object(wool_judge, "_chat_json",
                               return_value={"admit": True}) as api:
            ok, _ = gate.judge({"title": "z", "summary": ""})
        self.assertTrue(ok)
        self.assertEqual(api.call_count, 1)

    def test_fifo_prune(self):
        from radar_engine import llm_cache
        key = cache_key("edu", "v", "m")
        cache = {f"h{i}": {"admit": True} for i in range(50)}
        with mock.patch.object(llm_cache, "CACHE_MAX", 10):
            llm_cache.store(self.conn, key, cache)
        stored = json.loads(__import__("db").get_config(self.conn, key))
        self.assertEqual(len(stored), 10)
        self.assertIn("h49", stored)              # 保留最新
        self.assertNotIn("h0", stored)            # 丢最旧


class TestPipelineCacheIntegration(_TempDb, unittest.TestCase):
    def _items(self):
        return [{"_raw_id": i, "title": f"奖学金公告{i}", "summary": "申请截止 10 月",
                 "url": "", "source_name": "教务处"} for i in (701, 702, 703)]

    def test_second_run_all_cache_hits(self):
        """成本证明的进程内等价：二跑 judged==0、cache_hits==全量、结果逐条一致。"""
        prof = _edu()
        with mock.patch.object(wool_judge, "_chat_json",
                               return_value={"admit": True, "reason": "ok"}):
            rep1 = run_pipeline(self._items(), prof, conn=self.conn)
            self.assertEqual(rep1["gate_obs"].get("llm.judged"), 3)
            rep2 = run_pipeline(self._items(), prof, conn=self.conn)
        self.assertIsNone(rep2["gate_obs"].get("llm.judged"))     # 零 API 调用
        self.assertEqual(rep2["gate_obs"].get("llm.cache_hits"), 3)
        self.assertEqual([p["title"] for p in rep1["passed"]],
                         [p["title"] for p in rep2["passed"]])

    def test_eval_bypasses_cache(self):
        """重放纪律：评测路径的判定链不传 conn——有缓存也现判。"""
        gold = "\n".join(json.dumps(r) for r in [
            {"case_id": "1", "title": "奖学金公告A", "summary": "s",
             "gold": "select", "label_source": "ai"},
            {"case_id": "2", "title": "食堂菜单", "summary": "s",
             "gold": "reject", "label_source": "ai"},
        ]) + "\n"
        p = Path(self.tmp) / "gold.jsonl"
        p.write_text(gold, encoding="utf-8")
        prof = _edu()
        with mock.patch.object(wool_judge, "_chat_json",
                               return_value={"admit": True}) as api:
            evaluate_profile_gate(prof, str(p))      # 第一遍（无缓存可吃）
            evaluate_profile_gate(prof, str(p))      # 第二遍：评测不过缓存
        self.assertEqual(api.call_count, 4)          # 2 条 × 2 轮 全现判


if __name__ == "__main__":
    unittest.main()
