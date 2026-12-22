from __future__ import annotations

import json
import os
import re
import time
from typing import Any, Protocol, TypeVar

import httpx
from pydantic import BaseModel, ValidationError

from patch_pilot.schemas import ContextBundle, IssueSpec, PatchPlan, ReproPlan

T = TypeVar("T", bound=BaseModel)

_FENCE_RE = re.compile(r"```(?:json)?\s*(\{.*?\})\s*```", re.DOTALL)


def _extract_json_object(raw: str | None) -> str:
    if not raw:
        return ""
    raw = raw.strip()
    m = _FENCE_RE.search(raw)
    if m:
        return m.group(1)
    decoder = json.JSONDecoder()
    for match in re.finditer(r"\{", raw):
        try:
            obj, end_idx = decoder.raw_decode(raw, match.start())
            if isinstance(obj, dict):
                return raw[match.start() : end_idx]
        except json.JSONDecodeError:
            continue
    return raw


class LLMCallMeta(BaseModel):
    model: str
    latency_ms: int
    prompt_tokens: int
    completion_tokens: int


class PilotLLMClient(Protocol):
    def write_repro(self, issue: IssueSpec, context: ContextBundle) -> tuple[ReproPlan, LLMCallMeta]: ...
    def propose_patch(
        self,
        issue: IssueSpec,
        context: ContextBundle,
        repro: ReproPlan,
        error_tail: str,
        attempt: int,
    ) -> tuple[PatchPlan, LLMCallMeta]: ...
    def close(self) -> None: ...


class OpenRouterClient:
    """Persistent OpenRouter client with strict Pydantic validation, 429/5xx retry+fallback, and 1 schema-repair retry."""

    def __init__(
        self,
        api_key: str | None = None,
        repro_model: str = "openrouter/free",
        patch_model: str = "openrouter/free",
        debug_model: str = "openrouter/free",
        fallback_models: list[str] | None = None,
        base_url: str = "https://openrouter.ai/api/v1/chat/completions",
        timeout_s: float = 90.0,
    ) -> None:
        self.api_key = api_key or os.environ.get("OPENROUTER_API_KEY", "")
        if not self.api_key:
            raise ValueError("OPENROUTER_API_KEY is not set. Pass --demo for offline mode.")
        self.repro_model = repro_model
        self.patch_model = patch_model
        self.debug_model = debug_model
        self.fallback_models = fallback_models if fallback_models is not None else [
            "nvidia/nemotron-3.5-super-vl:free",
            "google/gemma-4-31b-it:free",
            "particle-ai/particle-1:free",
            "recursive/flint-v1.1:free",
            "openrouter/free",
        ]
        self.base_url = base_url
        self._http = httpx.Client(
            timeout=timeout_s,
            headers={
                "Authorization": f"Bearer {self.api_key}",
                "Content-Type": "application/json",
                "HTTP-Referer": "https://github.com/NilesIsDaBest/patch-pilot",
                "X-Title": "patch-pilot",
            },
        )

    def _chat(self, model: str, messages: list[dict[str, str]]) -> tuple[str, LLMCallMeta]:
        candidates = [model] + [m for m in self.fallback_models if m != model]
        last_exc: Exception | None = None
        for idx, cand_model in enumerate(candidates):
            t0 = time.perf_counter()
            try:
                resp = self._http.post(
                    self.base_url,
                    json={"model": cand_model, "messages": messages, "temperature": 0.1},
                )
                if resp.status_code in (429, 500, 502, 503, 504):
                    last_exc = httpx.HTTPStatusError(
                        f"HTTP {resp.status_code} from {cand_model}",
                        request=resp.request,
                        response=resp,
                    )
                    if idx + 1 < len(candidates):
                        time.sleep(min(1.5, 0.4 * (idx + 1)))
                        continue
                resp.raise_for_status()
                data = resp.json()
                msg = data["choices"][0].get("message") or {}
                content = msg.get("content")
                if content is None:
                    content = msg.get("reasoning") or ""
                if not isinstance(content, str):
                    content = json.dumps(content)
                usage = data.get("usage") or {}
                lat_ms = int((time.perf_counter() - t0) * 1000)
                meta = LLMCallMeta(
                    model=data.get("model", cand_model),
                    latency_ms=lat_ms,
                    prompt_tokens=int(usage.get("prompt_tokens", 0)),
                    completion_tokens=int(usage.get("completion_tokens", 0)),
                )
                return content, meta
            except httpx.TimeoutException as exc:
                last_exc = exc
                if idx + 1 < len(candidates):
                    continue
        if last_exc is not None:
            raise last_exc
        raise RuntimeError("No OpenRouter candidate models available.")

    def _complete_json(self, model: str, system: str, user: str, schema: type[T]) -> tuple[T, LLMCallMeta]:
        messages = [
            {"role": "system", "content": system},
            {"role": "user", "content": user},
        ]
        raw, meta = self._chat(model, messages)
        last_err: Exception | None = None
        for _ in range(2):
            try:
                parsed = json.loads(_extract_json_object(raw))
                return schema.model_validate(parsed), meta
            except (json.JSONDecodeError, ValidationError) as exc:
                last_err = exc
                messages.append({"role": "assistant", "content": raw})
                messages.append(
                    {
                        "role": "user",
                        "content": (
                            f"Your output failed JSON schema validation: {exc}\n"
                            f"Return ONLY valid JSON matching schema: {json.dumps(schema.model_json_schema())}"
                        ),
                    }
                )
                raw, meta2 = self._chat(model, messages)
                meta = LLMCallMeta(
                    model=meta2.model,
                    latency_ms=meta.latency_ms + meta2.latency_ms,
                    prompt_tokens=meta.prompt_tokens + meta2.prompt_tokens,
                    completion_tokens=meta.completion_tokens + meta2.completion_tokens,
                )
        raise RuntimeError(f"LLM failed to produce valid {schema.__name__}: {last_err}")

    def _format_context(self, context: ContextBundle) -> str:
        blocks = []
        for f in context.files_packed:
            blocks.append(f"### FILE: {f.path}\n```python\n{f.content}\n```")
        return "\n\n".join(blocks)

    def write_repro(self, issue: IssueSpec, context: ContextBundle) -> tuple[ReproPlan, LLMCallMeta]:
        system = (
            "You are a senior QA engineer. Write a minimal pytest reproduction test that FAILS on the current buggy code "
            "and PASSES once the bug is fixed. Return ONLY JSON with keys: test_path, test_content, rationale."
        )
        user = (
            f"Issue: {issue.title}\nDescription: {issue.description}\n"
            f"Expected: {issue.expected_behavior}\nError trace:\n{issue.error_trace}\n\n"
            f"Repository context:\n{self._format_context(context)}"
        )
        return self._complete_json(self.repro_model, system, user, ReproPlan)

    def propose_patch(
        self,
        issue: IssueSpec,
        context: ContextBundle,
        repro: ReproPlan,
        error_tail: str,
        attempt: int,
    ) -> tuple[PatchPlan, LLMCallMeta]:
        model = self.patch_model if attempt == 1 else self.debug_model
        system = (
            "You are a senior software engineer fixing a bug with a MINIMAL patch. "
            "Do not edit unrelated files. Prefer targeted search/replace edits via `edits` "
            "([{\"path\": \"...\", \"target\": \"exact existing snippet\", \"replacement\": \"new snippet\"}]). "
            "Use `files` ([{\"path\": \"...\", \"content\": \"full file\"}]) only for small files. "
            "Return ONLY JSON with keys: summary, edits, files."
        )
        user = (
            f"Issue: {issue.title}\nDescription: {issue.description}\n"
            f"Expected: {issue.expected_behavior}\nAttempt: {attempt}\n\n"
            f"Failing pytest output:\n{error_tail}\n\n"
            f"Reproduction test ({repro.test_path}):\n```python\n{repro.test_content}\n```\n\n"
            f"Repository context:\n{self._format_context(context)}"
        )
        return self._complete_json(model, system, user, PatchPlan)

    def close(self) -> None:
        self._http.close()


class ScriptedLLMClient:
    """Deterministic offline client for demos, benchmarks, and unit tests."""

    def __init__(self, repro: ReproPlan, patches: list[PatchPlan], model_name: str = "offline-demo") -> None:
        self._repro = repro
        self._patches = patches
        self._idx = 0
        self.model_name = model_name

    def write_repro(self, _issue: IssueSpec, _context: ContextBundle) -> tuple[ReproPlan, LLMCallMeta]:
        return self._repro, LLMCallMeta(model=f"{self.model_name}/repro", latency_ms=14, prompt_tokens=180, completion_tokens=70)

    def propose_patch(
        self,
        _issue: IssueSpec,
        _context: ContextBundle,
        _repro: ReproPlan,
        _error_tail: str,
        _attempt: int,
    ) -> tuple[PatchPlan, LLMCallMeta]:
        patch = self._patches[min(self._idx, len(self._patches) - 1)]
        self._idx += 1
        role = "patch" if self._idx == 1 else "debug"
        return patch, LLMCallMeta(model=f"{self.model_name}/{role}", latency_ms=18, prompt_tokens=260, completion_tokens=110)

    def close(self) -> None:
        return None

