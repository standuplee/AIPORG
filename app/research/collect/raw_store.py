"""Content-addressed raw payload files.

A payload is written to a temp file, fsynced and renamed before its
reference is returned, so the DB never points at a half-written file
(spec §12). The same payload always maps to the same file, which makes a
re-run of a page idempotent.
"""

from __future__ import annotations

import hashlib
import os
from pathlib import Path
from typing import Any

from app.orchestration.cache import canonical_json


class RawStore:
    def __init__(self, root: Path) -> None:
        self.root = Path(root)

    def put(self, payload: Any) -> str:
        data = canonical_json(payload).encode("utf-8")
        digest = hashlib.sha256(data).hexdigest()
        ref = f"{digest[:2]}/{digest}.json"
        path = self.root / ref
        if path.exists():
            return ref
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_name(f"{path.name}.{os.getpid()}.tmp")
        with open(tmp, "wb") as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp, path)
        return ref

    def get(self, ref: str) -> bytes:
        return (self.root / ref).read_bytes()
