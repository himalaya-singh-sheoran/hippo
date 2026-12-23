# Store the SMTP account and app password in Windows Credential Manager.
#
# The email server reads service "hippo-email" through keyring. Nothing is
# written to the repository, the YAML or the SQLite database.
#
# Gmail needs an App Password (Google Account -> Security -> App passwords),
# not the normal account password, because the account has 2-step verification.
#
# The Python code lives in scripts\store_email_password.py, not in a
# `python -c` one-liner.

$ErrorActionPreference = 'Stop'
$projectRoot = Split-Path -Parent $PSScriptRoot
$python = Join-Path $projectRoot '.venv\Scripts\python.exe'
$setupScript = Join-Path $PSScriptRoot 'store_email_password.py'

if (-not (Test-Path -LiteralPath $python -PathType Leaf)) {
    throw "Python environment not found at $python. Run uv sync first."
}

$address = (Read-Host 'Email address').Trim()
if (-not $address) { throw 'An email address is required.' }

$secure = Read-Host 'Gmail app password (input is hidden)' -AsSecureString
$password = [System.Net.NetworkCredential]::new('', $secure).Password.Trim()
$password = $password.Replace(' ', '')
if (-not $password) { throw 'An app password is required.' }

# Pass the secret to the child process through the environment, never the
# command line, and remove it from this shell afterwards.
$env:HIPO_EMAIL_ADDRESS = $address
$env:HIPO_EMAIL_PASSWORD = $password
try {
    & $python $setupScript
    if ($LASTEXITCODE -ne 0) { throw 'Could not save the email credential.' }
}
finally {
    Remove-Item Env:HIPO_EMAIL_PASSWORD -ErrorAction SilentlyContinue
    Remove-Item Env:HIPO_EMAIL_ADDRESS -ErrorAction SilentlyContinue
}

Write-Host 'Email setup done. Ask Hippo to draft a mail, then say "send it" to send it.' -ForegroundColor Green
