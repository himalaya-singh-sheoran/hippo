$ErrorActionPreference = 'Stop'

# Stop everything start-everything.ps1, start-all.ps1, start-ui.ps1, or
# start-hippo.ps1 start: the browser UI, Hippo voice client, llama.cpp server,
# Parakeet STT server and goonj TTS server. Chrome is left open.
$ports = 8765, 8770, 8080, 8081, 8090, 8091
$targets = @{}

function Get-ListeningOwner {
    param([int]$Port)
    $owners = @()
    try {
        $connections = Get-NetTCPConnection -LocalPort $Port -State Listen -ErrorAction Stop
        $owners = $connections | Select-Object -ExpandProperty OwningProcess
    } catch {
        # Older Windows builds may not have Get-NetTCPConnection.
        $lines = & netstat.exe -ano -p TCP 2>$null
        foreach ($line in $lines) {
            if ($line -notmatch 'LISTENING') { continue }
            $parts = $line.Trim() -split '\s+'
            if ($parts.Count -lt 5) { continue }
            if ($parts[1] -notmatch ":$Port$") { continue }
            $owners += [int]$parts[4]
        }
    }
    return $owners
}

foreach ($port in $ports) {
    foreach ($owner in Get-ListeningOwner -Port $port) {
        if ($owner -and $owner -ne 0) { $targets[[int]$owner] = "port $port" }
    }
}

# Catch a service that has not opened its port yet, and the launcher shells.
foreach ($name in @('llama-server', 'speech-to-speech')) {
    Get-Process -Name $name -ErrorAction SilentlyContinue | ForEach-Object {
        if (-not $targets.ContainsKey($_.Id)) { $targets[$_.Id] = $name }
    }
}
$launchers = Get-CimInstance Win32_Process -Filter "Name = 'powershell.exe' OR Name = 'pwsh.exe'" -ErrorAction SilentlyContinue |
    Where-Object { $_.CommandLine -match 'start-(llm|stt|tts|hippo|everything)\.ps1' }
foreach ($launcher in $launchers) {
    if (-not $targets.ContainsKey([int]$launcher.ProcessId)) {
        $targets[[int]$launcher.ProcessId] = 'launcher'
    }
}

if ($targets.Count -eq 0) {
    Write-Host 'Nothing to stop: no Hippo process or service is running.'
    exit 0
}

function Stop-Tree([int]$RootId) {
    # Stop children first, then the parent, without failing on an exited child.
    $all = Get-CimInstance Win32_Process -ErrorAction SilentlyContinue
    $children = @{}
    foreach ($item in $all) {
        $parentId = [int]$item.ParentProcessId
        if (-not $children.ContainsKey($parentId)) {
            $children[$parentId] = New-Object System.Collections.Generic.List[int]
        }
        $children[$parentId].Add([int]$item.ProcessId)
    }
    $queue = New-Object System.Collections.Generic.Queue[int]
    $order = New-Object System.Collections.Generic.List[int]
    $queue.Enqueue($RootId)
    while ($queue.Count -gt 0) {
        $current = $queue.Dequeue()
        $order.Add($current)
        if ($children.ContainsKey($current)) {
            foreach ($childId in $children[$current]) { $queue.Enqueue($childId) }
        }
    }
    for ($index = $order.Count - 1; $index -ge 0; $index--) {
        Stop-Process -Id $order[$index] -Force -ErrorAction SilentlyContinue
    }
}

# Stop launcher shells first; this also stops the service tree they started.
$ordered = @($targets.GetEnumerator() | Sort-Object { if ($_.Value -eq 'launcher') { 0 } else { 1 } })
foreach ($entry in $ordered) {
    $processId = $entry.Key
    $process = Get-Process -Id $processId -ErrorAction SilentlyContinue
    if (-not $process) { continue }
    Write-Host "Stopping $($process.ProcessName) (PID $processId, $($entry.Value))."
    Stop-Tree $processId
}

Start-Sleep -Milliseconds 800

$leftovers = @()
foreach ($port in $ports) {
    $owners = Get-ListeningOwner -Port $port
    foreach ($owner in $owners) {
        $process = Get-Process -Id $owner -ErrorAction SilentlyContinue
        if ($process) { $leftovers += "$($process.ProcessName) (PID $owner) still listens on $port" }
    }
}
if ($leftovers.Count -gt 0) {
    foreach ($item in $leftovers) { Write-Warning $item }
    Write-Warning 'Some processes are still running. Close them by hand, then run this script again.'
    exit 1
}

Write-Host 'All Hippo processes and local services are stopped.'
exit 0
