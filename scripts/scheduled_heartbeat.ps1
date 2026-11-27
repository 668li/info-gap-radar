# Info-gap-radar system-level heartbeat fallback (scheduled_heartbeat.ps1)
#
# Why: the ZCode host cron does not catch up on missed firings (found 2026-09-28).
# This scheduled task guarantees a floor cadence for the mechanical chain
# (collect -> score -> digest) on this machine. AI-only steps (translation,
# search layer, page-watch triage) remain the ZCode automation's / agent's job.
#
# Mode contract (same as the ZCode automation):
#   radar_heartbeat date != today AND hour >= 8  ->  DAILY MAIN RUN
#       pipeline -> doctor -> enrich-welfare(cross-source, 30) -> digest --search
#       -> scout(ADR 0015/0018 觅食排班, 2026-10-03: 引擎每日自寻源，只入池不转正)
#   otherwise                                    ->  QUICK SCAN
#       scan --respect-interval -> enrich-welfare(cross-source, 15) -> act-inbox
#   (act-inbox, 2026-09-29 P0: parse data/inbox/act_*.txt markers into
#    t_interaction every 3h so a mark costs one emoji, not a CLI session;
#    the main run already covers it inside pipeline step 6.8)
#
# Log: reports/heartbeat_task.log (personal data, git-ignored)

$ErrorActionPreference = "Continue"
$repo = Split-Path -Parent $PSScriptRoot
Set-Location $repo
$env:RADAR_PROXY = "http://127.0.0.1:7897"
# Task-scheduler console defaults to GBK: python stdout with CJK/✓ crashes
# (UnicodeEncodeError 2026-09-28 smoke test) and log lines mojibake without this.
$env:PYTHONIOENCODING = "utf-8"
[Console]::OutputEncoding = [System.Text.Encoding]::UTF8
$log = Join-Path $repo "reports\heartbeat_task.log"

function Log($m) {
    "$(Get-Date -Format 'yyyy-MM-dd HH:mm:ss') $m" |
        Add-Content -Path $log -Encoding UTF8
}

function Run-Step($name, $argList, $tail = 3) {
    $out = & python @argList 2>&1
    $code = $LASTEXITCODE
    $last = ($out | Select-Object -Last $tail) -join " | "
    Log "$name exit=$code :: $last"
    return $code
}

# Mode judgment lives in Python (scheduled_mode.py) - PS 5.1 mangles inline
# multi-line `python -c` (2026-09-28 smoke test). Fallback: quick (conservative).
$mode = (& python "scripts\scheduled_mode.py" 2>$null | Out-String).Trim()
if ($LASTEXITCODE -ne 0 -or -not $mode) {
    Log "mode judgment failed; falling back to QUICK SCAN"
    $mode = "quick"
}

if ($mode -eq "main") {
    Log "=== DAILY MAIN RUN start ==="
    Run-Step "pipeline" @("scripts\radar.py", "pipeline") 2 | Out-Null
    Run-Step "doctor" @("scripts\radar.py", "doctor") 4 | Out-Null
    Run-Step "enrich" @("scripts\radar.py", "enrich-welfare", "--limit", "30") 1 | Out-Null
    Run-Step "digest" @("scripts\radar.py", "digest", "--search") 1 | Out-Null
    # ADR 0015/0018 觅食排班（2026-10-03）：每日一轮 scout——搜索四通道找新域+probe 实证+
    # 候选入池（只入池不转正，转正仍归用户复核）。主动性闭环的落地：引擎自己找源，不再等人喂。
    Run-Step "scout" @("scripts\radar.py", "scout", "--topic", "AI羊毛信息差", "--keywords", "免费额度,学生优惠,内测,白嫖,羊毛,免费试用") 3 | Out-Null
    Log "=== DAILY MAIN RUN end ==="
}
else {
    Log "--- QUICK SCAN start ---"
    Run-Step "scan" @("scripts\radar.py", "scan", "--respect-interval") 1 | Out-Null
    Run-Step "enrich" @("scripts\radar.py", "enrich-welfare", "--limit", "15") 1 | Out-Null
    Run-Step "act-inbox" @("scripts\radar.py", "act-inbox") 1 | Out-Null
    Log "--- QUICK SCAN end ---"
}
