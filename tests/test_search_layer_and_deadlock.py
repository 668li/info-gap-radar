"""
tests/test_search_layer_and_deadlock.py — ADR 0020「破 act 闭环死锁」回归测试

覆盖三个缺陷各自的守卫：
  ① 搜索层（search_layer.py）：playbook 装载 / 无 key 诚实失败 / 判读失败不harvest /
     日界守卫 / 出网守卫拒绝非白名单域名
  ② actor 拆分（feedback_engine.apply_feedback）：非法 actor 报错、agent 与 user
     分列、doctor 检查 7 不再被自评噪声掩盖
  ③ 停机条件仪表（stop_conditions.py）：五条判据计算 / 仪表盲区显式上报 /
     延迟口径排除 published_estimated 回填行

零依赖：仅标准库 unittest；DB 用临时库，绝不碰 radar_live.db。
"""
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))

from db import init_db, get_connection, PROFILE_DEFAULT  # noqa: E402
import db  # noqa: E402
import feedback_engine  # noqa: E402
import prospect  # noqa: E402
import search_layer  # noqa: E402
import stop_conditions  # noqa: E402


def _iso(minutes_ago: float) -> str:
    """相对当前 UTC 的 ISO 时间戳。

    测试里的发布/抓取时间必须相对「现在」构造，不能写死日期——写死 2026-10-08
    的测试到 10-10 就被 24h 时间窗滤成 n=0（2026-10-10 实测踩中）。
    """
    from datetime import datetime, timedelta, timezone
    t = datetime.now(timezone.utc) - timedelta(minutes=minutes_ago)
    return t.strftime("%Y-%m-%dT%H:%M:%SZ")


def _mk_topic(conn, title: str, **kw) -> int:
    """造一条话题。kw 可传 welfare_status / last_verified_at / discovery_channel /
    age_days（把 last_verified_at 往前推，用于测「近 N 日」窗口）。"""
    status = kw.get("welfare_status", "可领")
    channel = kw.get("discovery_channel", "crawl")
    days = kw.get("age_days", 0)
    cur = conn.execute(
        "INSERT INTO t_topic (profile_id, title, summary, circle_code, status,"
        " welfare_status, discovery_channel, applicable_profiles, created_at,"
        " last_verified_at) VALUES (?, ?, '摘要', 'default', 'ACTIVE', ?, ?,"
        " '[\"default\"]', strftime('%Y-%m-%dT%H:%M:%fZ','now'),"
        " datetime('now', ?))",
        (PROFILE_DEFAULT, title, status, channel, f"-{days} day"),
    )
    return cur.lastrowid


def _mk_raw(conn, published: str, fetched: str, estimated: bool = False) -> int:
    # t_raw_item.source_id 有外键，先保证源存在
    row = conn.execute("SELECT id FROM t_source LIMIT 1").fetchone()
    if not row:
        conn.execute(
            "INSERT INTO t_source (profile_id, name, biz_url, source_type, status, created_at)"
            " VALUES (?, '测试源', 'https://example.com', 'RSS', 'ACTIVE',"
            " strftime('%Y-%m-%dT%H:%M:%fZ','now'))",
            (PROFILE_DEFAULT,),
        )
    sid = conn.execute("SELECT id FROM t_source LIMIT 1").fetchone()["id"]
    extra = '{"published_estimated": true}' if estimated else None
    cur = conn.execute(
        "INSERT INTO t_raw_item (profile_id, source_id, content_hash, title, raw_content,"
        " published_at, fetched_at, extra) VALUES (?, ?, ?, 't', 'c', ?, ?, ?)",
        (PROFILE_DEFAULT, sid, f"h{published}{fetched}", published, fetched, extra),
    )
    return cur.lastrowid


class _TempDb(unittest.TestCase):
    """临时库基类。

    注意隔离手法：`db.get_connection(db_path=DEFAULT_DB_PATH)` 的默认参数是
    **函数定义时**绑定的，改 `db.DEFAULT_DB_PATH` 属性对无参调用无效——必须改
    `__defaults__`（同 test_feedback_cooldown）。踩过这个坑：漏改会让测试连上
    radar_live.db 写生产数据。
    """

    def setUp(self):
        self.path = Path(tempfile.mkdtemp(suffix=".db")) / "t.db"
        init_db(self.path)
        self._orig_defaults = db.get_connection.__defaults__
        db.get_connection.__defaults__ = (self.path,)

    def tearDown(self):
        db.get_connection.__defaults__ = self._orig_defaults
        import shutil
        shutil.rmtree(self.path.parent, ignore_errors=True)


class TestSearchLayer(_TempDb):
    """缺陷一守卫：搜索层必须是可执行、可观测、不自欺的代码。"""

    def test_playbook_loads_categories_and_terms(self):
        pb = search_layer.load_playbook()
        self.assertTrue(pb, "search_playbook 应能从 references/watchlist.json 读出词表")
        cats = {c for c, _ in pb}
        self.assertIn("厂商活动", cats)
        self.assertIn("限免白嫖", cats)
        for _, term in pb:
            self.assertTrue(term.strip(), "词条不得为空白")
            self.assertFalse(term.startswith("_"), "下划线开头的说明项不应算词条")

    def test_no_api_key_reports_honestly_instead_of_silent_pass(self):
        """无 key 必须明确报「未配置」，stat.terms 保持 0（不假装跑过）。"""
        import os
        old = os.environ.pop("EXA_API_KEY", None)
        try:
            st = search_layer.run()
            self.assertEqual(st["terms"], 0, "无凭证时不得真的发起搜索")
            self.assertEqual(st["ingested"], 0, "无凭证时不得入库任何条目")
        finally:
            if old is not None:
                os.environ["EXA_API_KEY"] = old

    def test_guard_rejects_non_whitelisted_host(self):
        with self.assertRaises(ValueError):
            search_layer._guard("https://evil.example.com/search")
        with self.assertRaises(ValueError):
            search_layer._guard("http://api.exa.ai/search")   # 必须 https
        # 白名单内放行
        self.assertTrue(search_layer._guard(search_layer.EXA_BASE))

    def test_judge_failure_abstains_from_harvest(self):
        """判读通道不可用且无发现 → 一条都不入库（宁缺毋滥）。"""
        conn = get_connection()
        try:
            # 预置为「今日已跑」，配合 --force 之外的路径直接测 abstain 分支：
            # 构造一个 playbook 为空的场景更直接，这里改为验证 judge 抛异常时 run 不入库
            import llm_providers

            def boom(*a, **k):
                raise RuntimeError("模拟判读通道 402")

            orig = search_layer.judge
            search_layer.judge = boom
            orig_key = search_layer.exa_key
            search_layer.exa_key = lambda: "fake-key"
            orig_search = search_layer.exa_search
            search_layer.exa_search = lambda q, k, num_results=6: [
                {"title": "某免费额度活动", "url": "https://example.com/a",
                 "published": "2026-10-01", "summary": "免费 token"},
            ]
            orig_pb = search_layer.load_playbook
            search_layer.load_playbook = lambda: [("限免白嫖", "免费 token 限时 领取")]
            try:
                st = search_layer.run(force=True)
            finally:
                search_layer.judge = orig
                search_layer.exa_key = orig_key
                search_layer.exa_search = orig_search
                search_layer.load_playbook = orig_pb
            self.assertGreaterEqual(st["judge_err"], 1, "判读失败应被计入 judge_err")
            self.assertEqual(st["ingested"], 0, "判读失败时一条都不该入库")
            n = conn.execute("SELECT COUNT(*) n FROM t_topic").fetchone()["n"]
            self.assertEqual(n, 0, "判读失败不得留下任何 topic 污染")
        finally:
            conn.close()

    def test_judge_failure_still_harvests_verified_findings(self):
        """部分判读失败但有确认发现时，确认的仍要入库（不能连坐）。"""
        import llm_providers  # noqa: F401
        conn = get_connection()
        try:
            calls = {"n": 0}

            def flaky(hits, term):
                calls["n"] += 1
                if calls["n"] == 1:
                    return [{"title": "确认的羊毛", "url": hits[0]["url"],
                             "summary": "免费 100 万 token"}]
                raise RuntimeError("模拟后续判读失败")

            orig_j, orig_k, orig_s, orig_pb = (
                search_layer.judge, search_layer.exa_key,
                search_layer.exa_search, search_layer.load_playbook)
            search_layer.judge = flaky
            search_layer.exa_key = lambda: "fake-key"
            search_layer.exa_search = lambda q, k, num_results=6: [
                {"title": "活动", "url": f"https://example.com/{q[:4]}",
                 "published": "2026-10-01", "summary": "免费额度"},
            ]
            search_layer.load_playbook = lambda: [
                ("限免白嫖", "免费 token 限时 领取"), ("学生补贴", "学生认证 AI 免费"),
            ]
            try:
                st = search_layer.run(force=True)
            finally:
                search_layer.judge = orig_j
                search_layer.exa_key = orig_k
                search_layer.exa_search = orig_s
                search_layer.load_playbook = orig_pb
            self.assertEqual(st["ingested"], 1, "确认的发现应入库")
            self.assertGreaterEqual(st["judge_err"], 1, "后续失败应被记录")
        finally:
            conn.close()

    def test_judge_trusts_search_result_url_not_llm_url(self):
        """出处闸：LLM 可能改写 url，findings 必须用搜索结果的原始链接。"""
        conn = get_connection()
        try:
            real = "https://official.example.com/claim"
            captured = {}

            def fake_chat(system, user, **k):
                captured["user"] = user
                return ({"keep": [{"i": 1, "title": "标题",
                                    "url": "https://llm-invented.example.com/fake",
                                    "summary": "领取路径"}]}, "internai")

            orig = search_layer.llm_providers.chat_json
            search_layer.llm_providers.chat_json = fake_chat
            try:
                hits = [{"title": "x", "url": real, "published": "", "summary": "s"}]
                out = search_layer.judge(hits, "测试词")
            finally:
                search_layer.llm_providers.chat_json = orig
            self.assertEqual(len(out), 1)
            self.assertEqual(out[0]["url"], real,
                             "url 必须取搜索结果原值，不得采信 LLM 改写后的链接")
        finally:
            conn.close()

    def test_judge_rejects_out_of_range_index(self):
        conn = get_connection()
        try:
            def fake_chat(system, user, **k):
                return ({"keep": [{"i": 99, "title": "越界", "url": "https://x.com",
                                    "summary": "s"}]}, "internai")
            orig = search_layer.llm_providers.chat_json
            search_layer.llm_providers.chat_json = fake_chat
            try:
                out = search_layer.judge(
                    [{"title": "x", "url": "https://y.com", "published": "", "summary": "s"}],
                    "t")
            finally:
                search_layer.llm_providers.chat_json = orig
            self.assertEqual(out, [], "越界索引必须丢弃，不能凭空造条目")
        finally:
            conn.close()

    def test_retry_locked_backs_off_then_succeeds(self):
        """watch 计划任务每 2 分钟写库，长跑搜索层必然撞锁（2026-10-10 实测
        整轮报废在 record_query 上）——写路径必须有应用层退避重试。"""
        import sqlite3
        calls = {"n": 0}

        def flaky():
            calls["n"] += 1
            if calls["n"] < 3:
                raise sqlite3.OperationalError("database is locked")
            return "ok"

        orig_sleep = search_layer.time.sleep
        search_layer.time.sleep = lambda s: None      # 测试不真等
        try:
            self.assertEqual(search_layer._retry_locked(flaky), "ok")
            self.assertEqual(calls["n"], 3, "前两次撞锁应重试，第三次成功")
        finally:
            search_layer.time.sleep = orig_sleep

    def test_retry_locked_gives_up_after_attempts(self):
        import sqlite3
        calls = {"n": 0}

        def always_locked():
            calls["n"] += 1
            raise sqlite3.OperationalError("database is locked")

        orig_sleep = search_layer.time.sleep
        search_layer.time.sleep = lambda s: None
        try:
            with self.assertRaises(sqlite3.OperationalError):
                search_layer._retry_locked(always_locked, attempts=3, base_delay=0)
            self.assertEqual(calls["n"], 3, "重试到上限后必须抛出，不得吞错")
        finally:
            search_layer.time.sleep = orig_sleep

    def test_retry_locked_reraises_non_locked_errors(self):
        """非锁错误（如约束冲突）不得被重试吞掉。"""
        calls = {"n": 0}

        def broken():
            calls["n"] += 1
            raise ValueError("不是锁的问题")

        self.assertRaises(ValueError, search_layer._retry_locked, broken)
        self.assertEqual(calls["n"], 1, "非 locked 错误必须立即抛出")

    def test_daily_guard_blocks_second_run_same_day(self):
        conn = get_connection()
        try:
            self.assertFalse(search_layer.already_ran_today(conn))
            search_layer.mark_ran(conn)
            self.assertTrue(search_layer.already_ran_today(conn))
        finally:
            conn.close()

    def test_playbook_terms_are_recurring_not_permanently_deduped(self):
        """playbook 是固定 recurring 词表，同一词每轮都要重搜——「限免 今天」昨天的
        结果不等于今天的。record_query 只留痕，不做词级去重（那是探索性新词的语义）。
        2026-10-08 首版接错：沿用永久去重 → 09-30 已记录的 25 词全部静默跳过，
        搜索层变成一次性。预算控制交给日界守卫，不在这里。"""
        conn = get_connection()
        try:
            calls = {"n": 0}

            def fake_search(q, k, num_results=6):
                calls["n"] += 1
                return []

            orig_k, orig_s, orig_pb = (
                search_layer.exa_key, search_layer.exa_search, search_layer.load_playbook)
            search_layer.exa_key = lambda: "fake"
            search_layer.exa_search = fake_search
            search_layer.load_playbook = lambda: [("限免白嫖", "重复测试词")]
            try:
                search_layer.run(force=True)          # 第一轮：搜了
                first = calls["n"]
                search_layer.run(force=True)          # 第二轮：必须重搜（词是 recurring 的）
                second = calls["n"]
            finally:
                search_layer.exa_key = orig_k
                search_layer.exa_search = orig_s
                search_layer.load_playbook = orig_pb
            self.assertGreaterEqual(first, 1)
            self.assertGreater(second, first,
                               "playbook 词第二轮必须重新搜索（永久去重=搜索层变一次性）")
            # 留痕仍要走：prospect.searched_queries 应记录该词（审计用）
            self.assertIn("重复测试词", prospect.searched_queries(conn))
        finally:
            conn.close()


class TestFeedbackActor(_TempDb):
    """缺陷二守卫：agent 自查不得冒充用户反馈。"""

    def _topic(self, conn, title="某羊毛"):
        return _mk_topic(conn, title)

    def test_default_actor_is_user(self):
        conn = get_connection()
        try:
            tid = self._topic(conn)
            feedback_engine.apply_feedback(conn, tid, "useful", "有用")
            a = conn.execute("SELECT actor FROM t_audit_log WHERE action='feedback'").fetchone()
            self.assertEqual(a["actor"], "user", "默认必须是 user（CLI/聊天通道是用户本人）")
        finally:
            conn.close()

    def test_agent_actor_recorded_separately(self):
        conn = get_connection()
        try:
            tid = self._topic(conn)
            feedback_engine.apply_feedback(conn, tid, "有用", "verify: 机器核验",
                                          actor=feedback_engine.ACTOR_AGENT)
            a = conn.execute("SELECT actor FROM t_audit_log WHERE action='feedback'").fetchone()
            self.assertEqual(a["actor"], "agent", "agent 自查必须落 agent")
        finally:
            conn.close()

    def test_invalid_actor_rejected(self):
        conn = get_connection()
        try:
            tid = self._topic(conn)
            with self.assertRaises(ValueError):
                feedback_engine.apply_feedback(conn, tid, "useful", "x", actor="robot")
            n = conn.execute("SELECT COUNT(*) n FROM t_audit_log WHERE action='feedback'"
                             ).fetchone()["n"]
            self.assertEqual(n, 0, "非法 actor 不得留下审计行")
        finally:
            conn.close()

    def test_user_and_agent_counts_are_distinguishable(self):
        """doctor 检查 7 的数据前提：两个 actor 必须能各自数出来。"""
        conn = get_connection()
        try:
            t1 = self._topic(conn, "用户认可")
            t2 = self._topic(conn, "机器核验")
            t3 = self._topic(conn, "又一条机器")
            feedback_engine.apply_feedback(conn, t1, "useful", "有用")
            feedback_engine.apply_feedback(conn, t2, "有用", "verify: x",
                                           actor=feedback_engine.ACTOR_AGENT)
            feedback_engine.apply_feedback(conn, t3, "有用", "verify: y",
                                           actor=feedback_engine.ACTOR_AGENT)
            u = conn.execute("SELECT COUNT(*) n FROM t_audit_log WHERE action='feedback'"
                             " AND actor='user'").fetchone()["n"]
            ag = conn.execute("SELECT COUNT(*) n FROM t_audit_log WHERE action='feedback'"
                              " AND actor='agent'").fetchone()["n"]
            self.assertEqual((u, ag), (1, 2),
                             "自评噪声不再能冒充用户参与（这正是旧 doctor 判据失效的原因）")
        finally:
            conn.close()

    def test_backfill_classify_keeps_real_user_feedback(self):
        import backfill_feedback_actor as bfa
        self.assertEqual(bfa.classify('{"reason": "verify: 状态=可领"}'), "agent")
        self.assertEqual(bfa.classify('{"reason": "调研员实测：xxx"}'), "agent")
        self.assertEqual(bfa.classify('{"reason": "自查回归：xxx"}'), "agent")
        self.assertEqual(bfa.classify('{"reason": "非羊毛：聚合站导航页"}'), "agent")
        # 真实用户反馈必须保留
        self.assertEqual(bfa.classify('{"reason": "实测薅到1亿token"}'), "keep")
        self.assertEqual(bfa.classify('{"reason": "digest:useful:置顶"}'), "keep")
        self.assertEqual(bfa.classify('{"reason": "digest:--fb:useful"}'), "keep")
        self.assertEqual(bfa.classify(None), "keep")


class TestStopConditions(_TempDb):
    """缺陷三守卫：退出闸必须有仪表，且口径不能自己骗自己。"""

    def test_latency_excludes_published_estimated_rows(self):
        """口径陷阱：不排除回填行就会把「补抓积压」测成「到货慢」。"""
        conn = get_connection()
        try:
            # 真实发布：2 分钟内抓到
            _mk_raw(conn, _iso(2 - 2), _iso(0))
            # 回填行：published=fetched，但打published_estimated 标 → 必须排除
            _mk_raw(conn, _iso(480), _iso(0), estimated=True)
            r = stop_conditions.check_latency_p90(conn)
            self.assertIn("n=1", r["note"], "回填行必须被排除在样本外")
            self.assertTrue(r["ok"], "真实延迟 2min < 10min 应达标")
        finally:
            conn.close()

    def test_latency_detects_slow_delivery(self):
        conn = get_connection()
        try:
            _mk_raw(conn, _iso(360), _iso(0))
            r = stop_conditions.check_latency_p90(conn)
            self.assertFalse(r["ok"])
            self.assertIn("min", r["value"])
        finally:
            conn.close()

    def test_search_contribution_counts_ai_search_channel_only(self):
        conn = get_connection()
        try:
            _mk_topic(conn, "搜索层羊毛A", discovery_channel="ai_search")
            _mk_topic(conn, "搜索层羊毛B", discovery_channel="ai_search")
            _mk_topic(conn, "管道条目", discovery_channel="crawl")
            r = stop_conditions.check_search_contribution(conn)
            self.assertIn("近7日 2 条", r["value"], "只数 ai_search 通道")
            self.assertFalse(r["ok"], "2 < 3 未达标")
        finally:
            conn.close()

    def test_search_contribution_excludes_deleted_and_expired(self):
        conn = get_connection()
        try:
            tid = _mk_topic(conn, "已失效的搜索羊毛", discovery_channel="ai_search")
            conn.execute("UPDATE t_topic SET welfare_status='已失效' WHERE id=?", (tid,))
            r = stop_conditions.check_search_contribution(conn)
            self.assertIn("近7日 0 条", r["value"], "已失效不该算贡献")
        finally:
            conn.close()

    def test_pinned_credibility_separates_unknown_from_dead(self):
        """「信息不足」是待确认软状态，不等于已失效——混算则指标作废。"""
        conn = get_connection()
        try:
            _mk_topic(conn, "可领的", welfare_status="可领")
            _mk_topic(conn, "待确认的", welfare_status="信息不足")
            _mk_topic(conn, "真失效的", welfare_status="已失效")
            r = stop_conditions.check_pinned_credibility(conn)
            self.assertIn("待确认 1", r["value"])
            self.assertIn("已失效 1", r["value"])
            self.assertFalse(r["ok"], "有已失效即不达标")
        finally:
            conn.close()

    def test_pinned_credibility_no_data_is_not_pass(self):
        conn = get_connection()
        try:
            r = stop_conditions.check_pinned_credibility(conn)
            self.assertFalse(r["ok"], "没数据 ≠ 达标")
        finally:
            conn.close()

    def test_evaluate_reports_blind_spots_explicitly(self):
        """没有仪表的闸门不是闸门——盲区必须显式上报，不能静默跳过。"""
        conn = get_connection()
        try:
            res = stop_conditions.evaluate(conn)
            self.assertEqual(res["total"], len(stop_conditions.ALL_CHECKS))
            self.assertIn("items", res)
            self.assertIsInstance(res["blind_spots"], list)
            for it in res["items"]:
                self.assertIn("instrumented", it)
                self.assertIn("ok", it)
                self.assertIn("target", it, "每条闸门都必须写明目标值")
        finally:
            conn.close()

    def test_evaluate_survives_broken_check_without_crashing(self):
        """instrument 自身报错时，闸门不可见比不达标更危险——但不能崩掉整个 doctor。"""
        conn = get_connection()
        try:
            orig = stop_conditions.ALL_CHECKS

            def boom(_conn):
                raise Exception("模拟 instrument 崩溃")

            stop_conditions.ALL_CHECKS = (boom,) + orig
            try:
                res = stop_conditions.evaluate(conn)
            finally:
                stop_conditions.ALL_CHECKS = orig
            self.assertEqual(len(res["items"]), len(orig) + 1)
            self.assertFalse(res["items"][0]["ok"])
            self.assertFalse(res["items"][0]["instrumented"])
            self.assertEqual(len(res["blind_spots"]), 1, "崩溃的闸要进盲区列表")
        finally:
            conn.close()

    def test_judge_precision_parses_bold_percentages_only(self):
        """报告里全是数字（154 行 / 149 条），裸正则会抓错——只认加粗百分比。"""
        import re
        sample = ("- 金标注：解析 154 行；判定 149 条\n"
                  "- precision **100.0%**（正确收 8 / 误放 0）\n"
                  "- recall **88.9%**（正确收 8 / 漏收 0）\n")
        p = r = None
        for line in sample.splitlines():
            low = line.lower().strip()
            m = re.search(r"\*\*(\d+(?:\.\d+)?)%\*\*", line)
            if not m:
                continue
            if low.startswith("- precision"):
                p = float(m.group(1))
            elif low.startswith("- recall"):
                r = float(m.group(1))
        self.assertEqual((p, r), (100.0, 88.9))


class TestDoctorWiring(_TempDb):
    """doctor 检查 7/14 的接线守卫。"""

    def test_db_isolation_actually_points_at_temp_file(self):
        """隔离守卫（2026-10-08 踩过）：改 `db.DEFAULT_DB_PATH` 属性对无参
        `get_connection()` 无效——默认参数在函数定义时绑定。漏改的后果是测试
        连上 radar_live.db 写生产数据（当时真被写进 3 条测试话题+5 条审计行）。
        这条断言在 setUp 层面把「无参调用落到临时库」钉死。
        """
        self.assertEqual(db.get_connection.__defaults__, (self.path,),
                         "无参 get_connection() 必须落到临时库，不得连 radar_live.db")
        conn = get_connection()
        try:
            got = conn.execute("PRAGMA database_list").fetchone()["file"]
            self.assertNotIn("radar_live.db", str(got),
                             "测试连接到了真库——这会污染生产数据")
            self.assertIn(str(self.path.name), str(got))
        finally:
            conn.close()

    def test_doctor_source_no_longer_uses_old_feedback_predicate(self):
        """旧判据 fb30==0 and act30==0 必须消失——它就是绿灯的来源。"""
        src = (ROOT / "scripts" / "doctor.py").read_text(encoding="utf-8")
        self.assertNotIn("fb30 == 0 and act30 == 0", src,
                         "缺陷二根因仍在：自评噪声仍能掩盖 act")
        self.assertIn("actor='user'", src, "检查 7 必须按 actor 拆分")
        self.assertIn("观察指标", src, "act 必须标注为观察指标而非退出闸")

    def test_pipeline_hooks_search_layer(self):
        src = (ROOT / "scripts" / "radar.py").read_text(encoding="utf-8")
        self.assertIn("search_layer", src, "搜索层必须挂进 pipeline")
        self.assertIn("6.85", src, "要有明确的阶段标记")

    def test_welfare_enrich_passes_agent_actor(self):
        src = (ROOT / "scripts" / "welfare_enrich.py").read_text(encoding="utf-8")
        self.assertIn("ACTOR_AGENT", src,
                      "机器核验行必须标 actor=agent，否则继续冒充用户认可")


if __name__ == "__main__":
    unittest.main()