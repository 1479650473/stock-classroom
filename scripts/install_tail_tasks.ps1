$ErrorActionPreference = "Stop"
$root = Split-Path -Parent $PSScriptRoot
$vbsTail = Join-Path $PSScriptRoot "run_tail_refresh_hidden.vbs"
$vbsDaily = Join-Path $PSScriptRoot "run_update_daily_hidden.vbs"

$action = New-ScheduledTaskAction -Execute "wscript.exe" -Argument ('"' + $vbsTail + '"')
$trigger = New-ScheduledTaskTrigger -Daily -At 21:45
$principal = New-ScheduledTaskPrincipal -UserId $env:USERNAME -LogonType Interactive -RunLevel Limited
$settings = New-ScheduledTaskSettingsSet -ExecutionTimeLimit (New-TimeSpan -Hours 2) -MultipleInstances IgnoreNew -StartWhenAvailable
Register-ScheduledTask -TaskName "StockClassroom-TailRefresh" -Action $action -Trigger $trigger -Principal $principal -Settings $settings -Force | Out-Null
Write-Host "TailRefresh registered ->" $vbsTail

$newAction = New-ScheduledTaskAction -Execute "wscript.exe" -Argument ('"' + $vbsDaily + '"')
Set-ScheduledTask -TaskName "StockClassroom-DailyUpdate" -Action $newAction | Out-Null
Write-Host "DailyUpdate action ->" $vbsDaily