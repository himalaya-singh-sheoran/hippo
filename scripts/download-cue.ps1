param(
    [string]$ModelId = 'IOTEverythin/cue-v5',
    [string]$TargetDir = 'models\cue-v5'
)

$ErrorActionPreference = 'Stop'
$projectRoot = Split-Path -Parent $PSScriptRoot
$python = Join-Path $projectRoot '.venv\Scripts\python.exe'
$target = [System.IO.Path]::GetFullPath((Join-Path $projectRoot $TargetDir))

if (-not (Test-Path -LiteralPath $python -PathType Leaf)) {
    throw 'Python environment is missing. Run uv sync --python 3.11 first.'
}

New-Item -ItemType Directory -Path $target -Force | Out-Null
$env:HF_HUB_DISABLE_TELEMETRY = '1'
& $python -c "from huggingface_hub import snapshot_download; import sys; snapshot_download(repo_id=sys.argv[1], local_dir=sys.argv[2])" $ModelId $target
if ($LASTEXITCODE -ne 0) {
    throw "Failed to download Cue model $ModelId."
}

Write-Output "Cue model downloaded to $target"
