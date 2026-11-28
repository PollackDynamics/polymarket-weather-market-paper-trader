# Stops the paper bot cleanly. It stays stopped (watchdog and logon start are suppressed) until start_bot.ps1.
$ProjectDir = Split-Path -Parent $PSScriptRoot
New-Item -ItemType File -Force -Path (Join-Path $ProjectDir "data\STOP") | Out-Null
$hbPath = Join-Path $ProjectDir "data\heartbeat.json"
$botPid = $null
if (Test-Path -LiteralPath $hbPath) { $botPid = (Get-Content -LiteralPath $hbPath -Raw | ConvertFrom-Json).pid }
for ($i = 0; $i -lt 40; $i++) {
    if (-not $botPid -or -not (Get-Process -Id $botPid -ErrorAction SilentlyContinue)) { break }
    Start-Sleep -Seconds 1
}
$p = if ($botPid) { Get-Process -Id $botPid -ErrorAction SilentlyContinue }
if ($p -and $p.ProcessName -like "python*") { Stop-Process -Id $botPid -Force; Write-Host "Force-stopped pid $botPid" }
Stop-ScheduledTask -TaskName "PolymarketPaperBot" -ErrorAction SilentlyContinue
Write-Host "Paper bot stopped (data\STOP flag set). Run scripts\start_bot.ps1 to start again."
