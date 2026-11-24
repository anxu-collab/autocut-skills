"""Speed-warped timeline map (`timeline_map_v1`) and 3-track voice-matched subtitle mapping."""
from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence

from lib.runtime import atomic_write_json, stamp

MAP_SCHEMA = "timeline_map_v1"
SUBTITLE_TRACKS = ("subtitle_protagonist_hidden", "subtitle_supporting_hidden", "subtitle_auxiliary_hidden")
SUBTITLE_LAYOUT = "voice_matched_subtitles_v1"
MIN_CUE_SEC = 0.001


def _rate(speed: float) -> float:
    rate = float(speed)
    if rate <= 0:
        raise ValueError(f"Speed must be positive: {speed!r}")
    return rate


def segment_map(clips: Sequence[Dict[str, Any]], speed: float) -> List[Dict[str, Any]]:
    rate = _rate(speed)
    rows: List[Dict[str, Any]] = []
    cursor = 0.0
    for clip in clips:
        src_in = float(clip["source_in_sec"])
        src_out = float(clip["source_out_sec"])
        duration = src_out - src_in
        if duration <= 0:
            raise ValueError(f"Non-positive clip duration for episode {clip.get('episode')}")
        rows.append({
            "episode": int(clip["episode"]),
            "video": str(clip.get("video") or ""),
            "source_in_sec": round(src_in, 6),
            "source_out_sec": round(src_out, 6),
            "source_duration_sec": round(duration, 6),
            "output_start_sec": round(cursor, 6),
            "target_start_sec": round(cursor / rate, 6),
            "target_end_sec": round((cursor + duration) / rate, 6),
            "speed": round(rate, 6),
        })
        cursor += duration
    return rows


def cue_map(cues: Sequence[Any], total_src_sec: float, speed: float) -> List[Dict[str, Any]]:
    rate = _rate(speed)
    limit = float(total_src_sec)
    rows: List[Dict[str, Any]] = []
    for cue in cues:
        start = max(0.0, float(cue.start_ms) / 1000.0)
        end = min(float(cue.end_ms) / 1000.0, limit)
        if end - start < MIN_CUE_SEC:
            continue
        rows.append({
            "index": len(rows) + 1,
            "text": str(cue.text),
            "src_start_ms": int(cue.start_ms),
            "src_end_ms": int(cue.end_ms),
            "target_start_sec": round(start / rate, 6),
            "target_end_sec": round(end / rate, 6),
        })
    return rows


def build_map(clips: Sequence[Dict[str, Any]], cues: Sequence[Any],
              total_src_sec: float, speed: float) -> Dict[str, Any]:
    rate = _rate(speed)
    return {
        "schema": MAP_SCHEMA,
        "mode": "warped_by_speed",
        "speed": round(rate, 6),
        "total_src_sec": round(float(total_src_sec), 6),
        "total_target_sec": round(float(total_src_sec) / rate, 6),
        "segments": segment_map(clips, rate),
        "cues": cue_map(cues, total_src_sec, rate),
    }


def assign_subtitles(timeline_map: Dict[str, Any], assignments: Dict[str, Any]) -> None:
    intervals = assignments["intervals"]
    names = {
        "dialogue_protagonist": SUBTITLE_TRACKS[0],
        "dialogue_supporting": SUBTITLE_TRACKS[1],
        "dialogue_auxiliary": SUBTITLE_TRACKS[2],
    }
    for cue in timeline_map["cues"]:
        start = max(0, int(cue["src_start_ms"]))
        end = min(int(cue["src_end_ms"]), round(float(timeline_map["total_src_sec"]) * 1000))
        hits = [r for r in intervals if r["start_ms"] < end and r["end_ms"] > start]
        covered = sum(max(0, min(end, r["end_ms"]) - max(start, r["start_ms"])) for r in hits)
        roles = {r["track"] for r in hits}
        crosses_clip = any(start < round(seg["output_start_sec"] * 1000) < end for seg in timeline_map["segments"][1:])
        ambiguous = (
            crosses_clip
            or covered != end - start
            or len(roles) != 1
            or any(r.get("reason") in ("overlap_unseparated", "gap") for r in hits)
        )
        track = "dialogue_auxiliary" if ambiguous else next(iter(roles))
        cue["track"] = names[track]
        cue["review"] = bool(ambiguous or any(r.get("review") for r in hits))
        cue["review_reason"] = (
            "cross_boundary_or_overlap"
            if ambiguous
            else ",".join(sorted({r.get("reason", "") for r in hits if r.get("review")}))
        )
    timeline_map["subtitle_layout"] = SUBTITLE_LAYOUT


def map_path(output_dir: Path) -> Path:
    return Path(output_dir) / "timeline" / "timeline_map.json"


def dump(timeline_map: Dict[str, Any], output_dir: Path, source_dir: Any = None) -> Path:
    return atomic_write_json(map_path(output_dir), stamp(timeline_map, source_dir))


def load(output_dir: Path) -> Optional[Dict[str, Any]]:
    target = map_path(output_dir)
    if not target.is_file():
        return None
    try:
        value = json.loads(target.read_text(encoding="utf8"))
    except (OSError, ValueError):
        return None
    return value if isinstance(value, dict) and value.get("schema") == MAP_SCHEMA else None
