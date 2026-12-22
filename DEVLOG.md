# Devlog — patch-pilot

## 2026-12-22 — v0.1.0
- Created `patch-pilot` under `d:\projects\patch-pilot` as the core engine ahead of the `control-plane` web UI.
- Built `IsolatedSandbox` with temp repo snapshotting, path-traversal guards, and allowlisted `pytest` runner (`shell=False`).
- Built AST-based `pack_repo_context` with traceback/hint weighting and strict token budgeting.
- Built `PatchPilot` orchestrator with repro-first gate, self-healing retry loop, regression rollback, event-sourced `RunEvent` emission, and PR Markdown generation.
- Added `score_patch_diff` for unified diff generation and risky-pattern scoring (0–100).
- Added `OpenRouterClient` (persistent `httpx.Client` pool, strict Pydantic JSON validation + repair retry) and deterministic `ScriptedLLMClient` for offline demos/benchmarks.
- Added CLI (`demo`, `bench`, `run`) and full unit/integration test suite.

## 2026-12-22 — v0.2.0 (Live OpenRouter Hardening & Real-Repo Scaling)
- Tested live against OpenRouter (`schema-bridge` SQL reserved-keyword bug, run `cp-751817ae`) and `nova_assistant` (`core/brain.py`, 118 KB / ~29.5k tokens).
- **Bug Fix (`OpenRouterClient`):** Handled reasoning-only models returning `content: null` (`AttributeError: 'NoneType' object has no attribute 'strip'`), added `json.JSONDecoder().raw_decode()` to handle trailing prose/`{...}` blocks (`Extra data` error), and added `429`/`5xx`/timeout retry with automatic fallback across healthy `:free` models (`b02894e`, `82c81a8`, `e2d0edf`).
- **Real-Repo Scaling:** Added `extract_relevant_windows()` AST function/method slicing for oversized files, targeted search/replace `FileEdit` patches with exact-match rollback, and `--test-target` pytest scoping (`9c78157`).
- **Sandbox Hardening:** Excluded `models/`, `cache/`, `scratch/`, and large binary extensions (`.exe`, `.onnx`, `.pth`, `.wav`, `.mp3`, etc.) from snapshots, and added `ignore_cleanup_errors=True` for Windows temp-dir locks (`9d9bc17`, `e2d0edf`).
- **Verified:** `9 passed in 13.97s`, live OpenRouter end-to-end repro-first run persisted cleanly in ControlPlane (`cp-751817ae`), secret-scanned and published **PUBLIC** (`https://github.com/NilesIsDaBest/patch-pilot`).

