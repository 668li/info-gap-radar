"""
tests/test_urlnorm_dedup.py — 去重双键（ADR 0019 阶段 2）回归测试

覆盖：
  - urlnorm.canonical_url：追踪参数剥离 / 大小写 / 默认端口 / 尾斜杠 / 相对路径 /
    **保留 fragment**（论坛不同楼层不可合并，见 urlnorm 模块边界说明）
  - urlnorm.content_fp：排除时间戳（同样内容不同抓取时刻 → 同指纹）
  - _store_items 双键行为：完全重复不新增 / 标题改写不新增（同 link_key）/
    **消息被编辑走 UPDATE 原行 + t_audit_log 留痕** / 追踪参数变体合并
  - backfill_identity_keys：只补键不删行；空 URL 行不被选中（否则死循环）
"""
import os
import shutil
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))

import fetcher  # noqa: E402
import urlnorm  # noqa: E402
from db import init_db, get_connection, PROFILE_DEFAULT  # noqa: E402


class TestCanonicalUrl(unittest.TestCase):
    def test_strips_tracking_params(self):
        a = urlnorm.canonical_url("https://x.dev/p?utm_source=weibo&id=7&fbclid=abc")
        b = urlnorm.canonical_url("https://x.dev/p?id=7")
        self.assertEqual(a, b)
        self.assertNotIn("utm_", a)
        self.assertNotIn("fbclid", a)

    def test_keeps_semantic_params_and_order(self):
        # ref/from 这类语义参数不删；参数顺序也不重排（签名 URL 顺序有语义）
        self.assertEqual(
            urlnorm.canonical_url("https://x.dev/p?a=1&ref=mail"),
            "https://x.dev/p?a=1&ref=mail")
        self.assertEqual(urlnorm.canonical_url("https://x.dev/p?b=2&a=1"),
                         "https://x.dev/p?b=2&a=1")

    def test_case_port_trailing_slash(self):
        self.assertEqual(urlnorm.canonical_url("HTTPS://X.DEV:443/p/"),
                         "https://x.dev/p")
        self.assertEqual(urlnorm.canonical_url("http://x.dev:80/p"), "http://x.dev/p")

    def test_keeps_fragment(self):
        # 论坛不同楼层是两条消息：去掉 fragment 会让后一条覆盖前一条（数据丢失）
        self.assertNotEqual(
            urlnorm.canonical_url("https://f.io/t/1#post_5"),
            urlnorm.canonical_url("https://f.io/t/1#post_6"))

    def test_relative_and_empty(self):
        self.assertEqual(urlnorm.canonical_url("/t/123"), "/t/123")
        self.assertEqual(urlnorm.canonical_url(""), "")
        self.assertIsNone(urlnorm.link_key(None))
        self.assertIsNone(urlnorm.link_key(""))


class TestContentFp(unittest.TestCase):
    def test_excludes_timestamp(self):
        self.assertEqual(urlnorm.content_fp("标题", "正文"),
                         urlnorm.content_fp(" 标题 ", "正文 "))

    def test_differs_on_content_change(self):
        self.assertNotEqual(urlnorm.content_fp("标题", "送 100 额度"),
                            urlnorm.content_fp("标题", "送 200 额度"))


class _TempDbCase(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.mkdtemp(prefix="dedup_test_")
        self.path = os.path.join(self.tmpdir, "t.db")
        init_db(self.path)
        self.conn = get_connection(self.path)
        self.conn.execute(
            """INSERT INTO t_source
               (id, profile_id, name, biz_url, source_type, circle_code, category_code,
                frequency, crawl_interval_minutes, priority, status)
               VALUES (?,?,?,?,?,?,?,?,?,?,?)""",
            (8001, PROFILE_DEFAULT, "TG测试", "https://t.me/s/demo", "TELEGRAM_WEB",
             "general", "uncategorized", "daily", 240, 7, "ACTIVE"),
        )
        self.conn.commit()
        self.source = dict(self.conn.execute(
            "SELECT * FROM t_source WHERE id=8001").fetchone())

    def tearDown(self):
        self.conn.close()
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def _store(self, items):
        return fetcher._store_items(self.conn, self.source, "TELEGRAM_WEB", items,
                                    "TelegramWebAdapter", [], None, 200)[0]

    def _rows(self):
        return [dict(r) for r in self.conn.execute(
            "SELECT id, title, raw_content, url, content_fp, processed, extra "
            "FROM t_raw_item ORDER BY id").fetchall()]


class TestEcomNoiseTerminal(_TempDbCase):
    """电商价格噪声入库即终态（2026-10-06 实测：T0 入库 26% 是这类返佣垃圾）。

    三条验收点缺一不可：
    ① **仍入库**（宪法「信息不失踪」——不是丢弃，行要可审计可回捞）；
    ② `processed=2` 终态 + `extra.terminal='ecom_noise'` 留痕——不再占 entity 的
       3 轮重跑预算（MAX_RELINK_PER_RUN=4000，而真积压上万，是真羊毛的稀缺资源）；
    ③ **零误伤**——含「券」的正规福利必须照常入库（#1428 阿里云 300 元/年算力券
       就是活例子，这正是不能只按「券」字过滤的原因）。
    """

    def test_noise_marked_terminal_but_kept(self):
        st = self._store([{"title": "8.7亓 植护经期安睡裤 拍下立减",
                           "url": "https://t.me/shop/1", "summary": "券后 5.9 返现"}])
        self.assertEqual(st["inserted"], 1)
        self.assertEqual(st["ecom_noise"], 1)
        row = self._rows()[0]
        self.assertEqual(row["processed"], 2, "噪声必须置终态，不再吃重跑预算")
        self.assertIn("ecom_noise", row["extra"] or "")

    def test_real_wool_not_touched(self):
        st = self._store([{"title": "阿里云云工开物：每人 300 元/年 免费算力券",
                           "url": "https://x.dev/aliyun", "summary": "学生认证后领取"}])
        self.assertEqual(st["ecom_noise"], 0)
        self.assertEqual(self._rows()[0]["processed"], 0)

    def test_only_applies_to_telegram(self):
        """判据只作用于 TG 策展频道——证据在抓取源类型，不在字面。"""
        st = fetcher._store_items(
            self.conn, self.source, "RSS",
            [{"title": "某返现活动 券后 5 元", "url": "https://x.dev/a", "summary": "x"}],
            "FeedAdapter", [], None, 200)[0]
        self.assertEqual(st["ecom_noise"], 0)


class TestStoreIdentity(_TempDbCase):
    def test_first_insert_then_exact_dup(self):
        item = [{"title": "白嫖 100 额度", "url": "https://t.me/demo/1",
                 "summary": "白嫖 100 额度", "published": "2026-10-04T10:00:00+00:00"}]
        self.assertEqual(self._store(item)["inserted"], 1)
        st = self._store(item)
        self.assertEqual(st["inserted"], 0)
        self.assertEqual(st["edited"], 0)
        self.assertEqual(len(self._rows()), 1)

    def test_title_rewrite_is_not_new_row(self):
        self._store([{"title": "GLM 送 100 额度", "url": "https://t.me/demo/2",
                      "summary": "GLM 送 100 额度"}])
        # 同一链接、标题被频道改了 → 同 link_key，不应新增行
        st = self._store([{"title": "【限时】GLM 送 100 额度（已验证）",
                           "url": "https://t.me/demo/2",
                           "summary": "【限时】GLM 送 100 额度（已验证）"}])
        self.assertEqual(st["inserted"], 0)
        rows = self._rows()
        self.assertEqual(len(rows), 1)
        self.assertIn("限时", rows[0]["title"])

    def test_edited_message_updates_row_and_leaves_audit(self):
        self._store([{"title": "GLM 送 100 额度", "url": "https://t.me/demo/3",
                      "summary": "GLM 送 100 额度，10 月 10 日截止"}])
        st = self._store([{"title": "GLM 送 100 额度", "url": "https://t.me/demo/3",
                           "summary": "GLM 送 200 额度，10 月 12 日截止"}])
        self.assertEqual(st["inserted"], 0)
        self.assertEqual(st["edited"], 1)
        rows = self._rows()
        self.assertEqual(len(rows), 1)
        self.assertIn("200", rows[0]["raw_content"])
        self.assertIn("12 日", rows[0]["raw_content"])
        audit = self.conn.execute(
            "SELECT COUNT(*) c FROM t_audit_log WHERE action='raw_item_edit'").fetchone()
        self.assertEqual(audit["c"], 1)

    def test_tracking_param_variant_merges(self):
        self._store([{"title": "白嫖", "url": "https://x.dev/p?id=7",
                      "summary": "白嫖"}])
        st = self._store([{"title": "白嫖", "url": "https://x.dev/p?id=7&utm_source=weibo",
                           "summary": "白嫖"}])
        self.assertEqual(st["inserted"], 0)
        self.assertEqual(len(self._rows()), 1)

    def test_different_sources_not_merged(self):
        """同链接、不同标题的跨源条目仍是两条：互证计数依赖它。

        注意「同链接且标题逐字相同」的跨源条目在本次改造**之前**就已经被
        UNIQUE(profile_id, content_hash) 合并——那是既有语义，本层不改。
        """
        self._store([{"title": "白嫖 100 额度", "url": "https://t.me/demo/9",
                      "summary": "白嫖 100 额度"}])
        other = dict(self.source)
        other["id"] = 8002
        self.conn.execute(
            "INSERT INTO t_source (id, profile_id, name, biz_url, source_type, "
            "circle_code, category_code, frequency, crawl_interval_minutes, "
            "priority, status) VALUES (8002, ?, 'TG源2', 'https://t.me/s/demo2', "
            "'TELEGRAM_WEB', 'general', 'uncategorized', 'daily', 240, 7, 'ACTIVE')",
            (PROFILE_DEFAULT,),
        )
        fetcher._store_items(self.conn, other, "TELEGRAM_WEB",
                             [{"title": "转发：白嫖 100 额度", "url": "https://t.me/demo/9",
                               "summary": "转发：白嫖 100 额度"}],
                             "TelegramWebAdapter", [], None, 200)
        self.assertEqual(len(self._rows()), 2)


class TestBackfill(_TempDbCase):
    def test_backfills_keys_only(self):
        self.conn.execute(
            """INSERT INTO t_raw_item
               (profile_id, source_id, content_hash, title, raw_content, url, fetched_at)
               VALUES (?,?,?,?,?,?, '2026-10-04T00:00:00.000Z')""",
            (PROFILE_DEFAULT, 8001, "h1", "标题A", "正文A", "https://x.dev/a"))
        # 空 URL 行：不能被选中，否则「循环回填到 remaining=0」会死循环
        self.conn.execute(
            """INSERT INTO t_raw_item
               (profile_id, source_id, content_hash, title, raw_content, url, fetched_at)
               VALUES (?,?,?,?,?,?, '2026-10-04T00:00:00.000Z')""",
            (PROFILE_DEFAULT, 8001, "h2", "标题B", "正文B", ""))
        self.conn.commit()
        st = fetcher.backfill_identity_keys(self.conn)
        self.assertEqual(st["filled"], 1)
        self.assertEqual(st["remaining"], 0)
        row = self.conn.execute(
            "SELECT link_key, content_fp FROM t_raw_item WHERE content_hash='h1'").fetchone()
        self.assertIsNotNone(row["link_key"])
        self.assertIsNotNone(row["content_fp"])

    def test_dry_run_writes_nothing(self):
        self.conn.execute(
            """INSERT INTO t_raw_item
               (profile_id, source_id, content_hash, title, raw_content, url, fetched_at)
               VALUES (?,?,?,?,?,?, '2026-10-04T00:00:00.000Z')""",
            (PROFILE_DEFAULT, 8001, "h1", "标题A", "正文A", "https://x.dev/a"))
        self.conn.commit()
        st = fetcher.backfill_identity_keys(self.conn, dry_run=True)
        self.assertEqual(st["filled"], 1)
        row = self.conn.execute(
            "SELECT link_key FROM t_raw_item WHERE content_hash='h1'").fetchone()
        self.assertIsNone(row["link_key"])


class TestPublishedFallback(_TempDbCase):
    """无 published_at 条目入库回填 fetched_at + published_estimated 标
    （2026-10-06 时效诊断：37.3% 条目延迟不可见，TOHUB/REBANG 整类 100% 缺失）。
    带真实时间的条目不受影响；延迟统计查询须用该标记排除回填行。"""

    def _row(self, content_hash):
        return dict(self.conn.execute(
            "SELECT id, title, published_at, fetched_at, extra FROM t_raw_item "
            "WHERE content_hash=?", (content_hash,)).fetchone())

    def test_missing_published_backfilled_and_marked(self):
        self._store([{"title": "热榜条目", "url": "https://top.dev/1", "summary": "s"}])
        row = dict(self.conn.execute(
            "SELECT published_at, fetched_at, extra FROM t_raw_item "
            "WHERE url='https://top.dev/1'").fetchone())
        self.assertEqual(row["published_at"], row["fetched_at"])
        import json as _json
        self.assertTrue(_json.loads(row["extra"])["published_estimated"])

    def test_real_published_not_marked(self):
        self._store([{"title": "TG 线报", "url": "https://t.me/demo/10",
                      "summary": "s", "published": "2026-10-06T01:00:00Z"}])
        row = dict(self.conn.execute(
            "SELECT published_at, extra FROM t_raw_item "
            "WHERE url='https://t.me/demo/10'").fetchone())
        self.assertEqual(row["published_at"], "2026-10-06T01:00:00Z")
        self.assertIsNone(row["extra"])

    def test_extra_merged_not_replaced(self):
        # rebang 等适配器自带 extra JSON：打标必须合并而不是覆盖既有键
        self._store([{"title": "热榜2", "url": "https://top.dev/2", "summary": "s",
                      "extra": '{"snapshot_id": "snap-1", "badges": ["热"]}'}])
        import json as _json
        cfg = _json.loads(dict(self.conn.execute(
            "SELECT extra FROM t_raw_item WHERE url='https://top.dev/2'"
        ).fetchone())["extra"])
        self.assertEqual(cfg["snapshot_id"], "snap-1")
        self.assertEqual(cfg["badges"], ["热"])
        self.assertTrue(cfg["published_estimated"])

    def test_backfill_published_estimates_history(self):
        # 历史行：无 published_at → 回填 fetched_at；坏格式 fetched_at → 跳过不回填
        self.conn.execute(
            """INSERT INTO t_raw_item
               (profile_id, source_id, content_hash, title, raw_content, url, fetched_at)
               VALUES (?,?,?,?,?,?, '2026-10-05T00:00:00.000Z')""",
            (PROFILE_DEFAULT, 8001, "h10", "历史A", "正文", "https://x.dev/a"))
        self.conn.execute(
            """INSERT INTO t_raw_item
               (profile_id, source_id, content_hash, title, raw_content, url, fetched_at)
               VALUES (?,?,?,?,?,?, '2026-08-09T01:10:908859Z')""",
            (PROFILE_DEFAULT, 8001, "h11", "历史坏", "正文", "https://x.dev/b"))
        self.conn.commit()
        st = fetcher.backfill_published_estimates(self.conn)
        self.assertEqual(st["filled"], 1)
        self.assertEqual(st["bad_fetched_skipped"], 1)
        # remaining=1：坏 fetched_at 行按设计不回填，留在"未回填"计数里
        self.assertEqual(st["remaining"], 1)
        row = self._row("h10")
        self.assertEqual(row["published_at"], "2026-10-05T00:00:00.000Z")
        import json as _json
        self.assertTrue(_json.loads(row["extra"])["published_estimated"])

    def test_backfill_dry_run_writes_nothing(self):
        self.conn.execute(
            """INSERT INTO t_raw_item
               (profile_id, source_id, content_hash, title, raw_content, url, fetched_at)
               VALUES (?,?,?,?,?,?, '2026-10-05T00:00:00.000Z')""",
            (PROFILE_DEFAULT, 8001, "h12", "历史B", "正文", "https://x.dev/c"))
        self.conn.commit()
        st = fetcher.backfill_published_estimates(self.conn, dry_run=True)
        self.assertEqual(st["filled"], 1)
        self.assertIsNone(self._row("h12")["published_at"])


if __name__ == "__main__":
    unittest.main()