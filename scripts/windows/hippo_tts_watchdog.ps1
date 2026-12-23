# goonj TTS watchdog (latency push, Task 6).
#
# The baseline benchmark logged a 1,132 s max on the TTS stage: a synthesis
# that never finished while the 120 s client timeout stacked retries on top.
# openai_tts_timeout is now 20 s, but a timeout only saves the current turn —
# a server that cannot synthesize keeps poisoning every later turn. This
# watchdog applies the same poll-loop pattern as the Tier-2/Cue watchdog in
# orchestrator/model_manager.py: probe on an interval, count misses, act.
#
# Two probes, because /health alone is not enough:
#   1. GET  /health           — process up and event loop alive.
#   2. POST /v1/audio/speech  — a real ~0.4 s synthesis ("Ok."). A stuck
#      torch synthesis keeps /health answering (FastAPI runs sync endpoints
#      on a threadpool) while no audio ever comes out; only a synthesis
#      probe sees that.
# Two consecutive failures of either probe restart the goonj process via
# scripts/start-tts.ps1 (which re-applies the CPU partition and High
# priority). A restart cooldown prevents storming a server that fails to
# boot. Restarts are launched as children of this script, so stopping the
# watchdog (start-everything.ps1 cleanup) also stops what it restarted.
#
# Usage:
#   .\scripts\hippo_tts_watchdog.ps1                 # 10 s probes, 2-miss restart
#   .\scripts\hippo_tts_watchdog.ps1 -IntervalSeconds 30 -MissThreshold 3
param(
    [int]$IntervalSeconds = 10,
    [int]$MissThreshold = 2,
    [string]$HealthUrl = 'http://127.0.0.1:8091/health',
    [string]$SpeechUrl = 'http://127.0.0.1:8091/v1/audio/speech',
    # Healthy synthesis of the probe text takes ~0.3-1 s; even a heavy backlog
    # from an active turn finishes inside this. Anything above means stuck.
    [int]$ProbeTimeoutSeconds = 15,
    # Wait this long for a restarted server to answer /health before giving up.
    [int]$RestartWaitSeconds = 120,
    # Do not attempt another restart sooner than this after one attempt.
    [int]$RestartCooldownSeconds = 60
)

$ErrorActionPreference = 'Stop'
$projectRoot = Split-Path -Parent $PSScriptRoot
$logsDir = Join-Path $projectRoot 'logs'
New-Item -ItemType Directory -Path $logsDir -Force | Out-Null
$logPath = Join-Path $logsDir 'hippo-tts-watchdog.log'
$startTts = Join-Path $PSScriptRoot 'start-tts.ps1'

function Write-Log([string]$Message) {
    $line = '{0} {1}' -f (Get-Date).ToUniversalTime().ToString("yyyy-MM-ddTHH:mm:ssZ"), $Message
    Write-Host $line
    Add-Content -LiteralPath $logPath -Value $line -Encoding UTF8
}

function Get-TtsProcessIds {
    # @() so an empty match yields an empty array, not $null.
    @(Get-CimInstance Win32_Process -ErrorAction SilentlyContinue |
        Where-Object { $_.CommandLine -and $_.CommandLine -match 'hippo_tts_server' } |
        Select-Object -ExpandProperty ProcessId -Unique)
}

function Test-Health {
    try {
        $response = Invoke-RestMethod -Uri $HealthUrl -TimeoutSec 3
        return $response.status -eq 'ok'
    } catch {
        return $false
    }
}

function Test-Synthesis {
    # A real speech request with a tiny input: only a server that can actually
    # synthesize passes this. Invoke-WebRequest (not RestMethod) because the
    # response is raw audio/pcm, not JSON.
    try {
        $body = @{
            model           = 'goonj-1-82M'
            input           = 'Ok.'
            voice           = 'en_priya'
            response_format = 'pcm'
            speed           = 1.2
        } | ConvertTo-Json -Compress
        $response = Invoke-WebRequest -UseBasicParsing -Uri $SpeechUrl -Method Post `
            -ContentType 'application/json' -Body $body -TimeoutSec $ProbeTimeoutSeconds
        return ($response.StatusCode -eq 200 -and $response.RawContentLength -gt 0)
    } catch {
        return $false
    }
}

function Start-TtsServer([string]$Reason) {
    Write-Log "Restarting goonj TTS ($Reason)."
    foreach ($processId in (Get-TtsProcessIds)) {
        try {
            & taskkill.exe /PID $processId /T /F 2>$null | Out-Null
            Write-Log "Stopped hung TTS process tree (PID $processId)."
        } catch {
            Write-Log "Could not stop PID ${processId}: $($_.Exception.Message)"
        }
    }
    $stdout = Join-Path $logsDir 'hippo-tts-watchdog-restart.out.log'
    $stderr = Join-Path $logsDir 'hippo-tts-watchdog-restart.err.log'
    $shell = Get-Command 'powershell.exe' -ErrorAction SilentlyContinue
    if (-not $shell) { $shell = Get-Command 'pwsh.exe' -ErrorAction SilentlyContinue }
    if (-not $shell) {
        Write-Log 'No PowerShell executable found; cannot restart TTS.'
        return $false
    }
    $arguments = "-NoProfile -ExecutionPolicy Bypass -File `"$startTts`""
    Start-Process -FilePath $shell.Source -ArgumentList $arguments -WorkingDirectory $projectRoot `
        -WindowStyle Hidden -PassThru -RedirectStandardOutput $stdout -RedirectStandardError $stderr | Out-Null
    $deadline = (Get-Date).AddSeconds($RestartWaitSeconds)
    while ((Get-Date) -lt $deadline) {
        Start-Sleep -Seconds 2
        if (Test-Health) {
            Write-Log 'goonj TTS is healthy again after restart.'
            return $true
        }
    }
    Write-Log "goonj TTS did not become healthy within $RestartWaitSeconds s after restart."
    return $false
}

Write-Log "Watchdog started: probe every ${IntervalSeconds}s, restart after $MissThreshold consecutive misses."
$misses = 0
$lastRestart = [DateTime]::MinValue
while ($true) {
    Start-Sleep -Seconds $IntervalSeconds
    if (Test-Health) {
        if (-not (Test-Synthesis)) {
            $misses++
            Write-Log "Synthesis probe failed ($misses/$MissThreshold): /health ok but no audio."
        } else {
            $misses = 0
        }
    } else {
        $misses++
        Write-Log "Health probe failed ($misses/$MissThreshold)."
    }
    if ($misses -lt $MissThreshold) { continue }
    if ((Get-Date) -lt $lastRestart.AddSeconds($RestartCooldownSeconds)) {
        Write-Log 'Restart cooldown active; staying down for now.'
        continue
    }
    $lastRestart = Get-Date
    $ids = @(Get-TtsProcessIds)
    $reason = if ($ids.Count -gt 0) { "$MissThreshold probes missed" } else { 'no TTS process found' }
    if (Start-TtsServer $reason) {
        $misses = 0
    } else {
        # Keep the counter at the threshold so the next cycle retries after the
        # cooldown instead of waiting for another $MissThreshold probes.
        $misses = $MissThreshold
    }
}