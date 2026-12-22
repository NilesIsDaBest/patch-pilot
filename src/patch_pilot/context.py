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


def extract_relevant_windows(source: str, query_tokens: set[str], max_chars: int) -> str:
    """When a file is too large for full context, extract the highest-scoring AST function/method windows."""
    if len(source) <= max_chars:
        return source
    try:
        tree = ast.parse(source)
    except SyntaxError:
        return source[:max_chars]

    lines = source.splitlines()
    scored_nodes: list[tuple[float, int, int, str]] = []
    for node in ast.walk(tree):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            start = max(1, node.lineno)
            end = min(len(lines), getattr(node, "end_lineno", node.lineno))
            snippet = "\n".join(lines[start - 1 : end])
            name_lower = node.name.lower()
            body_tokens = {t.lower() for t in _TOKEN_RE.findall(snippet)}
            score = 0.0
            for qt in query_tokens:
                if qt in name_lower:
                    score += 8.0
                if qt in body_tokens:
                    score += 1.0
            if score > 0:
                scored_nodes.append((score, start, end, snippet))

    if not scored_nodes:
        return source[:max_chars]

    scored_nodes.sort(key=lambda item: (-item[0], item[1]))
    chosen: list[tuple[int, int, str]] = []
    used = 0
    for _score, start, end, snippet in scored_nodes:
        # Cap any single massive method so multiple relevant blocks can fit
        if len(snippet) > max_chars and not chosen:
            chosen.append((start, end, snippet[:max_chars]))
            used += max_chars
            break
        if used + len(snippet) + 80 > max_chars:
            continue
        chosen.append((start, end, snippet))
        used += len(snippet) + 80

    chosen.sort(key=lambda item: item[0])
    parts = [f"# ... lines {start}-{end} ...\n{snip}" for start, end, snip in chosen]
    return "\n\n".join(parts)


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
        remaining_tokens = max(0, budget_tokens - used)
        toks = estimate_tokens(content)
        if toks > remaining_tokens and remaining_tokens >= 250:
            # Slice large files into AST function/method windows instead of skipping or blowing up context
            content = extract_relevant_windows(content, q_tokens, max_chars=remaining_tokens * 4)
            toks = estimate_tokens(content)
        if packed and used + toks > budget_tokens:
            continue
        if not packed and toks > budget_tokens:
            content = extract_relevant_windows(content, q_tokens, max_chars=budget_tokens * 4)
            toks = estimate_tokens(content)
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

