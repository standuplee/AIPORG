"""Record every LLM call of a research task (implementation spec §9: model, prompt version, input hash, duration).

``RecordingLLM`` wraps the Qwen service for one task. ``chat`` is timed and
logged, success or failure; ``expand`` runs the wrapped class's own
``expand`` against this wrapper so its two inner ``chat`` calls are logged
too. Each record is its own short transaction, outside the task's.
"""

from __future__ import annotations

import hashlib
import time
from typing import Any, Optional

from sqlalchemy import Engine, select

from app.orchestration.cache import cache_key, canonical_json
from app.orchestration.models import research_llm_calls
from app.orchestration.repository import Clock, _system_clock_ms


class LLMCallRepository:
    def __init__(self, engine: Engine, *, clock: Clock = _system_clock_ms) -> None:
        self._engine, self._clock = engine, clock

    def record(self, **values: Any) -> None:
        with self._engine.begin() as conn:
            conn.execute(research_llm_calls.insert().values(at_ms=self._clock(), **values))

    def calls(self, run_id: str) -> list[dict[str, Any]]:
        with self._engine.connect() as conn:
            rows = conn.execute(select(research_llm_calls).where(research_llm_calls.c.run_id == run_id)
                                .order_by(research_llm_calls.c.id)).mappings().all()
        return [dict(r) for r in rows]


class RecordingLLM:
    def __init__(self, inner, calls: LLMCallRepository, *, run_id: str, task_id: str, stage: str) -> None:
        self._inner, self._calls = inner, calls
        self._context = {"run_id": run_id, "task_id": task_id, "stage": stage}

    def __getattr__(self, name: str) -> Any:  # model, base_url, … come from the wrapped service
        return getattr(self._inner, name)

    async def chat(self, system: str, user: str, schema, **kwargs: Any) -> Any:
        started = time.monotonic()
        record = {
            **self._context,
            "model_id": str(getattr(self._inner, "model", type(self._inner).__name__)),
            "prompt_hash": hashlib.sha256(system.encode("utf-8")).hexdigest(),
            "schema_name": getattr(schema, "__name__", str(schema)),
            "input_hash": cache_key(system=system, user=user, schema=getattr(schema, "__name__", str(schema)),
                                    options=kwargs),
        }
        try:
            out = await self._inner.chat(system, user, schema, **kwargs)
        except Exception as exc:
            self._calls.record(**record, duration_ms=_ms(started), ok=0, error=f"{type(exc).__name__}: {exc}"[:2000],
                               output_hash=None)
            raise
        dumped = out.model_dump(mode="json") if hasattr(out, "model_dump") else out
        self._calls.record(**record, duration_ms=_ms(started), ok=1, error=None,
                           output_hash=hashlib.sha256(canonical_json(dumped).encode("utf-8")).hexdigest())
        return out

    async def expand(self, issue) -> Any:
        expand = getattr(type(self._inner), "expand", None)
        if expand is None:
            return await self._inner.expand(issue)
        return await expand(self, issue)


def _ms(started: float) -> int:
    return int((time.monotonic() - started) * 1000)


def unwrap(llm: Any) -> Optional[Any]:
    return getattr(llm, "_inner", None)
