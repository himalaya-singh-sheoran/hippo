$ErrorActionPreference = 'Stop'

$projectRoot = Split-Path -Parent $PSScriptRoot
$python = Join-Path $projectRoot '.venv\Scripts\python.exe'
$server = Join-Path $PSScriptRoot 'hippo_tts_server.py'
$modelDir = Join-Path $projectRoot 'models\goonj-1-82M'

foreach ($asset in @('kokoro_hindi_final.pth', 'config.json', 'voices\en_priya.pt')) {
    if (-not (Test-Path -LiteralPath (Join-Path $modelDir $asset))) {
        throw "Local goonj asset '$asset' is missing. Run .\scripts\download-goonj.ps1 during setup."
    }
}

# goonj/Kokoro runs on CPU here to free ~0.6 GB of VRAM for the LLM/browser.
#
# CPU partitioning (latency push): the voice pipeline owns logical 0-1, STT
# owns 2-5, and goonj gets logical 6-9 (two P-cores) at High priority.
# Unpinned, everything shared 0-11 and synthesis measured ~100 ms/char under
# contention (5.6 s p50 first audio, 24 s p95). Measured pinned on this
# i5-13450HX with nothing else running:
#   6-7 / 2 threads: first sentence ("Sure.") TTFA 663-1029 ms, a 14 s reply
#                    synthesized at RTF 0.93 — barely ahead of playback, so
#                    long answers still gapped.
#   6-9 / 4 threads: first sentence TTFA 395-575 ms, 14 s reply at RTF 0.53 —
#                    synthesis stays 2x ahead of playback. This is the default.
# P5 (logical 10-11) and all E-cores stay free for the pipeline, OS and the
# GPU host. The LLM prompt opens every reply with a <=4-word first clause and
# stream_batch_sentences: 1 sends it alone, so the first TTS request is tiny.
# To go back to the ticket's literal one-P-core layout (not recommended on
# this CPU): HIPO_TTS_CPU_AFFINITY='6-7' and HIPO_TTS_THREADS='2'.
# Set HIPO_TTS_DEVICE=cuda to switch back to GPU (~56x realtime, 383 ms first
# audio, but costs VRAM); a full GPU falls back to CPU automatically. Threads
# must not busy-wait between pieces, or they steal CPU from STT when the user
# interrupts.
$env:HIPO_TTS_DEVICE = 'cpu'
$env:HIPO_TTS_THREADS = '4'
# Pin to dedicated logical CPUs (6-9: two P-cores with hyperthreads). Windows
# sometimes ran the torch threads on the slow E-cores (12-15), which made the
# same text take 4.3 s instead of 0.8 s and caused gaps between pieces.
$env:HIPO_TTS_CPU_AFFINITY = '6-9'
# High priority so playback chunks win the scheduler against STT/VAD work.
$env:HIPO_TTS_PRIORITY = 'high'
$env:HIPO_TTS_FIRST_CHARS = '40'
$env:OMP_NUM_THREADS = '4'
$env:TORCH_NUM_THREADS = '4'
$env:KMP_BLOCKTIME = '0'
$env:OMP_WAIT_POLICY = 'PASSIVE'
$env:HF_HUB_OFFLINE = '1'
$env:TRANSFORMERS_OFFLINE = '1'
$env:HF_HUB_DISABLE_TELEMETRY = '1'
& $python -u $server
exit $LASTEXITCODE
