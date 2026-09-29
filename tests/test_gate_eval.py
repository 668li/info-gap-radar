#!/usr/bin/env python3
"""
tests/test_gate_eval.py — 金标注校准台回归（ADR 0007）

锁定：
- gate_version：同词表稳定、改词表必变（版本=内容哈希，ADR 0007 决策④）
- replay：与 guards/digest 现行拒绝闸行为对齐（硬拒/风险/身份噪声/未译铁律/游戏板块保留）
- export 血统规则（ADR 0007 决策③）：act>feedback 双标 act 胜；过期/已失效（生命周期）
  永不进 gold；仅核验条目不作标注来源；ai/manual 人工资产再导出保留
- evaluate 指标：precision/recall/accuracy 数值 + either 不计入 + 报告落盘 + audit 留痕
- load_gold 容错：坏行/缺标题/非法 gold 计数不炸；import_pending 幂等去重
- 影子层第④段挂钩：有 gold 用 gold，无 gold 回退内置 KNOWN_SAMPLES（行为不变）

fixture 用 tempfile 文件库（db.init_db 内建连接即关，:memory: 是死胎——审查 P0-1）；
文件路径全部走 gate_eval 模块常量 + setUp monkeypatch（同 test_wool_shadow 换
REPORT_DIR 惯例；Mimosa 静态审计：参数派生路径不做 I/O）。
零依赖：仅标准库 unittest。
"""
from __future__ import annotations

import hashlib
import json
import os
import shutil
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))

import db  # noqa: E402
import guards  # noqa: E402
import gate_eval  # noqa: E402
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


def _mk_act(conn, topic_id, reason="薅到了"):
    conn.execute(
        "INSERT INTO t_interaction (profile_id, topic_id, event_type, reason)"
        " VALUES (?, ?, 'act', ?)", (db.PROFILE_DEFAULT, topic_id, reason))


def _mk_feedback(conn, topic_id, feedback, reason=None):
    conn.execute(
        "INSERT INTO t_feedback (profile_id, topic_id, feedback, reason, recorded_at)"
        " VALUES (?, ?, ?, ?, strftime('%Y-%m-%dT%H:%M:%fZ','now'))",
        (db.PROFILE_DEFAULT, topic_id, feedback, reason))


def _mk_source(conn, name="TG·测试源"):
    cur = conn.execute(
        "INSERT INTO t_source (profile_id, name, biz_url, source_type)"
        " VALUES (?, ?, 'https://t.me/s/test', 'TELEGRAM_WEB')",
        (db.PROFILE_DEFAULT, name))
    return cur.lastrowid


def _mk_raw(conn, source_id, title, content="", fetched_at=None):
    cur = conn.execute(
        "INSERT INTO t_raw_item (profile_id, source_id, content_hash, title,"
        " raw_content, fetched_at) VALUES (?, ?, ?, ?, ?, ?)",
        (db.PROFILE_DEFAULT, source_id, hashlib.sha256(title.encode()).hexdigest(),
         title, content, fetched_at
         or datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S")))
    return cur.lastrowid


def _read_jsonl(path: Path) -> list[dict]:
    return [json.loads(ln) for ln in
            Path(path).read_text(encoding="utf-8").splitlines() if ln.strip()]


class _PatchedPathsMixin:
    """GOLD_PATH/PENDING_PATH/REPORT_DIR 换临时文件（模块常量 monkeypatch 惯例）。"""

    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self._orig = (gate_eval.GOLD_PATH, gate_eval.PENDING_PATH, gate_eval.REPORT_DIR)
        gate_eval.GOLD_PATH = Path(self.tmp) / "gold.jsonl"
        gate_eval.PENDING_PATH = Path(self.tmp) / "gold_pending.jsonl"
        gate_eval.REPORT_DIR = Path(self.tmp) / "reports"

    def tearDown(self):
        (gate_eval.GOLD_PATH, gate_eval.PENDING_PATH, gate_eval.REPORT_DIR) = self._orig
        shutil.rmtree(self.tmp, ignore_errors=True)


class TestGateVersion(_PatchedPathsMixin, unittest.TestCase):
    def test_stable_and_shape(self):
        v1 = gate_eval.gate_version()
        v2 = gate_eval.gate_version()
        self.assertEqual(v1, v2)
        self.assertRegex(v1, r"^[0-9a-f]{12}$")

    def test_changes_when_wordlist_changes(self):
        v1 = gate_eval.gate_version()
        orig = guards.COURSE_NOISE
        try:
            guards.COURSE_NOISE = orig + (" Calibration New Words",)
            v2 = gate_eval.gate_version()
        finally:
            guards.COURSE_NOISE = orig
        self.assertNotEqual(v1, v2)


class TestReplay(unittest.TestCase):
    """与 guards 自检样本 + digest 现行闸对齐（重放 = 现行为，不另造口径）。"""

    def test_wool_passes_clean(self):
        passed, reasons = gate_eval.replay(
            {"title": "DeepSeek新用户500万免费Token（无需绑卡）", "summary": "注册即领"})
        self.assertTrue(passed)
        self.assertEqual(reasons, [])

    def test_course_hard_drop(self):
        passed, reasons = gate_eval.replay({"title": "免费 Python 课程 udemy 限免"})
        self.assertFalse(passed)
        self.assertTrue(any(r.startswith("hard_drop") for r in reasons))

    def test_game_sector_keep_passes(self):
        passed, _ = gate_eval.replay({"title": "游戏板块游戏股今日大涨", "summary": "资金流入"})
        self.assertTrue(passed)

    def test_risk_reject(self):
        passed, reasons = gate_eval.replay({"title": "炒币USDT出入金代充服务"})
        self.assertFalse(passed)
        self.assertTrue(any("风险" in r for r in reasons))

    def test_life_noise_reject(self):
        passed, reasons = gate_eval.replay({"title": "今天相亲遇到奇葩吐槽一下"})
        self.assertFalse(passed)
        self.assertTrue(any("身份噪声" in r for r in reasons))

    def test_untranslated_rejected_then_translation_passes(self):
        item = {"title": "Free GPU quota giveaway for students", "summary": ""}
        passed, reasons = gate_eval.replay(item)
        self.assertFalse(passed)
        self.assertTrue(any("未译" in r for r in reasons))
        item["title_zh"] = "学生免费 GPU 额度（限免）"
        passed, reasons = gate_eval.replay(item)
        self.assertTrue(passed)
        self.assertEqual(reasons, [])

    def test_ai_vocabulary_gap_fixed_minimax_and_manus(self):
        """ADR 0007 基线漏收修复（t880/r80257）：MiniMax/Manus/Grok/bot 进 AI 词表，
        非AI限免闸放行真羊毛；词表补齐数据驱动（基线 3 漏收中 2 条根因）。"""
        for title in ("SkyProduction限免活动第二期：MiniMax H3会员限时免费无限用！",
                      "Manus 新产品发布 cue.im，限时免费"):
            passed, reasons = gate_eval.replay({"title": title, "summary": ""})
            self.assertTrue(passed, f"{title} ← {reasons}")

    def test_news_genre_stands_down_for_claim_title(self):
        """t1505 漏收修复：快讯电头 + 领取动作并存时体裁闸让位（ADR 0007 基线错例）。"""
        passed, reasons = gate_eval.replay(
            {"title": "[快讯]美团LongCat-2.5-Preview 上线了。之前实名认证过的送500万token",
             "summary": ""})
        self.assertTrue(passed, str(reasons))

    def test_news_genre_still_rejects_plain_wire_news(self):
        """豁免不扩大：无福利词的快讯照旧体裁拒（防豁免面失控）。"""
        passed, reasons = gate_eval.replay(
            {"title": "财联社9月29日电，日本8月煤炭进口总量同比下降8.2%", "summary": ""})
        self.assertFalse(passed)
        self.assertTrue(any("体裁" in r for r in reasons))


class TestExportBloodRules(_PatchedPathsMixin, unittest.TestCase):
    """ADR 0007 决策③血统规则：act>feedback、生命周期不进 gold、人工资产保留。"""

    def setUp(self):
        super().setUp()
        self.conn, self.dbpath = _mem_conn()

    def tearDown(self):
        self.conn.close()
        if os.path.exists(self.dbpath):
            os.remove(self.dbpath)
        super().tearDown()

    def test_act_feedback_and_lifecycle_rules(self):
        a = _mk_topic(self.conn, "硅基流动学生认证送50元券")
        _mk_act(self.conn, a)
        b = _mk_topic(self.conn, "OpenRouter 新账户送 5 美金额度")
        _mk_feedback(self.conn, b, "薅到了")
        c = _mk_topic(self.conn, "某抽奖转发微博活动")
        _mk_feedback(self.conn, c, "无关")
        d = _mk_topic(self.conn, "火山引擎每天200万Token免费额度")
        _mk_feedback(self.conn, d, "过期")          # 生命周期 → 不进 gold
        e = _mk_topic(self.conn, "NIM 免费算力额度领取")
        _mk_act(self.conn, e)
        _mk_feedback(self.conn, e, "骗局")          # 双标 → act 胜
        f = _mk_topic(self.conn, "阿里云云工开物学生算力券")
        self.conn.execute("UPDATE t_topic SET last_verified_at = ? WHERE id = ?",
                          ("2026-09-29T08:00:00", f))  # 仅核验 → 不作标注来源
        self.conn.commit()

        st = gate_eval.export(self.conn)
        recs = {r["case_id"]: r for r in _read_jsonl(gate_eval.GOLD_PATH)}
        self.assertEqual(recs[f"t{a}"]["gold"], "select")
        self.assertEqual(recs[f"t{a}"]["label_source"], "act")
        self.assertEqual(recs[f"t{b}"]["label_source"], "feedback")
        self.assertEqual(recs[f"t{c}"]["gold"], "reject")
        self.assertNotIn(f"t{d}", recs, "过期/已失效是生命周期判决，永不进 gold")
        self.assertEqual(recs[f"t{e}"]["gold"], "select")
        self.assertEqual(recs[f"t{e}"]["label_source"], "act", "act > feedback")
        self.assertNotIn(f"t{f}", recs, "仅核验条目是闸门幸存者，不作标注来源")
        self.assertEqual(st["auto"], 4)
        self.assertEqual(st["kept"], 0)

    def test_manual_assets_survive_reexport(self):
        manual = {"case_id": "m-001", "title": "手工标注的两可条目",
                  "summary": "", "source_name": "", "category_id": None,
                  "gold": "either", "label_source": "manual",
                  "topic_id": None, "labeled_at": "2026-09-28", "note": "人工"}
        gate_eval._write_gold([manual])
        t = _mk_topic(self.conn, "DeepSeek 新用户 500 万免费 Token")
        _mk_act(self.conn, t)
        self.conn.commit()
        gate_eval.export(self.conn)
        recs = {r["case_id"]: r for r in _read_jsonl(gate_eval.GOLD_PATH)}
        self.assertEqual(recs["m-001"]["label_source"], "manual", "人工资产不被覆盖")
        self.assertIn(f"t{t}", recs)

    def test_pending_samples_dropped_raws_with_reasons(self):
        sid = _mk_source(self.conn)
        _mk_raw(self.conn, sid, "免费游戏大作限时领取攻略", "内容略")
        _mk_raw(self.conn, sid, "DeepSeek 新用户 500 万免费 Token", "注册即领")
        self.conn.commit()
        gate_eval.export(self.conn)
        pending = _read_jsonl(gate_eval.PENDING_PATH)
        titles = [p["title"] for p in pending]
        self.assertIn("免费游戏大作限时领取攻略", titles)
        self.assertNotIn("DeepSeek 新用户 500 万免费 Token", titles)
        hit = next(p for p in pending if p["title"] == "免费游戏大作限时领取攻略")
        self.assertTrue(hit["note"].startswith("拒因:"))
        self.assertEqual(hit["gold"], "")


class TestEvaluate(_PatchedPathsMixin, unittest.TestCase):
    def setUp(self):
        super().setUp()
        self.conn, self.dbpath = _mem_conn()

    def tearDown(self):
        self.conn.close()
        if os.path.exists(self.dbpath):
            os.remove(self.dbpath)
        super().tearDown()

    def _write_gold(self, records):
        gate_eval._write_gold(records)

    def test_metrics_and_either_excluded(self):
        self._write_gold([
            {"case_id": "g-0001", "title": "DeepSeek新用户500万免费Token（无需绑卡）",
             "summary": "注册即领", "source_name": "", "category_id": None,
             "gold": "select", "label_source": "manual", "topic_id": None,
             "labeled_at": "2026-09-29", "note": ""},
            {"case_id": "g-0002", "title": "免费 Python 课程 udemy 限免",
             "summary": "", "source_name": "", "category_id": None,
             "gold": "select", "label_source": "manual", "topic_id": None,
             "labeled_at": "2026-09-29", "note": ""},
            {"case_id": "g-0003", "title": "炒币USDT出入金代充服务",
             "summary": "", "source_name": "", "category_id": None,
             "gold": "reject", "label_source": "manual", "topic_id": None,
             "labeled_at": "2026-09-29", "note": ""},
            {"case_id": "g-0004", "title": "某转发抽奖活动的中奖晒单",
             "summary": "", "source_name": "", "category_id": None,
             "gold": "either", "label_source": "manual", "topic_id": None,
             "labeled_at": "2026-09-29", "note": ""},
        ])
        res = gate_eval.evaluate(self.conn)
        m = res["metrics"]
        self.assertEqual(m["judged"], 3)
        self.assertEqual(m["select_n"], 2)
        self.assertEqual(m["reject_n"], 1)
        self.assertEqual(m["either_n"], 1)
        self.assertAlmostEqual(m["precision"], 1.0)     # 放行的唯一 select 判对
        self.assertAlmostEqual(m["recall"], 0.5)        # select 2 条漏 1（课程硬拒）
        self.assertAlmostEqual(m["accuracy"], 2 / 3)
        self.assertEqual(m["fn_n"], 1)
        self.assertEqual(m["fp_n"], 0)
        report = Path(res["report_path"]).read_text(encoding="utf-8")
        self.assertIn("漏收错例", report)
        self.assertIn("免费 Python 课程 udemy 限免", report)
        n = self.conn.execute(
            "SELECT COUNT(*) AS c FROM t_audit_log WHERE action = 'gate_eval'").fetchone()
        self.assertEqual(n["c"], 1, "评测必须 t_audit_log 留痕（ADR 0007 决策⑤）")

    def test_empty_gold_raises_with_guidance(self):
        with self.assertRaises(ValueError):
            gate_eval.evaluate(self.conn)


class TestLoadGoldTolerance(_PatchedPathsMixin, unittest.TestCase):
    def test_bad_lines_counted_not_fatal(self):
        gate_eval._write_gold([
            {"case_id": "g-0001", "title": "好条目", "summary": "", "source_name": "",
             "category_id": None, "gold": "select", "label_source": "manual",
             "topic_id": None, "labeled_at": "2026-09-29", "note": ""},
        ])
        with open(gate_eval.GOLD_PATH, "a", encoding="utf-8") as f:
            f.write("{not json}\n")
            f.write(json.dumps({"gold": "select"}, ensure_ascii=False) + "\n")
            f.write(json.dumps({"title": "非法gold", "gold": "maybe"},
                               ensure_ascii=False) + "\n")
            f.write(json.dumps({"title": "待标条目", "gold": ""},
                               ensure_ascii=False) + "\n")
        items, stats = gate_eval.load_gold()
        self.assertEqual(stats["loaded"], 2)
        self.assertEqual(stats["bad_json"], 1)
        self.assertEqual(stats["missing_title"], 1)
        self.assertEqual(stats["bad_gold"], 1)
        self.assertEqual([r["title"] for r in items], ["好条目", "待标条目"])


class TestImportPending(_PatchedPathsMixin, unittest.TestCase):
    def test_import_dedup_and_idempotent(self):
        gate_eval._write_gold([
            {"case_id": "g-0001", "title": "已在库的条目", "summary": "", "source_name": "",
             "category_id": None, "gold": "select", "label_source": "manual",
             "topic_id": None, "labeled_at": "2026-09-28", "note": ""},
        ])
        gate_eval._write_pending([
            {"case_id": "r001", "title": "已在库的条目", "summary": "", "source_name": "",
             "category_id": None, "gold": "select", "label_source": "ai",
             "topic_id": None, "labeled_at": "2026-09-29", "note": "拒因: x"},
            {"case_id": "r002", "title": "新标的拒绝条目", "summary": "", "source_name": "",
             "category_id": None, "gold": "reject", "label_source": "ai",
             "topic_id": None, "labeled_at": "2026-09-29", "note": "拒因: y"},
            {"case_id": "r003", "title": "还没标的条目", "summary": "", "source_name": "",
             "category_id": None, "gold": "", "label_source": "",
             "topic_id": None, "labeled_at": "", "note": "拒因: z"},
        ])
        st = gate_eval.import_pending()
        self.assertEqual(st["imported"], 1)
        self.assertEqual(st["pending_left"], 1)
        titles = {r["title"] for r in _read_jsonl(gate_eval.GOLD_PATH)}
        self.assertIn("新标的拒绝条目", titles)
        st2 = gate_eval.import_pending()
        self.assertEqual(st2["imported"], 0, "重复导入幂等")


class TestShadowGoldHook(unittest.TestCase):
    """影子层第④段：有 gold 用 gold，无 gold 回退 KNOWN_SAMPLES（行为不变）。"""

    def setUp(self):
        self.conn, self.dbpath = _mem_conn()
        self.tmp = tempfile.mkdtemp()
        self._orig = (gate_eval.GOLD_PATH, wool_shadow.REPORT_DIR)
        gate_eval.GOLD_PATH = Path(self.tmp) / "gold.jsonl"
        wool_shadow.REPORT_DIR = Path(self.tmp)

    def tearDown(self):
        (gate_eval.GOLD_PATH, wool_shadow.REPORT_DIR) = self._orig
        self.conn.close()
        if os.path.exists(self.dbpath):
            os.remove(self.dbpath)
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_gold_used_when_present(self):
        gate_eval._write_gold([
            {"case_id": "g-0001", "title": "Anthropic grants $50 API credits to labs",
             "summary": "", "source_name": "", "category_id": None,
             "gold": "select", "label_source": "manual", "topic_id": None,
             "labeled_at": "2026-09-29", "note": ""},
            {"case_id": "g-0002", "title": "某明星演唱会门票抽奖现场",
             "summary": "", "source_name": "", "category_id": None,
             "gold": "reject", "label_source": "manual", "topic_id": None,
             "labeled_at": "2026-09-29", "note": ""},
        ])
        out = Path(wool_shadow.shadow_report(self.conn, "2026-09-29"))
        text = out.read_text(encoding="utf-8")
        self.assertIn("来源：金标注 gold.jsonl", text)
        self.assertIn("Anthropic grants $50 API credits to labs", text)

    def test_fallback_to_known_samples_without_gold(self):
        out = Path(wool_shadow.shadow_report(self.conn, "2026-09-29"))
        text = out.read_text(encoding="utf-8")
        self.assertIn("来源：内置 KNOWN_SAMPLES", text)
        self.assertIn("DeepSeek 新用户 500 万免费 Token（无需绑卡）", text)


if __name__ == "__main__":
    unittest.main()
