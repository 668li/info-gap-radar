"""
info-gap-radar · 真实价值估算（P0-2）

目的：系统之前把'百万 tokens''免费领'当高分信息差推，但从没算过它值多少钱。
本模块从标题/福利标签估算一条信息的实际货币价值（¥），用于排序降权与展示。

这是**粗估**（先保证数量级正确：分清 ¥2 与 ¥200；误差在合理区间即可）：
- token 额度：按混合均价折算，价格锚唯一落点 references/value_anchor.json
  （含校准日期与推演依据；本文件不另抄数值——宪法 §〇.2/§〇.3）
- 明确人民币：'X元' / 'X万' / 'X块' / '¥X' → 面值（万→×1e4）
- 竞赛奖金、代金券、抵扣：走明确人民币通道
- 会员/月卡无面值：返回 None（无法粗估，不强行标）

零依赖，纯 stdlib。
"""
from __future__ import annotations

import json
import re
from pathlib import Path

# 估值锚唯一落点 references/value_anchor.json（宪法 §〇.3：价格不硬编码在代码里）。
# 文件缺失/损坏时**不回退任何价格**——token 通道整体关闭、金额显示「无锚可算」。
# 兜底价=悄悄沿用旧价，正是 2026-09-25 旧锚 20 倍高估事故的重演路径
#（2026-10-03 验收 §1.2：宁可无金额，不可错金额）。
_ANCHOR_PATH = Path(__file__).resolve().parent.parent / "references" / "value_anchor.json"
_PRICE_PER_1M: float | None = None   # None=无锚可算（锚文件失败时保持）
_ANCHOR_AS_OF = "未校准"


def _load_anchor() -> None:
    global _PRICE_PER_1M, _ANCHOR_AS_OF
    try:
        data = json.loads(_ANCHOR_PATH.read_text(encoding="utf-8"))
        _PRICE_PER_1M = float(data["price_per_1m_cny"])
        _ANCHOR_AS_OF = str(data.get("as_of") or "未标日期")
    except Exception as e:
        _PRICE_PER_1M = None
        print(f"[value_est] ⚠️ 估值锚缺失/损坏（{_ANCHOR_PATH}），token 估值一律「无锚可算」"
              f"（不回退旧锚）：{type(e).__name__}: {e}")


_load_anchor()


def anchor_info() -> tuple[float | None, str]:
    """(每 1M tokens 人民币价, 锚校准日期)——榜单头注与 doctor 展示用。

    锚缺失时价格为 None：调用方必须显示「无锚可算」，不得自抄兜底价。
    """
    return _PRICE_PER_1M, _ANCHOR_AS_OF

# 中文数量级
_CN_UNIT = {"万": 1e4, "w": 1e4, "W": 1e4}

# 明确人民币：123元 / 1.5万 / 849块 / ¥200（"万"作数量级）
_CNY_RE = re.compile(r"(\d+(?:\.\d+)?)\s*万?\s*(?:元|块|RMB|￥|¥)")

# token 额度：百万 tokens / 100万tokens / 5000万tokens / 1亿tokens / 5亿tokens
# 2026-09-09 真库回归：允许数字与 tokens 之间隔"免费/额度"（"500万免费Token"此前匹配不上，
# est_value 恒为 None 的真实根因）
_TOKEN_RE = re.compile(
    r"(百万|千万|(\d+(?:\.\d+)?)\s*(亿|万|w|W)?)(?:\s*(?:免费|额度))?\s*tokens?", re.I
)

# 2026-09-09 对抗式审查 P0：「失业三个月…付费收入100块都没有」被估成 ≈¥100——
# 把别人失败经历量化成钱再推给用户，是伪精确 + 侮辱性估值。两道护栏：
# 2026-09-25 对抗式审查 P0：大赛奖池被当个人收益（"全场大奖100万元"→估¥1000000 置顶）——
# 奖池是彩票期望值不是能薅到的钱，一票否决（条目仍上榜，只是不标假 ¥）。
_NEG_CTXT_RE = re.compile(
    r"收入|赚|亏|损|月薪|年入|年薪|工资|成本|花了|花费|涨价|跌|赔|罚|付了|费用|"
    r"价格|预算|没有|欠|烧|消耗|训练|充值|奖金池|奖池|总奖金|大奖"
)
_WELFARE_CTXT_RE = re.compile(
    r"免费|送|领|额度|补贴|立减|优惠|返现|券|折扣|白嫖|福利|奖金|奖学金|抵扣|红包|"
    r"学生|认证|奖励|体验|试用|兑换"
)
#: 文本现金价封顶（2026-09-28 量纲守卫）：超过即视为商品价格拒估（#1733 ¥105900 事故）
_MAX_TEXT_CNY_VALUE = 10000


def _cny_match_rejected(text: str, start: int, end: int) -> bool:
    """单条 CNY 命中的上下文审查：负语境一票否决；无福利语境视为非福利数字，不估。"""
    lo, hi = max(0, start - 24), min(len(text), end + 24)
    window = text[lo:hi]
    if _NEG_CTXT_RE.search(window):
        return True
    return not _WELFARE_CTXT_RE.search(window)


def _token_amount(m) -> float | None:
    if m.group(1) == "百万":
        return 1e6
    if m.group(1) == "千万":
        return 1e7
    num = float(m.group(2))
    unit = m.group(3)
    mult = 1e8 if unit == "亿" else _CN_UNIT.get(unit or "", 1.0)
    return num * mult


def estimate_value_cny(title: str, farm_tags: str = "", welfare_type: str = "") -> float | None:
    """返回估算货币价值（¥），无法粗估返回 None。"""
    text = " ".join(x for x in (title or "", farm_tags or "", welfare_type or "") if x)
    if not text:
        return None
    cny_vals: list[float] = []
    token_vals: list[float] = []

    for m in _CNY_RE.finditer(text):
        if _cny_match_rejected(text, m.start(), m.end()):
            continue
        # 2026-09-30 用户打脸轮（#176 事故：「学生认证送50元+企业认证送500元」被
        # max(vals) 估成 ¥500）：多档金额取最大会把个人够不着的**企业档**当成用户
        # 可领价值——企业语境的金额一票剔除，只在个人可及档里取。
        if "企业" in text[max(0, m.start() - 12):m.start()]:
            continue
        num = float(m.group(1))
        if "万" in m.group(0):
            num *= 1e4
        # 2026-09-28 量纲守卫（#1733 事故）：文本现金价 >¥1万 几乎必然是商品
        # 价格/大额补贴新闻（「限时补贴价 10.59 万元起」骗过福利语境——"补贴"
        # 在 _WELFARE_CTXT_RE 里），不是能薅到手的羊毛。token 数学估值不受此限。
        if num > _MAX_TEXT_CNY_VALUE:
            continue
        if num > 0:  # 过滤 "0元/0块" 等阈值描述误抓
            cny_vals.append(num)

    for m in _TOKEN_RE.finditer(text):
        if _NEG_CTXT_RE.search(text[max(0, m.start() - 24):m.end() + 24]):
            continue
        raw = _token_amount(m)
        if raw is None:
            continue
        if _PRICE_PER_1M is None:  # 无锚：金额宁缺毋错（2026-10-03 验收 §1.2）
            continue
        val = raw / 1_000_000.0 * _PRICE_PER_1M
        if val > 0:
            token_vals.append(val)

    # 2026-10-03 #1371 修复（验收 §5 遗留①）：token 量纲与商家口价同现时，
    # 原先 vals 混池 max() 让口价无条件胜出——「可白嫖 4000 万 Token，接近
    # 125 元」估成 ¥125，锚算应为 ¥4，虚高 31 倍。口径：token 命中时 token
    # 折算为**上界**，商家口价只在不超过该上界时参与比较。
    # 已知代价（同向取舍，非缺陷）：「小额 token + 大额券」会被压到 token
    # 口径——与 2026-09-25 锚口径「宁可低估不夸大」同向。
    if token_vals:
        token_v = max(token_vals)
        vals = [v for v in cny_vals if v <= token_v] + [token_v]
    else:
        vals = cny_vals

    if not vals:
        return None
    return round(max(vals), 2)


def fmt_cny(ev: float | None) -> str:
    """人类可读的 ¥ 显示：¥849 / ¥100万 / ¥1.2亿，避免科学计数法。"""
    if ev is None:
        return "—"
    if ev >= 1e8:
        return f"¥{ev / 1e8:.1f}亿".replace(".0亿", "亿")
    if ev >= 1e4:
        return f"¥{ev / 1e4:.1f}万".replace(".0万", "万")
    return f"¥{ev:g}"


#: 更正声明算例的额度规模：500 万 token = 5 份「每百万」。只表达算例体量，
#: 价格一律运行时从锚文件读——代码里不出现第二个 ¥ 数值副本（宪法 §〇.3）。
_EXAMPLE_MILLIONS = 5.0
#: 旧锚价 / 作废倍数从锚文件 basis 抽（不硬编码）：「旧锚 ¥2/百万」「高估 20 倍」
_OLD_ANCHOR_RE = re.compile(r"旧锚\s*[¥￥]\s*(\d+(?:\.\d+)?)\s*/\s*百万")
_OVERSTATE_RE = re.compile(r"高估\s*(\d+(?:\.\d+)?)\s*倍")


def _fmt_token_qty(raw: float) -> str:
    """token 额度 → 中文数量描述（1亿 / 6000万 / 500万 …）。"""
    if raw >= 1e8:
        return f"{raw / 1e8:g}亿 token"
    if raw >= 1e4:
        return f"{raw / 1e4:g}万 token"
    return f"{raw:g} token"


def token_breakdown(text: str, farm_tags: str = "", welfare_type: str = "") -> tuple[float, str] | None:
    """标题里最大的 token 额度 → (折算 ¥, 中文数量描述)，无命中返回 None。

    展示层算式的唯一数据源：`估¥0.5（500万 token × ¥0.1/百万）`。取值口径与
    estimate_value_cny 的 token 通道**完全同源**（同一 _TOKEN_RE、同一个
    _token_amount、同一条 24 字负语境否决），只多返回一个人类可读数量——
    digest 不得另抄一套正则或数值。
    """
    blob = " ".join(x for x in (text or "", farm_tags or "", welfare_type or "") if x)
    if not blob or _PRICE_PER_1M is None:  # 无锚：算式无从谈起
        return None
    best: tuple[float, str] | None = None
    for m in _TOKEN_RE.finditer(blob):
        if _NEG_CTXT_RE.search(blob[max(0, m.start() - 24):m.end() + 24]):
            continue
        try:
            raw = _token_amount(m)
        except (TypeError, ValueError):
            raw = None
        if not raw or raw <= 0:
            continue
        val = raw / 1_000_000.0 * _PRICE_PER_1M
        if val <= 0:
            continue
        if best is None or val > best[0]:
            best = (val, _fmt_token_qty(raw))
    return best


def anchor_correction_note() -> str:
    """日报/总榜顶部固定「更正声明」一行（2026-09-25 锚下调的历史交代）。

    旧锚价与作废倍数一律从 references/value_anchor.json 的 basis 正则抽，
    代码里不写数值副本（宪法 §〇.3，README.md:147）。读文件/字段缺失一律降级
    为一句指路，绝不抛错打断渲染——渲染层不该因为声明拼不出来而整份崩掉。
    """
    fallback = "⚠️ 估值锚历史校准记录见 references/value_anchor.json"
    try:
        data = json.loads(_ANCHOR_PATH.read_text(encoding="utf-8"))
        as_of = str(data.get("as_of") or "").strip()
        basis = str(data.get("basis") or "")
        price = float(data["price_per_1m_cny"])
        m_old = _OLD_ANCHOR_RE.search(basis)
        m_mult = _OVERSTATE_RE.search(basis)
    except Exception:
        return fallback
    if not (as_of and m_old and m_mult):
        return fallback
    old = float(m_old.group(1))
    return (
        f"⚠️ 更正声明：{as_of} 起 token 估值锚由 ¥{old:g}/百万 下调至 ¥{price:g}/百万"
        f"（references/value_anchor.json）。该日之前的报告中，token 额度估值按旧锚计算、"
        f"高估约 {m_mult.group(1)} 倍——「DeepSeek 送 500 万 token」当时标 "
        f"¥{old * _EXAMPLE_MILLIONS:g}，按现行锚实为 ¥{price * _EXAMPLE_MILLIONS:g}。"
        "历史报告不回改，一律以本声明与现行锚为准。"
    )
