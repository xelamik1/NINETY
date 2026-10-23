# Install the NINETY autopilot as a Windows scheduled task (every 15 minutes, as you, while you're logged on).
# Run once:   powershell -ExecutionPolicy Bypass -File .\tools\install-autopilot.ps1
# Remove:     powershell -ExecutionPolicy Bypass -File .\tools\uninstall-autopilot.ps1
# Optional:   add -WakeToRun to let Windows wake the PC from sleep for each run.
param([switch]$WakeToRun)

$ErrorActionPreference = "Stop"
$taskName = "NINETY autopilot"
$repo = Split-Path -Parent $PSScriptRoot
$runner = Join-Path $PSScriptRoot "autopilot-run.ps1"

$python = (Get-Command python -ErrorAction SilentlyContinue).Source
if (-not $python) { throw "Python was not found on PATH. Install Python 3.11+ first." }
[Environment]::SetEnvironmentVariable("NINETY_PYTHON", $python, "User")

foreach ($name in "NINETY_SECRET_FILE", "NINETY_STORE") {
    if (-not [Environment]::GetEnvironmentVariable($name, "User")) {
        Write-Warning "$name is not set. Run tools\setup-secrets.ps1 first, or the autopilot will use the local test brain."
    }
}

# wscript + a tiny .vbs launcher: no window flashes every 15 minutes (powershell -WindowStyle Hidden still flashes)
$launcher = Join-Path $PSScriptRoot "autopilot-hidden.vbs"
$action = New-ScheduledTaskAction -Execute "wscript.exe" -Argument "`"$launcher`"" -WorkingDirectory $repo
$trigger = New-ScheduledTaskTrigger -Once -At (Get-Date).AddMinutes(1) `
    -RepetitionInterval (New-TimeSpan -Minutes 15) -RepetitionDuration (New-TimeSpan -Days 3650)
$settings = New-ScheduledTaskSettingsSet -StartWhenAvailable -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries `
    -MultipleInstances IgnoreNew -ExecutionTimeLimit (New-TimeSpan -Minutes 25) -WakeToRun:$WakeToRun
$principal = New-ScheduledTaskPrincipal -UserId "$env:USERDOMAIN\$env:USERNAME" -LogonType Interactive -RunLevel Limited

Register-ScheduledTask -TaskName $taskName -Action $action -Trigger $trigger -Settings $settings `
    -Principal $principal -Description "NINETY: pulls games, injuries, prices; freezes forecasts; settles results. Safe to repeat." -Force | Out-Null

Write-Host "Installed '$taskName': runs every 15 minutes while you're logged on."
Write-Host "Log: $repo\runtime\autopilot\log.txt"
Write-Host "See what's due now without changing anything:  python -m ninety autopilot --dry-run"
