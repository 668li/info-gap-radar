# Register the "InfoGapRadarHeartbeat" scheduled task (current user, no admin needed)
#
# Usage:  powershell -NoProfile -ExecutionPolicy Bypass -File scripts\install_heartbeat_task.ps1
# Uninstall:  Unregister-ScheduledTask -TaskName InfoGapRadarHeartbeat -Confirm:$false
#
# Trigger: every 3 hours starting 08:30, StartWhenAvailable so missed firings
# run as soon as possible (the lesson from ZCode host cron not catching up,
# 2026-09-28). Main-run vs quick-scan mode is judged inside scheduled_heartbeat.ps1.
#
# Battery / non-interactive (2026-09-28 W3): the heartbeat is the cadence floor —
# it must fire on battery and on the lock screen too (defaults would skip both:
# no -AllowStartIfOnBatteries => skip on battery; default principal => logon-only).
# S4U = run whether user is logged on or not, no password stored, limited rights.
# PYTHONIOENCODING: task console defaults to GBK and python CJK output crashed
# (UnicodeEncodeError 2026-09-28 smoke test); scheduled_heartbeat.ps1 enforces
# it at runtime, set here as well for anything spawned from this session.

$env:PYTHONIOENCODING = "utf-8"

$repo = Split-Path -Parent $PSScriptRoot
$runner = Join-Path $PSScriptRoot "scheduled_heartbeat.ps1"

$action = New-ScheduledTaskAction -Execute "powershell.exe" `
    -Argument "-NoProfile -ExecutionPolicy Bypass -File `"$runner`""
$trigger = New-ScheduledTaskTrigger -Once -At "08:30" `
    -RepetitionInterval (New-TimeSpan -Hours 3) `
    -RepetitionDuration (New-TimeSpan -Days 3650)
$principal = New-ScheduledTaskPrincipal -UserId "$env:USERDOMAIN\$env:USERNAME" `
    -LogonType S4U -RunLevel Limited
$settings = New-ScheduledTaskSettingsSet `
    -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries `
    -StartWhenAvailable `
    -ExecutionTimeLimit (New-TimeSpan -Hours 2) `
    -MultipleInstances IgnoreNew

Register-ScheduledTask -TaskName "InfoGapRadarHeartbeat" `
    -Action $action -Trigger $trigger -Settings $settings -Principal $principal `
    -Description "info-gap-radar heartbeat fallback: every 3h, main-run/quick-scan auto-mode" `
    -Force | Out-Null

$task = Get-ScheduledTask -TaskName "InfoGapRadarHeartbeat"
Write-Host "[install] task registered: $($task.TaskName) state=$($task.State)"
Write-Host "[install] next trigger: $($task.Triggers[0].StartBoundary) (+every 3h)"
Write-Host "[install] run log: $repo\reports\heartbeat_task.log"
