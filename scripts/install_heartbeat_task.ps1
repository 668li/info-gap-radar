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
#
# WakeToRun (2026-10-06 时效诊断): 2026-10-05 实测 heartbeat 空窗 36.2h、T0 watch
# 空窗 967min，逐分钟对上 Kernel-Power 睡眠 12.7h + 重启 2.7h——延迟瓶颈第一名是
# 机器睡着，不是抓取代码。-WakeToRun 让网格到点时把机器从睡眠里唤醒（关机/休眠
# 唤不醒，那是硬边界）。验证: powercfg /waketimers 列出新计时器；若硬件/BIOS/电源
# 计划不支持（列表为空或提示不支持），退化方案 = 接受空窗 + 开机即回捞（watch 与
# StartWhenAvailable 补跑均实测能在恢复后 5 分钟内补齐积压），该退化已写入 ADR 0019
# 停机条件口径备注。注意 -WakeToRun 需在注册时生效：改任务请重跑本脚本。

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
    -StartWhenAvailable -WakeToRun `
    -ExecutionTimeLimit (New-TimeSpan -Hours 2) `
    -MultipleInstances IgnoreNew

Register-ScheduledTask -TaskName "InfoGapRadarHeartbeat" `
    -Action $action -Trigger $trigger -Settings $settings -Principal $principal `
    -Description "info-gap-radar heartbeat fallback: every 3h, main-run/quick-scan auto-mode" `
    -Force | Out-Null

$task = Get-ScheduledTask -TaskName "InfoGapRadarHeartbeat"
Write-Host "[install] task registered: $($task.TaskName) state=$($task.State)"
Write-Host "[install] next trigger: $($task.Triggers[0].StartBoundary) (+every 3h)"
Write-Host "[install] WakeToRun: $($task.Settings.WakeToRun) (expect True; 关机/休眠唤不醒属硬件边界)"
Write-Host "[install] wake verify: powercfg /waketimers  （列表为空 = 电源计划/硬件不支持唤醒，走退化方案）"
Write-Host "[install] run log: $repo\reports\heartbeat_task.log"
