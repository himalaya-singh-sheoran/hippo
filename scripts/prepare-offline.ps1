$ErrorActionPreference = 'Stop'

$projectRoot = Split-Path -Parent $PSScriptRoot
$python = Join-Path $projectRoot '.venv\Scripts\python.exe'
$nltkData = Join-Path $projectRoot 'data\nltk_data'

if (-not (Test-Path -LiteralPath $python)) {
    throw 'Python environment is missing. Run uv sync --python 3.11 first.'
}

New-Item -ItemType Directory -Force -Path $nltkData | Out-Null
$env:NLTK_DATA = $nltkData
& $python -c "import nltk, os; p=os.environ['NLTK_DATA']; names=('punkt_tab','averaged_perceptron_tagger_eng'); results=[nltk.download(name, download_dir=p, quiet=True) for name in names]; raise SystemExit(0 if all(results) else 1)"
if ($LASTEXITCODE -ne 0) {
    throw 'Could not prepare local NLTK data. Check the network and rerun this script.'
}

& $python -c "import spacy; spacy.load('en_core_web_sm')"
if ($LASTEXITCODE -ne 0) {
    throw 'Kokoro English phonemizer data is missing. Run uv sync --python 3.11 to install the pinned en-core-web-sm model.'
}

Write-Host "Offline startup and Kokoro phonemizer data are ready."
