"""
tests/test_source_scout.py — 信源侦察（source_scout.py · ADR 0015）回归

锁九件事：
  ① gen_queries 确定性：同输入同输出、四通道分组封顶、双语模板覆盖
  ② Bing 重定向解码：u=a1<base64url> → 真实 URL；垃圾输入返回 None
  ③ News RSS 解析：CDATA 标题 + <source url> 真域名；无 source 回落 link；坏块跳过
  ④ gnews/bing_news 通道：双语 locale 选择、跳转链不混入
  ⑤ GitHub 通道：仓库 hit + 机会语境 README 挖矿（无语境行不挖）+ OPML 直出 + 挖矿上限
  ⑥ 域名聚合层：kw_hits/n_hits 聚合评分排序、噪声域剔除、注册域归并、存量剔除
  ⑦ 候选落库幂等：重复发现 discover_count+1 + origin 证据链追加；聚合命中计数
  ⑧ run_scout 全流程：mock 通道零网络跑通；write=False 零落库；probe 排序用候选
    自身证据（干跑不落库也正确花预算——首轮实测回归锁）
  ⑨ 报告渲染：含新域名表/probe 表/人工转正指引

零网络：_http_text 与 _probe_domain 全 monkeypatch；DB 用临时库，绝不碰 radar_live.db。
"""
import base64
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
import source_scout as ss  # noqa: E402


def _fake_http(responses: dict[str, str], calls: list | None = None):
    """_http_text 替身：URL 前缀匹配返回 fixture，未命中返回 None。"""
    def _get(url: str) -> str | None:
        if calls is not None:
            calls.append(url)
        for prefix, body in responses.items():
            if url.startswith(prefix):
                return body
        return None
    return _get


class ScoutTestBase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="scout_db_")
        self.path = os.path.join(self.tmp, "scout_test.db")
        init_db(self.path)
        self.conn = get_connection(self.path)
        self._orig_defaults = db.get_connection.__defaults__
        db.get_connection.__defaults__ = (self.path,)

    def tearDown(self):
        db.get_connection.__defaults__ = self._orig_defaults
        self.conn.close()


class TestGenQueries(ScoutTestBase):
    def test_deterministic_and_capped(self):
        a = ss.gen_queries("教育", ["奖学金", "竞赛"])
        b = ss.gen_queries("教育", ["奖学金", "竞赛"])
        self.assertEqual(a, b)
        for ch in ("gnews", "bing_news", "bing"):
            self.assertLessEqual(len(a[ch]), ss.WEB_QUERY_CAP)
        self.assertLessEqual(len(a["github"]), ss.GH_QUERY_CAP)

    def test_bilingual_coverage(self):
        q = ss.gen_queries("教育", ["奖学金"])
        self.assertTrue(any("奖学金" in x for x in q["gnews"]))
        self.assertTrue(any("awesome" in x for x in q["gnews"]))   # 英文模板进 gnews
        self.assertTrue(any("奖学金" in x for x in q["bing_news"]))

    def test_empty_keywords_falls_back_to_topic(self):
        q = ss.gen_queries("竞赛报名", [])
        self.assertTrue(any("竞赛报名" in x for x in q["gnews"]))


class TestBingDecode(unittest.TestCase):
    def test_decode_roundtrip(self):
        real = "https://mp.weixin.qq.com/s/abc123"
        token = base64.urlsafe_b64encode(real.encode()).decode().rstrip("=")
        ck = f"https://www.bing.com/ck/a?!&&p=dead&u=a1{token}"
        self.assertEqual(ss._decode_bing_redirect(ck), real)

    def test_garbage_returns_none(self):
        self.assertIsNone(ss._decode_bing_redirect("https://www.bing.com/ck/a?x=1"))
        self.assertIsNone(ss._decode_bing_redirect(
            "https://www.bing.com/ck/a?u=a1%%%not-base64"))


GNEWS_XML = """<?xml version="1.0"?><rss version="2.0"><channel>
<title>教育 - 最新</title><item>
<title><![CDATA[国家奖学金评审通知发布 - 高校之窗]]></title>
<link>https://news.google.com/rss/articles/CBMi?oc=5</link>
<source url="https://www.gaoxiao.cn">高校之窗</source>
<pubDate>Tue, 30 Sep 2026 10:00:00 GMT</pubDate></item>
<item><title>竞赛报名启动 - 学习报</title>
<link>https://news.google.com/rss/articles/CBMi?oc=6</link>
<source url="https://xuexibao.cn">学习报</source></item>
<item><title>无来源条目</title><link>https://example.org/direct</link></item>
</channel></rss>"""


class TestNewsRssParse(unittest.TestCase):
    def test_cdata_title_and_source_url(self):
        items = ss._news_items(GNEWS_XML)
        self.assertEqual(len(items), 3)
        self.assertEqual(items[0][0], "国家奖学金评审通知发布 - 高校之窗")
        self.assertEqual(items[0][1], "https://www.gaoxiao.cn")   # 真域名,非跳转链
        self.assertEqual(items[1][2], "学习报")

    def test_no_source_falls_back_to_link(self):
        items = ss._news_items(GNEWS_XML)
        self.assertEqual(items[2][1], "https://example.org/direct")

    def test_entity_bomb_rejected(self):
        evil = '<?xml version="1.0"?><!DOCTYPE rss [<!ENTITY a "x">]><rss><item></item></rss>'
        self.assertEqual(ss._news_items(evil), [])


class TestGnewsChannel(unittest.TestCase):
    def test_bilingual_locale_and_source_pool(self):
        calls = []

        def fake(url):
            calls.append(url)
            return GNEWS_XML

        with mock.patch.object(ss, "_http_text", fake):
            hits = ss.search_gnews(["奖学金 通知", "awesome education"])
        self.assertEqual(len(hits), 6)                   # 2 查询 × 3 条
        self.assertIn("hl=zh-CN", calls[0])
        self.assertIn("hl=en-US", calls[1])
        self.assertTrue(all(h["channel"] == "gnews" for h in hits))
        self.assertNotIn("news.google.com", {h["url"] for h in hits})

    def test_channel_failure_silent(self):
        with mock.patch.object(ss, "_http_text", lambda u: None):
            self.assertEqual(ss.search_gnews(["x"]), [])


class TestBingNewsChannel(unittest.TestCase):
    def test_rss_format_channel(self):
        calls: list[str] = []
        with mock.patch.object(ss, "_http_text",
                               _fake_http({"https://www.bing.com/news/search?q=":
                                           GNEWS_XML}, calls)):
            hits = ss.search_bing_news(["奖学金"])
        self.assertTrue(calls[0].endswith("&format=rss"))
        self.assertEqual(len(hits), 3)


class TestGithubChannel(ScoutTestBase):
    def test_ctx_line_mining_only(self):
        readme = ("# awesome-edu\n"
                  "![build](https://img.shields.io/badge/pass-green)\n"
                  "- [招生雷达](https://edu-feeds.org/) — 奖学金汇总\n"
                  "- plain line no context https://noise.example.com/x\n"
                  "- Fellowship deadline list: https://fellow.io/list\n")
        with mock.patch.object(ss, "_http_text", _fake_http({
                "https://api.github.com/search/repositories": json.dumps({"items": [
                    {"full_name": "u/awesome-edu", "description": "awesome list",
                     "default_branch": "main"}]}),
                "https://raw.githubusercontent.com/u/awesome-edu/main/README.md": readme,
        })):
            hits = ss.search_github(["awesome edu"])
        urls = {h["url"] for h in hits if h["channel"] == "github_readme"}
        self.assertIn("https://edu-feeds.org/", urls)            # 语境行挖出
        self.assertIn("https://fellow.io/list", urls)
        self.assertNotIn("https://noise.example.com/x", urls)    # 无语境行不挖
        self.assertNotIn("https://img.shields.io/badge/pass-green", urls)

    def test_opml_mining(self):
        opml = ('<?xml version="1.0"?><opml version="2.0"><body>'
                '<outline text="edu" type="rss" xmlUrl="https://a.org/feed.xml"/>'
                '<outline text="x" type="rss" xmlUrl="https://b.org/rss"/></body></opml>')
        with mock.patch.object(ss, "_http_text", _fake_http({
                "https://api.github.com/search/repositories": json.dumps({"items": [
                    {"full_name": "p/awesome-rss-edu", "description": "awesome opml",
                     "default_branch": "main"}]}),
                "https://raw.githubusercontent.com/p/awesome-rss-edu/main/README.md": opml,
        })):
            hits = ss.search_github(["awesome rss"])
        opml_hits = [h for h in hits if h["channel"] == "github_opml"]
        self.assertEqual({h["url"] for h in opml_hits},
                         {"https://a.org/feed.xml", "https://b.org/rss"})

    def test_mining_cap(self):
        items = [{"full_name": f"u/awesome-{i}", "description": "awesome list",
                  "default_branch": "main"} for i in range(6)]
        with mock.patch.object(ss, "_http_text", _fake_http({
                "https://api.github.com/search/repositories": json.dumps({"items": items}),
                "https://raw.githubusercontent.com": "# t\n奖学金 https://e.org/a\n"})):
            hits = ss.search_github(["awesome x"])
        self.assertEqual(len([h for h in hits if h["channel"] == "github_readme"]),
                         ss.README_MINE_CAP)


class TestCtxRegex(unittest.TestCase):
    def test_trailing_pipe_trap_not_present(self):
        """回归锁：正则空交替（结尾 |）会匹配一切行，过滤形同虚设。"""
        self.assertFalse(ss.README_LINE_CTX_RE.search("build passing npm install"))
        self.assertTrue(ss.README_LINE_CTX_RE.search("国家奖学金申请公告"))

    def test_noise_domains(self):
        for d in ("img.shields.io", "codecov.io", "contrib.rocks", "discord.gg",
                  "avatars.githubusercontent.com"):
            self.assertTrue(ss.SCOUT_NOISE_RE.search(d), d)
        for d in ("moe.gov.cn", "yjs.edu.cn", "scholarships.timeshighereducation.com"):
            self.assertFalse(ss.SCOUT_NOISE_RE.search(d), d)


class TestExtractDomains(ScoutTestBase):
    KWS = ["奖学金", "竞赛"]

    def test_aggregate_scoring_and_sorting(self):
        hits = [
            {"url": "https://edu-a.org/1", "title": "奖学金评审通知", "snippet": ""},
            {"url": "https://www.edu-a.org/2", "title": "竞赛报名开始", "snippet": ""},
            {"url": "https://edu-a.org/3", "title": "今日天气", "snippet": ""},
            {"url": "https://edu-b.org/1", "title": "无关内容", "snippet": ""},
        ]
        cands = ss.extract_domains(hits, set(), self.KWS, skip_domains=set())
        self.assertEqual(len(cands), 2)
        self.assertEqual(cands[0]["domain"], "edu-a.org")        # kw=2 > 0 排前
        self.assertEqual(cands[0]["kw_hits"], 2)
        self.assertEqual(cands[0]["n_hits"], 3)                  # 子域归并
        self.assertEqual(cands[1]["kw_hits"], 0)

    def test_noise_and_blacklist_and_existing(self):
        hits = [{"url": "https://img.shields.io/x", "title": "奖学金", "snippet": ""},
                {"url": "https://google.com/y", "title": "奖学金", "snippet": ""},
                {"url": "https://known.org/z", "title": "奖学金", "snippet": ""}]
        # 空存量集合：噪声域与默认黑名单剔除，普通域正常入池
        cands = ss.extract_domains(hits, set(), self.KWS)
        self.assertEqual([c["domain"] for c in cands], ["known.org"])
        # 存量注册域剔除
        self.assertEqual(ss.extract_domains(
            hits, {"known.org"}, self.KWS), [])

    def test_explicit_skip_is_additive_blacklist_always_on(self):
        # 2026-10-06 域级 kill-list 统一（日报质量轮 P1-1）：skip_domains 从
        # 「显式传入即整表替换（可绕过黑名单）」改为**叠加**语义——黑名单注册域
        # 匹配永远生效，id=1500（chatgpt.yxflow.xyz 子域绕过）类事故在提取层
        # 不再有旁路。调用方自定义 skip 只会更严不会更松。
        cands = ss.extract_domains(
            [{"url": "https://google.com/x", "title": "奖学金", "snippet": ""}],
            set(), self.KWS, skip_domains=set())
        self.assertEqual([c["domain"] for c in cands], [])

    def test_explicit_skip_still_filters_custom_domains(self):
        cands = ss.extract_domains(
            [{"url": "https://custom-noise.example/x", "title": "奖学金", "snippet": ""}],
            set(), self.KWS, skip_domains={"custom-noise.example"})
        self.assertEqual([c["domain"] for c in cands], [])


FEED_XML = """<?xml version="1.0"?>
<rss version="2.0"><channel><title>Edu Feeds</title>
<item><title>国家奖学金申请即将截止</title><link>https://feed.org/1</link>
<pubDate>Tue, 30 Sep 2026 10:00:00 +0000</pubDate><description>本月截止</description></item>
<item><title>数学竞赛报名通道开启</title><link>https://feed.org/2</link>
<pubDate>Mon, 29 Sep 2026 10:00:00 +0000</pubDate><description>报名</description></item>
<item><title>今日食堂菜单</title><link>https://feed.org/3</link>
<pubDate>Mon, 28 Sep 2026 10:00:00 +0000</pubDate><description>无关</description></item>
</channel></rss>"""


class TestProbeDomain(unittest.TestCase):
    def test_feed_found_scores_relevance_and_freshness(self):
        with mock.patch.object(ss.discovery, "probe_feed",
                               lambda d: ("RSS", f"https://{d}/rss")), \
             mock.patch.object(ss, "_http_text", _fake_http(
                 {"https://scouted.org/rss": FEED_XML})):
            p = ss._probe_domain("scouted.org", ["奖学金", "竞赛"])
        self.assertEqual(p["feed_url"], "https://scouted.org/rss")
        self.assertAlmostEqual(p["relevance"], 0.667, places=3)
        self.assertIsNotNone(p["freshness_days"])
        self.assertIn("国家奖学金申请即将截止", p["sample"][0])

    def test_no_feed_is_structured_error(self):
        # ADR 0018 后 no_feed 分支会抓首页做目录页探测——mock _http_text 保零网络
        with mock.patch.object(ss.discovery, "probe_feed", lambda d: (None, None)), \
             mock.patch.object(ss, "_http_text", lambda u: None):
            p = ss._probe_domain("x.org", ["奖学金"])
        self.assertEqual(p["error"], "no_feed")
        self.assertIsNone(p["relevance"])
        self.assertNotIn("directory_page", p)


class TestUpsertCandidate(ScoutTestBase):
    def _hit(self, url="https://new.org/x"):
        return {"url": url, "title": "奖学金 聚合站", "snippet": "竞赛汇总",
                "channel": "gnews", "query": "q"}

    def test_first_insert_then_idempotent_increment(self):
        self.assertTrue(ss.upsert_candidate(self.conn, "new.org", self._hit(),
                                            ["奖学金"], kw_hits=2))
        self.assertFalse(ss.upsert_candidate(self.conn, "new.org", self._hit(),
                                             ["奖学金"], kw_hits=1))
        row = self.conn.execute(
            "SELECT discover_count, signal_hits, origin FROM t_source_candidate"
            " WHERE domain='new.org'").fetchone()
        self.assertEqual(row["discover_count"], 2)
        self.assertEqual(row["signal_hits"], 3)                  # 2+1 聚合命中累加
        self.assertEqual(len(json.loads(row["origin"])), 2)      # 证据链两条

    def test_zero_hits_ok(self):
        ss.upsert_candidate(self.conn, "other.org",
                            {"url": "https://other.org", "title": "无关",
                             "snippet": "", "channel": "bing", "query": "q"},
                            ["奖学金"], kw_hits=0)
        row = self.conn.execute("SELECT signal_hits FROM t_source_candidate"
                                " WHERE domain='other.org'").fetchone()
        self.assertEqual(row["signal_hits"], 0)


class TestSaveProbe(ScoutTestBase):
    def test_writes_relevance_name_and_evidence(self):
        ss.upsert_candidate(self.conn, "feed.org",
                            {"url": "https://feed.org", "title": "", "snippet": "",
                             "channel": "bing", "query": "q"}, ["奖学金"])
        ss.save_probe(self.conn, "feed.org",
                      {"domain": "feed.org", "feed_url": "https://feed.org/rss",
                       "source_type": "RSS", "relevance": 0.6, "freshness_days": 1,
                       "sample": ["国家奖学金申请开放"], "error": None})
        row = self.conn.execute(
            "SELECT relevance_score, name, origin FROM t_source_candidate"
            " WHERE domain='feed.org'").fetchone()
        self.assertEqual(row["relevance_score"], 0.6)
        self.assertIn("国家奖学金", row["name"])
        self.assertEqual(json.loads(row["origin"])[-1]["probe"]["feed_url"],
                         "https://feed.org/rss")

    def test_failed_probe_keeps_null_relevance_but_records_error(self):
        ss.upsert_candidate(self.conn, "dead.org",
                            {"url": "https://dead.org", "title": "t", "snippet": "",
                             "channel": "bing", "query": "q"}, ["奖学金"])
        ss.save_probe(self.conn, "dead.org",
                      {"domain": "dead.org", "feed_url": None, "error": "no_feed"})
        row = self.conn.execute(
            "SELECT relevance_score, origin FROM t_source_candidate"
            " WHERE domain='dead.org'").fetchone()
        self.assertIsNone(row["relevance_score"])
        self.assertEqual(json.loads(row["origin"])[-1]["probe"]["error"], "no_feed")


class TestRunScoutEndToEnd(ScoutTestBase):
    def _mock_channels(self):
        real = "https://real-src.org/a"
        chans = {
            "gnews": lambda qs: [{"title": "奖学金评审通知", "url": real,
                                  "snippet": "教育部门", "channel": "gnews",
                                  "query": q} for q in qs],
            "bing_news": lambda qs: [],
            "bing": lambda qs: [],
            "github": lambda qs: [],
        }
        return chans

    def test_full_pipeline_mock_channels(self):
        chans = self._mock_channels()
        probe_calls = []

        def fake_probe(domain, keywords):
            probe_calls.append(domain)
            return {"domain": domain, "feed_url": f"https://{domain}/rss",
                    "source_type": "RSS", "relevance": 0.5, "freshness_days": 2,
                    "sample": ["奖学金 通知"], "error": None}

        with mock.patch.object(ss, "_probe_domain", fake_probe):
            rep = ss.run_scout("教育", ["奖学金"], conn=self.conn,
                               channels=chans, probe_limit=3)
        self.assertEqual(rep["raw_hits"], len(rep["queries"]["gnews"]))
        self.assertIn("real-src.org", {d["domain"] for d in rep["new_domains"]})
        self.assertGreaterEqual(rep["registered"], 1)
        self.assertTrue(probe_calls)
        self.assertEqual(rep["feeds_found"], len(probe_calls))
        row = self.conn.execute(
            "SELECT relevance_score, signal_hits, origin FROM t_source_candidate"
            " WHERE domain='real-src.org'").fetchone()
        self.assertEqual(row["relevance_score"], 0.5)
        self.assertGreater(row["signal_hits"], 0)               # 聚合命中落库
        self.assertIn("probe", json.loads(row["origin"])[-1])

    def test_probe_order_uses_candidate_evidence_not_db(self):
        """干跑回归锁：DB 无数据时 probe 仍按领域命中降序（首轮实测教训）。"""
        chans = {
            "gnews": lambda qs: [
                {"title": "无关 A", "url": "https://aaa.org/x", "snippet": "",
                 "channel": "gnews", "query": "q"},
                {"title": "无关 B", "url": "https://bbb.org/x", "snippet": "",
                 "channel": "gnews", "query": "q"},
                {"title": "奖学金公告", "url": "https://ccc.org/x", "snippet": "",
                 "channel": "gnews", "query": "q"},
                {"title": "奖学金名单", "url": "https://ccc.org/y", "snippet": "",
                 "channel": "gnews", "query": "q"},
            ],
            "bing_news": lambda qs: [], "bing": lambda qs: [], "github": lambda qs: [],
        }
        order = []
        with mock.patch.object(ss, "_probe_domain",
                               lambda d, k: order.append(d) or
                               {"domain": d, "error": "no_feed"}):
            ss.run_scout("教育", ["奖学金"], conn=self.conn,
                         channels=chans, probe_limit=2, write=False)
        self.assertEqual(order[:1], ["ccc.org"])                 # 命中域名第一个 probe

    def test_dry_run_writes_nothing(self):
        chans = self._mock_channels()
        with mock.patch.object(ss, "_probe_domain",
                               lambda d, k: {"domain": d, "error": "no_feed"}):
            rep = ss.run_scout("教育", ["奖学金"], conn=self.conn,
                               channels=chans, write=False)
        self.assertGreater(len(rep["new_domains"]), 0)
        n = self.conn.execute("SELECT COUNT(*) c FROM t_source_candidate").fetchone()["c"]
        self.assertEqual(n, 0)

    def test_channel_exception_is_isolated(self):
        def boom(qs):
            raise RuntimeError("channel down")
        chans = {"gnews": boom, "bing_news": lambda qs: [],
                 "bing": lambda qs: [], "github": lambda qs: []}
        rep = ss.run_scout("教育", ["奖学金"], conn=self.conn,
                           channels=chans, do_probe=False)
        self.assertIn("gnews", rep["channel_errors"])
        self.assertEqual(rep["raw_hits"], 0)

    def test_probe_failure_does_not_crash(self):
        chans = self._mock_channels()
        with mock.patch.object(ss, "_probe_domain",
                               lambda d, k: {"domain": d, "error": "feed_timeout"}):
            rep = ss.run_scout("教育", ["奖学金"], conn=self.conn,
                               channels=chans, probe_limit=5)
        self.assertEqual(rep["feeds_found"], 0)
        self.assertTrue(rep["probed"])
        row = self.conn.execute(
            "SELECT relevance_score FROM t_source_candidate"
            " WHERE domain='real-src.org'").fetchone()
        self.assertIsNone(row["relevance_score"])


class TestRenderReport(unittest.TestCase):
    def test_contains_sections_and_next_step(self):
        rep = {"topic": "教育", "keywords": ["奖学金"], "queries": {"gnews": ["q"]},
               "channel_errors": {"bing": "Timeout"}, "raw_hits": 5,
               "new_domains": [{"domain": "a.org", "kw_hits": 2, "n_hits": 3}],
               "registered": 1,
               "probed": [{"domain": "a.org", "feed_url": "https://a.org/rss",
                           "source_type": "RSS", "relevance": 0.7,
                           "freshness_days": 1, "sample": ["奖学金开放申请"]}],
               "feeds_found": 1, "write": True}
        text = ss.render_report(rep)
        self.assertIn("信源侦察报告", text)
        self.assertIn("a.org", text)
        self.assertIn("领域命中", text)
        self.assertIn("0.7", text)
        self.assertIn("add-source", text)
        self.assertIn("不自动转正", text)


if __name__ == "__main__":
    unittest.main()
