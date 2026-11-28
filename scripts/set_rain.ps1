# Switch the rain sleeves (series 582: LAX/SFO/PHL R1+R2, NYC/Midway R1; no Miami) on or off, then restart the paper bot.
#   powershell -ExecutionPolicy Bypass -File "scripts\set_rain.ps1" off
#   powershell -ExecutionPolicy Bypass -File "scripts\set_rain.ps1" on
# Open rain positions are kept and still settle when off; only new rain entries stop.
param([Parameter(Mandatory=$true)][ValidateSet("on","off")][string]$State)
$ProjectDir = Split-Path -Parent $PSScriptRoot
$cfg = Join-Path $ProjectDir "config.toml"
$val = if ($State -eq "on") { "true" } else { "false" }
$text = Get-Content -LiteralPath $cfg -Raw
$new = [regex]::Replace($text, '(?m)^rain_enabled\s*=\s*(true|false)', "rain_enabled = $val")
if ($new -eq $text -and $text -notmatch "(?m)^rain_enabled = $val") { throw "rain_enabled line not found in config.toml" }
[IO.File]::WriteAllText($cfg, $new)
Write-Host "config.toml: rain_enabled = $val"
& (Join-Path $PSScriptRoot "stop_bot.ps1")
& (Join-Path $PSScriptRoot "start_bot.ps1")
