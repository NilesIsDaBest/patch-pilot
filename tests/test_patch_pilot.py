from __future__ import annotations

from pathlib import Path

import pytest

from patch_pilot.benchmarks import run_builtin_benchmark
from patch_pilot.context import extract_python_symbols, extract_relevant_windows, pack_repo_context
from patch_pilot.diff_scorer import score_patch_diff
from patch_pilot.llm import ScriptedLLMClient, _extract_json_object
from patch_pilot.orchestrator import PatchPilot
from patch_pilot.sandbox import IsolatedSandbox
from patch_pilot.schemas import FileEdit, FilePatch, IssueSpec, PatchPlan, ReproPlan


def test_sandbox_blocks_path_traversal_and_never_mutates_source(tmp_path: Path) -> None:
    (tmp_path / "app.py").write_text("x = 1\n", encoding="utf-8")
    with IsolatedSandbox(tmp_path) as sb:
        with pytest.raises(ValueError, match="Path traversal|Unsafe"):
            sb.write_file("../escape.py", "bad")
        with pytest.raises(ValueError, match="Unsafe"):
            sb.write_file("/etc/passwd", "bad")
        sb.write_file("app.py", "x = 2\n")
        assert sb.read_file("app.py") == "x = 2\n"
    assert (tmp_path / "app.py").read_text(encoding="utf-8") == "x = 1\n"


def test_context_packer_ranks_ast_symbols_and_respects_budget(tmp_path: Path) -> None:
    (tmp_path / "billing.py").write_text(
        "def calculate_invoice_total(items):\n    return sum(items)\n" + ("# pad\n" * 40),
        encoding="utf-8",
    )
    (tmp_path / "unrelated.py").write_text(
        "def render_banner():\n    return 'hi'\n" + ("# other\n" * 200),
        encoding="utf-8",
    )
    syms = extract_python_symbols((tmp_path / "billing.py").read_text(encoding="utf-8"))
    assert "calculate_invoice_total" in syms

    issue = IssueSpec(
        title="Invoice total bug",
        description="calculate_invoice_total returns wrong sum",
        error_trace="File 'billing.py', line 2",
    )
    bundle = pack_repo_context(tmp_path, issue, budget_tokens=150)
    assert bundle.files_packed
    assert bundle.files_packed[0].path == "billing.py"
    assert bundle.total_tokens <= 150


def test_repro_first_gate_refuses_patch_when_repro_passes(tmp_path: Path) -> None:
    (tmp_path / "calc.py").write_text("def add(a, b):\n    return a + b\n", encoding="utf-8")
    issue = IssueSpec(title="Already works", description="No bug here")
    repro = ReproPlan(
        test_path="tests/test_repro.py",
        test_content="from calc import add\ndef test_ok():\n    assert add(1, 2) == 3\n",
    )
    patch = PatchPlan(
        summary="Should never be applied",
        files=[FilePatch(path="calc.py", content="def add(a, b):\n    return 999\n")],
    )
    pilot = PatchPilot(client=ScriptedLLMClient(repro=repro, patches=[patch]))
    report = pilot.run(tmp_path, issue, apply_patch=True)

    assert report.resolved is False
    assert report.repro_verified_red is False
    assert report.attempts == 0
    assert any(e.stage == "repro_failed_gate" for e in report.events)
    assert "999" not in (tmp_path / "calc.py").read_text(encoding="utf-8")


def test_regression_rollback_triggers_when_attempt_breaks_more_tests(tmp_path: Path) -> None:
    (tmp_path / "math_mod.py").write_text(
        "def inc(x):\n    return x + 1\n\ndef dec(x):\n    return x\n",
        encoding="utf-8",
    )
    (tmp_path / "tests").mkdir()
    (tmp_path / "tests" / "test_existing.py").write_text(
        "from math_mod import inc\n\ndef test_inc():\n    assert inc(1) == 2\n",
        encoding="utf-8",
    )
    issue = IssueSpec(title="dec does not decrement", description="dec(5) returns 5")
    repro = ReproPlan(
        test_path="tests/test_repro_dec.py",
        test_content="from math_mod import dec\n\ndef test_dec():\n    assert dec(5) == 4\n",
    )
    bad_attempt_1 = PatchPlan(
        summary="Still wrong dec",
        files=[FilePatch(path="math_mod.py", content="def inc(x):\n    return x + 1\n\ndef dec(x):\n    return x + 1\n")],
    )
    regressing_attempt_2 = PatchPlan(
        summary="Breaks inc too",
        files=[FilePatch(path="math_mod.py", content="def inc(x):\n    return 0\n\ndef dec(x):\n    return 0\n")],
    )
    fixing_attempt_3 = PatchPlan(
        summary="Fixes dec cleanly",
        files=[FilePatch(path="math_mod.py", content="def inc(x):\n    return x + 1\n\ndef dec(x):\n    return x - 1\n")],
    )
    pilot = PatchPilot(client=ScriptedLLMClient(repro=repro, patches=[bad_attempt_1, regressing_attempt_2, fixing_attempt_3]))
    report = pilot.run(tmp_path, issue, apply_patch=True)

    assert report.resolved is True
    assert report.rollbacks == 1
    assert any(e.stage == "rollback" for e in report.events)
    assert "return x - 1" in (tmp_path / "math_mod.py").read_text(encoding="utf-8")


def test_diff_scorer_flags_risky_patterns() -> None:
    before = {"auth.py": "def run(cmd):\n    return cmd\n"}
    after = {"auth.py": "def run(cmd):\n    import subprocess\n    return subprocess.run(cmd, shell=True)\n"}
    risk = score_patch_diff(before, after)
    assert risk.files_changed == 1
    assert "subprocess_shell" in risk.flags
    assert risk.risk_score >= 20


def test_builtin_benchmark_passes_all_seeded_bugs() -> None:
    bench = run_builtin_benchmark()
    assert bench.total_cases >= 2
    assert bench.resolved_cases == bench.total_cases
    assert bench.pass_at_1 == 1.0


def test_extract_json_object_handles_none_and_fences() -> None:
    assert _extract_json_object(None) == ""
    assert _extract_json_object("") == ""
    assert _extract_json_object('```json\n{"ok": true}\n```') == '{"ok": true}'
    assert _extract_json_object('Here is output: {"ok": true} and note {ignored}') == '{"ok": true}'


def test_openrouter_client_falls_back_on_429() -> None:
    import httpx
    from patch_pilot.llm import OpenRouterClient

    seen_models: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        import json as _json
        body = _json.loads(request.content.decode("utf-8"))
        seen_models.append(body["model"])
        if len(seen_models) == 1:
            return httpx.Response(429, json={"error": "rate limited"})
        return httpx.Response(
            200,
            json={
                "model": body["model"],
                "choices": [{"message": {"content": '{"ok": true}'}}],
                "usage": {"prompt_tokens": 10, "completion_tokens": 5},
            },
        )

    client = OpenRouterClient(api_key="test-key", fallback_models=["backup-model"])
    client._http = httpx.Client(transport=httpx.MockTransport(handler))
    try:
        content, meta = client._chat("primary-model", [{"role": "user", "content": "hi"}])
        assert seen_models == ["primary-model", "backup-model"]
        assert meta.model == "backup-model"
        assert '"ok": true' in content
    finally:
        client.close()


def test_ast_window_slicing_and_search_replace_edits(tmp_path: Path) -> None:
    filler = "\n".join(f"def helper_{i}():\n    return {i}\n" for i in range(60))
    big_source = (
        filler
        + "\ndef _parse_task_heuristic(text):\n"
        + "    if 'i need to' in text:\n"
        + "        return {'tool': 'add_task'}\n"
        + "    return None\n"
    )
    window = extract_relevant_windows(big_source, {"parse", "task", "heuristic"}, max_chars=400)
    assert "_parse_task_heuristic" in window
    assert len(window) <= 500

    (tmp_path / "brain.py").write_text(big_source, encoding="utf-8")
    issue = IssueSpec(title="Casual chat hijack", description="_parse_task_heuristic matches i need to")
    repro = ReproPlan(
        test_path="tests/test_repro_chat.py",
        test_content=(
            "from brain import _parse_task_heuristic\n"
            "def test_casual_vent_not_task():\n"
            "    assert _parse_task_heuristic('i need to vent') is None\n"
        ),
    )
    patch = PatchPlan(
        summary="Ignore casual vent phrase via targeted search/replace edit",
        edits=[
            FileEdit(
                path="brain.py",
                target="    if 'i need to' in text:\n        return {'tool': 'add_task'}",
                replacement="    if 'i need to' in text and 'vent' not in text:\n        return {'tool': 'add_task'}",
            )
        ],
    )
    pilot = PatchPilot(client=ScriptedLLMClient(repro=repro, patches=[patch]))
    report = pilot.run(tmp_path, issue, apply_patch=True)
    assert report.resolved is True
    assert report.diff_risk.lines_added == 1
    assert report.diff_risk.lines_removed == 1
    assert "'vent' not in text" in (tmp_path / "brain.py").read_text(encoding="utf-8")

