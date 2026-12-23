$ErrorActionPreference = 'Stop'
$projectRoot = Split-Path -Parent $PSScriptRoot
$python = Join-Path $projectRoot '.venv\Scripts\python.exe'
$failed = $false

function Show-Check($Name, $Ready, $Detail) {
    $state = if ($Ready) { 'OK' } else { 'MISSING' }
    $color = if ($Ready) { 'Green' } else { 'Red' }
    Write-Host "[$state] $Name - $Detail" -ForegroundColor $color
    if (-not $Ready) { $script:failed = $true }
}

function Check-Files($Name, $Paths) {
    $missing = @($Paths | Where-Object { -not (Test-Path -LiteralPath (Join-Path $projectRoot $_) -PathType Leaf) })
    $detail = if ($missing.Count) { "missing: $($missing -join ', ')" } else { 'all expected files exist' }
    Show-Check $Name ($missing.Count -eq 0) $detail
}

Write-Host 'Hippo local preflight (read-only; does not start services or audio).'
Show-Check 'Python environment' (Test-Path -LiteralPath $python -PathType Leaf) '.venv\Scripts\python.exe'
Check-Files 'LLM model and server' @(
    'models\qwen35-4b\Qwen3.5-4B-UD-Q4_K_XL.gguf',
    'data\llama-cuda-12.4\bin\llama-server.exe'
)
Check-Files 'Parakeet STT model' @(
    'models\sherpa-onnx-nemo-parakeet-tdt-0.6b-v3-int8\encoder.int8.onnx',
    'models\sherpa-onnx-nemo-parakeet-tdt-0.6b-v3-int8\decoder.int8.onnx',
    'models\sherpa-onnx-nemo-parakeet-tdt-0.6b-v3-int8\joiner.int8.onnx',
    'models\sherpa-onnx-nemo-parakeet-tdt-0.6b-v3-int8\tokens.txt'
)
Check-Files 'goonj TTS model' @(
    'models\goonj-1-82M\kokoro_hindi_final.pth',
    'models\goonj-1-82M\config.json',
    'models\goonj-1-82M\voices\en_priya.pt'
)
Check-Files 'Offline NLTK data' @(
    'data\nltk_data\tokenizers\punkt_tab\english\abbrev_types.txt',
    'data\nltk_data\taggers\averaged_perceptron_tagger_eng\averaged_perceptron_tagger_eng.weights.json'
)

if (Test-Path -LiteralPath $python -PathType Leaf) {
    $probe = @'
import importlib, json
mods = ['speech_to_speech', 'pywebrtc_audio', 'sherpa_onnx', 'kokoro', 'sounddevice', 'spacy', 'en_core_web_sm']
missing = []
for name in mods:
    try: importlib.import_module(name)
    except Exception as exc: missing.append('{}: {}: {}'.format(name, type(exc).__name__, exc))
if missing:
    print('IMPORT_ERRORS=' + json.dumps(missing)); raise SystemExit(1)
import sounddevice as sd
devices = sd.query_devices()
inputs = ["{}: {}".format(i, d['name']) for i,d in enumerate(devices) if d['max_input_channels'] > 0]
outputs = ["{}: {}".format(i, d['name']) for i,d in enumerate(devices) if d['max_output_channels'] > 0]
hostapis = [a['name'] for a in sd.query_hostapis()]
print('INPUTS=' + json.dumps(inputs)); print('OUTPUTS=' + json.dumps(outputs)); print('HOSTAPIS=' + json.dumps(hostapis))
'@
    # Windows PowerShell 5.1 mangles a multi-line argument handed to a native
    # exe via -c (the probe arrives as broken Python source, SyntaxError).
    # Run it from a temp file instead: version-independent, and removed
    # afterwards so the check stays read-only toward the repo.
    $probeFile = Join-Path ([System.IO.Path]::GetTempPath()) "hippo-preflight-probe-$PID.py"
    try {
        [System.IO.File]::WriteAllText($probeFile, $probe)
        $probeResult = & $python $probeFile 2>&1
        $probeOk = $LASTEXITCODE -eq 0
    } finally {
        Remove-Item -LiteralPath $probeFile -ErrorAction SilentlyContinue
    }
    $importDetail = if ($probeOk) { 'all required modules import' } else { $probeResult -join ' ' }
    Show-Check 'Runtime and AEC imports' $probeOk $importDetail
    if ($probeOk) {
        $probeResult | ForEach-Object {
            if ($_ -match '^INPUTS=') { $inp = $_.Substring(7); Write-Host "Capture devices: $inp" }
            elseif ($_ -match '^OUTPUTS=') { $out = $_.Substring(8); Write-Host "Playback devices: $out" }
            elseif ($_ -match '^HOSTAPIS=') { $api = $_.Substring(9); Write-Host "Audio APIs: $api" }
        }
    }
}

$nvidiaSmi = Get-Command 'nvidia-smi.exe' -ErrorAction SilentlyContinue
if (-not $nvidiaSmi) { $nvidiaSmi = Get-Command 'nvidia-smi' -ErrorAction SilentlyContinue }
$nvidiaDetail = if ($nvidiaSmi) { $nvidiaSmi.Source } else { 'nvidia-smi not found on PATH' }
Show-Check 'NVIDIA utility' ($null -ne $nvidiaSmi) $nvidiaDetail

$cueWeights = Join-Path $projectRoot 'models\cue-v5\cue.safetensors'
if (Test-Path -LiteralPath $cueWeights -PathType Leaf) {
    Write-Host '[READY] Cue v5 weights downloaded.' -ForegroundColor Green
} else {
    Write-Host '[OPTIONAL] Cue v5 weights not downloaded; semantic barge-in is not configured.' -ForegroundColor Yellow
}

if ($failed) {
    Write-Host 'Preflight found missing requirements. Run the setup steps listed in README.md.' -ForegroundColor Red
    exit 1
}
Write-Host 'Preflight passed. This checks local readiness only; it does not verify a live voice turn.' -ForegroundColor Green