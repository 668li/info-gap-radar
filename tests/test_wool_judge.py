#!/usr/bin/env python3
"""
tests/test_wool_judge.py — LLM 四要素判定器回归（ADR 0010，2026-09-30 换尺）

锁定：
- 判定器模块：judge_one 输出校验（admit 布尔/字符串、confidence 钳制、字段清洗）、
  completeness 四要素计数、_guarded_endpoint 端点守卫（协议/域名白名单 +
  解析 IP 阻断私网——Mimosa SSRF 建议落地，DNS rebinding 防线）
- selfcheck 三态（2026-10-03 验收：402 停摆后充值要秒级确认 key 可用）：
  无 key / 402 余额 / 超时 各给一行可行动诊断；成功打「判定器可用 model=…」
  且调用是探测级（max_tokens 个位数 + 短超时）
- judge_pool 失败可见性：stats["error"]=最后失败原因 + 跑批结束一行
  「本轮 N 条失败：最后错误=…」（不再静默跳过，stdout，不新建表）
- digest 消费：ledger_pool 判定拒全榜移除（judge_out 计数）/ 无判定走旧路径 /
  非AI消费羊毛窄词闸（品牌词窄匹配不误伤「美团 LongCat」类 AI 厂商条目）；
  _ledger_sort_key 元组序（四要素完整度 > 截止近 > 核验 > 新鲜，✅可达降权）
- L3 反馈闭环消毒：gate_eval._behavior_labels 排除机器 verify:* 行（人工行
  保留、机器行不再覆盖人工行）；purify._load_feedback 同口径排除
- 网络零依赖：_chat_json / socket.getaddrinfo 全部 mock，绝不真调 API；
  DB 用 tempfile 文件库（:memory: 死胎，同 test_gate_eval 惯例）。
"""
from __future__ import annotations

import contextlib
import io
import json
import os
import socket
import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))
# tests/ 也要在 path 上：_llm_guard 是同目录辅助模块，
# 只有 `discover -s tests` 才会自动把它加进来，显式跑 tests.X 时不会
sys.path.insert(0, str(ROOT / "tests"))

import db  # noqa: E402
import digest  # noqa: E402
import gate_eval  # noqa: E402
import llm_providers  # noqa: E402
import purify  # noqa: E402
import wool_judge  # noqa: E402
import _llm_guard  # noqa: E402


def _mem_conn():
    fd, path = tempfile.mkstemp(suffix=".db")
    os.close(fd)
    db.init_db(path)
    conn = db.get_connection(path)
    return conn, path


def _t(**kw) -> dict:
    """ledger_pool 判定用最小话题 dict（同 test_ledger_admission 惯例）。"""
    t = {"id": 1, "legacy_id": None, "title": "云平台免费领 Token 算力", "title_zh": None,
         "_tier": "A", "_mark": "⏳", "_is_new": False, "_admitted": False,
         "est_value_cny": None, "welfare_expiry": None,
         "welfare_howto": None, "platform_command": None,
         "ai_vendor_welfare_type": "免费额度", "welfare_status": None,
         "origin_domain": None, "reference_url": None,
         "last_verified_at": None, "created_at": "2026-09-30T00:00:00.000000Z"}
    t.update(kw)
    return t


def _verdict(admit=1, what="300元算力券", how="学生认证后领取", amount="¥300", deadline="2026-12-31"):
    return {"topic_id": 1, "admit": admit, "confidence": 0.9, "reason": "AI羊毛",
            "what": what, "how": how, "amount": amount, "deadline": deadline}


class TestJudgeOne(unittest.TestCase):
    """judge_one 输出校验：LLM 输出不可信面（类型漂移/越界/超长）的收口。"""

    def test_bool_coercion_and_clamp(self):
        with mock.patch.object(wool_judge, "_chat_json",
                               return_value={"admit": "true", "confidence": 5,
                                             "reason": "ok", "what": "w", "how": "h",
                                             "amount": "a", "deadline": "2026-12-31"}):
            v = wool_judge.judge_one("标题：x")
        self.assertEqual(v["admit"], 1)
        self.assertEqual(v["confidence"], 1.0)   # 越界钳到 [0,1]

        with mock.patch.object(wool_judge, "_chat_json",
                               return_value={"admit": "false", "confidence": -1,
                                             "reason": "非羊毛"}):
            v = wool_judge.judge_one("标题：x")
        self.assertEqual(v["admit"], 0)
        self.assertEqual(v["confidence"], 0.0)
        self.assertIsNone(v["what"])             # 缺字段 → None

    def test_bool_passthrough_and_clean(self):
        with mock.patch.object(wool_judge, "_chat_json",
                               return_value={"admit": True, "confidence": 0.5,
                                             "reason": "r" * 200, "what": " ",
                                             "how": None, "amount": "1亿Token",
                                             "deadline": "2026-10-08"}):
            v = wool_judge.judge_one("标题：x")
        self.assertEqual(v["admit"], 1)
        self.assertEqual(len(v["reason"]), 80)   # 超长截断
        self.assertIsNone(v["what"])             # 空白 → None
        self.assertIsNone(v["how"])              # null → None
        self.assertEqual(v["amount"], "1亿Token")


class TestCompleteness(unittest.TestCase):
    """四要素完整度 0-4：digest 排序第一内容键。"""

    def test_none_is_zero(self):
        self.assertEqual(wool_judge.completeness(None), 0)
        self.assertEqual(wool_judge.completeness({}), 0)

    def test_counts_non_null(self):
        self.assertEqual(wool_judge.completeness(_verdict()), 4)
        v = _verdict(what=None, amount=None)
        self.assertEqual(wool_judge.completeness(v), 2)


class TestSelfcheck(unittest.TestCase):
    """--selfcheck 三态输出分支（_chat_json 全 mock：零网络零 DB，绝不写库）。"""

    def _run(self):
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            rc = wool_judge.selfcheck()
        return rc, buf.getvalue()

    @staticmethod
    def _env_without_key():
        # 摘**注册表里所有** provider 的 key（2026-10-05 修）：只摘 DEEPSEEK_API_KEY
        # 在只有一家时够用，扩到三家后就摘不干净——configured() 仍非空，自检会真发请求。
        return _llm_guard.env_without_any_key()

    def test_no_key_actionable(self):
        with mock.patch.dict(os.environ, self._env_without_key(), clear=True):
            rc, out = self._run()
        self.assertEqual(rc, 1)
        # 可行动：缺哪几家就逐家列出「变量名 + 去哪个平台取」（2026-10-05 起动态生成，
        # 不再硬编码 deepseek/stepfun——internai 排到首位时它必须出现在提示里）
        for name in llm_providers.order():
            sp = llm_providers.SPECS[name]
            self.assertIn(sp["key_envs"][0], out, f"提示缺 {name} 的变量名")
            self.assertIn(sp["portal"], out, f"提示缺 {name} 的取 key 平台")

    def test_402_points_to_recharge(self):
        err = RuntimeError("判定调用失败: HTTPError: HTTP Error 402: Payment Required")
        with mock.patch.dict(os.environ, {"DEEPSEEK_API_KEY": "sk-test"}):
            with mock.patch.object(wool_judge, "_chat_json", side_effect=err):
                rc, out = self._run()
        self.assertEqual(rc, 1)
        self.assertIn("余额不足", out)
        self.assertIn("充值", out)
        self.assertIn("402", out)

    def test_timeout_diagnosed_as_network(self):
        err = RuntimeError("判定调用失败: URLError: <urlopen error timed out>")
        with mock.patch.dict(os.environ, {"DEEPSEEK_API_KEY": "sk-test"}):
            with mock.patch.object(wool_judge, "_chat_json", side_effect=err):
                rc, out = self._run()
        self.assertEqual(rc, 1)
        self.assertIn("网络不通/超时", out)

    def test_success_prints_available_and_minimal_call(self):
        with mock.patch.dict(os.environ, {"DEEPSEEK_API_KEY": "sk-test"}):
            with mock.patch.object(wool_judge, "_chat_json",
                                   return_value={"ok": 1}) as m:
                rc, out = self._run()
        self.assertEqual(rc, 0)
        self.assertIn("判定器可用 model=deepseek-chat", out)
        # 最小调用契约：压短超时（别等满 120s 才发现挂了）；max_tokens 须给推理型
        # 模型留思考预算（2026-10-03 internai/deepseek-v4-flash 实测：个位数预算被
        # reasoning_content 吃光导致 content 为空）——但仍是探测级非判定级
        _, kw = m.call_args
        self.assertGreaterEqual(kw["max_tokens"], 256)
        self.assertLess(kw["max_tokens"], 1024)
        self.assertLess(kw["timeout"], wool_judge.JUDGE_TIMEOUT)
        # DeepSeek json_object 模式要求输入含 "json" 字样，缺了直接 400
        self.assertIn("json", wool_judge.SELFCHECK_SYSTEM)


class TestJudgePoolFailureVisibility(unittest.TestCase):
    """跑批失败不再静默（2026-10-03 验收 §2.3，doctor 第 13 项同病灶）：
    stats["error"]=最后失败原因摘要 + 跑批结束 stdout 一行汇总，不新建表。"""

    def setUp(self):
        self.conn, self.path = _mem_conn()
        self.addCleanup(lambda: os.unlink(self.path))
        self.addCleanup(self.conn.close)

    def _topic(self, title: str) -> int:
        """t_wool_judge.topic_id 外键引用 t_topic——先落真行再判（同 TestFeedbackHygiene）。"""
        cur = self.conn.execute(
            "INSERT INTO t_topic (profile_id, title, summary, circle_code, status,"
            " discovery_channel, applicable_profiles, created_at, deleted)"
            " VALUES (?, ?, '', 'default', 'ACTIVE', 'user_reported', '[\"default\"],',"
            " strftime('%Y-%m-%dT%H:%M:%fZ','now'), 0)",
            (db.PROFILE_DEFAULT, title))
        self.conn.commit()
        return cur.lastrowid

    @staticmethod
    def _ok_verdict():
        return {"admit": 1, "confidence": 0.9, "reason": "AI羊毛",
                "what": "w", "how": "h", "amount": "a", "deadline": None}

    def test_partial_failure_records_error_and_prints_line(self):
        cands = [_t(id=self._topic("failMe 免费领 Token"), title="failMe 免费领 Token"),
                 _t(id=self._topic("passMe 免费领 Token"), title="passMe 免费领 Token")]

        def flaky(user_text):
            if "failMe" in user_text:
                raise RuntimeError(
                    "判定调用失败: HTTPError: HTTP Error 402: Payment Required")
            return self._ok_verdict()

        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            with mock.patch.object(wool_judge, "judge_one", side_effect=flaky):
                stats = wool_judge.judge_pool(self.conn, candidates=cands)
        self.assertEqual(stats["judged"], 1)
        self.assertEqual(stats["failed"], 1)
        self.assertIn("402", stats["error"] or "")
        out = buf.getvalue()
        self.assertIn("本轮 1 条失败", out)
        self.assertIn("最后错误=", out)
        # 失败那条不写库，成功那条照常落库（t_wool_judge 单条真相语义不变）
        rows = {r["topic_id"] for r in self.conn.execute(
            "SELECT topic_id FROM t_wool_judge")}
        self.assertEqual(rows, {2})

    def test_all_failed_line_carries_count_and_reason(self):
        cands = [_t(id=self._topic(f"fail{i} 免费领 Token"), title=f"fail{i} 免费领 Token")
                 for i in (1, 2, 3)]
        err = RuntimeError(
            "判定调用失败: HTTPError: HTTP Error 402: Payment Required")
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            with mock.patch.object(wool_judge, "judge_one", side_effect=err):
                stats = wool_judge.judge_pool(self.conn, candidates=cands)
        self.assertEqual(stats["failed"], 3)
        self.assertEqual(stats["judged"], 0)
        self.assertIn("本轮 3 条失败：最后错误=", buf.getvalue())
        self.assertIn("402", buf.getvalue())
        self.assertFalse(list(self.conn.execute("SELECT 1 FROM t_wool_judge")))

    def test_all_success_no_failure_line(self):
        cands = [_t(id=self._topic("passMe 免费领 Token"), title="passMe 免费领 Token")]
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            with mock.patch.object(wool_judge, "judge_one",
                                   return_value=self._ok_verdict()):
                stats = wool_judge.judge_pool(self.conn, candidates=cands)
        self.assertEqual(stats["failed"], 0)
        self.assertIsNone(stats["error"])
        self.assertEqual(buf.getvalue(), "")   # 全成功不打失败行，stdout 干净


class TestGuardedEndpoint(unittest.TestCase):
    """出网端点守卫：协议/域名白名单 + 解析 IP 边界（Mimosa SSRF 建议）。"""

    def _addrinfo(self, ip: str):
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (ip, 443))]

    def test_public_ip_passes(self):
        with mock.patch.object(wool_judge.socket, "getaddrinfo",
                               return_value=self._addrinfo("104.18.32.47")):
            self.assertEqual(wool_judge._guarded_endpoint(), wool_judge.DEEPSEEK_API_URL)

    def test_private_ip_blocked(self):
        for ip in ("127.0.0.1", "10.0.0.5", "192.168.1.1", "169.254.169.254"):
            with mock.patch.object(wool_judge.socket, "getaddrinfo",
                                   return_value=self._addrinfo(ip)):
                with self.assertRaises(ValueError, msg=f"私网/环回/链路本地应拒: {ip}"):
                    wool_judge._guarded_endpoint()

    def test_tampered_endpoint_blocked(self):
        old = wool_judge.DEEPSEEK_API_URL
        try:
            wool_judge.DEEPSEEK_API_URL = "http://evil.example.com/v1/chat"
            with self.assertRaises(ValueError):
                wool_judge._guarded_endpoint()   # 非 https + 非官方域名
        finally:
            wool_judge.DEEPSEEK_API_URL = old


class TestLedgerPoolJudgeGate(unittest.TestCase):
    """digest.ledger_pool 消费判定结论：拒=全榜移除，无判定=旧路径。"""

    def test_judge_reject_removed_from_pool(self):
        # 标题须先过 L0 词表闸（否则计 reject 而非 judge_out）——这里用
        # 「过闸但判定器拒」的形态隔离 L1 行为：词表看着像羊毛、语义不是
        out = _t(id=1, title="WorkBuddy 开学福利：白嫖 4000 万 Token 接近 125 元",
                 _judge=_verdict(admit=0))
        good = _t(id=2, title="云平台免费领 Token 算力", _judge=_verdict(admit=1))
        none = _t(id=3, title="另一平台免费额度上线")   # 无判定 → 旧路径
        pool, stats = digest.ledger_pool([out, good, none], {}, "2026-09-30")
        ids = [t["id"] for t in pool]
        self.assertNotIn(1, ids)                 # 判定拒 → 全榜移除
        self.assertIn(2, ids)
        self.assertIn(3, ids)                    # 无判定不拦（冷启动不空榜）
        self.assertEqual(stats["judge_out"], 1)

    def test_non_ai_wool_blocked_but_ai_vendor_not(self):
        music = _t(id=10, title="网易云音乐会员免费领取", ai_vendor_welfare_type=None,
                   welfare_howto="打开App领取", est_value_cny=18.0)
        vendor = _t(id=11, title="美团LongCat-2.5 上线，实名用户领500万 Token")
        pool, stats = digest.ledger_pool([music, vendor], {}, "2026-09-30")
        ids = [t["id"] for t in pool]
        self.assertNotIn(10, ids)                # 非AI消费羊毛整体出榜（0930 拍板）
        self.assertIn(11, ids)                   # 品牌词窄匹配：AI 厂商条目不误伤
        self.assertEqual(stats["nonai"], 1)


class TestLedgerSortKey(unittest.TestCase):
    """ADR 0010 元组序：四要素完整度 > 截止近 > 核验 > 新鲜（✅可达降权）。"""

    def test_completeness_dominates_verification(self):
        # ✅已核验但四要素空 < 未核验但四要素齐——可达性不再是第一排序键
        verified = _t(id=1, _judge=_verdict(what=None, how=None, amount=None, deadline=None),
                      last_verified_at="2026-09-30T08:00:00Z", welfare_expiry=None)
        unverified = _t(id=2, _judge=_verdict(), last_verified_at=None, welfare_expiry=None)
        self.assertLess(digest._ledger_sort_key(unverified), digest._ledger_sort_key(verified))

    def test_deadline_beats_verification(self):
        # 截止更近的未核验条目排在核验新鲜但截止更远/无截止的条目之前
        near = _t(id=1, _judge=_verdict(), last_verified_at=None,
                  welfare_expiry="2026-10-01")
        far = _t(id=2, _judge=_verdict(), last_verified_at="2026-09-30T08:00:00Z",
                 welfare_expiry="2026-12-31")
        self.assertLess(digest._ledger_sort_key(near), digest._ledger_sort_key(far))

    def test_no_verdict_sorts_below_full_verdict(self):
        judged = _t(id=1, _judge=_verdict())
        raw = _t(id=2)   # 无判定 completeness=0
        self.assertLess(digest._ledger_sort_key(judged), digest._ledger_sort_key(raw))

    def test_tier_a_still_first(self):
        a = _t(id=1, _tier="A")
        b = _t(id=2, _tier="B")
        self.assertLess(digest._ledger_sort_key(a), digest._ledger_sort_key(b))


class TestFeedbackHygiene(unittest.TestCase):
    """L3 反馈闭环消毒：机器 verify:* 行不进金标、不进 eff 聚合（历史保留不删）。"""

    def setUp(self):
        self.conn, self.path = _mem_conn()
        # addCleanup LIFO：先注册 unlink（后执行），后注册 close（先执行）——
        # Windows 下连接未关时 unlink 会 WinError 32
        self.addCleanup(lambda: os.unlink(self.path))
        self.addCleanup(self.conn.close)

    def _topic(self, title: str) -> int:
        cur = self.conn.execute(
            "INSERT INTO t_topic (profile_id, title, summary, circle_code, status,"
            " discovery_channel, applicable_profiles, created_at, deleted)"
            " VALUES (?, ?, '', 'default', 'ACTIVE', 'user_reported', '[\"default\"],',"
            " strftime('%Y-%m-%dT%H:%M:%fZ','now'), 0)",
            (db.PROFILE_DEFAULT, title))
        return cur.lastrowid

    def _fb(self, tid: int, feedback: str, reason: str | None):
        self.conn.execute(
            "INSERT INTO t_feedback (profile_id, topic_id, feedback, reason, recorded_at)"
            " VALUES (?, ?, ?, ?, strftime('%Y-%m-%dT%H:%M:%fZ','now'))",
            (db.PROFILE_DEFAULT, tid, feedback, reason))
        self.conn.commit()

    def test_machine_verify_rows_excluded_from_gold(self):
        t_reject = self._topic(" human 无关 条目 ")
        t_machine = self._topic("机器有用伪装条目")
        self._fb(t_reject, "无关", None)
        self._fb(t_machine, "有用", "verify: auto-verify via=jina: 状态=可领 截止=—")
        labels = gate_eval._behavior_labels(self.conn)
        self.assertEqual(labels.get(t_reject, {}).get("gold"), "reject")   # 人工行保留
        self.assertNotIn(t_machine, labels)                                # 机器行不进金标

    def test_machine_row_cannot_override_human(self):
        tid = self._topic("先人工后机器条目")
        self._fb(tid, "无关", "用户实测不合格")
        self._fb(tid, "有用", "verify: auto-verify via=batch: 状态=可领")
        labels = gate_eval._behavior_labels(self.conn)
        self.assertEqual(labels[tid]["gold"], "reject")   # 机器行不再覆盖人工行

    def test_purify_eff_excludes_machine_rows(self):
        t_h = self._topic("人工有用")
        t_m = self._topic("机器有用")
        self._fb(t_h, "有用", None)
        self._fb(t_m, "有用", "verify: auto-verify via=jina: 状态=可领")
        agg = purify._load_feedback(self.conn)
        self.assertEqual(agg.get(t_h), (1, 0))
        self.assertNotIn(t_m, agg)


class TestPromptContract(unittest.TestCase):
    """提示词契约（ADR 0010 用户拍板的三个硬拒口径，防迭代回归）：
    课程硬拒 / 非AI整体出榜 / 常青含新用户首月（t233 人工 noise 标注驱动的收紧）。"""

    def test_hard_reject_anchors_present(self):
        self.assertIn("课程/教程", wool_judge.JUDGE_SYSTEM)
        self.assertIn("限免课程也拒", wool_judge.JUDGE_SYSTEM)
        self.assertIn("非 AI 羊毛", wool_judge.JUDGE_SYSTEM)
        self.assertIn("视频/音乐会员", wool_judge.JUDGE_SYSTEM)

    def test_evergreen_new_user_anchor_present(self):
        # 0930 校准轮：t233（商汤新用户首月免费，人工 noise）误放——常青口径
        # 显式覆盖「新用户首月」，同时给渠道活动信号（t209 腾讯云9月）留豁免
        self.assertIn("新用户首月免费", wool_judge.JUDGE_SYSTEM)
        self.assertIn("渠道活动信号", wool_judge.JUDGE_SYSTEM)

    def test_four_elements_in_output_contract(self):
        for k in wool_judge.ELEMENT_KEYS:
            self.assertIn(f'"{k}"', wool_judge.JUDGE_SYSTEM)

    def test_beta_access_is_claimable_action(self):
        # 2026-09-30 用户口径：千问模型内测全然不知——内测/公测申请是核心信息差，
        # 判定器不得以「需资格/需申请」拒绝（真库 #186 曾因此被拒）
        self.assertIn("内测·公测·抢先体验名额", wool_judge.JUDGE_SYSTEM)
        self.assertIn("领邀请码都算领取动作", wool_judge.JUDGE_SYSTEM)
        self.assertIn("不得因「需资格/需申请/能否入选未知」而拒", wool_judge.JUDGE_SYSTEM)
        self.assertIn("纯模型评测/讨论/发布新闻", wool_judge.JUDGE_SYSTEM)

    def test_expanded_family_anchors(self):
        # 2026-09-30 第二轮：白名单/体验官/众测/空投/赠金入资格词
        self.assertIn("体验官/众测", wool_judge.JUDGE_SYSTEM)
        self.assertIn("空投/赠金/兑换码/学生包/insider 计划同理", wool_judge.JUDGE_SYSTEM)


class TestEvaluateJudge(unittest.TestCase):
    """gate_eval.evaluate_judge：判定器进校准台（ADR 0007 × 0010）。
    API 全 mock，金标/报告目录 monkeypatch 到临时文件。"""

    def setUp(self):
        self.conn, self.path = _mem_conn()
        self.addCleanup(lambda: os.unlink(self.path))
        self.addCleanup(self.conn.close)
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self._gold = Path(self.tmp.name) / "gold.jsonl"
        self._reports = Path(self.tmp.name) / "reports"
        patcher = mock.patch.multiple(
            gate_eval, GOLD_PATH=self._gold, REPORT_DIR=self._reports)
        patcher.start()
        self.addCleanup(patcher.stop)

    def _write_gold(self, rows):
        self._gold.write_text(
            "\n".join(json.dumps(r, ensure_ascii=False) for r in rows) + "\n",
            encoding="utf-8")

    @staticmethod
    def _row(case_id, gold, label_source="feedback"):
        return {"case_id": case_id, "title": f"标题{case_id}", "summary": "",
                "source_name": "s", "category_id": None, "gold": gold,
                "label_source": label_source, "topic_id": None,
                "labeled_at": "2026-09-30", "note": ""}

    def test_metrics_report_and_either_exclusion(self):
        rows = [
            self._row("a1", "select"), self._row("a2", "select"),
            self._row("b1", "reject"), self._row("b2", "reject"),
            self._row("e1", "either"),
        ]
        self._write_gold(rows)

        def fake_judge(user_text):
            if "标题a1" in user_text:
                return {"admit": True, "confidence": 0.9}
            if "标题a2" in user_text:
                return {"admit": False, "confidence": 0.8}
            if "标题b1" in user_text:
                return {"admit": False, "confidence": 0.7}
            if "标题b2" in user_text:
                return {"admit": True, "confidence": 0.6}
            return {"admit": False, "confidence": 0.5}

        with mock.patch.object(wool_judge, "judge_one", side_effect=fake_judge):
            res = gate_eval.evaluate_judge(self.conn)
        m = res["metrics"]
        self.assertEqual(m["judged"], 4)                    # either 不计入
        self.assertEqual(m["select_n"], 2)
        self.assertEqual(m["fn_n"], 1)                      # a2 漏收
        self.assertEqual(m["fp_n"], 1)                      # b2 误放
        self.assertAlmostEqual(m["precision"], 0.5)         # tp=1, fp=1
        self.assertAlmostEqual(m["recall"], 0.5)
        self.assertAlmostEqual(m["accuracy"], 0.5)
        self.assertTrue(Path(res["report_path"]).exists())
        report = Path(res["report_path"]).read_text(encoding="utf-8")
        self.assertIn("判定器校准报告", report)
        self.assertIn("judge_version=", report)
        # audit 留痕
        row = self.conn.execute(
            "SELECT detail FROM t_audit_log WHERE action='judge_eval'").fetchone()
        self.assertIsNotNone(row)

    def test_api_error_excluded_and_counted(self):
        rows = [self._row("a1", "select"), self._row("b1", "reject")]
        self._write_gold(rows)

        def failing_judge(user_text):
            raise RuntimeError("API down")

        with mock.patch.object(wool_judge, "judge_one", side_effect=failing_judge):
            res = gate_eval.evaluate_judge(self.conn)
        self.assertEqual(res["api_err"], 2)
        self.assertEqual(res["metrics"]["judged"], 0)
        self.assertIsNone(res["metrics"]["precision"])

    def test_judge_version_changes_with_prompt(self):
        v1 = gate_eval.judge_version()
        with mock.patch.object(wool_judge, "JUDGE_SYSTEM", wool_judge.JUDGE_SYSTEM + " 追加"):
            v2 = gate_eval.judge_version()
        self.assertEqual(len(v1), 16)
        self.assertNotEqual(v1, v2)


if __name__ == "__main__":
    unittest.main()
