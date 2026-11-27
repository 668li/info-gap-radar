#!/usr/bin/env python3
"""
guards.py — 护栏插件层（L2 重构 · Karpathy 对抗「if 花园」）

把 purify.py 里散落的"判定/剔除/分类"逻辑抽成**统一接口的护栏（Guard）**，
让提纯主循环从一长串 if 变成 `for g in GUARD_CHAIN: g(ctx, known)`。

设计（Minimalist Constructionism）：
- 所有"这条 raw 该不该出报告 / 属于哪类"的策略集中在此，purify 只负责装配 ItemCtx 与渲染。
- 每个 Guard 是 `Callable[[ItemCtx, known], None]`，原地修改 ctx（设 drop / 填 is_welfare / 填 is_known）。
- 命中 drop 的护栏短路后续，避免无谓计算。
- 新增策略 = 写一个函数并 append 到 GUARD_CHAIN，主循环零改动（可插拔）。

迁移自 purify.py（语义逐字一致）：福利闸门、已知基线命中、游戏/课程硬剔除。
零依赖：仅标准库。
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Callable

# ============ 福利区相关性闸门（用户怒点修复：限免热榜搬运伪装成信息差）============
# 用户画像：AI/编程/开发/自托管/算力云/自动化/效率/副业赚钱/产品/认知 ——
# 福利须"对他成长有用 + 小众稀缺"，不是"只要是免费的"。
WELFARE_SOURCES = ("免费", "福利")
# Discourse 论坛福利分类（Linux.do 福利羊毛 cat=36，含「富可敌国」子版）——这类帖子即福利型信息差
WELFARE_CATS = {36}
WELFARE_DEV_WHITELIST = ("免费服务", "免费API", "免费书", "永久免费LLM", "免费额度服务", "免费好物", "免费替代")
# 相关域（命中其一才算"对他有用的福利"）
WELFARE_RELEVANT = (
    "AI", "人工智能", "LLM", "大模型", "GPT", "Claude", "Gemini", "DeepSeek", "通义", "千问",
    "机器学习", "深度学习", "神经网络", "智能体", "agent", "机器人", "bot", "模型",
    "编程", "代码", "开发", "程序员", "开源", "dev", "API", "sdk", "库", "框架",
    "paas", "saas", "hosting", "托管", "存储", "数据库", "redis", "postgres", "mysql",
    "自托管", "self-hosted", "docker", "服务器", "云", "算力", "gpu", "vps", "主机", "cdn", "linux",
    "自动化", "脚本", "工作流", "效率", "生产力", "爬虫",
    "副业", "赚钱", "变现", "创业", "额度", "免费资源", "资源", "工具",
    "设计", "产品", "前端", "后端", "运维", "安全", "隐私",
)
# ============ 福利类型粗判（2026-09-06 用户怒点根治）============
# 事故：entity.py 曾用单字"送"判福利 → 「沙溢胡可送两儿子去英国读书」（娱乐热搜）、
#       「无需送检500元买到检测报告」（灰色新闻）被标成"免费额度"，评分加权后爬上
#       digest「该动手」席位第 1。用户原话："你是真的傻子吗，为什么给我这个。"
# 根治规则：
#   1) 单字"送"不再是福利信号——必须命中强福利词（免费/额度/白嫖/羊毛/限免/兑换码…）；
#   2) 娱乐/家庭叙事词一票否决（双保险，防"明星免费代言"类漏网）。
WELFARE_STRONG = (
    "免费", "额度", "白嫖", "羊毛", "限免", "限时免", "体验卡", "体验资格", "体验券",
    "优惠码", "优惠券", "折扣", "兑换码", "激活码", "送码", "赠送", "赠品", "新人礼",
    "注册礼", "注册赠", "补贴", "抵扣", "立减", "free", "voucher", "coupon",
    # 「送」必须搭配宾语才算福利信号（2026-09-06 用户怒点根治）
    "注册送", "送会员", "送额度", "送福利", "送时长", "送 token", "送 Token", "免费送", "试用",
    # 英文（2026-09-25 根治：TG 线报英文羊毛在标注层同样漏，与 digest/entity 词表同步）
    "giveaway", "100% off", "limited time", "redeem", "promo code", "free tier",
    # 内测/公测/抢先体验族（2026-09-30 用户：千问模型内测全然不知——
    # 内测申请本身就是信息差羊毛，资格词必须算强福利信号，与 purify 归类词表同步）
    "内测", "公测", "邀测", "灰度", "抢先体验", "提前体验", "测试资格",
    "beta", "closed beta", "public beta", "early access", "waitlist",
    # 2026-09-30 第二轮全族延伸（同日，用户「多延伸」拍板）。纪律：只收领取
    # 对象/动作复合词，纯紧迫词（限量/先到先得）不上本表——防 0906「单字送」
    # 标签膨胀事故重演，紧迫语义归 digest 嗅探层与 ontology 搜索原子。
    # 资格/身份族
    "白名单", "体验官", "内测员", "众测", "尝鲜", "种子用户", "创始用户",
    "共创计划", "体验团",
    # 版本形态族
    "预览版", "抢先版", "开发者预览",
    # 发放/空投族
    "空投", "赠金", "抵扣金", "体验金", "代金", "大礼包", "礼包",
    "白送", "白给", "免单", "薅",
    # （「0元」「开学季」刻意不上本表：「500元」含「0元」子串、季节词无领取对象
    #  ——0906「单字送」同课；两词归 digest 嗅探层与 ontology 限定词）
    # 学生/开发者包族
    "学生包", "教育包", "开发者包",
    # 英文延伸：资格族 + 发放族 + 包族
    "whitelist", "insider program", "insider build", "canary", "dev preview",
    "preview program", "early adopter", "sneak peek", "first look",
    "airdrop", "freebie", "gift code", "redemption code", "referral code",
    "invite code", "free credit", "free credits", "starter pack", "starter kit",
    "starter credits", "welcome credit", "sign-up bonus", "signup bonus",
    "student pack", "student plan", "on the house", "no cost",
)
# 娱乐/家庭/明星叙事一票否决词（真福利标题几乎不可能含这些）
_WELFARE_NARRATIVE_NOISE = (
    "离婚", "结婚", "恋爱", "官宣", "综艺", "电视剧", "选秀", "追星", "出轨", "家暴",
    "婚礼", "花篮", "儿子", "女儿", "生子", "生娃", "明星", "演员", "歌手", "谈恋爱",
)


def _welfare_type_candidate(title: str | None) -> bool:
    """粗判：标题是否值得标 ai_vendor_welfare_type='免费额度'（供评分先验加权）。

    这是"打福利标签"的闸门，比 _welfare_eligible 更靠前——标错了会直接污染评分
    （access=4.0 加权）并把噪声推进 digest 福利席位。
    """
    t = title or ""
    if not t:
        return False
    if any(w in t for w in _WELFARE_NARRATIVE_NOISE):
        return False
    tl = t.lower()
    return any(w in tl for w in WELFARE_STRONG)


#: 福利类型归类词表（welfare_type_for_title 消费）。2026-10-02 批 0 提名：
#: 此前内联在函数体内手工重复维护（与 WELFARE_STRONG 内测族双份）——提名为
#: 模块常量后，wordlists.py 外置加载器可按名回填（specs/002 批 0-2 / ADR 0017）
_BETA_TYPE_WORDS = (
    "内测", "测试资格", "公测", "邀测", "灰度",
    "抢先体验", "提前体验", "体验资格",
    # 2026-09-30 第二轮：资格/身份族同步归内测名额
    "白名单", "体验官", "内测员", "众测", "尝鲜",
    "种子用户", "创始用户", "共创计划", "体验团",
    "预览版", "抢先版", "开发者预览",
    "beta", "early access", "waitlist",
    "whitelist", "insider program", "insider build",
    "canary", "dev preview", "preview program",
    "early adopter",
)
_CONTEST_TYPE_WORDS = ("大赛", "竞赛", "挑战赛", "黑客松", "hackathon", "榜单")


def welfare_type_for_title(title: str | None) -> str | None:
    """标题 → 福利类型（内测名额/赛事/免费额度）；非福利标题返回 None。

    统一三条打标路径（entity 建话题 / manual 手动通道 / purify 补标）的口径：
    _welfare_type_candidate 管准入，本函数管归类。2026-09-30 扩：内测/公测/
    抢先体验/beta 类归「内测名额」——此前 entity 路径把它们错打成「免费额度」
    或整个漏打（真库 #202 千问QwenWork公测 wt=None、#918 TestFlight内测 wt=免费额度）。
    """
    if not _welfare_type_candidate(title):
        return None
    t = (title or "").lower()
    if any(w in t for w in _BETA_TYPE_WORDS):
        return "内测名额"
    if any(w in t for w in _CONTEST_TYPE_WORDS):
        return "赛事"
    return "免费额度"


# 课程/培训类噪声：免费「课」是大众教育，非信息差
# 2026-09-26 第三轮：「认证」收窄为「认证考试/资格认证」——「认证」曾把
# 「实名认证/认证专享」类领取动作误伤（#1491 龙猫送 1000 万 Token、#1425 硅基
# 流动 16 元代金券，deny 模拟段逮到）。考证书语义仍由两窄词守住。
COURSE_NOISE = (
    "课", "课程", "course", "bootcamp", "training", "教程", "培训", "webinar",
    "exam", "mock", "认证考试", "资格认证", "证书", "刷题", "练习", "考试", "讲座", "masterclass",
    "class", "udemy", "coursera", "培训班", "学堂",
)

# AI 信号判定（2026-09-25 用户口径：工具/软件限免只有 AI 相关才收——
# "这些工具和课程，我不满意……一定过滤"）。ASCII 词用词边界防误伤
# （"email"/"maintain" 里的 "ai"），中文词子串即可。
_AI_ASCII = (
    "ai", "gpt", "chatgpt", "claude", "gemini", "llm", "copilot", "deepseek",
    "openai", "anthropic", "midjourney", "comfyui", "kling", "runway", "sora",
    "qwen", "llama", "mistral", "glm", "kimi", "diffusion", "token", "agent",
    "api", "gpu", "prompt",
    # 2026-09-29 ADR 0007 基线错例补：MiniMax H3 会员限免（t880）/ Manus cue.im
    # 限免（r80257）被非AI限免闸误拒——公司/产品名缺席本表（bot 此前只在
    # WELFARE_RELEVANT，救不了 giveaway 判定）。错例数据驱动，非拍脑袋扩表。
    "minimax", "manus", "grok", "bot",
)
_AI_CJK = (
    "大模型", "人工智能", "机器学习", "深度学习", "智能体", "生成式", "算力",
    "通义", "文心", "星火", "豆包", "开源模型", "神经网络", "推理模型",
)
_AI_SIGNAL_RE = re.compile(
    r"\b(?:" + "|".join(re.escape(w) for w in _AI_ASCII) + r")\b|" + "|".join(_AI_CJK),
    re.I,
)


def is_ai_signal(text: str | None) -> bool:
    """标题/摘要是否含 AI 信号（供闸门决定工具限免类条目的去留）。"""
    return bool(_AI_SIGNAL_RE.search(text or ""))
# 消费级/推广类无关域：即使提 AI 也不是对他有用的福利（VPN/机场/消费软件/语言/健身…）
# 2026-09-26 第三轮：补比赛类——「奖池不算收益」（memory 估值锚口径）落地到福利区
# 准入：比赛/竞赛帖不进福利置顶区、不占富化预算（此前富化 top15 被比赛帖占 7 席）。
# 不进 _hard_drop 硬拒：普通区保留（比赛动态本身是 AI 圈信号，只是不算"薅"）。
WELFARE_OFFTOPIC = (
    "vpn", "机场", "翻墙", "科学上网", "中转", "代购", "搬砖", "彩票", "赌博", "色情", "引流", "推广",
    # 2026-09-30 用户实测打脸轮：付费代理/住宅IP 试用帖（#1928）与成品号出售帖（#1926）
    # 曾入主榜置顶——代理黑产与卖号行话补进福利区 off-topic 表（digest 闸同步见 _RISK_RE）
    "住宅ip", "住宅 ip", "高匿名", "高匿", "防关联", "成品号", "质保首登",
    "大赛", "挑战赛", "竞赛", "奖金池",
    "英语", "日语", "西语", "法语", "韩语", "语言课", "烹饪", "厨艺", "菜谱", "美食",
    "健身", "瑜伽", "冥想", "减肥", "摄影", "绘画", "钢琴", "吉他", "音乐",
    "化妆", "美妆", "时尚", "穿搭", "旅游", "育儿", "宠物", "情感", "心理",
    "星座", "占卜", "手工", "编织", "职场", "面试", "简历", "软技能", "沟通",
    "管理", "人力资源", "iphone", "android", "手机", "pdf", "视频转换", "清理",
)


def _is_welfare(source_name: str, title: str, category_id: int | None = None) -> bool:
    """是否福利型信息差：Discourse 福利羊毛分类(cat=36) / 免费资源聚合源 / 标题 Add/New 新服务。"""
    if category_id in WELFARE_CATS:
        return True
    if any(w in source_name for w in WELFARE_SOURCES):
        return True
    return title.startswith(("Add ", "Update ", "New ")) and ("free" in title.lower() or "免费" in title)


def _welfare_eligible(source_name: str, title: str, category_id: int | None = None) -> bool:
    """福利区准入闸门（在 _is_welfare 基础上叠加"对他有用 + 非课程/非消费赠品"）。

    返回 True 才进 🎁 福利置顶区；否则降级为普通条目（落 B 级或噪声下沉）。
    - 天然开发者福利源（GitHub awesome 免费列表）与 Linux.do 羊毛(cat36) 直接放行；
    - 其余（TG 免费频道等）必须命中相关域，且不能是课程/培训、不能是 VPN/消费软件等无关域。
    """
    if not _is_welfare(source_name, title, category_id):
        return False
    if category_id in WELFARE_CATS:
        return True
    if any(w in source_name for w in WELFARE_DEV_WHITELIST):
        return True
    tl = title.lower()
    if any(w in tl for w in COURSE_NOISE):
        return False
    if any(w in title for w in WELFARE_OFFTOPIC):
        return False
    return any(w in title for w in WELFARE_RELEVANT)


# ============ 全局硬剔除（用户明确立场，最高优先级）============
# 2026-08-17 用户拍板："游戏和课程都不要给我了"（含此前"不要把游戏设计"）。
# 对所有信源、所有栏目生效——无论福利/认知/热榜，命中即沉底不出报告。
# 课程类（纯学习/培训）——用户明确"课程不要"：直接沉底。
# 游戏类——娱乐向游戏（游戏设计/手游/小游戏/游戏折扣…）沉底，但游戏板块/游戏股/游戏行业等
#           投资信号保留（对他赚钱目标有用）。实现：娱乐游戏词命中 且 不含投资保留词 才沉底。
# 刻意不含 training(ML训练)/class/tutorial，避免误杀 AI 训练、分类、教程类真实信号。
_COURSE_DROP_TERMS = (
    "课程", "网课", "微课", "听课", "补习", "培训班", "学堂", "公开课",
    "course", "courses", "coursework", "udemy", "coursera",
    "bootcamp", "masterclass",
)
_GAME_ENTERTAIN_TERMS = (
    "游戏设计", "游戏开发", "游戏引擎", "小游戏", "游戏折扣", "游戏攻略",
    "游戏推荐", "游戏教程", "游戏周边", "网游", "单机游戏", "主机游戏",
    "掌机", "游戏本", "做游戏", "玩游戏", "手游", "游戏app", "游戏下载",
    # 2026-09-27 第五轮 TDD（#1761 事故）：Epic 喜加N 免费领取漏闸——
    # 「游戏免费领取」不匹配任何既有复合词；「喜加」是免费游戏线报通用黑话
    "喜加", "游戏免费", "免费游戏",
    "game", "games", "gaming",
)
_GAME_SECTOR_KEEP = (
    "游戏板块", "游戏股", "游戏行业", "游戏产业", "游戏概念", "游戏ETF",
    "游戏公司", "游戏业务", "游戏出海", "手游板块", "手游股", "手游行业",
    "游戏指数", "游戏基金",
)

# ============ 生活/情感/消费噪声（2026-09-10 身份门槛，铁律级）============
# 背景：用户质问"这内容符合我的身份吗"——查库确认 94.6% 话题客观分恒为 2.8、
# 排序被 novelty 单轴接管，导致 linux.do 生活水帖（脱衣舞秀/洗面奶/换手机）挤满席位。
# 判定原则（用户身份：微电子在读 + 认知跃迁/一人公司）：这类内容**没有可迁移的信息增量**——
# 既不是技术理解，也不是产业判断，也不是福利路径。它们不是"认知坐标"，是噪音。
# 因此在两层生效：① score.py 对命中的话题折价（获取成本再高也不等于有价值）；
# ② digest.py 四席硬拒。注意刻意**不含** AI/技术语境的词（如"焦虑"仅在生活叙事中出现时才可能命中，
# 但它本就是情绪信号，对本用户无信息增量）。
LIFE_NOISE_RE = re.compile(
    r"脱衣舞|夜生活|酒吧|蹦迪|恋爱|相亲|前任|分手|婆媳|婆家|婚宴|婚礼|结婚|"
    r"洗面奶|爽肤水|护肤|彩妆|口红|穿搭|减肥|脱发|失眠|助眠|祛痘|"
    r"外卖|奶茶|探店|菜谱|做饭|"
    r"换哪款|推荐换|坚持不住了|手机壳|充电宝|耳机推荐|"
    r"吃鸡|缩毒圈|抽卡|赛季皮肤|上分|开黑|"
    r"教师节|收礼|家长群|班里|同桌|"
    r"感慨|吐槽|迷茫|心情|好恐怖|好可怕|"
    r"脱单|择偶|房贷|搬家|养猫|养狗|"
    r"争议事件|网友戏称",
)


def is_life_noise(text: str | None) -> bool:
    """生活/情感/消费噪声判定（共享给 score 折价与 digest 席位硬拒）。"""
    if not text:
        return False
    return bool(LIFE_NOISE_RE.search(text))


# ============ 电商价格噪声（2026-10-06 真库实测，词表严格限定）============
# 背景：T0 分钟层上线后，近 24 小时入库 684 条里有 180 条（26%）是「亓/拍下/
# 返现/券后」型电商价格垃圾——策展频道转发淘宝联盟/京东返佣链接的特征词。
#
# 为什么值得处理：它们几乎都变不成话题，却**每条消耗 3 轮实体化重试**，
# 而 `entity.MAX_RELINK_PER_RUN = 4000` 的重跑预算正是真羊毛的稀缺资源
# （当前待实体化积压 11,013 条）。26% 的预算被垃圾吃掉是不可接受的。
#
# 为什么不用「直接丢弃」：宪法「信息不失踪」。所以处理方式是**入库即置终态**
# （processed=2 + extra.terminal 留痕），条目仍在库里可审计可回捞，只是不再
# 参与实体化——与 entity.py 既有的 no_tokens 终态同款纪律。
#
# 词表纪律（2026-09-30 用户打回过拍脑袋扩词）：**只收实测命中的 4 个词**，
# 零扩展。全库交叉验证：52 条历史 admit=1 羊毛、当前榜上全部存活条目，
# 命中数均为 **0**（误伤为零）。未拿到真库错例的形态一律不加。
ECOM_NOISE_RE = re.compile(r"亓|拍下|返现|券后")


def is_ecom_noise(text: str | None) -> bool:
    """电商价格噪声判定（真实羊毛里出现即误伤，改本函数前先查真库）。"""
    if not text:
        return False
    return bool(ECOM_NOISE_RE.search(text))


def _hard_drop(title: str | None) -> bool:
    t = (title or "").lower()
    if any(w in t for w in _COURSE_DROP_TERMS):
        return True
    if any(w in t for w in _GAME_ENTERTAIN_TERMS):
        if any(k in t for k in _GAME_SECTOR_KEEP):
            return False
        return True
    return False


# ============ 已知基线命中（纯函数，依赖调用方传入的 known 列表）============
def _known_hits(title: str, known: list[tuple]) -> list[str]:
    """返回标题命中的已知概念列表（去重保序）。"""
    if not title or not known:
        return []
    tl = title.lower()
    hits = []
    for alias, concept in known:
        if alias and alias in tl and concept not in hits:
            hits.append(concept)
    return hits


# ============ 护栏插件框架 ============
@dataclass
class ItemCtx:
    """单条 raw 在提纯管线中的可变上下文。护栏原地修改它。"""
    title: str
    sname: str
    cat_id: int | None
    is_new: bool
    is_welfare: bool = False
    is_known: bool = False
    known_concepts: list = field(default_factory=list)
    forum_low: bool = False        # 由 purify 在 run_guards 之后按 is_welfare/likes/posts 计算
    drop: bool = False
    drop_reason: str = ""


# Guard：输入 (ctx, known)，原地修改 ctx（设 drop / 填分类字段）。返回 None。
Guard = Callable[[ItemCtx, list], None]


def guard_hard_drop(ctx: ItemCtx, known: list) -> None:
    """全局硬剔除：游戏/课程（用户 2026-08-17 立场）。命中即 drop，短路后续护栏。"""
    if _hard_drop(ctx.title):
        ctx.drop = True
        ctx.drop_reason = "hard_drop:game/course"


def guard_welfare(ctx: ItemCtx, known: list) -> None:
    """福利型信息差准入闸门：填 ctx.is_welfare。"""
    ctx.is_welfare = _welfare_eligible(ctx.sname, ctx.title, ctx.cat_id)


def guard_known(ctx: ItemCtx, known: list) -> None:
    """「勇谚已知」基线命中：填 ctx.is_known / ctx.known_concepts。"""
    ctx.known_concepts = _known_hits(ctx.title, known)
    ctx.is_known = bool(ctx.known_concepts)


# 护栏链（插件式）：新增策略只需 append 到这里。命中 drop 的护栏会短路后续。
GUARD_CHAIN: list[Guard] = [guard_hard_drop, guard_welfare, guard_known]


def run_guards(ctx: ItemCtx, known: list) -> None:
    """按 GUARD_CHAIN 顺序跑全部护栏；一旦某护栏 drop 则短路。"""
    for g in GUARD_CHAIN:
        g(ctx, known)
        if ctx.drop:
            break


# ---- 簇雪球常量（ADR 0014；值契约见 specs/001-cluster-snowball-guard/data-model.md）----
#: 簇建话题 summary 吸收成员标题的条数上限（超出丢弃）
SNOWBALL_MEMBER_TITLE_MAX = 8
#: 簇建话题 summary 字符截断上限（既有行为，:500）
SNOWBALL_SUMMARY_MAX = 500
#: 单成员身份 token 占比告警阈值（snowball_share 超此值记 cluster_snowball_warn）
SNOWBALL_TOP_MEMBER_SHARE = 0.60

# ---- howto 噪声形态（ADR 0014 FR-005；错站率 36% 抽样实证）----
#: 新闻导语行：「X月X日消息/电/讯」或「据悉/据报道」开头——错站样本 #232
#: （howto=PANews 报道正文）即此形态。不匹配「3月1日起每日可领」这类活动
#: 起始日（无 消息/电/讯 后缀，防误杀，见 tests/test_guards.py 反例组）。
HOWTO_NEWS_LEAD_RE = re.compile(
    r"^[^，。；]{0,10}\d{1,2}\s*月\s*\d{1,2}\s*日(?:消息|电|讯|网讯)"
    r"|^据(?:悉|报道|了解|外媒|泰媒|韩媒|日媒|官方媒体)"
)
#: 引流广告词——错站样本 #664（howto=快跑AI 低价中转开票广告）。
#: 命中即该句不配作「领取/说明」。
HOWTO_AD_RE = re.compile(r"中转|低价|稳定不封|开票|站群|代充|卡密|独享号")


if __name__ == "__main__":
    # 自检：几个典型输入验证护栏行为。
    known = [("trae", "Trae"), ("cursor", "Cursor")]
    samples = [
        ("Trae 又更新了你知道吗", "少数派", None, False),
        ("免费 Python 课程 udemy 限免", "TG·免费Udemy", None, False),
        ("游戏设计小游戏开发教程", "某游戏源", None, False),
        ("游戏板块游戏股今日大涨", "雪球", None, False),
        ("Linux.do 新增免费自托管服务", "Linux.do 社区", 36, False),
        # 2026-09-06 福利类型粗判回归（用户怒点）
        ("沙溢胡可送两儿子去英国读书", "今日热榜聚合", None, False),
        ("无需送检500元买到检测报告", "微博热搜", None, False),
        ("鹿晗给汪苏泷送花篮了", "微博热搜", None, False),
        ("DeepSeek新用户500万免费Token（无需绑卡）", "TG·AI快讯", None, False),
        ("AndroMeld 互通方案 [送码]", "Linux.do 开发调优", 4, False),
    ]
    for title, sname, cat, is_new in samples:
        ctx = ItemCtx(title=title, sname=sname, cat_id=cat, is_new=is_new)
        run_guards(ctx, known)
        print(f"drop={ctx.drop!s:5} welfare={ctx.is_welfare!s:5} known={ctx.is_known!s:5} "
              f"wt_cand={_welfare_type_candidate(title)!s:5} | {title}")
