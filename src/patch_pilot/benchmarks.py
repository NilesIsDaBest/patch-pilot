from __future__ import annotations

import tempfile
from dataclasses import dataclass
from pathlib import Path

from patch_pilot.llm import ScriptedLLMClient
from patch_pilot.orchestrator import PatchPilot
from patch_pilot.schemas import BenchmarkCaseResult, BenchmarkReport, FilePatch, IssueSpec, PatchPlan, ReproPlan


@dataclass
class SeededBugCase:
    case_id: str
    files: dict[str, str]
    issue: IssueSpec
    repro: ReproPlan
    patches: list[PatchPlan]


def build_builtin_cases() -> list[SeededBugCase]:
    return [
        SeededBugCase(
            case_id="discount-clamp",
            files={
                "pricing.py": (
                    "def apply_discount(price: float, percent: float) -> float:\n"
                    "    return round(price * (1 - percent / 100), 2)\n"
                ),
                "tests/test_pricing.py": (
                    "from pricing import apply_discount\n\n"
                    "def test_standard_discount():\n"
                    "    assert apply_discount(100.0, 20.0) == 80.0\n"
                ),
            },
            issue=IssueSpec(
                issue_id="bug-101",
                title="Negative discount total when percent > 100",
                description="apply_discount(50, 150) returns -25.0 instead of clamping at 0.0.",
                expected_behavior="Clamp discount percent to [0, 100] and never return negative price.",
                target_hints=["pricing.py"],
            ),
            repro=ReproPlan(
                test_path="tests/test_repro_discount.py",
                test_content=(
                    "from pricing import apply_discount\n\n"
                    "def test_repro_discount_clamps_over_100():\n"
                    "    assert apply_discount(50.0, 150.0) == 0.0\n"
                ),
                rationale="Proves discount over 100% produces negative price.",
            ),
            patches=[
                # Attempt 1 intentionally forgets lower bound / returns wrong value
                PatchPlan(
                    summary="Clamp percent loosely (attempt 1 still buggy for negative percent check).",
                    files=[
                        FilePatch(
                            path="pricing.py",
                            content=(
                                "def apply_discount(price: float, percent: float) -> float:\n"
                                "    return round(price - percent, 2)\n"
                            ),
                        )
                    ],
                ),
                # Attempt 2 properly clamps percent and price
                PatchPlan(
                    summary="Clamp discount percentage to [0.0, 100.0] so prices never go negative.",
                    files=[
                        FilePatch(
                            path="pricing.py",
                            content=(
                                "def apply_discount(price: float, percent: float) -> float:\n"
                                "    pct = max(0.0, min(100.0, percent))\n"
                                "    return round(max(0.0, price * (1 - pct / 100)), 2)\n"
                            ),
                        )
                    ],
                ),
            ],
        ),
        SeededBugCase(
            case_id="slugify-collapse",
            files={
                "text_utils.py": (
                    "def slugify(text: str) -> str:\n"
                    "    return text.strip().lower().replace(' ', '-')\n"
                ),
                "tests/test_text_utils.py": (
                    "from text_utils import slugify\n\n"
                    "def test_basic_slug():\n"
                    "    assert slugify('Hello World') == 'hello-world'\n"
                ),
            },
            issue=IssueSpec(
                issue_id="bug-102",
                title="slugify keeps repeated hyphens and punctuation",
                description="slugify('Hello,  World!!') returns 'hello,--world!!'.",
                expected_behavior="Lowercase alphanumeric words separated by single hyphens.",
                target_hints=["text_utils.py"],
            ),
            repro=ReproPlan(
                test_path="tests/test_repro_slugify.py",
                test_content=(
                    "from text_utils import slugify\n\n"
                    "def test_repro_punctuation_and_spaces():\n"
                    "    assert slugify('Hello,  World!!') == 'hello-world'\n"
                ),
                rationale="Proves punctuation and repeated whitespace leak into slugs.",
            ),
            patches=[
                PatchPlan(
                    summary="Replace non-alphanumeric runs with single hyphens using regex.",
                    files=[
                        FilePatch(
                            path="text_utils.py",
                            content=(
                                "import re\n\n"
                                "def slugify(text: str) -> str:\n"
                                "    return re.sub(r'[^a-z0-9]+', '-', text.lower()).strip('-')\n"
                            ),
                        )
                    ],
                )
            ],
        ),
    ]


def run_builtin_benchmark() -> BenchmarkReport:
    cases = build_builtin_cases()
    results: list[BenchmarkCaseResult] = []
    for case in cases:
        with tempfile.TemporaryDirectory(prefix=f"pp_bench_{case.case_id}_") as tmp:
            repo_dir = Path(tmp)
            for rel, content in case.files.items():
                p = repo_dir / rel
                p.parent.mkdir(parents=True, exist_ok=True)
                p.write_text(content, encoding="utf-8")
            client = ScriptedLLMClient(repro=case.repro, patches=case.patches, model_name="demo-bench")
            pilot = PatchPilot(client=client, max_retries=3)
            rep = pilot.run(repo_dir, case.issue)
            results.append(
                BenchmarkCaseResult(
                    case_id=case.case_id,
                    title=case.issue.title,
                    resolved=rep.resolved,
                    repro_verified_red=rep.repro_verified_red,
                    attempts=rep.attempts,
                    rollbacks=rep.rollbacks,
                    lines_changed=rep.diff_risk.lines_added + rep.diff_risk.lines_removed,
                    risk_score=rep.diff_risk.risk_score,
                    latency_ms=rep.total_latency_ms,
                )
            )
    resolved_cnt = sum(1 for r in results if r.resolved)
    total = len(results)
    return BenchmarkReport(
        total_cases=total,
        resolved_cases=resolved_cnt,
        pass_at_1=round(resolved_cnt / total, 4) if total else 0.0,
        avg_attempts=round(sum(r.attempts for r in results) / total, 2) if total else 0.0,
        avg_lines_changed=round(sum(r.lines_changed for r in results) / total, 2) if total else 0.0,
        total_latency_ms=sum(r.latency_ms for r in results),
        cases=results,
    )

