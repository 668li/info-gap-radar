"""
tests/test_quality_gates.py — 2026-09-09 对抗式审查判决落地回归测试

审查报告判定本轮系统性病灶（噪声率 73%、行动率 0）：
  P0-1 水帖过滤器    ：情绪/闲聊/民生/招聘帖禁入四席（小学老师/杭州公寓/内推样本）
  P0-2 同事件合并    ：Meta Muse ×2 式重复推送禁绝（四席全去重 + 表头明示）
  P0-3 未译禁入      ：Import AI 472 式英文条目只准沉归档
  P0-4 真福利前置    ：硅基流动式（真金白银+当下能领）压过纯高客观分条目
  P1-1 价值估算护栏  ："付费收入100块"≠¥100福利（负语境一票否决）
  P2-1 行动闭环      ：digest --did N 记真实行动（act 最强正信号，落 t_interaction）

零依赖：仅标准库 unittest；DB 用临时库，绝不碰 radar_live.db。
"""
import os
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))

from db import init_db, get_connection, PROFILE_DEFAULT  # noqa: E402
import db  # noqa: E402
import digest  # noqa: E402
import value_est  # noqa: E402
import interaction  # noqa: E402


def _mk(i: int, title: str, **kw) -> dict:
    """构造 t_topic 行 dict（字段口径对齐 digest._VISIBLE_SQL）。"""
    t = {
        "id": i, "legacy_id": f"t{i:03d}", "title": title, "status": "ACTIVE",
        "info_gap_degree": kw.get("info_gap_degree", 3),
        "comprehensive_score": kw.get("comprehensive_score", 4.0),
        "value_score": 2.0, "urgency_score": 2.0, "accessibility_score": 3.0,
        "source_count": 1, "identity_fit": kw.get("identity_fit", 0.6),
        "farm_score": 0.0, "farm_tags": kw.get("farm_tags", ""),
        "personal_score": kw.get("personal_score", 1.0),
        "novelty_score": kw.get("novelty_score", 0.8),
        "applicable_profiles": '["default"]', "ai_vendor_welfare_type": None,
        "platform_command": kw.get("platform_command", None),
        "discovery_channel": "user_reported", "launch_date": None,
        "next_verify_due": None, "circle_code": "default",
        "reference_url": kw.get("reference_url", None), "community_signal": None,
        "usefulness_note": None, "est_value_cny": kw.get("est_value_cny", None),
        "summary": kw.get("summary", ""), "welfare_howto": kw.get("welfare_howto", None),
        "created_at": "2026-09-09T00:00:00.000000Z",
    }
    return t


HIST = {}
TODAY = "2026-09-09"


class TestGateReject(unittest.TestCase):
    """闸① 风险黑名单 + 闸② 水帖过滤（审查样本逐一回归）。"""

    def test_risk_blacklist_crypto(self):
        # 审查样本：陌生视界⑤「买 U 太难了」——风险内容标"高价值"是最恶劣失信
        t = _mk(1, "试着买点U结果太难了", summary="场外出入金踩坑")
        self.assertIsNotNone(digest._gate_reject(t))

    def test_water_post_teacher(self):
        # 审查样本：小学老师凶学生——民生水帖
        t = _mk(2, "上海一小学老师凶学生被家长投诉")
        reason = digest._gate_reject(t)
        self.assertIsNotNone(reason)
        self.assertIn("水帖", reason)

    def test_water_post_job_referral(self):
        # 审查样本：内推 Java/SRE——用户要做独立开发，推全职内推是画像理解反了
        t = _mk(3, "内推 Java SRE 工程师 Base北京")
        self.assertIsNotNone(digest._gate_reject(t))

    def test_water_post_venting(self):
        # 审查样本：该动手②吐槽帖 / ⑧"没有AI过不了试用期"感慨——情绪饲料
        for title in ("失业三月做两款产品零收入，吐槽一下",
                      "没有AI过不了试用期，感慨一下"):
            t = _mk(4, title)
            self.assertIsNotNone(digest._gate_reject(t), title)

    def test_water_post_with_info_density_passes(self):
        # 水帖词命中但带硬信息信号（福利/额度）→ 放行（不误伤真福利）
        t = _mk(5, "学生认证送50元额度，聊聊领取方式")
        self.assertIsNone(digest._gate_reject(t))

    def test_real_welfare_passes(self):
        t = _mk(6, "免费 AI 抠图站，不用注册就能用")
        self.assertIsNone(digest._gate_reject(t))

    def test_question_title_is_water_candidate(self):
        # 真库回归样本：「早睡早起变成小众爱好了？」疑问句闲聊引子
        t = _mk(7, "从什么时候开始，早睡早起变成小众爱好了？")
        self.assertIsNotNone(digest._gate_reject(t))

    def test_career_venting_rejected(self):
        # 真库回归样本：「关于我未来职场上的前程」——独立开发画像的闲聊感慨
        t = _mk(8, "关于我未来职场上的前程")
        self.assertIsNotNone(digest._gate_reject(t))


class TestMainNewsGate(unittest.TestCase):
    """该动手席专属体裁闸：股市快讯/政策文没有领取路径，不配"动手"。"""

    def test_news_wire_rejected_from_main(self):
        # 真库回归样本：财联社电头 + 欧股快讯 + 政策文曾占该动手席 2-6 位
        for title in ("财联社9月9日电，芬兰能源公司Fortum欧股涨7.5%",
                      "汇丰银行将LVMH评级下调至持有，目标价490欧元",
                      "北京：加快发展商业航天产业 突破可重复使用火箭技术"):
            t = _mk(9, title, farm_tags="可循环")
            notes, _ = digest._pick_main([t], HIST, TODAY, exclude_ids=set())
            self.assertEqual(notes, [], f"新闻/政策不应进该动手席: {title}")

    def test_real_welfare_unaffected(self):
        t = _mk(10, "智谱AI新用户2000万Token+GLM-4-Flash永久免费",
                est_value_cny=200.0, farm_tags="可循环")
        notes, _ = digest._pick_main([t], HIST, TODAY, exclude_ids=set())
        self.assertEqual(len(notes), 1)


class TestMainActionGate(unittest.TestCase):
    """该动手席第三闸：无领取路径/真金白银/福利词 → 不配"动手"（2026-09-09 真库回归）。

    事故样本：婚宴新闻/外交部回应×2/金融AI决赛"我悟了"/范趣町抽奖过程/Gradium 产品发布
    曾因客观分 2.63-2.64 齐占该动手席，"怎么做"列全是"打开来源链接核实"兜底。
    """

    def test_social_news_water_rejected(self):
        # 婚宴打包菜 = 纯社会新闻；外交部回应 = 政治新闻饲料
        for title in ("婚宴上新郎埋头忙着给长辈打包菜",
                      "美国指责中国AI公司蒸馏美企 外交部：中国AI发展是高水平科技自立自强的成果"):
            t = _mk(11, title)
            self.assertIsNotNone(digest._gate_reject(t), title)

    def test_venting_and_lottery_rejected(self):
        # "我悟了"感慨 + "暂未公布抽奖过程"空洞帖
        for title in ("现场围观金融AI决赛，大厂挑人的逻辑我悟了",
                      "范趣町暂未公布抽奖过程"):
            t = _mk(12, title)
            self.assertIsNotNone(digest._gate_reject(t), title)

    def test_product_launch_without_welfare_rejected_from_main(self):
        # Gradium Voice Design：真产品但无领取路径/真金白银/福利词 → 该动手留白
        t = _mk(13, "Gradium 发布 Voice Design：写一段描述文字，几秒生成全新合成语音")
        notes, _ = digest._pick_main([t], HIST, TODAY, exclude_ids=set())
        self.assertEqual(notes, [], "无动手信号的产品发布不应进该动手席")

    def test_action_signal_three_paths(self):
        # 二轮审查严格化：动手资格 = ① 领取路径 或 ② 真金白银（≥¥50），二者居其一。
        # 福利词不再构成资格——"免费飞机餐是否取消？"证明词面分不清福利本体和新闻蹭词。
        self.assertTrue(digest._has_action_signal(_mk(1, "某工具", platform_command="打开 x.com 领取")))
        self.assertTrue(digest._has_action_signal(_mk(2, "某工具", est_value_cny=88.0)))
        self.assertFalse(digest._has_action_signal(_mk(3, "限时免费领取某工具")),
                         "仅有福利词、无路径无估值 → 不得入席（正路是 welfare_enrich 富化）")
        self.assertFalse(digest._has_action_signal(_mk(4, "某大厂发布新模型")))

    def test_main_seat_empty_leaves_blank(self):
        # 六条垃圾全被闸 → 该动手席留白而非降格凑数
        junk = [_mk(20 + i, title) for i, title in enumerate(
            ("婚宴上新郎埋头忙着给长辈打包菜", "快讯：布伦特原油站上100美元/桶",
             "新能源写成新熊源 紫金矿业致歉", "北京：推动全栈自主抢占制高点"))]
        notes, _ = digest._pick_main(junk, HIST, TODAY, exclude_ids=set())
        self.assertEqual(notes, [])


class TestExcludeAndSignalFixes(unittest.TestCase):
    """口径剔除闸 + 动手信号纠偏（2026-09-09 第三轮真库回归）。

    事故样本：三角洲游戏帖凭 farm_tags=一次性 进席、特斯拉"推送"命中"送"、
    DeepSeek IPO 命中"注册"（注册制）、vivo 预约凭 farm_tags 进席。
    """

    def test_game_content_excluded(self):
        # 口径（2026-08-21 固化）：游戏/课程一律剔除
        t = _mk(30, "全网首发！三角洲全新NPC佐拉线完结！啥也不干吹口琴的来！这个口琴真的神了！",
                farm_tags="一次性")
        reason = digest._gate_reject(t)
        self.assertIsNotNone(reason)
        self.assertIn("口径剔除", reason)

    def test_course_content_excluded(self):
        t = _mk(31, "某训练营课程开售，限时优惠")
        self.assertIsNotNone(digest._gate_reject(t))

    def test_tuisong_is_not_song(self):
        # "推送"≠"送"：特斯拉 FSD 推送是产品新闻，不是福利
        t = _mk(32, "特斯拉推送 FSD v14.3.9 监督版：手动驾驶时系统可强行介入避险")
        self.assertFalse(digest._has_action_signal(t))
        notes, _ = digest._pick_main([t], HIST, TODAY, exclude_ids=set())
        self.assertEqual(notes, [])

    def test_zhucezhi_is_not_zhuce(self):
        # IPO 新闻命中"注册制"的误报已修（注册 从福利词表移除）
        t = _mk(33, "消息称DeepSeek拟登陆科创板 聘请中信证券筹备IPO")
        notes, _ = digest._pick_main([t], HIST, TODAY, exclude_ids=set())
        self.assertEqual(notes, [])

    def test_farm_tags_alone_insufficient(self):
        # farm_tags=一次性 是弱证据：vivo 预约无福利词 → 不配动手
        t = _mk(34, "vivo X500 系列手机开启预约：Pro Max 机型首发 2nm 天玑 9600 Pro",
                farm_tags="一次性")
        notes, _ = digest._pick_main([t], HIST, TODAY, exclude_ids=set())
        self.assertEqual(notes, [])

    def test_real_free_tier_still_passes(self):
        # 二轮审查后：真福利也必须有领取路径才入席——词面"免费"不够。
        # 无路径的"硅基流动免费"被闸是正确行为（正路是 welfare_enrich 补路径），
        # 富化出路径后即可入席，不被误伤。
        t = _mk(35, "硅基流动数十款开源模型完全免费(Qwen/DeepSeek/GLM等)", farm_tags="可循环")
        notes, _ = digest._pick_main([t], HIST, TODAY, exclude_ids=set())
        self.assertEqual(notes, [], "仅有福利词+farm_tags，无路径无估值 → 闸掉")
        t2 = _mk(36, "硅基流动数十款开源模型完全免费(Qwen/DeepSeek/GLM等)",
                 welfare_howto="1. 打开 siliconflow.cn 2. 注册登录 3. 控制台直接调用")
        notes2, _ = digest._pick_main([t2], HIST, TODAY, exclude_ids=set())
        self.assertEqual(len(notes2), 1, "富化出领取路径的真福利 → 入席")


class TestEmptySeatRender(unittest.TestCase):
    """留白渲染：空席不输出空表 + 不输出误导横幅（2026-09-09 真库回归修复）。"""

    def test_leap_empty_no_misleading_banner(self):
        lines = digest._render([], 0, [], [], 0, [], 0, [], TODAY)
        text = "\n".join(lines)
        self.assertIn("🈳 **今日留白**", text)
        self.assertNotIn("全部强成长信号", text, "留白席不得出现强成长信号横幅")
        self.assertNotIn("| 成长 | 维度 |", text, "留白席不得输出空表头")

    def test_stranger_empty_declared(self):
        lines = digest._render([], 0, [], [], 0, [], 0, [], TODAY)
        text = "\n".join(lines)
        self.assertIn("陌生视界", text)

    def test_novel_empty_declared(self):
        lines = digest._render([], 0, [], [], 0, [], 0, [], TODAY)
        text = "\n".join(lines)
        self.assertIn("今日新奇", text)


class TestUntranslatedGate(unittest.TestCase):
    """闸③ 未译禁入（审查样本：Import AI 472 / PGP 1999 论文 / iTerm2）。"""

    def test_pure_english_excluded_from_all_seats(self):
        topics = [
            _mk(1, "Import AI 472 newsletter"),           # 纯英文
            _mk(2, "Usability of PGP in 1999"),           # 纯英文
            # 中文对照：带领取路径（二轮审查后无路径会被三闸闸掉，干扰本闸测试）
            _mk(3, "免费 AI 抠图站，不用注册", platform_command="打开 example.com 直接上传图片"),
        ]
        for pick in (digest._pick_main, ):
            notes, merged = pick(topics, HIST, TODAY, exclude_ids=set())
            ids = [t["id"] for t, _ in notes]
            self.assertNotIn(1, ids, "纯英文条目不得进该动手席")
            self.assertNotIn(2, ids)
            self.assertIn(3, ids)
        picks, real, merged = digest._pick_leap(topics, HIST, TODAY, exclude_ids=set())
        self.assertTrue(all(t["id"] not in (1, 2) for t, _ in picks))
        picks, real, merged = digest._pick_stranger(topics, HIST, TODAY, exclude_ids=set())
        self.assertTrue(all(t["id"] not in (1, 2) for t, _ in picks))
        picks, real, merged = digest._pick_novel(topics, HIST, TODAY, exclude_ids=set())
        self.assertTrue(all(t["id"] not in (1, 2) for t, _ in picks))

    def test_chinese_in_summary_counts(self):
        # 标题英文但摘要/社区信号有中文 → 算已过翻译
        t = _mk(1, "Some English Title", summary="中文摘要说明")
        self.assertTrue(digest._has_chinese(t))


class TestSameEventDedup(unittest.TestCase):
    """P0-2 同事件合并（审查事故样本：Meta Muse 双源两条）。"""

    def test_meta_muse_pair_detected(self):
        a = "Meta Muse AI 安全虚拟机机制详解"
        b = "Meta 个人 AI 智能体 Muse Secure VM 发布"
        self.assertTrue(digest._same_event(a, b))

    def test_unrelated_titles_not_merged(self):
        self.assertFalse(digest._same_event("韩国出口额创历史新高", "光伏企业被申请破产"))
        self.assertFalse(digest._same_event("免费 AI 抠图站", "x86 分段与分页机制演进史"))

    def test_dedup_picks_keeps_first(self):
        t1 = _mk(1, "Meta Muse 安全虚拟机机制详解")
        t2 = _mk(2, "Meta Muse Secure VM 发布")
        t3 = _mk(3, "无关条目正常话题")
        kept, merged = digest._dedup_picks([(t1, ""), (t2, ""), (t3, "")])
        self.assertEqual([t["id"] for t, _ in kept], [1, 3])
        self.assertEqual(merged, 1)

    def test_all_seats_return_merged_count(self):
        """四席 pick 函数统一返回 merged 计数（表头明示的去重账本）。"""
        topics = [_mk(i, f"正常中文话题{i}") for i in range(1, 4)]
        _, _ = digest._pick_main(topics, HIST, TODAY, exclude_ids=set())
        for fn in (digest._pick_leap, digest._pick_stranger, digest._pick_novel):
            res = fn(topics, HIST, TODAY, exclude_ids=set())
            self.assertEqual(len(res), 3, f"{fn.__name__} 应返回 (picks, real, merged)")
            self.assertIsInstance(res[2], int)


class TestWelfareFirst(unittest.TestCase):
    """P0-4 真福利前置（审查事故：硅基流动送50元被归档，免费出图站占了该动手席）。"""

    def test_real_money_beats_high_score(self):
        welfare = _mk(1, "硅基流动学生认证送50元", comprehensive_score=4.0,
                      est_value_cny=50.0, platform_command="打开 siliconflow.cn → 学生认证 → 领50元")
        tool = _mk(2, "免费 AI 抠图站上线", comprehensive_score=4.5, est_value_cny=None)
        notes, merged = digest._pick_main([welfare, tool], HIST, TODAY, exclude_ids=set())
        self.assertEqual(notes[0][0]["id"], 1, "真金白银福利应压过纯高客观分条目")

    def test_low_value_sinks(self):
        # 二轮审查后：<¥50 且无路径 → 直接闸掉（不再是沉底）；
        # 有路径但估值 <¥50 → 入席资格成立，但 _main_key 沉底。
        low_nopath = _mk(1, "某平台送百万 tokens", comprehensive_score=5.0, est_value_cny=2.0)
        notes, _ = digest._pick_main([low_nopath], HIST, TODAY, exclude_ids=set())
        self.assertEqual(notes, [], "估值≈¥2 且无领取路径 → 直接闸掉")
        low = _mk(3, "某平台送百万 tokens", comprehensive_score=5.0, est_value_cny=2.0,
                  platform_command="打开 example.com 领取")
        mid = _mk(2, "普通中文福利话题", comprehensive_score=2.0, est_value_cny=None,
                  platform_command="打开 example.com 领取")
        notes2, _ = digest._pick_main([low, mid], HIST, TODAY, exclude_ids=set())
        self.assertEqual(notes2[0][0]["id"], 2, "有路径但估算<¥50 的低价值条目应沉底")

    def test_action_steps_priority(self):
        # welfare_howto > platform_command > 动词开头兜底（模板句死刑）
        t = _mk(1, "福利A", welfare_howto="1. 打开页面 2. 点学生认证 3. 领取")
        self.assertIn("学生认证", digest._action_steps(t))
        t = _mk(2, "福利B", platform_command="打开 example.com → 注册领取")
        self.assertEqual(digest._action_steps(t), "打开 example.com → 注册领取")
        t = _mk(3, "福利C", reference_url="https://example.org/post/1")
        steps = digest._action_steps(t)
        self.assertTrue(steps.startswith("打开"), f"兜底必须动词开头: {steps}")
        self.assertIn("未富化", steps, "兜底必须诚实标注未富化")


class TestValueEstGuard(unittest.TestCase):
    """P1-1 价值估算护栏（审查事故：'付费收入100块'被估成 ≈¥100）。"""

    def test_negative_context_rejected(self):
        self.assertIsNone(value_est.estimate_value_cny("失业三月做两款产品付费收入100块都没有"))
        self.assertIsNone(value_est.estimate_value_cny("这个月工资8000元"))

    def test_no_welfare_context_rejected(self):
        # 无福利语境的裸金额（价格/成本）不估——只认福利信号
        self.assertIsNone(value_est.estimate_value_cny("这个产品售价199元"))

    def test_welfare_context_passes(self):
        self.assertEqual(value_est.estimate_value_cny("学生认证送50元"), 50.0)
        self.assertEqual(value_est.estimate_value_cny("注册领 849 元大礼包"), 849.0)
        # token 折算从锚文件推导（锚重校准时本测试不改——锚唯一落点 references/value_anchor.json）
        price, _ = value_est.anchor_info()
        v = value_est.estimate_value_cny("免费领 100万 tokens")
        self.assertIsNotNone(v)
        self.assertAlmostEqual(v, price, delta=max(price * 0.05, 0.01))
        # 用户纠错回归：500万 Token 按锚折算（2026-09-25 锚 0.1 → ¥0.5，曾因无锚点误算 ¥50）
        self.assertAlmostEqual(
            value_est.estimate_value_cny("DeepSeek新用户500万免费Token"),
            price * 5.0, delta=max(price * 5.0 * 0.05, 0.05))


class TestDidActionLoop(unittest.TestCase):
    """P2-1 行动闭环：--did N 落 t_interaction act 事件（说了 vs 做了两本账）。"""

    def setUp(self):
        self.path = tempfile.mktemp(suffix=".db")
        init_db(self.path)
        self.conn = get_connection(self.path)
        self._orig_defaults = db.get_connection.__defaults__
        db.get_connection.__defaults__ = (self.path,)
        # 预置两个话题 + 今日 main picks history
        for i in (1, 2):
            self.conn.execute(
                "INSERT INTO t_topic (profile_id, title, summary, circle_code, status,"
                " discovery_channel, applicable_profiles, created_at)"
                " VALUES (?, ?, '摘要', 'default', 'ACTIVE', 'user_reported', '[\"default\"]',"
                " strftime('%Y-%m-%dT%H:%M:%fZ','now'))",
                (PROFILE_DEFAULT, f"福利话题{i}"),
            )
        self.conn.commit()
        self._orig_history = dict(digest._load_history(self.conn))
        history = {"2026-09-09": {
            "main": {"topic_ids": [1, 2], "legacy_ids": ["t001", "t002"],
                     "titles": ["福利话题1", "福利话题2"]},
        }}
        self.conn.execute(
            "INSERT INTO t_runtime_config (profile_id, config_key, config_value)"
            " VALUES (?, 'digest_history', ?)",
            (PROFILE_DEFAULT, __import__("json").dumps(history, ensure_ascii=False)),
        )
        self.conn.commit()

    def tearDown(self):
        db.get_connection.__defaults__ = self._orig_defaults
        self.conn.close()
        if os.path.exists(self.path):
            os.remove(self.path)

    def test_record_did_writes_act_event(self):
        res = digest.record_did("main", 1, date_str="2026-09-09")
        self.assertEqual(res["n"], 1)
        row = self.conn.execute(
            "SELECT topic_id, event_type FROM t_interaction ORDER BY id DESC LIMIT 1"
        ).fetchone()
        self.assertEqual(row["topic_id"], 1)
        self.assertEqual(row["event_type"], "act")

    def test_record_did_out_of_range(self):
        with self.assertRaises(ValueError):
            digest.record_did("main", 3, date_str="2026-09-09")

    def test_record_did_empty_seat(self):
        with self.assertRaises(ValueError):
            digest.record_did("stranger", 1, date_str="2026-09-09")

    def test_render_contains_did_hint(self):
        t1 = _mk(1, "正常中文话题一")
        lines = digest._render([], 0, [(t1, "note")], [], 0, [], 0, [t1], TODAY)
        text = "\n".join(lines)
        self.assertIn("--did", text, "简报反馈区必须有行动记账入口")


if __name__ == "__main__":
    unittest.main()
