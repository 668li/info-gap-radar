# Register the "InfoGapRadarWatch" scheduled task (T0 minute layer, ADR 0019)
#
# Usage:  powershell -NoProfile -ExecutionPolicy Bypass -File scripts\install_watch_task.ps1
# Uninstall:  schtasks /delete /tn InfoGapRadarWatch /f
# Run once now:  schtasks /run /tn InfoGapRadarWatch
#
# Trigger: every 2 minutes (the per-source minimum interval in scripts/tg_watch.py).
# 2 minutes is well inside the scheduler's documented 1-minute floor and keeps the
# whole round in the low seconds of wall clock. This task runs ALONGSIDE the 3h
# InfoGapRadarHeartbeat, not instead of it: heartbeat keeps the full pipeline
# (entity/score/judge/digest), watch only keeps the T0 channels fresh.
#
# WHY schtasks and not Register-ScheduledTask (measured 2026-10-04):
# the cmdlet form with -LogonType S4U (run whether the user is logged on or not)
# fails with "Access denied / 0x80070005" without an elevated shell. `schtasks
# /create /ru <current user>` registers an interactive-logon task with no admin
# rights, which is the right trade here: the machine is a single-user desktop and
# a locked session still counts as logged on, so the minute layer keeps running.
# If you want it to survive logoff, re-register from an elevated shell using the
# cmdlet form (see the S4U variant at the bottom).
#
# WakeToRun (2026-10-06 时效诊断): 2026-10-05 T0 watch 空窗 967min，逐分钟对上
# Kernel-Power 睡眠 12.7h + 重启 2.7h——分钟层稳态达标（中位 1.0min）但只在机器
# 醒着时成立。schtasks CLI 没有 wake 开关，注册成功后用 Set-ScheduledTask 补上。
# 注意：本任务每 2 分钟触发，WakeToRun 生效后 = 睡眠即被唤醒，等效「不睡眠」；
# 若你想让机器夜间真正睡着，用 -NoWake 只给 3h 心跳（InfoGapRadarHeartbeat）留
# 唤醒，接受 T0 夜间空窗 + 开机即回捞（实测 5 分钟内补齐 425 条积压，ADR 0019）。
# 验证: powercfg /waketimers；列表为空 = 电源计划/硬件不支持唤醒，同走退化方案。
param([switch]$NoWake)

$ErrorActionPreference = "Continue"
$env:PYTHONIOENCODING = "utf-8"

$runner = Join-Path $PSScriptRoot "scheduled_watch.ps1"

Write-Host "[install] registering InfoGapRadarWatch via schtasks (no elevation needed)"
$tr = 'powershell.exe -NoProfile -ExecutionPolicy Bypass -File "' + $runner + '"'
schtasks /create /tn "InfoGapRadarWatch" /tr $tr /sc minute /mo 2 /f /ru $env:USERNAME
if ($LASTEXITCODE -ne 0) {
    Write-Host "[install] schtasks failed; retrying with the elevated cmdlet form."
    Write-Host "[install] run this from an Administrator shell:"
    $action = New-ScheduledTaskAction -Execute "powershell.exe" `
        -Argument "-NoProfile -ExecutionPolicy Bypass -File `"$runner`""
    $trigger = New-ScheduledTaskTrigger -Once -At (Get-Date).AddMinutes(1) `
        -RepetitionInterval (New-TimeSpan -Minutes 2) `
        -RepetitionDuration (New-TimeSpan -Days 3650)
    $principal = New-ScheduledTaskPrincipal -UserId "$env:USERDOMAIN\$env:USERNAME" `
        -LogonType S4U -RunLevel Limited
    $settings = New-ScheduledTaskSettingsSet `
        -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries `
        -StartWhenAvailable -WakeToRun `
        -ExecutionTimeLimit (New-TimeSpan -Minutes 10) `
        -MultipleInstances IgnoreNew
    Register-ScheduledTask -TaskName "InfoGapRadarWatch" `
        -Action $action -Trigger $trigger -Settings $settings -Principal $principal `
        -Description "info-gap-radar T0 minute layer (ADR 0019)" -Force | Out-Null
}
elseif (-not $NoWake) {
    # schtasks /create 没有 wake/missed-run 开关：注册成功后改 Settings 补齐。
    # （2026-10-06 时效诊断：schtasks 分支是实际生效路径，S4U 提权分支基本走不到；
    #   实测现状 WakeToRun=False 且 StartWhenAvailable=False——错过的轮次不会被补跑。）
    try {
        $t0 = Get-ScheduledTask -TaskName "InfoGapRadarWatch" -ErrorAction Stop
        $t0.Settings.WakeToRun = $true
        $t0.Settings.StartWhenAvailable = $true
        Set-ScheduledTask -InputObject $t0 | Out-Null
    }
    catch {
        Write-Host "[install] WakeToRun/StartWhenAvailable set failed (可在管理员 shell 重跑本脚本): $_"
    }
}

$t = Get-ScheduledTask -TaskName "InfoGapRadarWatch" -ErrorAction SilentlyContinue
if ($t) {
    Write-Host "[install] task registered: $($t.TaskName) state=$($t.State)"
    Write-Host "[install] next trigger: $((Get-ScheduledTaskInfo -TaskName 'InfoGapRadarWatch').NextRunTime)"
    Write-Host "[install] interval: $($t.Triggers[0].Repetition.Interval) (expect PT2M)"
    Write-Host "[install] WakeToRun: $($t.Settings.WakeToRun) (expect True unless -NoWake)"
    Write-Host "[install] wake verify: powercfg /waketimers （列表为空 = 不支持唤醒，走开机回捞退化方案）"
}
else {
    Write-Host "[install] FAILED: task not found after registration"
}
Write-Host "[install] run log: reports\watch_task.log"