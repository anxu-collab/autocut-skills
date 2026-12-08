#!/usr/bin/env python
"""Step 3 orchestrator: authoring.yaml -> voiceover -> measurement -> shot solving -> locked timeline.

Order is fixed by design-v2/06: validation, formal TTS, ffprobe+SAD measurement, shot solving,
final_cues, 540x960 preview, Agent content_review record, timeline lock. The only target
duration is task.settings.target_duration_sec; rules_snapshot never supplies a default.
"""
from __future__ import annotations

import argparse
import copy
import math
import re
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple

import yaml

SCRIPTS_DIR = Path(__file__).resolve().parent
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

from lib.alignment import build_final_cues, map_audio_time
from lib.authoring import load_authoring
from lib.fp import atomic_write_yaml, canonical_json_sha256, fingerprint_parts
from lib.recap_core import ADAPTER_PATH, load_task, task_environment
from lib.render_graph import build_render_graph, write_filter_script, write_final_ass
from lib.runtime import (
    DEFAULT_CONFIG_PATH,
    atomic_write_json,
    load_config,
    now_iso,
    print_json_result,
    read_json,
    require_gpu_ready,
    run_isolated,
    safe_relative_path,
    sha256,
)
from lib.speech_activity import DEFAULT_PARAMS as SAD_PARAMS, detect_speech_ranges
from lib.task_state import (
    current_revision_path,
    load_task_state,
    read_yaml,
    record_error,
    save_series_state,
    save_task_state,
    series_lock,
    task_lock,
)
from lib.voice_catalog import NARRATION_MODE, NARRATION_PRESET

_HANDOFF_TOLERANCE_SEC = 0.001

# Step 3 的内容复核必须逐项给依据，不允许只写一个 passed。
REVIEW_CHECK_KEYS = (
    "cross_episode_causality", "information_progress", "visual_match", "outline_payment",
)


# ---------------------------------------------------------------------------
# Inputs and fingerprints
# ---------------------------------------------------------------------------

def resolve_paths(task_arg: str) -> Tuple[Path, Path, Dict[str, Any], Dict[str, Any], Path]:
    """Accept the batch-1 dual-written task.yaml or the legacy autocut_task.json."""
    task_arg_path = Path(task_arg).expanduser().resolve()
    if task_arg_path.is_dir():
        task_arg_path = task_arg_path / "task.yaml"
    if task_arg_path.name == "task.yaml":
        legacy = task_arg_path.parent / "autocut_task.json"
        if not legacy.is_file():
            raise FileNotFoundError(
                f"task.yaml 所在目录缺少 autocut_task.json（批次 1 双写任务）：{task_arg_path.parent}"
            )
        task_path = legacy
    else:
        task_path = task_arg_path
    data = load_task(task_path)
    work_dir = task_path.parent
    state = load_task_state(work_dir)
    if state is None:
        raise FileNotFoundError(f"缺少 task.yaml 状态快照：{work_dir}")
    revision_dir = current_revision_path(state, work_dir)
    return task_path, work_dir, state, data, revision_dir


def config_from_snapshot(state: Dict[str, Any]) -> Dict[str, Any]:
    """Build an execution config from the task snapshot, never from current local.yaml."""
    cfg = yaml.safe_load(DEFAULT_CONFIG_PATH.read_text(encoding="utf-8")) or {}
    runtime = state.get("runtime_snapshot") or {}
    env = runtime.get("runtime") or {}
    voice = runtime.get("voice") or {}
    cfg["env"] = {
        "ffmpeg": env.get("ffmpeg") or "ffmpeg",
        "ffprobe": env.get("ffprobe") or "ffprobe",
    }
    cfg["recap"] = {
        "tts_python": env.get("tts_python") or "",
        "cosyvoice_root": env.get("cosyvoice_root") or "",
        "asr_python": runtime.get("asr_python") or env.get("asr_python") or "",
        "numba_cache_dir": (voice.get("numba_cache_dir") or
                            ((runtime.get("runtime") or {}).get("numba_cache_dir")) or ""),
        "tts_speed": voice.get("speed"),
        "tts_sentence_gap_ms": voice.get("sentence_gap_ms"),
        "tts_seed": voice.get("seed"),
    }
    cfg["rules_snapshot"] = state.get("rules_snapshot") or {}
    cfg["asr"] = dict(cfg.get("asr") or {})
    cfg["asr"].update(runtime.get("asr") or {})
    return cfg


def referenced_source_ids(authoring: Dict[str, Any], materials: Dict[str, Any]) -> set:
    shots = {row.get("shot_id"): row.get("source_id") for row in materials.get("shots") or []}
    ids = {row.get("source_id") for row in authoring.get("story_ranges") or []}
    for unit in authoring.get("units") or []:
        for slot in ((unit.get("shot_plan") or {}).get("slots") or []):
            for alt in slot.get("alternatives") or []:
                source_id = shots.get(alt.get("shot_id"))
                if source_id:
                    ids.add(source_id)
        for dialogue in materials.get("dialogues") or []:
            for keep in unit.get("keep_original_audio") or []:
                if keep.get("dialogue_id") == dialogue.get("dialogue_id"):
                    ids.add(dialogue.get("source_id"))
    return {value for value in ids if value}


def validate_material_identity(
    state: Dict[str, Any], authoring: Dict[str, Any], materials: Dict[str, Any],
    *, series_dir: Optional[Path] = None,
) -> Dict[str, Any]:
    """Reject changed source bytes and fingerprint only the subset this revision uses."""
    used_ids = referenced_source_ids(authoring, materials)
    if not used_ids:
        raise ValueError("authoring.yaml 没有引用任何可识别素材来源")
    state_sources = {row.get("source_id") or row.get("path"): row for row in state.get("sources") or []}
    material_sources = {row.get("source_id"): row for row in materials.get("sources") or []}
    used_sources = []
    for source_id in sorted(used_ids):
        row = material_sources.get(source_id)
        if not row:
            raise ValueError(f"materials.yaml 缺少 authoring 引用的 source_id：{source_id}")
        state_row = state_sources.get(source_id)
        if state_row is None:
            raise ValueError(f"task.yaml 缺少素材身份记录：{source_id}")
        path = Path(str(row.get("path") or ""))
        if series_dir is not None and not path.is_absolute():
            path = series_dir / path
        if not path.is_file():
            raise FileNotFoundError(f"素材文件不存在：{path}")
        expected = str(state_row.get("sha256") or "")
        actual = sha256(path)
        if expected and actual != expected:
            raise ValueError(f"素材内容已变更：{source_id} ({path})")
        used_sources.append({**row, "sha256": expected or actual, "path": str(path.resolve())})
    used_dialogue_ids = {
        keep.get("dialogue_id") for unit in authoring.get("units") or []
        for keep in (unit.get("keep_original_audio") or []) if isinstance(keep, dict)
    }
    used_evidence_ids = {
        item for unit in authoring.get("units") or []
        for item in (unit.get("required_visual_evidence") or [])
    }
    used_shot_ids = {
        alt.get("shot_id") for unit in authoring.get("units") or []
        for slot in ((unit.get("shot_plan") or {}).get("slots") or [])
        for alt in (slot.get("alternatives") or []) if isinstance(alt, dict)
    }
    dialogues = [row for row in materials.get("dialogues") or [] if row.get("dialogue_id") in used_dialogue_ids]
    evidence = [row for row in materials.get("visual_evidence") or [] if row.get("evidence_id") in used_evidence_ids]
    shots = [row for row in materials.get("shots") or [] if row.get("shot_id") in used_shot_ids]
    regions = [
        row for row in materials.get("hard_subtitle_regions") or []
        if row.get("source_id") in used_ids
    ]
    subset = {
        "sources": sorted(used_sources, key=lambda row: row["source_id"]),
        "dialogues": sorted(dialogues, key=lambda row: row.get("dialogue_id") or ""),
        "visual_evidence": sorted(evidence, key=lambda row: row.get("evidence_id") or ""),
        "shots": sorted(shots, key=lambda row: row.get("shot_id") or ""),
        "hard_subtitle_regions": sorted(regions, key=lambda row: row.get("region_id") or ""),
    }
    return {"subset": subset, "fingerprint": canonical_json_sha256(subset)}


def validate_content_review(review: Dict[str, Any]) -> None:
    """Passed review must carry one concrete sentence per contract check."""
    if str(review.get("status") or "") != "passed":
        return
    checks = review.get("checks")
    if not isinstance(checks, dict):
        raise ValueError("content_review.checks 缺失：复核要逐项写明依据，不能只写 passed")
    missing = [key for key in REVIEW_CHECK_KEYS if not str(checks.get(key) or "").strip()]
    if missing:
        raise ValueError("content_review.checks 缺少说明：" + ", ".join(missing))


def merge_series_understanding(series: Dict[str, Any], authoring: Dict[str, Any]) -> Dict[str, Any]:
    """Fold this revision's cross-episode understanding into series.yaml.

    Only the understanding section is touched; continuity and delivery bookkeeping
    belong to Step 5 and must survive untouched.
    """
    understanding = authoring.get("series_understanding") or {}
    merged = dict(series)
    characters = [dict(row) for row in merged.get("characters") or [] if isinstance(row, dict)]
    index = {str(row.get("name") or ""): pos for pos, row in enumerate(characters)}
    for row in understanding.get("characters") or []:
        name = str(row.get("name") or "").strip()
        if not name:
            continue
        payload = {"name": name, "role": row.get("role"), "aliases": list(row.get("aliases") or [])}
        if str(row.get("relationship") or "").strip():
            payload["relationship"] = str(row["relationship"]).strip()
        evidence = list(row.get("evidence") or [])
        if name in index:
            existing = characters[index[name]]
            known = list(existing.get("evidence") or [])
            merged_evidence = known + [item for item in evidence if item not in known]
            characters[index[name]] = {**existing, **payload, "evidence": merged_evidence}
        else:
            index[name] = len(characters)
            characters.append({**payload, "evidence": evidence})
    merged["characters"] = characters

    episodes = {
        str(row.get("episode_id") or ""): dict(row)
        for row in merged.get("episode_summaries") or [] if isinstance(row, dict)
    }
    for row in understanding.get("episode_summaries") or []:
        episode_id = str(row.get("episode_id") or "").strip()
        if not episode_id:
            continue
        episodes[episode_id] = {
            "episode_id": episode_id,
            "summary": row.get("summary"),
            "key_events": list(row.get("key_events") or []),
        }
    merged["episode_summaries"] = [episodes[key] for key in sorted(episodes)]
    main_plot = str(understanding.get("main_plot") or "").strip()
    if main_plot:
        merged["main_plot"] = main_plot
    return merged


# ---------------------------------------------------------------------------
# Formal voiceover and measurement
# ---------------------------------------------------------------------------

def _narration_rows(units: Sequence[Dict[str, Any]], cps: float) -> List[Dict[str, Any]]:
    rows = []
    cursor = 0.0
    safe_cps = max(3.0, float(cps or 5.0))
    for unit in units:
        estimate = max(2.0, min(30.0, len(re.findall(r"[\u4e00-\u9fff]", unit["narration"])) / safe_cps))
        rows.append({
            "start": round(cursor, 3), "end": round(cursor + estimate, 3),
            "narration": unit["narration"], "emotion": unit.get("emotion") or NARRATION_PRESET,
            "overlaps_speech": False, "pause_after_ms": 120,
            "unit_id": unit["unit_id"],
        })
        cursor += estimate + 0.12
    return rows


def synthesize_formal_voiceover(
    *,
    task_path: Path,
    work_dir: Path,
    revision_dir: Path,
    state: Dict[str, Any],
    data: Dict[str, Any],
    authoring: Dict[str, Any],
    cfg: Dict[str, Any],
) -> List[Dict[str, Any]]:
    """One isolated TTS process; vendor cache reuses every unchanged unit."""
    require_gpu_ready(cfg)
    narration_path = revision_dir / "authoring_narration.json"
    calibration = read_json(work_dir / "voice_sample" / "measurement.json") or {}
    cps = float(calibration.get("characters_per_second") or 5.0)
    rows = _narration_rows(authoring.get("units") or [], cps)
    atomic_write_json(narration_path, rows)
    command = [
        str(data.get("tts_python") or (cfg.get("recap") or {}).get("tts_python") or sys.executable),
        str(ADAPTER_PATH), "voiceover.py",
        "--work-dir", str(revision_dir),
        "--narration", str(narration_path),
        "--tts-provider", "index-tts",
    ]
    timeout = ((state.get("runtime_snapshot") or {}).get("runtime") or {}).get("timeouts_sec", {}) or {}
    run_isolated(
        command, cwd=work_dir, env=task_environment(task_path, data),
        timeout=float(timeout.get("tts") or 900), check=True,
    )
    meta = read_json(revision_dir / "tts_meta.json") or {}
    segments = meta.get("segments") or []
    if meta.get("failures") or len(segments) != len(rows):
        raise RuntimeError(f"正式配音不完整：{len(segments)}/{len(rows)} 段，失败 {meta.get('failures')}")
    sidecars = {}
    for sidecar in (revision_dir / "tts_segments" / "cache").glob("*.json"):
        payload = read_json(sidecar) or {}
        if payload.get("spoken_text"):
            sidecars[str(payload["spoken_text"]).strip()] = sidecar.stem
    audio_dir = revision_dir / "audio"
    audio_dir.mkdir(parents=True, exist_ok=True)
    results = []
    for row, segment in zip(rows, segments):
        source = Path(str(segment.get("audio_path") or ""))
        if not source.is_absolute():
            source = revision_dir / source
        if not source.is_file():
            raise FileNotFoundError(f"配音 WAV 缺失：{source}")
        target = audio_dir / f"{row['unit_id']}.wav"
        if source.resolve() != target.resolve():
            shutil.copy2(source, target)
        spoken = str(segment.get("spoken_text") or row["narration"]).strip()
        results.append({
            "unit_id": row["unit_id"],
            "narration": row["narration"],
            "emotion": row["emotion"],
            "wav": str(target.resolve()),
            "audio_sha256": sha256(target),
            "tts_cache_key": sidecars.get(spoken, fingerprint_parts(spoken, row["emotion"])),
            "audio_duration": float(segment.get("audio_duration") or 0),
            "index": int(segment.get("index") or 0),
        })
    return results


def measure_voiceover(
    units: Sequence[Dict[str, Any]], revision_dir: Path, cfg: Dict[str, Any], state: Dict[str, Any]
) -> List[Dict[str, Any]]:
    """ffprobe duration + SAD speech ranges; output ranges are derived later from placement."""
    ffprobe = str(cfg["env"].get("ffprobe") or "ffprobe")
    ffmpeg = str(cfg["env"].get("ffmpeg") or "ffmpeg")
    rules = state.get("rules_snapshot") or {}
    method = str((rules.get("narration") or {}).get("speaking_measurement") or "speech_activity_intervals")
    cache_dir = revision_dir / "cache" / "speech"
    measured = []
    for unit in units:
        wav = Path(unit["wav"])
        out = subprocess.check_output(
            [ffprobe, "-v", "error", "-show_entries", "format=duration", "-of", "csv=p=0", str(wav)],
            text=True, encoding="utf-8", errors="replace", timeout=60,
        ).strip()
        duration = float(out)
        if not math.isfinite(duration) or duration <= 0:
            raise ValueError(f"配音时长无效：{wav} -> {duration}")
        sad = detect_speech_ranges(
            wav, cache_dir=cache_dir, params=SAD_PARAMS, ffmpeg=ffmpeg, ffprobe=ffprobe
        )
        measured.append({
            **unit,
            "audio_duration": round(duration, 6),
            "speech_measurement": {
                "method": method,
                "detector_fingerprint": sad["detector_fingerprint"],
                "audio_speech_ranges_sec": sad["speech_ranges_sec"],
                "speaking_duration_sec": sad["speaking_duration_sec"],
                "wav_sha256": unit["audio_sha256"],
            },
            "audio_speech_ranges_sec": sad["speech_ranges_sec"],
        })
    return measured


def derive_output_speech_ranges(ranges: Sequence[Sequence[float]], output_start: float,
                                audio_start: float, playback_rate: float) -> List[List[float]]:
    """design-v2/06 §1 derived value; never authored by hand."""
    mapped = []
    for start, end in ranges:
        first = map_audio_time(start, output_start, audio_start, playback_rate)
        last = map_audio_time(end, output_start, audio_start, playback_rate)
        if last > first:
            mapped.append([round(first, 6), round(last, 6)])
    return mapped


# ---------------------------------------------------------------------------
# Shot solving and validation
# ---------------------------------------------------------------------------

def _dialogue_map(materials: Dict[str, Any]) -> Dict[str, Dict[str, Any]]:
    return {row.get("dialogue_id"): row for row in materials.get("dialogues") or []}


def place_audio_units(
    authoring: Dict[str, Any], measured: Sequence[Dict[str, Any]], materials: Dict[str, Any],
    handoff_gap: float,
) -> Tuple[List[Dict[str, Any]], List[Dict[str, Any]], Dict[str, Dict[str, Any]]]:
    """Lay narration + kept originals on one timeline and return per-unit spans."""
    dialogues = _dialogue_map(materials)
    by_id = {unit["unit_id"]: unit for unit in measured}
    windows: List[Dict[str, Any]] = []
    narration_segments: List[Dict[str, Any]] = []
    unit_spans: Dict[str, Dict[str, Any]] = {}
    cursor = 0.0
    for unit in authoring.get("units") or []:
        uid = unit["unit_id"]
        audio = by_id.get(uid)
        if audio is None:
            raise ValueError(f"单元 {uid} 缺少正式配音")
        kept = unit.get("keep_original_audio") or []
        before = [row for row in kept if row.get("placement") == "before_narration"]
        after = [row for row in kept if row.get("placement") == "after_narration"]
        unit_start = cursor
        placed_before = []
        for row in before:
            dialogue = dialogues.get(row.get("dialogue_id"))
            if not dialogue:
                raise ValueError(f"{uid} 引用不存在 dialogue_id：{row.get('dialogue_id')}")
            window = _make_window(dialogue, cursor, 1.0)
            windows.append(window)
            placed_before.append(window)
            cursor = window["output_range_sec"][1] + handoff_gap
        narration_start = cursor
        narration_end = narration_start + float(audio["audio_duration"])
        narration_segments.append({
            "unit_id": uid,
            "path": safe_relative_path(Path(audio["wav"]), Path(audio["wav"]).parent.parent),
            "audio_sha256": audio["audio_sha256"],
            "tts_cache_key": audio["tts_cache_key"],
            "audio_range_sec": [0.0, round(float(audio["audio_duration"]), 6)],
            "output_range_sec": [round(narration_start, 6), round(narration_end, 6)],
            "playback_rate": 1.0,
            "gain": 1.0,
            "emotion": audio["emotion"],
            "speech_measurement": audio["speech_measurement"],
            "output_speech_ranges_sec": derive_output_speech_ranges(
                audio["audio_speech_ranges_sec"], narration_start, 0.0, 1.0
            ),
        })
        cursor = narration_end + handoff_gap
        placed_after = []
        for row in after:
            dialogue = dialogues.get(row.get("dialogue_id"))
            if not dialogue:
                raise ValueError(f"{uid} 引用不存在 dialogue_id：{row.get('dialogue_id')}")
            window = _make_window(dialogue, cursor, 1.0)
            windows.append(window)
            placed_after.append(window)
            cursor = window["output_range_sec"][1] + handoff_gap
        unit_spans[uid] = {
            "start": unit_start,
            "end": cursor - handoff_gap if (before or after) else narration_end,
            "narration_output_range_sec": [narration_start, narration_end],
            "before": placed_before, "after": placed_after,
        }
    return windows, narration_segments, unit_spans


def _make_window(dialogue: Dict[str, Any], output_start: float, rate: float) -> Dict[str, Any]:
    start, end = (float(value) for value in dialogue["source_range_sec"])
    duration = (end - start) / rate
    return {
        "dialogue_id": dialogue["dialogue_id"],
        "source_id": dialogue["source_id"],
        "audio_mode": "mixed",
        "source_range_sec": [round(start, 6), round(end, 6)],
        "output_range_sec": [round(output_start, 6), round(output_start + duration, 6)],
        "playback_rate": round(rate, 6),
        "gain": 1.0,
        "fade_in_range_sec": [round(output_start - 0.1, 6), round(output_start, 6)],
        "fade_out_range_sec": [round(output_start + duration, 6), round(output_start + duration + 0.1, 6)],
        "text": str(dialogue.get("text") or ""),
    }


def _rate_candidates(allow_speed_change: bool, speed_range: Sequence[float]) -> List[float]:
    base = [1.0]
    if allow_speed_change:
        base += [1.05, 1.10, 1.15, 0.95, 0.90]
    low, high = float(speed_range[0]), float(speed_range[1])
    return [round(rate, 4) for rate in base if low - 1e-9 <= rate <= high + 1e-9]


def solve_video_segments(
    *, authoring: Dict[str, Any], materials: Dict[str, Any], subset: Dict[str, Any],
    unit_spans: Dict[str, Dict[str, Any]], windows: Sequence[Dict[str, Any]],
    target_duration: float, speed_range: Sequence[float], handoff_gap: float,
    duration_tolerance_ratio: float = 0.02,
) -> List[Dict[str, Any]]:
    """Choose one alternative per slot, apply 06 §2 mapping, then validate all three classes."""
    shots = {row.get("shot_id"): row for row in subset.get("shots") or []}
    sources = {row.get("source_id"): row for row in subset.get("sources") or []}
    evidence = subset.get("visual_evidence") or []
    regions = subset.get("hard_subtitle_regions") or []
    segments: List[Dict[str, Any]] = []
    video_cursor = 0.0
    for unit in authoring.get("units") or []:
        uid = unit["unit_id"]
        span = unit_spans[uid]
        slots = ((unit.get("shot_plan") or {}).get("slots") or [])
        if not slots:
            raise ValueError(f"{uid} 没有 shot_plan.slots")
        # A preserved line placed after the narration pins the unit's last slot on an
        # exact source offset, so the free slots must fill up to that window instead of
        # splitting the whole span between themselves and it.
        tail_windows = span.get("after") or []
        tail_start = (
            min(float(row["output_range_sec"][0]) for row in tail_windows)
            if tail_windows else None
        )
        free_slots = len(slots) - (1 if tail_start is not None else 0)
        # Share the unit's play-time by each slot's own source length, so a shot keeps
        # its natural pacing instead of every cut being forced to `need / slots`. Equal
        # shares shorten long shots and starve short ones, which is what produced the
        # teleport-looking cuts inside a single scene.
        natural = []
        for slot in slots:
            longest = 0.0
            for alt in slot.get("alternatives") or []:
                lo, hi = (float(value) for value in alt.get("allowed_source_range_sec") or [0, 0])
                longest = max(longest, hi - lo)
            natural.append(longest)
        for index, slot in enumerate(slots):
            is_tail = tail_start is not None and index >= free_slots
            remaining_slots = (len(slots) - index) if is_tail else (free_slots - index)
            span_end = span["end"]
            anchor = span_end if (is_tail or tail_start is None) else tail_start
            if is_tail:
                desired = max(0.3, (anchor - video_cursor) / max(1, remaining_slots))
            else:
                budget = max(0.3, anchor - video_cursor)
                rest = sum(natural[index:free_slots])
                share = (natural[index] / rest) if rest > 1e-6 else (1.0 / max(1, remaining_slots))
                desired = max(0.3, budget * share)
            chosen = None
            for alt in slot.get("alternatives") or []:
                shot_id = alt.get("shot_id")
                shot = shots.get(shot_id)
                if not shot:
                    continue
                source_id = shot.get("source_id")
                raw_start, raw_end = (float(value) for value in alt["allowed_source_range_sec"])
                if raw_end <= raw_start:
                    continue
                rates = _rate_candidates(bool(alt.get("allow_speed_change")), speed_range)
                is_last = index == len(slots) - 1
                needed = max(0.3, span_end - video_cursor) if is_last else desired
                for rate in rates:
                    src_duration = raw_end - raw_start
                    out_duration = src_duration / rate
                    src_start, src_end = raw_start, raw_end
                    # Trim a free slot to its share before looking for preserved dialogue:
                    # the untrimmed tail of a long shot is not actually shown, so it must
                    # not drag the slot into the unit's anchored window. The last slot keeps
                    # its raw length here, because the fitted-rate branch below derives the
                    # rate from that length.
                    if (not is_tail and not is_last
                            and out_duration > desired + 1e-6 and alt.get("allow_trim")):
                        src_end = src_start + desired * rate
                        out_duration = desired
                    # Class ①: a segment carrying protected original dialogue must stay at
                    # rate=1, cover the whole dialogue and align its source/output mapping.
                    overlapping = [
                        row for row in windows if row["source_id"] == source_id
                        and row["output_range_sec"][1] > video_cursor + 1e-6
                        and row["output_range_sec"][0] < video_cursor + out_duration - 1e-6
                    ]
                    if overlapping:
                        if abs(rate - 1.0) > _HANDOFF_TOLERANCE_SEC:
                            continue
                        required_starts = [
                            float(row["source_range_sec"][0]) - (float(row["output_range_sec"][0]) - video_cursor)
                            for row in overlapping
                        ]
                        required_start = max(required_starts)
                        if (any(abs(value - required_start) > _HANDOFF_TOLERANCE_SEC for value in required_starts)
                                or required_start < raw_start - _HANDOFF_TOLERANCE_SEC
                                or max(float(row["source_range_sec"][1]) for row in overlapping) > raw_end + _HANDOFF_TOLERANCE_SEC):
                            continue
                        if required_start > raw_start + _HANDOFF_TOLERANCE_SEC and not alt.get("allow_trim"):
                            continue
                        src_start = required_start
                        out_duration = (src_end - src_start) / rate
                    elif is_last and desired > 0.3:
                        # Last slot absorbs the remainder of the unit span exactly.
                        fitted_rate = src_duration / desired
                        if speed_range[0] - 1e-9 <= fitted_rate <= speed_range[1] + 1e-9:
                            rate = round(fitted_rate, 6)
                            out_duration = src_duration / rate
                    # `allow_trim` must actually shorten the source; otherwise the plan
                    # silently overshoots the target duration.
                    if out_duration > needed + 1e-6 and alt.get("allow_trim"):
                        trimmed_end = src_start + needed * rate
                        dialogue_end = (max(float(row["source_range_sec"][1]) for row in overlapping)
                                        if overlapping else -math.inf)
                        if trimmed_end >= dialogue_end - _HANDOFF_TOLERANCE_SEC:
                            src_end = trimmed_end
                            out_duration = needed
                    if is_last:
                        if abs(out_duration - needed) > max(0.35, needed * 0.25):
                            continue
                    elif out_duration < desired * 0.45 and not overlapping:
                        continue
                    if not alt.get("allow_trim") and out_duration > desired * 1.8:
                        continue
                    chosen = (alt, shot, source_id, src_start, src_end, rate, out_duration)
                    break
                if chosen:
                    break
            if chosen is None:
                raise ValueError(
                    f"{uid}/{slot.get('slot_id')} 候选耗尽：没有可在限速区间内落位的 shot"
                )
            alt, shot, source_id, src_start, src_end, rate, out_duration = chosen
            source = sources.get(source_id) or {}
            width = int(source.get("width") or 1080)
            height = int(source.get("height") or 1920)
            region = next((row for row in regions if row.get("source_id") == source_id), None)
            segment = {
                "segment_id": f"V{len(segments) + 1:03d}",
                "unit_id": uid,
                "slot_id": slot.get("slot_id"),
                "shot_id": alt.get("shot_id"),
                "source_id": source_id,
                "source_sha256": source.get("sha256"),
                "source_range_sec": [round(src_start, 6), round(src_end, 6)],
                "output_range_sec": [round(video_cursor, 6), round(video_cursor + out_duration, 6)],
                "playback_rate": round(rate, 6),
                "composition": {
                    "coordinate_space": "source_display_pixels",
                    "crop_rect_px": [0, 0, width, height],
                    "fit": "scale",
                },
                "hard_subtitle_mask": (
                    {"enabled": True, "region_ref": region["region_id"], "method": "local_blur"}
                    if region else {"enabled": False}
                ),
                "preserved_evidence_ids": [
                    row.get("evidence_id") for row in evidence
                    if row.get("shot_id") == alt.get("shot_id")
                ],
            }
            segments.append(segment)
            video_cursor += out_duration
    tolerance = max(0.35, float(target_duration) * max(0.0, float(duration_tolerance_ratio)))
    if abs(video_cursor - target_duration) > tolerance:
        raise ValueError(
            f"镜头求解无法满足目标时长 target={target_duration:.3f}s，实际={video_cursor:.3f}s"
            f"（容差 ±{tolerance:.3f}s = {duration_tolerance_ratio:.0%}）"
        )
    return segments


def check_original_windows(windows: Sequence[Dict[str, Any]], segments: Sequence[Dict[str, Any]]) -> None:
    """Class ①: each original window must be carried segment-by-segment by matching source."""
    ordered = sorted(segments, key=lambda row: row["output_range_sec"][0])
    for window in windows:
        start, end = window["output_range_sec"]
        cursor = start
        for segment in ordered:
            seg_start, seg_end = segment["output_range_sec"]
            piece_start, piece_end = max(start, seg_start), min(end, seg_end)
            if piece_end <= piece_start:
                continue
            if segment["source_id"] != window["source_id"]:
                raise ValueError(f"原声 {window['dialogue_id']} 的承载片段来源不一致")
            rate = float(segment["playback_rate"])
            expected_source = float(segment["source_range_sec"][0]) + (piece_start - seg_start) * rate
            actual_source = float(window["source_range_sec"][0]) + (piece_start - start)
            if abs(expected_source - actual_source) > _HANDOFF_TOLERANCE_SEC:
                raise ValueError(f"原声 {window['dialogue_id']} 与承载片段不同步")
            if abs(rate - 1.0) > _HANDOFF_TOLERANCE_SEC:
                raise ValueError(f"必保原声承载片段默认速率必须为 1：{segment['segment_id']}")
            cursor = max(cursor, piece_end)
        if end - cursor > _HANDOFF_TOLERANCE_SEC:
            raise ValueError(f"原声 {window['dialogue_id']} 未被视频片段完整承载")


def check_narration_speech(narration_segments: Sequence[Dict[str, Any]]) -> None:
    """Class ②: speech ranges must sit inside their narration placement; may cross cuts."""
    for segment in narration_segments:
        start, end = segment["output_range_sec"]
        for speech_start, speech_end in segment["output_speech_ranges_sec"]:
            if speech_start < start - _HANDOFF_TOLERANCE_SEC or speech_end > end + _HANDOFF_TOLERANCE_SEC:
                raise ValueError(f"旁白 {segment['unit_id']} speech 超出实际落位")


def check_final_cues(
    final_cues: Sequence[Dict[str, Any]], narration_segments: Sequence[Dict[str, Any]],
    windows: Sequence[Dict[str, Any]],
) -> None:
    """Class ③: cues belong to a narration/original range; crossing video cuts is allowed."""
    legal = [tuple(segment["output_range_sec"]) for segment in narration_segments]
    legal += [tuple(window["output_range_sec"]) for window in windows]
    for cue in final_cues:
        start, end = cue["output_range_sec"]
        if not any(lo - 1e-4 <= start and end <= hi + 1e-4 for lo, hi in legal):
            raise ValueError(f"字幕 {cue['cue_id']} 超出旁白/原声合法输出范围")


def check_timeline_placement(
    windows: Sequence[Dict[str, Any]], narration_segments: Sequence[Dict[str, Any]],
    unit_spans: Dict[str, Dict[str, Any]], handoff_gap: float,
) -> None:
    """Global inequalities on the complete timeline, not isolated per segment."""
    by_unit = {unit: {**span} for unit, span in unit_spans.items()}
    for unit, span in by_unit.items():
        span["narration"] = next((n for n in narration_segments if n["unit_id"] == unit), None)
    for window in windows:
        owner = None
        for unit, span in by_unit.items():
            if window in span.get("before", []) or window in span.get("after", []):
                owner = span
                break
        if owner is None or owner["narration"] is None:
            raise ValueError(f"原声 {window['dialogue_id']} 没有所属叙事单元")
        narration = owner["narration"]
        n_start, n_end = narration["output_range_sec"]
        o_start, o_end = window["output_range_sec"]
        if window in owner.get("before", []):
            if o_end + handoff_gap > n_start + 1e-6:
                raise ValueError(f"before_narration 原声与旁白间隔不足：{window['dialogue_id']}")
        elif o_start < n_end + handoff_gap - 1e-6:
            raise ValueError(f"after_narration 原声与旁白间隔不足：{window['dialogue_id']}")
        for other in narration_segments:
            if other is narration:
                continue
            a_start, a_end = other["output_range_sec"]
            if (o_start < a_end + handoff_gap - 1e-6
                    and a_start < o_end + handoff_gap - 1e-6):
                raise ValueError(f"原声 {window['dialogue_id']} 与其他旁白冲突")


# ---------------------------------------------------------------------------
# Preview, review record and timeline lock
# ---------------------------------------------------------------------------

def render_preview(
    *, timeline: Dict[str, Any], revision_dir: Path, series_dir: Path, cfg: Dict[str, Any],
    materials: Dict[str, Any], max_duration: float,
) -> Path:
    """Low-resolution preview rendered by the same graph as the formal delivery."""
    ffmpeg = str(cfg["env"].get("ffmpeg") or "ffmpeg")
    ffprobe = str(cfg["env"].get("ffprobe") or "ffprobe")
    preview_cfg = (cfg.get("rules_snapshot") or {}).get("preview") or {}
    width = int(preview_cfg.get("width") or 540)
    height = int(preview_cfg.get("height") or 960)
    preview_dir = revision_dir / "preview"
    preview_dir.mkdir(parents=True, exist_ok=True)
    output = preview_dir / "review.mp4"
    burn = bool((cfg.get("rules_snapshot") or {}).get("output", {}).get("burn_subtitles", True))
    graph = build_render_graph(
        timeline=timeline, revision_dir=revision_dir, series_dir=series_dir,
        materials=materials, width=width, height=height, fps=30, duration=max_duration,
        ffmpeg=ffmpeg, ffprobe=ffprobe,
        ass_path=preview_dir / "review.ass" if burn else None,
        rules=cfg.get("rules_snapshot") or {},
    )
    filters_path = write_filter_script(graph["filters"], preview_dir / "review.filters.txt")
    try:
        command = graph["command"] + [
            "-filter_complex_script", str(filters_path),
            "-map", "[vcat]", "-map", "[acat]",
            "-t", f"{max_duration:.3f}", "-c:v", "libx264", "-preset", "veryfast",
            "-pix_fmt", "yuv420p", "-c:a", "aac", "-b:a", "128k", str(output),
        ]
        proc = subprocess.run(
            command, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=1800,
        )
    finally:
        filters_path.unlink(missing_ok=True)
    if proc.returncode != 0:
        raise RuntimeError(f"低清预览生成失败：{(proc.stderr or '')[-1200:]}")
    return output


def strip_plan_exclusions(value: Any) -> Any:
    excluded = {"status", "preview", "lock", "locked_at", "measured_at", "checked_at", "occurred_at", "cached"}
    if isinstance(value, dict):
        return {key: strip_plan_exclusions(item) for key, item in value.items() if key not in excluded}
    if isinstance(value, list):
        return [strip_plan_exclusions(item) for item in value]
    return value


def plan_freeze_segments(
    *, segments: Sequence[Dict[str, Any]], windows: Sequence[Dict[str, Any]],
    narration_segments: Sequence[Dict[str, Any]], duration: float, fps: int,
) -> List[Dict[str, Any]]:
    """Record the tail freeze explicitly; the renderer only executes recorded freezes."""
    if not segments:
        return []
    frame = 1.0 / max(1, int(fps))
    last = max(segments, key=lambda row: float((row.get("output_range_sec") or [0, 0])[1]))
    content_end = float((last.get("output_range_sec") or [0, 0])[1])
    missing = duration - content_end
    # A single reserved frame is legitimate padding, not a rounding leftover: the plan
    # always keeps one frame of tail slack so a frame-quantized encode can never clip
    # the last narration/window sample.
    if missing <= 1e-6:
        return []
    narration_end = max(
        (float((row.get("output_range_sec") or [0, 0])[1]) for row in narration_segments),
        default=0.0,
    )
    window_end = max(
        (float((row.get("output_range_sec") or [0, 0])[1]) for row in windows), default=0.0,
    )
    if narration_end >= max(window_end, content_end) - 1e-9:
        reason = "narration_tail"
    elif window_end > content_end + 1e-9:
        reason = "protected_dialogue_tail"
    else:
        reason = "output_rounding"
    src_end = float((last.get("source_range_sec") or [0, 0])[1])
    return [{
        "segment_id": "FZ001",
        "after_segment_id": str(last.get("segment_id") or ""),
        "source_id": str(last.get("source_id") or ""),
        "source_frame_sec": round(max(0.0, src_end - frame), 6),
        "output_range_sec": [round(content_end, 6), round(duration, 6)],
        "duration_sec": round(duration - content_end, 6),
        "reason": reason,
    }]


def _merge_spans(spans: Sequence[Any], duration: float) -> List[Tuple[float, float]]:
    pairs = []
    for row in spans:
        if not row or len(row) != 2:
            continue
        start = max(0.0, float(row[0]))
        end = min(duration, float(row[1]))
        if end > start:
            pairs.append((start, end))
    merged: List[Tuple[float, float]] = []
    for start, end in sorted(pairs):
        if merged and start <= merged[-1][1] + 1e-9:
            merged[-1] = (merged[-1][0], max(merged[-1][1], end))
        else:
            merged.append((start, end))
    return merged


def plan_bgm_envelope(
    *, narration_segments: Sequence[Dict[str, Any]], windows: Sequence[Dict[str, Any]],
    duration: float, rules: Dict[str, Any], base_gain: float,
) -> List[Dict[str, Any]]:
    """Duck the music under narration and preserved dialogue, with a short bed at the edges."""
    mixing = rules.get("mixing") or {}
    narration_gain = float(mixing.get("bgm_narration_gain") or 0.12)
    original_gain = float(mixing.get("bgm_original_gain") or 0.05)
    fade = float(mixing.get("handoff_fade_sec") or 0.10)
    narration = _merge_spans(
        [row.get("output_range_sec") for row in narration_segments], duration,
    )
    dialogue = _merge_spans([row.get("output_range_sec") for row in windows], duration)
    points = {0.0, duration}
    for start, end in narration + dialogue:
        points.update({start, end})
    edges = sorted(value for value in points if 0.0 <= value <= duration)
    rows: List[Dict[str, Any]] = []
    for start, end in zip(edges, edges[1:]):
        if end - start <= 1e-9:
            continue
        midpoint = (start + end) / 2.0
        if any(a <= midpoint <= b for a, b in narration):
            gain = narration_gain
        elif any(a <= midpoint <= b for a, b in dialogue):
            gain = original_gain
        else:
            gain = base_gain
        if rows and abs(rows[-1]["gain"] - gain) < 1e-9:
            rows[-1]["output_range_sec"][1] = round(end, 6)
            continue
        rows.append({"output_range_sec": [round(start, 6), round(end, 6)], "gain": gain})
    for index, row in enumerate(rows):
        length = row["output_range_sec"][1] - row["output_range_sec"][0]
        if index == 0:
            row["fade_in"] = round(min(max(fade, 0.6), length / 2.0), 6)
            row["fade_out"] = round(min(fade, length / 2.0), 6)
        elif index == len(rows) - 1:
            row["fade_in"] = round(min(fade, length / 2.0), 6)
            row["fade_out"] = round(min(max(fade, 0.8), length / 2.0), 6)
        else:
            row["fade_in"] = round(min(fade, length / 2.0), 6)
            row["fade_out"] = round(min(fade, length / 2.0), 6)
    return rows


def measure_bgm_rms_db(source: Path, ffmpeg: str, probe_sec: float = 30.0) -> Optional[float]:
    """Overall RMS level of the music bed over the span the cut actually uses."""
    command = [
        ffmpeg, "-hide_banner", "-nostats", "-t", f"{max(1.0, probe_sec):.1f}", "-i", str(source),
        "-af", "astats=metadata=1:reset=0", "-f", "null", "-",
    ]
    try:
        proc = subprocess.run(
            command, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=120,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    levels = re.findall(r"RMS level dB:\s*(-?\d+(?:\.\d+)?)", proc.stderr or "")
    return float(levels[-1]) if levels else None


def plan_bgm(
    *, state: Dict[str, Any], work_dir: Path, narration_segments: Sequence[Dict[str, Any]],
    windows: Sequence[Dict[str, Any]], duration: float, rules: Dict[str, Any],
    ffmpeg: str = "",
) -> Dict[str, Any]:
    """Read settings.bgm_path into the locked plan with identity, level and ducking envelope."""
    settings = state.get("settings") or {}
    configured = str(settings.get("bgm_path") or "").strip()
    if not configured:
        return {"path": None, "sha256": None, "source_path": None, "gain": None,
                "gain_envelope": []}
    source = Path(configured).expanduser()
    if not source.is_absolute():
        source = (work_dir / source).resolve()
    if not source.is_file():
        raise FileNotFoundError(f"settings.bgm_path 指向的 BGM 不存在：{source}")
    mixing = rules.get("mixing") or {}
    base_gain = float(settings.get("bgm_gain") or mixing.get("bgm_gain") or 0.22)
    if base_gain <= 0:
        raise ValueError(f"BGM 音量无效：{base_gain}")
    # 素材电平差异极大（-33 dBFS 的音乐按 0.22 增益等于听不见），先归一化到目标 RMS。
    target_db = float(mixing.get("bgm_target_rms_db") or -20.0)
    source_db = (
        measure_bgm_rms_db(source, ffmpeg, probe_sec=min(30.0, max(1.0, duration)))
        if ffmpeg else None
    )
    normalize_gain = 1.0
    if source_db is not None and source_db < 0:
        normalize_gain = round(min(8.0, max(0.1, 10 ** ((target_db - source_db) / 20.0))), 6)
    return {
        "path": str(source),
        "sha256": sha256(source),
        "source_path": str(source),
        "gain": base_gain,
        "source_rms_db": round(source_db, 3) if source_db is not None else None,
        "target_rms_db": target_db,
        "normalize_gain": normalize_gain,
        "gain_envelope": plan_bgm_envelope(
            narration_segments=narration_segments, windows=windows, duration=duration,
            rules=rules, base_gain=base_gain,
        ),
    }


def build_timeline(
    *, state: Dict[str, Any], authoring: Dict[str, Any], materials_fp: str,
    segments: Sequence[Dict[str, Any]], narration_segments: Sequence[Dict[str, Any]],
    windows: Sequence[Dict[str, Any]], final_cues: Dict[str, Any],
    duration: float, preview_path: Path, review: Optional[Dict[str, Any]],
    freeze_segments: Sequence[Dict[str, Any]] = (),
    bgm: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    rules = state.get("rules_snapshot") or {}
    output_cfg = rules.get("output") or {}
    preview_cfg = rules.get("preview") or {}
    ratio = sum(
        end - start for item in narration_segments for start, end in item["output_speech_ranges_sec"]
    ) / duration
    threshold = float((rules.get("narration") or {}).get("coverage_threshold") or 0.70)
    operator = str((rules.get("narration") or {}).get("coverage_operator") or "gt")
    passed = ratio > threshold if operator == "gt" else ratio >= threshold
    if not passed:
        raise ValueError(
            f"旁白覆盖率不达标：{ratio:.6f} {operator} {threshold:.2f}；不补话、不改目标时长"
        )
    plan: Dict[str, Any] = {
        "schema_version": 1,
        "series_id": authoring.get("series_id") or state.get("series_id"),
        "task_id": authoring.get("task_id") or state.get("task_id"),
        "revision": authoring.get("revision") or state.get("current_revision"),
        "inputs": {
            "authoring_fingerprint": canonical_json_sha256(authoring),
            "selected_materials_fingerprint": materials_fp,
            "runtime_fingerprint": (state.get("runtime_snapshot") or {}).get("fingerprint"),
            "rules_fingerprint": canonical_json_sha256(rules),
        },
        "output": {
            "width": int(output_cfg.get("width") or 1080),
            "height": int(output_cfg.get("height") or 1920),
            "fps": int(output_cfg.get("fps") or 30),
            "duration_sec": round(duration, 6),
        },
        "video_segments": list(segments),
        "freeze_segments": [dict(item) for item in freeze_segments],
        "narration_segments": list(narration_segments),
        "source_audio": {
            "default_gain": 0.0,
            "windows": [
                {key: value for key, value in window.items() if key != "text"}
                for window in windows
            ],
        },
        "bgm": dict(bgm or {"path": None, "sha256": None, "source_path": None,
                            "gain": None, "gain_envelope": []}),
        "subtitles": {
            "style": {
                "font": "Microsoft YaHei", "font_size_px": 48, "bottom_margin_px": 100,
                "color": "#FFFFFF", "outline_color": "#000000", "outline_width_px": 2,
            },
            "final_cues": final_cues["cues"],
            "fingerprint": final_cues["fingerprint"],
            "alignment": final_cues["alignment"],
        },
        "coverage": {
            "video_duration_sec": round(duration, 6),
            "narration_speaking_duration_sec": round(sum(
                end - start for item in narration_segments for start, end in item["output_speech_ranges_sec"]
            ), 6),
            "ratio": round(ratio, 6),
            "operator": operator,
            "threshold": threshold,
            "passed": True,
        },
    }
    plan_fp = canonical_json_sha256(strip_plan_exclusions(plan))
    plan["status"] = "locked"
    plan["preview"] = {
        "path": safe_relative_path(preview_path, preview_path.parent.parent),
        "width": int(preview_cfg.get("width") or 540),
        "height": int(preview_cfg.get("height") or 960),
        "plan_fingerprint": plan_fp,
        "content_review": {
            "status": str((review or {}).get("status") or "pending"),
            "reviewed_plan_fingerprint": str((review or {}).get("reviewed_plan_fingerprint") or plan_fp),
            "issues": list((review or {}).get("issues") or []),
            "checks": {
                key: str(((review or {}).get("checks") or {}).get(key) or "")
                for key in REVIEW_CHECK_KEYS
            },
        },
    }
    plan["lock"] = {"plan_fingerprint": plan_fp, "locked_at": now_iso()}
    return plan


def record_semantic_retry(
    state: Dict[str, Any], unit_id: str, reason: str, *, max_retries: int = 2
) -> Dict[str, Any]:
    """Only Agent semantic revisions after an orchestration failure are counted."""
    counts = dict(state.get("agent_retry_counts") or {})
    used = int(counts.get(unit_id) or 0)
    if used >= max_retries:
        raise ValueError(f"单元 {unit_id} 已达 {max_retries} 次 Agent 语义返修上限")
    counts[unit_id] = used + 1
    state["agent_retry_counts"] = counts
    state["last_error"] = {
        "code": "agent_semantic_revision", "message": reason,
        "unit_ids": [unit_id], "retryable": True, "occurred_at": now_iso(),
    }
    return state


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------

def _clear_partial_revision(target: Path) -> None:
    """Drop a half-created revision directory so a failed allocation can be retried."""
    if not target.exists():
        return
    if (target / "timeline.yaml").is_file():
        raise FileExistsError(
            f"修订目录已存在且已产出时间轴，请直接续跑或另开修订：{target}"
        )
    shutil.rmtree(target)


def allocate_new_revision(
    work_dir: Path, state: Dict[str, Any], reason: str = "rerender",
) -> Path:
    """Start the next revision after a delivery; the delivered revision keeps its files."""
    current = int(state.get("current_revision") or 1)
    delivered = int(state.get("last_valid_delivery_revision") or 0)
    if current > delivered:
        raise ValueError(
            f"当前修订 r{current:04d} 尚未交付，不能新建修订；先完成 Step 5 或继续当前修订"
        )
    previous = current_revision_path(state, work_dir)
    authoring_src = previous / "authoring.yaml"
    if not authoring_src.is_file():
        raise FileNotFoundError(f"上一修订缺少 authoring.yaml：{authoring_src}")
    number = current + 1
    target = work_dir / f"revisions/r{number:04d}"
    series_dir = work_dir.parent
    task_id = str(state.get("task_id") or "")
    # 先校验系列状态并占用草稿，全部通过后才落盘，失败可原样重试。
    with series_lock(series_dir):
        series = read_yaml(series_dir / "series.yaml") or {}
        active = series.get("active_task_id")
        if active and active != task_id:
            raise ValueError(f"系列仍有活动任务 {active}，不能为 {task_id} 开新修订")
        if "continuity" not in series:
            raise ValueError(f"series.yaml 缺少 continuity：{series_dir / 'series.yaml'}")
        _clear_partial_revision(target)
        series["active_task_id"] = task_id
        series["draft"] = {
            "task_id": task_id,
            "revision": number,
            "authoring_ref": safe_relative_path(target / "authoring.yaml", series_dir),
            "status": "pending",
        }
        save_series_state(series_dir, series)
    target.mkdir(parents=True)
    authoring = read_yaml(authoring_src) or {}
    authoring["revision"] = number
    atomic_write_yaml(target / "authoring.yaml", authoring)
    for name in ("audio", "tts_segments", "cache"):
        source = previous / name
        if source.is_dir():
            shutil.copytree(source, target / name)
    meta = previous / "tts_meta.json"
    if meta.is_file():
        shutil.copy2(meta, target / meta.name)
    revisions = state.setdefault("revisions", [])
    revisions.append({
        "revision": number,
        "parent_revision": current,
        "directory": f"revisions/r{number:04d}",
        "reason": reason,
        "changed_units": [],
        "status": "draft",
    })
    state["current_revision"] = number
    state["status"] = "running"
    state["current_step"] = "step2"
    state["resume"] = {"step": "step2", "phase": "authoring", "unit_id": None}
    state["last_error"] = None
    stages = state.setdefault("stages", {})
    for step in ("step2", "step3", "step4", "step5"):
        stages[step] = {
            "status": "pending", "input_fingerprint": None, "output_fingerprint": None,
            "started_at": None, "finished_at": None,
        }
    save_task_state(state)
    return target


def delivered_snapshot(revision_dir: Path, state: Dict[str, Any]) -> Dict[str, Any]:
    """Read back an already delivered revision without touching any artifact."""
    timeline = read_yaml(revision_dir / "timeline.yaml") or {}
    preview = revision_dir / "preview" / "review.mp4"
    return {
        "status": "already_delivered",
        "step": "step2_cut",
        "readonly": True,
        "revision": int(state.get("current_revision") or 1),
        "timeline": str(revision_dir / "timeline.yaml"),
        "preview": str(preview) if preview.is_file() else None,
        "plan_fingerprint": str((timeline.get("lock") or {}).get("plan_fingerprint") or ""),
        "duration_sec": (timeline.get("output") or {}).get("duration_sec"),
        "coverage": (timeline.get("coverage") or {}).get("ratio"),
        "freeze_segments": timeline.get("freeze_segments") or [],
        "bgm": timeline.get("bgm") or {},
        "message": "该修订已交付，未重跑也未改写任何文件；如需重做请加 --new-revision 开新修订",
    }


def orchestrate(
    *, task_path: Path, work_dir: Path, state: Dict[str, Any], data: Dict[str, Any],
    revision_dir: Path, cfg: Dict[str, Any], review: Optional[Dict[str, Any]] = None,
    semantic_retry_unit: str = "",
) -> Dict[str, Any]:
    current = int(state.get("current_revision") or 1)
    delivered = int(state.get("last_valid_delivery_revision") or 0)
    if current <= delivered:
        return delivered_snapshot(revision_dir, state)
    materials_path = work_dir.parent / "materials.yaml"
    materials = read_yaml(materials_path) or {}
    authoring_path = revision_dir / "authoring.yaml"
    authoring, errors = load_authoring(authoring_path, materials_path=materials_path)
    if errors or authoring is None:
        raise ValueError("authoring.yaml 校验失败：" + "; ".join(errors or ["无法加载"]))
    identity = validate_material_identity(state, authoring, materials, series_dir=work_dir.parent)
    subset = identity["subset"]
    if review:
        validate_content_review(review)

    if semantic_retry_unit:
        max_retries = int(((state.get("rules_snapshot") or {}).get("revision") or {}).get(
            "max_agent_retries_per_unit", 2))
        with task_lock(work_dir):
            state = load_task_state(work_dir) or state
            state = record_semantic_retry(state, semantic_retry_unit, "Agent semantic revision", max_retries=max_retries)
            save_task_state(state)

    # Emotion is metadata only: formal TTS always uses the unified narrator expression.

    measured = measure_voiceover(
        synthesize_formal_voiceover(
            task_path=task_path, work_dir=work_dir, revision_dir=revision_dir,
            state=state, data=data, authoring=authoring, cfg=cfg,
        ),
        revision_dir, cfg, state,
    )
    rules = state.get("rules_snapshot") or {}
    arrangement = rules.get("arrangement") or {}
    handoff_gap = float(arrangement.get("source_handoff_gap_sec") or 0.10)
    speed_range = [float(x) for x in (arrangement.get("video_speed_range") or [0.90, 1.15])]
    windows, narration_segments, unit_spans = place_audio_units(
        authoring, measured, materials, handoff_gap
    )
    target = float((state.get("settings") or {}).get("target_duration_sec") or 0)
    if not math.isfinite(target) or target <= 0:
        raise ValueError("task.settings.target_duration_sec 缺失或无效")
    segments = solve_video_segments(
        authoring=authoring, materials=materials, subset=subset, unit_spans=unit_spans,
        windows=windows, target_duration=target, speed_range=speed_range, handoff_gap=handoff_gap,
        duration_tolerance_ratio=float(
            (state.get("settings") or {}).get("duration_tolerance_ratio")
            or ((rules.get("duration") or {}).get("tolerance_ratio"))
            or 0.10
        ),
    )
    check_original_windows(windows, segments)
    check_narration_speech(narration_segments)
    final_cues = build_final_cues(
        units=[{
            "unit_id": row["unit_id"], "narration": row["narration"], "wav": row["wav"],
            "output_range_sec": next(
                item["output_range_sec"] for item in narration_segments
                if item["unit_id"] == row["unit_id"]
            ),
            "audio_speech_ranges_sec": row["audio_speech_ranges_sec"],
            "playback_rate": 1.0,
        } for row in measured],
        dialogues=[{**window} for window in windows],
        cache_dir=revision_dir / "cache" / "alignment",
        asr_python=str((cfg.get("recap") or {}).get("asr_python") or ""),
        device=str((cfg.get("asr") or {}).get("device") or "auto"),
        compute_type=str((cfg.get("asr") or {}).get("compute_type") or "auto"),
    )
    check_final_cues(final_cues["cues"], narration_segments, windows)
    check_timeline_placement(windows, narration_segments, unit_spans, handoff_gap)

    fps = int(((state.get("rules_snapshot") or {}).get("output") or {}).get("fps") or 30)
    content_end = max(
        float(segments[-1]["output_range_sec"][1]),
        max(window["output_range_sec"][1] for window in windows) if windows else 0.0,
        max((float(row["output_range_sec"][1]) for row in narration_segments), default=0.0),
    )
    # Keep one frame of tail slack: the encode is frame-quantized, so a plan that ends
    # exactly on the last narration sample renders a container a few milliseconds short
    # and the finalize step then reports a truncated voiceover.
    duration = round(content_end + 1.0 / max(1, fps), 6)
    freeze_segments = plan_freeze_segments(
        segments=segments, windows=windows, narration_segments=narration_segments,
        duration=duration, fps=fps,
    )
    bgm = plan_bgm(
        state=state, work_dir=work_dir, narration_segments=narration_segments,
        windows=windows, duration=duration, rules=rules,
        ffmpeg=str(cfg["env"].get("ffmpeg") or ""),
    )
    plan = build_timeline(
        state=state, authoring=authoring, materials_fp=identity["fingerprint"],
        segments=segments, narration_segments=narration_segments, windows=windows,
        final_cues=final_cues, duration=duration,
        preview_path=revision_dir / "preview" / "review.mp4", review=review,
        freeze_segments=freeze_segments, bgm=bgm,
    )
    preview_path = render_preview(
        timeline=plan, revision_dir=revision_dir, series_dir=work_dir.parent,
        cfg=cfg, materials=materials, max_duration=duration,
    )
    atomic_write_yaml(revision_dir / "timeline.yaml", plan)
    if str((review or {}).get("status") or "") == "passed":
        series_dir = work_dir.parent
        with series_lock(series_dir):
            series = read_yaml(series_dir / "series.yaml") or {}
            save_series_state(series_dir, merge_series_understanding(series, authoring))
    return {
        "status": "locked",
        "step": "step2_cut",
        "task_path": str(task_path),
        "revision": int(plan.get("revision") or 1),
        "timeline": str(revision_dir / "timeline.yaml"),
        "preview": str(preview_path),
        "plan_fingerprint": plan["lock"]["plan_fingerprint"],
        "duration_sec": round(duration, 6),
        "coverage": plan["coverage"]["ratio"],
        "video_segments": len(segments),
        "freeze_segments": [dict(item) for item in freeze_segments],
        "bgm": {
            "path": bgm.get("path"),
            "sha256": bgm.get("sha256"),
            "gain": bgm.get("gain"),
            "normalize_gain": bgm.get("normalize_gain"),
            "source_rms_db": bgm.get("source_rms_db"),
            "envelope_segments": len(bgm.get("gain_envelope") or []),
        },
        "narration_segments": len(narration_segments),
        "alignment": {
            unit_id: {"status": row["status"], "backend": row["backend"]}
            for unit_id, row in final_cues["alignment"].items()
        },
    }


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--task", required=True, help="task.yaml or autocut_task.json (batch-1 dual write)")
    parser.add_argument("--config", default=None, help="Recorded only; execution uses task snapshot")
    parser.add_argument("--content-review", default="", help="Optional Agent review JSON")
    parser.add_argument("--semantic-retry-unit", default="", help="Count one Agent semantic retry after failure")
    parser.add_argument(
        "--new-revision", action="store_true",
        help="Start the next revision after a delivery; the delivered revision keeps its files",
    )
    parser.add_argument("--revision-reason", default="rerender", help="Reason recorded on the new revision")
    args = parser.parse_args(argv)
    try:
        task_path, work_dir, state, data, revision_dir = resolve_paths(args.task)
        if args.new_revision:
            with task_lock(work_dir):
                state = load_task_state(work_dir) or state
                revision_dir = allocate_new_revision(
                    work_dir, state, reason=args.revision_reason,
                )
            state = load_task_state(work_dir) or state
        cfg = config_from_snapshot(state)
        review = None
        if args.content_review:
            review = read_json(Path(args.content_review).expanduser().resolve())
            if not isinstance(review, dict):
                raise ValueError("--content-review 必须是 JSON 对象")
        result = orchestrate(
            task_path=task_path, work_dir=work_dir, state=state, data=data,
            revision_dir=revision_dir, cfg=cfg, review=review,
            semantic_retry_unit=args.semantic_retry_unit,
        )
    except Exception as exc:
        print_json_result({
            "status": "failed", "step": "step2_cut", "error": str(exc),
            "task": args.task,
        })
        return 1
    print_json_result(result)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
