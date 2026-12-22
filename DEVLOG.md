# Devlog — patch-pilot

## 2026-12-22 — v0.1.0
- Created `patch-pilot` under `d:\projects\patch-pilot` as the core engine ahead of the `control-plane` web UI.
- Built `IsolatedSandbox` with temp repo snapshotting, path-traversal guards, and allowlisted `pytest` runner (`shell=False`).
- Built AST-based `pack_repo_context` with traceback/hint weighting and strict token budgeting.
- Built `PatchPilot` orchestrator with repro-first gate, self-healing retry loop, regression rollback, event-sourced `RunEvent` emission, and PR Markdown generation.
- Added `score_patch_diff` for unified diff generation and risky-pattern scoring (0–100).
- Added `OpenRouterClient` (persistent `httpx.Client` pool, strict Pydantic JSON validation + repair retry) and deterministic `ScriptedLLMClient` for offline demos/benchmarks.
- Added CLI (`demo`, `bench`, `run`) and full unit/integration test suite.

