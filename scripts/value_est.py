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
# 文件缺失/损坏时回退兜底价并告警——兜底只为不崩，正确动作是修复锚文件。
_ANCHOR_PATH = Path(__file__).resolve().parent.parent / "references" / "value_anchor.json"
_PRICE_PER_1M = 2.0      # 兜底价（锚文件失败时使用）
_ANCHOR_AS_OF = "未校准"


def _load_anchor() -> None:
    global _PRICE_PER_1M, _ANCHOR_AS_OF
    try:
        data = json.loads(_ANCHOR_PATH.read_text(encoding="utf-8"))
        _PRICE_PER_1M = float(data["price_per_1m_cny"])
        _ANCHOR_AS_OF = str(data.get("as_of") or "未标日期")
    except Exception as e:
        print(f"[value_est] ⚠️ 估值锚缺失/损坏（{_ANCHOR_PATH}），回退兜底价：{type(e).__name__}: {e}")


_load_anchor()


def anchor_info() -> tuple[float, str]:
    """(每 1M tokens 人民币价, 锚校准日期)——榜单头注与 doctor 展示用。"""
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
    vals: list[float] = []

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
            vals.append(num)

    for m in _TOKEN_RE.finditer(text):
        if _NEG_CTXT_RE.search(text[max(0, m.start() - 24):m.end() + 24]):
            continue
        raw = _token_amount(m)
        if raw is None:
            continue
        val = raw / 1_000_000.0 * _PRICE_PER_1M
        if val > 0:
            vals.append(val)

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
