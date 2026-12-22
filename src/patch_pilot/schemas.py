from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, Field


class IssueSpec(BaseModel):
    issue_id: str = "issue-1"
    title: str
    description: str
    error_trace: str = ""
    expected_behavior: str = ""
    target_hints: list[str] = Field(default_factory=list)


class FilePatch(BaseModel):
    path: str
    content: str


class FileEdit(BaseModel):
    path: str
    target: str
    replacement: str


class ReproPlan(BaseModel):
    test_path: str
    test_content: str
    rationale: str = ""


class PatchPlan(BaseModel):
    summary: str
    files: list[FilePatch] = Field(default_factory=list)
    edits: list[FileEdit] = Field(default_factory=list)


class PackedFile(BaseModel):
    path: str
    score: float
    symbols: list[str] = Field(default_factory=list)
    estimated_tokens: int
    content: str


class ContextBundle(BaseModel):
    total_tokens: int
    budget_tokens: int
    files_considered: int
    files_packed: list[PackedFile] = Field(default_factory=list)


class TestRunResult(BaseModel):
    command: str
    exit_code: int
    passed: bool
    failed_count: int = 0
    passed_count: int = 0
    duration_ms: int
    output_tail: str


class DiffRiskReport(BaseModel):
    files_changed: int = 0
    lines_added: int = 0
    lines_removed: int = 0
    risk_score: int = Field(default=0, ge=0, le=100)
    risk_level: Literal["low", "medium", "high"] = "low"
    flags: list[str] = Field(default_factory=list)
    unified_diff: str = ""


class RunEvent(BaseModel):
    seq: int
    stage: Literal[
        "issue_ingested",
        "context_packed",
        "repro_written",
        "repro_verified_red",
        "repro_failed_gate",
        "patch_applied",
        "tests_run",
        "rollback",
        "diff_scored",
        "report_ready",
    ]
    status: Literal["ok", "warn", "error"]
    latency_ms: int = 0
    prompt_tokens: int = 0
    completion_tokens: int = 0
    model: str = "local"
    detail: str = ""


class PatchReport(BaseModel):
    run_id: str
    issue: IssueSpec
    resolved: bool
    repro_verified_red: bool
    repro_test_path: str = ""
    attempts: int = 0
    rollbacks: int = 0
    total_latency_ms: int = 0
    total_prompt_tokens: int = 0
    total_completion_tokens: int = 0
    summary: str = ""
    diff_risk: DiffRiskReport = Field(default_factory=DiffRiskReport)
    events: list[RunEvent] = Field(default_factory=list)
    pr_markdown: str = ""
    failure_reason: str = ""


class BenchmarkCaseResult(BaseModel):
    case_id: str
    title: str
    resolved: bool
    repro_verified_red: bool
    attempts: int
    rollbacks: int
    lines_changed: int
    risk_score: int
    latency_ms: int


class BenchmarkReport(BaseModel):
    total_cases: int
    resolved_cases: int
    pass_at_1: float
    avg_attempts: float
    avg_lines_changed: float
    total_latency_ms: int
    cases: list[BenchmarkCaseResult] = Field(default_factory=list)

