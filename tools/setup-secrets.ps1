# NINETY private key setup for Windows (roadmap P0.5).
# Run from the NINETY folder:  powershell -ExecutionPolicy Bypass -File .\tools\setup-secrets.ps1
#
# What it does:
#   1. Asks for your keys. Typing is hidden; nothing is printed back.
#   2. Saves them to %USERPROFILE%\.ninety\secrets.json, OUTSIDE the code folder,
#      so they can never be committed to GitHub.
#   3. Locks that file so only your Windows account can read it.
#   4. Sets two user environment variables: NINETY_SECRET_FILE and NINETY_STORE=supabase.
# Re-running it updates the keys you enter and keeps the ones you skip.

$ErrorActionPreference = 'Stop'
$folder = Join-Path $env:USERPROFILE '.ninety'
$file = Join-Path $folder 'secrets.json'
$defaultUrl = 'https://wdvupsbaootujievnnej.supabase.co'

function Read-Hidden([string]$prompt) {
    $secure = Read-Host -Prompt $prompt -AsSecureString
    $ptr = [Runtime.InteropServices.Marshal]::SecureStringToBSTR($secure)
    try { return [Runtime.InteropServices.Marshal]::PtrToStringBSTR($ptr).Trim() }
    finally { [Runtime.InteropServices.Marshal]::ZeroFreeBSTR($ptr) }
}

New-Item -ItemType Directory -Force -Path $folder | Out-Null
$secrets = @{}
if (Test-Path -LiteralPath $file) {
    $existing = Get-Content -LiteralPath $file -Raw | ConvertFrom-Json
    foreach ($p in $existing.PSObject.Properties) { $secrets[$p.Name] = $p.Value }
}

Write-Host ''
Write-Host 'NINETY key setup. Press Enter on any question to keep the current value / skip it.'
Write-Host ''

$url = Read-Host -Prompt "Supabase project URL [$defaultUrl]"
if ([string]::IsNullOrWhiteSpace($url)) { if (-not $secrets.ContainsKey('SUPABASE_URL')) { $secrets['SUPABASE_URL'] = $defaultUrl } }
else { $secrets['SUPABASE_URL'] = $url.Trim() }

$names = [ordered]@{
    'SUPABASE_SECRET_KEY' = 'Supabase SECRET key (starts with sb_secret_)'
    'DEEPSEEK_API_KEY'    = 'DeepSeek API key (optional now)'
    'ANTHROPIC_API_KEY'   = 'Anthropic API key (optional)'
    'OPENAI_API_KEY'      = 'OpenAI API key (optional)'
    'ODDS_API_KEY'        = 'The Odds API key (optional)'
}
foreach ($name in $names.Keys) {
    $value = Read-Hidden $names[$name]
    if ($value) {
        if ($value -match '[\r\n]' -or $value.Length -gt 4096) { throw "$name looks invalid (line breaks or too long)." }
        $secrets[$name] = $value
    }
}

if (-not $secrets.ContainsKey('SUPABASE_SECRET_KEY')) {
    throw 'The Supabase secret key is required. Get it from Supabase: Project Settings > API Keys > Secret keys.'
}
if ($secrets['SUPABASE_SECRET_KEY'] -like 'sb_publishable_*') {
    throw 'That is the PUBLISHABLE key. NINETY needs the SECRET key (sb_secret_...).'
}

($secrets | ConvertTo-Json) | Set-Content -LiteralPath $file -Encoding UTF8

# Only the current Windows user (plus the system) may read the file.
$me = [System.Security.Principal.WindowsIdentity]::GetCurrent().Name
icacls $file /inheritance:r /grant:r "${me}:(R,W)" "SYSTEM:(F)" | Out-Null

[Environment]::SetEnvironmentVariable('NINETY_SECRET_FILE', $file, 'User')
[Environment]::SetEnvironmentVariable('NINETY_STORE', 'supabase', 'User')

Write-Host ''
Write-Host "Saved $($secrets.Count) settings to $file (locked to $me)."
Write-Host 'Set NINETY_SECRET_FILE and NINETY_STORE=supabase for your Windows account.'
Write-Host 'Close this window, open a NEW PowerShell window, then run:'
Write-Host '    python -m ninety store-check'
