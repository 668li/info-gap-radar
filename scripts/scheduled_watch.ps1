# Info-gap-radar T0 minute layer (ADR 0019)
#
# Why: measured arrival latency of Telegram-sourced wool was 2.9h == exactly one
# 3h heartbeat period, i.e. the cadence was the bottleneck, not the protocol.
# This runner is the T0 counterpart of scheduled_heartbeat.ps1 (which stays 3h).
#
# Design: no resident daemon. Windows Task Scheduler accepts a 1-minute minimum
# repetition interval (official RepetitionPattern.Interval: "the minimum time
# allowed is 1 minute"; schtasks /sc minute /mo 1 accepts 1-1439), so we wake up
# every few minutes, run one short incremental round, and exit. Crash-self-healing
# and no new long-lived process to babysit.
#
# The round itself is idempotent and cheap: fetcher.crawl_source reuses the
# existing watermark (t_fetch_watermark) so a run with nothing new does no writes,
# and per-source interval + exponential failure backoff live in scripts/tg_watch.py.

$ErrorActionPreference = "Continue"
$repo = Split-Path -Parent $PSScriptRoot
Set-Location $repo
$env:RADAR_PROXY = "http://127.0.0.1:7897"
# Task-scheduler console defaults to GBK: python stdout with CJK/unicode crashes
# (same UnicodeEncodeError class of bug as the 3h heartbeat, 2026-09-28).
$env:PYTHONIOENCODING = "utf-8"
[Console]::OutputEncoding = [System.Text.Encoding]::UTF8
$log = Join-Path $repo "reports\watch_task.log"

$out = & python "scripts\radar.py" "watch" 2>&1
$code = $LASTEXITCODE
$tail = ($out | Select-Object -Last 3) -join " | "
"$(Get-Date -Format 'yyyy-MM-dd HH:mm:ss') watch exit=$code :: $tail" |
    Add-Content -Path $log -Encoding UTF8