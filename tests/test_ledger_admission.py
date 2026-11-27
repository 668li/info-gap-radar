"""
tests/test_ledger_admission.py — 主榜准入倒置回归测试（2026-09-28 判决）

判决：核验+可执行路径从加分项变成上榜准入——
  ① 主榜准入 = 真 howto（非裸域名/纯链接行、非「ai_search」字样、非图片残渣/模板句）
     + 深链（URL 含路径非站点根）；不满足 → 折叠附录区（保留可见但降级）。
  ② 主榜 ≤20（LEDGER_MAIN_CAP），附录收纳其余合规条目；B 层同闸。
  ③ 榜头四指标（可执行率/核验率/重复率/错站率）每次生成计算+渲染。
  ④ 四指标越阈（可执行率/核验率低于阈值、重复率/错站率高于阈值）输出 WARN。

零依赖：仅标准库 unittest；DB 用临时库，绝不碰 radar_live.db。
"""
import os
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))
# tests/ 也要在 path 上：_llm_guard 是同目录辅助模块，
# 只有 `discover -s tests` 才会自动把它加进来，显式跑 tests.X 时不会
sys.path.insert(0, str(ROOT / "tests"))

from db import init_db, get_connection, PROFILE_DEFAULT  # noqa: E402
import _llm_guard  # noqa: E402
import db  # noqa: E402
import digest  # noqa: E402
import act_inbox  # noqa: E402


def _t(**kw) -> dict:
    """榜单准入/指标判定用最小话题 dict（渲染字段齐备）。"""
    t = {"id": 1, "legacy_id": None, "title": "云平台免费领 Token 算力", "title_zh": None,
         "_tier": "A", "_mark": "⏳", "_is_new": False, "_admitted": False,
         "est_value_cny": None, "welfare_expiry": None,
         "welfare_howto": None, "platform_command": None,
         "ai_vendor_welfare_type": "免费额度", "welfare_status": None,
         "origin_domain": None, "reference_url": None,
         "last_verified_at": None, "created_at": "2026-09-28T00:00:00.000000Z"}
    t.update(kw)
    return t


class TestHowtoIsReal(unittest.TestCase):
    """主榜准入条件①「真 howto」：裸域名/ai_search/残渣/模板句被拒（验收 A）。"""

    def test_bare_domain_rejected(self):
        for howto in ("领取链接: pan.quark.cn",
                      "领取链接: platform.experientiallabs.ai",
                      "x.com",
                      "领取链接: https://chat.qwen.ai"):  # 纯链接行＝又一枚 URL，不回答怎么领
            self.assertFalse(digest._howto_is_real({"welfare_howto": howto}),
                             f"裸域名/纯链接行应拒: {howto!r}")

    def test_multi_url_label_line_rejected(self):
        # #1224/#1227/#1056/#1072 旁路（2026-09-28 终审修复）：多枚 URL 行含空格
        # 漏过原单 URL 全行匹配，「领取链接」标签自带 4 汉字又喂饱 ≥2 汉字兜底——
        # 剥标签后整行是纯 URL 集合（一枚或空白分隔多枚）即拒
        for howto in ("领取链接: https://telegram.org/ "
                      "https://telegram.org/dl?tme=0e664fce294931b28e_5146650137590978982 "
                      "https://t.me/s/ai_newz/4733",                      # #1224/#1227/#1056 形态
                      "领取链接: https://linux.do/t/topic/2884608/10 "
                      "https://linux.do/t/topic/2884608/1 "
                      "https://linux.do/t/topic/2884608#main-container",  # #1072 形态
                      "领取链接: a.example.cn b.example.cn c.example.cn",  # 裸域名一串同理
                      "领取链接:"):   # 纯标签行：兜底计数剥标签后 0 汉字
            self.assertFalse(digest._howto_is_real({"welfare_howto": howto}),
                             f"多链接/纯标签行应拒: {howto!r}")

    def test_label_plus_instruction_kept(self):
        # 防误杀：标签行混真实指令（URL 之外另有实质文字）照常放行
        for howto in ("领取链接: https://a.example.cn/act 提取码: x8f2",
                      "链接: https://pan.example.cn/s/abc 需注册后领取"):
            self.assertTrue(digest._howto_is_real({"welfare_howto": howto}),
                            f"标签+真指令应过: {howto!r}")

    def test_ai_search_token_rejected(self):
        self.assertFalse(digest._howto_is_real({"welfare_howto": "去 ai_search 搜索领取"}))

    def test_image_residue_rejected(self):
        for howto in ("fbc638f3-3ace-4911-bbd2-f9067f8895f4503×203 6.32 KB "
                      "ae869fb2-cbb0-4003-8feb-828f-00e6a1c2",
                      "Snipaste_2026-09-08_15-15-551920×1026 173 KB",
                      "image1080×2302 196 KB image1080×2292 374 KB"):
            self.assertFalse(digest._howto_is_real({"welfare_howto": howto}),
                             f"图片残渣应拒: {howto!r}")

    def test_forum_template_rejected(self):
        # linux.do 公益推广声明块：首行全是样板、无领取指令
        self.assertFalse(digest._howto_is_real(
            {"welfare_howto": "本帖使用社区公益推广，符合推广要求。 我申明并遵循社区要求的"
                              "以下内容： 总结 **我的项目是免费使用的，无收费（变相收费、赞助）"
                              "部分： 是 我的帖子已经打上 公益推广"}))

    def test_empty_howto_rejected(self):
        # 无 howto → 领取列落 origin_domain 裸域名兜底（今日榜 72% 病灶）
        self.assertFalse(digest._howto_is_real(
            {"welfare_howto": None, "platform_command": None}))

    def test_real_instruction_kept(self):
        for howto in ("控制台→免费升配→支付0元",
                      "apple.com.cn/cn-edu 教育商店：在读高校学生/教师购 Mac iPad 享教育优惠",
                      # 残渣混真实指令：剥残渣后仍有实质内容，不得误杀
                      "活动持续时间：2026/7/20 至2026/9/30 打开App，找到活动中心 image1080×2302 196 KB"):
            self.assertTrue(digest._howto_is_real({"welfare_howto": howto}),
                            f"真指令应过: {howto!r}")

    def test_platform_command_fallback_kept(self):
        self.assertTrue(digest._howto_is_real(
            {"welfare_howto": None, "platform_command": "千问办公→注册→积分到账"}))


class TestDeepLink(unittest.TestCase):
    """主榜准入条件②「深链」：站点根拒绝、路径放行（验收 A）。"""

    def test_site_root_rejected(self):
        for u in ("https://cloud.siliconflow.cn", "https://developers.cloudflare.com/",
                  "http://a.com", "https://x.com/"):
            self.assertFalse(digest._is_deep_link(u), f"站点根应拒: {u}")

    def test_deep_link_kept(self):
        for u in ("https://university.aliyun.com/action/tiaozhanbei",
                  "https://x.com/user/status/2103525609162883302",
                  "https://www.scnet.cn/ui/console/index.html#/llm/models"):
            self.assertTrue(digest._is_deep_link(u), f"深链应过: {u}")

    def test_non_http_rejected(self):
        self.assertFalse(digest._is_deep_link(""))
        self.assertFalse(digest._is_deep_link(None))
        self.assertFalse(digest._is_deep_link("ftp://example.com/x"))


class TestLedgerAdmissionGate(unittest.TestCase):
    """ledger_pool 挂 _admitted：A/B 层同闸（判决①②）——未达准入的条目照常
    进池（保留可见），由 generate_ledger 折叠附录。"""

    def test_pool_sets_admitted_for_both_tiers(self):
        urls = {2: "https://t.me/s/linux_do_channel/518861",
                4: "https://t.me/s/linux_do_channel/518861"}
        a_good = _t(id=1, welfare_howto="打开活动页→点领取",
                    reference_url="https://university.aliyun.com/action/tiaozhanbei")
        a_bare = _t(id=2, welfare_howto="领取链接: pan.quark.cn",
                    reference_url="https://pan.quark.cn")
        b_no_url = _t(id=3, ai_vendor_welfare_type=None,
                      platform_command="官网→注册→领取")     # B 层真 howto 但无 URL
        b_deep = _t(id=4, ai_vendor_welfare_type=None,
                    platform_command="官网→注册→领取")     # B 层经源关联补到深链 URL
        pool, _ = digest.ledger_pool([a_good, a_bare, b_no_url, b_deep], urls, "2026-09-28")
        adm = {t["id"]: t["_admitted"] for t in pool}
        tiers = {t["id"]: t["_tier"] for t in pool}
        self.assertEqual(tiers[1], "A")
        self.assertEqual(tiers[3], "B")
        self.assertTrue(adm[1], "A 层真 howto+深链应准入")
        self.assertFalse(adm[2], "裸域名 howto 应拒")
        self.assertFalse(adm[3], "B 层无深链应拒")
        self.assertTrue(adm[4], "B 层真 howto+深链应准入（B 层同闸）")


class TestLedgerMetrics(unittest.TestCase):
    """榜头四指标计算（验收 C）。"""

    def test_executable_and_verified_rates(self):
        alive = [_t(id=1, _admitted=True, last_verified_at="2026-09-28T00:00:00Z"),
                 _t(id=2, _admitted=False),
                 _t(id=3, _admitted=False)]
        m = digest.ledger_metrics(alive, {})
        self.assertEqual(m["total"], 3)
        self.assertAlmostEqual(m["executable_rate"], 1 / 3)
        self.assertAlmostEqual(m["verified_rate"], 1 / 3)

    def test_duplicate_rate_normalized(self):
        # 归一化（小写、剥标点空白）后同题计重复；只算出现 >1 次的条目
        alive = [_t(id=1, title="Free Token!"),
                 _t(id=2, title="free  token"),
                 _t(id=3, title="别的羊毛条目")]
        m = digest.ledger_metrics(alive, {})
        self.assertAlmostEqual(m["duplicate_rate"], 2 / 3)
        self.assertEqual(m["duplicate_n"], 2)

    def test_wrong_site_rate_denominator_is_comparable(self):
        # howto 提得出域名且出处有主机才可比（无可比对项不误导，不入分母）
        alive = [
            _t(id=1, welfare_howto="去 pan.quark.cn 领取",
               reference_url="https://pan.quark.cn/act/x"),        # 同站
            _t(id=2, welfare_howto="控制台→领取",
               reference_url="https://cloud.cn/act"),              # 无域名 → 不可比
            _t(id=3, welfare_howto="去 other.cn 领取",
               reference_url="https://cloud.cn/act"),              # 错站
        ]
        m = digest.ledger_metrics(alive, {})
        self.assertEqual(m["wrong_site_cmp"], 2)
        self.assertAlmostEqual(m["wrong_site_rate"], 0.5)


class TestMetricWarns(unittest.TestCase):
    """四指标阈值告警（验收 D：阈值依据见 digest._METRIC_WARN 注释）。"""

    @staticmethod
    def _m(rate, dup=0.0, wrong=0.0, total=10):
        return {"total": total, "executable_n": int(rate * total), "executable_rate": rate,
                "verified_n": 0, "verified_rate": 0.0,
                "duplicate_n": 0, "duplicate_rate": dup,
                "wrong_site_n": 0, "wrong_site_cmp": 5, "wrong_site_rate": wrong}

    def test_low_rates_warn(self):
        warns = digest.metric_warns(self._m(0.2))
        joined = "、".join(warns)
        self.assertIn("可执行率", joined)
        self.assertIn("核验率", joined)

    def test_high_duplicate_and_wrong_site_warn(self):
        warns = digest.metric_warns(self._m(1.0, dup=0.5, wrong=0.6))
        joined = "、".join(warns)
        self.assertIn("重复率", joined)
        self.assertIn("错站率", joined)

    def test_healthy_board_no_warn(self):
        m = self._m(0.5)
        m["verified_rate"] = 0.2
        self.assertEqual(digest.metric_warns(m), [])

    def test_empty_board_no_warn(self):
        self.assertEqual(digest.metric_warns(self._m(0.0, total=0)), [])

    def test_metrics_line_contains_warn(self):
        m = self._m(0.2)
        m["verified_rate"] = 0.0
        line = digest._metrics_line(m)
        self.assertIn("榜单质量", line)
        self.assertIn("⚠️ WARN", line)
        self.assertIn("可执行率 20%", line)


class TestLedgerSplitRender(unittest.TestCase):
    """渲染层：主榜/附录两段 + 四指标行（验收 B/C 渲染侧）。"""

    def test_main_and_appendix_sections(self):
        good = _t(id=1, _admitted=True, reference_url="https://a.cn/act/x",
                  welfare_howto="打开活动页→点领取")
        bad = _t(id=2, _admitted=False, reference_url="https://b.cn",
                 welfare_howto="领取链接: b.cn")
        m = digest.ledger_metrics([good, bad], {})
        lines = digest._render_ledger("2026-09-28", [good], [good], [], 0, 0, {}, {},
                                      0, 0, 0, appendix=[bad], metrics=m)
        text = "\n".join(lines)
        self.assertIn("## 📜 主榜", text)
        self.assertIn("## 📎 附录", text)
        self.assertIn("🧾 榜单质量", text)
        self.assertIn("可执行率", text)
        # 主榜段不含 #2、附录段含 #2
        main_sec = text.split("## 📎 附录")[0]
        appendix_sec = text.split("## 📎 附录")[1].split("## 💀")[0]
        self.assertIn("#1", main_sec)
        self.assertNotIn("#2", main_sec)
        self.assertIn("#2", appendix_sec)
        self.assertNotIn("#1", appendix_sec)

    def test_main_cap_20_enforced(self):
        admitted = [_t(id=i, _admitted=True, reference_url=f"https://a{i}.cn/act/x",
                       welfare_howto="打开活动页→点领取") for i in range(25)]
        lines = digest._render_ledger("2026-09-28", admitted[:3], admitted, [], 0, 0,
                                      {}, {}, 0, 0, 0, appendix=[], metrics=None)
        self.assertEqual(len(admitted), 25)  # 渲染层只管画，席位数由 generate_ledger 决定
        self.assertIn("≤20", "\n".join(lines))

    def test_without_metrics_param_no_line(self):
        # 兼容旧调用（appendix/metrics 缺省）：无指标行、无附录段
        t = _t(_admitted=True, reference_url="https://a.cn/act/x",
               welfare_howto="打开活动页→点领取")
        lines = digest._render_ledger("2026-09-28", [t], [t], [], 0, 0, {}, {}, 0, 0, 0)
        text = "\n".join(lines)
        self.assertNotIn("榜单质量", text)
        self.assertNotIn("## 📎 附录", text)


class TestLedgerSplitIntegration(unittest.TestCase):
    """generate_ledger 集成：准入分流 + 主榜 ≤20 + 附录收纳 + 四指标渲染+审计。"""

    def setUp(self):
        self.tmpdir = tempfile.mkdtemp(prefix="ledger_adm_test_db_")
        self.path = os.path.join(self.tmpdir, "ledger_test.db")
        init_db(self.path)
        self.conn = get_connection(self.path)
        # 判定前移（ADR 0013）会调真 DeepSeek API——测试必须密闭：摘掉 key，
        # _judge_newcomers 见 no_key 即降级跳过
        self._saved_llm_keys = _llm_guard.pop_all_provider_keys()
        # generate_ledger 内部 get_connection() 无参 → patch 默认参数指向 temp 库
        # （否则会连到真实 radar_live.db，tests/test_digest_rules.py 同款防护）
        self._orig_defaults = db.get_connection.__defaults__
        db.get_connection.__defaults__ = (self.path,)
        self._orig_report_dir = digest.REPORT_DIR
        digest.REPORT_DIR = Path(tempfile.mkdtemp(prefix="ledger_adm_test_"))
        # act_inbox.write_inbox 会随 generate_ledger 调用——不重定向会把测试行
        # 写进真收件箱 data/inbox/（2026-09-29 洁癖收尾：套件每跑一次污染一次真文件）
        self._orig_inbox_dir = act_inbox.INBOX_DIR
        act_inbox.INBOX_DIR = Path(tempfile.mkdtemp(prefix="inbox_adm_test_"))

    def tearDown(self):
        db.get_connection.__defaults__ = self._orig_defaults
        self.conn.close()
        digest.REPORT_DIR = self._orig_report_dir
        act_inbox.INBOX_DIR = self._orig_inbox_dir
        _llm_guard.restore_provider_keys(self._saved_llm_keys)
        if os.path.exists(self.path):
            os.remove(self.path)
        if os.path.exists(self.tmpdir):
            os.rmdir(self.tmpdir)

    def _insert(self, title, howto, ref):
        # welfare_status='可领'：2026-10-03 正文收紧（_is_claimable）后，正文只收
        # 实抓确认可领（✅）或判定器 admit=1 的条目。本组夹具测的是「主榜准入
        # 分流」这一层，先把领取路径确认到位（=实抓可领），否则全部条目会因
        # 无判定而落附录，测的就不再是准入闸了。
        self.conn.execute(
            "INSERT INTO t_topic (profile_id, title, summary, circle_code, status,"
            " info_gap_degree, discovery_channel, applicable_profiles,"
            " ai_vendor_welfare_type, reference_url, welfare_howto, welfare_status)"
            " VALUES (?, ?, '云厂商活动页说明：登录控制台领取算力券', 'default', 'ACTIVE', 4,"
            " 'user_reported', '[\"default\"]', '免费额度', ?, ?, '可领')",
            (PROFILE_DEFAULT, title, ref, howto))
        return self.conn.execute("SELECT last_insert_rowid()").fetchone()[0]

    def _generate(self):
        out = digest.generate_ledger(date_str="2026-09-28", rescore=False)
        text = Path(out).read_text(encoding="utf-8")
        main_sec = text.split("## 📎 附录")[0]
        appendix_sec = (text.split("## 📎 附录")[1].split("## 💀")[0]
                        if "## 📎 附录" in text else "")
        return text, main_sec, appendix_sec

    def test_non_admitted_folded_to_appendix(self):
        good = self._insert("云平台A免费领 3000 万 Token 算力",
                            "打开活动页→点领取", "https://a.example.cn/act/1")
        bare = self._insert("云平台B免费领 3000 万 Token 算力",
                            "领取链接: pan.quark.cn", "https://b.example.cn/act/2")
        ai_s = self._insert("云平台C免费领 3000 万 Token 算力",
                            "去 ai_search 搜索领取", "https://c.example.cn/act/3")
        residue = self._insert("云平台D免费领 3000 万 Token 算力",
                               "Snipaste_2026-09-08_15-15-551920×1026 173 KB",
                               "https://d.example.cn/act/4")
        root = self._insert("云平台E免费领 3000 万 Token 算力",
                            "打开活动页→点领取", "https://e.example.cn")
        self.conn.commit()
        text, main_sec, appendix_sec = self._generate()
        self.assertIn(f"#{good}", main_sec)
        for tid in (bare, ai_s, residue, root):
            self.assertIn(f"#{tid}", appendix_sec, f"未达准入应折叠附录: #{tid}")
            self.assertNotIn(f"#{tid}", main_sec)
        self.assertNotIn(f"#{good}", appendix_sec)
        # 四指标行渲染（验收 C）
        self.assertIn("🧾 榜单质量", text)
        for name in ("可执行率", "核验率", "重复率", "错站率"):
            self.assertIn(name, text)

    def test_main_cap_20_and_appendix_rest(self):
        ids = [self._insert(f"云平台{i:02d}免费领 3000 万 Token 算力",
                            "打开活动页→点领取", f"https://a{i:02d}.example.cn/act/{i}")
               for i in range(25)]
        self.conn.commit()
        text, main_sec, appendix_sec = self._generate()
        main_rows = sum(1 for ln in main_sec.splitlines() if ln.startswith("| ✅") or ln.startswith("| ⏳"))
        appendix_rows = sum(1 for ln in appendix_sec.splitlines()
                            if ln.startswith("| ✅") or ln.startswith("| ⏳"))
        self.assertEqual(main_rows, digest.LEDGER_MAIN_CAP)   # 主榜 ≤20（验收 B）
        self.assertEqual(appendix_rows, 5)                    # 其余合规条目进附录
        self.assertIn("🧾 榜单质量", text)
        # 审计留痕带主榜/附录/四指标
        row = self.conn.execute(
            "SELECT detail FROM t_audit_log WHERE action='digest_ledger'"
            " ORDER BY id DESC LIMIT 1").fetchone()
        import json
        detail = json.loads(row[0])
        self.assertEqual(detail["main"], digest.LEDGER_MAIN_CAP)
        self.assertEqual(detail["appendix"], 5)
        self.assertIn("executable_rate", detail["metrics"])

    def test_single_topic_board_not_empty(self):
        # 冒烟下限：1 条合规条目也要出榜（主榜或附录至少可见一处），不报错不空文件
        self._insert("云平台X免费领 3000 万 Token 算力",
                     "打开活动页→点领取", "https://x.example.cn/act/1")
        self.conn.commit()
        text, main_sec, appendix_sec = self._generate()
        self.assertTrue(text.strip())
        self.assertIn("## 💀 已失效/已领完", text)
        self.assertTrue(f"#1" in main_sec or f"#1" in appendix_sec)


class JudgeElementRender(unittest.TestCase):
    """ADR 0010 四要素反哺渲染（2026-09-30 落地）：判定器干净字段优先于富化脏文本。

    锁四件事：① 领取列用 judge.how 覆盖脏 welfare_howto；② 价值列 est 缺失时
    展示 judge.amount；③ 截止列 welfare_expiry 缺失时用 judge.deadline；
    ④ 错站率指标与渲染同源（_display_howto），judge how 无第三方域名时退出分母。"""

    def _t(self, **kw) -> dict:
        t = {"id": 1, "title": "云平台送 token 额度", "title_zh": None,
             "_tier": "A", "_mark": "✅", "_is_new": False, "_admitted": True,
             "welfare_howto": "时空云平台 (STOmics Cloud) 是以时空为特色的多组学大数据分析平台，提供灵活且易于使用",
             "reference_url": "https://scnet.example.cn/ui/console"}
        t.update(kw)
        return t

    def _render(self, t) -> str:
        return "\n".join(digest._render_ledger("2026-09-30", [t], [t], [], 0, 0, {}, {}))

    def test_row_prefers_judge_how(self):
        t = self._t(_judge={"admit": 1, "how": "注册→实名→模型广场领取", "amount": None,
                            "deadline": None, "what": "6000万Tokens"})
        text = self._render(t)
        self.assertIn("注册→实名→模型广场领取", text)
        self.assertNotIn("多组学大数据分析平台", text)

    def test_no_judge_falls_back_to_howto(self):
        t = self._t()
        self.assertIn("多组学大数据分析平台", self._render(t))

    def test_amount_fills_value_cell(self):
        t = self._t(est_value_cny=None,
                    _judge={"admit": 1, "how": None, "amount": "6000万Tokens",
                            "deadline": None, "what": None})
        self.assertIn("6000万Tokens", self._render(t))

    def test_deadline_fills_expiry(self):
        t = self._t(welfare_expiry=None,
                    _judge={"admit": 1, "how": None, "amount": None,
                            "deadline": "2026-10-31", "what": None})
        self.assertIn("2026-10-31", self._render(t))

    def test_metrics_use_display_howto(self):
        """错站率量的就是展示的：judge how 干净（无第三方域名）→ 退出错站分母。"""
        t = self._t(_judge={"admit": 1, "how": "打开App活动中心→点领取", "amount": None,
                            "deadline": None, "what": None})
        m = digest.ledger_metrics([t], {})
        self.assertEqual(m["wrong_site_cmp"], 0)


class TodayStreamCollect(unittest.TestCase):
    """2026-09-30 用户拍板：未入选条目不失踪——「今日新出现」全量流。

    锁四件事：① 各拦截点（闸门/判定器/低价值/非AI）都带拒因进流；
    ② 英文未译进流；③ 过闸但无福利字段的弱信号进流（不再静默丢弃）；
    ④ 池内条目不进流。"""

    def _topic(self, **kw) -> dict:
        t = {"id": 1, "title": "普通标题", "created_at": "2026-09-30T02:00:00.000000Z"}
        t.update(kw)
        return t

    def test_rejections_collected_with_labels(self):
        topics = [
            self._topic(id=1, title="智友社 Manus Pro 独享成品号 质保首登"),
            self._topic(id=2, title="Free Udemy Course for ChatGPT"),
            self._topic(id=3, title="pure english no chinese"),
            self._topic(id=4, title="AI 平台送 token 额度", est_value_cny=0.5),
            self._topic(id=5, title="AI 平台送 token 额度", est_value_cny=300.0,
                        _judge={"admit": 0, "reason": "观点讨论"}),
            self._topic(id=6, title="AI 平台送 token 额度", est_value_cny=300.0,
                        _judge={"admit": 1, "reason": "ok"}),
        ]
        pool, stats = digest.ledger_pool(topics, {}, "2026-09-30")
        labels = {s["id"]: s["label"] for s in stats["stream"]}
        self.assertIn("闸门拒", labels[1])
        self.assertIn("闸门拒", labels[2])   # 课程口径剔除
        self.assertEqual(labels[3], "未译（海外内容中文交付铁律）")
        self.assertIn("低价值", labels[4])
        self.assertIn("判定器拒：观点讨论", labels[5])
        self.assertNotIn(6, labels)          # 池内条目不进流
        self.assertIn(6, [t["id"] for t in pool])

    def test_weak_signal_streamed(self):
        """过闸但无福利字段、B 层词也不命中 → 弱信号流（旧实现静默丢弃）。"""
        pool, stats = digest.ledger_pool(
            [self._topic(id=9, title="今天天气不错大家怎么看")], {}, "2026-09-30")
        self.assertEqual(pool, [])
        self.assertEqual(len(stats["stream"]), 1)
        self.assertIn("弱信号", stats["stream"][0]["label"])

    def test_stream_rendered_in_ledger(self):
        lines = digest._render_ledger(
            "2026-09-30", [], [], [], 0, 0, {}, {},
            stream=[{"id": 9, "title": "某讨论帖", "label": "判定器拒：观点讨论"}])
        text = "\n".join(lines)
        self.assertIn("今日新出现", text)
        self.assertIn("判定器拒：观点讨论", text)
        self.assertIn("#9", text)


if __name__ == "__main__":
    unittest.main()
