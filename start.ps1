# Hippo — one-command start: STT + TTS + Voice server + Desktop GUI.
#
# Usage (PowerShell):
#   .\start.ps1
#
# Usage (cmd):
#   powershell -ExecutionPolicy Bypass -File start.ps1
#
# The LLM endpoint is bring-your-own: this script checks that your configured
# endpoint is reachable but does NOT start it. Start your own llama.cpp /
# Ollama / vLLM server (or set a cloud URL) before running this script.

$ErrorActionPreference = 'Stop'
$projectRoot = Split-Path -Parent $MyInvocation.MyCommand.Path

# ── Pre-flight checks ──────────────────────────────────────────────────────
$python = Join-Path $projectRoot '.venv\Scripts\python.exe'
if (-not (Test-Path -LiteralPath $python)) {
    throw 'Python environment is missing. Run: uv sync --python 3.11'
}

$configPath = Join-Path $projectRoot 'configs\hippo.yaml'
if (-not (Test-Path -LiteralPath $configPath)) {
    throw "Config not found: $configPath"
}

# Read the LLM base URL from config to check connectivity.
$llmUrl = $null
try {
    $yaml = Get-Content $configPath -Raw
    if ($yaml -match 'responses_api_base_url:\s*(\S+)') {
        $llmUrl = $Matches[1]
    }
} catch {}

if ($llmUrl) {
    $healthUrl = $llmUrl -replace '/v1$', '' 
    $healthUrl = "$healthUrl/health"
    try {
        Invoke-RestMethod -Uri $healthUrl -TimeoutSec 3 | Out-Null
        Write-Host "[OK] LLM endpoint reachable at $llmUrl" -ForegroundColor Green
    } catch {
        Write-Host "[WARN] LLM endpoint not reachable at $llmUrl" -ForegroundColor Yellow
        Write-Host "       Hippo will start but voice turns will fail until the LLM is up."
        Write-Host "       Start your llama.cpp/Ollama/vLLM server, or edit configs\hippo.yaml."
    }
} else {
    Write-Host "[WARN] Could not read LLM base_url from config." -ForegroundColor Yellow
}

# ── Start STT server (background) ──────────────────────────────────────────
Write-Host "`n[1/3] Starting Parakeet STT on :8090..." -ForegroundColor Cyan
$sttProcess = Start-Process -FilePath (Join-Path $projectRoot '.venv\Scripts\uvicorn.exe') `
    -ArgumentList 'hippo_stt_server:app', '--app-dir', (Join-Path $projectRoot 'scripts'), '--host', '127.0.0.1', '--port', '8090' `
    -WorkingDirectory $projectRoot `
    -PassThru -WindowStyle Hidden `
    -RedirectStandardOutput (Join-Path $projectRoot 'logs\stt-server.log') `
    -RedirectStandardError (Join-Path $projectRoot 'logs\stt-server.err.log')

# ── Start TTS server (background) ──────────────────────────────────────────
Write-Host "[2/3] Starting goonj TTS on :8091..." -ForegroundColor Cyan
$ttsEnv = @{
    HIPO_TTS_DEVICE = 'cpu'
    HIPO_TTS_THREADS = '4'
    HIPO_TTS_FIRST_CHARS = '40'
    HF_HUB_OFFLINE = '1'
    TRANSFORMERS_OFFLINE = '1'
    HF_HUB_DISABLE_TELEMETRY = '1'
}
foreach ($kv in $ttsEnv.GetEnumerator()) { [System.Environment]::SetEnvironmentVariable($kv.Key, $kv.Value, 'Process') }

$ttsProcess = Start-Process -FilePath $python `
    -ArgumentList '-u', (Join-Path $projectRoot 'scripts\hippo_tts_server.py') `
    -WorkingDirectory $projectRoot `
    -PassThru -WindowStyle Hidden `
    -RedirectStandardOutput (Join-Path $projectRoot 'logs\tts-server.log') `
    -RedirectStandardError (Join-Path $projectRoot 'logs\tts-server.err.log')

# ── Wait for STT and TTS to become healthy ─────────────────────────────────
Write-Host "[3/3] Waiting for STT and TTS to be ready..." -ForegroundColor Cyan
$deadline = (Get-Date).AddSeconds(120)
$sttReady = $false
$ttsReady = $false

while ((Get-Date) -lt $deadline -and (-not $sttReady -or -not $ttsReady)) {
    if (-not $sttReady) {
        try {
            Invoke-RestMethod -Uri 'http://127.0.0.1:8090/health' -TimeoutSec 2 | Out-Null
            $sttReady = $true
            Write-Host "  STT ready." -ForegroundColor Green
        } catch { Start-Sleep -Milliseconds 500 }
    }
    if (-not $ttsReady) {
        try {
            Invoke-RestMethod -Uri 'http://127.0.0.1:8091/health' -TimeoutSec 2 | Out-Null
            $ttsReady = $true
            Write-Host "  TTS ready." -ForegroundColor Green
        } catch { Start-Sleep -Milliseconds 500 }
    }
}

if (-not $sttReady) { Write-Host "[ERROR] STT did not become ready within 120 s." -ForegroundColor Red; exit 1 }
if (-not $ttsReady) { Write-Host "[ERROR] TTS did not become ready within 120 s." -ForegroundColor Red; exit 1 }

# ── Launch the desktop GUI (spawns the voice server internally) ────────────
Write-Host "`nLaunching Hippo desktop GUI..." -ForegroundColor Cyan
$env:NLTK_DATA = Join-Path $projectRoot 'data\nltk_data'
$env:HF_HUB_OFFLINE = '1'
$env:TRANSFORMERS_OFFLINE = '1'
$env:HF_HUB_DISABLE_TELEMETRY = '1'
$env:HIPO_PROJECT_ROOT = $projectRoot
$env:PYTHONPATH = $projectRoot

$pythonw = Join-Path $projectRoot '.venv\Scripts\pythonw.exe'
Start-Process -FilePath $pythonw -ArgumentList '-m', 'hippo_gui' -WorkingDirectory $projectRoot

Write-Host "`nHippo is starting. The GUI window will appear shortly." -ForegroundColor Green
Write-Host "Voice server will bind to :8770 once the GUI connects."
Write-Host "Press Ctrl+C in this terminal to stop STT and TTS (GUI closes separately).`n"

# ── Keep this terminal alive so the user can Ctrl+C to stop background services ──
try {
    while ($true) {
        if ($sttProcess.HasExited -or $ttsProcess.HasExited) {
            Write-Host "[WARN] A background service exited unexpectedly." -ForegroundColor Yellow
            break
        }
        Start-Sleep -Seconds 2
    }
} finally {
    Write-Host "Stopping STT and TTS..." -ForegroundColor Cyan
    if (-not $sttProcess.HasExited) { Stop-Process -Id $sttProcess.Id -Force -ErrorAction SilentlyContinue }
    if (-not $ttsProcess.HasExited) { Stop-Process -Id $ttsProcess.Id -Force -ErrorAction SilentlyContinue }
    Write-Host "Done."
}