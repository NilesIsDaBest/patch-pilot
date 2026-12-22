# patch-pilot

Autonomous **issue → verified PR** coding agent with a strict **repro-first gate**, **isolated sandbox execution**, **regression rollback**, **diff risk scoring**, and a **built-in benchmark harness**.

## How It Works
```text
IssueSpec
  → AST Context Packer (token-budgeted, traceback + hint weighted)
  → Write Reproduction Test (pytest)
  → Repro-First Gate (MUST fail on unpatched code)
  → Patch → Sandbox Verify (full pytest suite) → Debug Retry / Rollback on regression
  → Unified Diff + Risk Scorer (0–100, security flags)
  → PR Markdown Report + Event-Sourced JSON Trace
```

## Quick Start
```bash
pip install -e .

# Offline end-to-end demo (no API key needed)
patchpilot --demo --out report.json

# Run built-in seeded bug benchmark suite
patchpilot bench

# Run against a real repository via OpenRouter
$env:OPENROUTER_API_KEY = "sk-or-..."
patchpilot run --repo path/to/repo --title "Bug title" --issue "Details" --hint src/mod.py --pr-out PR.md
```

Pass `--apply` to `patchpilot run` only when you want the verified patch copied back into your source repo. Otherwise, your working tree is never modified.

## Features
- **Isolated Sandbox** — Temp snapshot copy with path-traversal rejection and allowlisted `pytest` execution (`shell=False`).
- **Repro-First Gate** — Refuses to patch blindly if the generated reproduction test already passes.
- **Regression Rollback** — Restores the prior attempt if a debug retry increases the test failure count.
- **Role-Specific Models** — Configure `--repro-model`, `--patch-model`, and `--debug-model` independently.
- **Event-Sourced Trace** — Structured `RunEvent` stream ready for SSE/UI dashboards (such as `control-plane`).
- **Diff Risk Scorer** — Unified diff generation with risky-pattern detection (`shell=True`, `eval`/`exec`, formatted SQL, secrets).

## Testing
```bash
python -m pytest -v
```

