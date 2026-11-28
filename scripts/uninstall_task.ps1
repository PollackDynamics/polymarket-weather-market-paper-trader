# Stops the paper bot and removes both scheduled tasks. Data, logs and reports are kept.
$ErrorActionPreference = "Continue"
& (Join-Path $PSScriptRoot "stop_bot.ps1")
foreach ($t in "PolymarketPaperBot", "PolymarketPaperBotWatchdog") {
    if (Get-ScheduledTask -TaskName $t -ErrorAction SilentlyContinue) {
        Unregister-ScheduledTask -TaskName $t -Confirm:$false
        Write-Host "Removed task $t"
    }
}
