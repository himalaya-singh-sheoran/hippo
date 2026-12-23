# Start Chrome with the DevTools port (CDP) for the browser MCP server.
# Usage: powershell -ExecutionPolicy Bypass -File scripts\start-browser.ps1 [-NoBrowse]
# If Chrome already listens on 9222, nothing happens. If Chrome runs without
# the debug flag, a second instance starts with a fresh profile under
# data\browser-profile (Chrome 136+ refuses CDP on the default profile).
param(
    [switch]$NoBrowse  # do not open a start page in the new window
)

$ErrorActionPreference = "Stop"
$repo = Split-Path -Parent $PSScriptRoot
$port = 9222

function Test-Cdp {
    try {
        $resp = Invoke-WebRequest -UseBasicParsing -TimeoutSec 3 "http://127.0.0.1:$port/json/version"
        return $null -ne ($resp.Content | ConvertFrom-Json)
    } catch {
        return $false
    }
}

if (Test-Cdp) {
    Write-Output "Chrome already listens on $port."
    exit 0
}

$chrome = @(
    "$env:ProgramFiles\Google\Chrome\Application\chrome.exe",
    "${env:ProgramFiles(x86)}\Google\Chrome\Application\chrome.exe",
    "$env:LOCALAPPDATA\Google\Chrome\Application\chrome.exe"
) | Where-Object { Test-Path $_ } | Select-Object -First 1

if (-not $chrome) {
    Write-Error "Chrome not found. Install Chrome or edit `$chrome in this script."
    exit 1
}

$profileDir = Join-Path $repo "data\browser-profile"
New-Item -ItemType Directory -Force -Path $profileDir | Out-Null

$args = @("--remote-debugging-port=$port", "--user-data-dir=$profileDir",
          "--no-first-run", "--no-default-browser-check")
if (-not $NoBrowse) {
    $args += "about:blank"
}

Start-Process -FilePath $chrome -ArgumentList $args | Out-Null

# Wait for the debug port to answer.
$deadline = (Get-Date).AddSeconds(20)
while ((Get-Date) -lt $deadline) {
    if (Test-Cdp) {
        Write-Output "Chrome started with the debug port on $port (profile: $profileDir)."
        exit 0
    }
    Start-Sleep -Milliseconds 500
}

Write-Error "Chrome did not open the debug port on $port in 20 seconds."
exit 1
