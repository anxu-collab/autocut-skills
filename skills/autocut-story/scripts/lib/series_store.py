"""Series-level single source of truth (`series/<name>-<hash8>/record.json`, schema `series_v1`).

All title generation is performed by the host Agent; this module handles deterministic
validation, hallucinated-surname filtering, revision tracking, cover adoption, and gate flags.
"""
from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import shutil
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence

from lib import cover_engine
from lib.runtime import atomic_write_json, norm_dir, stamp

LOG = logging.getLogger("autocut_skill.series")

RECORD_FILE = "record.json"
SCHEMA = "series_v1"
PROJECTION = "series_title.json"

_HALLUCINATED_SURNAME_RE = re.compile(
    r"[老小阿][赵钱孙李周吴郑王冯陈褚卫蒋沈韩杨朱秦尤许何吕施张孔曹严华金魏陶姜谢邹喻柏水窦章云苏潘葛范彭郎鲁韦昌马苗方俞任袁柳鲍史唐费廉岑薛雷贺倪汤滕殷罗毕郝邬安常乐于时傅皮卞齐康伍余元卜顾孟平黄和穆萧尹]"
)


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def source_key(source_dir: Any) -> str:
    return hashlib.sha256(norm_dir(source_dir).encode("utf-8")).hexdigest()[:16]


def same_dir(left: Any, right: Any) -> bool:
    a, b = str(left or "").strip(), str(right or "").strip()
    return bool(a and b) and norm_dir(a) == norm_dir(b)


def _slug(name: str) -> str:
    cleaned = re.sub(r'[\\/:*?"<>|\r\n]+', "_", str(name).strip()).strip(" ._")
    return cleaned[:60] or "series"


def source_name(directory: Any) -> str:
    return re.sub(r"-[0-9a-fA-F]{8,}$", "", Path(directory).name).strip()


def series_dir_for(series_root: Path, source_dir: Any, key: Optional[str] = None) -> Path:
    name = source_name(source_dir) or Path(source_dir).name
    return Path(series_root).resolve() / (_slug(name) + "-" + (key or source_key(source_dir))[:8])


def find_series_dir(series_root: Path, source_dir: Any) -> Path:
    root = Path(series_root).resolve()
    expected = series_dir_for(root, source_dir)
    if expected.is_dir():
        return expected
    if root.is_dir():
        for record_path in sorted(root.glob("*/" + RECORD_FILE)):
            try:
                saved = json.loads(record_path.read_text(encoding="utf8"))
            except (OSError, ValueError):
                continue
            if same_dir(saved.get("source_dir"), source_dir):
                return record_path.parent
    return expected


def validate_title(title: Any) -> str:
    if not isinstance(title, str):
        raise ValueError("Title must be a string")
    title = title.strip()
    if not title or len(title) > 40 or any(c in title for c in '\\/:*?"<>|\r\n'):
        raise ValueError("Title must be a single line of 1-40 chars without forbidden filename characters")
    return title


def check_hallucinated_surname(title: str, original_name: str, evidence: str = "") -> List[str]:
    """Return any '老/小/阿 + surname' tokens in title not supported by original_name or evidence."""
    facts = f"{original_name} {evidence or ''}"
    return [m for m in _HALLUCINATED_SURNAME_RE.findall(title) if m not in facts]


def cover_rel(sdir: Path, path: Path) -> str:
    sdir, path = Path(sdir).resolve(), Path(path).resolve()
    try:
        return path.relative_to(sdir).as_posix()
    except ValueError:
        return path.as_posix()


def cover_file(sdir: Path, record: Dict[str, Any]) -> Optional[Path]:
    raw = str((record.get("cover") or {}).get("file") or "").strip()
    if not raw:
        return None
    sdir = Path(sdir)
    rel = Path(raw)
    if rel.is_absolute():
        if rel.is_file():
            return rel
        for cand in (sdir / rel.name, sdir / "history" / rel.name):
            if cand.is_file():
                return cand
        return sdir / rel.name
    return sdir / rel


def empty_record(source_dir: Any) -> Dict[str, Any]:
    return {
        "schema": SCHEMA,
        "source_dir": norm_dir(source_dir),
        "source_name": source_name(source_dir),
        "created_at": _now(),
        "updated_at": _now(),
        "title": None,
        "title_history": [],
        "candidates": None,
        "receipt": None,
        "cover": None,
        "jobs": [],
    }


def derive_flags(record: Dict[str, Any], source_dir: Any = None, sdir: Optional[Path] = None) -> Dict[str, Any]:
    title = record.get("title") or {}
    text = str(title.get("title") or "")
    revision = int(title.get("revision") or 0)
    title_ok = bool(text) and revision >= 1
    valid = title_ok and (source_dir is None or same_dir(record.get("source_dir"), source_dir))
    cover = record.get("cover") or {}
    cover_ok = stale = False
    issue = ""
    cover_revision = cover.get("title_revision") if cover else None
    if cover:
        cpath = (cover_file(sdir, record) if sdir is not None
                 else (Path(str(cover.get("file") or "")) if cover.get("file") else None))
        if cpath is None or not cpath.is_file():
            issue = "missing"
        elif cover.get("title_revision") is not None and revision and int(cover["title_revision"]) != revision:
            stale, issue = True, "stale_title"
        elif str(cover.get("status") or "") != "adopted":
            issue = "rejected"
        else:
            cover_ok = True
    need = reason = ""
    if not title_ok:
        need, reason = "title", "Series title has not been committed yet"
    elif not valid:
        need, reason = "title", "Series record source_dir does not match current source directory"
    elif stale:
        need = "cover_stale"
        reason = f"Cover targets title v{cover_revision}, current title is v{revision}; regenerate cover"
    elif not cover_ok:
        need = "cover"
        reason = (f"Title v{revision} has no adopted cover yet" if issue in ("missing", "")
                  else f"Cover unavailable ({issue}); regenerate cover")
    return {
        "title_ok": title_ok,
        "valid": valid,
        "cover_ok": cover_ok,
        "cover_stale": stale,
        "gate_ok": not need,
        "need": need,
        "reason": reason,
        "cover_issue": issue,
        "cover_title_revision": cover_revision,
    }


def read_record(sdir: Path) -> Dict[str, Any]:
    path = Path(sdir) / RECORD_FILE
    if not path.is_file():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf8"))
    except (OSError, ValueError) as exc:
        raise RuntimeError(f"Corrupted series record: {path}") from exc
    if not isinstance(data, dict) or data.get("schema") != SCHEMA:
        raise RuntimeError(f"Invalid series record schema: {path}")
    return data


def write_record(sdir: Path, record: Dict[str, Any]) -> Dict[str, Any]:
    sdir = Path(sdir)
    record["updated_at"] = _now()
    record["flags"] = derive_flags(record, sdir=sdir)
    stamp(record, record.get("source_dir"))
    atomic_write_json(sdir / RECORD_FILE, record)
    return record


def _move_to_history(path: Path, history: Path) -> Path:
    history.mkdir(parents=True, exist_ok=True)
    target = history / path.name
    index = 2
    while target.exists():
        target = history / f"{path.stem}.{index}{path.suffix}"
        index += 1
    shutil.move(str(path), str(target))
    return target


def _retire_cover(sdir: Path, reason: str) -> None:
    sdir = Path(sdir)
    record = read_record(sdir)
    cover_block = dict(record.get("cover") or {})
    current = cover_file(sdir, record)
    history = sdir / "history"
    moved = ""
    if current and current.is_file():
        moved = str(_move_to_history(current, history))
        sidecar = current.with_suffix(".json")
        if sidecar.is_file():
            _move_to_history(sidecar, history)
    if cover_block:
        cover_block.update({
            "file": cover_rel(sdir, Path(moved)) if moved else str(cover_block.get("file") or ""),
            "status": "retired",
            "retired_at": _now(),
            "retire_reason": str(reason or ""),
        })
        record["cover"] = cover_block
        write_record(sdir, record)


def commit_title(
    series_root: Path,
    source_dir: Path,
    *,
    chosen_title: str,
    candidates: Optional[Sequence[str]] = None,
    cover_style: str = cover_engine.DEFAULT_GENRE,
    evidence: str = "",
    method: str = "agent",
    job_id: str = "",
    work_dir: Optional[Path] = None,
    allow_same_as_original: bool = False,
) -> Dict[str, Any]:
    """Validate and commit Agent-generated (or manual) title into series_v1 record.json."""
    source = Path(source_dir).resolve()
    if not source.is_dir():
        raise RuntimeError(f"Source directory does not exist: {source}")
    original = source_name(source)
    if not original:
        raise ValueError("Cannot infer original drama name from source directory")

    method = str(method or "agent")
    if method not in ("agent", "manual", "directory"):
        raise ValueError(f"Unknown title method: {method}")

    if cover_style not in cover_engine.GENRES:
        raise ValueError(f"Unknown cover_style: {cover_style} (allowed: {', '.join(sorted(cover_engine.GENRES))})")

    final_title = validate_title(chosen_title)
    if method == "agent":
        if not allow_same_as_original and final_title == original:
            raise ValueError(f"Agent title must differ from original directory title: {original!r}")
        bad_names = check_hallucinated_surname(final_title, original, evidence)
        if bad_names:
            raise ValueError(
                f"Title contains unsupported surname address(es) {bad_names} not present in original title or evidence"
            )

    clean_candidates: List[str] = []
    for item in (candidates or [final_title]):
        t = validate_title(item)
        if method == "agent" and check_hallucinated_surname(t, original, evidence):
            continue
        if t not in clean_candidates:
            clean_candidates.append(t)
    if final_title not in clean_candidates:
        clean_candidates.insert(0, final_title)

    sdir = find_series_dir(series_root, source)
    sdir.mkdir(parents=True, exist_ok=True)
    record = read_record(sdir) or empty_record(source)
    if record.get("source_dir") and not same_dir(record.get("source_dir"), source):
        raise ValueError("Series record belongs to another drama directory")
    record["source_dir"] = norm_dir(source)
    record["source_name"] = original

    record["candidates"] = {
        "titles": clean_candidates[:5],
        "cover_style": cover_style,
        "evidence": str(evidence or "").strip(),
        "method": method,
        "model": "agent",
        "created_at": _now(),
    }
    record["receipt"] = {"status": "complete", "source_dir": str(source), "auto_retry": False}

    saved = record.get("title") or {}
    changed = False
    if saved and str(saved.get("title")) == final_title:
        old_rev = int(saved.get("revision") or 1)
        merged = dict(saved)
        merged.update({
            "method": method,
            "updated_at": _now(),
            "revision": old_rev,
            "cover_style_suggestion": cover_style,
            "cover_style_basis": "agent_with_evidence" if evidence else "agent_title_only",
        })
        record["title"] = merged
    else:
        old_rev = int(saved.get("revision") or 0) if saved else 0
        if saved:
            record["title_history"] = list(record.get("title_history") or []) + [
                {k: saved.get(k) for k in ("title", "method", "revision", "updated_at", "reason")}
            ]
        new_rev = old_rev + 1
        record["title"] = {
            "title": final_title,
            "method": method,
            "original_title": original,
            "revision": new_rev,
            "updated_at": _now(),
            "previous_revision": old_rev or None,
            "reason": "agent_commit" if method == "agent" else "manual_commit",
            "cover_style_suggestion": cover_style,
            "cover_style_basis": "agent_with_evidence" if evidence else "agent_title_only",
        }
        changed = old_rev > 0

    jobs = list(record.get("jobs") or [])
    if job_id and job_id not in jobs:
        jobs.append(job_id)
    record["jobs"] = jobs
    write_record(sdir, record)

    if changed:
        _retire_cover(sdir, "title_changed")

    if work_dir:
        project_to_work(sdir, Path(work_dir))

    return inspect(series_root, source)


def adopt_cover(
    series_root: Path,
    source_dir: Path,
    cover_path: Path,
    *,
    job_id: str = "",
    delivery_dir: Optional[Path] = None,
) -> Dict[str, Any]:
    """Adopt a verified Agent-generated cover into series_v1 record.json (and copy to delivery_dir if given)."""
    source, cover = Path(source_dir).resolve(), Path(cover_path).resolve()
    if not cover.is_file():
        raise FileNotFoundError(f"Cover image not found: {cover}")
    sdir = find_series_dir(series_root, source)
    record = read_record(sdir)
    if not record.get("title"):
        raise RuntimeError("Series has no committed title yet; commit title before adopting cover")
    revision = int(record["title"].get("revision") or 0)
    ok, sidecar, issue = cover_engine.review_cover(cover, title_revision=revision or None)
    if not ok:
        raise RuntimeError(f"Cover failed review ({issue}); deviation={sidecar.get('deviation')}")

    sdir.mkdir(parents=True, exist_ok=True)
    keep = {cover.name, cover.with_suffix(".json").name}
    history = sdir / "history"
    for stale in sdir.glob("series_cover_*"):
        if stale.is_file() and stale.name not in keep:
            _move_to_history(stale, history)
    for suffix in (".jpg", ".json"):
        origin = cover.with_suffix(suffix)
        if origin.is_file() and origin.resolve() != (sdir / origin.name).resolve():
            shutil.copy2(origin, sdir / origin.name)

    record = read_record(sdir)
    jobs = list(record.get("jobs") or [])
    if job_id and job_id not in jobs:
        jobs.append(job_id)
    record["source_dir"] = norm_dir(source)
    record["source_name"] = source_name(source)
    record["jobs"] = jobs
    record["cover"] = {
        "file": cover_rel(sdir, sdir / cover.name),
        "deviation": sidecar.get("deviation"),
        "title_revision": revision,
        "status": "adopted",
        "adopted_at": _now(),
        "retired_at": "",
        "retire_reason": "",
    }
    write_record(sdir, record)

    if delivery_dir:
        ddir = Path(delivery_dir).resolve()
        ddir.mkdir(parents=True, exist_ok=True)
        for suffix in (".jpg", ".json"):
            origin = (sdir / cover.name).with_suffix(suffix)
            if origin.is_file() and origin.resolve() != (ddir / origin.name).resolve():
                shutil.copy2(origin, ddir / origin.name)

    return inspect(series_root, source)


def project_to_work(sdir: Path, work_dir: Path) -> Path:
    record = read_record(sdir)
    if not record.get("title"):
        raise RuntimeError(f"Cannot project title: no title in {sdir}")
    payload = dict(record["title"])
    payload["source_dir"] = record.get("source_dir", "")
    target = Path(work_dir) / PROJECTION
    return atomic_write_json(target, stamp(payload, record.get("source_dir")))


def inspect(series_root: Path, source_dir: Any) -> Dict[str, Any]:
    source = Path(source_dir).resolve()
    sdir = find_series_dir(series_root, source)
    record = read_record(sdir)
    if not record or not same_dir(record.get("source_dir"), source):
        return {
            "exists": False,
            "valid": False,
            "cover_ready": False,
            "gate_ok": False,
            "need": "title",
            "reason": "No series record exists yet",
            "source_dir": norm_dir(source),
            "source_name": source_name(source),
            "series_dir": str(sdir),
            "title": "",
            "title_revision": 0,
            "title_candidates": [],
            "cover_style_suggestion": "",
            "cover": "",
            "cover_deviation": None,
            "cover_issue": "",
            "cover_title_revision": None,
        }
    title = record.get("title") or {}
    cands = record.get("candidates") or {}
    flags = derive_flags(record, source_dir=source, sdir=sdir)
    cover_block = record.get("cover") or {}
    cabs = cover_file(sdir, record)
    return {
        "exists": True,
        "valid": flags["valid"],
        "cover_ready": flags["cover_ok"],
        "gate_ok": flags["gate_ok"],
        "need": flags["need"],
        "reason": flags["reason"],
        "source_dir": norm_dir(source),
        "source_name": source_name(source),
        "series_dir": str(sdir),
        "record_path": str(sdir / RECORD_FILE),
        "title": str(title.get("title") or ""),
        "title_method": str(title.get("method") or ""),
        "title_revision": int(title.get("revision") or 0),
        "title_candidates": list(cands.get("titles") or []),
        "cover_style_suggestion": str(title.get("cover_style_suggestion") or cands.get("cover_style") or ""),
        "cover": str(cabs) if cabs else "",
        "cover_deviation": cover_block.get("deviation"),
        "cover_issue": flags["cover_issue"],
        "cover_title_revision": flags["cover_title_revision"],
        "jobs": list(record.get("jobs") or []),
    }
