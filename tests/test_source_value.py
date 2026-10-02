"""
tests/test_source_value.py — 单源价值度量（2026-09-30 ADR 0012 阶段 3）回归

这个模块存在的理由：2026-09-30 之前信源决策只有两个依据，都是坏的——条目数
把「量大但复读」排在前面（TG·linux.do镜像 953 条/独占率 0.29 vs V2EX 686 条/
独占率 0.72，排序完全反了）；quality_tier 92 个源同为 A 档毫无区分度。

锁七件事：
  ① Wilson 区间：n=0 返回 None（无样本不该显示 0），区间恒含点估计
  ② Wilson 在小样本下不退化（Wald 区间会给 [0,0]）
  ③ 收缩精度：无标签退回全局基率而非 0
  ④ 收缩不会造出「100% 精度」的过度自信
  ⑤ Laplace 收缩的独占率：1/1 不等于 1.0，且样本越小越被拉回中间
  ⑥ 排榜键乘证据权重：n_touch=1 的源排不到真源前面
  ⑦ 端到端：独占/互证口径正确，n_solo 与 n_corroborated 不混淆

零依赖：仅标准库 unittest；DB 用临时库，绝不碰 radar_live.db。
"""
import json
import os
import shutil
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))

from db import init_db, get_connection, PROFILE_DEFAULT  # noqa: E402
import db  # noqa: E402
import source_value as sv  # noqa: E402


class TestWilsonInterval(unittest.TestCase):
    """Wilson score 区间（闭式，stdlib 无 Beta 分位数的替代方案）。"""

    def test_zero_sample_returns_none(self):
        """n=0 → None。显示 0 会被误读成「精度就是 0%」。"""
        self.assertIsNone(sv.wilson_interval(0, 0))

    def test_interval_contains_point_estimate(self):
        for k, n in ((0, 10), (1, 10), (5, 10), (10, 10), (3, 33)):
            ci = sv.wilson_interval(k, n)
            self.assertIsNotNone(ci)
            lo, hi = ci
            self.assertLessEqual(lo, k / n, f"下界 {lo} 应 ≤ 点估计 {k/n}")
            self.assertGreaterEqual(hi, k / n, f"上界 {hi} 应 ≥ 点估计 {k/n}")
            self.assertGreaterEqual(lo, 0.0)
            self.assertLessEqual(hi, 1.0)

    def test_small_sample_does_not_degenerate(self):
        """小样本不退化到 [0,0]——这是 Wald 区间的经典病，Wilson 的存在理由。"""
        lo, hi = sv.wilson_interval(0, 3)
        self.assertGreater(hi, 0.0, "k=0/n=3 的 Wilson 上界应为正")
        self.assertLess(lo, 1.0)

    def test_widens_as_n_shrinks(self):
        """样本越少区间越宽：这是「不该下硬结论」的可视化依据。"""
        w10 = sv.wilson_interval(1, 10)
        w1 = sv.wilson_interval(1, 1)
        self.assertGreater(w1[1] - w1[0], w10[1] - w10[0])

    def test_k0_upper_bound_decays_with_n(self):
        """ADR 0012 的核心统计事实：k=0 时上界随 n 收缩。

        实测值（z=1.96）：n=10 → ~0.28，n=100 → ~0.037。
        所以「95% 上界 < 5% 就判死」需要 n≈100 标注，而当前金标集里
        没有一个源到 100 —— 这正是 rent_policy 降级为 advisory 的统计依据。
        """
        up10 = sv.wilson_interval(0, 10)[1]
        up100 = sv.wilson_interval(0, 100)[1]
        self.assertGreater(up10, 0.2)
        self.assertLess(up100, 0.05)
        self.assertLess(up100, up10)


class TestShrunkPrecision(unittest.TestCase):
    def test_no_labels_falls_back_to_base_rate(self):
        """零标签 → 退回全局基率 4.03%，绝不是 0。"""
        self.assertAlmostEqual(sv.shrunk_precision(0, 0), sv.GOLD_BASE_RATE, places=4)

    def test_shrinks_toward_base_rate(self):
        """收缩把观察值往基率拉——方向取决于观察值在基率哪一侧。

        k=0/n=33 裸比例 0  → 0.015（往上拉向 4%）
        k=1/n=10 裸比例 10% → 0.078（往下拉向 4%）
        两侧都远离裸比例，这就是正则化。
        """
        p0 = sv.shrunk_precision(0, 33)
        p1 = sv.shrunk_precision(1, 10)
        self.assertGreater(p0, 0.0, "k=0 不该被压成 0")
        self.assertLess(p0, 0.03)
        self.assertLess(p1, 0.1, "10% 的裸比例应被往 4% 基率拉下来")
        self.assertGreater(p1, sv.GOLD_BASE_RATE, "不该被拉到基率以下")

    def test_more_positives_never_lowers_estimate(self):
        xs = [sv.shrunk_precision(k, 10) for k in range(0, 6)]
        self.assertEqual(xs, sorted(xs))

    def test_never_reaches_certainty(self):
        """不允许出现 1.0 这种过度自信——先验永远在拽着。"""
        self.assertLess(sv.shrunk_precision(10, 10), 1.0)
        self.assertGreater(sv.shrunk_precision(10, 10), 0.5)


class TestNoveltyRate(unittest.TestCase):
    def test_no_touch_returns_none(self):
        self.assertIsNone(sv.novelty_rate(0, 0))

    def test_perfect_solo_is_shrunk_below_one(self):
        """1/1 不等于 1.0（裸比例会让单样本源霸榜）。"""
        self.assertLess(sv.novelty_rate(1, 1), 1.0)
        self.assertAlmostEqual(sv.novelty_rate(1, 1), 1.5 / 2.0, places=6)

    def test_small_sample_pulled_toward_middle(self):
        small = sv.novelty_rate(9, 10)      # 裸比例 0.90
        large = sv.novelty_rate(900, 1000)  # 裸比例 0.90
        self.assertLess(small, large, "同样裸比例下，样本小的应被收缩得更狠")
        self.assertAlmostEqual(large, 0.9, places=2)

    def test_monotonic_in_solo_count(self):
        xs = [sv.novelty_rate(k, 100) for k in range(0, 101, 10)]
        self.assertEqual(xs, sorted(xs))


class TestRankKey(unittest.TestCase):
    def test_small_sample_cannot_outrank_real_source(self):
        """排榜键的核心保证：n_touch=1 的源排不到真源前面。"""
        tiny = {"novelty": 0.75, "n_touch": 1}
        real = {"novelty": 0.75, "n_touch": 208}
        self.assertLess(sv.rank_key(tiny), sv.rank_key(real))

    def test_large_samples_keep_relative_order(self):
        a = {"novelty": 0.8, "n_touch": 200}
        b = {"novelty": 0.6, "n_touch": 100}
        self.assertGreater(sv.rank_key(a), sv.rank_key(b))

    def test_weight_saturates_at_gate(self):
        at_gate = sv.rank_key({"novelty": 0.5, "n_touch": sv.EVIDENCE_GATE})
        over = sv.rank_key({"novelty": 0.5, "n_touch": 1000})
        self.assertAlmostEqual(at_gate, over, places=6)


class SourceMetricsDbBase(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.mkdtemp(prefix="srcval_db_")
        self.path = os.path.join(self.tmpdir, "srcval_test.db")
        init_db(self.path)
        self.conn = get_connection(self.path)
        self._orig_defaults = db.get_connection.__defaults__
        db.get_connection.__defaults__ = (self.path,)
        self._gold_paths: list[str] = []

    def tearDown(self):
        db.get_connection.__defaults__ = self._orig_defaults
        self.conn.close()
        for p in self._gold_paths:
            try:
                os.remove(p)
            except OSError:
                pass
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def _src(self, name: str, url: str = "") -> int:
        return self.conn.execute(
            "INSERT INTO t_source (profile_id, name, biz_url, source_type, status)"
            " VALUES (?, ?, ?, 'RSS', 'ACTIVE')",
            (PROFILE_DEFAULT, name, url or f"https://example.com/{name}")
        ).lastrowid

    def _item(self, sid: int, title: str) -> int:
        return self.conn.execute(
            "INSERT INTO t_raw_item (profile_id, source_id, content_hash, title,"
            " raw_content, fetched_at) VALUES (?, ?, ?, ?, ?, '2026-09-30T00:00:00')",
            (PROFILE_DEFAULT, sid, f"h-{sid}-{title}", title, f"{title} 正文")
        ).lastrowid

    def _topic(self, title: str) -> int:
        return self.conn.execute(
            "INSERT INTO t_topic (profile_id, title) VALUES (?, ?)",
            (PROFILE_DEFAULT, title)
        ).lastrowid

    def _rel(self, tid: int, rid: int, sid: int):
        self.conn.execute(
            "INSERT OR IGNORE INTO t_topic_source_rel"
            " (topic_id, raw_item_id, source_id, relation_type) VALUES (?,?,?,'evidence')",
            (tid, rid, sid))

    def _gold_with(self, rows: list[dict]):
        """造一份金标文件并临时替换 _gold_path，返回 (labels, stats)。

        用 mkstemp() 直接拿绝对路径，不做任何路径拼接。
        """
        fd, path = tempfile.mkstemp(prefix="gold_probe_", suffix=".jsonl")
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            for r in rows:
                fh.write(json.dumps(r, ensure_ascii=False) + "\n")
        self._gold_paths.append(path)
        orig = sv._gold_path
        sv._gold_path = lambda: path
        try:
            return sv.gold_by_source(self.conn)
        finally:
            sv._gold_path = orig


class TestSourceMetricsDb(SourceMetricsDbBase):
    """端到端：独占 / 互证两列的口径。"""

    def test_solo_vs_corroborated_not_conflated(self):
        """核心陷阱：一个话题 17 源 76 条是互证，3 源 147 条是复读。

        两者在 n_solo/n_corroborated 上必须给出完全不同的读数。
        """
        a = self._src("独占型源")
        b = self._src("复读型源")
        c = self._src("第三家")
        t1 = self._topic("只有A提过")
        self._rel(t1, self._item(a, "A独报"), a)
        t2 = self._topic("三家都报")
        for sid in (a, b, c):
            self._rel(t2, self._item(sid, f"共同{sid}"), sid)
        self.conn.commit()

        ms = {m["id"]: m for m in sv.source_metrics(self.conn)}
        self.assertEqual(ms[a]["n_solo"], 1)
        self.assertEqual(ms[a]["n_corroborated"], 1)
        self.assertEqual(ms[a]["n_touch"], 2)
        self.assertEqual(ms[b]["n_solo"], 0, "复读型源不该有独占话题")
        self.assertEqual(ms[b]["n_corroborated"], 1)
        self.assertGreater(ms[a]["novelty"], ms[b]["novelty"])

    def test_metrics_sorted_by_rank_key(self):
        """返回顺序按排榜键降序（不是按裸独占率）。"""
        big = self._src("大源")
        tiny = self._src("单样本源")
        t_big = self._topic("大源独占20")
        for i in range(20):
            self._rel(t_big, self._item(big, f"大{i}"), big)
        t_tiny = self._topic("小源独占1")
        self._rel(t_tiny, self._item(tiny, "小0"), tiny)
        self.conn.commit()

        ms = sv.source_metrics(self.conn)
        keys = [sv.rank_key(m) for m in ms]
        self.assertEqual(keys, sorted(keys, reverse=True), "未按排榜键降序")
        self.assertEqual(ms[0]["id"], big)

    def test_evidence_gate_flag(self):
        s = self._src("小样本")
        t = self._topic("独苗")
        self._rel(t, self._item(s, "孤"), s)
        self.conn.commit()
        ms = {m["id"]: m for m in sv.source_metrics(self.conn)}
        self.assertFalse(ms[s]["evidence_ok"], "n_touch=1 应标证据不足")

    def test_n30_counts_only_window_items(self):
        """n30 只统计窗口内条目（窗口外的不该算进产出）。"""
        s = self._src("窗口源")
        t = self._topic("窗内")
        self._rel(t, self._item(s, "近期"), s)
        self.conn.execute(
            "INSERT INTO t_raw_item (profile_id, source_id, content_hash, title,"
            " raw_content, fetched_at)"
            " VALUES (?, ?, 'old-h', '很久以前', '旧正文', '2020-01-01T00:00:00')",
            (PROFILE_DEFAULT, s))
        self.conn.commit()
        ms = {m["id"]: m for m in sv.source_metrics(self.conn)}
        self.assertEqual(ms[s]["n30"], 1, "窗口外条目被算进 n30 了")


class TestGoldMapping(SourceMetricsDbBase):
    def test_unmatched_name_is_recorded_not_dropped(self):
        """金标里不存在的源名要留痕，不能静默丢标签。"""
        labels, stats = self._gold_with([
            {"case_id": "x1", "gold": "reject", "source_name": "根本不存在的源"},
        ])
        self.assertEqual(stats["total"], 1)
        self.assertEqual(stats["mapped_rows"], 0)
        self.assertIn("根本不存在的源", stats["unmatched_names"])

    def test_ambiguous_name_not_credited(self):
        """重名源：一条金标不能凭猜计入某一个源。"""
        a = self._src("微博热搜", "https://a.example")
        self._src("微博热搜", "https://b.example")
        self.conn.commit()
        labels, stats = self._gold_with([
            {"case_id": "x1", "gold": "select", "source_name": "微博热搜"},
        ])
        self.assertEqual(stats["ambiguous_names"].get("微博热搜"), 2)
        self.assertNotIn(a, labels, "重名时不该把标签算给任一个源")

    def test_topic_id_recovers_source_when_name_is_search_channel(self):
        """金标的 source_name 常是搜索通道名（ai_search/v2ex.com）而非源名。

        这类行必须能靠 topic_id → 证据关联找回源，否则人工标注白标。
        2026-09-30 实测：149 条金标里 23 条源名落不到源上，34 条带 topic_id。
        """
        s = self._src("真实源名")
        t = self._topic("一个被否的话题")
        self._rel(t, self._item(s, "证据条目"), s)
        self.conn.commit()
        labels, stats = self._gold_with([
            {"case_id": "x1", "gold": "reject", "source_name": "ai_search", "topic_id": t},
        ])
        self.assertEqual(stats["by_topic"], 1)
        self.assertEqual(labels[s], (0, 1), "应记为该源 1 次标注、0 次正例")
        self.assertIn("ai_search", stats["unmatched_names"], "源名未匹配也应留痕")


if __name__ == "__main__":
    unittest.main()
