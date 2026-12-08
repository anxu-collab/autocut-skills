"""Step 1 materials.yaml builder (design-v2/02 materials contract).

Produces the series-level materials.yaml from the per-source understanding artifacts
(asr_result.json / silence_periods.json / speech_boundary_anchors.json), the upstream
timeline_map.json segments (inverted to canonical episode time), and ffmpeg scene
detection. Paths recorded in materials.yaml are relative to the series directory.
"""
from __future__ import annotations

import copy
import math
import re
import subprocess
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Sequence

from lib.fp import atomic_write_yaml, canonical_json_sha256, fingerprint_parts
from lib.runtime import now_iso, read_json, safe_relative_path

# Version tag of every analysis parameter that affects generated artifacts
# (ASR bridge settings, scene-detect threshold, keyframe quality, boundary rules).
ANALYSIS_PARAMS_VERSION = "batch1-v1:asr=vendor_detect:scene_threshold=0.3:keyframe_q=3"

SCENE_THRESHOLD = 0.3
SCENE_TIMEOUT_SEC = 600.0
_RANGE_TOLERANCE_SEC = 0.05

_EPOCH_EPS = 1e-6


def analysis_fingerprint(source_sha256: str, params: Optional[Dict[str, Any]] = None) -> str:
    """Fingerprint of source content + analysis version + relevant config params."""
    if params:
        return fingerprint_parts(source_sha256, ANALYSIS_PARAMS_VERSION, canonical_json_sha256(params))
    return fingerprint_parts(source_sha256, ANALYSIS_PARAMS_VERSION)


def analysis_cache_dir_ok(source_work_dir: Path, source_sha256: str,
                          params: Optional[Dict[str, Any]] = None) -> bool:
    """True when analysis_fingerprint.json exists and matches the expected fingerprint."""
    doc = read_json(Path(source_work_dir) / "analysis_fingerprint.json")
    return bool(doc) and doc.get("fingerprint") == analysis_fingerprint(source_sha256, params)


def write_analysis_fingerprint(source_work_dir: Path, source_sha256: str,
                               params: Optional[Dict[str, Any]] = None) -> Path:
    from lib.runtime import atomic_write_json

    return atomic_write_json(Path(source_work_dir) / "analysis_fingerprint.json", {
        "fingerprint": analysis_fingerprint(source_sha256, params),
        "source_sha256": source_sha256,
        "params_version": ANALYSIS_PARAMS_VERSION,
        "params": params or {},
        "written_at": now_iso(),
    })


def ffprobe_media_info(ffprobe: str, video: Path) -> Dict[str, Any]:
    """duration/width/height via ffprobe; missing fields degrade to None."""
    out = subprocess.run(
        [ffprobe, "-v", "error", "-count_packets", "-select_streams", "v:0",
         "-show_entries", "stream=width,height:format=duration", "-of", "json", str(video)],
        capture_output=True, text=True, encoding="utf-8", errors="replace",
        timeout=120, check=False,
    )
    if out.returncode != 0:
        raise RuntimeError(f"ffprobe 解析失败：{video}\n{out.stderr.strip()[:400]}")
    import json

    doc = json.loads(out.stdout or "{}")
    fmt = doc.get("format") or {}
    stream = next(iter(doc.get("streams") or []), {})
    duration = float(fmt["duration"]) if fmt.get("duration") else None
    width = int(stream["width"]) if stream.get("width") else None
    height = int(stream["height"]) if stream.get("height") else None
    return {"duration_sec": round(duration, 3) if duration is not None else None,
            "width": width, "height": height}


# ---------------------------------------------------------------------------
# upstream_mappings: invert timeline_map segments (target = source / speed)
# ---------------------------------------------------------------------------

def _canonical_time(seg: Dict[str, Any], upstream_time: float) -> float:
    """Canonical (original-episode) time for an upstream time inside one segment."""
    return float(seg["source_in_sec"]) + (upstream_time - float(seg["target_start_sec"])) * float(seg["speed"])


def build_upstream_mappings(
    timeline_map_path: Path,
    upstream_source_id: str,
    recorded_sha: Optional[str],
    fresh_sha: Optional[str],
    manifest_sha: Optional[str],
) -> List[Dict[str, Any]]:
    """Invert timeline_map.json segments into per-cut-point canonical mappings.

    Verification per design-v2/02「判定细则（按实际使用区间）」: confirmed requires
    (1) upstream identity verified, (2) the interval fully covered by segments, and
    (3) unambiguous episode/time targets. Gaps between segments get explicit
    unknown entries (reason: gap); unverifiable identity -> identity_unverified;
    overlapping or inconsistent segments -> conflict.
    """
    tmap = read_json(timeline_map_path)
    if not tmap:
        raise FileNotFoundError(f"timeline_map.json 缺失或无效：{timeline_map_path}")
    segments = [
        seg for seg in (tmap.get("segments") or [])
        if all(k in seg for k in ("source_in_sec", "source_out_sec", "target_start_sec", "target_end_sec"))
    ]
    segments.sort(key=lambda s: float(s["target_start_sec"]))

    identity_verified: Optional[bool]
    if fresh_sha and (recorded_sha or manifest_sha):
        identity_verified = fresh_sha in {s for s in (recorded_sha, manifest_sha) if s}
    elif recorded_sha or manifest_sha:
        identity_verified = None  # cannot verify without the fresh hash
    else:
        identity_verified = None

    mappings: List[Dict[str, Any]] = []
    counter = 0
    prev_end: Optional[float] = None

    def _entry(upstream_range, canonical_episode_id, canonical_range, speed, verification, reason=None):
        nonlocal counter
        counter += 1
        row: Dict[str, Any] = {
            "mapping_id": f"MAP{counter:03d}",
            "upstream_source_id": upstream_source_id,
            "upstream_range_sec": [round(upstream_range[0], 6), round(upstream_range[1], 6)] if upstream_range else None,
            "canonical_episode_id": canonical_episode_id,
            "canonical_source_id": None,
            "canonical_range_sec": [round(canonical_range[0], 6), round(canonical_range[1], 6)] if canonical_range else None,
            "speed": round(speed, 6) if speed is not None else None,
            "verification": verification,
        }
        if verification != "confirmed":
            row["reason"] = reason or "unknown"
        mappings.append(row)

    for seg in segments:
        u_start, u_end = float(seg["target_start_sec"]), float(seg["target_end_sec"])
        s_in, s_out = float(seg["source_in_sec"]), float(seg["source_out_sec"])
        speed = float(seg.get("speed") or 1.0)
        episode = str(seg.get("episode") or "").strip()

        # Explicit unknown entry for any upstream gap left uncovered by segments.
        if prev_end is not None and u_start > prev_end + _EPOCH_EPS:
            _entry([prev_end, u_start], None, None, None, "unknown", "gap")

        reasons: List[str] = []
        if identity_verified is not True:
            reasons.append("identity_unverified")
        if not episode or s_out <= s_in or speed <= 0 or not all(map(math.isfinite, (u_start, u_end, s_in, s_out, speed))):
            reasons.append("conflict")
        computed_out = _canonical_time(seg, u_end)
        if abs(computed_out - s_out) > _RANGE_TOLERANCE_SEC:
            reasons.append("conflict")
        if prev_end is not None and u_start < prev_end - _EPOCH_EPS:
            reasons.append("conflict")  # overlapping upstream coverage points two ways

        if reasons:
            _entry([u_start, u_end], episode or None, None, speed, "unknown", reasons[0])
        else:
            _entry(
                [u_start, u_end],
                episode,
                [_canonical_time(seg, u_start), computed_out],
                speed,
                "confirmed",
            )
        prev_end = u_end

    return mappings


# ---------------------------------------------------------------------------
# dialogues / speech_boundaries
# ---------------------------------------------------------------------------

def build_dialogues(
    source_id: str,
    asr_rows: Sequence[Dict[str, Any]],
    raw_asr: bool,
    next_id: Optional[Callable[[str], str]] = None,
) -> List[Dict[str, Any]]:
    """dialogues from asr cues; raw ASR -> confirmed, timeline_map-derived cues -> unverified."""
    rows = []
    for cue in asr_rows:
        start, end = float(cue["start"]), float(cue["end"])
        text = str(cue.get("text") or "").strip()
        if end <= start or not text:
            continue
        rows.append({
            "dialogue_id": next_id("DLG") if next_id else None,
            "source_id": source_id,
            "source_range_sec": [round(start, 6), round(end, 6)],
            "speaker_id": None,
            "text": text,
            "evidence_source": "asr",
            "text_verification": "confirmed" if raw_asr else "unverified",
            "timing_verification": "confirmed" if raw_asr else "unverified",
        })
    return rows


def build_speech_boundaries(
    source_id: str,
    silence_rows: Sequence[Dict[str, Any]],
    anchors_doc: Optional[Dict[str, Any]],
    next_id: Optional[Callable[[str], str]] = None,
) -> List[Dict[str, Any]]:
    """Silence edges become speech_start/speech_end; sentence anchors become sentence_end."""
    rows: List[Dict[str, Any]] = []

    def _add(time_sec: float, boundary_type: str, evidence: str, verification: str) -> None:
        rows.append({
            "boundary_id": next_id("BND") if next_id else f"BND{len(rows) + 1:03d}",
            "source_id": source_id,
            "time_sec": round(float(time_sec), 6),
            "boundary_type": boundary_type,
            "evidence_source": evidence,
            "verification": verification,
        })

    for period in silence_rows:
        start, end = float(period["start"]), float(period["end"])
        if end <= start:
            continue
        _add(start, "speech_end", "silence_detect", "confirmed")
        _add(end, "speech_start", "silence_detect", "confirmed")
    for anchor in (anchors_doc or {}).get("sentence_anchors") or []:
        if anchor.get("time") is None:
            continue
        use = anchor.get("boundary_use")
        if use not in {"verified", "unverified"}:
            continue
        _add(anchor["time"], "sentence_end", "dialogue_and_pause",
             "confirmed" if use == "verified" else "unverified")
    return rows


# ---------------------------------------------------------------------------
# shots: ffmpeg scene detection + keyframes
# ---------------------------------------------------------------------------

def detect_scene_cuts(ffmpeg: str, video: Path, threshold: float = SCENE_THRESHOLD,
                      timeout: float = SCENE_TIMEOUT_SEC) -> List[float]:
    """Scene-change timestamps via select=gt(scene,T)+showinfo."""
    cmd = [
        ffmpeg, "-hide_banner", "-i", str(video),
        "-vf", f"select='gt(scene,{threshold:g})',showinfo",
        "-an", "-f", "null", "-",
    ]
    proc = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8",
                          errors="replace", timeout=timeout, check=False)
    if proc.returncode != 0:
        raise RuntimeError(f"场景检测失败：{video}\n{(proc.stderr or '').strip()[-400:]}")
    cuts = sorted({round(float(m), 3) for m in re.findall(r"pts_time:([0-9.]+)", proc.stderr or "")})
    return [c for c in cuts if c > _EPOCH_EPS]


def extract_keyframe(ffmpeg: str, video: Path, time_sec: float, out_path: Path) -> bool:
    out_path.parent.mkdir(parents=True, exist_ok=True)
    proc = subprocess.run(
        [ffmpeg, "-hide_banner", "-y", "-ss", f"{max(0.0, time_sec):.3f}", "-i", str(video),
         "-frames:v", "1", "-q:v", "3", str(out_path)],
        capture_output=True, text=True, encoding="utf-8", errors="replace",
        timeout=120, check=False,
    )
    return proc.returncode == 0 and out_path.is_file()


def restore_keyframes(ffmpeg: str, materials: Dict[str, Any], series_dir: Path) -> Dict[str, Any]:
    """Re-extract shot keyframes that materials.yaml still cites but are missing on disk.

    Step 5 清理只保留被引用的帧；若一次清理或换机后帧缺失，Step 2 要能按需补回，
    不必重跑整段场景检测。
    """
    sources: Dict[str, Path] = {}
    for row in materials.get("sources") or []:
        path = Path(str(row.get("path") or ""))
        if not path.is_absolute():
            path = Path(series_dir) / path
        sources[str(row.get("source_id") or "")] = path
    restored: List[str] = []
    unresolved: List[str] = []
    for shot in materials.get("shots") or []:
        ref = str(shot.get("keyframe") or "").strip()
        if not ref:
            continue
        target = Path(ref)
        if not target.is_absolute():
            target = Path(series_dir) / target
        if target.is_file():
            continue
        video = sources.get(str(shot.get("source_id") or ""))
        if not video or not video.is_file():
            unresolved.append(str(shot.get("shot_id") or ""))
            continue
        start, end = (float(value) for value in shot.get("source_range_sec") or [0.0, 0.0])
        if extract_keyframe(ffmpeg, video, (start + end) / 2.0, target):
            restored.append(str(target))
        else:
            unresolved.append(str(shot.get("shot_id") or ""))
    return {"restored": restored, "unresolved": unresolved}


def build_shots(
    ffmpeg: str,
    video: Path,
    source_id: str,
    duration_sec: Optional[float],
    source_dialogues: Sequence[Dict[str, Any]],
    frames_dir: Path,
    series_dir: Path,
    next_id: Optional[Callable[[str], str]] = None,
) -> List[Dict[str, Any]]:
    """Adjacent scene cuts become shots; keyframes go to frames/<source_id>/<shot_id>.jpg."""
    if duration_sec is None or duration_sec <= 0:
        raise ValueError(f"缺少源时长，无法切分镜头：{video}")
    cuts = [0.0] + detect_scene_cuts(ffmpeg, video) + [float(duration_sec)]
    shots: List[Dict[str, Any]] = []
    for start, end in zip(cuts, cuts[1:]):
        if end - start < 0.05:
            continue
        shot_id = next_id("SH") if next_id else f"SH{len(shots) + 1:03d}"
        dialogue_ids = [
            dlg["dialogue_id"] for dlg in source_dialogues
            if float(dlg["source_range_sec"][0]) < end and float(dlg["source_range_sec"][1]) > start
        ]
        frame_path = frames_dir / source_id / f"{shot_id}.jpg"
        keyframe_ok = extract_keyframe(ffmpeg, video, (start + end) / 2.0, frame_path)
        # Paths inside materials.yaml are series-relative (design-v2/03 §3);
        # cross-drive sources degrade to an absolute, resolvable path.
        keyframe_ref = safe_relative_path(frame_path, series_dir) if keyframe_ok else None
        shots.append({
            "shot_id": shot_id,
            "source_id": source_id,
            "source_range_sec": [round(start, 6), round(end, 6)],
            "characters": [],
            "dialogue_ids": dialogue_ids,
            "visual": None,
            "keyframe": keyframe_ref,
        })
    return shots


# ---------------------------------------------------------------------------
# materials.yaml assembly
# ---------------------------------------------------------------------------

def _id_allocator(existing: Optional[Dict[str, Any]]) -> Callable[[str], str]:
    """Allocate series-global IDs, seeded from any preserved material entries."""
    counters: Dict[str, int] = {}

    def seed(rows, field):
        for row in rows or []:
            m = re.match(r"^([A-Z]+)(\d+)$", str(row.get(field) or ""))
            if m:
                counters[m.group(1)] = max(counters.get(m.group(1), 0), int(m.group(2)))

    if existing:
        seed(existing.get("sources"), "source_id")
        seed(existing.get("upstream_mappings"), "mapping_id")
        seed(existing.get("shots"), "shot_id")
        seed(existing.get("dialogues"), "dialogue_id")
        seed(existing.get("speech_boundaries"), "boundary_id")
        seed(existing.get("visual_evidence"), "evidence_id")

    def next_id(prefix: str) -> str:
        counters[prefix] = counters.get(prefix, 0) + 1
        return f"{prefix}{counters[prefix]:03d}"

    return next_id


_ID_PREFIXES = {
    "source_id": "SRC",
    "mapping_id": "MAP",
    "shot_id": "SH",
    "dialogue_id": "DLG",
    "boundary_id": "BND",
    "evidence_id": "VIS",
}


def _dedupe_ids(rows: List[Dict[str, Any]], field: str,
                next_id: Callable[[str], str]) -> List[Dict[str, Any]]:
    """Guarantee series-global ID uniqueness while keeping the first stable occurrence."""
    seen: set = set()
    out: List[Dict[str, Any]] = []
    for row in rows or []:
        value = str(row.get(field) or "").strip()
        if not value or value in seen:
            row = copy.deepcopy(row)
            row[field] = next_id(_ID_PREFIXES.get(field, field[:3].upper()))
            value = row[field]
        seen.add(value)
        out.append(row)
    return out


def _material_path(series_dir: Path, value: str) -> str:
    path = Path(value)
    if not path.is_absolute():
        path = series_dir / path
    return str(path.resolve())


def build_materials(
    *,
    series_dir: Path,
    task_dir: Path,
    series_id: str,
    task_data: Dict[str, Any],
    manifest: Dict[str, Any],
    source_shas: Dict[str, str],
    ffprobe: str,
    ffmpeg: str,
    skip_shots: bool = False,
    params: Optional[Dict[str, Any]] = None,
    reuse_existing: bool = True,
) -> Path:
    """Assemble and atomically write <series_dir>/materials.yaml.

    With `reuse_existing`, unchanged sources keep their stable IDs and entries;
    missing/changed sources are rebuilt and stale entries are dropped.
    """
    series_dir = Path(series_dir)
    task_dir = Path(task_dir)
    source_kind_raw = task_data.get("source_kind") == "raw"
    source_stems: Dict[str, Dict[str, Optional[str]]] = task_data.get("source_stems") or {}
    timeline_maps: Dict[str, str] = task_data.get("timeline_maps") or {}
    manifest_shas = _manifest_input_shas(task_data.get("manifest_path"))

    materials_path = series_dir / "materials.yaml"
    existing = read_yaml_doc(materials_path) if reuse_existing and materials_path.is_file() else None
    if existing and existing.get("series_id") != series_id:
        existing = None  # series identity changed: rebuild the whole index
    next_id = _id_allocator(existing)

    existing_by_path: Dict[str, Dict[str, Any]] = {}
    for row in (existing or {}).get("sources") or []:
        try:
            existing_by_path[_material_path(series_dir, str(row.get("path") or ""))] = row
        except OSError:
            continue

    sources_out: List[Dict[str, Any]] = []
    mappings_out: List[Dict[str, Any]] = []
    dialogues_out: List[Dict[str, Any]] = []
    boundaries_out: List[Dict[str, Any]] = []
    shots_out: List[Dict[str, Any]] = []
    visual_out: List[Dict[str, Any]] = copy.deepcopy((existing or {}).get("visual_evidence") or [])
    frames_dir = task_dir / "frames"
    current_source_ids = set()

    for src in manifest.get("sources") or []:
        video = Path(src["source_path"]).resolve()
        work = task_dir / src["source_work_dir"]
        sha = source_shas.get(str(video)) or source_shas.get(src["source_path"])
        if sha is None:
            from lib.runtime import sha256 as file_sha256

            sha = file_sha256(video)
            source_shas[str(video)] = sha
        fingerprint = analysis_fingerprint(sha, params)
        prev = existing_by_path.get(str(video))
        source_id = str(prev.get("source_id") or "") if prev else ""
        if not source_id or source_id in current_source_ids:
            source_id = next_id("SRC")
        current_source_ids.add(source_id)

        # Reuse only when series identity, path+sha and analysis parameters all match.
        reusable = bool(
            prev
            and prev.get("sha256") == sha
            and (prev.get("analysis") or {}).get("fingerprint") == fingerprint
        )
        if reusable:
            sources_out.append(copy.deepcopy(prev))
            mappings_out.extend(copy.deepcopy([
                row for row in (existing or {}).get("upstream_mappings") or []
                if row.get("upstream_source_id") == source_id
            ]))
            for key, target in (
                ("dialogues", dialogues_out),
                ("speech_boundaries", boundaries_out),
                ("shots", shots_out),
            ):
                target.extend(copy.deepcopy([
                    row for row in (existing or {}).get(key) or []
                    if row.get("source_id") == source_id
                ]))
            continue

        media_info = ffprobe_media_info(ffprobe, video)
        stems = source_stems.get(str(video)) or {}
        has_stems = bool(stems.get("vocals") and stems.get("background"))
        asr_done = (work / "asr_result.json").is_file()
        sources_out.append({
            "source_id": source_id,
            "kind": "episode" if source_kind_raw else "upstream",
            "episode_id": prev.get("episode_id") if prev else None,
            "path": safe_relative_path(video, series_dir),
            "sha256": sha,
            "duration_sec": media_info["duration_sec"],
            "width": media_info["width"],
            "height": media_info["height"],
            "audio": {
                "mode": "stems" if has_stems else "mixed",
                "stream_index": None if has_stems else 0,
                "vocals_path": stems.get("vocals") if has_stems else None,
                "background_path": stems.get("background") if has_stems else None,
            },
            "analysis": {
                "fingerprint": fingerprint,
                "status": "completed" if asr_done else "pending",
                "asr": "completed" if asr_done else "pending",
                "shots": "skipped" if skip_shots else "completed",
                "visual_index": "pending",
            },
        })

        source_dialogues = build_dialogues(
            source_id, read_json(work / "asr_result.json") or [], source_kind_raw, next_id)
        dialogues_out.extend(source_dialogues)
        boundaries_out.extend(build_speech_boundaries(
            source_id,
            read_json(work / "silence_periods.json") or [],
            read_json(work / "speech_boundary_anchors.json"),
            next_id,
        ))
        if not skip_shots:
            shots_out.extend(build_shots(
                ffmpeg, video, source_id, media_info["duration_sec"],
                source_dialogues, frames_dir, series_dir, next_id,
            ))

        tmap_path = timeline_maps.get(str(video))
        if tmap_path:
            recorded_sha = next(
                (s.get("sha256") for s in task_data.get("sources") or []
                 if Path(s.get("path") or "").resolve() == video), None,
            )
            mappings_out.extend(build_upstream_mappings(
                Path(tmap_path), source_id, recorded_sha, sha, manifest_shas.get(str(video)),
            ))

    # Drop stale entries for sources no longer in this series, then enforce
    # series-global uniqueness for every ID family (including preserved entries).
    visual_out = [row for row in visual_out if row.get("source_id") in current_source_ids]
    hard_regions_out = [
        row for row in ((existing or {}).get("hard_subtitle_regions") or [])
        if not row.get("source_id") or row["source_id"] in current_source_ids
    ]
    unknowns_out = [
        row for row in ((existing or {}).get("unknowns") or [])
        if not row.get("source_id") or row["source_id"] in current_source_ids
    ]
    sources_out = _dedupe_ids(sources_out, "source_id", next_id)
    mappings_out = _dedupe_ids(mappings_out, "mapping_id", next_id)
    dialogues_out = _dedupe_ids(dialogues_out, "dialogue_id", next_id)
    boundaries_out = _dedupe_ids(boundaries_out, "boundary_id", next_id)
    shots_out = _dedupe_ids(shots_out, "shot_id", next_id)
    visual_out = _dedupe_ids(visual_out, "evidence_id", next_id)
    doc = {
        "schema_version": 1,
        "series_id": series_id,
        "time_unit": "seconds",
        "range_convention": "half_open",
        "sources": sources_out,
        # 首版占位：硬字幕区域由后续批次的视觉分析填充（design-v2/02 §1）。
        "hard_subtitle_regions": copy.deepcopy(hard_regions_out),
        "upstream_mappings": mappings_out,
        "dialogues": dialogues_out,
        "shots": shots_out,
        "visual_evidence": visual_out,
        "speech_boundaries": boundaries_out,
        "unknowns": copy.deepcopy(unknowns_out),
    }
    return atomic_write_yaml(materials_path, doc)


def read_yaml_doc(path: Path) -> Optional[Dict[str, Any]]:
    import yaml

    data = yaml.safe_load(Path(path).read_text(encoding="utf-8-sig")) or {}
    return data if isinstance(data, dict) else None


def _manifest_input_shas(manifest_path: Optional[str]) -> Dict[str, str]:
    """output video path -> input_sha256 from the autocut-story delivery manifest (if provided)."""
    if not manifest_path:
        return {}
    doc = read_json(Path(manifest_path))
    if not doc:
        return {}
    shas: Dict[str, str] = {}
    for row in doc.get("outputs") or []:
        video_path = (row.get("video") or {}).get("path")
        input_sha = row.get("input_sha256") or (row.get("video") or {}).get("sha256")
        if video_path and input_sha:
            shas[str(Path(video_path).resolve())] = str(input_sha)
    return shas
