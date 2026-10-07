# Foreground local fixture service, not a background/cloud deployment.
& (Join-Path $PSScriptRoot 'tools\local.ps1') -Action serve
