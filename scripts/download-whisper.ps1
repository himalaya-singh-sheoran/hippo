param(
    # "small" is the latency target for the :8090 swap; "base" is the fallback
    # when small still benchmarks above ~1.5 s on this CPU.
    [ValidateSet('tiny', 'base', 'small')]
    [string]$Model = 'small'
)

$ErrorActionPreference = 'Stop'

$projectRoot = Split-Path -Parent $PSScriptRoot
$hf = Join-Path $projectRoot '.venv\Scripts\hf.exe'
$modelDir = Join-Path $projectRoot "models\faster-whisper-$Model-int8"

if (-not (Test-Path -LiteralPath $hf)) {
    throw 'Hugging Face CLI is missing. Run uv sync --python 3.11 first.'
}

# CTranslate2 format (Systran mirrors), the layout faster-whisper loads with
# compute_type=int8. model.bin alone is ~490 MB for small, ~150 MB for base.
New-Item -ItemType Directory -Force -Path $modelDir | Out-Null
& $hf download "Systran/faster-whisper-$Model" `
    model.bin config.json tokenizer.json vocabulary.txt `
    --local-dir $modelDir
if ($LASTEXITCODE -ne 0) {
    throw "faster-whisper-$Model download failed with exit code $LASTEXITCODE"
}

Write-Host "Downloaded faster-whisper-$Model (int8 at load time) to $modelDir"
Write-Host "Start the STT server with: `$env:HIPO_STT_BACKEND='faster-whisper'; .\scripts\start-stt.ps1"