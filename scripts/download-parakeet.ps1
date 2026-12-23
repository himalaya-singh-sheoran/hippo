$ErrorActionPreference = 'Stop'

$projectRoot = Split-Path -Parent $PSScriptRoot
$modelsRoot = Join-Path $projectRoot 'models'
$archive = Join-Path $modelsRoot 'sherpa-onnx-nemo-parakeet-tdt-0.6b-v3-int8.tar.bz2'
$modelDir = Join-Path $modelsRoot 'sherpa-onnx-nemo-parakeet-tdt-0.6b-v3-int8'
$url = 'https://github.com/k2-fsa/sherpa-onnx/releases/download/asr-models/sherpa-onnx-nemo-parakeet-tdt-0.6b-v3-int8.tar.bz2'
# Upstream republished this archive on 2026-12-23 (the encoder weights were
# updated; decoder, joiner and tokens are byte-identical to the earlier build).
$expectedSha256 = 'a2bc508667e1016024d4a335627c1f3d866a0b9e70a2279fed299b18e756e3d1'

New-Item -ItemType Directory -Force -Path $modelsRoot | Out-Null
if (-not (Test-Path -LiteralPath (Join-Path $modelDir 'encoder.int8.onnx'))) {
    & curl.exe --location --fail --retry 3 --retry-delay 2 --progress-bar --output $archive $url
    if ($LASTEXITCODE -ne 0) {
        throw 'Could not download the Parakeet int8 archive.'
    }

    $actualSha256 = (Get-FileHash -Algorithm SHA256 -LiteralPath $archive).Hash.ToLowerInvariant()
    if ($actualSha256 -ne $expectedSha256) {
        throw "Parakeet archive SHA-256 mismatch. Expected $expectedSha256; received $actualSha256."
    }

    & tar.exe -xjf $archive -C $modelsRoot
    if ($LASTEXITCODE -ne 0) {
        throw 'Could not extract the Parakeet int8 archive.'
    }
}

Write-Host "Parakeet int8 model is ready at $modelDir"
