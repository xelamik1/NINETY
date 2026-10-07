# Project-local helper: no global PATH changes, no paid calls.
param([ValidateSet('test','demo','serve','worker')][string]$Action = 'test')
$ErrorActionPreference = 'Stop'
$ninetyRoot = Split-Path -Parent $PSScriptRoot
Set-Location -LiteralPath $ninetyRoot
$ninetyPython = $env:NINETY_PYTHON
if (-not $ninetyPython) {
    $ninetyCommand = Get-Command python -ErrorAction SilentlyContinue
    if ($ninetyCommand) { $ninetyPython = $ninetyCommand.Source }
}
if (-not $ninetyPython) {
    $ninetyBundledPython = Join-Path $env:USERPROFILE '.cache\codex-runtimes\codex-primary-runtime\dependencies\python\python.exe'
    if (Test-Path -LiteralPath $ninetyBundledPython) { $ninetyPython = $ninetyBundledPython }
}
if (-not $ninetyPython) { throw 'Set NINETY_PYTHON to your Python 3.11+ executable path.' }
$env:NINETY_PYTHON = $ninetyPython
$ninetyCargo = Get-Command cargo -ErrorAction SilentlyContinue
if ($Action -eq 'test') {
    & $ninetyPython -m unittest discover -s tests -v
    if ($LASTEXITCODE -ne 0) { throw 'Python verification failed' }
    & $ninetyPython tools/release_check.py
    if ($LASTEXITCODE -ne 0) { throw 'Source-control verification failed' }
    if ($ninetyCargo) { & $ninetyCargo.Source test --workspace --locked }
} elseif ($Action -eq 'demo') {
    & $ninetyPython -m ninety.cli demo
} elseif ($Action -eq 'worker') {
    & $ninetyPython -m ninety.cli worker-once
} else {
    $ninetyBinary = Join-Path $ninetyRoot 'bin\ninety-api.exe'
    if (Test-Path -LiteralPath $ninetyBinary) {
        & $ninetyBinary
    } elseif ($ninetyCargo) {
        & $ninetyCargo.Source run -p ninety-api --locked
    } else { throw 'Build Rust or provide the locally verified API binary.' }
}
if ($LASTEXITCODE -ne 0) { throw 'NINETY command failed' }
