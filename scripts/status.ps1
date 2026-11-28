# Shows scheduled task state, heartbeat (incl. METAR running max and per-city rain status), the paper book (equity/positions/halt) and the last log lines.
$ProjectDir = Split-Path -Parent $PSScriptRoot
Get-ScheduledTask -TaskName "PolymarketPaperBot", "PolymarketPaperBotWatchdog" -ErrorAction SilentlyContinue |
    ForEach-Object { $i = $_ | Get-ScheduledTaskInfo; [pscustomobject]@{Task=$_.TaskName; State=$_.State; LastRun=$i.LastRunTime; LastResult=$i.LastTaskResult} } |
    Format-Table -AutoSize
& (Join-Path $ProjectDir ".venv\Scripts\python.exe") (Join-Path $ProjectDir "run_paper.py") --status
Write-Host "`n--- last 15 log lines (logs\bot.log) ---"
Get-Content -LiteralPath (Join-Path $ProjectDir "logs\bot.log") -Tail 15 -ErrorAction SilentlyContinue
