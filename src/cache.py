from __future__ import annotations

import hashlib
import json
from pathlib import Path
from typing import Any, Callable

CACHE_SCHEMA = "1.0"


def sha256_file(path: Path, chunk: int = 1 << 20) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        while True:
            buf = f.read(chunk)
            if not buf:
                break
            h.update(buf)
    return h.hexdigest()


def sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def params_hash(params: dict[str, Any]) -> str:
    canonical = json.dumps(params, sort_keys=True, ensure_ascii=False, default=str)
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()[:12]


class StageCache:
    """Disk cache keyed by (audio_hash, step, params_hash).

    Layout:
        <root>/<audio_hash>/<step>.<params_hash>.json
    """

    def __init__(self, root: Path, audio_hash: str, *, enabled: bool = True):
        self.root = Path(root)
        self.audio_hash = audio_hash
        self.enabled = enabled
        self.dir = self.root / audio_hash
        if enabled:
            self.dir.mkdir(parents=True, exist_ok=True)

    def _path(self, step: str, params: dict[str, Any]) -> Path:
        return self.dir / f"{step}.{params_hash(params)}.json"

    def get(self, step: str, params: dict[str, Any]) -> Any | None:
        if not self.enabled:
            return None
        p = self._path(step, params)
        if not p.exists():
            return None
        try:
            return json.loads(p.read_text(encoding="utf-8"))
        except (json.JSONDecodeError, OSError):
            return None

    def put(self, step: str, params: dict[str, Any], value: Any) -> None:
        if not self.enabled:
            return
        p = self._path(step, params)
        payload = {
            "cache_schema": CACHE_SCHEMA,
            "step": step,
            "params": params,
            "value": value,
        }
        tmp = p.with_suffix(p.suffix + ".tmp")
        tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
        tmp.replace(p)

    def compute(
        self,
        step: str,
        params: dict[str, Any],
        producer: Callable[[], Any],
    ) -> Any:
        hit = self.get(step, params)
        if hit is not None:
            return hit["value"]
        value = producer()
        self.put(step, params, value)
        return value

    def binary_path(self, name: str) -> Path:
        """Stable path for non-JSON artifacts (e.g. normalized wav)."""
        return self.dir / name
