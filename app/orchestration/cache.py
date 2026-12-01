"""Deterministic cache keys (spec §14).

Keys are SHA-256 over canonical JSON, never Python ``hash()`` (which is
salted per process). Callers pass every input that changes the output:
document version, issue context, analysis kind, model digest, prompt and
schema versions, generation config and upstream result hashes.
"""

from __future__ import annotations

import hashlib
import json
from typing import Any


def canonical_json(value: Any) -> str:
    """Serialize ``value`` so equal inputs always produce identical text."""

    return json.dumps(
        value,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
        allow_nan=False,
        default=_default,
    )


def cache_key(**parts: Any) -> str:
    """Return the hex SHA-256 of the canonical JSON of the named parts."""

    if not parts:
        raise ValueError("cache_key needs at least one input part")
    return hashlib.sha256(canonical_json(parts).encode("utf-8")).hexdigest()


def _default(value: Any) -> Any:
    if isinstance(value, (set, frozenset)):
        return sorted(value, key=canonical_json)
    isoformat = getattr(value, "isoformat", None)
    if callable(isoformat):
        return isoformat()
    model_dump = getattr(value, "model_dump", None)
    if callable(model_dump):
        return model_dump(mode="json")
    raise TypeError(f"cannot build a cache key from {type(value).__name__}")
