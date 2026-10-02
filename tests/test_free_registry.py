"""
tests/test_free_registry.py — 免费模型注册表 diff 通道（2026-09-30 ADR 0012 阶段 4）

这个通道存在的理由：本项目最大的失败模式不是漏报而是**误报**（用户实测置顶
三条全部要花钱，闸门补了三次仍漏）。根因是「是否免费」一直靠 LLM 语义判断。
改成轮询结构化价格注册表做 diff，「免费」从猜测变成后缀断言。

锁八件事：
  ① OpenRouter 按 `:free` 后缀判，**不按 pricing==0**
  ② Vercel Gateway 按 `-free` 后缀判
  ③ models.dev 按 0 值判但必须打 self_host_only，本地条目默认不计入
  ④ diff 只报真正新增（幂等：重复轮询不重复报）
  ⑤ 冷启动只建基线不产条目（否则 646 条存量把日报淹掉）
  ⑥ 端点失败记 degraded 且**不动旧快照**（否则下轮全变"新增"）
  ⑦ 出网守卫：非白名单 host / 非 https 一律拒绝
  ⑧ to_items 产出的标题能被下游词表闸命中

零依赖：仅标准库 unittest；不发真实网络请求（_fetch_json 一律 mock）。
"""
import os
import shutil
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))

from db import init_db, get_connection  # noqa: E402
import db  # noqa: E402
import free_registry as fr  # noqa: E402


class TestExtractors(unittest.TestCase):
    """三个 extractor 各自的免费判据。"""

    def test_openrouter_uses_suffix_not_zero_price(self):
        """核心纪律①：按 `:free` 后缀判，**不**比较 pricing==0。

        反例构造：pricing 全 0 但 id 无 `:free` 后缀 → 不该算免费。
        这条如果写成按 0 值判，就会把非免费条目误报——正是置顶翻车的机理。
        """
        payload = {"data": [
            {"id": "nvidia/nemotron:free", "context_length": 256000,
             "pricing": {"prompt": "0", "completion": "0"}},
            {"id": "openai/gpt-5", "context_length": 400000,
             "pricing": {"prompt": "0", "completion": "0"}},  # 0 值但无免费后缀
        ]}
        out = fr.extract_openrouter(payload)
        self.assertIn("nvidia/nemotron:free", out)
        self.assertNotIn("openai/gpt-5", out,
                         "pricing 为 0 不等于免费：判据必须是 :free 后缀")
        self.assertEqual(out["nvidia/nemotron:free"]["context"], 256000)
        self.assertEqual(out["nvidia/nemotron:free"]["provider"], "nvidia")

    def test_vercel_uses_dash_free_suffix(self):
        payload = {"data": [
            {"id": "inclusionai/ling-3.1-flash-free", "pricing": {"input": "0", "output": "0"}},
            {"id": "some/model", "pricing": {"input": "0", "output": "0"}},
        ]}
        out = fr.extract_vercel_gateway(payload)
        self.assertIn("inclusionai/ling-3.1-flash-free", out)
        self.assertNotIn("some/model", out)
        self.assertEqual(out["inclusionai/ling-3.1-flash-free"]["free_by"],
                         "id 后缀 -free")

    def test_models_dev_flags_self_host_only(self):
        """核心纪律③：models.dev 的 0 值里混着「本地自托管不计费」条目。

        cloudflare/@cf/* 这类是你自己跑不花钱，不是白给额度。必须打标并默认排除。
        """
        payload = {
            "cloudflare": {"models": {"@cf/meta-llama/llama-3": {
                "cost": {"input": 0, "output": 0}, "limit": 8192}}},
            "zhipuai": {"models": {"glm-4.7-flash": {
                "cost": {"input": 0, "output": 0}, "limit": 131072}}},
            "openai": {"models": {"gpt-5": {
                "cost": {"input": 0.00125, "output": 0.01}}}},
        }
        out = fr.extract_models_dev(payload)
        self.assertTrue(out["cloudflare/@cf/meta-llama/llama-3"]["self_host_only"],
                        "cloudflare 本地条目未被标为 self_host_only")
        self.assertFalse(out["zhipuai/glm-4.7-flash"]["self_host_only"],
                         "zhipuai 零价被误判成 self_host_only")
        self.assertNotIn("openai/gpt-5", out, "非零价条目被误收")

    def test_is_self_host_only_markers(self):
        for p in ("cloudflare", "lmstudio", "ollama", "llamafile", "localai",
                  "VLLM", "koboldcpp"):
            self.assertTrue(fr.is_self_host_only(p), f"{p} 应判为本地自托管")
        for p in ("zhipuai", "openai", "google", "deepseek", "moonshotai"):
            self.assertFalse(fr.is_self_host_only(p), f"{p} 不该判为本地自托管")

    def test_extractors_survive_malformed_payload(self):
        """畸形返回不得抛——poll 依赖 extractor 不炸。"""
        for bad in ({}, {"data": None}, {"data": [None, 42]}, []):
            self.assertIsInstance(fr.extract_openrouter(bad), dict)
            self.assertIsInstance(fr.extract_vercel_gateway(bad), dict)
        for bad in ({}, {"x": None}, {"x": {"models": None}}, {"x": {"models": {"m": None}}}):
            self.assertIsInstance(fr.extract_models_dev(bad), dict)

    def test_extractors_survive_non_numeric_cost(self):
        payload = {"p": {"models": {"m": {"cost": {"input": "N/A", "output": None}}}}}
        self.assertEqual(fr.extract_models_dev(payload), {})


class TestDiff(unittest.TestCase):
    def test_only_genuinely_new_reported(self):
        cur = {"a:free": {"registry": "openrouter"}, "b:free": {"registry": "openrouter"}}
        prev = {"a:free": {"registry": "openrouter"}}
        new = fr.diff_new_free(cur, prev)
        self.assertEqual([m["id"] for m in new], ["b:free"])

    def test_self_host_excluded_by_default(self):
        cur = {"local/x": {"self_host_only": True}, "z:free": {"self_host_only": False}}
        self.assertEqual([m["id"] for m in fr.diff_new_free(cur, {})], ["z:free"])
        self.assertEqual(
            sorted(m["id"] for m in fr.diff_new_free(cur, {}, include_self_host=True)),
            ["local/x", "z:free"])

    def test_idempotent_second_pass_is_empty(self):
        cur = {"a:free": {"registry": "openrouter"}}
        first = fr.diff_new_free(cur, {})
        second = fr.diff_new_free(cur, {k: v for k, v in cur.items()})
        self.assertEqual(len(first), 1)
        self.assertEqual(second, [], "重复轮询不该重复报")


class TestOutboundGuard(unittest.TestCase):
    """出网守卫：host 白名单 + https（纵深防御，URL 本身来自模块常量）。"""

    def test_non_https_rejected(self):
        with self.assertRaises(ValueError):
            fr._guarded_url("http://openrouter.ai/api/v1/models")

    def test_non_allowlisted_host_rejected(self):
        for bad in ("https://evil.example.com/x", "https://169.254.169.254/latest",
                    "https://localhost/x", "https://10.0.0.1/x"):
            with self.assertRaises(ValueError, msg=bad):
                fr._guarded_url(bad)

    def test_allowlisted_host_accepted(self):
        """白名单 host 走 DNS 校验；离线环境用 mock 掉 getaddrinfo。"""
        import socket
        fake = [(2, 1, 6, "", ("93.184.216.34", 443))]
        with mock.patch.object(socket, "getaddrinfo", return_value=fake):
            self.assertTrue(fr._guarded_url(fr.OPENROUTER_URL).startswith("https://"))

    def test_private_resolution_rejected(self):
        """白名单 host 若解析到私网/环回 → 拒绝（防 DNS rebinding）。"""
        import socket
        fake = [(2, 1, 6, "", ("127.0.0.1", 443))]
        with mock.patch.object(socket, "getaddrinfo", return_value=fake):
            with self.assertRaises(ValueError):
                fr._guarded_url(fr.OPENROUTER_URL)


class TestToItems(unittest.TestCase):
    def test_title_carries_signal_words(self):
        """产出的标题要能被下游词表闸（score_core SIGNAL_STRONG）直接命中，
        否则这个通道的条目会被当普通新闻丢掉。"""
        import score_core
        items = fr.to_items([{"id": "nvidia/nemotron:free", "registry": "openrouter",
                              "provider": "nvidia", "context": 256000,
                              "free_by": "id 后缀 :free", "self_host_only": False}])
        self.assertEqual(len(items), 1)
        self.assertIn("【新免费】", items[0]["title"])
        tags = score_core.signal_tags(items[0]["title"])
        self.assertTrue(tags, f"标题未命中任何信号词，会被下游闸丢掉：{items[0]['title']}")
        self.assertIn("256,000", items[0]["title"])

    def test_summary_states_self_host_truthfully(self):
        items = fr.to_items([{"id": "cloudflare/@cf/x", "registry": "models_dev",
                              "provider": "cloudflare", "free_by": "cost==0",
                              "self_host_only": True}])
        self.assertIn("本地不计费", items[0]["summary"])

    def test_empty_input(self):
        self.assertEqual(fr.to_items([]), [])


class TestPollDb(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.mkdtemp(prefix="freereg_db_")
        self.path = os.path.join(self.tmpdir, "freereg_test.db")
        init_db(self.path)
        self.conn = get_connection(self.path)
        self._orig_defaults = db.get_connection.__defaults__
        db.get_connection.__defaults__ = (self.path,)

    def tearDown(self):
        db.get_connection.__defaults__ = self._orig_defaults
        self.conn.close()
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def _fake(self, payload, registry="openrouter"):
        return mock.patch.object(fr, "_fetch_json", return_value=payload)

    def test_cold_start_baselines_without_emitting(self):
        """核心纪律⑤：首轮只建基线。否则 646 条存量会把日报一次性淹掉。"""
        payload = {"data": [{"id": f"m{i}:free", "context_length": 1000}
                            for i in range(5)]}
        with self._fake(payload):
            rep = fr.poll(self.conn, registries=("openrouter",))
        self.assertEqual(rep["new"], [], "冷启动不应产出条目")
        self.assertEqual(len(rep["baselined"]), 1)
        self.assertEqual(rep["baselined"][0]["total_free"], 5)
        # 基线已落库
        self.assertEqual(len(fr.load_snapshot(self.conn, "openrouter")), 5)

    def test_second_pass_reports_only_new_arrivals(self):
        p1 = {"data": [{"id": "a:free", "context_length": 1000}]}
        p2 = {"data": [{"id": "a:free", "context_length": 1000},
                       {"id": "b:free", "context_length": 2000}]}
        with self._fake(p1):
            fr.poll(self.conn, registries=("openrouter",))
        with self._fake(p2):
            rep = fr.poll(self.conn, registries=("openrouter",))
        self.assertEqual([m["id"] for m in rep["new"]], ["b:free"])

    def test_emit_baseline_overrides_cold_start(self):
        payload = {"data": [{"id": "a:free", "context_length": 1000}]}
        with self._fake(payload):
            rep = fr.poll(self.conn, registries=("openrouter",), emit_baseline=True)
        self.assertEqual([m["id"] for m in rep["new"]], ["a:free"])
        self.assertEqual(rep["baselined"], [])

    def test_failure_keeps_previous_snapshot(self):
        """核心纪律⑥：端点挂掉时**不动旧快照**。

        若失败时清空快照，下一轮全部条目都会变「新增」——历史垃圾淹没日报。
        """
        p1 = {"data": [{"id": "a:free", "context_length": 1000}]}
        with self._fake(p1):
            fr.poll(self.conn, registries=("openrouter",))
        with mock.patch.object(fr, "_fetch_json",
                               side_effect=OSError("network down")):
            rep = fr.poll(self.conn, registries=("openrouter",))
        self.assertEqual(len(rep["degraded"]), 1)
        self.assertEqual(rep["new"], [])
        self.assertEqual(len(fr.load_snapshot(self.conn, "openrouter")), 1,
                         "失败轮把快照清了")

    def test_dry_run_does_not_write_snapshot(self):
        payload = {"data": [{"id": "a:free", "context_length": 1000}]}
        with self._fake(payload):
            rep = fr.poll(self.conn, registries=("openrouter",), dry_run=True,
                          emit_baseline=True)
        self.assertEqual(len(rep["new"]), 1)
        self.assertEqual(fr.load_snapshot(self.conn, "openrouter"), {},
                         "dry-run 写了快照")

    def test_snapshot_key_fits_column_width(self):
        """config_key 是 VARCHAR(40)，前缀+注册表名不能超。"""
        for name in fr.EXTRACTORS:
            key = fr.SNAPSHOT_KEY_PREFIX + name
            self.assertLessEqual(len(key), 40, f"{key} 超 40 字符")

    def test_snapshot_survives_corrupt_value(self):
        db.set_config(self.conn, fr.SNAPSHOT_KEY_PREFIX + "openrouter", "not-json{")
        self.assertEqual(fr.load_snapshot(self.conn, "openrouter"), {})


if __name__ == "__main__":
    unittest.main()
