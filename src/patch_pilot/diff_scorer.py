from __future__ import annotations

import difflib
import re

from patch_pilot.schemas import DiffRiskReport

_RISKY_PATTERNS: list[tuple[str, re.Pattern[str]]] = [
    ("subprocess_shell", re.compile(r"\bshell\s*=\s*True\b")),
    ("eval_or_exec", re.compile(r"\b(?:eval|exec)\s*\(")),
    ("sql_fstring", re.compile(r"execute\(\s*f['\"]", re.IGNORECASE)),
    (
        "potential_secret",
        re.compile(r"(?:api[_-]?key|secret|password|bearer\s+)[=:\s]+['\"]?[A-Za-z0-9_\-]{16,}", re.IGNORECASE),
    ),
]


def score_patch_diff(
    before_files: dict[str, str | None],
    after_files: dict[str, str | None],
    max_minimal_lines: int = 80,
) -> DiffRiskReport:
    chunks: list[str] = []
    added = 0
    removed = 0
    changed_files = 0
    flags: set[str] = set()

    for rel_path in sorted(set(before_files) | set(after_files)):
        old_text = before_files.get(rel_path) or ""
        new_text = after_files.get(rel_path) or ""
        if old_text == new_text:
            continue
        changed_files += 1
        diff_lines = list(
            difflib.unified_diff(
                old_text.splitlines(keepends=True),
                new_text.splitlines(keepends=True),
                fromfile=f"a/{rel_path}",
                tofile=f"b/{rel_path}",
            )
        )
        chunks.append("".join(diff_lines))
        for line in diff_lines:
            if line.startswith("+++ ") or line.startswith("--- ") or line.startswith("@@"):
                continue
            if line.startswith("+"):
                added += 1
                body = line[1:]
                for flag_name, pattern in _RISKY_PATTERNS:
                    if pattern.search(body):
                        flags.add(flag_name)
            elif line.startswith("-"):
                removed += 1

    churn = added + removed
    risk = min(25, churn // 10)
    if churn > max_minimal_lines:
        risk += 15
        flags.add("large_patch")
    if "potential_secret" in flags:
        risk += 40
    for f in ("subprocess_shell", "eval_or_exec", "sql_fstring"):
        if f in flags:
            risk += 20

    risk_score = min(100, risk)
    if risk_score >= 60:
        level = "high"
    elif risk_score >= 30:
        level = "medium"
    else:
        level = "low"

    return DiffRiskReport(
        files_changed=changed_files,
        lines_added=added,
        lines_removed=removed,
        risk_score=risk_score,
        risk_level=level,
        flags=sorted(flags),
        unified_diff="".join(chunks),
    )

