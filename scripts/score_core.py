#!/usr/bin/env python3
"""
score_core.py — 核心评分纯函数（L1 重构 · Karpathy Verifiability）

把 purify.py 里的评分常量与 `_score_raw`/`_signal_tags` 抽成**纯函数 + 单点真相**，
行为与原逻辑逐字一致（零偏差）。纯函数 = Software 1.0 可指定、可自动化验证，
配 tests/test_score_core.py 做回归锁定，重构提纯骨架不再担心"偷偷改了打分"。

设计原则（Minimalist Constructionism）：
- 评分的"核心思想"应是可测试的纯函数：相同输入永远相同输出，无副作用、无 DB/网络依赖。
- 所有评分常量集中在此，purify 仅做"装配"（取标题/源名/各种布尔标志）→ 调用本函数。
- 任何护栏（硬剔除/福利闸门/已知标注）留在 guards 层（L2），本层只负责"给一条已判定好的条目打分"。

用法（被 purify 调用）：
    from score_core import score_item, signal_tags, KNOWN_PENALTY
    s = score_item(title, sname, is_new=..., is_welfare=..., is_known=..., forum_low=...)
零依赖：仅标准库。
"""
from __future__ import annotations

# ---------------- 信号词表（逐字迁移自 purify.py，勿改语义） ----------------
# 跃迁/机会类（信息差强信号：别人不知道的新动作）
SIGNAL_STRONG = (
    "融资", "收购", "并购", "上市", "IPO", "发布", "上线", "首发", "推出", "开源",
    "免费", "限免", "白嫖", "突破", "首创", "全球首", "首款", "曝光", "泄露", "独家",
    "内测", "公测", "新版", "更新", "升级", "倒闭", "裁员", "重组", "起诉", "禁令",
    "退出", "进军", "押注", "投资", "获投", "营收", "利润", "增长", "下滑", "涨价", "降价",
)
# 领域词（用户方向：AI/科技/创业/认知）
SIGNAL_DOMAIN = (
    "AI", "人工智能", "大模型", "智能", "机器人", "芯片", "算力", "算法", "模型", "GPT",
    "Claude", "OpenAI", "Google", "谷歌", "微软", "苹果", "华为", "小米", "英伟达", "特斯拉",
    "半导体", "量子", "自动驾驶", "新能源", "航天", "火箭", "开源", "编程", "代码", "软件", "硬件",
    "创业", "副业", "赚钱", "变现", "风口", "赛道", "出海", "跨境电商", "招聘", "岗位", "高薪", "就业",
    "认知", "思维", "方法论", "职场", "转型", "趋势", "白嫖", "薅", "福利", "额度",
)
# 噪声词（提纯剔除：娱乐/八卦/民生闲聊）
NOISE_WORDS = (
    "明星", "演员", "歌手", "综艺", "电视剧", "电影", "票房", "演唱会", "偶像", "粉丝",
    "八卦", "绯闻", "塌房", "恋情", "分手", "出轨", "离婚", "结婚", "生子",
    "球赛", "比分", "夺冠", "球员", "俱乐部", "NBA", "世界杯", "奥运", "电竞", "战队",
    "皮肤", "抽卡", "副本", "主播", "吃鸡", "王者荣耀", "原神",
    "月饼", "券后", "秒杀", "拼团", "包邮", "零食", "美食", "菜谱", "穿搭", "美甲",
    "星座", "运势", "段子", "搞笑", "萌宠", "表情包",
)

# 来源可信度权重（源名子串 → 加分）
# TG· / Linux / 免费* 等小众策展源 = 高权重（用户方向：小众独家才是信息差）
SOURCE_HIGH = ("AI热点", "财联社", "华尔街见闻", "Readhub", "Product Hunt", "雪球", "36氪", "机器之心", "量子位", "人人都是产品经理", "Hacker News", "Show HN", "Lobsters", "GitHub", "今日热榜聚合", "免费服务", "免费API", "免费", "Linux", "TG·")
SOURCE_MID = ("少数派", "酷安", "爱范儿", "极客公园", "钛媒体", "V2EX", "B站", "IT之家", "掘金", "开源中国", "阮一峰", "Lilian", "Karpathy", "Simon Willison", "Import AI", "The Gradient", "Hugging Face", "Sebastian")
# 大众榜/娱乐社交源：无信号词 → 判噪声（热搜搬运无信息差）。小众策展源不在此列，避免误伤。
ENTERTAIN_SOURCES = ("微博", "抖音", "头条", "澎湃", "Toutiao", "Douyin", "Weibo", "小红书", "知乎")

# 「勇谚已知」基线命中惩罚：命中即降权（且渲染标注「你可能已知」、不进 S 级/重要位置）。
KNOWN_PENALTY = 18


def signal_tags(title: str) -> list[str]:
    """提取信号标签（命中哪些强信号词，最多 4 个）。与旧 _signal_tags 完全一致。"""
    return [w for w in SIGNAL_STRONG if w in title][:4]


def score_item(
    title: str,
    source_name: str,
    *,
    is_new: bool,
    is_welfare: bool,
    is_known: bool = False,
    forum_low: bool = False,
) -> int:
    """提纯打分：0-100 信号强度（纯函数，零副作用）。

    参数（由 purify 装配好传入，本函数不再做任何 DB/网络判定）：
        title        : 原始标题（已是 str）
        source_name  : 信源名称
        is_new       : 近 N 天首现新实体（信息差）→ +10
        is_welfare   : 福利型信息差（免费资源/新服务）→ +12
        is_known     : 命中「勇谚已知」基线 → -18（且调用方负责标注）
        forum_low    : 论坛灌水（非福利 + 低互动）→ -40

    计算顺序与原 purify 严格一致（关键：钳制发生在 _score_raw 内部、惩罚之前）：
        1) 40 基础 + 强信号(≤30) + 领域词(≤20) + 来源权重 + 新实体 + 福利
              - 噪声(45) - 大众榜无信号(40)
        2) 钳制到 [0, 100]            ← 与原 _score_raw 的 return 一致
        3) 已知(-18) / 论坛低(-40)    ← 原 run() 在 _score_raw 之后施加，且**不再二次钳制**
                                          （故返回值可能为负，run() 随后用 `s<30` 滤噪，行为不变）
    """
    hay = title
    noise_hit = any(w in hay for w in NOISE_WORDS)
    strong_hit = sum(1 for w in SIGNAL_STRONG if w in hay)
    domain_hit = sum(1 for w in SIGNAL_DOMAIN if w in hay)
    src_weight = 20 if any(h in source_name for h in SOURCE_HIGH) else (
        10 if any(m in source_name for m in SOURCE_MID) else 0)

    score = 40  # 基础分
    score += min(30, strong_hit * 10)      # 强信号词：融资/发布/开源/免费/突破…
    score += min(20, domain_hit * 4)       # 领域词：AI/芯片/创业/认知…
    score += src_weight                    # 来源可信度
    if is_new:
        score += 10                        # 近 N 天首现（新实体 = 信息差）
    if is_welfare:
        score += 12                        # 福利型信息差：免费资源/新服务，用户占比要多
    if noise_hit:
        score -= 45                        # 噪声下沉
    # 大众榜/娱乐社交源 + 未命中任何信号词 → 判噪声（热搜搬运无信息差）。
    # 注意：小众策展源（TG/Linux/免费列表）即使无硬编码信号词也保留——它们本身就是信息差。
    if any(e in source_name for e in ENTERTAIN_SOURCES) and strong_hit == 0 and domain_hit == 0:
        score -= 40
    score = max(0, min(100, score))        # ← 与原 _score_raw 一致：先钳制

    # 已知/论坛惩罚在 run() 中于 _score_raw 之后施加，且不再二次钳制（保留原行为，分值可负）
    if is_known:
        score -= KNOWN_PENALTY             # 命中「勇谚已知」基线 → 降权
    if forum_low:
        score -= 40                        # 论坛灌水下沉
    return score


# 候选（探索发现的新信源/新条目）转正分数下限。
# 中性基线：40（底分）+ 10（is_new）= 50，即"无信号词也无噪声"刚好达标；
# 命中噪声词(-45) 或 娱乐源无信号(-40) 必然低于 50 → 拦在门外。
CANDIDATE_MIN_SCORE = 50


def score_candidate(title: str, source_name: str, *,
                    is_new: bool = True, is_welfare: bool = False,
                    is_known: bool = False, forum_low: bool = False) -> int:
    """探索/发现路径上的候选，用与主线提纯**完全相同**的尺子打分。

    设计（Karpathy Verifiability）：探索不是"ghost 式乱挖"。任何被发现的候选
    在进入系统视野（转正为常驻信源 / 进入候选池排序）前，都必须过同一把可
    验证的评分函数，保证「探索产出」与「日常提纯」共用一套客观标准——否则
    正反馈闭环会因两套尺子而自欺。

    与 score_item 的唯一差别：候选默认 is_new=True（被发现即新面孔）。
    """
    return score_item(
        title, source_name, is_new=is_new, is_welfare=is_welfare,
        is_known=is_known, forum_low=forum_low,
    )


if __name__ == "__main__":
    # 简易自检：打印几个典型输入，便于手动核对无回归。
    demo = [
        ("OpenAI 发布全新开源大模型，免费额度", "TG·AI快讯", dict(is_new=True, is_welfare=True)),
        ("某明星离婚绯闻曝光", "微博", dict(is_new=True, is_welfare=False)),
        ("Trae 集成 Claude，你已知的老工具", "少数派", dict(is_new=False, is_welfare=False, is_known=True)),
        ("Linux.do 新增免费自托管服务", "Linux.do 社区", dict(is_new=False, is_welfare=True)),
    ]
    for t, s, kw in demo:
        print(f"{score_item(t, s, **kw):>3}  {t}  [{s}]")
