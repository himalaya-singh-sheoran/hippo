$ErrorActionPreference = 'Stop'

$projectRoot = Split-Path -Parent $PSScriptRoot
$uvicorn = Join-Path $projectRoot '.venv\Scripts\uvicorn.exe'

if (-not (Test-Path -LiteralPath $uvicorn)) {
    throw 'Python environment is missing. Run uv sync --python 3.11 first.'
}

# One model folder holds encoder/decoder/joiner/tokens, so another Parakeet
# build is a folder change. Keep an outside setting if the caller gave one.
if (-not $env:HIPO_PARAKEET_MODEL_DIR) {
    $env:HIPO_PARAKEET_MODEL_DIR = Join-Path $projectRoot 'models\sherpa-onnx-nemo-parakeet-tdt-0.6b-v3-int8'
}
if (-not (Test-Path -LiteralPath (Join-Path $env:HIPO_PARAKEET_MODEL_DIR 'encoder.int8.onnx'))) {
    throw "Parakeet int8 model is missing in $env:HIPO_PARAKEET_MODEL_DIR. Follow the model setup steps in README.md."
}

# The i5-13450HX has 6 P-cores + 4 E-cores. ONNX Runtime waits for its slowest
# worker thread, so running more threads than there are P-cores spills onto the
# E-cores and costs ~3x. Measured on a 3.85 s clip: 6 threads = 205 ms (RTF 0.053)
# vs 8 threads = 621 ms (RTF 0.161).
#
# CPU partitioning (latency push): the voice pipeline owns logical 0-1 and TTS
# owns 6-9 at High priority, so STT gets logical 2-5 (two P-cores) with 4
# worker threads. Unpinned, STT shared 0-11 with TTS/VAD and a 4 s clip took
# ~2.5 s under load; the dedicated slice keeps transcription ahead of the turn.
# (4 threads also measured faster than 6 on this hybrid CPU — extra threads
# spill onto E-cores/HT siblings.)
if (-not $env:HIPO_STT_THREADS) {
    $env:HIPO_STT_THREADS = '4'
}
# Keep the worker threads on the dedicated logical CPUs so they do not land on
# the slow E-cores (12-15) or contend with TTS/playback.
if (-not $env:HIPO_STT_CPU_AFFINITY) {
    $env:HIPO_STT_CPU_AFFINITY = '2-5'
}
# Per-process thread caps so STT cannot oversubscribe its slice. sherpa-onnx
# reads HIPO_STT_THREADS; the OMP/TORCH vars bound any OpenMP/torch library
# pulled in by an alternate backend (faster-whisper uses ctranslate2 instead).
$env:OMP_NUM_THREADS = '4'
$env:TORCH_NUM_THREADS = '4'
# Keep worker threads from busy-waiting when speech is not being decoded.
$env:KMP_BLOCKTIME = '0'
$env:OMP_WAIT_POLICY = 'PASSIVE'
# Alternative backend (off by default): scripts/download-whisper.ps1 fetches
# a CTranslate2 Whisper model, then
#   $env:HIPO_STT_BACKEND = 'faster-whisper'
# serves it from the same OpenAI-compatible API. Measured 2026-12-19 on this
# CPU it lost to Parakeet (small: 1106 ms p50 / WER 9.9% vs Parakeet 139 ms /
# 4.95%; base: 373 ms / 9.3%), so Parakeet stays the default. Re-run
# scripts/bench_stt_models.py before switching anything.
& $uvicorn 'hippo_stt_server:app' --app-dir $PSScriptRoot --host 127.0.0.1 --port 8090
exit $LASTEXITCODE
