# vendor/speech-to-speech — local fork

Local fork of huggingface/speech-to-speech, vendored into this repo (not a submodule)
and installed editable (`[tool.uv.sources]` in the root `pyproject.toml`). It provides
the Realtime voice server on :8770 that `hippo_gui/engine.py` and
`scripts/start-hippo.ps1` launch.

- Changes here are local patches: keep them minimal and explain why in the change
  (a comment or a note in `docs/`).
- Do not restructure, reformat wholesale, or bump dependencies. Do not pull upstream
  without asking — the fork is pinned to what the tuned pipeline expects (Cue gate,
  barge-in, 16 kHz blocks).
- The upstream `README.md` describes stock behavior; where it disagrees with this
  fork's code or the root `configs/hippo.yaml`, the code wins.
- No separate test suite here: verify voice changes with `scripts/benchmark.py` and
  the `voice-bench` skill (root). Root AGENTS.md rules apply.
