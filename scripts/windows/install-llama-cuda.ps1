$ErrorActionPreference = 'Stop'

$projectRoot = Split-Path -Parent $PSScriptRoot
$installRoot = Join-Path $projectRoot 'data\llama-cuda-12.4'
$binDir = Join-Path $installRoot 'bin'
$downloadsDir = Join-Path $installRoot 'downloads'
$assets = @(
    @{
        Name = 'llama-b12939-bin-win-cuda-12.4-x64.zip'
        Url = 'https://github.com/ggml-org/llama.cpp/releases/download/b12939/llama-b12939-bin-win-cuda-12.4-x64.zip'
        Sha256 = '811c10c86ebef91d22bc03cf74c031f6f34f7fdfd1861002525cce0d5e05417b'
    },
    @{
        Name = 'cudart-llama-bin-win-cuda-12.4-x64.zip'
        Url = 'https://github.com/ggml-org/llama.cpp/releases/download/b12939/cudart-llama-bin-win-cuda-12.4-x64.zip'
        Sha256 = '8c79a9b226de4b3cacfd1f83d24f962d0773be79f1e7b75c6af4ded7e32ae1d6'
    }
)

New-Item -ItemType Directory -Force -Path $downloadsDir, $binDir | Out-Null
foreach ($asset in $assets) {
    $archive = Join-Path $downloadsDir $asset.Name
    if (-not (Test-Path -LiteralPath $archive)) {
        & curl.exe --location --fail --retry 3 --retry-delay 2 --progress-bar --output $archive $asset.Url
        if ($LASTEXITCODE -ne 0) {
            throw "Could not download $($asset.Name)."
        }
    }
    $actual = (Get-FileHash -Algorithm SHA256 -LiteralPath $archive).Hash.ToLowerInvariant()
    if ($actual -ne $asset.Sha256) {
        throw "SHA-256 mismatch for $($asset.Name). Expected $($asset.Sha256); received $actual."
    }
    Expand-Archive -LiteralPath $archive -DestinationPath $binDir -Force
}

$server = Get-ChildItem -LiteralPath $binDir -Filter 'llama-server.exe' -File -Recurse | Select-Object -First 1
if (-not $server) {
    throw "llama-server.exe was not found after extraction to $binDir."
}
Write-Host "CUDA llama.cpp is ready at $($server.FullName)"
