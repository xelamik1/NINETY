# Remove the NINETY autopilot scheduled task. Your data and settings are not touched.
$taskName = "NINETY autopilot"
if (Get-ScheduledTask -TaskName $taskName -ErrorAction SilentlyContinue) {
    Unregister-ScheduledTask -TaskName $taskName -Confirm:$false
    Write-Host "Removed '$taskName'."
} else {
    Write-Host "'$taskName' was not installed."
}
