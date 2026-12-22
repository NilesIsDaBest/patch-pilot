from __future__ import annotations

import ast
import re
from pathlib import Path

from patch_pilot.schemas import ContextBundle, IssueSpec, PackedFile

_IGNORE_PARTS = {
    ".git",
    "__pycache__",
    ".pytest_cache",
    ".mypy_cache",
    ".venv",
    "venv",
    "node_modules",
    "dist",
    "build",
}
_TOKEN_RE = re.compile(r"[a-zA-Z_][a-zA-Z0-9_]*")
_STOPWORDS = {
    "the", "and", "for", "with", "that", "this", "from", "when", "should", "does",
    "not", "but", "into", "file", "line", "error", "none", "true", "false", "def",
    "class", "return", "import", "test", "bug", "fix",
}


def estimate_tokens(text: str) -> int:
    return max(1, len(text) // 4)


def extract_python_symbols(source: str) -> list[str]:
    try:
        tree = ast.parse(source)
    except SyntaxError:
        return []
    symbols: list[str] = []
    for node in ast.walk(tree):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            symbols.append(node.name)
    return sorted(set(symbols))


def _query_tokens(issue: IssueSpec) -> set[str]:
    blob = f"{issue.title} {issue.description} {issue.error_trace} {issue.expected_behavior}"
    return {t.lower() for t in _TOKEN_RE.findall(blob) if len(t) >= 3 and t.lower() not in _STOPWORDS}


def pack_repo_context(repo_root: Path, issue: IssueSpec, budget_tokens: int = 3500) -> ContextBundle:
    q_tokens = _query_tokens(issue)
    hints = {h.replace("\\", "/").lower() for h in issue.target_hints}
    trace_lower = issue.error_trace.lower()

    candidates: list[tuple[float, str, list[str], str]] = []
    for path in sorted(repo_root.rglob("*.py")):
        if any(part in _IGNORE_PARTS for part in path.parts):
            continue
        rel = path.relative_to(repo_root).as_posix()
        try:
            content = path.read_text(encoding="utf-8")
        except OSError:
            continue
        symbols = extract_python_symbols(content)
        sym_lower = {s.lower() for s in symbols}
        path_lower = rel.lower()
        body_tokens = {t.lower() for t in _TOKEN_RE.findall(content)}

        score = 0.0
        if path_lower in hints or any(h in path_lower for h in hints):
            score += 20.0
        if path.name.lower() in trace_lower or path_lower in trace_lower:
            score += 15.0
        score += len(q_tokens & sym_lower) * 4.0
        score += min(10.0, len(q_tokens & body_tokens) * 0.8)
        if not path_lower.startswith("tests/"):
            score += 0.5  # slight preference for implementation over tests when tied

        candidates.append((score, rel, symbols, content))

    candidates.sort(key=lambda item: (-item[0], item[1]))

    packed: list[PackedFile] = []
    used = 0
    for score, rel, symbols, content in candidates:
        toks = estimate_tokens(content)
        if packed and used + toks > budget_tokens:
            continue
        packed.append(
            PackedFile(
                path=rel,
                score=round(score, 2),
                symbols=symbols,
                estimated_tokens=toks,
                content=content,
            )
        )
        used += toks
        if used >= budget_tokens:
            break

    return ContextBundle(
        total_tokens=used,
        budget_tokens=budget_tokens,
        files_considered=len(candidates),
        files_packed=packed,
    )

