# Run one NINETY autopilot tick and append its output to runtime\autopilot\log.txt.
# Task Scheduler calls this every 15 minutes (see install-autopilot.ps1).
$ErrorActionPreference = "Continue"
$repo = Split-Path -Parent $PSScriptRoot
Set-Location $repo
$logDir = Join-Path $repo "runtime\autopilot"
New-Item -ItemType Directory -Force $logDir | Out-Null
$log = Join-Path $logDir "log.txt"

# Keep the log small: when it passes 5 MB, keep only the newest half.
if ((Test-Path $log) -and ((Get-Item $log).Length -gt 5MB)) {
    $lines = Get-Content $log
    $lines[([int]($lines.Count / 2))..($lines.Count - 1)] | Set-Content $log -Encoding utf8
}

$python = $env:NINETY_PYTHON
if (-not $python) { $python = "python" }
& $python -X utf8 -m ninety autopilot 2>&1 | Out-File -FilePath $log -Append -Encoding utf8
