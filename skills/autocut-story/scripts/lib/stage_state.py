"""Per-output stage ledger (`stages.json`, schema `stages_v1`)."""
from __future__ import annotations

import hashlib
import json
import os
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, Iterable, Mapping, Optional, Sequence

from lib.runtime import atomic_write_json, sha256, stamp

SCHEMA = "stages_v1"
LEDGER = "stages.json"
ERROR_CHARS = 4000

STAGES = ("original", "analysis", "cluster", "assign", "draft", "picture", "preview", "shotcut")


def _now() -> str:
    return datetime.now().isoformat(timespec="seconds")


def signature_of(**parts: Any) -> str:
    body = {key: value for key, value in parts.items() if value is not None}
    text = json.dumps(body, ensure_ascii=False, sort_keys=True, default=str)
    return "sha256:" + hashlib.sha256(text.encode("utf8")).hexdigest()[:32]


def ledger_path(output_dir: Path) -> Path:
    return Path(output_dir) / LEDGER


def load(output_dir: Path) -> Dict[str, Any]:
    path = ledger_path(output_dir)
    if not path.is_file():
        return {"schema": SCHEMA, "stages": {}}
    try:
        doc = json.loads(path.read_text(encoding="utf8"))
    except (OSError, ValueError):
        return {"schema": SCHEMA, "stages": {}}
    if not isinstance(doc, dict) or doc.get("schema") != SCHEMA:
        return {"schema": SCHEMA, "stages": {}}
    doc.setdefault("stages", {})
    return doc


def dump(doc: Dict[str, Any], output_dir: Path, source_dir: Any = None) -> Path:
    path = ledger_path(output_dir)
    out = dict(doc)
    out["schema"] = SCHEMA
    out["updated_at"] = _now()
    return atomic_write_json(path, stamp(out, source_dir))


def record(output_dir: Path, stage: str, *, signature: str,
           artifacts: Optional[Mapping[str, Path]] = None,
           status: str = "ok", detail: str = "", error: str = "",
           source_dir: Any = None) -> Dict[str, Any]:
    if stage not in STAGES:
        raise ValueError(f"Unknown stage: {stage!r}")
    if status not in ("ok", "failed", "running"):
        raise ValueError(f"Unknown status: {status!r}")
    output_dir = Path(output_dir)
    doc = load(output_dir)
    digests: Dict[str, str] = {}
    for rel, path in (artifacts or {}).items():
        p = Path(path)
        if not p.is_file():
            raise FileNotFoundError(f"Artifact for stage {stage} missing: {p}")
        digests[str(rel)] = sha256(p)
    previous = doc["stages"].get(stage) or {}
    row = {
        "status": status,
        "signature": signature,
        "artifacts": digests,
        "detail": detail,
        "started_at": (previous.get("started_at")
                       if status == "running" and previous.get("status") == "running" else _now()),
        "finished_at": None if status == "running" else _now(),
    }
    if error:
        row["error"] = str(error)[:ERROR_CHARS]
    doc["stages"][stage] = row
    dump(doc, output_dir, source_dir=source_dir)
    return row


def begin(output_dir: Path, stage: str, *, signature: str = "", source_dir: Any = None) -> Dict[str, Any]:
    return record(output_dir, stage, signature=signature, status="running", source_dir=source_dir)


def fail(output_dir: Path, stage: str, *, signature: str = "", error: str, source_dir: Any = None) -> Dict[str, Any]:
    return record(output_dir, stage, signature=signature, status="failed", error=str(error), source_dir=source_dir)


def stage_row(output_dir: Path, stage: str) -> Dict[str, Any]:
    return (load(output_dir).get("stages") or {}).get(stage) or {}


def ok(output_dir: Path, stage: str, signature: str) -> bool:
    row = stage_row(output_dir, stage)
    if row.get("status") != "ok" or row.get("signature") != signature:
        return False
    for rel, digest in (row.get("artifacts") or {}).items():
        path = Path(output_dir) / rel
        if not path.is_file() or sha256(path) != digest:
            return False
    return True


def completed(output_dir: Path, stages: Iterable[str] = STAGES) -> bool:
    return all(stage_row(output_dir, stage).get("status") == "ok" for stage in stages)
