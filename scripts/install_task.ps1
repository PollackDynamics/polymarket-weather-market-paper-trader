# Registers the Polymarket US PAPER bot with Windows Task Scheduler (current user, no admin needed).
#  - PolymarketPaperBot          : starts at logon, hidden (pythonw), restarts on failure, below-normal priority
#  - PolymarketPaperBotWatchdog  : every 15 min, restarts the bot + Slack alert if its heartbeat goes stale
param([string]$ProjectDir = (Split-Path -Parent $PSScriptRoot))
$ErrorActionPreference = "Stop"
$TaskName  = "PolymarketPaperBot"
$WatchName = "PolymarketPaperBotWatchdog"
$pyw = Join-Path $ProjectDir ".venv\Scripts\pythonw.exe"
if (-not (Test-Path -LiteralPath $pyw)) { throw "pythonw.exe not found at $pyw" }
$runScript = Join-Path $ProjectDir "run_paper.py"
$hbScript  = Join-Path $ProjectDir "check_heartbeat.py"
$user = "$env:USERDOMAIN\$env:USERNAME"

$principal = New-ScheduledTaskPrincipal -UserId $user -LogonType Interactive -RunLevel Limited

$action  = New-ScheduledTaskAction -Execute "`"$pyw`"" -Argument "`"$runScript`"" -WorkingDirectory $ProjectDir
$trigger = New-ScheduledTaskTrigger -AtLogOn -User $user
$settings = New-ScheduledTaskSettingsSet -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries -StartWhenAvailable `
    -RestartCount 999 -RestartInterval (New-TimeSpan -Minutes 1) -ExecutionTimeLimit ([TimeSpan]::Zero) `
    -MultipleInstances IgnoreNew -Priority 7
Register-ScheduledTask -TaskName $TaskName -Action $action -Trigger $trigger -Settings $settings -Principal $principal `
    -Description "Polymarket US PAPER trading bot (no real orders). Folder: $ProjectDir" -Force | Out-Null

$wAction  = New-ScheduledTaskAction -Execute "`"$pyw`"" -Argument "`"$hbScript`"" -WorkingDirectory $ProjectDir
$wTrigger = New-ScheduledTaskTrigger -Once -At (Get-Date).AddMinutes(5) -RepetitionInterval (New-TimeSpan -Minutes 15)
$wSettings = New-ScheduledTaskSettingsSet -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries -StartWhenAvailable `
    -ExecutionTimeLimit (New-TimeSpan -Minutes 5) -MultipleInstances IgnoreNew -Priority 7
Register-ScheduledTask -TaskName $WatchName -Action $wAction -Trigger $wTrigger -Settings $wSettings -Principal $principal `
    -Description "Watchdog for PolymarketPaperBot (restarts it if the heartbeat is stale)" -Force | Out-Null

$stop = Join-Path $ProjectDir "data\STOP"
if (Test-Path -LiteralPath $stop) { Remove-Item -LiteralPath $stop -Force }
Start-ScheduledTask -TaskName $TaskName
Start-Sleep -Seconds 3
Get-ScheduledTask -TaskName $TaskName, $WatchName | Select-Object TaskName, State | Format-Table -AutoSize
Write-Host "Installed and started. Check status with scripts\status.ps1"
