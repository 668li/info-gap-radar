"""
info-gap-radar · 身份画像与薅型可行动性（M6 第二步）

解决的问题：
    M3 的三维评分（价值/紧迫/便利）是"客观分"——它衡量这条信息本身值不值钱，
    但完全不管"对**你**值不值得动手"。结果就是：
      - 一条只对企业主有用的补贴，和一条你能天天薅的免费额度，打分可能一样高；
      - 你真正的主赛道"可多号 + 可循环"，在排序里毫无体现。

    本模块补两条个人化轴：
      轴 A 身份契合度 identity_fit ∈ [0,1]
           = 话题 applicable_profiles（多标签）与用户身份权重向量的加权命中率。
           数据早就在库里（t_topic.applicable_profiles 存 JSON 数组），只是没人用。
      轴 B 薅型可行动性 farm_score ∈ [1,5]
           = 从标题/摘要/平台口令/extra_json 里检出四类信号：
               可多号(multi_account) / 可循环(recurring) / 一次性(one_shot) / 高摩擦(high_friction)
           两个正信号叠加 = 主赛道（5 分），高摩擦一票压低。

设计原则：
    - 不改 comprehensive_score 的定义（向后兼容 M3、report、query 的既有排序）；
      个人化结果单独落在 personal_score，与客观分同量纲 1-5，可直接对比、可解释。
    - 零依赖，纯 stdlib；全部规则明写在本文件，便于你自己改词表。

用户身份向量存 t_runtime_config(config_key='identity_profile')，形如：
    {"developer": 1.0, "ai_user": 1.0, "student": 0.6, "researcher": 0.3, ...}
未设置时用 DEFAULT_IDENTITY_VECTOR。
"""

from __future__ import annotations

import json
import re

from db import PROFILE_DEFAULT

# ---------------------------------------------------------------- 身份标签

#: 规范身份标签 → 中文名
#: 「硬件/微电子」是 2026-09-10 补的——用户本人是微电子在读本科生，
#: 但旧词表只有 developer/ai_user，导致 Altium/MATLAB/COMSOL 这类本专业刚需
#: 被标成"跨圈·和你画像无关"（真实事故，见 reports/学生身份杠杆_2026-09-10.md）。
IDENTITY_LABELS = {
    "developer": "开发者",
    "ai_user": "AI 重度用户",
    "hardware": "硬件/微电子",
    "student": "学生",
    "researcher": "科研",
    "content_creator": "创作者",
    "entrepreneur": "创业者",
    "jobseeker": "求职·出海",
    "consumer": "普通消费者",
}

#: 别名归一化（迁移数据里出现过的各种写法）
#: ⚠ "default" / "general" 不再映射到 consumer——它们是"未标受众"的意思，
#: 应当走 identity_fit 的 0.5 中性分支；映射成 consumer(0.3) 等于把"不知道给谁看"
#: 当成"给普通消费者看"，凭空罚了本专业内容（2026-09-10 修）。
_ALIAS = {
    "dev": "developer",
    "developers": "developer",
    "程序员": "developer",
    "开发者": "developer",
    "aiuser": "ai_user",
    "ai": "ai_user",
    "hardware": "hardware",
    "hardware_engineer": "hardware",
    "ee": "hardware",
    "ece": "hardware",
    "电子": "hardware",
    "电子工程": "hardware",
    "微电子": "hardware",
    "硬件": "hardware",
    "集成电路": "hardware",
    "芯片": "hardware",
    "芯片设计": "hardware",
    "半导体": "hardware",
    "嵌入式": "hardware",
    "eda": "hardware",
    "students": "student",
    "学生": "student",
    "research": "researcher",
    "科研": "researcher",
    "creator": "content_creator",
    "创作者": "content_creator",
    "startup": "entrepreneur",
    "创业者": "entrepreneur",
    "job_seeker": "jobseeker",
    "求职": "jobseeker",
}

#: 默认身份权重（可用 radar.py persona set 覆盖）
#: 依据历史数据分布 + 用户自述主赛道：开发/AI 满权，硬件微电子 0.9（本人专业），
#: 学生 0.7，科研 0.5，其余低权。
DEFAULT_IDENTITY_VECTOR = {
    "developer": 1.0,
    "ai_user": 1.0,
    "hardware": 0.9,
    "student": 0.7,
    "researcher": 0.5,
    "content_creator": 0.5,
    "entrepreneur": 0.4,
    "jobseeker": 0.3,
    "consumer": 0.3,
}

CONFIG_KEY = "identity_profile"


# ---------------------------------------------------------------- 画像自动推断
#: 关键词 → 身份标签。用途：入库时若信源没给受众画像，就从标题/摘要推断，
#: 避免全库塌成 consumer（旧版 manual.py 硬编码 '["default"]' 的坑）。
#: 只做**高精度**匹配：宁可少标，不可乱标——误标会把噪声推进你的席位。
_PROFILE_LEXICON: dict[str, tuple[str, ...]] = {
    "hardware": (
        "PCB", "Altium", "嘉立创", "立创EDA", "KiCad", "OrCAD", "Cadence", "Virtuoso",
        "Synopsys", "EDA", "Verilog", "VHDL", "FPGA", "Quartus", "Vivado", "ModelSim",
        "LTspice", "Multisim", "PSpice", "MATLAB", "Simulink", "COMSOL", "ANSYS",
        "单片机", "STM32", "Arduino", "树莓派", "示波器", "万用表", "信号发生器",
        "模拟电路", "数电", "模电", "数字电路", "信号与系统", "半导体", "晶圆", "光刻",
        "封装测试", "晶体管", "MOSFET", "CMOS", "集成电路", "芯片设计", "芯片",
        "微电子", "电子工程", "电路板", "运放", "电源设计", "嵌入式", "硬件",
    ),
    "developer": (
        "GitHub", "GitLab", "代码", "编程", "开源", "API", "SDK", "框架", "编译",
        "部署", "服务器", "docker", "git", "仓库", "IDE", "终端", "命令行", "算法",
        "Python", "Rust", "TypeScript", "JavaScript", "Node", "数据库", "SQL",
        "内核", "kernel", "编译器", "CUDA", "Linux", "Unix", "开发者",
    ),
    "ai_user": (
        "AI", "大模型", "LLM", "GPT", "Claude", "Gemini", "prompt", "提示词",
        "智能体", "agent", "OpenAI", "Anthropic", "DeepSeek", "Copilot", "Midjourney",
        "Stable Diffusion", "模型", "多模态",
    ),
    "student": (
        "学生", "student", "校园", "高校", "大学", "本科", "考研", "竞赛", "大赛",
        "奖学金", "教育邮箱", "证书", "学分", "课程", "保研", "实习", "导师",
        "毕业设计", "毕设", "学费", "助学",
    ),
    "researcher": ("论文", "arXiv", "科研", "实验室", "期刊", "专利", "综述", "preprint"),
    "content_creator": ("自媒体", "写作", "剪辑", "涨粉", "内容创作", "博主", "选题", "公众号"),
    "entrepreneur": ("创业", "注册公司", "营业执照", "营收", "融资", "定价", "客户",
                     "独立开发", "一人公司", "个体户", "自由职业", "solopreneur"),
    "jobseeker": ("招聘", "简历", "面试", "求职", "签证", "海外工作", "remote job"),
}

#: 命中多个时的取用优先级（用户画像里更"硬"的维度优先）
_PROFILE_PRIORITY = (
    "hardware", "developer", "ai_user", "student", "researcher",
    "entrepreneur", "content_creator", "jobseeker",
)

#: 判断关键词是否为纯 ASCII（用于决定走子串还是词边界匹配）
_ASCII_ONLY_RE = re.compile(r"^[A-Za-z0-9+#.\- ]+$")


def infer_profiles(text: str, cap: int = 3) -> list[str]:
    """
    从文本推断身份标签（高精度、少标）。返回规范标签列表，按优先级排序。

    只做关键词匹配，不做任何模型调用——零依赖、可解释、可手改词表。
    匹配不到返回 []（→ identity_fit 走 0.5 中性，不冤枉也不抬举）。

    匹配规则分两种，因为短英文词做子串匹配会大面积误伤：
      - 含中文的关键词 → 直接子串匹配；
      - 纯 ASCII 且长度 ≤4 → 要求词边界。否则 AI 会命中 "ch**ai**n"/"em**ai**l"，
        IDE 会命中 "W**ide**"，git 会命中 "di**git**al"，Rust 会命中 "t**rust**"
        （2026-09-10 实测踩到：MATLAB 那条因为 "Campus-Wide" 被误标 developer）。
      - 更长的 ASCII 词 → 子串匹配（允许 agents/nodes 这类复数形态）。
    """
    t = text or ""
    if not t:
        return []
    tl = t.lower()
    hits: list[str] = []
    for lab in _PROFILE_PRIORITY:
        for kw in _PROFILE_LEXICON.get(lab, ()):
            k = kw.lower()
            if _ASCII_ONLY_RE.match(kw):
                if len(k) <= 4:
                    if not re.search(rf"(?<![a-z0-9]){re.escape(k)}(?![a-z0-9])", tl):
                        continue
                elif k not in tl:
                    continue
            elif k not in tl:
                continue
            hits.append(lab)
            break
    return hits[:cap]


def normalize_label(raw) -> str | None:
    """把任意写法归一到规范标签，识别不了返回 None。"""
    if not raw:
        return None
    s = str(raw).strip().lower().replace("-", "_").replace(" ", "_")
    if s in IDENTITY_LABELS:
        return s
    return _ALIAS.get(s)


def parse_profiles(raw) -> list[str]:
    """解析 t_topic.applicable_profiles（JSON 数组 / 逗号串 / 空）为规范标签列表。"""
    if not raw:
        return []
    items: list = []
    if isinstance(raw, (list, tuple)):
        items = list(raw)
    else:
        s = str(raw).strip()
        if s.startswith("["):
            try:
                parsed = json.loads(s)
                items = parsed if isinstance(parsed, list) else [parsed]
            except json.JSONDecodeError:
                items = re.split(r"[,\s;]+", s.strip("[]"))
        else:
            items = re.split(r"[,\s;、/|]+", s)
    out: list[str] = []
    for it in items:
        lab = normalize_label(str(it).strip().strip('"\''))
        if lab and lab not in out:
            out.append(lab)
    return out


def load_identity_vector(conn) -> dict:
    """读用户身份权重向量；未配置则返回默认值副本。"""
    row = conn.execute(
        "SELECT config_value FROM t_runtime_config WHERE profile_id=? AND config_key=?",
        (PROFILE_DEFAULT, CONFIG_KEY),
    ).fetchone()
    if not row:
        return dict(DEFAULT_IDENTITY_VECTOR)
    try:
        raw = json.loads(row[0])
    except (json.JSONDecodeError, TypeError):
        return dict(DEFAULT_IDENTITY_VECTOR)
    vec: dict[str, float] = {}
    for k, v in (raw or {}).items():
        lab = normalize_label(k)
        if lab is None:
            continue
        try:
            vec[lab] = max(0.0, min(1.0, float(v)))
        except (TypeError, ValueError):
            continue
    return vec or dict(DEFAULT_IDENTITY_VECTOR)


def save_identity_vector(conn, vec: dict) -> dict:
    """写用户身份权重向量（归一化标签、夹取 0-1），返回落库后的向量。"""
    clean: dict[str, float] = {}
    for k, v in (vec or {}).items():
        lab = normalize_label(k)
        if lab is None:
            raise ValueError(f"未知身份标签: {k}（可用：{'/'.join(IDENTITY_LABELS)}）")
        clean[lab] = max(0.0, min(1.0, float(v)))
    if not clean:
        raise ValueError("身份向量不能为空")
    conn.execute(
        """
        INSERT INTO t_runtime_config (profile_id, config_key, config_value)
        VALUES (?,?,?)
        ON CONFLICT(profile_id, config_key)
        DO UPDATE SET config_value=excluded.config_value,
                      updated_at=strftime('%Y-%m-%dT%H:%M:%fZ','now')
        """,
        (PROFILE_DEFAULT, CONFIG_KEY, json.dumps(clean, ensure_ascii=False)),
    )
    conn.commit()
    return clean


def identity_fit(topic_profiles, user_vec: dict) -> float:
    """
    身份契合度 ∈ [0,1] = 0.6×命中强度 + 0.4×专属度。

        命中强度 strength = max(用户权重 over 话题标签)  → "你是不是目标人群"
        专属度   spec     = mean(用户权重 over 话题标签) → "这条对你有多专属"

    为什么要 spec：一条标了 7 类人群的信息是广谱信息，人人都看得到，信息差天然小；
    一条只标 developer 的信息才是精准命中。标签越泛 = 越多人知道 = 越不值得优先。
    这与本 skill 的 info-gap 定位是一致的。

    话题没标身份（空数组）视为通用信息，给 0.5 中性值——不奖励也不埋没。

    ⚠ 已知局限：当前 70 条存量话题全部迁移自"AI/开发者"语料，applicable_profiles
    高度同质（63/66 含 developer+ai_user），故本轴在存量数据上区分度很低。
    它的价值要等 M6 第一步新接的跨圈层信源（银行/医疗/法律/外贸/科研）产出话题后
    才真正体现——那批数据里会有大量与你身份无关的噪声需要被压下去。
    """
    labels = parse_profiles(topic_profiles)
    if not labels:
        return 0.5
    ws = [user_vec.get(l, 0.0) for l in labels]
    strength = max(ws)
    if strength <= 0:
        return 0.0
    spec = sum(ws) / len(ws)
    return round(max(0.0, min(1.0, 0.6 * strength + 0.4 * spec)), 3)


#: 视为"未标注"的画像取值——这些话题允许被关键词推断覆盖
_UNLABELED_RAW = {"", "[]", '["default"]', "['default']", "null", "none"}


def relabel_unlabeled(conn, limit: int = 0, dry_run: bool = False) -> dict:
    """
    给"未标受众"的话题补画像标签（关键词推断，见 infer_profiles）。

    只动三类：applicable_profiles 为空 / 为 '["default"]' / 解析后为空。
    已有真实标签的一律不碰——避免把信源给定的受众画像冲掉。

    返回 {"scanned": n, "updated": n, "skipped": n, "samples": [...]}。
    """
    sql = (
        "SELECT id, title, summary, applicable_profiles FROM t_topic "
        "WHERE deleted=0 ORDER BY id"
    )
    scanned = updated = skipped = 0
    samples: list[dict] = []
    for r in conn.execute(sql).fetchall():
        raw = (r["applicable_profiles"] or "").strip()
        if raw.lower() not in _UNLABELED_RAW and parse_profiles(raw):
            scanned += 1
            continue
        scanned += 1
        text = (r["title"] or "") + " " + (r["summary"] or "")[:300]
        labels = infer_profiles(text)
        if not labels:
            skipped += 1
            continue
        if not dry_run:
            conn.execute(
                "UPDATE t_topic SET applicable_profiles=? WHERE id=?",
                (json.dumps(labels, ensure_ascii=False), r["id"]),
            )
        updated += 1
        if len(samples) < 12:
            samples.append({"id": r["id"], "title": (r["title"] or "")[:46], "labels": labels})
        if limit and updated >= limit:
            break
    if not dry_run:
        conn.commit()
    return {"scanned": scanned, "updated": updated, "skipped": skipped, "samples": samples}


# ---------------------------------------------------------------- 薅型信号

#: 可多号：同一福利换个账号还能再来一次
_RE_MULTI_ACCOUNT = re.compile(
    r"新用户|新注册|注册即送|注册送|每个账号|每位新|首次登录|首次使用|一号一次|"
    r"每个手机号|每人每号|邀请码|邀请好友|拉新|推荐好友|裂变|多账号|小号|新号"
)

#: 可循环：时间维度上会反复发放
_RE_RECURRING = re.compile(
    r"每日|每天|每周|每月|每季度|按月|按日|日常|签到|打卡|周期性|定期|轮换|"
    r"续期|自动续|长期有效|永久免费|永久有效|常态化|不限次|无限次|可重复|重复领取|"
    r"每次调用|按量赠送|月度|周度"
)

#: 一次性：领完就没了
#: ⚠ 「限量」必须加负向后视挡「不限量/无限量」——否则"校园邮箱免费不限量"会被判成
#: 一次性，与可循环信号自相矛盾（2026-09-10 实测：MATLAB 条目显示"可循环 · 一次性"）。
#: 与 _RE_LEGAL_HARD 的 `(?<![不无未非])` 是同一类修复。
_RE_ONE_SHOT = re.compile(
    r"仅限一次|限一次|一次性|(?<![不无])限量|限前|先到先得|名额有限|内测名额|首发|"
    r"仅此一次|独家一次|清零后不再"
)

#: 高摩擦：账号成本或资质门槛高，多号策略基本失效
_RE_HIGH_FRICTION = re.compile(
    r"企业认证|营业执照|对公|实名认证|人脸识别|身份证|学信网|在校证明|教育邮箱|"
    r"人工审核|资质审核|需审核|邀请制|白名单|付费订阅|需绑卡|信用卡|保证金|"
    r"KYC|海外手机号|境外银行"
)

#: 无条件法律红线：这类事本身就不能干，一票否决
#: （负向后视挡住"不违法""无法律风险"这类否定语境——t069 就栽在这上面过）
_RE_LEGAL_HARD = re.compile(
    r"黑产|洗钱|信用卡套现|盗刷|(?<![不无未非])涉嫌犯罪|(?<![不无未非])非法获利|伪造身份"
)

#: 条件性法律风险：只有"规模化"才触线，个人正常领取是合规的。
#: 语料原话："个人正常领取各平台新用户福利属合规使用；规模化养号(>50)可能触及《刑法》第266条"
#: 所以不能一票否决，只做警示 + 封顶，否则会把真正的主赛道一起埋了。
_RE_LEGAL_SCALE_COND = re.compile(r"规模化|大规模|养号|多开|多头|>\s*\d+\s*号|批量注册")
_RE_LEGAL_SCALE_CONSEQ = re.compile(r"刑法|诈骗罪|犯罪|违法|征信")

#: 结构化先验：ai_vendor_welfare_type → 信号倾向
_WELFARE_PRIOR = {
    "永久免费": {"recurring": True},
    "免费额度": {"recurring": True},   # 额度通常按日/月刷新，是主赛道典型形态
    "注册送额": {"multi_account": True},
    "注册送": {"multi_account": True},
    "跨界福利": {},
    "内测名额": {"one_shot": True},
    "赛事": {"one_shot": True},
}

FARM_TAG_CN = {
    "multi_account": "可多号",
    "recurring": "可循环",
    "one_shot": "一次性",
    "high_friction": "高门槛",
    "scale_capped": "多号需节制",
    "legal_red": "法律红线",
}

#: 法律评估三档
LEGAL_CLEAR = "clear"
LEGAL_SCALE_LIMITED = "scale_limited"
LEGAL_HARD_BLOCK = "hard_block"


def assess_legal(ej: dict, text: str) -> str:
    """
    法律风险三档评估。

    有 extra_json.legal_risk 结构化字段时**只信它**——全文正则太容易被
    "无法律风险""不违法"这类否定语境骗到。没有该字段才退回正文扫描。
    """
    lr = str(ej.get("legal_risk") or "").strip()
    if lr:
        if _RE_LEGAL_HARD.search(lr):
            return LEGAL_HARD_BLOCK
        if _RE_LEGAL_SCALE_COND.search(lr) and _RE_LEGAL_SCALE_CONSEQ.search(lr):
            return LEGAL_SCALE_LIMITED
        return LEGAL_CLEAR  # 形如"合规办卡使用，无法律风险"
    if _RE_LEGAL_HARD.search(text):
        return LEGAL_HARD_BLOCK
    return LEGAL_CLEAR


def _topic_text(topic: dict) -> str:
    """把话题里所有可能藏信号的文本拼起来。"""
    parts = [
        topic.get("title") or "",
        topic.get("summary") or "",
        topic.get("platform_command") or "",
        topic.get("ai_vendor_welfare_type") or "",
    ]
    ej = topic.get("extra_json")
    if ej:
        parts.append(ej if isinstance(ej, str) else json.dumps(ej, ensure_ascii=False))
    return "\n".join(parts)


# ---------------------------------------------------------------- 娱乐/八卦护栏
# 事故（2026-09-06）："沙溢胡可送两儿子去英国读书" 冲上「该动手」第一席。
# 根因两层：① entity.py 用单字「送」判福利类型 → 任何带"送"的标题都被贴"免费额度"；
#          ② L2 先验把"免费额度"直接映射成 recurring → farm 4.0「可循环」。
# 护栏：娱乐/八卦/影视资源一律不参与薅型加分（中性 2.5，且不带"可循环"等误导标签）。
_GOSSIP_WORDS = (
    "明星", "演员", "歌手", "综艺", "电视剧", "票房", "演唱会", "偶像", "粉丝",
    "八卦", "绯闻", "塌房", "恋情", "分手", "出轨", "离婚", "结婚", "生子",
    "网红", "吃瓜", "剧集", "全8集", "全10集", "1080P", "中英双字", "字幕组", "网盘资源",
)
_GOSSIP_RE = re.compile(r"第[一二三四五六七八九十\d]+季|S\d{1,2}E\d{1,2}|【全\d+集】|\[全\d+集\]")
# AI/技术语境豁免：AI 生成电影、视频模型测评等不算八卦
_AI_CONTEXT = ("AI", "人工智能", "大模型", "模型", "Sora", "可灵", "即梦", "生成", "OpenAI",
               "Claude", "Gemini", "GPT", "开源", "编程", "代码", "算力", "芯片", "机器人")


def is_gossip(title: str) -> bool:
    """娱乐/八卦/影视资源 → True（不参与薅型加分，也不该进简报席）。"""
    t = (title or "").strip()
    if not t:
        return False
    if any(w in t for w in _AI_CONTEXT):
        return False
    if any(w in t for w in _GOSSIP_WORDS):
        return True
    return bool(_GOSSIP_RE.search(t))


def detect_farm(topic: dict) -> dict:
    """
    检出薅型信号并给分。三层证据，越靠前越可信：

      L1 结构化实测（extra_json.reusability / exploit_feasibility / risk_control_strength）
         人工核实过，最可信，直接钳制分数。存量覆盖率约 21%。
      L2 结构化先验（ai_vendor_welfare_type）
         语义明确，定信号倾向。存量覆盖率约 73%。
      L3 文本正则（title / summary / platform_command）
         兜底。注意存量有 19/66 条 summary 为空，纯文本方案必然漏检——这正是要分层的原因。

    返回 {"score": 1-5, "tags": [...], "signals": {...}, "evidence": "L1/L2/L3"}

    打分表（主赛道 = 可多号 且 可循环）：
        多号 + 循环            → 5.0   ← 你的主赛道
        仅循环                 → 4.0   （单号但能一直薅，稳定收益）
        仅多号                 → 3.8   （可复制但一波流）
        无正信号、也无负信号   → 2.5   （中性）
        命中一次性             → 2.0
    高摩擦一票下压：min(分, 2.5) 若仍有正信号，否则 min(分, 2.0)。
    法律红线一票否决：直接 1.0——多号薅到踩《刑法》266 条不叫信息差，叫送人头。
    """
    text = _topic_text(topic)

    # —— 娱乐/八卦护栏（2026-09-06 事故修复）——
    # 明星八卦/影视资源被误贴"免费额度"后拿到「可循环 4.0」，冲上该动手第一席。
    # 这里直接中性兜底：不判薅型信号，不带误导标签。
    if is_gossip(topic.get("title") or ""):
        return {
            "score": 2.5,
            "tags": [],
            "signals": {"multi_account": False, "recurring": False, "one_shot": False,
                        "high_friction": False, "scale_capped": False, "legal_red": False},
            "evidence": "gossip_guard",
            "legal": LEGAL_CLEAR,
        }

    ej = topic.get("extra_json")
    if isinstance(ej, str):
        try:
            ej = json.loads(ej)
        except (json.JSONDecodeError, TypeError):
            ej = {}
    if not isinstance(ej, dict):
        ej = {}

    # —— L3 文本兜底 ——
    sig = {
        "multi_account": bool(_RE_MULTI_ACCOUNT.search(text)),
        "recurring": bool(_RE_RECURRING.search(text)),
        "one_shot": bool(_RE_ONE_SHOT.search(text)),
        "high_friction": bool(_RE_HIGH_FRICTION.search(text)),
        "scale_capped": False,
        "legal_red": False,
    }
    evidence = "L3"

    # —— L2 福利类型先验（只补真，不推翻文本检出的真）——
    welfare = topic.get("ai_vendor_welfare_type") or ""
    for key, prior in _WELFARE_PRIOR.items():
        if key in welfare:
            for k, v in prior.items():
                sig[k] = sig[k] or v
            evidence = "L2"
            break

    # —— L1 结构化实测，覆盖文本猜测并钳制上下限 ——
    lo, hi = 1.0, 5.0

    # reusability 在原始语料里的语义是「多号复用性」而非「时间循环性」：
    #   t009 "微信账号体系严格限制多开" → low
    #   t062 "7 大渠道合计" → high
    # 所以它覆盖的是 multi_account，别接错线。
    reuse = str(ej.get("reusability") or "").strip().lower()
    if reuse in ("high", "medium", "low"):
        evidence = "L1"
        if reuse == "high":
            sig["multi_account"] = True
        elif reuse == "low":
            sig["multi_account"] = False  # 实测多号不可行，文本说得再好听也不算

    # exploit_feasibility 是人工实测的"实际薅得动吗"，优先级高于文本里
    # 蹦出来的某个门槛词——实测可行就说明门槛没真正挡住（如 t062/t069）。
    feas = ej.get("exploit_feasibility")
    if isinstance(feas, (int, float)):
        evidence = "L1"
        if feas >= 4:
            sig["high_friction"] = False
            lo = max(lo, 4.0)
        elif feas <= 1:
            sig["high_friction"] = True
            hi = min(hi, 2.5)

    rcs = ej.get("risk_control_strength")
    if isinstance(rcs, (int, float)) and rcs >= 4 and not (isinstance(feas, (int, float)) and feas >= 4):
        sig["high_friction"] = True
        evidence = "L1"

    # —— 法律评估 ——
    legal = assess_legal(ej, text)
    if legal == LEGAL_HARD_BLOCK:
        sig["legal_red"] = True
    elif legal == LEGAL_SCALE_LIMITED:
        # 个人正常薅合规，规模化才踩线：保留信号、加警示、封顶不给满分
        sig["scale_capped"] = True
        hi = min(hi, 4.5)

    # —— 合成 ——
    if sig["multi_account"] and sig["recurring"]:
        score = 5.0
    elif sig["recurring"]:
        score = 4.0
    elif sig["multi_account"]:
        score = 3.8
    elif sig["one_shot"]:
        score = 2.0
    else:
        score = 2.5

    if sig["high_friction"]:
        has_positive = sig["multi_account"] or sig["recurring"]
        score = min(score, 2.5 if has_positive else 2.0)

    score = max(lo, min(hi, score))

    if sig["legal_red"]:
        score = 1.0  # 无条件违法，一票否决压到底

    tags = [FARM_TAG_CN[k] for k, v in sig.items() if v]
    return {
        "score": round(float(score), 2),
        "tags": tags,
        "signals": sig,
        "evidence": evidence,
        "legal": legal,
    }


def is_main_track(farm: dict) -> bool:
    """是否命中主赛道：可多号 且 可循环 且 非高门槛 且 无法律红线。"""
    s = farm.get("signals", {})
    return bool(
        s.get("multi_account")
        and s.get("recurring")
        and not s.get("high_friction")
        and not s.get("legal_red")
    )


# ---------------------------------------------------------------- 主攻方向（独立于"身份"的用户优先级）
#: 与身份向量（你是谁）区分：这是"你最看重哪类信号"。用户自述主攻方向：
#: ① 认知上一个台阶（主要）② 赚钱渠道（次要）；一人公司 / AI 杠杆 是其现实路径与载体。
DIRECTIONS = {
    "认知跃迁": "认知/思维升级，突破原有认知框架",
    "赚钱": "变现/营收/套利/副业等赚钱信号",
    "一人公司": "独立开发者 / 零员工 / 个人创业路径",
    "AI杠杆": "AI 代理/自动化/工作流等杠杆放大",
}

#: 方向 → 关键词（子串匹配，命中即算该方向）。词表全在此处便于你改。
DIRECTION_LEXICON = {
    "认知跃迁": ["认知", "思维", "第一性原理", "方法论", "心智模型", "思维模型", "元认知",
                 "判断力", "决策", "认知带宽", "时间视野", "认知复利", "认知跃迁", "跃迁",
                 "洞察", "认知框架", "思维框架", "心智", "认知升级", "认知突破", "思维升级", "认知差"],
    "赚钱": ["营收", "变现", "月入", "年入", "日入", "收入", "赚钱", "套利", "副业", "ARR", "MRR",
             "利润", "现金流", "客单价", "毛利率", "盈利", "monetiz", "Revenue", "income",
             "盈利模式", "信息差变现", "搞钱", "营收额", "时薪"],
    "一人公司": ["一人公司", "独立开发者", "独立开发", "indie", "solo", "零员工", "个人创业", "单人",
                "一人工作室", "solopreneur", "个体户", "自由职业", "数字游民", "一人企业", "一人团队",
                "个人开发者"],
    "AI杠杆": ["AI代理", "AI 代理", "智能体", "AI agent", "agent", "杠杆", "自动化", "RAG", "工作流",
               "AI 工作流", "多智能体", "AI 提效", "提效", "效率杠杆", "AI 原生", "原生应用",
               "AI 原生", "copilot", "多代理"],
}

#: 默认主攻方向权重（可用 radar.py direction set 覆盖）。
#: ① 认知跃迁 1.0（主要）② 赚钱 0.8（次要）；一人公司 / AI 杠杆各 0.9（现实路径与载体）。
DEFAULT_DIRECTION_VECTOR = {
    "认知跃迁": 1.0,
    "赚钱": 0.8,
    "一人公司": 0.9,
    "AI杠杆": 0.9,
}

DIR_CONFIG_KEY = "direction_profile"


def normalize_direction(raw) -> str | None:
    if not raw:
        return None
    s = str(raw).strip()
    return s if s in DIRECTIONS else None


def load_direction_vector(conn) -> dict:
    """读用户主攻方向权重向量；未配置则返回默认值副本。"""
    row = conn.execute(
        "SELECT config_value FROM t_runtime_config WHERE profile_id=? AND config_key=?",
        (PROFILE_DEFAULT, DIR_CONFIG_KEY),
    ).fetchone()
    if not row:
        return dict(DEFAULT_DIRECTION_VECTOR)
    try:
        raw = json.loads(row[0])
    except (json.JSONDecodeError, TypeError):
        return dict(DEFAULT_DIRECTION_VECTOR)
    vec: dict[str, float] = {}
    for k, v in (raw or {}).items():
        if k not in DIRECTIONS:
            continue
        try:
            vec[k] = max(0.0, min(1.0, float(v)))
        except (TypeError, ValueError):
            continue
    return vec or dict(DEFAULT_DIRECTION_VECTOR)


def save_direction_vector(conn, vec: dict) -> dict:
    """写主攻方向权重向量（夹取 0-1），返回落库后的向量。"""
    clean: dict[str, float] = {}
    for k, v in (vec or {}).items():
        if k not in DIRECTIONS:
            raise ValueError(f"未知方向: {k}（可用：{'/'.join(DIRECTIONS)}）")
        clean[k] = max(0.0, min(1.0, float(v)))
    if not clean:
        raise ValueError("方向向量不能为空")
    conn.execute(
        """
        INSERT INTO t_runtime_config (profile_id, config_key, config_value)
        VALUES (?,?,?)
        ON CONFLICT(profile_id, config_key)
        DO UPDATE SET config_value=excluded.config_value,
                      updated_at=strftime('%Y-%m-%dT%H:%M:%fZ','now')
        """,
        (PROFILE_DEFAULT, DIR_CONFIG_KEY, json.dumps(clean, ensure_ascii=False)),
    )
    conn.commit()
    return clean


def detect_directions(topic: dict) -> list[str]:
    """从话题文本检出命中了哪些主攻方向，返回规范方向标签列表（去重、保序）。"""
    text = _topic_text(topic).lower()
    hits: list[str] = []
    for d, kws in DIRECTION_LEXICON.items():
        for kw in kws:
            if kw.lower() in text:
                if d not in hits:
                    hits.append(d)
                break
    return hits


def direction_fit(topic: dict, dir_vec: dict) -> float:
    """
    主攻方向契合度 ∈ [0,1] = 0.6×命中强度 + 0.4×专属度（与 identity_fit 同构）。

        命中强度 strength = max(方向权重 over 命中方向) → "是不是你最看重的方向"
        专属度   spec     = mean(方向权重 over 命中方向) → "这条对你有多专属"

    未命中任何主攻方向 → 0.0（不给中性值）：这样非主攻信号不会凭空被抬，
    主攻信号相对上浮——正是用户要的"让认知跃迁/赚钱/一人公司浮上来"。
    """
    labels = detect_directions(topic)
    if not labels:
        return 0.0
    ws = [dir_vec.get(l, 0.0) for l in labels]
    strength = max(ws)
    if strength <= 0:
        return 0.0
    spec = sum(ws) / len(ws)
    return round(max(0.0, min(1.0, 0.6 * strength + 0.4 * spec)), 3)


def describe_direction(vec: dict) -> str:
    """人类可读的主攻方向向量描述。"""
    items = sorted(vec.items(), key=lambda kv: -kv[1])
    return "  ".join(f"{k}={v:.2f}" for k, v in items)


def describe_vector(vec: dict) -> str:
    """人类可读的身份向量描述。"""
    items = sorted(vec.items(), key=lambda kv: -kv[1])
    return "  ".join(f"{IDENTITY_LABELS.get(k, k)}={v:.2f}" for k, v in items)
