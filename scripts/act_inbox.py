"""
info-gap-radar · act 动作收件箱（2026-09-29 P0 act 破零装置）

判决来源（2026-09-29 三镜头对抗审查会合点）：act=0 是唯一硬指标的零；
探索证实 --did 在全量榜时代是死链（generate_ledger 不写 digest_history、
渲染把 topic id 当 --did 序号传）。本模块把「看完榜 → 记一笔」的摩擦降到
改一个文本文件：

  digest 生成时同步产出 data/inbox/act_<日期>.txt，每行一条主榜条目：
      #<topic_id> | <标题> | <状态>
  用户在要标记的行行首加一个 emoji 即完成记账：
      ✅ = act（真实薅到了，最强正信号）
      ❌ = dismiss（划走/无关，负信号）
      💾 = save（收藏，正信号）
  心跳（pipeline 6.8 步 / radar.py act-inbox 手动）扫描解析落库 t_interaction。
  幂等：reason=inbox:<文件名>:<event>:<topic_id> 先查重，同一行重复扫描不重复
  计分；文件保留可继续编辑，超过 7 天的旧收件箱由 write_inbox 清理。

纯 stdlib；宪法约束（README 非目标）：markdown/文件是唯一界面——无 Web UI、
无端口监听、无自定义协议注册。
"""
from __future__ import annotations

import re
from datetime import datetime, timedelta, timezone
from pathlib import Path

import db
from db import PROFILE_DEFAULT

ROOT = Path(__file__).resolve().parent.parent
INBOX_DIR = ROOT / "data" / "inbox"
DONE_DIR = INBOX_DIR / "done"
INBOX_RETENTION_DAYS = 7

# 行首标记 → 事件类型（interaction.EVENT_TYPES 的子集，全部有奖励语义）
MARK_EVENTS = {"✅": "act", "❌": "dismiss", "💾": "save"}

_TOPIC_ID_RE = re.compile(r"#(\d+)")

_CN_TZ = timezone(timedelta(hours=8))


def _local_date() -> str:
    return datetime.now(_CN_TZ).strftime("%Y-%m-%d")


def inbox_path(date_str: str) -> Path:
    return INBOX_DIR / f"act_{date_str}.txt"


def write_inbox(date_str: str, rows: list[dict]) -> int:
    """生成/覆盖当日动作收件箱。rows = 主榜条目（dict，含 id/title_zh/title/_mark）。

    覆盖语义：当日文件以最新一次 digest 为准（榜单会变，收件箱跟随榜面）；
    已打的标记若指向仍在上榜的条目会随新文件保留下来吗？——不会，新文件从
    全未标记开始。这是有意的：标记应当「看完当期榜就打」，跨天未标记的条目
    已经随榜单轮换失去意义；已落库的记账在 t_interaction 里，不依赖文件。
    """
    INBOX_DIR.mkdir(parents=True, exist_ok=True)
    _cleanup_old_inboxes()
    lines = [
        "📌 act 动作收件箱（2026-09-29 P0）：看完榜，在要标记的行「行首」加一个 emoji 即完成记账。",
        "   标记说明：行首加 ✅=真实薅到了(act)、❌=划走/无关(dismiss)、💾=收藏(save)；不加标记的行会被忽略。",
        "   使用方式：不用保存成别的格式、不用跑命令——心跳每 3 小时自动解析（也可手动：python scripts/radar.py act-inbox）。",
        "",
    ]
    for t in rows:
        name = str(t.get("title_zh") or t.get("title") or "").replace("\n", " ").strip()
        lines.append(f"#{t['id']} | {name[:60]} | {t.get('_mark') or ''}")
    path = inbox_path(date_str)
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return len(rows)


def _cleanup_old_inboxes() -> int:
    """删除超过保留期的旧收件箱（文件名内嵌日期；已落库的记账不依赖文件存在）。"""
    n = 0
    cutoff = datetime.now(_CN_TZ) - timedelta(days=INBOX_RETENTION_DAYS)
    if not INBOX_DIR.exists():
        return 0
    for p in INBOX_DIR.glob("act_*.txt"):
        m = re.match(r"act_(\d{4}-\d{2}-\d{2})\.txt$", p.name)
        if not m:
            continue
        try:
            d = datetime.strptime(m.group(1), "%Y-%m-%d").replace(tzinfo=_CN_TZ)
        except ValueError:
            continue
        if d < cutoff:
            p.unlink(missing_ok=True)
            n += 1
    return n


def parse_inbox(conn=None) -> dict:
    """扫描 data/inbox/act_*.txt，把行首标记幂等落库 t_interaction。

    幂等机制：每条记账写 reason=inbox:<文件stem>:<event>:<topic_id>，落库前
    按 reason 查重——同一行重复扫描、心跳与手动并发，都只记一次。解析不了
    的标记行（topic 不存在/行格式坏）计入 bad 不中断，等用户修行或文件轮换。
    """
    import interaction  # lazy：与 db 同目录，防环与测试重定向

    own = conn is None
    if own:
        conn = db.get_connection()
    stats = {"files": 0, "marked": 0, "recorded": 0, "dup_skipped": 0, "bad": 0}
    try:
        if not INBOX_DIR.exists():
            return stats
        for path in sorted(INBOX_DIR.glob("act_*.txt")):
            stats["files"] += 1
            stem = path.stem
            try:
                text = path.read_text(encoding="utf-8")
            except OSError:
                continue
            for raw in text.splitlines():
                line = raw.strip()
                if not line or line[0] not in MARK_EVENTS:
                    continue
                stats["marked"] += 1
                event = MARK_EVENTS[line[0]]
                m = _TOPIC_ID_RE.search(line[1:])
                if not m:
                    stats["bad"] += 1
                    continue
                tid = int(m.group(1))
                reason = f"inbox:{stem}:{event}:{tid}"
                dup = conn.execute(
                    "SELECT 1 FROM t_interaction WHERE reason=? AND event_type=? LIMIT 1",
                    (reason, event),
                ).fetchone()
                if dup:
                    stats["dup_skipped"] += 1
                    continue
                try:
                    interaction.record_event(conn, tid, event, reason=reason)
                    stats["recorded"] += 1
                except ValueError:
                    stats["bad"] += 1
        if own:
            conn.commit()
        return stats
    finally:
        if own:
            conn.close()


if __name__ == "__main__":
    db.force_utf8_stdio()
    s = parse_inbox()
    print(f"[act-inbox] 文件 {s['files']} · 标记 {s['marked']} · 新记 {s['recorded']}"
          f" · 重复跳过 {s['dup_skipped']} · 乱行 {s['bad']}")
