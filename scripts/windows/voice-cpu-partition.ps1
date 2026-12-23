# Partition the CPU for the live voice stack (latency push, Task 5).
#
# The baseline benchmark's 24.7 s p95 and 1,132 s max on TTS came from
# Parakeet, goonj, Silero VAD, Smart Turn and echo cancellation all sharing
# the same logical CPUs: STT preempted TTS mid-synthesis, the 196 ms playback
# buffer underran, and retries stacked seconds onto the turn. This script
# gives each stage its own slice and puts TTS above the rest, so playback
# chunks always win the scheduler:
#
#   logical 0-1   voice pipeline (VAD, Smart Turn, echo cancellation)  Normal
#   logical 2-5   STT server :8090 (Parakeet / faster-whisper)         Normal
#   logical 6-9   TTS server :8091 (goonj)                             High
#   rest (10-15)  llama.cpp :8080 host work, Cue (CUDA), OS, GUI
#
# The start-stt.ps1 / start-tts.ps1 scripts already apply the same masks and
# thread counts at launch; run this once after start-all.ps1 to also pin the
# voice pipeline process (desktop GUI or terminal client), or to re-apply the
# partition to servers that were started some other way. It is safe to re-run
# at any time; it never stops or restarts anything.
#
# Usage:
#   .\scripts\voice-cpu-partition.ps1              # partition everything found
#   .\scripts\voice-cpu-partition.ps1 -SkipVoice   # STT + TTS only
#   .\scripts\voice-cpu-partition.ps1 -TtsMask 0xF00 -SttMask 0x3C   # custom
#
# Thread counts cannot be changed on a running process; they come from the
# launch environment (HIPO_STT_THREADS / HIPO_TTS_THREADS, OMP_NUM_THREADS).
param(
    # Logical-CPU masks (hex). Defaults match the 6-P-core i5-13450HX layout
    # above: 0x003 = CPUs 0-1, 0x03C = CPUs 2-5, 0x3C0 = CPUs 6-9. On a
    # machine with a different P-core count, scale the masks and keep at least
    # one core for the pipeline + echo cancellation.
    [int]$VoiceMask = 0x03,
    [int]$SttMask = 0x3C,
    [int]$TtsMask = 0x3C0,
    [switch]$SkipVoice,
    [switch]$SkipStt,
    [switch]$SkipTts
)

$ErrorActionPreference = 'Stop'

# Match processes by command line. Win32_Process is used because PowerShell
# 5.1's Get-Process does not expose CommandLine.
function Get-VoicesProcesses {
    param([string]$Pattern)
    # @() so an empty match yields an empty array, not $null (which would
    # fail the [int[]] binding of Set-ProcessPartition).
    @(Get-CimInstance Win32_Process -ErrorAction SilentlyContinue |
        Where-Object { $_.CommandLine -and $_.CommandLine -match $Pattern } |
        Select-Object -ExpandProperty ProcessId -Unique)
}

function Set-ProcessPartition {
    param(
        [string]$Label,
        # Not Mandatory: an empty array is a valid "nothing to do" input, and
        # Mandatory rejects it before the check below runs.
        [int[]]$ProcessIds,
        [int]$Mask,
        [string]$Priority
    )
    if (-not $ProcessIds -or $ProcessIds.Count -eq 0) {
        Write-Host "$Label`: no matching process running; skipped."
        return
    }
    foreach ($processId in $ProcessIds) {
        try {
            $process = Get-Process -Id $processId -ErrorAction Stop
            $process.ProcessorAffinity = [IntPtr]$Mask
            $process.PriorityClass = $Priority
            $cpuCount = ([Convert]::ToString($Mask, 2)).ToCharArray() | Where-Object { $_ -eq '1' } | Measure-Object | Select-Object -ExpandProperty Count
            Write-Host ("{0}: PID {1} -> mask 0x{2:X} ({3} logical CPUs), {4} priority." -f `
                $Label, $processId, $Mask, $cpuCount, $Priority)
        } catch {
            Write-Warning "$Label`: could not pin PID $processId ($($_.Exception.Message))."
        }
    }
}

# Exclude this script's own shell and any parent launchers from the matches:
# the patterns below target the server/client scripts, not powershell.exe.
# @() at the call site too: PowerShell unrolls an empty function result to $null.
$ttsIds = @(Get-VoicesProcesses -Pattern 'hippo_tts_server')
$sttIds = @(Get-VoicesProcesses -Pattern 'hippo_stt_server|--port\s+8090\b')
$voiceIds = @(Get-VoicesProcesses -Pattern 'speech-to-speech|s2s_pipeline|hippo_gui')

if (-not $SkipTts) {
    # High priority: goonj threads must outrank STT/VAD work so the playback
    # buffer never underruns mid-answer (the 24 s p95 / retry-storm class).
    Set-ProcessPartition -Label 'TTS :8091' -ProcessIds $ttsIds -Mask $TtsMask -Priority 'High'
}
if (-not $SkipStt) {
    Set-ProcessPartition -Label 'STT :8090' -ProcessIds $sttIds -Mask $SttMask -Priority 'Normal'
}
if (-not $SkipVoice) {
    # The pipeline process also hosts the desktop GUI's UI thread; it stays
    # Normal priority and gets one P-core pair for VAD/echo/Smart Turn.
    Set-ProcessPartition -Label 'voice pipeline' -ProcessIds $voiceIds -Mask $VoiceMask -Priority 'Normal'
}

Write-Host 'Done. Verify with: Get-Process python,pythonw | Select-Object Id,ProcessorAffinity,PriorityClass'