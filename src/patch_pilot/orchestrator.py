from __future__ import annotations

import time
import uuid
from collections.abc import Callable
from pathlib import Path

from patch_pilot.context import pack_repo_context
from patch_pilot.diff_scorer import score_patch_diff
from patch_pilot.llm import PilotLLMClient
from patch_pilot.sandbox import IsolatedSandbox
from patch_pilot.schemas import DiffRiskReport, IssueSpec, PatchReport, RunEvent


class PatchPilot:
    """Repro-first, sandboxed, rollback-capable autonomous bug-fixing engine."""

    def __init__(
        self,
        client: PilotLLMClient,
        max_retries: int = 3,
        context_budget_tokens: int = 3500,
        on_event: Callable[[RunEvent], None] | None = None,
    ) -> None:
        self.client = client
        self.max_retries = max_retries
        self.context_budget_tokens = context_budget_tokens
        self.on_event = on_event

    def _emit(
        self,
        events: list[RunEvent],
        stage: str,
        status: str,
        detail: str = "",
        latency_ms: int = 0,
        prompt_tokens: int = 0,
        completion_tokens: int = 0,
        model: str = "local",
    ) -> None:
        ev = RunEvent(
            seq=len(events) + 1,
            stage=stage,  # type: ignore[arg-type]
            status=status,  # type: ignore[arg-type]
            latency_ms=latency_ms,
            prompt_tokens=prompt_tokens,
            completion_tokens=completion_tokens,
            model=model,
            detail=detail,
        )
        events.append(ev)
        if self.on_event is not None:
            self.on_event(ev)

    def _build_pr_markdown(
        self,
        issue: IssueSpec,
        resolved: bool,
        repro_path: str,
        attempts: int,
        rollbacks: int,
        diff_risk: DiffRiskReport,
        summary: str,
        failure_reason: str,
    ) -> str:
        badge = "RESOLVED & VERIFIED" if resolved else "UNRESOLVED"
        lines = [
            f"## [{badge}] Fix: {issue.title}",
            "",
            f"- **Issue ID:** `{issue.issue_id}`",
            f"- **Reproduction test:** `{repro_path or 'n/a'}` (verified failing before patch)",
            f"- **Attempts:** {attempts} · **Rollbacks:** {rollbacks}",
            f"- **Diff:** {diff_risk.files_changed} file(s), +{diff_risk.lines_added}/-{diff_risk.lines_removed}",
            f"- **Risk Score:** `{diff_risk.risk_score}/100 ({diff_risk.risk_level.upper()})`"
            + (f" · Flags: `{', '.join(diff_risk.flags)}`" if diff_risk.flags else ""),
            "",
            "### Summary",
            summary or failure_reason or "No summary produced.",
        ]
        if diff_risk.unified_diff:
            lines.extend(["", "### Unified Diff", "```diff", diff_risk.unified_diff.rstrip(), "```"])
        return "\n".join(lines)

    def run(
        self,
        repo_path: Path,
        issue: IssueSpec,
        apply_patch: bool = False,
        test_targets: list[str] | None = None,
    ) -> PatchReport:
        t_start = time.perf_counter()
        run_id = f"pp-{uuid.uuid4().hex[:8]}"
        events: list[RunEvent] = []
        rollbacks = 0
        attempts = 0
        resolved = False
        repro_verified_red = False
        repro_path = ""
        summary = ""
        failure_reason = ""
        diff_risk = DiffRiskReport()
        touched_paths: set[str] = set()

        self._emit(events, "issue_ingested", "ok", detail=f"{issue.issue_id}: {issue.title}")

        with IsolatedSandbox(repo_path) as sandbox:
            ctx = pack_repo_context(sandbox.root, issue, budget_tokens=self.context_budget_tokens)
            self._emit(
                events,
                "context_packed",
                "ok",
                detail=f"Packed {len(ctx.files_packed)}/{ctx.files_considered} files (~{ctx.total_tokens} tok)",
            )

            # Step 1: Write reproduction test
            repro_plan, repro_meta = self.client.write_repro(issue, ctx)
            repro_path = repro_plan.test_path
            sandbox.write_file(repro_path, repro_plan.test_content)
            self._emit(
                events,
                "repro_written",
                "ok",
                detail=f"Wrote {repro_path}",
                latency_ms=repro_meta.latency_ms,
                prompt_tokens=repro_meta.prompt_tokens,
                completion_tokens=repro_meta.completion_tokens,
                model=repro_meta.model,
            )

            # Step 2: Repro-first gate — test MUST fail before patching
            red_run = sandbox.run_pytest([repro_path])
            if red_run.passed:
                self._emit(
                    events,
                    "repro_failed_gate",
                    "error",
                    detail="Reproduction test passed on unpatched code; refusing to apply blind fix.",
                    latency_ms=red_run.duration_ms,
                )
                failure_reason = "Reproduction test did not fail before patching."
            else:
                repro_verified_red = True
                self._emit(
                    events,
                    "repro_verified_red",
                    "ok",
                    detail=f"Repro failed as expected ({red_run.failed_count or 1} failing)",
                    latency_ms=red_run.duration_ms,
                )

                # Capture baseline for final diff calculation
                original_snapshot: dict[str, str | None] = {}
                best_failed = max(1, red_run.failed_count)
                last_error_tail = red_run.output_tail

                # Step 3: Patch -> verify -> self-heal loop with regression rollback
                for attempt in range(1, self.max_retries + 1):
                    attempts = attempt
                    patch_plan, p_meta = self.client.propose_patch(
                        issue, ctx, repro_plan, last_error_tail, attempt
                    )
                    summary = patch_plan.summary
                    patch_paths = sorted(
                        {fp.path for fp in patch_plan.files} | {ed.path for ed in patch_plan.edits}
                    )
                    for p in patch_paths:
                        if p not in original_snapshot:
                            original_snapshot[p] = sandbox.snapshot_files([p])[p]
                    attempt_snapshot = sandbox.snapshot_files(patch_paths)

                    edit_errors: list[str] = []
                    for fp in patch_plan.files:
                        sandbox.write_file(fp.path, fp.content)
                        touched_paths.add(fp.path)

                    for ed in patch_plan.edits:
                        current = sandbox.read_file(ed.path)
                        count = current.count(ed.target)
                        if count == 0:
                            edit_errors.append(f"Target snippet not found in {ed.path}")
                            continue
                        if count > 1:
                            edit_errors.append(f"Target snippet matched {count} times in {ed.path}; must be unique")
                            continue
                        sandbox.write_file(ed.path, current.replace(ed.target, ed.replacement, 1))
                        touched_paths.add(ed.path)

                    self._emit(
                        events,
                        "patch_applied",
                        "warn" if edit_errors else "ok",
                        detail=(
                            f"Attempt {attempt}: {len(patch_plan.files)} file(s), {len(patch_plan.edits)} edit(s)"
                            + (f" ({'; '.join(edit_errors)})" if edit_errors else "")
                        ),
                        latency_ms=p_meta.latency_ms,
                        prompt_tokens=p_meta.prompt_tokens,
                        completion_tokens=p_meta.completion_tokens,
                        model=p_meta.model,
                    )

                    if edit_errors:
                        sandbox.restore_files(attempt_snapshot)
                        last_error_tail = "Search/replace edit failed:\n" + "\n".join(edit_errors)
                        continue

                    # Run repro + optional targeted existing tests (or full suite if omitted)
                    run_targets = sorted({repro_path, *test_targets}) if test_targets else None
                    test_res = sandbox.run_pytest(run_targets)
                    if test_res.passed:
                        resolved = True
                        self._emit(
                            events,
                            "tests_run",
                            "ok",
                            detail=f"Attempt {attempt}: ALL PASSED ({test_res.passed_count} passed)",
                            latency_ms=test_res.duration_ms,
                        )
                        break

                    cur_failed = max(1, test_res.failed_count)
                    self._emit(
                        events,
                        "tests_run",
                        "warn",
                        detail=f"Attempt {attempt}: FAILED ({cur_failed} failing)",
                        latency_ms=test_res.duration_ms,
                    )

                    if attempt > 1 and cur_failed > best_failed:
                        sandbox.restore_files(attempt_snapshot)
                        rollbacks += 1
                        self._emit(
                            events,
                            "rollback",
                            "warn",
                            detail=f"Regression detected ({cur_failed} > {best_failed}); rolled back attempt {attempt}",
                        )
                    else:
                        best_failed = min(best_failed, cur_failed)
                    last_error_tail = test_res.output_tail

                # Step 4: Score minimal diff against original source
                if touched_paths:
                    after_snapshot = sandbox.snapshot_files(sorted(touched_paths))
                    diff_risk = score_patch_diff(original_snapshot, after_snapshot)
                    self._emit(
                        events,
                        "diff_scored",
                        "ok" if diff_risk.risk_level == "low" else "warn",
                        detail=f"{diff_risk.files_changed} file(s), +{diff_risk.lines_added}/-{diff_risk.lines_removed}, risk={diff_risk.risk_score}/100 ({diff_risk.risk_level})",
                    )

                if resolved and apply_patch:
                    to_apply = sorted(touched_paths | ({repro_path} if repro_path else set()))
                    sandbox.apply_to_source(to_apply)

                if not resolved and not failure_reason:
                    failure_reason = f"Tests still failing after {attempts} attempt(s)."

        total_latency_ms = int((time.perf_counter() - t_start) * 1000)
        total_p = sum(e.prompt_tokens for e in events)
        total_c = sum(e.completion_tokens for e in events)
        pr_md = self._build_pr_markdown(
            issue=issue,
            resolved=resolved,
            repro_path=repro_path,
            attempts=attempts,
            rollbacks=rollbacks,
            diff_risk=diff_risk,
            summary=summary,
            failure_reason=failure_reason,
        )
        self._emit(
            events,
            "report_ready",
            "ok" if resolved else "error",
            detail="PR report generated" if resolved else failure_reason,
        )

        return PatchReport(
            run_id=run_id,
            issue=issue,
            resolved=resolved,
            repro_verified_red=repro_verified_red,
            repro_test_path=repro_path,
            attempts=attempts,
            rollbacks=rollbacks,
            total_latency_ms=total_latency_ms,
            total_prompt_tokens=total_p,
            total_completion_tokens=total_c,
            summary=summary,
            diff_risk=diff_risk,
            events=events,
            pr_markdown=pr_md,
            failure_reason=failure_reason,
        )

