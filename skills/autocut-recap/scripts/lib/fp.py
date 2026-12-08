"""Fingerprint and atomic-YAML helpers shared by the v2 task/materials contracts."""
from __future__ import annotations

import hashlib
import json
import os
import tempfile
from pathlib import Path
from typing import Any, Union

import yaml


def canonical_json_sha256(obj: Any) -> str:
    """SHA-256 hex digest of a canonical JSON serialization (sorted keys, no spaces)."""
    payload = json.dumps(obj, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def fingerprint_parts(*parts: Any) -> str:
    """Short content fingerprint (sha256[:16]) over parts joined with '|' (None -> empty)."""
    joined = "|".join("" if part is None else str(part) for part in parts)
    return hashlib.sha256(joined.encode("utf-8")).hexdigest()[:16]


def atomic_write_yaml(path: Union[str, Path], obj: Any) -> Path:
    """Write YAML atomically using temp file + fsync + os.replace (mirrors atomic_write_json)."""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(dir=str(path.parent), prefix=path.name + ".", suffix=".part")
    tmp = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            yaml.safe_dump(
                obj,
                handle,
                allow_unicode=True,
                sort_keys=False,
                default_flow_style=False,
            )
            handle.flush()
            try:
                os.fsync(handle.fileno())
            except OSError:
                pass
        os.replace(tmp, path)
    finally:
        if tmp.exists():
            tmp.unlink(missing_ok=True)
    return path
