"""Model router: self-hosted first (Ollama or vLLM), hosted Claude only as a fallback.

Every call returns the parsed, schema-validated object plus a `CallRecord` with provider,
tokens, latency, cost and the reason a fallback happened, so cost-per-lead is measured, not guessed.
"""
from __future__ import annotations

import json
import time
from dataclasses import asdict, dataclass, field
from typing import Optional, Protocol, Type, TypeVar

import httpx
from pydantic import BaseModel, ValidationError

from .config import HOSTED_PRICES_USD_PER_MTOK, USD_TO_GBP, Settings, settings

T = TypeVar("T", bound=BaseModel)


class LLMError(RuntimeError):
    def __init__(self, msg: str, record: "CallRecord | None" = None):
        super().__init__(msg)
        self.record = record


@dataclass
class CallRecord:
    step: str
    provider: str            # "local" | "hosted"
    model: str
    ok: bool
    latency_s: float
    input_tokens: int = 0
    output_tokens: int = 0
    cost_gbp: float = 0.0
    attempts: int = 1
    error: Optional[str] = None
    fallback_reason: Optional[str] = None

    def to_dict(self) -> dict:
        return asdict(self)


class Provider(Protocol):
    name: str
    model: str

    def complete(self, system: str, user: str, schema: Type[T]) -> tuple[T, CallRecord]: ...


def _schema_for_prompt(schema: Type[BaseModel]) -> str:
    return json.dumps(schema.model_json_schema(), indent=None)


class LocalProvider:
    """Any OpenAI-compatible server: Ollama (http://localhost:11434/v1) or vLLM (http://host:8000/v1)."""

    name = "local"

    def __init__(self, cfg: Settings = settings, client: httpx.Client | None = None):
        self.cfg = cfg
        self.model = cfg.local_model
        self.client = client or httpx.Client(base_url=cfg.local_base_url, timeout=cfg.local_timeout_s)

    def warmup(self, timeout_s: float = 300) -> float:
        """Load the model into GPU memory before real traffic; a cold load can exceed the request timeout."""
        t0 = time.perf_counter()
        self.client.post("/chat/completions", timeout=timeout_s, json={
            "model": self.model, "max_tokens": 1, "messages": [{"role": "user", "content": "ok"}]}).raise_for_status()
        return time.perf_counter() - t0

    def complete(self, system: str, user: str, schema: Type[T], step: str = "") -> tuple[T, CallRecord]:
        messages = [
            {"role": "system", "content": system + "\n\nRespond with ONLY a JSON object matching this JSON schema:\n"
                                         + _schema_for_prompt(schema)},
            {"role": "user", "content": user},
        ]
        rec = CallRecord(step=step, provider=self.name, model=self.model, ok=False, latency_s=0.0, attempts=0)
        last_err = ""
        t0 = time.perf_counter()
        for attempt in range(2):  # one repair retry on invalid output
            rec.attempts = attempt + 1
            payload = {
                "model": self.model,
                "messages": messages,
                "temperature": 0,
                # Constrained decoding: supported by Ollama (>=0.5) and vLLM (guided decoding).
                "response_format": {"type": "json_schema",
                                    "json_schema": {"name": schema.__name__, "schema": schema.model_json_schema()}},
            }
            r = self.client.post("/chat/completions", json=payload)
            r.raise_for_status()
            data = r.json()
            usage = data.get("usage") or {}
            rec.input_tokens += int(usage.get("prompt_tokens", 0))
            rec.output_tokens += int(usage.get("completion_tokens", 0))
            text = data["choices"][0]["message"]["content"] or ""
            try:
                obj = schema.model_validate_json(_strip_fences(text))
                rec.ok = True
                break
            except ValidationError as e:
                last_err = str(e)[:500]
                messages += [{"role": "assistant", "content": text},
                             {"role": "user", "content": f"That JSON was invalid: {last_err}\nReturn corrected JSON only."}]
        rec.latency_s = time.perf_counter() - t0
        rec.cost_gbp = rec.latency_s / 3600 * self.cfg.local_gpu_cost_per_hour_gbp
        if not rec.ok:
            rec.error = f"invalid_output: {last_err}"
            raise LLMError(rec.error, record=rec)
        return obj, rec


def _strip_fences(text: str) -> str:
    t = text.strip()
    if t.startswith("```"):
        t = t.split("\n", 1)[1] if "\n" in t else t
        t = t.rsplit("```", 1)[0]
    return t.strip()


class HostedProvider:
    """Anthropic Claude via the official SDK, with native structured outputs."""

    name = "hosted"

    def __init__(self, cfg: Settings = settings, client=None):
        import anthropic

        self.cfg = cfg
        self.model = cfg.hosted_model
        self.client = client or anthropic.Anthropic()

    def complete(self, system: str, user: str, schema: Type[T], step: str = "") -> tuple[T, CallRecord]:
        t0 = time.perf_counter()
        resp = self.client.messages.parse(
            model=self.model,
            max_tokens=4096,
            system=system,
            messages=[{"role": "user", "content": user}],
            output_format=schema,
            output_config={"effort": "low"},  # extraction/drafting is a low-effort task
        )
        rec = CallRecord(step=step, provider=self.name, model=self.model, ok=False,
                         latency_s=time.perf_counter() - t0,
                         input_tokens=resp.usage.input_tokens, output_tokens=resp.usage.output_tokens)
        if resp.stop_reason == "refusal" or resp.parsed_output is None:
            rec.error = f"stop_reason={resp.stop_reason}"
            raise LLMError(rec.error)
        in_p, out_p = HOSTED_PRICES_USD_PER_MTOK.get(self.model, (4.0, 20.0))
        rec.cost_gbp = (rec.input_tokens * in_p + rec.output_tokens * out_p) / 1e6 * USD_TO_GBP
        rec.ok = True
        return resp.parsed_output, rec


@dataclass
class Router:
    """Try the local model; on error, timeout or invalid output fall back to the hosted model."""

    local: Provider
    hosted: Optional[Provider] = None
    calls: list[CallRecord] = field(default_factory=list)

    def complete(self, step: str, system: str, user: str, schema: Type[T]) -> T:
        t0 = time.perf_counter()
        try:
            obj, rec = self.local.complete(system, user, schema, step=step)
            self.calls.append(rec)
            return obj
        except Exception as e:  # noqa: BLE001 - any local failure is a fallback trigger
            reason = f"{type(e).__name__}: {e}"[:300]
            rec = getattr(e, "record", None) or CallRecord(step=step, provider="local", model=self.local.model,
                                                           ok=False, latency_s=time.perf_counter() - t0)
            rec.error = reason
            self.calls.append(rec)
            if not self.hosted:
                raise LLMError(f"local model failed and no hosted fallback configured: {reason}") from e
        obj, rec = self.hosted.complete(system, user, schema, step=step)
        rec.fallback_reason = self.calls[-1].error
        self.calls.append(rec)
        return obj


def build_router(cfg: Settings = settings) -> Router:
    hosted = None
    if cfg.hosted_enabled:
        try:
            hosted = HostedProvider(cfg)
        except Exception:  # SDK missing or no credentials: run local-only
            hosted = None
    return Router(local=LocalProvider(cfg), hosted=hosted)
