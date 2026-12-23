$ErrorActionPreference = 'Stop'

$projectRoot = Split-Path -Parent $PSScriptRoot
$python = Join-Path $projectRoot '.venv\Scripts\hf.exe'
$modelDir = Join-Path $projectRoot 'models\goonj-1-82M'

if (-not (Test-Path -LiteralPath $python)) {
    throw 'Hugging Face CLI is missing. Run uv sync --python 3.11 first.'
}

New-Item -ItemType Directory -Force -Path $modelDir | Out-Null
& $python download BH-Builds/goonj-1-82M kokoro_hindi_final.pth config.json voices/en_priya.pt --local-dir $modelDir
if ($LASTEXITCODE -ne 0) {
    throw "goonj download failed with exit code $LASTEXITCODE"
}

Write-Host "Downloaded goonj model and en_priya voice to $modelDir"
