# Run Lumora locally against the Neon DEV branch (.env.development), never production.
#
#   .\dev.ps1 check     show which database will be used, without touching it
#   .\dev.ps1 migrate   create/upgrade tables on the dev branch
#   .\dev.ps1 seed      admin account, prices, tarot deck, zodiac data on the dev branch
#   .\dev.ps1 run       start the site at http://127.0.0.1:8000
#   .\dev.ps1 test      run the automated tests (throwaway SQLite, no Neon)
#
# If Windows blocks the script: powershell -ExecutionPolicy Bypass -File .\dev.ps1 run
param([ValidateSet("check", "migrate", "seed", "run", "test")][string]$Command = "check")

$ErrorActionPreference = "Stop"
$Root = $PSScriptRoot
$DevFile = Join-Path $Root ".env.development"
$ProdFile = Join-Path $Root ".env"
$Python = Join-Path $Root "venv\Scripts\python.exe"

function Get-EnvValue([string]$File, [string]$Name) {
    if (-not (Test-Path $File)) { return "" }
    foreach ($line in Get-Content $File) {
        if ($line -match "^\s*$Name\s*=(.*)$") { return $Matches[1].Trim() }
    }
    return ""
}

function Get-DbHost([string]$Url) {
    if ($Url -match "@([^/:?]+)") { return $Matches[1] }
    return ""
}

if ($Command -eq "test") {
    & $Python -m unittest discover tests
    exit $LASTEXITCODE
}

if (-not (Test-Path $DevFile)) { throw ".env.development not found." }
$devUrl = Get-EnvValue $DevFile "DATABASE_URL"
$devHost = Get-DbHost $devUrl
$prodHost = Get-DbHost (Get-EnvValue $ProdFile "DATABASE_URL")

if (-not $devHost -or $devUrl -like "*PASTE_NEON*") {
    throw "Put the Neon DEV branch connection string in DATABASE_URL in .env.development first."
}
# Neon branches have their own endpoint host, so the same host means the same (production) database.
if ($prodHost -and $devHost -eq $prodHost) {
    throw "STOP: .env.development points at the same database as .env (production, $prodHost). Use the dev branch URL."
}

# Generate a local SECRET_KEY the first time (value is written to the file, not printed).
if ((Get-EnvValue $DevFile "SECRET_KEY") -in @("", "GENERATE_ME")) {
    $key = & $Python -c "import secrets; print(secrets.token_urlsafe(48))"
    (Get-Content $DevFile) -replace "^SECRET_KEY=.*$", "SECRET_KEY=$key" | Set-Content $DevFile -Encoding utf8
    Write-Host "Generated SECRET_KEY in .env.development"
}

Write-Host "Database: dev branch at $devHost"
$env:LUMORA_ENV_FILE = ".env.development"

switch ($Command) {
    "check" {
        $pay = if (Get-EnvValue $DevFile "MIDTRANS_SERVER_KEY") { "Midtrans sandbox" }
               elseif ((Get-EnvValue $DevFile "PAYMENT_SANDBOX_SIMULATOR") -eq "true") { "local simulator button" }
               else { "NOT configured (orders will fail)" }
        $mail = if (Get-EnvValue $DevFile "RESEND_API_KEY") { "Resend" } else { "printed in this terminal" }
        Write-Host "Payments: $pay"
        Write-Host "Verification emails: $mail"
    }
    "migrate" { & $Python migrate.py }
    "seed" {
        if ((Get-EnvValue $DevFile "ADMIN_PASSWORD") -like "CHANGE_ME*") { throw "Set ADMIN_PASSWORD in .env.development first." }
        & $Python seed.py
    }
    "run" { & $Python -m uvicorn main:app --reload --host 127.0.0.1 --port 8000 }
}
exit $LASTEXITCODE
