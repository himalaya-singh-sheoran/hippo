# One-time Gmail API sign-in for sending email over HTTPS (port 443).
#
# Use this when the network resets SMTP connections (the send log shows
# "SMTPServerDisconnected: Connection unexpectedly closed"). Emails then go
# through the Gmail API, which only needs normal HTTPS.
#
# One-time preparation in Google Cloud (https://console.cloud.google.com):
#   1. Create a project, enable the Gmail API.
#   2. OAuth consent screen: External, add yourself as a test user.
#   3. Credentials -> Create credentials -> OAuth client ID -> Desktop app.
#   4. Download the client secret JSON.
#
# Then run:  .\scripts\set-gmail-oauth.ps1 -ClientSecret <path to that JSON>
# A browser window opens for the Google sign-in and consent. The token is
# stored in Windows Credential Manager (service hippo-email-gmail); nothing is
# written to the repository.
#
# The Python code lives in scripts\gmail_oauth_setup.py. The old version passed
# it with `python -c`, and PowerShell dropped the inner double quotes on
# Windows, so Python got broken code (SCOPES = [https://...] without quotes).

param(
    [Parameter(Mandatory = $true)]
    [string]$ClientSecret
)

$ErrorActionPreference = 'Stop'
$projectRoot = Split-Path -Parent $PSScriptRoot
$python = Join-Path $projectRoot '.venv\Scripts\python.exe'
$setupScript = Join-Path $PSScriptRoot 'gmail_oauth_setup.py'

if (-not (Test-Path -LiteralPath $python -PathType Leaf)) {
    throw "Python environment not found at $python. Run uv sync first."
}
if (-not (Test-Path -LiteralPath $ClientSecret -PathType Leaf)) {
    throw "Client secret JSON not found at $ClientSecret."
}

$resolvedSecret = (Resolve-Path -LiteralPath $ClientSecret).Path
$env:HIPO_GMAIL_CLIENT_SECRET = $resolvedSecret
try {
    & $python $setupScript
    if ($LASTEXITCODE -ne 0) { throw 'Could not save the Gmail sign-in.' }
}
finally {
    Remove-Item Env:HIPO_GMAIL_CLIENT_SECRET -ErrorAction SilentlyContinue
}

Write-Host 'Gmail API setup done. SMTP stays available as a fallback.' -ForegroundColor Green
