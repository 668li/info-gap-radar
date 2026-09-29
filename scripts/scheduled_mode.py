#!/usr/bin/env python3
"""scheduled_heartbeat.ps1 的模式判定（2026-09-28）：stdout 打印 main 或 quick。

main = 今天尚未跑过主跑（radar_heartbeat 日期 != 本地今天）且本地时间 >= 08:00；
否则 quick。放 Python 而非 PowerShell 内联：PS 5.1 向 `python -c` 传多行字符串
会弄坏内嵌引号（冒烟实测判定失败回退 quick，2026-09-28）。
"""
import sys
from datetime import datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from db import get_connection, force_utf8_stdio  # noqa: E402

force_utf8_stdio()  # 计划任务 GBK 控制台兜底：print 非 ASCII 不崩（2026-09-28）
conn = get_connection()
row = conn.execute(
    "SELECT config_value FROM t_runtime_config WHERE config_key='radar_heartbeat'"
).fetchone()
hb_day = (row["config_value"] or "")[:10] if row else ""
now = datetime.now()
print("main" if (hb_day != now.strftime("%Y-%m-%d") and now.hour >= 8) else "quick")
