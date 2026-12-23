param(
    [double]$TimeoutSeconds = 20
)

$ErrorActionPreference = 'Stop'

# MCP servers talk JSON-RPC over stdio, so the voice server starts each one when
# it needs it and owns its input and output. There is no server to leave open.
# This script is the startup check: it starts every enabled server from
# configs/hippo.yaml, does the handshake, lists the tools and stops it again.
$projectRoot = Split-Path -Parent $PSScriptRoot
$python = Join-Path $projectRoot '.venv\Scripts\python.exe'
$script = Join-Path $PSScriptRoot 'mcp_status.py'

if (-not (Test-Path -LiteralPath $python)) {
    throw 'Python environment is missing. Run uv sync --python 3.11 first.'
}
if (-not (Test-Path -LiteralPath $script)) {
    throw "MCP status script is missing: $script"
}

$logsDir = Join-Path $projectRoot 'logs'
New-Item -ItemType Directory -Path $logsDir -Force | Out-Null
$log = Join-Path $logsDir 'mcp-servers.log'

Write-Host "Checking the MCP servers enabled in configs\hippo.yaml (log: $log)"
& $python $script --timeout $TimeoutSeconds 2>&1 | Tee-Object -FilePath $log
exit $LASTEXITCODE
