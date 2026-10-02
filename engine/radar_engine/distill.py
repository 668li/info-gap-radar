"""
radar_engine.distill —— 四要素蒸馏器（profile 驱动）

领域语义全部来自 profile.distill.fields（引擎只管"怎么抽"，"抽什么意思"在
profile）。v1 抽法：

  what     = 清洗后的标题（去信源后缀/广告尾巴）
  how      = 摘要/标题里第一个含"动作语境"的短语（profile.fields.how.action_words）
  amount   = profile.fields.amount.unit_pattern 的正则捕获（第一个命中）
  deadline = 日期语境正则（截止/deadline/至 + 日期），多格式归一 YYYY-MM-DD

诚实边界：how 抽不到就是 None——**不硬造**（主仓"不硬造✅"同款纪律）。
四要素空置是如实呈现，留给富化/核验层补（ADR 0005 的路），引擎不猜。
"""
from __future__ import annotations

import re
from datetime import datetime, timedelta, timezone

from .profile import distill_fields

_TITLE_TAIL_RE = re.compile(r"[-–—|｜]\s*[^-–—|｜]{1,18}$")
_HTML_TAG_RE = re.compile(r"<[^>]+>")
_ENTITY_RE = re.compile(r"&(amp|lt|gt|quot|nbsp|#\d+);?")
_DATE_RE = re.compile(
    r"(?P<y>\d{4})[-/年.](?P<m>\d{1,2})[-/月.](?P<d>\d{1,2})日?"
    r"|(?:(?P<mo>\d{1,2})月(?P<dy>\d{1,2})日)")
_DEADLINE_CTX_RE = re.compile(
    r"(截止|deadline|apply\s+by|申报|截至|最后.{0,3}日|before)",
    re.I)
_DEADLINE_LOOKAHEAD_DAYS = 400    # 超前视为误抽（年份幻觉防线，ADR 0013 同款）
_DEADLINE_SPAN = 40               # 日期 span 与语境 span 的最大字符距离


def clean_title(title: str) -> str:
    """去尾部信源后缀（GNews 条目带「 - 媒体名」尾巴）。"""
    return _TITLE_TAIL_RE.sub("", (title or "").strip()).strip()


class FourElementDistiller:
    """profile.distill.fields 驱动。返回 item["extract"] = {what,how,amount,deadline}。

    每字段：(值, 证据片段) 或 (None, None)。空值如实，不硬造。
    """

    def __init__(self, profile: dict):
        self._fields = distill_fields(profile)
        amount = self._fields.get("amount", {})
        self._amount_re = re.compile(amount.get("unit_pattern")
                                     or r"[\d,，]+(?:\.\d+)?\s*(?:万|亿)?\s*(?:元|美元|名|个|项|人|份)")
        self._action_words = tuple(
            self._fields.get("how", {}).get("action_words")
            or ("申请", "报名", "提交", "投递", "领取", "注册", "apply", "register", "submit"))
        self._deadline_labels = tuple(
            self._fields.get("deadline", {}).get("ctx_words")
            or ("截止", "deadline", "截至", "申报", "报名"))
        self._now = datetime.now(timezone.utc)

    def extract(self, item: dict) -> dict:
        title = item.get("title") or ""
        # GNews 等 feed 的 summary 可能带原始 HTML（<a href> 锚污染 how 字段，
        # 2026-10-02 真数据验收教训）：蒸馏前先净化。
        summary = _ENTITY_RE.sub(" ", _HTML_TAG_RE.sub(" ", item.get("summary") or ""))
        title = _ENTITY_RE.sub(" ", _HTML_TAG_RE.sub(" ", title))
        blob = f"{title}\n{summary}"
        what = clean_title(title) or None
        how = self._extract_how(summary or title)
        amount, amount_ev = self._extract_amount(blob)
        deadline, deadline_ev = self._extract_deadline(blob)
        return {
            "what": {"value": what, "evidence": title[:80]},
            "how": {"value": how, "evidence": (summary or title)[:80] if how else None},
            "amount": {"value": amount, "evidence": amount_ev},
            "deadline": {"value": deadline, "evidence": deadline_ev},
        }

    # ---- how：第一个含动作语境的片段（≤60 字）----
    def _extract_how(self, text: str) -> str | None:
        for seg in re.split(r"[;；\n。]", text or ""):
            seg = seg.strip()
            if seg and any(w in seg.lower() for w in self._action_words):
                return seg[:60]
        return None

    # ---- amount：unit_pattern 第一个捕获 ----
    def _extract_amount(self, blob: str) -> tuple[str | None, str | None]:
        m = self._amount_re.search(blob)
        return (m.group().strip(), m.group().strip()) if m else (None, None)

    # ---- deadline：日期在**全文上找 span**（不切窗口——窗口截断曾把
    #      2026-10-20 切成 2026-10-2，首轮测试教训），再挑距语境 span 最近的 ----
    def _extract_deadline(self, blob: str) -> tuple[str | None, str | None]:
        dates = [(dm.start(), dm.end(), dm) for dm in _DATE_RE.finditer(blob)]
        if not dates:
            return None, None
        for cm in _DEADLINE_CTX_RE.finditer(blob):
            best = None
            for d0, d1, dm in dates:
                dist = 0 if (d0 >= cm.start() and d1 <= cm.end()) else \
                    min(abs(d0 - cm.end()), abs(cm.start() - d1))
                if dist <= _DEADLINE_SPAN and (best is None or dist < best[0]):
                    best = (dist, d0, d1, dm)
            if best:
                iso = self._to_iso(best[3])
                if iso and self._plausible(iso):
                    ctx_lo = max(0, min(best[1], cm.start()) - 10)
                    ctx_hi = min(len(blob), max(best[2], cm.end()) + 10)
                    return iso, blob[ctx_lo:ctx_hi].strip()[:80]
        return None, None

    @staticmethod
    def _to_iso(m: re.Match) -> str | None:
        try:
            if m.group("y"):
                return f"{int(m.group('y')):04d}-{int(m.group('m')):02d}-{int(m.group('d')):02d}"
            # 相对年份：取当前年，若已过则 +1（「3月1日截止」在 10 月=明年）。
            # 两侧都用 naive datetime（2026-10-02 教训：aware/naive 混比=TypeError
            # 被上层 except 吞掉 → 相对日期永远抽空）。
            now = datetime.now()
            year = now.year
            iso = f"{year}-{int(m.group('mo')):02d}-{int(m.group('dy')):02d}"
            if datetime.strptime(iso, "%Y-%m-%d") < now - timedelta(days=1):
                iso = f"{year + 1}-{int(m.group('mo')):02d}-{int(m.group('dy')):02d}"
            return iso
        except (TypeError, ValueError):
            return None

    def _plausible(self, iso: str) -> bool:
        try:
            dt = datetime.strptime(iso, "%Y-%m-%d").replace(tzinfo=timezone.utc)
        except ValueError:
            return False
        return abs((dt - self._now).days) <= _DEADLINE_LOOKAHEAD_DAYS
