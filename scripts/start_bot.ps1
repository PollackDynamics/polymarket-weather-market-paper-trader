# Clears the STOP flag and starts the paper bot via Task Scheduler.
$ProjectDir = Split-Path -Parent $PSScriptRoot
$stop = Join-Path $ProjectDir "data\STOP"
if (Test-Path -LiteralPath $stop) { Remove-Item -LiteralPath $stop -Force }
Start-ScheduledTask -TaskName "PolymarketPaperBot"
Write-Host "Start requested. Check with scripts\status.ps1 in ~1 minute."
