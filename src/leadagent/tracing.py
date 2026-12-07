"""Langfuse tracing. Enabled when LANGFUSE_PUBLIC_KEY and LANGFUSE_SECRET_KEY are set
(LANGFUSE_HOST defaults to cloud; point it at your self-hosted Langfuse from docker-compose).
Without keys every call is a no-op, so the agent never depends on the tracing backend being up."""
from __future__ import annotations

import os
from contextlib import contextmanager
from datetime import datetime, timezone
from typing import Any, Iterator, Optional

from .config import USD_TO_GBP
from .llm import CallRecord


class _Null:
    id = None

    def __getattr__(self, _: str):
        return lambda *a, **k: _Null()


class Tracer:
    def __init__(self) -> None:
        self.client = None
        if os.getenv("LANGFUSE_PUBLIC_KEY") and os.getenv("LANGFUSE_SECRET_KEY"):
            try:
                from langfuse import Langfuse

                self.client = Langfuse()
            except Exception:
                self.client = None

    @property
    def enabled(self) -> bool:
        return self.client is not None

    def trace(self, name: str, **kw: Any):
        return self.client.trace(name=name, **kw) if self.client else _Null()

    @contextmanager
    def span(self, parent, name: str, input: Any = None) -> Iterator[Any]:
        s = parent.span(name=name, input=input)
        try:
            yield s
        except Exception as e:
            s.end(level="ERROR", status_message=str(e)[:500])
            raise
        else:
            s.end()

    def generation(self, parent, rec: CallRecord, input: Any = None, output: Any = None) -> None:
        end = datetime.now(timezone.utc)
        start = datetime.fromtimestamp(end.timestamp() - rec.latency_s, tz=timezone.utc)
        parent.generation(
            name=f"{rec.step}:{rec.provider}", model=rec.model, input=input, output=output,
            start_time=start, end_time=end,
            # Langfuse can't price a local model, so pass our own cost (Langfuse shows USD).
            usage={"input": rec.input_tokens, "output": rec.output_tokens, "unit": "TOKENS",
                   "total_cost": round((rec.cost_gbp or 0) / USD_TO_GBP, 8)},
            level="DEFAULT" if rec.ok else "ERROR", status_message=rec.error,
            metadata={"provider": rec.provider, "cost_gbp": rec.cost_gbp, "attempts": rec.attempts,
                      "fallback_reason": rec.fallback_reason},
        )

    def score(self, trace, name: str, value: float, comment: Optional[str] = None) -> None:
        if self.client and getattr(trace, "id", None):
            self.client.score(trace_id=trace.id, name=name, value=value, comment=comment)

    def flush(self) -> None:
        if self.client:
            self.client.flush()


tracer = Tracer()
