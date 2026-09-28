#!/usr/bin/env python3
"""
tests/test_wool_shadow.py — 羊毛影子筛选层回归（spec 2026-09-26 R07-R09）

锁定：
- tokenize：空/纯数字/英文/中文 bigram 行为 + 与 digest._title_tokens 的集合等价性
  （双实现等价锁，审查 P2-2）
- BM25：无强福利词的英文羊毛样本分 > 噪声样本分（R-08 证据的可复现性）；
  与种子词零交集的文档计 0 分
- assign_bands：零分主导语料不塌缩（审查 P0-2 锁定）；小语料全 uncertain
- run_shadow：幂等（同日重跑不重复）；deleted/终态条目不进语料；
  created_at DDL 默认格式钉死（前缀比较依赖，README 数据铁律）
- baseline_gate：无强福利词的英文羊毛样本 gate=0（审查 P0-3 口径锁定）
- 词表回归样本（审查 P1-5，R-09 验收）：guards 现行硬拒/粗判行为不回归

fixture 用 tempfile 文件库（db.init_db 内建连接即关，:memory: 是死胎——审查 P0-1）。
零依赖：仅标准库 unittest。
"""
from __future__ import annotations

import os
import re
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))

import db  # noqa: E402
import guards  # noqa: E402
import wool_shadow  # noqa: E402


def _mem_conn():
    fd, path = tempfile.mkstemp(suffix=".db")
    os.close(fd)
    db.init_db(path)
    conn = db.get_connection(path)
    return conn, path


def _mk_topic(conn, title, summary="摘要内容", status="ACTIVE", deleted=0):
    cur = conn.execute(
        "INSERT INTO t_topic (profile_id, title, summary, circle_code, status,"
        " discovery_channel, applicable_profiles, created_at, deleted)"
        " VALUES (?, ?, ?, 'default', ?, 'user_reported', '[\"default\"],',"
        " strftime('%Y-%m-%dT%H:%M:%fZ','now'), ?)",
        (db.PROFILE_DEFAULT, title, summary, status, deleted),
    )
    return cur.lastrowid


class TestTokenize(unittest.TestCase):
    def test_empty_and_digits(self):
        self.assertEqual(wool_shadow.tokenize(""), [])
        self.assertEqual(wool_shadow.tokenize(None), [])
        self.assertEqual(wool_shadow.tokenize("123 456"), [])

    def test_english_and_cjk_bigram(self):
        toks = wool_shadow.tokenize("Free GPU credits")
        for w in ("free", "gpu", "credits"):
            self.assertIn(w, toks)
        toks = wool_shadow.tokenize("免费额度")
        for bg in ("免费", "费额", "额度"):
            self.assertIn(bg, toks)

    def test_equivalent_to_digest_title_tokens_as_set(self):
        import digest
        for t in ("DeepSeek 新用户 500 万免费 Token", "Meta Muse Secure VM 机制",
                  "AI 微小说：认知断层"):
            self.assertEqual(set(wool_shadow.tokenize(t)), digest._title_tokens(t),
                             f"双实现漂移: {t!r}")


class TestBM25(unittest.TestCase):
    def test_gate_missing_english_wool_beats_noise(self):
        """R-08 核心证据：无强福利词的英文羊毛样本 > 噪声样本（可复现）。"""
        titles = [t for t, _ in wool_shadow.KNOWN_SAMPLES]
        scores = wool_shadow.bm25_scores(
            wool_shadow._seed_query_tokens(),
            [wool_shadow.tokenize(t) for t in titles])
        by_title = dict(zip(titles, scores))
        self.assertGreater(
            by_title["Anthropic grants $50 API credits to university labs"],
            by_title["如何提高英语口语水平？"])
        self.assertGreater(
            by_title["云工开物面向高校开放 1000 卡时算力支持"],
            by_title["某明星演唱会门票抽奖现场"])

    def test_zero_overlap_doc_scores_zero(self):
        scores = wool_shadow.bm25_scores(
            wool_shadow._seed_query_tokens(),
            [wool_shadow.tokenize("完全无关的内容 xyzabc"), wool_shadow.tokenize("免费 API 额度")])
        self.assertEqual(scores[0], 0.0)
        self.assertGreater(scores[1], 0.0)

    def test_empty_corpus(self):
        self.assertEqual(wool_shadow.bm25_scores(["免费"], []), [])


class TestAssignBands(unittest.TestCase):
    """审查 P0-2 锁定：零分主导不塌缩成全 pass；小语料全 uncertain。"""

    def test_small_corpus_all_uncertain(self):
        self.assertEqual(wool_shadow.assign_bands([3.0, 1.0]), ["uncertain"] * 2)

    def test_all_zero_all_uncertain(self):
        self.assertEqual(wool_shadow.assign_bands([0.0] * 10), ["uncertain"] * 10)

    def test_zero_dominated_not_all_pass(self):
        bands = wool_shadow.assign_bands([5.0] + [0.0] * 9)
        self.assertEqual(bands[0], "pass")
        self.assertEqual(bands[1:], ["discard"] * 9)

    def test_uniform_positive_all_pass(self):
        self.assertEqual(wool_shadow.assign_bands([2.0] * 6), ["pass"] * 6)

    def test_mixed_routing(self):
        bands = wool_shadow.assign_bands([10.0, 9.0, 8.0, 7.0, 6.0, 5.0, 4.0, 3.0, 2.0, 1.0])
        self.assertEqual(bands[:3], ["pass"] * 3)
        self.assertTrue(all(b == "uncertain" for b in bands[3:]))


class TestBaselineGate(unittest.TestCase):
    def test_strong_word_hits(self):
        self.assertEqual(wool_shadow.baseline_gate("DeepSeek 新用户 500 万免费 Token", ""), 1)

    def test_gate_missing_sample(self):
        """审查 P0-3 口径锁定：该样本无 _WELFARE_HINT_RE 强福利词，现行闸门应漏。"""
        self.assertEqual(
            wool_shadow.baseline_gate("Anthropic grants $50 API credits to university labs", ""), 0)


class TestRunShadow(unittest.TestCase):
    def setUp(self):
        self.conn, self.path = _mem_conn()
        self.t_wool = _mk_topic(self.conn, "DeepSeek 新用户 500 万免费 Token")
        self.t_en = _mk_topic(self.conn, "Anthropic grants $50 API credits to university labs")
        self.t_noise = _mk_topic(self.conn, "今天天气不错大家分享一下心情")
        self.t_dead = _mk_topic(self.conn, "已失效条目免费额度", status="EXPIRED")
        self.t_del = _mk_topic(self.conn, "已删除条目免费额度", deleted=1)
        self.conn.commit()

    def tearDown(self):
        self.conn.close()
        if os.path.exists(self.path):
            os.remove(self.path)

    def test_run_and_idempotent(self):
        stat = wool_shadow.run_shadow(self.conn, days=3)
        self.assertEqual(stat["total"], 3, "EXPIRED/deleted 不进语料")
        n1 = self.conn.execute("SELECT COUNT(*) c FROM t_wool_shadow").fetchone()["c"]
        stat2 = wool_shadow.run_shadow(self.conn, days=3)
        n2 = self.conn.execute("SELECT COUNT(*) c FROM t_wool_shadow").fetchone()["c"]
        self.assertEqual(n1, n2, "同日重跑幂等（INSERT OR REPLACE）")
        self.assertEqual(stat2["inserted"], 3)

    def test_gate_snapshot_written(self):
        wool_shadow.run_shadow(self.conn, days=3)
        row = self.conn.execute(
            "SELECT gate_wool FROM t_wool_shadow WHERE topic_id=?", (self.t_wool,)).fetchone()
        self.assertEqual(row["gate_wool"], 1)
        row_en = self.conn.execute(
            "SELECT gate_wool FROM t_wool_shadow WHERE topic_id=?", (self.t_en,)).fetchone()
        self.assertEqual(row_en["gate_wool"], 0, "无强福利词英文样本：现行闸门漏")

    def test_created_at_format_pinned(self):
        """前缀比较依赖 DDL 默认时间格式（README 数据铁律防复发，审查 P2-7）。"""
        row = self.conn.execute(
            "SELECT created_at FROM t_topic WHERE id=?", (self.t_wool,)).fetchone()
        self.assertRegex(row["created_at"], r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}")


class TestGateRegression(unittest.TestCase):
    """词表回归样本（审查 P1-5，R-09 验收）：guards 现行硬拒/粗判/兴趣判定不回归。"""

    def test_hard_drop_unchanged(self):
        for t in ("免费 Python 课程 udemy 限免", "游戏设计小游戏开发教程"):
            self.assertTrue(guards._hard_drop(t), f"应硬拒: {t!r}")
        self.assertFalse(guards._hard_drop("游戏板块游戏股今日大涨"))

    def test_welfare_type_candidate_unchanged(self):
        self.assertTrue(guards._welfare_type_candidate("DeepSeek 新用户 500 万免费 Token"))
        self.assertFalse(guards._welfare_type_candidate("沙溢胡可送两儿子去英国读书"))
        self.assertTrue(guards._welfare_type_candidate("Free $200 GPU credits for startups"))

    def test_ai_signal_word_boundary(self):
        self.assertTrue(guards.is_ai_signal("Free LLM API credits"))
        self.assertFalse(guards.is_ai_signal("maintain your email list"))


class TestShadowReportDailyCriterion(unittest.TestCase):
    """判据口径（2026-09-26 第二轮对抗审查 C-d）：report 主统计只认「当日新增」条目
    （date(created_at,'+8h')=run_date），backlog 补算行单列非判据计数——同日多批
    shadow-run（心跳 pipeline 每轮必跑）下，当日段天然等于最后一批判定，日间可比。
    ②③ 段用落库 gate_wool 快照列，不现场重算（live 正则变更不漂移历史）。
    ⑤ deny 模拟段（B 改道）：旁路跑 OFFTOPIC/NARRATIVE/COURSE 命中，只观测不改 band。

    REPORT_DIR 在 setUp 换成临时目录：shadow_report 写的是模块常量目录（reports/），
    不换则测试会覆盖+删除当日的真实报告（2026-09-26 事故：判据版报告被首轮测试跑删）。
    """

    def setUp(self):
        self.conn, self.path = _mem_conn()
        self._report_dir = tempfile.mkdtemp()
        self._orig_report_dir = wool_shadow.REPORT_DIR
        wool_shadow.REPORT_DIR = Path(self._report_dir)
        from datetime import datetime, timedelta
        cn_today = datetime.now(wool_shadow.CN_TZ).date()
        # created_at 是 UTC ISO；「今日 CN」条目 = 昨日 20:00Z（+8h → 今日 04:00 CN）
        iso = lambda d: d.strftime("%Y-%m-%dT%H:%M:%SZ")
        self.today = cn_today.isoformat()
        self.created_today = iso(datetime.combine(cn_today - timedelta(days=1),
                                                  datetime.min.time()) + timedelta(hours=20))
        self.created_old = iso(datetime.combine(cn_today - timedelta(days=2),
                                                datetime.min.time()) + timedelta(hours=20))

    def tearDown(self):
        self.conn.close()
        if os.path.exists(self.path):
            os.remove(self.path)
        wool_shadow.REPORT_DIR = self._orig_report_dir
        import shutil
        shutil.rmtree(self._report_dir, ignore_errors=True)

    def _mk_topic_at(self, title, created_at):
        cur = self.conn.execute(
            "INSERT INTO t_topic (profile_id, title, circle_code, status,"
            " discovery_channel, applicable_profiles, created_at, deleted)"
            " VALUES (?, ?, 'default', 'ACTIVE', 'user_reported', '[\"default\"],', ?, 0)",
            (db.PROFILE_DEFAULT, title, created_at))
        return cur.lastrowid

    def _mk_shadow(self, topic_id, band, gate_wool, run_date=None, score=5.0):
        self.conn.execute(
            "INSERT INTO t_wool_shadow (profile_id, topic_id, run_date, shadow_score,"
            " band, gate_wool) VALUES (?,?,?,?,?,?)",
            (db.PROFILE_DEFAULT, topic_id, run_date or self.today, score, band, gate_wool))

    def test_criterion_today_only_and_backlog_counted_separately(self):
        t_today = self._mk_topic_at("DeepSeek 新用户 500 万免费 Token", self.created_today)
        t_old = self._mk_topic_at("火山引擎每天200万Token免费额度", self.created_old)
        self._mk_shadow(t_today, "pass", 0)
        self._mk_shadow(t_old, "pass", 0)
        self.conn.commit()
        out = Path(wool_shadow.shadow_report(self.conn, self.today))
        text = out.read_text(encoding="utf-8")
        os.remove(out)
        self.assertIn("DeepSeek 新用户 500 万免费 Token", text, "当日条目应进判据段")
        self.assertNotIn("火山引擎每天200万Token免费额度",
                         text.split("## ④")[0], "存量补算条目不进判据主统计段")
        self.assertRegex(text, r"存量补算[^\n]*1", "backlog 行应单列计数")

    def test_gate_snapshot_column_used_not_recomputed(self):
        # 标题含「免费」→ 现场重算 baseline_gate 会得 1；落库快照 gate_wool=0
        t = self._mk_topic_at("DeepSeek 新用户 500 万免费 Token", self.created_today)
        self._mk_shadow(t, "pass", 0)
        self.conn.commit()
        out = Path(wool_shadow.shadow_report(self.conn, self.today))
        text = out.read_text(encoding="utf-8")
        os.remove(out)
        sec2 = text.split("## ③")[0]
        self.assertIn("影子新召回", sec2)
        self.assertIn("DeepSeek 新用户", sec2,
                      "② 段必须用落库 gate_wool 快照（=0 → 新召回），不得现场重算")

    def test_deny_simulation_section(self):
        t_off = self._mk_topic_at("《我享云》机场代理限时3折免费试用", self.created_today)
        t_ok = self._mk_topic_at("硅基流动新用户注册即得14元免费额度", self.created_today)
        self._mk_shadow(t_off, "pass", 0)
        self._mk_shadow(t_ok, "pass", 0)
        self.conn.commit()
        out = Path(wool_shadow.shadow_report(self.conn, self.today))
        text = out.read_text(encoding="utf-8")
        os.remove(out)
        sec5 = text.split("## ⑤")[-1] if "## ⑤" in text else ""
        self.assertTrue(sec5, "报告必须有 ⑤ deny 模拟段")
        self.assertIn("机场代理", sec5, "OFFTOPIC 命中的 pass 条目应进 ⑤ 段")
        self.assertNotIn("硅基流动", sec5, "正常羊毛不进 deny 模拟段")

    def test_no_today_rows_no_crash(self):
        t_old = self._mk_topic_at("只有存量条目免费额度", self.created_old)
        self._mk_shadow(t_old, "pass", 0)
        self.conn.commit()
        out = Path(wool_shadow.shadow_report(self.conn, self.today))
        text = out.read_text(encoding="utf-8")
        os.remove(out)
        self.assertIn("0", text)
        self.assertRegex(text, r"存量补算[^\n]*1")


if __name__ == "__main__":
    unittest.main()
