"""
info-gap-radar · self_translate — AI 自译机制化（2026-09-30 内化）

背景：DeepSeek 翻译通道 402 欠费后，"AI 自译补 t_translation 翻译缺口"一直是
心跳 agent 的文字契约+临时脚本（_tmp_ai_translate_today.py 已删），每次现场
发挥、无留痕。本模块把当天手工跑通的流程固化为两条命令：

  radar.py self-translate plan  --limit 40 [--days 2]
      → 取近 N 天未翻译的外文标题（新→旧），打印 JSON 数组，agent 逐条翻译
  radar.py self-translate apply --file <json>
      → 回填 {"原文": "中文译文"} 映射进 t_translation（幂等），digest 渲染即吃缓存

纯 stdlib；判中逻辑复用 purify._needs_translate 单点真相。
"""
from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone

from db import PROFILE_DEFAULT
import purify


def plan(conn, limit: int = 40, days: int = 2) -> list[str]:
    """近 N 天未翻译的外文标题（新→旧）。翻译队列只服务近期条目——
    历史存量不在报告窗口里，译了也没人看。"""
    since = (datetime.now(timezone.utc) - timedelta(days=days)).strftime(
        "%Y-%m-%dT%H:%M:%S.%fZ")
    rows = conn.execute(
        """
        SELECT DISTINCT t.title FROM t_topic t
        WHERE t.profile_id = ? AND t.created_at >= ? AND t.deleted = 0
          AND NOT EXISTS (SELECT 1 FROM t_translation tr WHERE tr.src = t.title)
        ORDER BY t.created_at DESC
        """,
        (PROFILE_DEFAULT, since),
    ).fetchall()
    out = [r["title"] for r in rows if purify._needs_translate(r["title"])]
    return out[: max(1, int(limit))]


def apply(conn, pairs: dict[str, str]) -> int:
    """回填译文映射（幂等：已有缓存的原文不覆盖）。返回新写入条数。"""
    clean = {(str(k) or "").strip(): (str(v) or "").strip()
             for k, v in (pairs or {}).items()
             if (str(k) or "").strip() and (str(v) or "").strip()}
    if not clean:
        return 0
    before = conn.execute("SELECT COUNT(*) n FROM t_translation").fetchone()["n"]
    conn.executemany(
        "INSERT OR IGNORE INTO t_translation(src, dst) VALUES(?, ?)",
        list(clean.items()),
    )
    conn.commit()
    after = conn.execute("SELECT COUNT(*) n FROM t_translation").fetchone()["n"]
    return int(after - before)
