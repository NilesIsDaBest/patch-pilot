from __future__ import annotations

import re
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path

from patch_pilot.schemas import TestRunResult

_IGNORE_DIRS = {
    ".git",
    "__pycache__",
    ".pytest_cache",
    ".mypy_cache",
    ".venv",
    "venv",
    "node_modules",
    ".patch_pilot_runs",
    "dist",
    "build",
    "models",
    "cache",
    "scratch",
}
_IGNORE_EXTS = (".pyc", ".exe", ".dll", ".pth", ".pt", ".onnx", ".bin", ".safetensors", ".wav", ".mp3", ".mp4")
_FAILED_COUNT_RE = re.compile(r"\b(\d+) failed\b")
_ERROR_COUNT_RE = re.compile(r"\b(\d+) errors?\b")
_PASSED_COUNT_RE = re.compile(r"\b(\d+) passed\b")


def _ignore_filter(_dir: str, names: list[str]) -> set[str]:
    return {n for n in names if n in _IGNORE_DIRS or n.lower().endswith(_IGNORE_EXTS)}


def parse_pytest_counts(output: str) -> tuple[int, int]:
    failed = sum(int(m.group(1)) for m in _FAILED_COUNT_RE.finditer(output))
    failed += sum(int(m.group(1)) for m in _ERROR_COUNT_RE.finditer(output))
    passed = sum(int(m.group(1)) for m in _PASSED_COUNT_RE.finditer(output))
    return passed, failed


class IsolatedSandbox:
    """Isolated temp copy of a repository with path-traversal guards and allowlisted pytest runner."""

    def __init__(self, source_repo: Path) -> None:
        self.source_repo = source_repo.resolve()
        self._tmpdir = tempfile.TemporaryDirectory(prefix="patch_pilot_", ignore_cleanup_errors=True)
        self.root = Path(self._tmpdir.name).resolve() / "repo"
        shutil.copytree(self.source_repo, self.root, ignore=_ignore_filter)

    def resolve_safe(self, rel_path: str) -> Path:
        if not rel_path or rel_path.startswith(("/", "\\")):
            raise ValueError(f"Unsafe absolute path rejected: {rel_path}")
        candidate = (self.root / rel_path).resolve()
        try:
            candidate.relative_to(self.root)
        except ValueError as exc:
            raise ValueError(f"Path traversal rejected: {rel_path}") from exc
        return candidate

    def read_file(self, rel_path: str) -> str:
        target = self.resolve_safe(rel_path)
        return target.read_text(encoding="utf-8")

    def write_file(self, rel_path: str, content: str) -> None:
        target = self.resolve_safe(rel_path)
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content, encoding="utf-8")

    def snapshot_files(self, rel_paths: list[str]) -> dict[str, str | None]:
        snap: dict[str, str | None] = {}
        for rel in rel_paths:
            target = self.resolve_safe(rel)
            snap[rel] = target.read_text(encoding="utf-8") if target.exists() else None
        return snap

    def restore_files(self, snapshot: dict[str, str | None]) -> None:
        for rel, content in snapshot.items():
            target = self.resolve_safe(rel)
            if content is None:
                if target.exists():
                    target.unlink()
            else:
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_text(content, encoding="utf-8")

    def run_pytest(self, targets: list[str] | None = None, timeout_s: int = 45) -> TestRunResult:
        cmd: list[str] = [sys.executable, "-m", "pytest", "-q", "--tb=short"]
        if targets:
            for t in targets:
                safe = self.resolve_safe(t)
                cmd.append(str(safe.relative_to(self.root)))
        t0 = time.perf_counter()
        try:
            proc = subprocess.run(
                cmd,
                cwd=str(self.root),
                capture_output=True,
                text=True,
                timeout=timeout_s,
                shell=False,
                check=False,
            )
            output = (proc.stdout or "") + (("\n" + proc.stderr) if proc.stderr else "")
            exit_code = proc.returncode
        except subprocess.TimeoutExpired as exc:
            output = f"pytest timed out after {timeout_s}s\n{exc.stdout or ''}\n{exc.stderr or ''}"
            exit_code = 124
        dur_ms = int((time.perf_counter() - t0) * 1000)
        passed_cnt, failed_cnt = parse_pytest_counts(output)
        tail = output.strip()[-1800:]
        return TestRunResult(
            command=" ".join(cmd[1:]),
            exit_code=exit_code,
            passed=(exit_code == 0),
            failed_count=failed_cnt if exit_code != 0 else 0,
            passed_count=passed_cnt,
            duration_ms=dur_ms,
            output_tail=tail,
        )

    def apply_to_source(self, rel_paths: list[str]) -> list[str]:
        applied: list[str] = []
        for rel in rel_paths:
            src_file = self.resolve_safe(rel)
            dst_file = (self.source_repo / rel).resolve()
            dst_file.relative_to(self.source_repo)
            if src_file.exists():
                dst_file.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(src_file, dst_file)
                applied.append(rel)
        return applied

    def close(self) -> None:
        self._tmpdir.cleanup()

    def __enter__(self) -> IsolatedSandbox:
        return self

    def __exit__(self, *_args: object) -> None:
        self.close()

