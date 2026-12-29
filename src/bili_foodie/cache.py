"""Versioned per-stage and per-pair disk JSON cache."""

from __future__ import annotations

import hashlib
import json
import re
from pathlib import Path
from typing import Any, TypeVar

from pydantic import BaseModel

T = TypeVar("T", bound=BaseModel)


def compute_cache_key(parts: dict[str, Any]) -> str:
    """Compute a stable SHA-256 hex digest for cache invalidation."""
    encoded = json.dumps(parts, sort_keys=True, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def _safe_segment(text: str) -> str:
    return re.sub(r"[^A-Za-z0-9._-]+", "_", text).strip("_") or "default"


def cache_scope_id(bvid: str, page: int = 1) -> str:
    """Return page-scoped cache directory identifier so ?p=1 and ?p=N never collide."""
    return f"{bvid}_p{int(page)}" if int(page) > 1 else bvid


class StageCache:
    """Stores versioned stage Pydantic snapshots and reusable pair-level lookups on disk."""

    def __init__(self, root_dir: Path) -> None:
        self.root_dir = Path(root_dir)
        self.root_dir.mkdir(parents=True, exist_ok=True)
        self._pairs_dir = self.root_dir / "_pairs"
        self._pairs_dir.mkdir(parents=True, exist_ok=True)

    def video_dir(self, bvid: str) -> Path:
        path = self.root_dir / _safe_segment(bvid)
        path.mkdir(parents=True, exist_ok=True)
        return path

    def stage_path(self, bvid: str, stage: str) -> Path:
        return self.video_dir(bvid) / f"{_safe_segment(stage)}.json"

    def save(self, bvid: str, stage: str, cache_key: str, data: BaseModel) -> Path:
        path = self.stage_path(bvid, stage)
        envelope = {
            "cache_key": cache_key,
            "payload": data.model_dump(mode="json"),
        }
        tmp = path.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(envelope, ensure_ascii=False, indent=2), encoding="utf-8")
        tmp.replace(path)
        return path

    def load(self, bvid: str, stage: str, cache_key: str, model_cls: type[T]) -> T | None:
        path = self.stage_path(bvid, stage)
        if not path.exists():
            return None
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return None
        if not isinstance(raw, dict) or raw.get("cache_key") != cache_key:
            return None
        payload = raw.get("payload")
        if payload is None:
            return None
        return model_cls.model_validate(payload)

    def load_any_key(self, bvid: str, stage: str, model_cls: type[T]) -> T | None:
        """Load cached stage payload regardless of cache_key (for --from-stage resumes)."""
        path = self.stage_path(bvid, stage)
        if not path.exists():
            return None
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return None
        payload = raw.get("payload") if isinstance(raw, dict) else None
        if payload is None:
            return None
        return model_cls.model_validate(payload)

    def _pair_path(self, key: str) -> Path:
        digest = hashlib.sha256(key.encode("utf-8")).hexdigest()
        return self._pairs_dir / f"{digest}.json"

    def save_pair(self, key: str, value: dict[str, Any]) -> None:
        path = self._pair_path(key)
        tmp = path.with_suffix(".json.tmp")
        tmp.write_text(json.dumps({"key": key, "value": value}, ensure_ascii=False), encoding="utf-8")
        tmp.replace(path)

    def load_pair(self, key: str) -> dict[str, Any] | None:
        path = self._pair_path(key)
        if not path.exists():
            return None
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return None
        if isinstance(raw, dict) and raw.get("key") == key and isinstance(raw.get("value"), dict):
            return raw["value"]
        return None
