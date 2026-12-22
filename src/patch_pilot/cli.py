from __future__ import annotations

import argparse
import json
import tempfile
from pathlib import Path

from rich.console import Console
from rich.panel import Panel
from rich.table import Table

from patch_pilot.benchmarks import build_builtin_cases, run_builtin_benchmark
from patch_pilot.llm import OpenRouterClient, ScriptedLLMClient
from patch_pilot.orchestrator import PatchPilot
from patch_pilot.schemas import IssueSpec, PatchReport


def _print_report(console: Console, report: PatchReport) -> None:
    status_color = "green" if report.resolved else "red"
    status_label = "RESOLVED & VERIFIED" if report.resolved else "UNRESOLVED"
    console.print(
        Panel(
            f"[bold {status_color}]{status_label}[/bold {status_color}]  ·  "
            f"Run: `{report.run_id}`  ·  Attempts: {report.attempts}  ·  "
            f"Rollbacks: {report.rollbacks}  ·  "
            f"Risk: {report.diff_risk.risk_score}/100 ({report.diff_risk.risk_level.upper()})  ·  "
            f"Latency: {report.total_latency_ms} ms\n"
            f"Issue: {report.issue.title}",
            title="PatchPilot",
        )
    )

    table = Table(title="Execution Event Timeline", show_lines=False)
    table.add_column("#", justify="right", style="dim")
    table.add_column("Stage", style="cyan")
    table.add_column("Status")
    table.add_column("Latency", justify="right")
    table.add_column("Tokens (P/C)", justify="right")
    table.add_column("Detail")
    for ev in report.events:
        st = (
            "[green]OK[/green]"
            if ev.status == "ok"
            else "[yellow]WARN[/yellow]"
            if ev.status == "warn"
            else "[red]ERROR[/red]"
        )
        toks = f"{ev.prompt_tokens}/{ev.completion_tokens}" if (ev.prompt_tokens or ev.completion_tokens) else "-"
        lat = f"{ev.latency_ms} ms" if ev.latency_ms else "-"
        table.add_row(str(ev.seq), ev.stage, st, lat, toks, ev.detail)
    console.print(table)

    if report.diff_risk.unified_diff:
        console.print(Panel(report.diff_risk.unified_diff.rstrip(), title="Unified Diff", border_style="cyan"))


def _cmd_demo(args: argparse.Namespace, console: Console) -> int:
    case = build_builtin_cases()[0]
    with tempfile.TemporaryDirectory(prefix="patch_pilot_demo_") as tmp:
        repo_dir = Path(tmp)
        for rel, content in case.files.items():
            p = repo_dir / rel
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_text(content, encoding="utf-8")
        client = ScriptedLLMClient(repro=case.repro, patches=case.patches, model_name="offline-demo")
        pilot = PatchPilot(client=client, max_retries=3)
        report = pilot.run(repo_dir, case.issue)

    _print_report(console, report)
    if args.out:
        args.out.parent.mkdir(parents=True, exist_ok=True)
        args.out.write_text(json.dumps(report.model_dump(), indent=2), encoding="utf-8")
        console.print(f"[dim]Saved JSON report to {args.out}[/dim]")
    return 0 if report.resolved else 1


def _cmd_bench(args: argparse.Namespace, console: Console) -> int:
    bench = run_builtin_benchmark()
    table = Table(
        title=f"PatchPilot Benchmark (Pass@1: {bench.pass_at_1 * 100:.1f}% · {bench.resolved_cases}/{bench.total_cases} resolved)",
        show_lines=True,
    )
    table.add_column("Case", style="cyan")
    table.add_column("Result")
    table.add_column("Repro Red", justify="center")
    table.add_column("Attempts", justify="right")
    table.add_column("Diff Lines", justify="right")
    table.add_column("Risk", justify="right")
    table.add_column("Latency", justify="right")
    for c in bench.cases:
        res = "[green]PASS[/green]" if c.resolved else "[red]FAIL[/red]"
        red = "yes" if c.repro_verified_red else "no"
        table.add_row(
            c.case_id,
            res,
            red,
            str(c.attempts),
            str(c.lines_changed),
            f"{c.risk_score}/100",
            f"{c.latency_ms} ms",
        )
    console.print(table)
    if args.out:
        args.out.parent.mkdir(parents=True, exist_ok=True)
        args.out.write_text(json.dumps(bench.model_dump(), indent=2), encoding="utf-8")
    return 0 if bench.resolved_cases == bench.total_cases else 1


def _cmd_run(args: argparse.Namespace, console: Console) -> int:
    if args.issue_file:
        data = json.loads(args.issue_file.read_text(encoding="utf-8"))
        issue = IssueSpec.model_validate(data)
    else:
        issue = IssueSpec(
            title=args.title or "Reported bug",
            description=args.issue or "",
            error_trace=args.trace or "",
            expected_behavior=args.expected or "",
            target_hints=args.hint or [],
        )

    client = OpenRouterClient(
        repro_model=args.repro_model,
        patch_model=args.patch_model,
        debug_model=args.debug_model,
    )
    try:
        pilot = PatchPilot(client=client, max_retries=args.max_retries, context_budget_tokens=args.budget)
        report = pilot.run(args.repo, issue, apply_patch=args.apply, test_targets=args.test_target)
    finally:
        client.close()

    _print_report(console, report)
    if args.out:
        args.out.parent.mkdir(parents=True, exist_ok=True)
        args.out.write_text(json.dumps(report.model_dump(), indent=2), encoding="utf-8")
    if args.pr_out:
        args.pr_out.parent.mkdir(parents=True, exist_ok=True)
        args.pr_out.write_text(report.pr_markdown, encoding="utf-8")
    return 0 if report.resolved else 1


def main() -> int:
    parser = argparse.ArgumentParser(
        prog="patchpilot",
        description="Autonomous issue-to-tested-PR engine with repro-first verification and rollback.",
    )
    parser.add_argument("--demo", action="store_true", help="Run offline end-to-end demo (no API key needed).")
    parser.add_argument("--out", type=Path, default=None, help="Write JSON report path (for --demo).")

    sub = parser.add_subparsers(dest="command")

    p_demo = sub.add_parser("demo", help="Run offline end-to-end demo.")
    p_demo.add_argument("--out", type=Path, default=None, help="Write JSON report path.")

    p_bench = sub.add_parser("bench", help="Run built-in seeded bug benchmark suite.")
    p_bench.add_argument("--out", type=Path, default=None, help="Write benchmark JSON report path.")

    p_run = sub.add_parser("run", help="Run PatchPilot against a real repository using OpenRouter.")
    p_run.add_argument("--repo", type=Path, required=True, help="Target git/Python repository path.")
    p_run.add_argument("--issue-file", type=Path, default=None, help="Path to IssueSpec JSON file.")
    p_run.add_argument("--title", default=None, help="Issue title.")
    p_run.add_argument("--issue", default=None, help="Issue description text.")
    p_run.add_argument("--trace", default=None, help="Error traceback text.")
    p_run.add_argument("--expected", default=None, help="Expected behavior.")
    p_run.add_argument("--hint", action="append", default=None, help="Target file hint (repeatable).")
    p_run.add_argument("--test-target", action="append", default=None, help="Existing pytest file to run alongside repro test (repeatable).")
    p_run.add_argument("--repro-model", default="openrouter/free")
    p_run.add_argument("--patch-model", default="openrouter/free")
    p_run.add_argument("--debug-model", default="openrouter/free")
    p_run.add_argument("--max-retries", type=int, default=3)
    p_run.add_argument("--budget", type=int, default=3500, help="Context packing token budget.")
    p_run.add_argument("--apply", action="store_true", help="Copy verified patch back to source repo.")
    p_run.add_argument("--out", type=Path, default=None, help="Write JSON report path.")
    p_run.add_argument("--pr-out", type=Path, default=None, help="Write Markdown PR description path.")

    args = parser.parse_args()
    console = Console()

    if args.command == "bench":
        return _cmd_bench(args, console)
    if args.command == "run":
        return _cmd_run(args, console)
    return _cmd_demo(args, console)


if __name__ == "__main__":
    raise SystemExit(main())

