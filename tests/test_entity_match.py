"""实体匹配器（2026-09-25 串写根治）单元测试。

锁定 _match_score 的三道闸：非数字 token 交集 ≥2、数字不算身份 token、
STOP_TOKENS 覆盖分辨率/URL 后缀。以及 prune_rels 用同一把尺子清理存量。
回归背景：#175 曾挂 aicrowd/Simon Willison、#162 曾挂影视帖——全是单通用词/
年份命中写进去的脏关联。
"""

import json
import os
import sqlite3
import sys
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "scripts"))

import entity
import guards
from entity import (MIN_INTER, STOP_TOKENS, _identity_tokens, _match_score,
                    offer_key, prune_rels, tokenize)


class TestTokenize(unittest.TestCase):
    def test_resolution_and_suffix_tokens_stopped(self):
        for tok in ("4k", "1080p", "720p", "hdr", "php", "html", "aspx"):
            self.assertNotIn(tok, tokenize(f"灵境行者 2026 WEB-{tok.upper()} index.{tok}"),
                             f"{tok} 应在 STOP_TOKENS")

    def test_welfare_brand_tokens_kept(self):
        toks = tokenize("美团LongCat 每天500万Token免费")
        self.assertIn("longcat", toks)
        self.assertIn("美团", toks)


class TestMatchScore(unittest.TestCase):
    def test_numeric_only_overlap_rejected(self):
        """年份/序号命中不算证据（'Don't classify' 2026-08-14 曾串进 LongCat 话题）。"""
        topic = tokenize("美团LongCat免费token额度 2026-08-14 发布")
        raw = tokenize("Don't classify. Hallucinate! 2026 Aug 14")
        self.assertIsNone(_match_score(raw, topic))

    def test_single_generic_token_rejected(self):
        """单通用词命中不通过（aicrowd 'group'、Gemini 'flash' 曾串进 LongCat）。"""
        topic = tokenize("美团LongCat Flash-Lite 系列免费额度 group")
        self.assertIsNone(_match_score(tokenize("Gemini Flash"), topic))
        self.assertIsNone(_match_score(tokenize("sony group corporation"), topic))

    def test_two_distinct_tokens_link(self):
        """两个非数字 token 共现 → 正常关联（Zcode token 帖 ↔ LongCat 话题）。"""
        topic = tokenize("美团LongCat 每天免费token额度 自动刷新 国内")
        raw = tokenize("Zcode 国内版本 1亿 token 免费")
        self.assertIsNotNone(_match_score(raw, topic))

    def test_min_inter_is_two(self):
        self.assertEqual(MIN_INTER, 2)


class TestPrune(unittest.TestCase):
    def _db(self):
        conn = sqlite3.connect(":memory:")
        conn.row_factory = sqlite3.Row
        conn.executescript(
            """
            CREATE TABLE t_topic (
                id INTEGER PRIMARY KEY, profile_id TEXT, title TEXT, summary TEXT,
                deleted INTEGER DEFAULT 0, status TEXT DEFAULT 'ACTIVE',
                origin_domain TEXT
            );
            CREATE TABLE t_raw_item (
                id INTEGER PRIMARY KEY, profile_id TEXT, source_id INTEGER,
                title TEXT, raw_content TEXT, processed INTEGER DEFAULT 0
            );
            CREATE TABLE t_source (
                id INTEGER PRIMARY KEY, profile_id TEXT, biz_url TEXT
            );
            CREATE TABLE t_topic_source_rel (
                topic_id INTEGER, raw_item_id INTEGER, source_id INTEGER,
                relation_type TEXT, UNIQUE (topic_id, raw_item_id)
            );
            """
        )
        conn.execute("INSERT INTO t_topic (id, profile_id, title, origin_domain) VALUES (1, 'default', '美团LongCat 每天免费token额度 自动刷新 国内', 'junk.example')")
        conn.execute("INSERT INTO t_source (id, profile_id, biz_url) VALUES (7, 'default', 'https://linux.do')")
        # 合法证据：两个非数字 token 共现
        conn.execute("INSERT INTO t_raw_item (id, profile_id, source_id, title) VALUES (11, 'default', 7, 'Zcode 国内版本 1亿 token 免费')")
        conn.execute("INSERT INTO t_topic_source_rel VALUES (1, 11, 7, 'evidence')")
        # 脏证据：单通用词 + 年份（模拟 #175 挂进来的 Simon Willison 帖）
        conn.execute("INSERT INTO t_raw_item (id, profile_id, source_id, title) VALUES (12, 'default', 7, 'What blog posts influenced your thinking 2026')")
        conn.execute("INSERT INTO t_topic_source_rel VALUES (1, 12, 7, 'evidence')")
        conn.commit()
        return conn

    def test_prune_removes_stale_keeps_valid(self):
        conn = self._db()
        p = prune_rels(conn)
        self.assertEqual(p["checked"], 2)
        self.assertEqual(p["removed"], 1)
        left = {r[0] for r in conn.execute("SELECT raw_item_id FROM t_topic_source_rel")}
        self.assertEqual(left, {11})
        # origin_domain：原 'junk.example' 来自被删证据 → 置空后按剩余证据源重算
        dom = conn.execute("SELECT origin_domain FROM t_topic WHERE id=1").fetchone()[0]
        self.assertEqual(dom, "linux.do")

    def test_prune_idempotent(self):
        conn = self._db()
        prune_rels(conn)
        p2 = prune_rels(conn)
        self.assertEqual(p2["removed"], 0)


class TestReopenUnlinked(unittest.TestCase):
    """ADR 0012 阶段 2.4：解除「一条目只有一轮机会」的一次性陷阱。

    背景：run_link 过去在循环里无条件 `UPDATE processed=1`，而捞取条件是
    `processed=0` —— 每条 raw_item 只有一轮机会，匹配不上任何话题就被永久
    搁浅。实测 2026-09-30 的 23,245 条 raw_item 里 16,426 条（70.7%）
    processed=1 却零 topic 关联，「独占话题率」因此算不出来。

    锁五件事：
      ① 未关联的条目保持 processed=0（不再被无条件终结）
      ② 重试次数记在 extra.link_attempts，达上限置 processed=2 终态
      ③ extra 是共享载体，读改写不得踩掉既有键
      ④ 畸形 extra 降级不崩
      ⑤ reopen_unlinked 只放「零关联」的，有关联的与已放弃的都不动
    """

    def _db(self):
        conn = sqlite3.connect(":memory:")
        conn.row_factory = sqlite3.Row
        conn.executescript(
            """
            CREATE TABLE t_topic (
                id INTEGER PRIMARY KEY, profile_id TEXT, title TEXT, summary TEXT,
                deleted INTEGER DEFAULT 0, status TEXT DEFAULT 'ACTIVE',
                origin_domain TEXT
            );
            CREATE TABLE t_raw_item (
                id INTEGER PRIMARY KEY, profile_id TEXT, source_id INTEGER,
                title TEXT, raw_content TEXT, processed INTEGER DEFAULT 0,
                extra TEXT
            );
            CREATE TABLE t_source (
                id INTEGER PRIMARY KEY, profile_id TEXT, biz_url TEXT
            );
            CREATE TABLE t_topic_source_rel (
                topic_id INTEGER, raw_item_id INTEGER, source_id INTEGER,
                relation_type TEXT, UNIQUE (topic_id, raw_item_id)
            );
            """
        )
        conn.execute("INSERT INTO t_source (id, profile_id, biz_url) VALUES (1, 'default', 'x')")
        return conn

    def test_unlinked_stays_processed_zero_and_counts_attempts(self):
        """未关联 → processed 保持 0，且 link_attempts 累加。"""
        conn = self._db()
        conn.execute(
            "INSERT INTO t_raw_item (id, profile_id, source_id, title, processed)"
            " VALUES (1, 'default', 1, '孤儿条目', 0)")
        conn.commit()
        stats = {"retried": 0, "abandoned": 0}
        entity._bump_attempt(conn, 1, stats)
        row = conn.execute("SELECT processed, extra FROM t_raw_item WHERE id=1").fetchone()
        self.assertEqual(row["processed"], 0, "未关联条目被提前终结了")
        self.assertEqual(json.loads(row["extra"])["link_attempts"], 1)
        self.assertEqual(stats["retried"], 1)
        self.assertEqual(stats["abandoned"], 0)

    def test_attempt_cap_sets_terminal_state(self):
        """达 LINK_ATTEMPT_CAP → processed=2 终态，不再进重试池。"""
        conn = self._db()
        conn.execute(
            "INSERT INTO t_raw_item (id, profile_id, source_id, title, processed)"
            " VALUES (2, 'default', 1, '顽固孤儿', 0)")
        conn.commit()
        stats = {"retried": 0, "abandoned": 0}
        for _ in range(entity.LINK_ATTEMPT_CAP):
            entity._bump_attempt(conn, 2, stats)
        row = conn.execute("SELECT processed FROM t_raw_item WHERE id=2").fetchone()
        self.assertEqual(row["processed"], entity.PROCESSED_ABANDONED)
        self.assertEqual(stats["abandoned"], 1)

    def test_bump_attempt_preserves_existing_extra_keys(self):
        """extra 是共享 JSON（fetcher 的 page_watch 标记也在这），读改写不踩键。"""
        conn = self._db()
        conn.execute(
            "INSERT INTO t_raw_item (id, profile_id, source_id, title, processed, extra)"
            " VALUES (3, 'default', 1, '带标记', 0, ?)",
            (json.dumps({"page_watch": True, "watch_name": "盯梢源"}, ensure_ascii=False),))
        conn.commit()
        stats = {"retried": 0, "abandoned": 0}
        entity._bump_attempt(conn, 3, stats)
        cfg = json.loads(conn.execute("SELECT extra FROM t_raw_item WHERE id=3").fetchone()["extra"])
        self.assertTrue(cfg["page_watch"])
        self.assertEqual(cfg["watch_name"], "盯梢源")
        self.assertEqual(cfg["link_attempts"], 1)

    def test_corrupt_extra_does_not_crash(self):
        """extra 是畸形 JSON 时降级为空 dict，不抛。"""
        conn = self._db()
        conn.execute(
            "INSERT INTO t_raw_item (id, profile_id, source_id, title, processed, extra)"
            " VALUES (4, 'default', 1, '脏 extra', 0, 'not-json{')")
        conn.commit()
        stats = {"retried": 0, "abandoned": 0}
        entity._bump_attempt(conn, 4, stats)
        cfg = json.loads(conn.execute("SELECT extra FROM t_raw_item WHERE id=4").fetchone()["extra"])
        self.assertEqual(cfg["link_attempts"], 1)

    def test_reopen_unlinked_only_touches_orphan_rows(self):
        """存量回填：只放零关联的，有关联的与已放弃的都不动。"""
        conn = self._db()
        # 5 有关联（不该动）｜6 零关联（该放回）｜7 已放弃（不该动）
        conn.execute(
            "INSERT INTO t_raw_item (id, profile_id, source_id, title, processed)"
            " VALUES (5, 'default', 1, '有归属', 1)")
        conn.execute(
            "INSERT INTO t_raw_item (id, profile_id, source_id, title, processed)"
            " VALUES (6, 'default', 1, '搁浅者', 1)")
        conn.execute(
            "INSERT INTO t_raw_item (id, profile_id, source_id, title, processed)"
            " VALUES (7, 'default', 1, '已放弃', 2)")
        conn.execute("INSERT INTO t_topic (id, profile_id, title) VALUES (1, 'default', '已有话题')")
        conn.execute(
            "INSERT INTO t_topic_source_rel (topic_id, raw_item_id, source_id, relation_type)"
            " VALUES (1, 5, 1, 'evidence')")
        conn.commit()

        n = entity.reopen_unlinked(conn)
        self.assertEqual(n, 1)
        got = {r["id"]: r["processed"] for r in
               conn.execute("SELECT id, processed FROM t_raw_item")}
        self.assertEqual(got[5], 1, "有 topic 关联的条目被误放回")
        self.assertEqual(got[6], 0, "零关联的搁浅条目应放回")
        self.assertEqual(got[7], 2, "已放弃条目不该被重开")

    def test_reopen_unlinked_respects_limit(self):
        """limit 生效，支持分批小步验证。"""
        conn = self._db()
        for i in range(10, 20):
            conn.execute(
                "INSERT INTO t_raw_item (id, profile_id, source_id, title, processed)"
                " VALUES (?, 'default', 1, ?, 1)", (i, f"搁浅{i}"))
        conn.commit()
        self.assertEqual(entity.reopen_unlinked(conn, limit=4), 4)
        self.assertEqual(entity.reopen_unlinked(conn, limit=4), 4)
        self.assertEqual(entity.reopen_unlinked(conn, limit=4), 2)
        self.assertEqual(entity.reopen_unlinked(conn, limit=4), 0)


class TestOfferKey(unittest.TestCase):
    """ADR 0013 优惠身份键：机制词不作身份、厂商族归一、金额键仲裁。

    回归背景：2026-09-30「ChatGPT Pro 200 补偿的 62500 Credits 到账了」
    靠 credits/补偿/到账 串进「Claude Code 格局」「DeepSeek 赠金」等无关话题，
    本周最大羊毛（OpenAI 补偿 62,500 credits）在话题层蒸发。
    """

    def test_amount_extraction(self):
        k = offer_key("ChatGPT Pro 200 补偿的 62,500 Credits 到账了")
        self.assertIsNotNone(k)
        # 'Pro 200' 无货币标记不算金额；62,500 千分位归一
        self.assertEqual(k[1], frozenset({62500.0}))
        self.assertEqual(k[0], frozenset({"openai"}))

    def test_comma_and_units(self):
        self.assertEqual(offer_key("魔搭 x AMD：最高1000小时以上免费 GPU 算力")[1],
                         frozenset({1000.0}))
        self.assertEqual(offer_key("送 3亿 GLM tokens")[1],
                         frozenset({3e8}))
        self.assertEqual(offer_key("Google AI Pro学生免费用12个月（约值$240）")[1],
                         frozenset({12.0, 240.0}))

    def test_dates_and_model_numbers_not_amounts(self):
        # 日期（12月31日）与型号（Pro 200 / GLM-5.3）不产生金额
        self.assertIsNone(offer_key("活动 12月31日前兑换，Pro 200 用户可参加"))
        self.assertIsNone(offer_key("GLM-5.3-Flash 发布"))

    def test_same_offer_strong_match(self):
        a = offer_key("Anthropic限时赠金：Claude Pro领$100、Max领$250云端编程积分")
        b = offer_key("Claude Code 老用户白送 $100/$250 云端额度")
        raw, top = tokenize("Claude Code 老用户白送 $100/$250 云端额度"), tokenize("Anthropic限时赠金 Claude Pro $100 Max $250")
        self.assertEqual(_match_score(raw, top, b, a), 0.95)

    def test_same_vendor_different_amount_vetoed(self):
        a = offer_key("DeepSeek 官方开放平台新用户注册赠送余额（约$5）")
        b = offer_key("OpenAI 送的 62500 credits")
        raw = tokenize("OpenAI 送的 62500 credits")
        top = tokenize("DeepSeek 官方开放平台新用户注册赠送余额")
        self.assertIsNone(_match_score(raw, top, b, a))

    def test_mechanic_words_no_longer_identity(self):
        # 只有机制词（credits/到账/积分）共现 = 不是证据
        raw = tokenize("gpt 20x 赠送的62,500积分已到账")
        top = tokenize("DeepSeek 官方开放平台新用户注册赠送余额")
        self.assertIsNone(_match_score(raw, top,
                                       offer_key("gpt 20x 赠送的62,500积分已到账"),
                                       offer_key("DeepSeek 官方开放平台新用户注册赠送余额")))

    def test_identity_tokens_strong_digits_kept(self):
        toks = _identity_tokens(tokenize("补偿的 62,500 Credits 到账了 2026"))
        self.assertIn("62500", toks)
        self.assertNotIn("2026", toks)   # 年份不作身份
        self.assertNotIn("credits", toks)
        self.assertNotIn("补偿", toks)


class TestClusterOfferKey(unittest.TestCase):
    def test_amount_join_and_veto(self):
        from entity import _cluster
        items = [
            {"raw_id": 1, "title": "a", "toks": tokenize("ChatGPT Pro 200 补偿的 62500 Credits 到账了"),
             "id_toks": _identity_tokens(tokenize("ChatGPT Pro 200 补偿的 62500 Credits 到账了")),
             "offer_key": offer_key("ChatGPT Pro 200 补偿的 62500 Credits 到账了")},
            {"raw_id": 2, "title": "b", "toks": tokenize("【新手提问】OpenAI 送的 62500 credits 到底是啥概念"),
             "id_toks": _identity_tokens(tokenize("OpenAI 送的 62500 credits")),
             "offer_key": offer_key("OpenAI 送的 62500 credits")},
            {"raw_id": 3, "title": "c", "toks": tokenize("DeepSeek 新用户送 $5 余额"),
             "id_toks": _identity_tokens(tokenize("DeepSeek 新用户送 $5 余额")),
             "offer_key": offer_key("DeepSeek 新用户送 $5 余额")},
        ]
        clusters = _cluster(items)
        joined = sorted(c for c in clusters if len(c) == 2)
        self.assertEqual(len(clusters), 2, f"应聚成 62,500 双条簇 + DeepSeek 单条：{clusters}")
        self.assertEqual({i["raw_id"] for i in clusters[0]}, {1, 2})


class TestTokenizeURLStrip(unittest.TestCase):
    """ADR 0014 / T000 取证：URL 尾巴 token（nodeseek/post 等）曾让 10/23 个
    污染成员过闸——链接是出处不是身份，tokenize 整体剥离。"""

    def test_url_tail_tokens_gone(self):
        toks = tokenize("Pansatr UK送中 https://www.nodeseek.com/post-948503-1")
        self.assertNotIn("nodeseek", toks)
        self.assertNotIn("post", toks)
        self.assertIn("送中", toks)

    def test_body_urls_stripped_too(self):
        toks = tokenize("好东西 www.example.com/promo?x=1 冲")
        self.assertNotIn("example", toks)
        self.assertNotIn("promo", toks)

    def test_plain_text_unaffected(self):
        self.assertEqual(tokenize("ChatGPT Pro 200 补偿的 62500 Credits"),
                         tokenize("chatgpt pro 200 补偿的 62500 credits"))


class TestVendorNotStrong(unittest.TestCase):
    """ADR 0014 / T000 取证：厂商单词（gpt/chatgpt/openai 归一同族）配讨论
    套话曾凑够 MIN_INTER——厂商词只走金额仲裁，不参与 strong 计数。"""

    def test_vendor_plus_generic_blocked(self):
        raw = tokenize("Anyone else seeing this issue on the ChatGPT mobile app")
        topic = tokenize("OpenAI added 62,500 credits to my account without context")
        self.assertIsNone(_match_score(raw, topic, None, None))

    def test_stopwords_expanded_t000(self):
        for w in ("anyone", "else", "got", "added", "found"):
            self.assertIn(w, entity._EN_STOPWORDS, f"{w} 应在虚词表（T000 实证）")

    def test_nonvendor_two_words_still_pass(self):
        raw = tokenize("Zcode 国内版本 1亿 token 免费")
        topic = tokenize("美团LongCat 每天免费token额度 自动刷新 国内")
        self.assertIsNotNone(_match_score(raw, topic, None, None))


class TestClusterSnowball(unittest.TestCase):
    """T000 实录进路回归（签名取 #2137 外科修复后的真实形态）：
    污染成员不挂 rel，正主金额键 0.95 强关联不受损。"""

    CLEAN9 = ("ChatGPT Pro 200 补偿的 62500 Credits 到账了；"
              "OpenAI added 62,500 credits to my account without context?；"
              "Anyone else just got 62500 in credits from chatGPT?；"
              "Credited 62,500 credits?；"
              "没续费的Pro 20X账号，也送62500积分，我是Free了快一个礼拜！！！；"
              "gpt 20x 赠送的62,500积分已到账；"
              "GPT 发了 62500 的 credits, 查了一下等于一周的额度而已?；"
              "3张重置➕62500积分额度很富裕")

    def _sig(self):
        return tokenize("ChatGPT Pro 200 补偿的 62500 Credits 到账了 " + self.CLEAN9)

    def test_url_tail_member_blocked(self):
        title = "Pansatr UK送中 https://www.nodeseek.com/post-948503-1"
        self.assertIsNone(_match_score(tokenize(title), self._sig(),
                                       offer_key(title), None))

    def test_vendor_generic_member_blocked(self):
        title = "Anyone else seeing this issue on the ChatGPT mobile app"
        self.assertIsNone(_match_score(tokenize(title), self._sig(),
                                       offer_key(title), None))

    def test_genuine_amount_member_strong(self):
        title = "gpt 20x 赠送的62,500积分已到账"
        rk = offer_key(title)
        tk = offer_key("ChatGPT Pro 200 补偿的 62500 Credits 到账了")
        self.assertEqual(_match_score(tokenize(title), self._sig(), rk, tk), 0.95)


class TestRunLinkClusterDiscipline(unittest.TestCase):
    """run_link 端到端：污染成员（URL 尾巴/厂商套话）不得挂进既有话题。"""

    def _db(self):
        conn = sqlite3.connect(":memory:")
        conn.row_factory = sqlite3.Row
        conn.executescript(
            """
            CREATE TABLE t_topic (
                id INTEGER PRIMARY KEY, profile_id TEXT, title TEXT, summary TEXT,
                deleted INTEGER DEFAULT 0, status TEXT DEFAULT 'ACTIVE',
                origin_domain TEXT, community_signal TEXT, source_count INTEGER DEFAULT 0,
                circle_code TEXT, discovery_channel TEXT, ai_vendor_welfare_type TEXT,
                applicable_profiles TEXT
            );
            CREATE TABLE t_raw_item (
                id INTEGER PRIMARY KEY, profile_id TEXT, source_id INTEGER,
                title TEXT, raw_content TEXT, processed INTEGER DEFAULT 0,
                extra TEXT, community_signal TEXT
            );
            CREATE TABLE t_source (
                id INTEGER PRIMARY KEY, profile_id TEXT, biz_url TEXT,
                extra_config TEXT, category_code TEXT
            );
            CREATE TABLE t_topic_source_rel (
                topic_id INTEGER, raw_item_id INTEGER, source_id INTEGER,
                relation_type TEXT, UNIQUE (topic_id, raw_item_id)
            );
            CREATE TABLE t_audit_log (
                id INTEGER PRIMARY KEY, profile_id TEXT, actor TEXT, action TEXT,
                target_type TEXT, target_id TEXT, detail TEXT, created_at TEXT
                DEFAULT (datetime('now'))
            );
            """
        )
        conn.execute("INSERT INTO t_source (id, profile_id, biz_url) VALUES (7, 'default', 'https://linux.do')")
        sig = TestClusterSnowball.CLEAN9
        conn.execute("INSERT INTO t_topic (id, profile_id, title, summary) VALUES (1, 'default', ?, ?)",
                     ("ChatGPT Pro 200 补偿的 62500 Credits 到账了", sig))
        # 两条污染成员（T000 实录形态）
        conn.execute("INSERT INTO t_raw_item (id, profile_id, source_id, title, processed)"
                     " VALUES (101, 'default', 7, 'Pansatr UK送中 https://www.nodeseek.com/post-948503-1', 0)")
        conn.execute("INSERT INTO t_raw_item (id, profile_id, source_id, title, processed)"
                     " VALUES (102, 'default', 7, 'Anyone else seeing this issue on the ChatGPT mobile app', 0)")
        conn.commit()
        return conn

    def test_polluted_members_not_linked(self):
        conn = self._db()
        entity.run_link(conn)
        # 堵的是「挂进既有 62,500 话题」（雪球本体）；污染条目自建单条话题
        # 或留在重试池都是既有 M7 行为，不在本断言范围
        n = conn.execute("SELECT COUNT(*) FROM t_topic_source_rel"
                         " WHERE topic_id=1 AND raw_item_id IN (101,102)").fetchone()[0]
        self.assertEqual(n, 0, "污染成员不得挂进既有话题")
        p = conn.execute("SELECT processed FROM t_raw_item WHERE id=102").fetchone()[0]
        self.assertEqual(p, 0, "无信号词的套话条目应留在重试池")

    def test_genuine_member_still_linked(self):
        conn = self._db()
        conn.execute("INSERT INTO t_raw_item (id, profile_id, source_id, title, processed)"
                     " VALUES (103, 'default', 7, 'gpt 20x 赠送的62,500积分已到账', 0)")
        conn.commit()
        entity.run_link(conn)
        linked = {r[0] for r in conn.execute("SELECT raw_item_id FROM t_topic_source_rel")}
        self.assertIn(103, linked, "正主（同金额键）正常挂载")


class TestSnowballShare(unittest.TestCase):
    """snowball_share：单成员身份 token 占比 + 超阈写 cluster_snowball_warn。"""

    def _db(self):
        conn = TestRunLinkClusterDiscipline._db(self)
        return conn

    def _add_members(self, conn, titles):
        for i, t in enumerate(titles, start=200):
            conn.execute("INSERT INTO t_raw_item (id, profile_id, source_id, title, processed)"
                         " VALUES (?, 'default', 7, ?, 1)", (i, t))
            conn.execute("INSERT INTO t_topic_source_rel (topic_id, raw_item_id, source_id,"
                         " relation_type) VALUES (1, ?, 7, 'evidence')", (i,))
        conn.commit()

    def test_single_member_no_warn(self):
        """单成员高信号独立成篇是合法形态（HN/L1.5），share 恒 1.0——
        不告警（首跑 79 条误报实证，≥3 成员才计）。"""
        conn = self._db()
        self._add_members(conn, ["唯一成员标题独一无二"])
        share = entity.snowball_share(conn, 1)
        self.assertGreaterEqual(share, guards.SNOWBALL_TOP_MEMBER_SHARE)
        n = conn.execute("SELECT COUNT(*) FROM t_audit_log WHERE action='cluster_snowball_warn'"
                         " AND target_id='1'").fetchone()[0]
        self.assertEqual(n, 0, "单成员簇不告警")

    def test_dominant_among_three_warns(self):
        conn = self._db()
        self._add_members(conn, ["智谱双节注册礼实名注册领三亿GLM-5.3-Flash tokens 控制台自动到账",
                                 "某讨论帖",
                                 "另一帖"])
        share = entity.snowball_share(conn, 1)
        self.assertGreater(share, guards.SNOWBALL_TOP_MEMBER_SHARE)
        n = conn.execute("SELECT COUNT(*) FROM t_audit_log WHERE action='cluster_snowball_warn'"
                         " AND target_id='1'").fetchone()[0]
        self.assertEqual(n, 1, "三成员中一员统治 → 留痕")

    def test_balanced_members_no_warn(self):
        conn = self._db()
        self._add_members(conn, ["美团LongCat 每天免费token额度 自动刷新",
                                 "智谱GLM Coding Plan 七天体验卡领取",
                                 "DeepSeek 开放平台注册赠送余额"])
        share = entity.snowball_share(conn, 1)
        self.assertLess(share, guards.SNOWBALL_TOP_MEMBER_SHARE)
        n = conn.execute("SELECT COUNT(*) FROM t_audit_log WHERE action='cluster_snowball_warn'"
                         " AND target_id='1'").fetchone()[0]
        self.assertEqual(n, 0, "均衡簇不该告警")

    def test_no_members_returns_zero(self):
        conn = self._db()
        self.assertEqual(entity.snowball_share(conn, 999), 0.0)


if __name__ == "__main__":
    unittest.main()
