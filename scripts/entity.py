"""
info-gap-radar · 实体化层（M2）

将采集到的 t_raw_item 与存量 t_topic 关联起来（证据归并），落 t_topic_source_rel。
这是 MVP 阶段"raw_item 入库但未与 topic 关联"缺口的填补。

关联策略（零依赖、可解释）：
  - 对每条 ACTIVE/EXPIRED 话题，用标题+摘要构建签名（token 集合：英文词 / 数字串 / 中文二元文法）。
  - 对每条未处理的 raw_item，构建其 token 集合，与候选话题做重叠度（coverage）匹配，
    取重叠最高者；命中阈值则写入证据关联，并标记 raw_item.processed=1。
  - 标题直接包含（双向子串）给强置信加成，避免长标题被 bigram 稀释。

M7 补充 · 未匹配条目 → 自动聚合建新话题（新圈层内容浮出水面的唯一通道）：
  - 跨圈层信源（医疗/法律/电商/科研）抓回的条目与存量话题（全为 AI/开发者语料）
    天然匹配不上，旧逻辑把未匹配条目一律 processed=1 丢弃 → 新圈层永远进不了报告。
  - 现在：未匹配条目先按 token 相似度贪心聚类，簇内 ≥2 条 或 标题含福利信号词
    即自动创建新话题（继承信源类目、discovery_channel='auto_aggregate'），
    并关联证据。质量门槛 + max_new 上限防话题爆炸。

IC-02 在实体层落地：MERGED / DISCARDED 话题不进入候选集，其信源线索不会被关联进输出。

去重：t_topic_source_rel 有 UNIQUE(topic_id, raw_item_id)，同一证据不会重复关联；
      raw_item.content_hash 在采集端已去重，这里只保证"处理过即不再处理"。

2026-09-25 串写根治：匹配需 ≥MIN_INTER 个非数字 token 共现（_match_score，run_link 与
      --prune 复核共用一把尺子）。历史脏关联用 `python entity.py --prune` 清理。

用法：
  python entity.py              # 关联全部未处理 raw_item
  python entity.py --reset      # 清空关联 + 重置 processed 后重跑
  python entity.py --prune      # 复核并清理存量关联（历史串写修复）
  python entity.py --threshold 0.15
  python entity.py --no-create  # 关闭"未匹配自动建话题"（仅关联）
"""

from __future__ import annotations

import argparse
import json
import re
from pathlib import Path

from db import DEFAULT_DB_PATH, get_connection, PROFILE_DEFAULT, canonical_domain, registrable_domain
import guards  # 2026-09-06 福利粗判根治；2026-09-30 归类统一 welfare_type_for_title
import persona  # 2026-09-10 受众画像关键词兜底（信源未给 profiles 时）

ROOT = Path(__file__).resolve().parent.parent

# token 化：英文/数字词（≥2）、中文二元文法
_ASCII = re.compile(r"[a-z0-9]{2,}")
_CJK = re.compile(r"[一-鿿]+")

# 通用噪声词：几乎所有 AI 信源/话题都含 'ai'，会污染重叠度，必须剔除
STOP_TOKENS = {
    "ai", "app", "com", "cn", "https", "http", "www", "url", "api", "net",
    "org", "io", "web", "site", "blog", "news", "chat", "tool", "free", "pro",
    "max", "new", "vip", "open", "dev", "git", "hub", "id", "am", "pm",
    # 2026-09-25 串写根治：分辨率/媒体后缀/URL 扩展名（#162 影视帖靠 '4k'、
    # muchong 导航页靠 'php' 串进可灵话题）
    "4k", "8k", "1080p", "720p", "2160p", "480p", "hdr", "dolby",
    "php", "html", "htm", "aspx", "jsp",
}

DEFAULT_THRESHOLD = 0.20  # coverage 阈值（stoplist 已剔除 'ai' 等噪声词）

#: 非数字 token 的最小绝对交集（2026-09-25 串写根治）。
#: 老规则只看 coverage 比例，年份('2026')/序号('10','14')/单个通用词('group','flash')
#: 命中一次就能把别人的内容挂成证据（#175 挂上 aicrowd/Simon Willison、#162 挂上影视帖）。
#: 数字（年份/数量/序号）不作身份 token；至少 2 个非数字 token 共现才可建关联。
MIN_INTER = 2

#: 福利/信息差信号词——未匹配条目标题含其一即视为"值得建话题"（即使单条孤立）。
#: 2026-09-25 根治：词表原为纯中文，TG 线报的英文羊毛（FREE for a limited time /
#: giveaway / 100% off）100% 静默丢弃（raw 抓到了、话题建不出）——补英文词，
#: 匹配改为大小写不敏感。
_SIGNAL_WORDS = (
    "免费", "送", "优惠", "折扣", "额度", "补贴", "返现", "红包", "立减",
    "领取", "报名", "申请", "内测", "限时", "上新", "发布", "上线", "开放",
    "福利", "奖励", "白嫖", "羊毛", "注册送", "试用", "公测", "首发", "限量",
    "开源", "工具", "平台", "模型", "额度", "抽奖", "活动", "奖品",
    "抢先体验", "邀测", "灰度",  # 2026-09-30 内测/公测/beta 族补全（内测/公测/申请/beta 原已在表）
    # 2026-09-30 第二轮全族延伸（召回导向：这里是建话题触发，宁多勿漏，
    # 精度由下游 guards 打标闸 + L1 判定器兜）
    "白名单", "体验官", "内测员", "众测", "尝鲜", "种子用户", "创始用户",
    "空投", "赠金", "抵扣金", "体验金", "兑换码", "激活码", "序列号",
    "大礼包", "礼包", "开学季", "学生包", "先到先得", "名额有限",
    # 英文（匹配时对标题 lower()，此处全小写）
    "free", "giveaway", "100% off", "coupon", "voucher", "promo code",
    "limited time", "redeem", "claim", "beta", "trial", "student",
    "waitlist", "early access",  # 2026-09-30 beta 族英文补全
    "whitelist", "insider program", "canary", "dev preview", "early adopter",
    "sneak peek", "airdrop", "freebie", "gift code", "redemption code",
    "referral code", "invite code", "free credits", "starter pack",
    "welcome credit", "sign-up bonus", "student pack", "on the house",
)

#: 福利信号匹配（大小写不敏感；中文词不受 lower 影响）
def _has_signal_word(title: str) -> bool:
    t = (title or "").lower()
    return any(sig in t for sig in _SIGNAL_WORDS)

# ---- ADR 0013：优惠身份键（offer identity）----
# 病灶（2026-09-30 实测）：「ChatGPT Pro 200 补偿的 62500 Credits 到账了」
# 靠 'credits/补偿/到账' 这类羊毛机制词串进「Claude Code 格局」「DeepSeek 新人
# 赠金」等无关话题——机制词描述「怎么给」，不是「给什么」，不构成身份证据。
# 修复分三层：① 机制词退出身份计数；② 厂商族归一（gpt/chatgpt→openai）；
# ③ 金额键（货币/时长标记的数字）：双方都有金额时金额说了算（同厂商同金额=
# 同优惠强关联；同厂商不同金额=不同优惠硬否决）。
_WOOL_MECHANIC_TOKENS = frozenset({
    # 英文（小写）：羊毛语境通用词
    "credits", "credit", "token", "tokens", "bonus", "reward", "rewards",
    "giveaway", "redeem", "claim", "code", "promo", "coupon", "voucher",
    "trial", "subscribe", "subscription", "premium", "account", "signup",
    "plan", "tier", "offer", "deal", "deals", "freebie", "freebies",
    "airdrop", "waitlist", "whitelist", "insider", "referral", "invite",
    # 中文二元文法：羊毛机制词（免费/学生 保留——大粒度上仍有区分度）
    "积分", "额度", "到账", "赠送", "补偿", "领取", "注册", "新人", "体验",
    "试用", "赠金", "白嫖", "羊毛", "活动", "充值", "续费", "账号", "签到",
    "抽奖", "奖品", "红包", "补贴", "返现", "立减", "优惠", "折扣", "限时",
    "限量", "截止", "过期", "有效", "名额", "申请", "报名", "内测", "公测",
    "邀测", "上线", "发布", "开放",
})

#: 英文虚词（函数词）——2026-09-30 残留错挂实证：'to/my' 让「62,500 credits
#: 到账」与「账号丢失政策」新闻过闸。虚词不是身份。
_EN_STOPWORDS = frozenset({
    "the", "to", "my", "your", "you", "we", "they", "it", "its", "this",
    "that", "these", "those", "and", "or", "but", "if", "of", "for", "with",
    "without", "in", "on", "at", "by", "from", "as", "is", "are", "was",
    "were", "be", "been", "am", "do", "does", "did", "has", "have", "had",
    "will", "would", "can", "could", "should", "not", "no", "up", "out",
    "so", "just", "than", "then", "there", "here", "what", "when", "how",
    "who", "why", "all", "any", "some", "still", "even", "though", "via",
    "per", "vs", "an", "a", "i",
    # ADR 0014 / T000 实证套话（13/23 进路：厂商单词配它们凑 MIN_INTER）
    "anyone", "else", "got", "added", "found", "seeing", "issue", "update",
    "looking", "using", "trying", "need", "want", "make", "made", "come",
})

#: 中文虚字——跨字组合会产出「的额/了一」这类垃圾二元组当身份
#: （「62500 的 credits」×「…的额度拿来卖」曾靠它们互挂）。
_CJK_FUNCTION_CHARS = set("的了是在有和就不也都这那为之与吗呢吧啊哦我你他她它"
                          "们会把被让向从到于至并而且或很太更最还只是等各每"
                          "么什么怎么可以")

_WOOL_MECHANIC_TOKENS = _WOOL_MECHANIC_TOKENS | _EN_STOPWORDS

#: 厂商/产品族归一表（token → 规范族名）。匹配与聚类在身份层先归一再比较，
#: 「GPT 发了 62500」与「OpenAI 送 credits」才能认出是同一主体。
WOOL_VENDOR_FAMILY = {
    "openai": "openai", "chatgpt": "openai", "gpt": "openai", "codex": "openai",
    "claude": "anthropic", "anthropic": "anthropic", "sonnet": "anthropic",
    "opus": "anthropic",
    "gemini": "google", "google": "google", "deepmind": "google", "bard": "google",
    "谷歌": "google",
    "glm": "zhipu", "zhipu": "zhipu", "智谱": "zhipu", "bigmodel": "zhipu",
    "chatglm": "zhipu",
    "deepseek": "deepseek",
    "kimi": "moonshot", "moonshot": "moonshot",
    "qwen": "qwen", "通义": "qwen", "千问": "qwen",
    "doubao": "doubao", "豆包": "doubao",
    "grok": "xai", "xai": "xai",
    "llama": "meta", "meta": "meta",
    "mistral": "mistral",
    "copilot": "github", "github": "github",
    "cursor": "cursor",
    "windsurf": "windsurf", "devin": "windsurf", "cognition": "windsurf",
    "modelscope": "modelscope", "魔搭": "modelscope",
    "siliconflow": "siliconflow", "硅基": "siliconflow",
    "minimax": "minimax", "海螺": "minimax",
    "perplexity": "perplexity",
    "openrouter": "openrouter",
    "groq": "groq", "cerebras": "cerebras",
    "nvidia": "nvidia", "nim": "nvidia",
    "azure": "microsoft", "microsoft": "microsoft",
    "aliyun": "alibaba", "阿里": "alibaba",
    "tencent": "tencent", "腾讯": "tencent", "混元": "tencent", "hunyuan": "tencent",
    "火山": "volcengine", "volcengine": "volcengine", "字节": "bytedance",
    "aws": "aws", "amazon": "aws",
    "cloudflare": "cloudflare", "workers": "cloudflare",
    "replicate": "replicate", "together": "together",
    "huggingface": "huggingface", "vercel": "vercel", "百度": "baidu", "文心": "baidu",
}

#: 金额键抽取：货币符号前置（$100）或 数字+单位（62500积分 / 3亿tokens /
#: 1000小时 / 4个月）。期限单位带防呆：年只认 1-5，类年份值（1900-2100）在
#: 计数类单位下剔除，日期（X月X日）因不含「月」单位天然不命中。
_SYM_AMOUNT_RE = re.compile(r"[$￥¥]\s*([\d,，]+(?:\.\d+)?)")
#: 数量与单位之间允许一个短桥：「3亿 GLM tokens」的 glm、「62500 的 credits」
#: 的虚字「的」。汉字只放行虚字单字（实词 bridge 会把无关词缝进金额）。
_UNIT_AMOUNT_RE = re.compile(
    r"([\d,，]+(?:\.\d+)?)\s*(亿|万)?\s*(?:[a-z][a-z0-9-]{0,9}\s*|[的了等]\s*)?"
    r"(美元|美刀|刀|元|积分|credits?|tokens?|点数|小时|次|个月|年|天|周)",
    re.IGNORECASE)
_AMOUNT_SCALE = {"亿": 1e8, "万": 1e4}


def _vendor_fams(toks: set[str]) -> set[str]:
    """身份 token 中的厂商族（已归一）。"""
    return {WOOL_VENDOR_FAMILY[t] for t in toks if t in WOOL_VENDOR_FAMILY}


def offer_key(title: str | None) -> tuple[frozenset, frozenset] | None:
    """从标题抽取优惠身份键 (厂商族集, 金额集)。无金额 → None（不是优惠表述）。

    金额 = 带货币/单位标记的数字；裸数字（型号 'Pro 200'、计数 '200万星'）
    一律不算——2026-09-30 误判样本「Pro 200 补偿 62500」若认下 '200' 就会和
    「Codex 周活 200 万」串量。逗号千分位先归一（62,500 → 62500）。
    """
    text = (title or "").lower()
    if not text:
        return None
    text = re.sub(r"(?<=\d)[,，](?=\d)", "", text)
    amounts: set[float] = set()
    for m in _SYM_AMOUNT_RE.finditer(text):
        try:
            amounts.add(float(m.group(1).replace(",", "").replace("，", "")))
        except ValueError:
            pass
    for m in _UNIT_AMOUNT_RE.finditer(text):
        try:
            v = float(m.group(1).replace(",", "").replace("，", ""))
        except ValueError:
            continue
        v *= _AMOUNT_SCALE.get(m.group(2) or "", 1.0)
        unit = m.group(3).lower()
        if unit == "年" and not (1 <= v <= 5):
            continue
        if 1900 <= v <= 2100 and unit in ("天", "周", "个月", "小时", "次", "点数",
                                          "元", "积分"):
            continue
        amounts.add(v)
    if not amounts:
        return None
    return frozenset(_vendor_fams(tokenize(text))), frozenset(amounts)


def _identity_tokens(toks: set[str]) -> set[str]:
    """身份 token：厂商族归一 + 剔机制词 + 保留强数字（≥3 位且非年份）。

    强数字（62500/300000000）是金额本体，归身份；年份与短序号不是。
    """
    out: set[str] = set()
    for t in toks:
        if t.isdigit():
            if len(t) >= 3 and not (1900 <= int(t) <= 2100):
                out.add(t)
            continue
        if t in _WOOL_MECHANIC_TOKENS:
            continue
        out.add(WOOL_VENDOR_FAMILY.get(t, t))
    return out


#: 聚类相似度阈值（token Jaccard）
CLUSTER_SIM = 0.35
#: 单轮最多自动新建话题数（防话题爆炸）。P1 抬高：HN + L1.5 博客两类高信号源
#: 各占优先簇，cap 过低会被 HN 独占、博客浓度进不了话题。
MAX_NEW_TOPICS = 40

# ---- ADR 0012 阶段 2.4：解除「一条目只有一轮机会」的一次性陷阱 ----
#: 未关联成功条目的重试上限，达上限置 processed=2（终态，不再进池）
LINK_ATTEMPT_CAP = 3
#: 单轮最多处理的未关联条目数（防止存量积压一次全量重跑拖垮一轮心跳）
MAX_RELINK_PER_RUN = 4000
#: processed 终态值：2 = 已放弃（尝试次数用尽），不再被 run_link 捞取
PROCESSED_ABANDONED = 2


def tokenize(text: str | None) -> set[str]:
    if not text:
        return set()
    text = text.lower()
    # 千分位归一：62,500 → 62500（ADR 0013，金额是优惠身份本体）
    text = re.sub(r"(?<=\d)[,，](?=\d)", "", text)
    # ADR 0014 / T000 取证（10/23 进路）：URL 是出处不是身份——标题/正文里的
    # 链接尾巴（nodeseek.com/post-x 等）曾互相当成身份词把无关帖缝进话题。
    text = re.sub(r"https?://\S+|www\.\S+", " ", text)
    toks: set[str] = set()
    for m in _ASCII.finditer(text):
        tok = m.group()
        if tok not in STOP_TOKENS:
            toks.add(tok)
    for m in _CJK.finditer(text):
        s = m.group()
        # 虚字先剔再组二元组：「的额/了一」这类垃圾身份不产生（ADR 0013）
        s = "".join(ch for ch in s if ch not in _CJK_FUNCTION_CHARS)
        for i in range(len(s) - 1):
            toks.add(s[i : i + 2])
    return toks


def build_topic_index(conn) -> dict[int, set[str]]:
    """构建候选话题签名。排除 MERGED / DISCARDED（IC-02）。"""
    rows = conn.execute(
        """
        SELECT id, title, summary
        FROM t_topic
        WHERE profile_id=? AND deleted=0
          AND status NOT IN ('MERGED', 'DISCARDED')
        """,
        (PROFILE_DEFAULT,),
    ).fetchall()
    idx: dict[int, set[str]] = {}
    for r in rows:
        sig = tokenize((r["title"] or "") + " " + (r["summary"] or ""))
        if sig:
            idx[r["id"]] = sig
    return idx


def build_topic_keys(conn) -> dict[int, tuple[tuple[frozenset, frozenset], set[str]]]:
    """话题优惠身份键 + 标题身份 token（offer_key 只看标题——summary 混有
    领取路径的他人金额；标题身份 token 供「标题身份纪律」双向复用）。"""
    rows = conn.execute(
        """
        SELECT id, title FROM t_topic
        WHERE profile_id=? AND deleted=0
          AND status NOT IN ('MERGED', 'DISCARDED')
        """,
        (PROFILE_DEFAULT,),
    ).fetchall()
    keys: dict[int, tuple[tuple[frozenset, frozenset], set[str]]] = {}
    for r in rows:
        title = r["title"] or ""
        k = offer_key(title)
        keys[r["id"]] = (k, _identity_tokens(tokenize(title)))
    return keys


def title_discipline_ok(raw_key, raw_title_id: set[str],
                        topic_entry) -> bool:
    """标题身份纪律（建链 run_link 与复核 prune_rels 共用，同一把尺）：

    带金额的优惠条目关联到无共同金额的话题时，身份必须**标题可见**——
    标题对标题要有非厂商身份词交集。否则是正文回声挂上的
    （62,500 补偿条目靠叙事词挂进「OpenAI 账号丢失」新闻的实锤）；
    厂商词交集不算（撞主体≠同一优惠）。无金额条目不设防。"""
    if not (raw_key and raw_key[1]):
        return True
    topic_key = topic_entry[0] if topic_entry else None
    if topic_key and (topic_key[1] & raw_key[1]):
        return True
    topic_title_id = topic_entry[1] if topic_entry else set()
    shared = {t for t in (raw_title_id & topic_title_id)
              if not t.isdigit() and t not in raw_key[0]}
    return bool(shared)


def snowball_share(conn, topic_id: int) -> float:
    """ADR 0014：话题的「单成员身份 token 占比」——最大成员的身份 token 数
    占全体成员并集的比例。超 `SNOWBALL_TOP_MEMBER_SHARE` 视为雪球形态
    （一个成员统治话题），写 `t_audit_log(action='cluster_snowball_warn')`
    留痕（幂等：同话题同轮只记一次由调用方控制，本函数只管算+写）。
    无成员返回 0.0。"""
    rows = conn.execute(
        """
        SELECT rel.raw_item_id AS rid, ri.title
        FROM t_topic_source_rel rel JOIN t_raw_item ri ON ri.id = rel.raw_item_id
        WHERE rel.topic_id = ?
        """,
        (topic_id,),
    ).fetchall()
    if not rows:
        return 0.0
    per: dict[int, set[str]] = {}
    for r in rows:
        per[int(r["rid"])] = _identity_tokens(tokenize(r["title"] or ""))
    union: set[str] = set()
    for toks in per.values():
        union |= toks
    if not union:
        return 0.0
    top_rid, top_toks = max(per.items(), key=lambda kv: len(kv[1]))
    share = len(top_toks) / len(union)
    # 单成员/双成员簇的「统治」无意义：单成员高信号独立成篇（HN/L1.5）是
    # 合法形态，share 恒 1.0——首跑 79 条误告警实证。只对 ≥3 成员告警。
    if share > guards.SNOWBALL_TOP_MEMBER_SHARE and len(per) >= 3:
        detail = {
            "topic_id": topic_id,
            "member_n": len(per),
            "top_member_share": round(share, 3),
            "top_member_id": top_rid,
            "sample": (conn.execute("SELECT title FROM t_raw_item WHERE id=?",
                                    (top_rid,)).fetchone()["title"] or "")[:80],
        }
        conn.execute(
            "INSERT INTO t_audit_log (profile_id, actor, action, target_type, target_id, detail)"
            " VALUES (?, 'system', 'cluster_snowball_warn', 'topic', ?, ?)",
            (PROFILE_DEFAULT, str(topic_id), json.dumps(detail, ensure_ascii=False)),
        )
    return share


def _coverage(raw_toks: set[str], topic_toks: set[str]) -> float:
    """raw 的 token 中有多少比例也出现在话题签名中（0-1）。

    配合 STOP_TOKENS 剔除 'ai' 等超通用词后，单品牌词（如 kimi）命中即可给到合理覆盖率，
    而 'ai' 这类万能源词不再造成跨话题误关联。
    """
    if not raw_toks or not topic_toks:
        return 0.0
    inter = len(raw_toks & topic_toks)
    if inter == 0:
        return 0.0
    return inter / len(raw_toks)


def _match_score(raw_toks: set[str], topic_toks: set[str],
                 raw_key=None, topic_key=None) -> float | None:
    """候选匹配分。2026-09-25 三道闸保留：非数字 token 交集 < MIN_INTER → None、
    数字不作身份证据、单通用词不通过（#175/#162 串写根治）。

    ADR 0013 叠加优惠身份层：
    - 机制词（_WOOL_MECHANIC_TOKENS）退出非数字交集计数——'credits/积分/到账'
      不再能把两个不同优惠缝在一起；
    - 双方都带金额键时金额说了算：同厂商族且同金额 = 同一优惠强关联（0.95）；
      金额都非空却对不上（含厂商族互斥）= 不同优惠，直接否决。
    run_link（建关联）与 prune_rels（复核存量）共用本函数。
    """
    if raw_key and topic_key:
        fam_i = raw_key[0] & topic_key[0]
        amt_i = raw_key[1] & topic_key[1]
        if fam_i and amt_i:
            return 0.95
        if raw_key[1] and topic_key[1]:
            return None
    inter = raw_toks & topic_toks
    # ADR 0014 / T000（13/23 进路）：厂商词只经 offer_key 金额仲裁生效，
    # 不与泛词凑 MIN_INTER——「openai+anyone else」这类缝合法就此断路。
    vendor_all = set(WOOL_VENDOR_FAMILY) | set(WOOL_VENDOR_FAMILY.values())
    strong = {t for t in inter
              if not t.isdigit() and t not in _WOOL_MECHANIC_TOKENS
              and t not in vendor_all}
    if len(strong) < MIN_INTER:
        return None
    if (raw_key and raw_key[1] and topic_key is None
            and strong and strong <= raw_key[0]):
        # 带金额的优惠条目 vs 无金额话题：共现的全是厂商词 = 只撞了主体，
        # 不是同一优惠（「62,500 credits」≠「OpenAI 账号丢失」新闻）
        return None
    return _coverage(raw_toks, topic_toks)


def _cluster(items: list[dict], sim_threshold: float = CLUSTER_SIM) -> list[list[dict]]:
    """贪心聚类：每条与现有簇比 Jaccard（身份 token），≥阈值并入，否则新开簇。

    ADR 0013：条目带 offer_key 时金额键优先——同金额（且厂商族一致或双方都
    未识别出厂商）直接并簇；双方厂商族齐全、金额都非空却对不上 → 不并
    （同厂商不同金额是不同优惠，不同厂商更不必说）。簇累加金额/厂商族。
    """
    clusters: list[dict] = []
    for it in items:
        toks: set[str] = it.get("id_toks") or it["toks"]
        key = it.get("offer_key")
        target = None
        for c in clusters:
            if key and c["amts"]:
                fam_i = key[0] & c["fams"]
                amt_i = key[1] & c["amts"]
                # 并簇必须厂商族一致：仅金额同而主体不明（云平台A/B 同额活动）
                # 是不同优惠；无厂商族的条目走 Jaccard
                if amt_i and fam_i:
                    target = c
                    break
                if (key[0] and c["fams"] and key[1] and not fam_i and not amt_i):
                    continue
            union = c["toks"] | toks
            inter = len(c["toks"] & toks)
            if union and inter / len(union) >= sim_threshold:
                target = c
                break
        if target:
            target["items"].append(it)
            target["toks"] |= toks
            if key:
                target["fams"] |= key[0]
                target["amts"] |= key[1]
        else:
            clusters.append({"items": [it], "toks": set(toks),
                             "fams": set(key[0]) if key else set(),
                             "amts": set(key[1]) if key else set()})
    return [c["items"] for c in clusters]


def _is_url_title(title: str) -> bool:
    """标题是否为纯 URL / 域名（HTML_LIST 抓取到的无价值链接，不建话题）。"""
    t = title.strip().lower()
    if t.startswith(("http://", "https://", "www.", "ftp://")):
        return True
    # 域名形式：xxx.com / xxx.cn / xxx.html / xxx.aspx（无空格无中文）
    import re as _re
    if _re.fullmatch(r"[a-z0-9.\-/_:]{6,}", t) and ("." in t):
        return True
    return False


def _create_topic_from_cluster(conn, cluster: list[dict], source_url: dict | None = None,
                               source_profiles: dict | None = None) -> dict | None:
    """从相似条目簇创建话题。返回 {topic_id, title, circle_code} 或 None。"""
    if not cluster:
        return None
    # 质量门槛：簇 ≥2 条，或单条标题含福利信号词
    titles = [(c.get("title") or "").strip() for c in cluster]
    non_empty = [t for t in titles if t]
    if not non_empty:
        return None
    # 标题为纯 URL 的条目是 HTML_LIST 噪声，剔除
    meaningful = [t for t in non_empty if not _is_url_title(t)]
    if not meaningful:
        return None
    # P1：HN(JSON_API)/L1.5 博客(RSS) 等高信号条目独立成篇（"我做了 X"/深度方法文），
    # 单条即有价值，放宽质量门槛让其独立成话题（同时带 community_signal 社区评论流进 digest）。
    # L2：Reddit 系（reddit_signal）英文全球构建者/创业帖同样单条即有价值，纳入高信号放宽。
    has_hn = any(it.get("category_code") in ("dev_entrepreneur_signal", "high_signal_blog", "global_entrepreneur", "zh_community")
                 for it in cluster)
    if len(meaningful) < 2 and not _has_signal_word(" ".join(meaningful)) and not has_hn:
        return None
    # 标题取信息最全（最长）的；问句帖不作话题脸，中文优先（话题标题会直接
    # 成为判定器输入与榜面标题：「…是啥概念？」会把羊毛问成讨论帖，
    # 英文标题则撞「海外内容中文交付铁律」未译闸，整个话题被藏）。
    # 问句判定先剥尾部 URL（TG 线报标题常自带链接尾巴，骗过 endswith）。
    _cjk = re.compile(r"[一-鿿]")

    def _face(t: str) -> str:
        return re.sub(r"\s*https?://\S+\s*$", "", t).strip()

    declarative = [t for t in meaningful
                   if not _face(t).rstrip().endswith(("？", "?", "吗", "呢"))
                   and not _is_url_title(_face(t))]
    pool_ = declarative or meaningful
    cn_pool = [t for t in pool_ if _cjk.search(t)] or pool_
    title = max(cn_pool, key=len)[:200]
    others = [t for t in non_empty if t != title]
    # ADR 0014：成员标题条数上限（此前只有字符截断，1 拖 N 簇会拖进整楼）
    others = others[:guards.SNOWBALL_MEMBER_TITLE_MAX]
    summary = "；".join(others)[:guards.SNOWBALL_SUMMARY_MAX] or None
    # 圈层：簇内多数信源的 category_code（来源属性）
    from collections import Counter
    cat_counts: Counter = Counter()
    for c in cluster:
        cat = c.get("category_code")
        if cat:
            cat_counts[cat] += 1
    circle = cat_counts.most_common(1)[0][0] if cat_counts else "general"
    # P0-b 首现加成：主源注册域（用于追踪与首现判断）
    origin = ""
    for c in cluster:
        u = (source_url or {}).get(c.get("source_id"))
        if u:
            d = registrable_domain(canonical_domain(u) or "")
            if d:
                origin = d
                break
    # 受众画像继承：取主导圈层信源的 applicable_profiles（来自 sources.json 的 profiles 字段，
    # 经 migrate 写入 t_source.extra_config）。这是跨圈层席(identity_fit<0.5)落地的关键开关——
    # Reddit/中文社区受众若不含 developer/ai_user，则新话题身份契合天然低，落入陌生视界。
    profiles = ""
    if source_profiles:
        dom_items = [it for it in cluster if it.get("category_code") == circle]
        for it in dom_items:
            p = source_profiles.get(it.get("source_id"))
            if p:
                profiles = p
                break
    # 信源没给受众画像时的兜底：按标题关键词推断（2026-09-10）。
    # 否则新话题画像为空 → identity_fit 走 0.5 中性，本专业信号（PCB/MATLAB/FPGA）
    # 无处落脚，只能靠陌生视界席捞——那正是"和你画像无关"误标的来源。
    if not profiles:
        _inf = persona.infer_profiles((title or "") + " " + (summary or "")[:300])
        if _inf:
            profiles = json.dumps(_inf, ensure_ascii=False)
    # 福利类型粗判+归类：统一走 guards.welfare_type_for_title（2026-09-06 怒点根治 +
    # 2026-09-30 归类统一）——单字「送」不再算福利信号；内测/公测/beta 族归「内测名额」
    # 而非一律「免费额度」。策略集中在 L2 护栏层，entity 只消费。
    wt = guards.welfare_type_for_title(title)
    cur = conn.execute(
        """
        INSERT INTO t_topic (
            profile_id, title, summary, circle_code, status,
            discovery_channel, ai_vendor_welfare_type, source_count, origin_domain,
            applicable_profiles
        ) VALUES (?,?,?,?, 'NEW', 'auto_aggregate', ?, 0, ?, ?)
        """,
        (PROFILE_DEFAULT, title, summary, circle, wt, origin or None, profiles or None),
    )
    return {"topic_id": cur.lastrowid, "title": title, "circle_code": circle}


def _bump_attempt(conn, raw_id: int, stats: dict) -> None:
    """未关联成功时累加 extra.link_attempts；达上限置 processed=2 终态。

    extra 是共享 JSON 载体（fetcher 的 page_watch 标记也在这），读改写时
    保留既有键，不整列覆盖。

    从库里现读而非调用方传入（仿 fetcher._update_structure_hash 的理由）：
    extra 可能已被同轮其它逻辑改过，调用方那份是入批时的陈旧快照，
    以库内最新值为准才不会踩掉别人的键。
    """
    row = conn.execute(
        "SELECT extra FROM t_raw_item WHERE id=?", (raw_id,)).fetchone()
    cfg: dict = {}
    if row and row["extra"]:
        try:
            parsed = json.loads(row["extra"])
            if isinstance(parsed, dict):
                cfg = parsed
        except (ValueError, TypeError):
            cfg = {}
    n = int(cfg.get("link_attempts") or 0) + 1
    cfg["link_attempts"] = n
    if n >= LINK_ATTEMPT_CAP:
        conn.execute(
            "UPDATE t_raw_item SET processed=?, extra=? WHERE id=?",
            (PROCESSED_ABANDONED, json.dumps(cfg, ensure_ascii=False), raw_id))
        stats["abandoned"] += 1
    else:
        conn.execute(
            "UPDATE t_raw_item SET extra=? WHERE id=?",
            (json.dumps(cfg, ensure_ascii=False), raw_id))
        stats["retried"] += 1


def _mark_no_token_terminal(conn, raw_id: int) -> None:
    """无 token 条目直接置 processed=2 终态（extra.terminal='no_tokens' 记原因）。

    extra 读改写保留既有键（同 _bump_attempt 的理由：extra 是共享 JSON 载体）。
    """
    row = conn.execute(
        "SELECT extra FROM t_raw_item WHERE id=?", (raw_id,)).fetchone()
    cfg: dict = {}
    if row and row["extra"]:
        try:
            parsed = json.loads(row["extra"])
            if isinstance(parsed, dict):
                cfg = parsed
        except (ValueError, TypeError):
            cfg = {}
    cfg["terminal"] = "no_tokens"
    conn.execute(
        "UPDATE t_raw_item SET processed=?, extra=? WHERE id=?",
        (PROCESSED_ABANDONED, json.dumps(cfg, ensure_ascii=False), raw_id))


def run_link(conn, threshold: float = DEFAULT_THRESHOLD, create_new: bool = True) -> dict:
    """对未处理 raw_item 执行证据归并。返回统计。

    ADR 0012 阶段 2.4：过去 processed=1 在循环里无条件写，于是每条条目只有
    一轮机会——匹配不上任何话题就被永久搁浅。实测 23,245 条 raw_item 里只有
    6,109 条（26.3%）有 topic 关联，73.7% 永久搁浅，「独占话题率」这类增量
    价值指标因此根本算不出来（只能拿 t_topic_source_rel 当代理）。

    现在：只有真正关联上话题（含聚类建新话题）才写 processed=1；未关联的
    保持 0 下轮重试，尝试次数记在 extra.link_attempts，达 LINK_ATTEMPT_CAP
    置 processed=2 终态，避免永久不可关联的条目霸占重试池。

    捞取顺序按 id **倒序** + LIMIT MAX_RELINK_PER_RUN：新条目优先于旧积压，
    否则那 1.6 万条历史积压会一直占满名额，把刚到的新条目饿死。
    """
    topic_idx = build_topic_index(conn)
    if not topic_idx:
        return {"total": 0, "linked": 0, "unmatched": 0, "rel_inserted": 0, "note": "无候选话题"}
    topic_keys = build_topic_keys(conn)

    rows = conn.execute(
        """
        SELECT r.id, r.source_id, r.title, r.raw_content, r.extra
        FROM t_raw_item r
        WHERE r.profile_id=? AND r.processed=0
        ORDER BY r.id DESC
        LIMIT ?
        """,
        (PROFILE_DEFAULT, MAX_RELINK_PER_RUN),
    ).fetchall()

    stats = {"total": 0, "linked": 0, "unmatched": 0, "rel_inserted": 0,
             "new_topics": 0, "clusters": 0, "abandoned": 0, "retried": 0,
             "no_tokens": 0}
    # 未匹配条目暂存（供聚类建话题）；含 source 的 category_code 用于圈层继承
    _source_cat = {
        s["id"]: s["category_code"]
        for s in conn.execute(
            "SELECT id, category_code FROM t_source WHERE profile_id=?", (PROFILE_DEFAULT,)
        )
    }
    # 信源受众画像（Reddit/中文社区等跨圈层源在 sources.json 的 profiles 字段，
    # 经 migrate 写入 t_source.extra_config.applicable_profiles）→ 继承到新话题。
    _source_profiles: dict[int, str] = {}
    for s in conn.execute("SELECT id, extra_config FROM t_source WHERE profile_id=?", (PROFILE_DEFAULT,)):
        ec = s["extra_config"]
        if not ec:
            continue
        try:
            d = json.loads(ec) if isinstance(ec, str) else ec
        except (json.JSONDecodeError, TypeError):
            d = {}
        p = (d or {}).get("applicable_profiles")
        if p:
            _source_profiles[int(s["id"])] = str(p)
    # P0-b：source_id → biz_url（建话题时推导 origin_domain 用）
    _source_url = {
        s["id"]: s["biz_url"]
        for s in conn.execute(
            "SELECT id, biz_url FROM t_source WHERE profile_id=?", (PROFILE_DEFAULT,)
        )
    }
    unmatched_items: list[dict] = []
    for r in rows:
        stats["total"] += 1
        raw_toks = tokenize((r["title"] or "") + " " + (r["raw_content"] or "")[:400])
        if not raw_toks:
            # 2026-10-05（信源利用不均诊断修复#5）：无 token 条目**永远不可关联**
            #（匹配器输入为空），原先标 processed=1 留在「已处理」态且零 rel 行，
            # 污染「零产出/独占率」统计口径——实测 194 条，316 OpenRouter 的
            # URL-only 标题占 23。改判 processed=2 终态（同达上限放弃口径，
            # extra.terminal 记原因）：reopen_unlinked 只捞 processed=1，它们
            # 不会再被反复捞起，「第二轮 0 改写」的幂等性由此成立。
            _mark_no_token_terminal(conn, r["id"])
            stats["no_tokens"] += 1
            continue

        best_tid, best_score = None, 0.0
        raw_key = offer_key(r["title"])
        raw_title_id = _identity_tokens(tokenize(r["title"] or ""))
        for tid, ttoks in topic_idx.items():
            tke = topic_keys.get(tid)
            sc = _match_score(raw_toks, ttoks, raw_key, tke[0] if tke else None)
            if sc is None:
                continue
            if sc < 0.95 and not title_discipline_ok(raw_key, raw_title_id, tke):
                continue
            if sc > best_score:
                best_score, best_tid = sc, tid

        # 标题双向子串加成：强置信信号（如 raw 标题含话题标题片段）
        if best_tid is not None:
            bt = conn.execute("SELECT title FROM t_topic WHERE id=?", (best_tid,)).fetchone()
            if bt and bt["title"]:
                bt_title = (bt["title"] or "").lower()
                rt = (r["title"] or "").lower()
                if bt_title and rt and (bt_title in rt or rt in bt_title):
                    best_score = max(best_score, 0.5)

        if best_tid is not None and best_score >= threshold:
            cur = conn.execute(
                """
                INSERT OR IGNORE INTO t_topic_source_rel (topic_id, raw_item_id, source_id, relation_type)
                VALUES (?,?,?, 'evidence')
                """,
                (best_tid, r["id"], r["source_id"]),
            )
            stats["rel_inserted"] += cur.rowcount
            stats["linked"] += 1
            # ADR 0012 阶段 2.4：只有真正关联上话题才终结这条目
            conn.execute("UPDATE t_raw_item SET processed=1 WHERE id=?", (r["id"],))
        else:
            stats["unmatched"] += 1
            if create_new:
                unmatched_items.append({
                    "raw_id": r["id"],
                    "source_id": r["source_id"],
                    "category_code": _source_cat.get(r["source_id"], "general"),
                    "title": r["title"],
                    "raw_content": r["raw_content"],
                    "toks": raw_toks,
                    "id_toks": _identity_tokens(raw_toks),
                    "offer_key": offer_key(r["title"]),
                })
            # 未关联：不写 processed=1，保持 0 让下轮重试（见模块说明）。
            # 尝试次数记在 extra.link_attempts，达上限置 processed=2 终态，
            # 否则永久不可关联的条目会无限占用重试池、把新条目饿死。
            _bump_attempt(conn, r["id"], stats)

    # —— M7：未匹配条目 → 聚类自动建新话题（新圈层浮出水面的唯一通道）——
    if create_new and unmatched_items:
        clusters = _cluster(unmatched_items)
        stats["clusters"] = len(clusters)
        # P1：含 HN(JSON_API)/L1.5 博客(RSS) 高信号条目的簇优先建话题，
        # 让认知/工程浓度与 HN 顶层评论（community_signal）流到 digest。「社群优先」簇在前。
        # L2：全球创业者/中文社区系（global_entrepreneur/zh_community）同样优先，保证跨圈层视角流进 digest。
        def _is_high_signal(cl: list[dict]) -> bool:
            return any(it.get("category_code") in ("dev_entrepreneur_signal", "high_signal_blog", "global_entrepreneur", "zh_community")
                       for it in cl)
        clusters.sort(key=lambda c: (not _is_high_signal(c),))
        for cluster in clusters:
            if stats["new_topics"] >= MAX_NEW_TOPICS:
                break
            created = _create_topic_from_cluster(conn, cluster, _source_url, _source_profiles)
            if not created:
                continue
            # ADR 0014：簇内条目逐个过标题身份纪律（与建链/prune 同一把尺）
            # ——簇是 Jaccard 并出来的，个别成员可能只是与簇共享 URL/套话；
            # 不合格者不挂 rel、不终结，留重试池（processed 保持 0）。
            created_tkey = (offer_key(created["title"]),
                            _identity_tokens(tokenize(created["title"] or "")))
            linked_n = 0
            for it in cluster:
                it_key = offer_key(it.get("title"))
                it_id_toks = _identity_tokens(it.get("toks") or set())
                if not title_discipline_ok(it_key, it_id_toks, created_tkey):
                    _bump_attempt(conn, it["raw_id"], stats)
                    continue
                conn.execute(
                    """
                    INSERT OR IGNORE INTO t_topic_source_rel (topic_id, raw_item_id, source_id, relation_type)
                    VALUES (?,?,?, 'evidence')
                    """,
                    (created["topic_id"], it["raw_id"], it["source_id"]),
                )
                # ADR 0012 阶段 2.4：进簇且过纪律才算关联成功，终结该条目
                conn.execute("UPDATE t_raw_item SET processed=1 WHERE id=?", (it["raw_id"],))
                linked_n += 1
            if linked_n == 0:
                # 全员被纪律拒：话题失去证据支撑，撤销建簇（不留在库当孤儿）
                conn.execute("UPDATE t_topic SET deleted=1 WHERE id=?", (created["topic_id"],))
                continue
            conn.execute(
                "UPDATE t_topic SET source_count=? WHERE id=?",
                (linked_n, created["topic_id"]),
            )
            conn.execute(
                "INSERT INTO t_audit_log (profile_id, actor, action, target_type, target_id, detail)"
                " VALUES (?, 'system', 'entity_auto_topic', 'topic', ?, ?)",
                (PROFILE_DEFAULT, str(created["topic_id"]),
                 json.dumps({"cluster_size": len(cluster), "circle": created["circle_code"],
                             "linked": linked_n,
                             "source": "auto_aggregate"}, ensure_ascii=False)),
            )
            # ADR 0014：雪球可观测——单成员统治簇（如 1 拖 N 的抽奖楼）留痕
            snowball_share(conn, created["topic_id"])
            stats["new_topics"] += 1

    # P0-b 首现加成：回填 origin_domain（幂等，仅补证据齐备但缺源域名的话题）
    _backfill_origin_domains(conn)
    # P1 社区信号：从关联 raw_item 回填 community_signal（HN 顶层评论萃取结果）
    _backfill_community_signals(conn)

    conn.commit()
    return stats


def prune_rels(conn) -> dict:
    """按现行匹配规则复核存量 t_topic_source_rel，删除不合格关联（幂等）。

    2026-09-25 清理历史串写：#175 曾挂 aicrowd/Simon Willison、#162 曾挂影视帖，
    全是单通用词/年份命中写进去的。删完后对受影响话题重算 origin_domain
    （旧主源域名可能来自被删的错误证据，置空后走既有回填）。
    """
    idx = build_topic_index(conn)
    tkeys = build_topic_keys(conn)
    rows = conn.execute(
        """
        SELECT rel.topic_id AS tid, rel.raw_item_id AS rid, ri.title, ri.raw_content
        FROM t_topic_source_rel rel JOIN t_raw_item ri ON ri.id = rel.raw_item_id
        """
    ).fetchall()
    lost: set[int] = set()
    pruned_rids: list[int] = []
    removed = 0
    for r in rows:
        ttoks = idx.get(r["tid"])
        ok = False
        if ttoks:
            rtoks = tokenize((r["title"] or "") + " " + (r["raw_content"] or "")[:400])
            rk = offer_key(r["title"])
            tke = tkeys.get(r["tid"])
            ok = (_match_score(rtoks, ttoks, rk, tke[0] if tke else None) is not None
                  and title_discipline_ok(rk, _identity_tokens(tokenize(r["title"] or "")),
                                          tke))
        if not ok:
            conn.execute(
                "DELETE FROM t_topic_source_rel WHERE topic_id=? AND raw_item_id=?",
                (r["tid"], r["rid"]),
            )
            lost.add(r["tid"])
            pruned_rids.append(r["rid"])
            removed += 1
    # 新尺子下被裁 = 当初错挂：放回重试池，按现行规则重新归并
    # （只回置 processed=1；已达放弃终态(2)的尊重终态，避免无限翻旧账）
    revived = 0
    for rid in pruned_rids:
        cur = conn.execute(
            "UPDATE t_raw_item SET processed=0 WHERE id=? AND processed=1", (rid,))
        revived += cur.rowcount
    # 主源域名必须仍被证据支撑；丢了证据的话题置空，由既有回填按剩余证据重算
    for tid in lost:
        conn.execute("UPDATE t_topic SET origin_domain=NULL WHERE id=?", (tid,))
    origin_fixed = _backfill_origin_domains(conn)
    conn.commit()
    return {"checked": len(rows), "removed": removed, "topics_hit": len(lost),
            "origin_fixed": origin_fixed, "revived": revived}


def _backfill_origin_domains(conn) -> int:
    """为 origin_domain 为空且有证据关联的话题补主源注册域。幂等，可重复调用。"""
    rows = conn.execute(
        """
        SELECT t.id AS tid, ri.source_id AS sid
        FROM t_topic t
        JOIN t_topic_source_rel rel ON rel.topic_id = t.id
        JOIN t_raw_item ri ON ri.id = rel.raw_item_id
        WHERE t.origin_domain IS NULL AND t.deleted = 0
        GROUP BY t.id
        """
    ).fetchall()
    if not rows:
        return 0
    src_urls = {
        s["id"]: s["biz_url"]
        for s in conn.execute("SELECT id, biz_url FROM t_source WHERE profile_id=?", (PROFILE_DEFAULT,))
    }
    n = 0
    for r in rows:
        u = src_urls.get(r["sid"])
        if not u:
            continue
        d = registrable_domain(canonical_domain(u) or "")
        if d:
            conn.execute("UPDATE t_topic SET origin_domain=? WHERE id=?", (d, r["tid"]))
            n += 1
    return n


def _backfill_community_signals(conn) -> int:
    """P1：为 community_signal 为空的话题，从关联 raw_item 回填社区信号。幂等。

    仅 HN 类 raw_item 带 community_signal（fetcher 萃取顶层评论）。一个话题可能关联
    多条证据，取最长（信息最丰富）的一条作为代表，避免拼接过长。已有非空值不被覆盖。
    """
    rows = conn.execute(
        """
        SELECT t.id AS tid, ri.community_signal AS sig
        FROM t_topic t
        JOIN t_topic_source_rel rel ON rel.topic_id = t.id
        JOIN t_raw_item ri ON ri.id = rel.raw_item_id
        WHERE ri.community_signal IS NOT NULL AND ri.community_signal <> ''
          AND t.deleted = 0
        """
    ).fetchall()
    best: dict[int, str] = {}
    for r in rows:
        tid, sig = r["tid"], r["sig"]
        if not sig:
            continue
        if tid not in best or len(sig) > len(best[tid]):
            best[tid] = sig
    n = 0
    for tid, sig in best.items():
        row = conn.execute(
            "SELECT community_signal FROM t_topic WHERE id=?", (tid,)
        ).fetchone()
        if row and (row["community_signal"] is None or row["community_signal"] == ""):
            conn.execute("UPDATE t_topic SET community_signal=? WHERE id=?", (sig, tid))
            n += 1
    return n


def reopen_unlinked(conn, limit: int | None = None) -> int:
    """把「已标记 processed 但实际没有任何话题关联」的条目放回待关联池。返回放回数。

    ADR 0012 阶段 2.4 的存量修复入口。一次性陷阱已经解除了，但历史上被
    无条件 `processed=1` 写死的条目不会自己回来——2026-09-30 实测 23,245 条
    raw_item 里 16,426 条 processed=1 却零 topic 关联（70.7%）。它们是这个
    项目「独占话题率」算不出来的直接原因。

    只放 processed=1 且**确实没有任何 t_topic_source_rel 行**的条目；有
    关联的绝不动（避免重复计入 source_count）。已放弃的 processed=2 也不动。

    分批（limit）以便先小步验证效果再决定全量。两条语句都是静态字面量、
    值走参数绑定——不做任何 SQL 字符串拼接（Mimosa 静态审计红线）。

    注意：SQLite 的 UPDATE **不支持 LIMIT**（那是 MySQL 扩展），所以分批
    必须写成 `id IN (SELECT ... ORDER BY id LIMIT ?)` 子查询，不能直接
    `UPDATE ... LIMIT ?`（会在运行时抛 syntax error）。
    """
    if limit:
        cur = conn.execute(
            """
            UPDATE t_raw_item SET processed=0
            WHERE id IN (
                SELECT r.id FROM t_raw_item r
                WHERE r.processed=1
                  AND r.id NOT IN (SELECT raw_item_id FROM t_topic_source_rel)
                ORDER BY r.id
                LIMIT ?
            )
            """,
            (int(limit),),
        )
    else:
        cur = conn.execute(
            """
            UPDATE t_raw_item SET processed=0
            WHERE processed=1
              AND id NOT IN (SELECT raw_item_id FROM t_topic_source_rel)
            """
        )
    conn.commit()
    return cur.rowcount


def reset_entity(conn):
    """清空证据关联并重置 raw_item.processed，便于重跑。"""
    conn.execute("PRAGMA foreign_keys = OFF")
    conn.execute("DELETE FROM t_topic_source_rel")
    conn.execute("UPDATE t_raw_item SET processed=0")
    conn.execute("PRAGMA foreign_keys = ON")
    conn.commit()


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--reset", action="store_true", help="清空关联并重跑")
    ap.add_argument("--prune", action="store_true",
                    help="按现行匹配规则复核并清理存量关联（不建新关联）")
    ap.add_argument("--threshold", type=float, default=DEFAULT_THRESHOLD)
    ap.add_argument("--no-create", action="store_true", help="关闭未匹配自动建话题（仅关联）")
    ap.add_argument("--reopen-unlinked", type=int, metavar="N", default=None,
                    help="先把 N 条「processed=1 但零话题关联」的条目放回待关联池"
                         "（ADR 0012 阶段 2.4 存量修复；不传则不限量）")
    args = ap.parse_args()
    conn = get_connection()
    try:
        if args.reset:
            reset_entity(conn)
            print("[entity] 已重置关联与 processed 标记")
        if args.prune:
            p = prune_rels(conn)
            print(f"[entity] prune: 复核 {p['checked']} | 清理 {p['removed']} 条脏关联"
                  f"（波及 {p['topics_hit']} 话题）| origin_domain 重算 {p['origin_fixed']}")
            if not args.reset:
                return
        if args.reopen_unlinked is not None:
            n = reopen_unlinked(conn, limit=args.reopen_unlinked or None)
            print(f"[entity] 放回待关联池 {n} 条（processed 1→0，零关联的搁浅条目）")
        stat = run_link(conn, threshold=args.threshold, create_new=not args.no_create)
        rel_total = conn.execute("SELECT COUNT(*) n FROM t_topic_source_rel").fetchone()["n"]
        print(f"[entity] 处理 {stat['total']} | 关联 {stat['linked']} | 未匹配 {stat['unmatched']}"
              f" | 自动建话题 {stat['new_topics']}（{stat['clusters']} 簇）"
              f" | 本轮新写关联 {stat['rel_inserted']} | 关联表总量 {rel_total}")
        print(f"[entity] 未关联留待下轮 {stat['retried']} | 达重试上限放弃 {stat['abandoned']}"
              f"（上限 {LINK_ATTEMPT_CAP}，终态 processed={PROCESSED_ABANDONED}）"
              f" | 无token终态 {stat.get('no_tokens', 0)}")
    finally:
        conn.close()




# ---- 词表外置回填（specs/002 批 1-2 / ADR 0017）：ext 缺失=no-op，malformed=fail-loud ----
try:
    import wordlists as _wordlists
    _wordlists.backfill(__name__)
except ImportError:
    pass


if __name__ == "__main__":
    main()
