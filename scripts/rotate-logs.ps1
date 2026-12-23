param(
    [string]$LogDir = (Join-Path (Split-Path -Parent $PSScriptRoot) 'logs'),
    [int]$KeepDays = 7,
    [switch]$DryRun
)

$ErrorActionPreference = 'Stop'

if (-not (Test-Path -LiteralPath $LogDir -PathType Container)) {
    Write-Host "Log folder not found: $LogDir"
    exit 0
}
if ($KeepDays -lt 1) { throw 'KeepDays must be at least 1.' }

$cutoff = (Get-Date).AddDays(-$KeepDays)
$old = @(Get-ChildItem -LiteralPath $LogDir -File -Filter '*.log' -ErrorAction SilentlyContinue |
    Where-Object { $_.LastWriteTime -lt $cutoff })

if ($old.Count -eq 0) {
    Write-Host "No log files older than $KeepDays days in $LogDir"
    exit 0
}
foreach ($file in $old) {
    if ($DryRun) {
        Write-Host "[dry-run] remove $($file.Name) (last written $($file.LastWriteTime.ToString('yyyy-MM-dd')))"
    } else {
        Remove-Item -LiteralPath $file.FullName -Force -ErrorAction SilentlyContinue
        Write-Host "Removed old log $($file.Name)"
    }
}
