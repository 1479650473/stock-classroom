# register_db_tasks.ps1 - register/repair the DB-maintenance tasks.
# Usage: powershell -ExecutionPolicy Bypass -File scripts\db_maintenance\register_db_tasks.ps1
#
# Tasks:
#   StockClassroom-NoticeSync   daily 18:20          -> scripts\notice_sync.bat
#   StockClassroom-DeriveDaily  daily 20:50          -> scripts\derive_daily.bat   (limit_event 当年增量, ~10s)
#   StockClassroom-DeriveWeekly Friday 20:30         -> scripts\derive_weekly.bat  (st_history + 全量 limit_event, ~2-4min)
#   StockClassroom-DBWeekly     Friday 21:30         -> scripts\db_maintenance\weekly_health.bat
#
# Ordering rationale (Friday): DailyUpdate starts 17:00 and usually finishes by ~20:00;
# DeriveWeekly 20:30 -> DeriveDaily 20:50 -> DBWeekly 21:30, so the weekly report sees
# freshly derived tables. weekly_health also reports "pipeline still running" as WARN,
# so an overrun degrades gracefully instead of producing a false FAIL.
# Idempotent: Register-ScheduledTask -Force.
$ErrorActionPreference = 'Stop'

$dbDir = $PSScriptRoot
$scriptsDir = Split-Path -Parent $dbDir
$root = Split-Path -Parent $scriptsDir

function Register-One {
    param($Name, $Bat, $Trigger, $Hours, $RestartCount)

    if (-not (Test-Path $Bat)) { throw "not found: $Bat" }
    $action = New-ScheduledTaskAction -Execute $Bat -WorkingDirectory $root
    $settings = New-ScheduledTaskSettingsSet `
        -StartWhenAvailable `
        -AllowStartIfOnBatteries `
        -DontStopIfGoingOnBatteries `
        -ExecutionTimeLimit (New-TimeSpan -Hours $Hours) `
        -MultipleInstances IgnoreNew `
        -RestartCount $RestartCount -RestartInterval (New-TimeSpan -Minutes 10)
    Register-ScheduledTask -TaskName $Name -Action $action -Trigger $Trigger `
        -Settings $settings -Force | Out-Null
    Write-Host "Registered task $Name"
    Write-Host "  action: $Bat"
}

Register-One -Name 'StockClassroom-NoticeSync' `
    -Bat (Join-Path $scriptsDir 'notice_sync.bat') `
    -Trigger (New-ScheduledTaskTrigger -Daily -At '18:20') `
    -Hours 1 -RestartCount 2

Register-One -Name 'StockClassroom-DeriveDaily' `
    -Bat (Join-Path $scriptsDir 'derive_daily.bat') `
    -Trigger (New-ScheduledTaskTrigger -Daily -At '20:50') `
    -Hours 1 -RestartCount 2

Register-One -Name 'StockClassroom-DeriveWeekly' `
    -Bat (Join-Path $scriptsDir 'derive_weekly.bat') `
    -Trigger (New-ScheduledTaskTrigger -Weekly -DaysOfWeek Friday -At '20:30') `
    -Hours 2 -RestartCount 1

Register-One -Name 'StockClassroom-DBWeekly' `
    -Bat (Join-Path $dbDir 'weekly_health.bat') `
    -Trigger (New-ScheduledTaskTrigger -Weekly -DaysOfWeek Friday -At '21:30') `
    -Hours 2 -RestartCount 1

Write-Host ''
Get-ScheduledTask -TaskName 'StockClassroom-*' |
    Select-Object TaskName, State |
    Format-Table -AutoSize
