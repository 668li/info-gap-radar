"""
tests/test_nav_directory.py — 导航站目录抽取器（nav_directory.py · ADR 0018）回归

锁八件事：
  ① 泛化解析：WebStack 系条目卡 <a data-url=站外直链 title=条目名> → [条目名,
    详情页URL, 分类, 优惠外链]；分类标题 <h4 class~tab-title> 归组
  ② HTML 实体 unescape（data-url 含 &amp;）与 offer_url 全局去重
  ③ 脏数据如实跳过（ttps:// 缺 h / data-url 空 / ftp: / 站内回指）——不猜测性修复
  ④ SSRF 卫生第一道（字符串级）：IP 直连 / localhost 优惠链拒绝；DNS 解析级由
    fetcher.is_safe_host 兜底（fetch_page 走 fetch_http，另有契约测试）
  ⑤ detect_directory_page：跨域域名数≥20 且羊毛语境 → 命中（offer_links 供入池）
  ⑥ ingest_entries：origin 证据带 site/category/detail_url；三层排除
    （域名级/整类级/RISK_NAME_RE）；已登记注册域跳过；write=False 零落库
  ⑦ fetcher NAV_DIRECTORY 适配器：parse 形态 + crawl_source 集成（t_raw_item
    落行 + external_links 交候选池钩子）+ 适配器内无 commit（试抓回滚语义）
  ⑧ scout 目录页探测钩子：no_feed 域名首页为目录页 → 批量入池（write 门控）

零网络：fetch/parse 全部 mock 或纯函数；DB 用 tempfile 临时库，绝不碰 radar_live.db。
"""
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))

import db  # noqa: E402
from db import init_db, get_connection  # noqa: E402
import nav_directory as nd  # noqa: E402
import fetcher  # noqa: E402
import source_scout as ss  # noqa: E402
import migrate  # noqa: E402

BASE = "https://nav.test/"


def _card(i: int, name: str, url: str, detail: str | None = None) -> str:
    d = detail or f"https://nav.test/sites/{i}.html"
    return (f'<article class="posts-item"><a href="{d}" data-id="{i}" '
            f'data-url="{url}" title="{name}">{name}</a></article>')


def _nav_html(cards: list[str], category: str = "AI人工智能",
              ctx: str = "学生优惠 免费 额度 教育折扣") -> str:
    return (f"<html><head><title>测试导航 · {ctx}</title></head><body>"
            f'<h4 class="tab-title text-gray"><i class="site-tag iconfont"></i>{category}</h4>'
            + "".join(cards) + "</body></html>")


def _many_domain_cards(n: int, start: int = 1) -> list[str]:
    # 每卡独立注册域（site<i>.example 保留 TLD）：ingest/probe 路径有注册域归并，
    # 共用 example.com 会被归并成 1 个候选——这正是要测的行为，fixture 不能撞。
    return [_card(i, f"优惠条目{i}", f"https://site{i}.example/deal")
            for i in range(start, start + n)]


class TempDbCase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="navdir_db_")
        self.path = os.path.join(self.tmp, "navdir_test.db")
        init_db(self.path)
        self.conn = get_connection(self.path)
        self._orig_defaults = db.get_connection.__defaults__
        db.get_connection.__defaults__ = (self.path,)

    def tearDown(self):
        db.get_connection.__defaults__ = self._orig_defaults
        self.conn.close()

    def _mk_source(self, url: str, stype: str = "NAV_DIRECTORY") -> int:
        cur = self.conn.execute(
            "INSERT INTO t_source (profile_id, name, biz_url, source_type)"
            " VALUES ('default', '测试源', ?, ?)", (url, stype))
        self.conn.commit()
        return cur.lastrowid


class TestParseNavDirectory(unittest.TestCase):
    def test_basic_fields_and_category(self):
        html = _nav_html([
            _card(1, "ChatGPT学生优惠", "https://chatgpt.example.com/students"),
            _card(2, "Gemini学生版", "https://gemini.example.com/students"),
        ], category="AI人工智能")
        entries = nd.parse_nav_directory(html, BASE)
        self.assertEqual(len(entries), 2)
        self.assertEqual(entries[0]["name"], "ChatGPT学生优惠")
        self.assertEqual(entries[0]["detail_url"], "https://nav.test/sites/1.html")
        self.assertEqual(entries[0]["offer_url"], "https://chatgpt.example.com/students")
        self.assertEqual(entries[0]["category"], "AI人工智能")   # h4 标题归组

    def test_html_entity_unescape(self):
        html = _nav_html([_card(1, "X", "https://a.example.com/p?ref=1&amp;g=2")])
        entries = nd.parse_nav_directory(html, BASE)
        self.assertEqual(entries[0]["offer_url"], "https://a.example.com/p?ref=1&g=2")

    def test_dirty_and_non_http_skipped_not_repaired(self):
        """脏数据如实跳过：ttps:// 缺 h / 空值 / ftp: ——不猜测性修复（2026-10-03
        实测 nav.edumails.cn #382 'ttps://edumail.vip' 与 #117 data-url 空的回归锁）"""
        html = _nav_html([
            _card(1, "脏数据", "ttps://edumail.example.com/524.html"),
            _card(2, "空外链", ""),
            _card(3, "ftp协议", "ftp://files.example.com/x"),
            _card(4, "正常条目", "https://ok.example.com"),
        ])
        entries = nd.parse_nav_directory(html, BASE)
        self.assertEqual([e["offer_url"] for e in entries], ["https://ok.example.com"])

    def test_ssrf_string_level_rejects_ip_and_localhost(self):
        """SSRF 卫生第一道：IP 直连/环回/私网/localhost 优惠链拒绝（DNS 解析级
        由 fetcher.is_safe_host 在抓取层兜底——fetch_page 走 fetch_http）。"""
        html = _nav_html([
            _card(1, "环回", "http://127.0.0.1:8080/admin"),
            _card(2, "私网", "http://10.0.0.1/x"),
            _card(3, "保留", "http://192.168.1.1/router"),
            _card(4, "localhost", "http://localhost:3000/dev"),
            _card(5, "正常", "https://fine.example.com"),
        ])
        entries = nd.parse_nav_directory(html, BASE)
        self.assertEqual([e["offer_url"] for e in entries], ["https://fine.example.com"])

    def test_same_site_and_duplicates_filtered(self):
        html = _nav_html([
            _card(1, "站内回指", "https://nav.test/about"),
            _card(2, "重复A", "https://dup.example.com"),
            _card(3, "重复B", "https://dup.example.com"),   # 同 URL 去重（parse 层）
        ])
        entries = nd.parse_nav_directory(html, BASE)
        self.assertEqual([e["offer_url"] for e in entries], ["https://dup.example.com"])

    def test_category_override_and_site_go_form(self):
        # 详情页形态：div.site-go 主链（站外直链在 href）
        html = ('<html><body><div class="site-go mt-3">'
                '<a href="https://offer.example.com/students" title="详情页条目">'
                "打开网站</a></div></body></html>")
        entries = nd.parse_nav_directory(html, "https://nav.test/sites/9.html")
        self.assertEqual(len(entries), 1)
        self.assertEqual(entries[0]["offer_url"], "https://offer.example.com/students")
        self.assertEqual(entries[0]["name"], "详情页条目")
        # 显式 category 覆盖页面内标题
        entries2 = nd.parse_nav_directory(_nav_html([_card(1, "A", "https://a.example.com")]),
                                          BASE, category="显式分类")
        self.assertEqual(entries2[0]["category"], "显式分类")

    def test_broken_html_best_effort(self):
        entries = nd.parse_nav_directory(_nav_html([_card(1, "A", "https://a.example.com")])
                                         + "<div class='unclosed>", BASE)
        self.assertEqual(len(entries), 1)


class TestDetectDirectoryPage(unittest.TestCase):
    def test_hit_with_enough_domains_and_context(self):
        html = _nav_html(_many_domain_cards(20))
        hit = nd.detect_directory_page(html, BASE)
        self.assertIsNotNone(hit)
        self.assertEqual(hit["external_domains"], 20)
        self.assertEqual(hit["entries"], 20)
        self.assertTrue(hit["offer_links"][0]["title"].startswith("优惠条目"))
        self.assertTrue(all(l["url"].startswith("https://site") for l in hit["offer_links"]))

    def test_miss_below_threshold(self):
        self.assertIsNone(nd.detect_directory_page(_nav_html(_many_domain_cards(19)), BASE))

    def test_miss_without_wool_context(self):
        # 条目名/路径也换成中性词：WOOL_CONTEXT_RE 扫的是剥标签全文，
        # 「优惠条目N」「/deal」本身就会命中语境（fixture 不能自带语境词）
        cards = [_card(i, f"站点{i}", f"https://site{i}.example/page")
                 for i in range(1, 21)]
        html = ("<html><head><title>x</title></head><body>"
                '<h4 class="tab-title">分类</h4>' + "".join(cards) + "</body></html>")
        self.assertIsNone(nd.detect_directory_page(html, BASE))

    def test_offer_links_capped_at_60(self):
        html = _nav_html(_many_domain_cards(80))
        hit = nd.detect_directory_page(html, BASE)
        self.assertEqual(hit["external_domains"], 80)
        self.assertEqual(len(hit["offer_links"]), 60)


class TestIngestEntries(TempDbCase):
    # 各条独立注册域（保留 TLD .example / .test），避免相互注册域归并干扰断言
    ENTRIES = [
        {"name": "ChatGPT学生优惠", "detail_url": f"{BASE}sites/1.html",
         "offer_url": "https://chatgtest.example/students", "category": "AI人工智能"},
        {"name": "Note教育版", "detail_url": f"{BASE}sites/2.html",
         "offer_url": "https://notiontest.example/education", "category": "办公必备"},
        {"name": "高端edu邮箱【镇店之宝】", "detail_url": f"{BASE}sites/3.html",
         "offer_url": "https://edumailshoptest.example/426", "category": "邮箱推荐"},
        {"name": "某镜像站", "detail_url": f"{BASE}sites/4.html",
         "offer_url": "https://mirrortest.example/register", "category": "中国AI"},
        {"name": "已登记站", "detail_url": f"{BASE}sites/5.html",
         "offer_url": "https://knowntest.example", "category": "热门优惠"},
    ]

    def test_ingest_with_evidence_and_exclusions(self):
        self._mk_source("https://knowntest.example")   # 已登记注册域
        stats = nd.ingest_entries(
            self.conn, self.ENTRIES, site="nav.test",
            exclude_domains={"mirrortest.example"},
            exclude_categories={"邮箱推荐"})
        self.assertEqual(stats["seen_entries"], 5)
        self.assertEqual(stats["new"], 2)              # chatgpt/notion 两域入池
        self.assertEqual(stats["domains_proposed"], 3)  # 已登记站在提案层仍计数
        self.assertEqual(len(stats["domain_skipped"]), 1)      # 镜像站域名级排除
        self.assertEqual(len(stats["category_skipped"]), 1)    # 邮箱推荐整类排除
        row = self.conn.execute(
            "SELECT domain, name, origin, signal_hits FROM t_source_candidate"
            " WHERE domain='chatgtest.example'").fetchone()
        self.assertIsNotNone(row)
        origin = json.loads(row["origin"])
        self.assertEqual(origin[0]["via"], "nav_directory")
        self.assertEqual(origin[0]["site"], "nav.test")
        self.assertEqual(origin[0]["category"], "AI人工智能")
        self.assertEqual(origin[0]["detail_url"], f"{BASE}sites/1.html")
        self.assertEqual(origin[0]["entry"], "ChatGPT学生优惠")

    def test_risk_name_pattern_fallback(self):
        """RISK_NAME_RE 兜底：不在排除清单的成品号条目也被名称级剔除。"""
        stats = nd.ingest_entries(
            self.conn,
            [{"name": "美国edu教育邮箱A型", "detail_url": "", "offer_url":
              "https://sneakytest.example/shop/1", "category": "未标注"}],
            site="nav.test")
        self.assertEqual(stats["new"], 0)
        self.assertEqual(len(stats["risk_skipped"]), 1)
        n = self.conn.execute("SELECT COUNT(*) c FROM t_source_candidate").fetchone()["c"]
        self.assertEqual(n, 0)

    def test_dry_run_writes_nothing(self):
        stats = nd.ingest_entries(self.conn, self.ENTRIES, site="nav.test", write=False)
        self.assertGreater(stats["domains_proposed"], 0)
        n = self.conn.execute("SELECT COUNT(*) c FROM t_source_candidate").fetchone()["c"]
        self.assertEqual(n, 0)

    def test_ad_blacklist_never_enters_via_discovery_gate(self):
        """AD_BLACKLIST 域名（google.com）即便出现在导航条目里也不进候选池。

        2026-10-06 域级 kill-list 统一（日报质量轮 P1-1）：拦截点从
        record_candidate 下游闸前移到 ingest 统计层——黑名单域直接进
        domain_skipped（与站点手工 --exclude-domain 同一张表的两种来源），
        不再「提案了但被下游拦下」。入池结果不变：候选表 0 行。"""
        stats = nd.ingest_entries(
            self.conn,
            [{"name": "谷歌学生", "detail_url": "", "offer_url":
              "https://google.com/edu", "category": "办公必备"}],
            site="nav.test")
        self.assertEqual(stats["new"], 0)
        self.assertEqual(stats["domains_proposed"], 0)   # 统计层即拦，不提案
        self.assertEqual(
            [s["domain"] for s in stats["domain_skipped"]], ["google.com"])
        n = self.conn.execute("SELECT COUNT(*) c FROM t_source_candidate").fetchone()["c"]
        self.assertEqual(n, 0)


class TestCrawlNav(unittest.TestCase):
    def test_pagination_until_empty_and_404_silent(self):
        """分类页翻页：/page/N/ 逐页跟进；空页/404 即止且不计 pages_failed。"""
        page1 = _nav_html(_many_domain_cards(3, start=1), category="设计开发")
        page2 = _nav_html(_many_domain_cards(2, start=4), category="设计开发")
        page3 = _nav_html([], category="设计开发")

        def fake_fetch(url: str) -> str:
            if url == "https://nav.test/":
                return _nav_html(_many_domain_cards(1, start=90), category="热门优惠")
            if url.endswith("/favorites/biz"):
                return page1
            if url.endswith("/favorites/biz/page/2/"):
                return page2
            if url.endswith("/favorites/biz/page/3/"):
                return page3
            raise RuntimeError(f"404: {url}")

        entries, report = nd.crawl_nav(
            "https://nav.test/", [("设计开发", "https://nav.test/favorites/biz")],
            fetch=fake_fetch)
        self.assertEqual(report["pages_fetched"], 4)     # 首页 + 3 页（第3页空即止）
        self.assertEqual(report["pages_failed"], [])
        self.assertEqual(len(entries), 6)
        self.assertEqual(report["categories"], ["热门优惠", "设计开发"])
        self.assertTrue(all(e["category"] == "设计开发" for e in entries[1:]))

    def test_home_page_failure_recorded(self):
        def boom(url):
            raise RuntimeError("down")
        entries, report = nd.crawl_nav("https://nav.test/", fetch=boom)
        self.assertEqual(entries, [])
        self.assertEqual(report["pages_failed"], ["https://nav.test/"])

    def test_pagination_404_stops_without_entries(self):
        def fake_fetch(url: str) -> str:
            if url == "https://nav.test/":
                return _nav_html([], category="x")
            if url.endswith("/favorites/solo"):
                return _nav_html(_many_domain_cards(2, start=1), category="solo")
            raise RuntimeError("404")
        entries, report = nd.crawl_nav(
            "https://nav.test/", [("solo", "https://nav.test/favorites/solo")],
            fetch=fake_fetch)
        self.assertEqual(len(entries), 2)
        self.assertEqual(report["pages_fetched"], 2)     # 首页+分类第1页（page/2 404 静默止）


class TestFetcherAdapter(TempDbCase):
    FIXTURE = _nav_html([
        _card(1, "Cursor学生优惠", "https://cursor.example.com/students"),
        _card(2, "Perplexity教育版", "https://perplexity.example.com/edu"),
        _card(3, "成品号店铺", "https://shop.example.com/edu-mail"),
    ], category="AI人工智能")

    def test_parse_items_shape_and_risk_filter(self):
        items = fetcher.parse_nav_directory_items(self.FIXTURE, BASE)
        self.assertEqual(len(items), 2)                 # 成品号条目被 RISK_NAME_RE 剔除
        self.assertEqual(items[0]["title"], "Cursor学生优惠")
        self.assertEqual(items[0]["url"], "https://cursor.example.com/students")
        self.assertIn("[导航目录|AI人工智能]", items[0]["summary"])
        extra = json.loads(items[0]["extra"])
        self.assertEqual(extra["nav_detail_url"], f"{BASE}sites/1.html")
        self.assertEqual(extra["nav_category"], "AI人工智能")

    def test_type_registered_everywhere(self):
        self.assertIn("NAV_DIRECTORY", fetcher.STRUCT_HASH_TYPES)
        self.assertEqual(migrate.TYPE_MAP["nav_directory"], "NAV_DIRECTORY")

    def test_crawl_source_integration_stores_items_and_links(self):
        """集成：NAV_DIRECTORY 源真实走 crawl_source → t_raw_item 落行 +
        external_links 返回（run_scan 批末交 discovery 钩子入候选池）。"""
        sid = self._mk_source(BASE)
        with mock.patch.object(fetcher, "fetch_http",
                               lambda url, user_agent=None, retries=1:
                               (self.FIXTURE, "utf-8", 200)):
            res = fetcher.crawl_source(self.conn, {"id": sid, "biz_url": BASE,
                                                   "source_type": "NAV_DIRECTORY",
                                                   "name": "测试导航站",
                                                   "keyword_filter": None})
        self.assertFalse(res[0].get("_error"), res[0].get("_error"))
        self.assertEqual(res[0]["count"], 2)
        self.assertEqual(res[0]["inserted"], 2)
        links = res[0]["external_links"]
        self.assertEqual({l["url"] for l in links},
                         {"https://cursor.example.com/students",
                          "https://perplexity.example.com/edu"})
        rows = self.conn.execute(
            "SELECT title, url, adapter_name, extra FROM t_raw_item"
            " WHERE source_id=? ORDER BY id", (sid,)).fetchall()
        self.assertEqual(len(rows), 2)
        self.assertEqual(rows[0]["adapter_name"], "NavDirectoryAdapter")
        self.assertEqual(json.loads(rows[0]["extra"])["nav_category"], "AI人工智能")

    def test_adapter_branch_has_no_commit(self):
        """试抓回滚语义前提：NAV_DIRECTORY 分支采集链路内不得 commit。"""
        import inspect
        src = inspect.getsource(fetcher._crawl_source)
        nav_branch = src.split('stype == "NAV_DIRECTORY"')[1].split("elif")[0]
        self.assertNotIn("conn.commit()", nav_branch)
        self.assertNotIn(".commit()", nav_branch)


class TestScoutDirectoryHook(TempDbCase):
    NAV_FIXTURE = _nav_html(_many_domain_cards(25))

    def test_probe_detects_directory_page_on_no_feed(self):
        with mock.patch.object(ss.discovery, "probe_feed", lambda d: (None, None)), \
             mock.patch.object(ss, "_http_text",
                               lambda u: self.NAV_FIXTURE if u == "https://navsite.org/" else None):
            p = ss._probe_domain("navsite.org", ["优惠"])
        self.assertEqual(p["error"], "no_feed")
        self.assertEqual(p["directory_page"]["external_domains"], 25)

    def test_probe_no_directory_when_plain_site(self):
        with mock.patch.object(ss.discovery, "probe_feed", lambda d: (None, None)), \
             mock.patch.object(ss, "_http_text", lambda u: "<html><body>文章页</body></html>"):
            p = ss._probe_domain("blog.org", ["优惠"])
        self.assertNotIn("directory_page", p)

    def test_run_scout_directory_batch_pooling_gated_by_write(self):
        """probe 遇目录页 → 外链批量入候选池（write 门控）；元信源本身不自动注册。"""
        chans = {"gnews": lambda qs: [{"title": "某导航站", "url": "https://navsite.org",
                                       "snippet": "学生优惠导航", "channel": "gnews",
                                       "query": "q"}],
                 "bing_news": lambda qs: [], "bing": lambda qs: [], "github": lambda qs: []}
        probe_result = {"domain": "navsite.org", "feed_url": None,
                        "source_type": None, "relevance": None,
                        "freshness_days": None, "sample": [], "error": "no_feed",
                        "directory_page": nd.detect_directory_page(self.NAV_FIXTURE, BASE)}
        with mock.patch.object(ss, "_probe_domain", lambda d, k: dict(probe_result)):
            rep = ss.run_scout("教育", ["学生优惠"], conn=self.conn,
                               channels=chans, write=True)
        self.assertEqual(rep["directory_pages_found"], 1)
        self.assertEqual(rep["directory_pool_new"], 25)
        # 候选池 26 = 目录外链 25 + navsite.org 自身（run_scout ⑤a 候选落库先行）
        n = self.conn.execute("SELECT COUNT(*) c FROM t_source_candidate").fetchone()["c"]
        self.assertEqual(n, 26)
        # 元信源本身不进 t_source（纪律：只入池不转正）
        s = self.conn.execute("SELECT COUNT(*) c FROM t_source").fetchone()["c"]
        self.assertEqual(s, 0)

    def test_run_scout_dry_run_does_not_pool(self):
        chans = {"gnews": lambda qs: [{"title": "某导航站", "url": "https://navsite.org",
                                       "snippet": "", "channel": "gnews", "query": "q"}],
                 "bing_news": lambda qs: [], "bing": lambda qs: [], "github": lambda qs: []}
        probe_result = {"domain": "navsite.org", "error": "no_feed",
                        "directory_page": nd.detect_directory_page(self.NAV_FIXTURE, BASE)}
        with mock.patch.object(ss, "_probe_domain", lambda d, k: dict(probe_result)):
            rep = ss.run_scout("教育", ["学生优惠"], conn=self.conn,
                               channels=chans, write=False)
        self.assertEqual(rep["directory_pages_found"], 1)
        self.assertEqual(rep["directory_pool_new"], 0)
        n = self.conn.execute("SELECT COUNT(*) c FROM t_source_candidate").fetchone()["c"]
        self.assertEqual(n, 0)


class TestFetchPageContract(unittest.TestCase):
    def test_fetch_page_uses_fetch_http_and_rejects_non_200(self):
        """fetch_page 契约：走 fetcher.fetch_http（SSRF 卫生唯一入口），非 200 抛。"""
        calls: list[str] = []

        def fake(url: str, user_agent=None, retries=1):
            calls.append(url)
            return ("<html/>", "utf-8", 403)

        with mock.patch.object(fetcher, "fetch_http", fake):
            with self.assertRaises(RuntimeError):
                nd.fetch_page("https://nav.test/")
        self.assertEqual(calls, ["https://nav.test/"])


if __name__ == "__main__":
    unittest.main()
