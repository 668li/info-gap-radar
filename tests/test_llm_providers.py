"""多提供方注册表回归（2026-10-03 DeepSeek 402 停摆事故的直接对策）。

覆盖：402 自动切换到阶跃星辰 / 无 key 跳过 / response_format 不支持去参重试 /
数组模式类型严格 / 端点守卫（协议/域名白名单 + 私网 IP）/ 诊断文案可行动 /
状态行不含密钥 / 顺序可环境变量覆盖。全部 mock，零网络零 DB。
"""
import os
import socket
import sys
import unittest
import urllib.error
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))

import llm_providers  # noqa: E402


def _http(code: int, msg: str = "err") -> urllib.error.HTTPError:
    return urllib.error.HTTPError("https://api.x", code, msg, {}, None)


def _dns_public() -> mock.patch:
    """端点守卫的 DNS 解析隔离（单测环境无 DNS：getaddrinfo Errno 11001）。"""
    return mock.patch.object(
        llm_providers.socket, "getaddrinfo",
        return_value=[(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("47.103.1.2", 443))])


class TestFallbackOrder(unittest.TestCase):
    """402/429/5xx/超时 → 自动切下一家（顺序 deepseek → stepfun）。"""

    def setUp(self):
        self.env = {"DEEPSEEK_API_KEY": "sk-ds", "STEP_API_KEY": "sk-step"}
        self.dns = _dns_public()
        self.dns.start()
        self.addCleanup(self.dns.stop)

    def test_402_deepseek_falls_to_stepfun(self):
        def fake_post(url, key, payload, timeout):
            if "deepseek" in url:
                raise _http(402, "Payment Required")
            return '{"ok": 1}'
        with mock.patch.dict(os.environ, self.env, clear=True):
            with mock.patch.object(llm_providers, "_post", side_effect=fake_post):
                out, used = llm_providers.chat_json("sys", "user")
        self.assertEqual(out, {"ok": 1})
        self.assertEqual(used, "stepfun")
        self.assertEqual(llm_providers.last_used(), ("stepfun", "step-3.5-flash"))

    def test_both_fail_aggregates_both_errors(self):
        def fake_post(url, key, payload, timeout):
            raise _http(402, "Payment Required")
        with mock.patch.dict(os.environ, self.env, clear=True):
            with mock.patch.object(llm_providers, "_post", side_effect=fake_post):
                with self.assertRaises(RuntimeError) as ctx:
                    llm_providers.chat_json("sys", "user")
        msg = str(ctx.exception)
        self.assertIn("deepseek", msg)
        self.assertIn("stepfun", msg)
        self.assertIn("402", msg)

    def test_only_stepfun_key_uses_stepfun_only(self):
        seen = []

        def fake_post(url, key, payload, timeout):
            seen.append(url)
            return '{"ok": 1}'
        with mock.patch.dict(os.environ, {"STEP_API_KEY": "sk-step"}, clear=True):
            with mock.patch.object(llm_providers, "_post", side_effect=fake_post):
                _out, used = llm_providers.chat_json("sys", "user")
        self.assertEqual(used, "stepfun")
        self.assertEqual(len(seen), 1)
        self.assertIn("stepfun.com", seen[0])

    def test_no_key_at_all_raises_actionable(self):
        with mock.patch.dict(os.environ, {}, clear=True):
            with self.assertRaises(RuntimeError) as ctx:
                llm_providers.chat_json("sys", "user")
        self.assertIn("STEP_API_KEY", str(ctx.exception))
        self.assertIn("DEEPSEEK_API_KEY", str(ctx.exception))

    def test_order_env_override(self):
        with mock.patch.dict(os.environ, {"RADAR_LLM_PROVIDERS": "stepfun,deepseek"}, clear=True):
            self.assertEqual(llm_providers.order(), ["stepfun", "deepseek"])


class TestParseAndParamFallback(unittest.TestCase):
    """JSON 松解析三级 + response_format 不支持去参重试 + 数组模式类型严格。"""

    def setUp(self):
        dns = _dns_public()
        dns.start()
        self.addCleanup(dns.stop)

    def test_fenced_json_parsed(self):
        raw = '```json\n{"admit": true, "confidence": 0.9}\n```'
        self.assertEqual(llm_providers._parse_json_loose(raw),
                         {"admit": True, "confidence": 0.9})

    def test_prose_wrapped_json_parsed(self):
        raw = '好的，结果如下：{"admit": false} 以上。'
        self.assertEqual(llm_providers._parse_json_loose(raw), {"admit": False})

    def test_response_format_unsupported_retries_without_it(self):
        calls = []

        def fake_post(url, key, payload, timeout):
            calls.append(payload)
            if "response_format" in payload:
                raise _http(400, "response_format not supported")
            return '{"ok": 1}'
        with mock.patch.dict(os.environ, {"DEEPSEEK_API_KEY": "sk"}, clear=True):
            with mock.patch.object(llm_providers, "_post", side_effect=fake_post):
                out, used = llm_providers.chat_json("sys", "user")
        self.assertEqual(len(calls), 2)
        self.assertNotIn("response_format", calls[1])
        self.assertEqual(used, "deepseek")

    def test_empty_content_retries_with_3x_budget(self):
        """推理型模型吃光 max_tokens → 同提供方 3 倍预算重试一次（2026-10-04 生产实测）。"""
        calls = []

        def fake_post(url, key, payload, timeout):
            calls.append(payload["max_tokens"])
            return "" if payload["max_tokens"] == 2000 else '{"ok": 1}'
        with mock.patch.dict(os.environ, {"DEEPSEEK_API_KEY": "sk"}, clear=True):
            with mock.patch.object(llm_providers, "_post", side_effect=fake_post):
                out, used = llm_providers.chat_json("sys", "user", max_tokens=2000)
        self.assertEqual(calls, [2000, 6000])
        self.assertEqual(out, {"ok": 1})
        self.assertEqual(used, "deepseek")

    def test_empty_content_both_attempts_fails_to_next_provider(self):
        def fake_post(url, key, payload, timeout):
            return ""
        with mock.patch.dict(os.environ, {"DEEPSEEK_API_KEY": "sk-ds",
                                          "STEP_API_KEY": "sk-step"}, clear=True):
            with mock.patch.object(llm_providers, "_post", side_effect=fake_post):
                with self.assertRaises(RuntimeError) as ctx:
                    llm_providers.chat_json("sys", "user", max_tokens=2000)
        self.assertIn("stepfun", str(ctx.exception))

    def test_truncated_json_retries_with_3x_budget(self):
        """**截断**的 JSON 必须与空正文同等加预算重试（2026-10-05 金标实测）。

        真机抓到的形态：正文非空，但断在半路——`{"admit": true, "confidence": 0.95, "`。
        旧阶梯只认「空正文」，于是直接判失败切下一家；而下一家当时是 402，
        这条金标样本就被静默踢出指标（同一批 151 条里丢了 2 条）。
        """
        calls = []
        truncated = '{"ok": 1, "detail": "推理还没写完就'

        def fake_post(url, key, payload, timeout):
            calls.append(payload["max_tokens"])
            return truncated if payload["max_tokens"] == 800 else '{"ok": 1}'
        with mock.patch.dict(os.environ, {"DEEPSEEK_API_KEY": "sk"}, clear=True):
            with mock.patch.object(llm_providers, "_post", side_effect=fake_post):
                out, used = llm_providers.chat_json("sys", "user", max_tokens=800)
        self.assertEqual(calls, [800, 2400], "截断应触发 3 倍预算重试一次")
        self.assertEqual(out, {"ok": 1})
        self.assertEqual(used, "deepseek")

    def test_truncated_json_both_attempts_fails_to_next_provider(self):
        """加预算仍截断 → 判失败并切下一家（不要在同一提供方上无限烧）。"""
        with mock.patch.dict(os.environ, {"DEEPSEEK_API_KEY": "sk-ds",
                                          "STEP_API_KEY": "sk-step"}, clear=True):
            with mock.patch.object(llm_providers, "_post",
                                   return_value='{"ok": 1, "cut'):
                with self.assertRaises(RuntimeError) as ctx:
                    llm_providers.chat_json("sys", "user", max_tokens=500)
        self.assertIn("stepfun", str(ctx.exception))

    def test_array_mode_returns_list(self):
        with mock.patch.dict(os.environ, {"STEP_API_KEY": "sk"}, clear=True):
            with mock.patch.object(llm_providers, "_post", return_value='["甲", "乙"]'):
                out, _ = llm_providers.chat_json("s", "u", allow_list=True)
        self.assertEqual(out, ["甲", "乙"])

    def test_array_mode_extracts_wrapped_array(self):
        """对象包数组（模型常见形态）由括号块提取捞出——长度校验在调用方兜底对位。"""
        with mock.patch.dict(os.environ, {"STEP_API_KEY": "sk"}, clear=True):
            with mock.patch.object(llm_providers, "_post", return_value='{"texts": ["甲", "乙"]}'):
                out, _ = llm_providers.chat_json("s", "u", allow_list=True)
        self.assertEqual(out, ["甲", "乙"])

    def test_object_mode_rejects_bare_array(self):
        with self.assertRaises(RuntimeError):
            llm_providers._parse_json_loose('["甲"]')


class TestGuardedEndpoint(unittest.TestCase):
    """SSRF 纪律不因多提供方降级：https + 域名白名单 + DNS 逐 IP 校验。"""

    @staticmethod
    def _addrinfo(ip):
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (ip, 443))]

    def test_public_ip_passes_stepfun(self):
        with mock.patch.object(llm_providers.socket, "getaddrinfo",
                               return_value=self._addrinfo("47.103.1.2")):
            self.assertEqual(
                llm_providers.guarded(llm_providers.SPECS["stepfun"]["url"], "api.stepfun.com"),
                llm_providers.SPECS["stepfun"]["url"])

    def test_private_ip_blocked(self):
        for ip in ("127.0.0.1", "10.0.0.5", "169.254.169.254"):
            with mock.patch.object(llm_providers.socket, "getaddrinfo",
                                   return_value=self._addrinfo(ip)):
                with self.assertRaises(ValueError, msg=ip):
                    llm_providers.guarded(llm_providers.SPECS["deepseek"]["url"],
                                          "api.deepseek.com")

    def test_unknown_host_blocked(self):
        with self.assertRaises(ValueError):
            llm_providers.guarded("https://evil.example.com/v1/chat", "evil.example.com")

    def test_host_mismatch_within_allowlist_blocked(self):
        """api.deepseek.com 在全局白名单，但作为 stepfun 端点必须拒（防注册表串线）。"""
        with self.assertRaises(ValueError):
            llm_providers.guarded(llm_providers.SPECS["deepseek"]["url"], "api.stepfun.com")


class TestDiagnoseAndStatus(unittest.TestCase):
    """诊断文案可行动；状态行零网络且绝不含密钥值。"""

    def test_402_points_to_recharge(self):
        line = llm_providers.diagnose("stepfun", "HTTPError: HTTP Error 402: Payment Required")
        for frag in ("402", "余额不足", "充值", "platform.stepfun.com"):
            self.assertIn(frag, line)

    def test_401_points_to_key_check(self):
        line = llm_providers.diagnose("deepseek", "HTTPError: HTTP Error 401: Unauthorized")
        self.assertIn("401", line)
        self.assertIn("DEEPSEEK_API_KEY", line)

    def test_timeout_is_network(self):
        line = llm_providers.diagnose("stepfun", "URLError: <urlopen error timed out>")
        self.assertIn("网络", line)

    def test_status_lines_never_leak_key(self):
        with mock.patch.dict(os.environ, {"STEP_API_KEY": "sk-secret-123"}, clear=True):
            lines = llm_providers.status_lines()
            summary = llm_providers.active_summary()
        blob = " ".join(lines) + summary
        self.assertIn("step-3.5-flash", blob)
        self.assertNotIn("sk-secret-123", blob)


if __name__ == "__main__":
    unittest.main()
