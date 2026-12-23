$ErrorActionPreference = 'Stop'

$projectRoot = Split-Path -Parent $PSScriptRoot
$python = Join-Path $projectRoot '.venv\Scripts\speech-to-speech.exe'
$config = Join-Path $projectRoot 'configs\hippo.yaml'
$nltkData = Join-Path $projectRoot 'data\nltk_data'

if (-not (Test-Path -LiteralPath $python)) {
    throw 'Python environment is missing. Run uv sync --python 3.11 first.'
}
if (-not (Test-Path -LiteralPath (Join-Path $nltkData 'tokenizers\punkt_tab')) -or
    -not (Test-Path -LiteralPath (Join-Path $nltkData 'taggers\averaged_perceptron_tagger_eng'))) {
    throw 'Offline NLTK data is missing. Run .\scripts\prepare-offline.ps1 during setup.'
}

foreach ($service in @(
    @{ Name = 'LLM'; Url = 'http://127.0.0.1:8080/health' },
    @{ Name = 'Parakeet STT'; Url = 'http://127.0.0.1:8090/health' },
    @{ Name = 'goonj TTS'; Url = 'http://127.0.0.1:8091/health' }
)) {
    try {
        Invoke-RestMethod -Uri $service.Url -TimeoutSec 3 | Out-Null
    } catch {
        throw "$($service.Name) is not ready at $($service.Url). Start it using its scripts/start-*.ps1 script first."
    }
}

$env:NLTK_DATA = $nltkData
$env:HF_HUB_OFFLINE = '1'
$env:TRANSFORMERS_OFFLINE = '1'
$env:HF_HUB_DISABLE_TELEMETRY = '1'
$env:HIPO_PROJECT_ROOT = $projectRoot
# The configured tool module lives in the project tree, not in the venv.
if ($env:PYTHONPATH) {
    $env:PYTHONPATH = "$projectRoot;$env:PYTHONPATH"
} else {
    $env:PYTHONPATH = $projectRoot
}
Set-Location -LiteralPath $projectRoot

& $python local --file $config
exit $LASTEXITCODE
