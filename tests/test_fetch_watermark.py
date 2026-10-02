"""
tests/test_fetch_watermark.py — 抓取可靠性（水位线+回捞）回归测试（2026-09-28 W3）

覆盖：
  - fetcher.get_watermark / set_watermark（t_fetch_watermark 读写与幂等 upsert）
  - fetcher.telegram_web_backfill（TG ?before= 翻页回捞：首跑不回捞 / 无缺口不回捞 /
    两页追平 / 上限 3 页硬截断）
  - fetcher.discourse_json_backfill（Discourse ?page=N 回捞：首跑不回捞 / 跨度不足
    一页不回捞 / 触发后追平即停 / 上限 3 页硬截断）
  - crawl_source 集成（mock fetch_http，页一 + 回捞合并落库，水位线推进到最大 id）
  - doctor 心跳缺勤阈值 9h（3 个 3h cadence 周期；36h 旧阈值与调度自相矛盾）
  - db.force_utf8_stdio（GBK 控制台兜底，调用不崩）

零依赖：仅标准库 unittest；DB 用临时库，绝不碰 radar_live.db；不发起真实网络请求
（fetch_http 一律 mock / 注入假 fetch_fn，离线 fixture 提供 TG HTML 与 Discourse JSON）。
"""
import json
import os
import shutil
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))

import db  # noqa: E402
import fetcher  # noqa: E402
import doctor  # noqa: E402
from db import init_db, get_connection, PROFILE_DEFAULT  # noqa: E402


# ---------------- 离线 fixture ----------------

def _tg_page(posts):
    """构造 t.me/s/<channel> 预览页 HTML（parse_telegram_web 的锚点形态）。

    posts: [(帖子id, 文本)]，按文档顺序拼接。
    """
    return "".join(
        f'<div data-post="demo/{n}">'
        f'<div class="tgme_widget_message_text js-message_text" dir="auto">羊毛线报 {n}</div>'
        f'<time datetime="2026-09-28T10:00:00+00:00"></time></div>'
        for n, _t in posts
    )


def _dj_page(ids):
    """构造 Discourse latest.json 响应（parse_discourse_json 的输入形态）。"""
    topics = [{"id": n, "title": f"福利帖 {n}", "slug": f"wool-{n}",
               "created_at": f"2026-09-28T09:{n % 60:02d}:00.000Z"} for n in ids]
    return json.dumps({"topic_list": {"topics": topics}})


def _fake_fetch(routes):
    """按子串匹配 URL 的假 fetch（返回 (text, enc, status)），calls 记录命中顺序。

    routes: [(URL子串, 响应正文)]，按序匹配——更具体的（?before=/page=）放前面。
    """
    calls = []

    def _fetch(url, user_agent=None, retries=1):
        calls.append(url)
        for needle, body in routes:
            if needle in url:
                return body, "utf-8", 200
        return "", "utf-8", 200

    return _fetch, calls


def _tg_posts(a, b):
    """闭区间 id 序列 → posts 列表（模拟 t.me 一页帖）。"""
    return [(n, f"羊毛线报 {n}") for n in range(a, b + 1)]


def _tg_nums(items):
    return sorted(n for n in (fetcher._tg_msg_num(it) for it in items) if n is not None)


class _TempDbCase(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.mkdtemp(prefix="wm_test_")  # 原子建目录，避免可预测路径被抢占
        self.path = os.path.join(self.tmpdir, "t.db")
        init_db(self.path)
        self.conn = get_connection(self.path)

    def tearDown(self):
        self.conn.close()
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def _add_source(self, sid, stype, biz_url):
        self.conn.execute(
            """INSERT INTO t_source
               (id, profile_id, name, biz_url, source_type, circle_code, category_code,
                frequency, crawl_interval_minutes, priority, status, consecutive_fail_count)
               VALUES (?,?,?,?,?,?,?,?,?,?,?,?)""",
            (sid, PROFILE_DEFAULT, f"测试源{sid}", biz_url, stype, "general",
             "uncategorized", "daily", 240, 7, "ACTIVE", 0),
        )
        self.conn.commit()
        return dict(self.conn.execute("SELECT * FROM t_source WHERE id=?", (sid,)).fetchone())


class TestWatermarkKV(_TempDbCase):
    def test_roundtrip_and_upsert(self):
        src = self._add_source(9100, "TELEGRAM_WEB", "https://t.me/s/demo")
        self.assertIsNone(fetcher.get_watermark(self.conn, src["id"]))
        fetcher.set_watermark(self.conn, src["id"], 100)
        fetcher.set_watermark(self.conn, src["id"], 160)  # 二次推进 = 覆盖
        self.assertEqual(fetcher.get_watermark(self.conn, src["id"]), 160)
        n = self.conn.execute(
            "SELECT COUNT(*) n FROM t_fetch_watermark WHERE source_id=?", (src["id"],)
        ).fetchone()["n"]
        self.assertEqual(n, 1)  # 单源一行（幂等 upsert）

    def test_table_exists_on_bare_connection(self):
        # radar.py scan 不跑 init_db：get_connection 自身要兜底建表（db.py W3）
        self.assertGreaterEqual(
            self.conn.execute(
                "SELECT COUNT(*) n FROM sqlite_master WHERE name='t_fetch_watermark'"
            ).fetchone()["n"], 1)


class TestTelegramBackfill(_TempDbCase):
    URL = "https://t.me/s/demo"

    def test_first_run_no_watermark_no_backfill(self):
        src = self._add_source(9101, "TELEGRAM_WEB", self.URL)
        page1 = fetcher.parse_telegram_web(_tg_page(_tg_posts(141, 160)), self.URL)
        fake, calls = _fake_fetch([])
        items = fetcher.telegram_web_backfill(self.conn, src, self.URL, page1, fetch_fn=fake)
        self.assertEqual(items, [])
        self.assertEqual(calls, [])  # 首跑不回捞（防历史灌库），零额外请求

    def test_no_gap_when_page1_covers_watermark(self):
        src = self._add_source(9101, "TELEGRAM_WEB", self.URL)
        fetcher.set_watermark(self.conn, src["id"], 100)
        page1 = fetcher.parse_telegram_web(_tg_page(_tg_posts(95, 104)), self.URL)
        fake, calls = _fake_fetch([])
        items = fetcher.telegram_web_backfill(self.conn, src, self.URL, page1, fetch_fn=fake)
        self.assertEqual(items, [])
        self.assertEqual(calls, [])

    def test_gap_backfilled_until_watermark(self):
        src = self._add_source(9101, "TELEGRAM_WEB", self.URL)
        fetcher.set_watermark(self.conn, src["id"], 100)
        page1 = fetcher.parse_telegram_web(_tg_page(_tg_posts(141, 160)), self.URL)
        fake, calls = _fake_fetch([
            ("?before=141", _tg_page(_tg_posts(121, 140))),
            ("?before=121", _tg_page(_tg_posts(101, 120))),
            ("?before=101", _tg_page(_tg_posts(81, 100))),   # 追平后不应再请求
        ])
        items = fetcher.telegram_web_backfill(self.conn, src, self.URL, page1, fetch_fn=fake)
        self.assertEqual(_tg_nums(items), list(range(101, 141)))  # 恰好补齐缺口
        self.assertEqual(len(calls), 2)
        self.assertIn("?before=141", calls[0])

    def test_cap_three_pages_hard_stop(self):
        src = self._add_source(9101, "TELEGRAM_WEB", self.URL)
        fetcher.set_watermark(self.conn, src["id"], 100)
        page1 = fetcher.parse_telegram_web(_tg_page(_tg_posts(941, 960)), self.URL)
        fake, calls = _fake_fetch([
            ("?before=941", _tg_page(_tg_posts(741, 760))),
            ("?before=741", _tg_page(_tg_posts(541, 560))),
            ("?before=541", _tg_page(_tg_posts(341, 360))),
            ("?before=341", _tg_page(_tg_posts(141, 160))),  # 第 4 页：必须被上限拦下
        ])
        items = fetcher.telegram_web_backfill(self.conn, src, self.URL, page1, fetch_fn=fake)
        self.assertEqual(len(calls), fetcher.TG_BACKFILL_MAX_PAGES)  # 上限 3 页/源/次
        self.assertEqual(_tg_nums(items),
                         list(range(341, 361)) + list(range(541, 561)) + list(range(741, 761)))

    def test_backfill_failure_does_not_raise(self):
        src = self._add_source(9101, "TELEGRAM_WEB", self.URL)
        fetcher.set_watermark(self.conn, src["id"], 100)
        page1 = fetcher.parse_telegram_web(_tg_page(_tg_posts(141, 160)), self.URL)

        def _boom(url, user_agent=None, retries=1):
            raise OSError("network down")

        items = fetcher.telegram_web_backfill(self.conn, src, self.URL, page1, fetch_fn=_boom)
        self.assertEqual(items, [])  # 回捞失败不阻断页一主抓


class TestDiscourseBackfill(_TempDbCase):
    URL = "https://forum.example.com/latest.json"

    def test_first_run_no_watermark_no_backfill(self):
        src = self._add_source(9102, "DISCOURSE_JSON", self.URL)
        page1 = fetcher.parse_discourse_json(_dj_page(range(100, 130)), self.URL)
        fake, calls = _fake_fetch([])
        self.assertEqual(
            fetcher.discourse_json_backfill(self.conn, src, self.URL, page1, fetch_fn=fake), [])
        self.assertEqual(calls, [])

    def test_gap_below_one_page_no_backfill(self):
        src = self._add_source(9102, "DISCOURSE_JSON", self.URL)
        fetcher.set_watermark(self.conn, src["id"], 100)
        page1 = fetcher.parse_discourse_json(_dj_page(range(100, 130)), self.URL)  # 跨度 29 < 30
        fake, calls = _fake_fetch([])
        self.assertEqual(
            fetcher.discourse_json_backfill(self.conn, src, self.URL, page1, fetch_fn=fake), [])
        self.assertEqual(calls, [])

    def test_gap_triggers_paging_until_seen(self):
        src = self._add_source(9102, "DISCOURSE_JSON", self.URL)
        fetcher.set_watermark(self.conn, src["id"], 99)
        page1 = fetcher.parse_discourse_json(_dj_page(range(100, 130)), self.URL)  # 跨度 30 ≥ 30
        fake, calls = _fake_fetch([
            ("page=2", _dj_page(range(60, 100))),   # 全部 ≤ 水位线 → 本页即追平
            ("page=3", _dj_page(range(30, 60))),
        ])
        items = fetcher.discourse_json_backfill(self.conn, src, self.URL, page1, fetch_fn=fake)
        self.assertEqual(items, [])
        self.assertEqual(len(calls), 1)  # 追平即停，不发多余请求

    def test_cap_three_pages_hard_stop(self):
        src = self._add_source(9102, "DISCOURSE_JSON", self.URL)
        fetcher.set_watermark(self.conn, src["id"], 50)
        page1 = fetcher.parse_discourse_json(_dj_page(range(100, 130)), self.URL)
        fake, calls = _fake_fetch([
            ("page=2", _dj_page(range(200, 230))),
            ("page=3", _dj_page(range(300, 330))),
            ("page=4", _dj_page(range(400, 430))),
            ("page=5", _dj_page(range(500, 530))),  # 第 4 页：必须被上限拦下
        ])
        items = fetcher.discourse_json_backfill(self.conn, src, self.URL, page1, fetch_fn=fake)
        self.assertEqual(len(calls), fetcher.DISCOURSE_BACKFILL_MAX_PAGES)  # 上限 3 页
        self.assertEqual(len(items), 90)
        self.assertEqual(len({it["url"] for it in items}), 90)  # 跨页去重

    def test_backfill_failure_does_not_raise(self):
        src = self._add_source(9102, "DISCOURSE_JSON", self.URL)
        fetcher.set_watermark(self.conn, src["id"], 50)
        page1 = fetcher.parse_discourse_json(_dj_page(range(100, 130)), self.URL)

        def _boom(url, user_agent=None, retries=1):
            raise OSError("network down")

        self.assertEqual(
            fetcher.discourse_json_backfill(self.conn, src, self.URL, page1, fetch_fn=_boom), [])


class TestCrawlSourceIntegration(_TempDbCase):
    """crawl_source 全链路（mock fetcher.fetch_http，页一+回捞合并落库、水位线推进）。"""

    def test_tg_crawl_merges_backfill_and_advances_watermark(self):
        src = self._add_source(9103, "TELEGRAM_WEB", "https://t.me/s/demo")
        fetcher.set_watermark(self.conn, src["id"], 100)
        fake, calls = _fake_fetch([
            ("?before=141", _tg_page(_tg_posts(121, 140))),
            ("?before=121", _tg_page(_tg_posts(101, 120))),
            ("t.me/s/demo", _tg_page(_tg_posts(141, 160))),  # 页一（无 before 参数）
        ])
        with mock.patch.object(fetcher, "fetch_http", fake):
            res = fetcher.crawl_source(self.conn, src)
        self.assertEqual(res[0]["count"], 60)  # 页一 20 + 回捞 40（缺口 101..140 两页补齐）
        n = self.conn.execute(
            "SELECT COUNT(*) n FROM t_raw_item WHERE source_id=?", (src["id"],)
        ).fetchone()["n"]
        self.assertEqual(n, 60)
        self.assertEqual(fetcher.get_watermark(self.conn, src["id"]), 160)  # 推进到最大 id
        self.assertEqual(len(calls), 3)

    def test_tg_first_run_sets_watermark_without_backfill(self):
        src = self._add_source(9104, "TELEGRAM_WEB", "https://t.me/s/demo")
        fake, calls = _fake_fetch([("t.me/s/demo", _tg_page(_tg_posts(141, 160)))])
        with mock.patch.object(fetcher, "fetch_http", fake):
            res = fetcher.crawl_source(self.conn, src)
        self.assertEqual(res[0]["count"], 20)
        self.assertEqual(len(calls), 1)  # 只有页一一跳
        self.assertEqual(fetcher.get_watermark(self.conn, src["id"]), 160)

    def test_discourse_crawl_merges_backfill_and_advances_watermark(self):
        src = self._add_source(9105, "DISCOURSE_JSON", "https://forum.example.com/latest.json")
        fetcher.set_watermark(self.conn, src["id"], 50)
        fake, calls = _fake_fetch([
            ("page=2", _dj_page(range(200, 230))),
            ("page=3", _dj_page(range(300, 330))),
            ("page=4", _dj_page(range(400, 430))),
            ("latest.json", _dj_page(range(100, 130))),  # 页一
        ])
        with mock.patch.object(fetcher, "fetch_http", fake):
            res = fetcher.crawl_source(self.conn, src)
        self.assertEqual(res[0]["count"], 120)  # 页一 30 + 回捞 90
        self.assertEqual(fetcher.get_watermark(self.conn, src["id"]), 429)
        self.assertEqual(len(calls), 4)


class TestLastCrawlStampOnCompletion(_TempDbCase):
    """ADR 0012 阶段 2.3：抓到即打戳，与本轮是否产出新条目无关。

    缺陷：last_crawl_at 过去只写在 _store_items 里，page_watch_crawl 的
    baseline / unchanged 分支提前 return 绕过它 —— 「页面没变化」=「没抓过」。
    run_scan 的 `last is None` 于是恒真，这些源永远到期、每 3 小时重抓、
    仍不写戳。实测 9 个盯梢源的 crawl_interval_minutes（15360 分钟）完全失效。
    """

    def _last_crawl(self, sid):
        return self.conn.execute(
            "SELECT last_crawl_at FROM t_source WHERE id=?", (sid,)
        ).fetchone()["last_crawl_at"]

    def test_stamps_even_when_zero_new_items(self):
        """本轮 0 条新条目（全是去重命中）也必须打戳。"""
        src = self._add_source(9201, "RSS", "https://example.com/feed")
        self.assertIsNone(self._last_crawl(src["id"]), "前置：last_crawl_at 初始为空")
        html = ("<?xml version='1.0'?><rss><channel><title>t</title><item>"
                "<title>唯一一条</title><link>https://example.com/a</link>"
                "</item></channel></rss>")
        fake, _ = _fake_fetch([("example.com/feed", html)])
        with mock.patch.object(fetcher, "fetch_http", fake):
            first = fetcher.crawl_source(self.conn, src)
        self.assertEqual(first[0]["inserted"], 1)
        self.assertIsNotNone(self._last_crawl(src["id"]))

        # 第二轮内容完全相同 → 0 条新入库，但戳必须仍被刷新路径覆盖
        with mock.patch.object(fetcher, "fetch_http", fake):
            second = fetcher.crawl_source(self.conn, src)
        self.assertEqual(second[0]["inserted"], 0, "重复内容应被 content_hash 拦掉")
        self.assertIsNotNone(self._last_crawl(src["id"]))

    def test_no_stamp_on_error_result(self):
        """抓取失败不打戳——失败由 consecutive_fail_count / S2 处理。

        注意失败在本模块内被转成 `[{"_error": ...}]` 返回而非外抛
        （各适配器 except 分支），所以要断言返回值的形态。
        """
        src = self._add_source(9202, "RSS", "https://example.com/feed")
        with mock.patch.object(fetcher, "fetch_http",
                               mock.Mock(side_effect=OSError("network down"))):
            res = fetcher.crawl_source(self.conn, src)
        self.assertTrue(res[0].get("_error"))
        self.assertIsNone(self._last_crawl(src["id"]), "失败时不该打戳")

    def test_manual_source_not_stamped(self):
        """MANUAL 走人工投喂通道（返回 _skipped 标记），不该被当成抓过。"""
        src = self._add_source(9203, "MANUAL", "manual://feed")
        res = fetcher.crawl_source(self.conn, src)
        self.assertTrue(res[0].get("_skipped"))
        self.assertIsNone(self._last_crawl(src["id"]))

    def test_success_clears_stale_failure_streak(self):
        """成功一次即清零 consecutive_fail_count（ADR 0009 定的语义）。

        同族缺陷：清零过去也只写在 _store_items 里，page_watch 的
        baseline/unchanged 分支绕过它，于是盯梢·火山引擎常年 fail=7 且
        永不自愈——S2 死亡信号永久挂着，源再健康也拿不回 ACTIVE。
        """
        src = self._add_source(9204, "RSS", "https://example.com/feed")
        self.conn.execute(
            "UPDATE t_source SET consecutive_fail_count=7 WHERE id=?", (src["id"],))
        self.conn.commit()
        html = ("<?xml version='1.0'?><rss><channel><title>t</title><item>"
                "<title>清零用</title><link>https://example.com/b</link>"
                "</item></channel></rss>")
        fake, _ = _fake_fetch([("example.com/feed", html)])
        with mock.patch.object(fetcher, "fetch_http", fake):
            fetcher.crawl_source(self.conn, src)
        fail = self.conn.execute(
            "SELECT consecutive_fail_count FROM t_source WHERE id=?", (src["id"],)
        ).fetchone()["consecutive_fail_count"]
        self.assertEqual(fail, 0)

    def test_error_does_not_clear_failure_streak(self):
        """失败不清零（否则 S2 永远攒不到阈值，死亡熔断形同虚设）。"""
        src = self._add_source(9205, "RSS", "https://example.com/feed")
        self.conn.execute(
            "UPDATE t_source SET consecutive_fail_count=2 WHERE id=?", (src["id"],))
        self.conn.commit()
        with mock.patch.object(fetcher, "fetch_http",
                               mock.Mock(side_effect=OSError("network down"))):
            fetcher.crawl_source(self.conn, src)
        fail = self.conn.execute(
            "SELECT consecutive_fail_count FROM t_source WHERE id=?", (src["id"],)
        ).fetchone()["consecutive_fail_count"]
        self.assertGreaterEqual(fail, 2, "失败时不该清零")


class TestDoctorHeartbeatThreshold(_TempDbCase):
    """阈值自洽：3h cadence × 3 周期 = 9h（旧 36h = 缺 11 个周期才报警）。"""

    def _hb(self, hours_ago):
        stale = datetime.now(timezone.utc) - timedelta(hours=hours_ago)
        db.set_config(self.conn, doctor.HEARTBEAT_KEY, stale.strftime("%Y-%m-%dT%H:%M:%S.%fZ"))

    def test_threshold_is_three_cadence_cycles(self):
        self.assertEqual(doctor.HEARTBEAT_STALE_H, 9.0)

    def test_over_9h_is_crit(self):
        self._hb(10)
        checks = doctor.run_checks(self.conn, proxy_probe=lambda a: True)
        lv = {c["name"]: c["level"] for c in checks}
        self.assertEqual(lv["心跳"], doctor.CRIT)

    def test_under_9h_is_ok(self):
        self._hb(8)
        checks = doctor.run_checks(self.conn, proxy_probe=lambda a: True)
        lv = {c["name"]: c["level"] for c in checks}
        self.assertEqual(lv["心跳"], doctor.OK)


class TestForceUtf8Stdio(unittest.TestCase):
    def test_callable_and_safe_on_any_stream(self):
        # unittest 捕获下的 stdout 可能不支持 reconfigure → 应回落不崩
        db.force_utf8_stdio()
        print("GBK 控制台兜底：中文/✓/🐑 输出不应崩溃")  # noqa: T201


if __name__ == "__main__":
    unittest.main()
