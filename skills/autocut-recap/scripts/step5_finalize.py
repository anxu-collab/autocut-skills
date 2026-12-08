#!/usr/bin/env python
"""Step 5: technical acceptance, coverage recompute and idempotent series commit.

Contract: references/design-v2/07 §2. The checks run in fixed order; no content
scoring, listening score or engineering export is performed here.
"""
from __future__ import annotations

import argparse
import copy
import json
import math
import re
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple

import numpy as np

SCRIPTS_DIR = Path(__file__).resolve().parent
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

from lib.alignment import map_audio_time
from lib.fp import canonical_json_sha256
from lib.render_graph import _fps_value
from lib.runtime import load_config, now_iso, print_json_result, safe_relative_path, sha256
from lib.speech_activity import DEFAULT_PARAMS as SAD_PARAMS, detect_speech_ranges
from lib.task_state import (
    STAGE_IDS,
    current_revision_path,
    load_task_state,
    read_yaml,
    record_error,
    save_series_state,
    save_task_state,
    series_lock,
    set_stage,
    task_lock,
)
import step2_cut
import step4_render as step4


# ---------------------------------------------------------------------------
# Media inspection
# ---------------------------------------------------------------------------

def probe_media(ffprobe: str, path: Path) -> Dict[str, Any]:
    command = [
        ffprobe, "-v", "error",
        "-show_entries", "stream=index,codec_type,width,height,r_frame_rate,duration,nb_frames:format=duration",
        "-of", "json", str(path),
    ]
    proc = subprocess.run(
        command, capture_output=True, text=True, encoding="utf-8", errors="replace",
        timeout=120, check=False,
    )
    if proc.returncode != 0:
        raise RuntimeError(f"ffprobe 解析失败：{(proc.stderr or '')[-600:]}")
    doc = json.loads(proc.stdout or "{}")
    streams = doc.get("streams") or []
    video = next((row for row in streams if row.get("codec_type") == "video"), None)
    audio = next((row for row in streams if row.get("codec_type") == "audio"), None)
    duration = float((doc.get("format") or {}).get("duration") or 0)
    if not math.isfinite(duration) or duration <= 0:
        raise ValueError(f"最终 MP4 时长无效：{duration}")
    return {
        "duration_sec": round(duration, 6),
        "width": int((video or {}).get("width") or 0),
        "height": int((video or {}).get("height") or 0),
        "fps": _fps_value((video or {}).get("r_frame_rate")),
        "has_video": video is not None,
        "has_audio": audio is not None,
        "video_duration_sec": round(float((video or {}).get("duration") or 0), 6),
        "audio_duration_sec": round(float((audio or {}).get("duration") or 0), 6),
        "video_frames": int((video or {}).get("nb_frames") or 0),
        "audio_frames": int((audio or {}).get("nb_frames") or 0),
    }


def decode_check(ffmpeg: str, path: Path) -> bool:
    command = [ffmpeg, "-v", "error", "-nostdin", "-i", str(path), "-f", "null", "-"]
    proc = subprocess.run(
        command, capture_output=True, text=True, encoding="utf-8", errors="replace",
        timeout=3600, check=False,
    )
    return proc.returncode == 0 and not (proc.stderr or "").strip()


# ---------------------------------------------------------------------------
# Technical quality measurements
# ---------------------------------------------------------------------------

DEFAULT_QC_THRESHOLDS: Dict[str, float] = {
    "min_black_duration_sec": 0.08,
    "black_pixel_threshold": 0.10,
    "max_black_duration_sec": 0.50,
    "max_black_total_sec": 0.75,
    "flash_scene_score": 0.95,
    "flash_frame_diff": 24.0,
    "flash_return_diff": 6.0,
    "flash_window_frames": 5,
    "flash_before_frames": 2,
    "max_flash_frames": 2,
    "silence_noise_db": -45.0,
    "min_silence_duration_sec": 1.0,
    "max_silence_duration_sec": 2.50,
    "max_silence_total_sec": 3.50,
    "loudness_min_lufs": -24.0,
    "loudness_max_lufs": -6.0,
    "max_true_peak_dbtp": -0.5,
    "max_stream_gap_sec": 0.10,
}


def qc_thresholds(state: Dict[str, Any]) -> Dict[str, float]:
    values = dict(DEFAULT_QC_THRESHOLDS)
    configured = ((state.get("rules_snapshot") or {}).get("qc") or {})
    for key in values:
        if key in configured:
            values[key] = float(configured[key])
    return values


def _run_ffmpeg_log(ffmpeg: str, path: Path, extra: Sequence[str], timeout: int = 900) -> str:
    command = [ffmpeg, "-v", "info", "-nostdin", "-hide_banner", "-i", str(path)] + list(extra)
    proc = subprocess.run(
        command, capture_output=True, text=True, encoding="utf-8", errors="replace",
        timeout=timeout, check=False,
    )
    if proc.returncode != 0:
        raise RuntimeError(f"技术终检测量失败：{(proc.stderr or '')[-800:]}")
    return proc.stderr or ""


def parse_black_log(text: str, thresholds: Dict[str, float]) -> Dict[str, Any]:
    pattern = re.compile(
        r"black_start:([0-9.]+)\s+black_end:([0-9.]+)\s+black_duration:([0-9.]+)"
    )
    segments = [{
        "start": round(float(start), 3), "end": round(float(end), 3),
        "duration": round(float(duration), 3),
    } for start, end, duration in pattern.findall(text)]
    longest = max((row["duration"] for row in segments), default=0.0)
    total = round(sum(row["duration"] for row in segments), 3)
    return {
        "segments": segments, "count": len(segments),
        "max_duration_sec": round(longest, 3), "total_duration_sec": total,
        "threshold": {
            "min_duration_sec": thresholds["min_black_duration_sec"],
            "pixel_threshold": thresholds["black_pixel_threshold"],
            "max_duration_sec": thresholds["max_black_duration_sec"],
            "max_total_sec": thresholds["max_black_total_sec"],
        },
        "passed": longest <= thresholds["max_black_duration_sec"] + 1e-9
        and total <= thresholds["max_black_total_sec"] + 1e-9,
    }


def parse_scene_candidates(text: str) -> Dict[str, Any]:
    """High-difference frame changes; a normal cut also lands here, so this is only a candidate list."""
    timestamps = [round(float(value), 3) for value in re.findall(r"pts_time:([0-9.]+)", text)]
    return {"timestamps_sec": timestamps, "count": len(timestamps)}


def _sample_gray_frames(
    ffmpeg: str, path: Path, start: float, duration: float, fps: int,
    width: int = 64, height: int = 36,
) -> Any:
    command = [
        ffmpeg, "-v", "error", "-nostdin", "-ss", f"{max(0.0, start):.6f}",
        "-t", f"{duration:.6f}", "-i", str(path), "-an",
        "-vf", f"fps={fps},scale={width}:{height},format=gray",
        "-f", "rawvideo", "-",
    ]
    proc = subprocess.run(
        command, capture_output=True, timeout=120, check=False,
    )
    if proc.returncode != 0:
        raise RuntimeError(f"闪帧取证解码失败：{(proc.stderr or b'')[-600:]!r}")
    frame_size = width * height
    count = len(proc.stdout) // frame_size
    if count <= 0:
        return np.zeros((0, height, width), dtype=np.float32)
    return np.frombuffer(
        proc.stdout[:count * frame_size], dtype=np.uint8,
    ).reshape(count, height, width).astype(np.float32)


def verify_flash_frames(
    ffmpeg: str, path: Path, candidates: Sequence[float], thresholds: Dict[str, float], fps: int,
) -> Dict[str, Any]:
    """A real flash is a frame that differs from both neighbours while they still match each other."""
    fps = max(1, int(fps))
    before = int(thresholds.get("flash_before_frames", 2))
    window = max(3, int(thresholds.get("flash_window_frames", 5)))
    high = float(thresholds.get("flash_frame_diff", 24.0))
    low = float(thresholds.get("flash_return_diff", 6.0))
    frames_found: List[float] = []
    for timestamp in candidates:
        start = max(0.0, float(timestamp) - before / fps)
        frames = _sample_gray_frames(ffmpeg, path, start, window / fps, fps)
        if frames.shape[0] < 3:
            continue
        hit = False
        for index in range(1, frames.shape[0] - 1):
            forward = float(np.abs(frames[index] - frames[index - 1]).mean())
            backward = float(np.abs(frames[index + 1] - frames[index]).mean())
            restored = float(np.abs(frames[index + 1] - frames[index - 1]).mean())
            if forward >= high and backward >= high and restored <= low:
                frames_found.append(round(start + index / fps, 3))
                hit = True
                break
        if not hit:
            continue
    unique: List[float] = []
    for value in frames_found:
        if not unique or value - unique[-1] > 2.0 / fps:
            unique.append(value)
    return {
        "frames": unique,
        "count": len(unique),
        "candidates": {"timestamps_sec": [round(float(v), 3) for v in candidates],
                       "count": len(candidates)},
        "threshold": {
            "scene_score": thresholds["flash_scene_score"],
            "frame_diff": high,
            "return_diff": low,
            "window_frames": window,
            "max_frames": int(thresholds["max_flash_frames"]),
        },
        "passed": len(unique) <= int(thresholds["max_flash_frames"]),
    }


def parse_silence_log(text: str, thresholds: Dict[str, float]) -> Dict[str, Any]:
    pattern = re.compile(
        r"silence_end:\s*([0-9.]+)\s*\|\s*silence_duration:\s*([0-9.]+)"
    )
    segments = [{
        "end": round(float(end), 3), "duration": round(float(duration), 3),
    } for end, duration in pattern.findall(text)]
    longest = max((row["duration"] for row in segments), default=0.0)
    total = round(sum(row["duration"] for row in segments), 3)
    return {
        "segments": segments, "count": len(segments),
        "max_duration_sec": round(longest, 3), "total_duration_sec": total,
        "threshold": {
            "noise_db": thresholds["silence_noise_db"],
            "min_duration_sec": thresholds["min_silence_duration_sec"],
            "max_duration_sec": thresholds["max_silence_duration_sec"],
            "max_total_sec": thresholds["max_silence_total_sec"],
        },
        "passed": longest <= thresholds["max_silence_duration_sec"] + 1e-9
        and total <= thresholds["max_silence_total_sec"] + 1e-9,
    }


def parse_loudness_log(text: str, thresholds: Dict[str, float]) -> Dict[str, Any]:
    loudness = re.findall(r"I:\s*(-?[0-9.]+)\s*LUFS", text)
    peak = re.findall(r"Peak:\s*(-?[0-9.]+)\s*dBFS", text)
    integrated = float(loudness[-1]) if loudness else None
    true_peak = float(peak[-1]) if peak else None
    passed = (
        integrated is not None and true_peak is not None
        and thresholds["loudness_min_lufs"] <= integrated <= thresholds["loudness_max_lufs"]
        and true_peak <= thresholds["max_true_peak_dbtp"] + 1e-9
    )
    return {
        "integrated_lufs": integrated, "true_peak_dbtp": true_peak,
        "threshold": {
            "min_lufs": thresholds["loudness_min_lufs"],
            "max_lufs": thresholds["loudness_max_lufs"],
            "max_true_peak_dbtp": thresholds["max_true_peak_dbtp"],
        },
        "passed": passed,
    }


def measure_technical_quality(
    ffmpeg: str, path: Path, thresholds: Dict[str, float], fps: int = 30,
) -> Dict[str, Any]:
    black_log = _run_ffmpeg_log(ffmpeg, path, [
        "-an", "-vf",
        f"blackdetect=d={thresholds['min_black_duration_sec']:.3f}:"
        f"pix_th={thresholds['black_pixel_threshold']:.3f}",
        "-f", "null", "-",
    ])
    flash_log = _run_ffmpeg_log(ffmpeg, path, [
        "-an", "-vf", f"select=gt(scene\\,{thresholds['flash_scene_score']:.3f}),showinfo",
        "-fps_mode", "vfr", "-f", "null", "-",
    ])
    silence_log = _run_ffmpeg_log(ffmpeg, path, [
        "-vn", "-af",
        f"silencedetect=noise={thresholds['silence_noise_db']:.1f}dB:"
        f"d={thresholds['min_silence_duration_sec']:.3f}",
        "-f", "null", "-",
    ])
    loudness_log = _run_ffmpeg_log(ffmpeg, path, [
        "-vn", "-map", "0:a:0", "-af", "ebur128=peak=true", "-f", "null", "-",
    ])
    candidates = parse_scene_candidates(flash_log)
    return {
        "black_frames": parse_black_log(black_log, thresholds),
        "flash_frames": verify_flash_frames(
            ffmpeg, path, candidates["timestamps_sec"], thresholds, fps,
        ),
        "abnormal_silence": parse_silence_log(silence_log, thresholds),
        "loudness": parse_loudness_log(loudness_log, thresholds),
        "thresholds": thresholds,
    }


def measure_stream_alignment(
    probe: Dict[str, Any], thresholds: Dict[str, float]
) -> Dict[str, Any]:
    """Compare the video stream, audio stream and container durations."""
    tolerance = float(thresholds.get("max_stream_gap_sec", 0.10))
    video = float(probe.get("video_duration_sec") or 0)
    audio = float(probe.get("audio_duration_sec") or 0)
    container = float(probe.get("duration_sec") or 0)
    gaps = [abs(video - audio), abs(video - container), abs(audio - container)]
    max_gap = round(max(gaps), 6) if all(value > 0 for value in (video, audio, container)) else None
    passed = (
        probe.get("has_video") and probe.get("has_audio")
        and max_gap is not None and max_gap <= tolerance
    )
    return {
        "video_duration_sec": video,
        "audio_duration_sec": audio,
        "container_duration_sec": container,
        "video_frames": int(probe.get("video_frames") or 0),
        "audio_frames": int(probe.get("audio_frames") or 0),
        "max_gap_sec": max_gap,
        "threshold": {"max_gap_sec": tolerance},
        "passed": bool(passed),
    }


# ---------------------------------------------------------------------------
# Coverage recompute (design-v2/06 §1)
# ---------------------------------------------------------------------------

def _merge_ranges(ranges: Sequence[Any]) -> List[Dict[str, float]]:
    merged: List[Dict[str, float]] = []
    pairs = [
        (float(row["start"]), float(row["end"])) if isinstance(row, dict) else (float(row[0]), float(row[1]))
        for row in ranges
    ]
    for start, end in sorted(pairs):
        if end <= start:
            continue
        if merged and start <= merged[-1]["end"] + 1e-9:
            merged[-1]["end"] = max(merged[-1]["end"], end)
        else:
            merged.append({"start": start, "end": end})
    return merged


def _wav_duration(ffprobe: str, path: Path) -> float:
    command = [
        ffprobe, "-v", "error", "-show_entries", "format=duration",
        "-of", "csv=p=0", str(path),
    ]
    proc = subprocess.run(
        command, capture_output=True, text=True, encoding="utf-8", errors="replace",
        timeout=60, check=False,
    )
    if proc.returncode != 0:
        raise RuntimeError(f"旁白 WAV 时长解析失败：{(proc.stderr or '')[-400:]}")
    duration = float((proc.stdout or "").strip())
    if not math.isfinite(duration) or duration <= 0:
        raise ValueError(f"旁白 WAV 时长无效：{path} -> {duration}")
    return duration


def recompute_coverage(
    *, timeline: Dict[str, Any], revision_dir: Path, state: Dict[str, Any],
    cfg: Dict[str, Any], actual_duration: float,
) -> Dict[str, Any]:
    """Derive speech duration from verified dry WAVs clipped to the final playback range."""
    ffmpeg = str(cfg["env"].get("ffmpeg") or "ffmpeg")
    ffprobe = str(cfg["env"].get("ffprobe") or "ffprobe")
    tolerance = float((cfg.get("recap") or {}).get("handoff_tolerance_sec") or 0.001)
    narration_rules = (state.get("rules_snapshot") or {}).get("narration") or {}
    mapped: List[Dict[str, float]] = []
    if not math.isfinite(actual_duration) or actual_duration <= 0:
        raise ValueError("覆盖率分母无效")

    for segment in timeline.get("narration_segments") or []:
        unit_id = str(segment.get("unit_id") or "")
        wav = revision_dir / str(segment.get("path") or "")
        if not wav.is_file():
            raise FileNotFoundError(f"旁白 WAV 不存在：{wav}")
        wav_sha = sha256(wav)
        if wav_sha != segment.get("audio_sha256"):
            raise ValueError(f"旁白 {unit_id} WAV 指纹与锁定时间轴不一致")
        gain = float(segment.get("gain") or 1.0)
        if gain <= 0:
            raise ValueError(f"旁白 {unit_id} 增益为零，不得计入覆盖率")
        wav_duration = _wav_duration(ffprobe, wav)
        measured = detect_speech_ranges(
            wav, cache_dir=revision_dir / "cache" / "speech", params=SAD_PARAMS,
            ffmpeg=ffmpeg, ffprobe=ffprobe, use_cache=True,
        )
        recorded = segment.get("speech_measurement") or {}
        if measured["detector_fingerprint"] != recorded.get("detector_fingerprint"):
            raise ValueError(f"旁白 {unit_id} SAD 指纹与锁定时间轴不一致")
        if measured["wav_sha256"] != recorded.get("wav_sha256"):
            raise ValueError(f"旁白 {unit_id} 测量缓存与正式 WAV 不一致")

        a0, a1 = (float(value) for value in segment.get("audio_range_sec") or [0.0, 0.0])
        o0, o1 = (float(value) for value in segment.get("output_range_sec") or [0.0, 0.0])
        rate = float(segment.get("playback_rate") or 1.0)
        if (not all(math.isfinite(value) for value in (a0, a1, o0, o1, rate))
                or a0 < -tolerance or a1 <= a0 + tolerance or rate <= 0
                or o0 < -tolerance or o1 <= o0 + tolerance):
            raise ValueError(f"旁白 {unit_id} 的区间或速率无效")
        if a1 > wav_duration + tolerance:
            raise ValueError(f"旁白 {unit_id} 的 audio_range_sec 超出 WAV 实际时长，存在截断")
        expected_output_duration = (a1 - a0) / rate
        if abs((o1 - o0) - expected_output_duration) > max(0.002, expected_output_duration * 1e-4):
            raise ValueError(f"旁白 {unit_id} 的音频/输出区间与 playback_rate 不一致")
        if o1 > actual_duration + tolerance:
            raise ValueError(f"旁白 {unit_id} 超出最终视频播放范围，存在截断")

        computed_output: List[List[float]] = []
        for start, end in measured.get("speech_ranges_sec") or []:
            raw_start, raw_end = float(start), float(end)
            if raw_end <= raw_start:
                continue
            if raw_start < a0 - tolerance or raw_end > a1 + tolerance:
                raise ValueError(f"旁白 {unit_id} 的语音区间超出实际使用的 WAV 片段")
            clipped_start = max(raw_start, a0)
            clipped_end = min(raw_end, a1)
            if clipped_end <= clipped_start:
                continue
            out_start = map_audio_time(clipped_start, o0, a0, rate)
            out_end = map_audio_time(clipped_end, o0, a0, rate)
            if out_start < -tolerance or out_end > actual_duration + tolerance:
                raise ValueError(f"旁白 {unit_id} 的语音落位超出最终视频范围")
            play_start = max(0.0, min(out_start, actual_duration))
            play_end = max(0.0, min(out_end, actual_duration))
            if play_end <= play_start:
                continue
            mapped.append({"start": play_start, "end": play_end})
            computed_output.append([round(play_start, 6), round(play_end, 6)])
        recorded_output = segment.get("output_speech_ranges_sec")
        if isinstance(recorded_output, list):
            if len(recorded_output) != len(computed_output):
                raise ValueError(f"旁白 {unit_id} 的 output_speech_ranges_sec 与复算结果不一致")
            for expected, actual in zip(computed_output, recorded_output):
                if len(actual) != 2 or any(
                    abs(float(expected[index]) - float(actual[index])) > tolerance for index in (0, 1)
                ):
                    raise ValueError(f"旁白 {unit_id} 的 output_speech_ranges_sec 与复算结果不一致")

    union = _merge_ranges(mapped)
    speaking_duration = sum(row["end"] - row["start"] for row in union)
    ratio = speaking_duration / actual_duration
    threshold = float(narration_rules.get("coverage_threshold") or 0.70)
    operator = str(narration_rules.get("coverage_operator") or "gt")
    passed = ratio > threshold if operator == "gt" else ratio >= threshold
    return {
        "speaking_duration_sec": speaking_duration,
        "mapped_speech_ranges_sec": union,
        "coverage": ratio,
        "threshold": threshold,
        "operator": operator,
        "passed": passed,
    }


# ---------------------------------------------------------------------------
# Subtitle contract
# ---------------------------------------------------------------------------

def validate_subtitle_contract(
    *, timeline: Dict[str, Any], srt_path: Path, production: Dict[str, Any],
) -> List[Dict[str, Any]]:
    expected = step4.subtitle_cues_payload((timeline.get("subtitles") or {}).get("final_cues") or [])
    actual = step4.parse_srt(srt_path)
    if actual != expected:
        raise ValueError("SRT 与 final_cues 的时间或文案不一致")
    if canonical_json_sha256({"cues": actual}) != production.get("srt_cues_fingerprint"):
        raise ValueError("SRT 指纹与正式渲染记录不一致")
    if (timeline.get("subtitles") or {}).get("fingerprint") != production.get("final_cues_fingerprint"):
        raise ValueError("烧录字幕的 final_cues 指纹与正式渲染记录不一致")
    for cue in actual:
        if cue["start"] < 0 or cue["end"] <= cue["start"]:
            raise ValueError(f"SRT cue 时间非法：{cue}")
    return actual


# ---------------------------------------------------------------------------
# Series continuity commit
# ---------------------------------------------------------------------------

def _referenced_units(authoring: Dict[str, Any]) -> set:
    return {str(unit.get("unit_id") or "") for unit in authoring.get("units") or [] if unit.get("unit_id")}


def validate_supported_units(authoring: Dict[str, Any], planned: Dict[str, Any]) -> None:
    known = _referenced_units(authoring)
    items: List[Dict[str, Any]] = list(planned.get("audience_known_additions") or [])
    items += list(planned.get("new_unresolved_hooks") or [])
    if planned.get("next_position"):
        items.append(planned["next_position"])
    for item in items:
        if not isinstance(item, dict):
            raise ValueError("planned_continuity 条目必须是对象")
        supported = item.get("supported_by_units") or []
        if not supported or any(str(unit_id) not in known for unit_id in supported):
            raise ValueError(f"接续条目 {item.get('item_id') or item.get('hook_id') or 'next_position'} 的 supported_by_units 无效")


def _canonical_ref(
    source_id: str, start: float, end: float, materials: Dict[str, Any],
) -> Optional[Dict[str, Any]]:
    eps = 1e-6
    for mapping in materials.get("upstream_mappings") or []:
        if mapping.get("verification") != "confirmed":
            continue
        if mapping.get("upstream_source_id") != source_id:
            continue
        u0, u1 = (float(value) for value in (mapping.get("upstream_range_sec") or [0, 0]))
        c0, c1 = (float(value) for value in (mapping.get("canonical_range_sec") or [0, 0]))
        if u1 <= u0 or not (start >= u0 - eps and end <= u1 + eps):
            continue
        slope = (c1 - c0) / (u1 - u0)
        return {
            "source_id": mapping.get("canonical_source_id"),
            "source_range_sec": [round(c0 + (start - u0) * slope, 6),
                                 round(c0 + (end - u0) * slope, 6)],
            "mapping_id": mapping.get("mapping_id"),
        }
    return None


def _material_source(source_id: str, materials: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    return next((row for row in materials.get("sources") or []
                 if str(row.get("source_id") or "") == source_id), None)


def _source_duration(row: Dict[str, Any]) -> float:
    try:
        duration = float(row.get("duration_sec") or 0)
    except (TypeError, ValueError):
        return 0.0
    return duration if math.isfinite(duration) and duration > 0 else 0.0


def _trusted_next_position(
    item: Dict[str, Any], materials: Dict[str, Any]
) -> Optional[Dict[str, Any]]:
    """Derive trust from materials identity/duration and confirmed mappings only."""
    source_id = str(item.get("source_id") or "")
    try:
        source_time = float(item.get("source_time_sec"))
    except (TypeError, ValueError):
        return None
    if not source_id or not math.isfinite(source_time) or source_time < 0:
        return None

    result = copy.deepcopy(item)
    result.pop("verification", None)
    result.pop("canonical_source_id", None)
    result.pop("canonical_ref", None)

    source = _material_source(source_id, materials)
    if source:
        duration = _source_duration(source)
        if not duration or source_time >= duration:
            return None
        result["source_sha256"] = source.get("sha256")
        result["source_duration_sec"] = round(duration, 6)
        result["trust"] = {
            "basis": "materials_source_identity", "source_id": source_id, "mapping_id": None,
        }
        return result

    ref = _canonical_ref(source_id, source_time, source_time, materials)
    if not ref:
        return None
    canonical = _material_source(str(ref.get("source_id") or ""), materials)
    if not canonical:
        return None
    canonical_time = float(ref["source_range_sec"][0])
    duration = _source_duration(canonical)
    if not duration or canonical_time >= duration:
        return None
    result["canonical_ref"] = ref
    result["source_sha256"] = canonical.get("sha256")
    result["source_duration_sec"] = round(duration, 6)
    result["trust"] = {
        "basis": "confirmed_mapping", "source_id": source_id,
        "mapping_id": ref.get("mapping_id"),
    }
    return result


def resolve_next_position(
    planned: Dict[str, Any], base: Dict[str, Any], materials: Dict[str, Any]
) -> Tuple[Any, str]:
    """Never advance next_position on self-reported verification or unknown identity."""
    if not planned.get("next_position"):
        return copy.deepcopy(base.get("next_position")), "none"
    trusted = _trusted_next_position(planned["next_position"], materials)
    if trusted:
        return trusted, "trusted_material_identity"
    return copy.deepcopy(base.get("next_position")), "unmapped_kept_base"


def _delivery_index(delivered: Sequence[Dict[str, Any]], commit_id: Any) -> Optional[int]:
    return next((index for index, row in enumerate(delivered)
                 if row.get("commit_id") == commit_id), None)


def _continuity_conflict(
    base: Dict[str, Any], continuity: Dict[str, Any], task_id: str = ""
) -> bool:
    """Conflict only when another task delivered after this task's own baseline."""
    delivered = list(continuity.get("delivered_tasks") or [])
    if not task_id:
        base_commit = base.get("commit_id")
        current_commit = continuity.get("commit_id")
        if base_commit and current_commit and base_commit != current_commit:
            return True
        base_version = int(base.get("version") or 0)
        current_version = int(continuity.get("version") or 0)
        return bool(not base_commit and current_version > base_version)

    if not delivered:
        return False
    own_indices = [index for index, row in enumerate(delivered) if row.get("task_id") == task_id]
    if own_indices:
        start = max(own_indices) + 1
    else:
        base_commit = base.get("commit_id")
        if not base_commit:
            start = 0
        else:
            base_index = _delivery_index(delivered, base_commit)
            if base_index is None:
                return True
            start = base_index + 1
    return any(row.get("task_id") != task_id for row in delivered[start:])


def commit_series(
    *, state: Dict[str, Any], work_dir: Path, timeline: Dict[str, Any],
    authoring: Dict[str, Any], materials: Dict[str, Any], production: Dict[str, Any],
    mp4_sha256: str,
) -> Tuple[str, bool, str]:
    task_id = str(state.get("task_id") or "")
    revision = int(production.get("revision") or 1)
    commit_key = f"{task_id}:r{revision:04d}"
    series_dir = work_dir.parent
    series_path = series_dir / "series.yaml"

    with series_lock(series_dir):
        series = read_yaml(series_path) or {}
        continuity = series.setdefault("continuity", {})
        base = state.get("continuity_base") or {}
        delivered = continuity.setdefault("delivered_tasks", [])
        existing = next((row for row in delivered if row.get("commit_id") == commit_key), None)
        planned = authoring.get("planned_continuity") or {}
        validate_supported_units(authoring, planned)
        next_position, next_reason = resolve_next_position(planned, base, materials)
        if existing:
            recorded = str(existing.get("mp4_sha256") or "")
            if recorded != mp4_sha256:
                raise ValueError(
                    f"{commit_key} 已交付的 MP4 哈希为 {recorded[:12]}…，本次为 {mp4_sha256[:12]}…；"
                    "已交付版本不可原地替换，请先以新修订重渲再提交"
                )
            return commit_key, False, next_reason

        draft = series.get("draft") or {}
        if (draft.get("task_id") != task_id or series.get("active_task_id") != task_id
                or int(draft.get("revision") or -1) != revision):
            raise ValueError("series.yaml 草稿/活动任务与当前提交不一致")
        if _continuity_conflict(base, continuity, task_id):
            state["continuity_conflict"] = {
                "commit_key": commit_key,
                "base": copy.deepcopy(base),
                "current": copy.deepcopy(continuity),
                "detected_at": now_iso(),
            }
            save_task_state(state)
            raise ValueError("continuity_base 已被其他有效交付改变，拒绝覆盖当前接续")

        audience = {row.get("item_id"): copy.deepcopy(row) for row in base.get("audience_known") or []}
        for item in planned.get("audience_known_additions") or []:
            audience[item["item_id"]] = {
                **copy.deepcopy(item), "task_id": task_id, "revision": revision,
            }
        resolved = {str(value) for value in planned.get("resolved_hook_ids") or []}
        hooks = {
            row.get("hook_id"): copy.deepcopy(row)
            for row in base.get("unresolved_hooks") or []
            if row.get("hook_id") not in resolved
        }
        for item in planned.get("new_unresolved_hooks") or []:
            hooks[item["hook_id"]] = {
                **copy.deepcopy(item), "task_id": task_id, "revision": revision,
            }

        used_ranges: List[Dict[str, Any]] = []
        for segment in timeline.get("video_segments") or []:
            source_id = str(segment.get("source_id") or "")
            start, end = (float(value) for value in segment.get("source_range_sec") or [0, 0])
            row: Dict[str, Any] = {
                "source_id": source_id,
                "source_range_sec": [round(start, 6), round(end, 6)],
            }
            canonical = _canonical_ref(source_id, start, end, materials)
            if canonical:
                row["canonical_ref"] = canonical
            used_ranges.append(row)

        revision_dir = current_revision_path(state, work_dir)
        entry = {
            "task_id": task_id,
            "active_revision": revision,
            "commit_id": commit_key,
            "narrated_story_ranges": copy.deepcopy(authoring.get("story_ranges") or []),
            "used_source_ranges": used_ranges,
            "timeline_ref": safe_relative_path(revision_dir / "timeline.yaml", series_dir),
            "mp4_ref": safe_relative_path(work_dir / str(production.get("mp4") or ""), series_dir),
            "mp4_sha256": mp4_sha256,
        }
        remaining = [row for row in delivered if row.get("task_id") != task_id]
        continuity.update({
            "version": int(continuity.get("version") or 0) + 1,
            "commit_id": commit_key,
            "last_delivered_task": task_id,
            "delivered_tasks": remaining + [entry],
            "audience_known": list(audience.values()),
            "unresolved_hooks": list(hooks.values()),
            "protected_spoilers": copy.deepcopy(base.get("protected_spoilers") or []),
            "next_position": next_position,
        })
        series["active_task_id"] = None
        series["draft"] = None
        save_series_state(series_dir, series)
    return commit_key, True, next_reason


# ---------------------------------------------------------------------------
# Orchestration
# ---------------------------------------------------------------------------

def measure_freeze_coverage(
    timeline: Dict[str, Any], duration: float, fps: int
) -> Dict[str, Any]:
    """Verify the tail freeze is explicitly recorded, not silently padded by the renderer."""
    segments = timeline.get("video_segments") or []
    content_end = max(
        (float((row.get("output_range_sec") or [0, 0])[1]) for row in segments), default=0.0,
    )
    tolerance = 1.0 / max(1, int(fps)) + 1e-6
    freeze = list(timeline.get("freeze_segments") or [])
    total = round(sum(float(row.get("duration_sec") or 0) for row in freeze), 6)
    missing = round(max(0.0, duration - content_end), 6)
    contiguous = True
    cursor = content_end
    for row in freeze:
        start, end = (float(value) for value in row.get("output_range_sec") or [0, 0])
        if abs(start - cursor) > tolerance or end <= start:
            contiguous = False
        cursor = end
    if not freeze:
        passed = missing <= tolerance
    else:
        passed = contiguous and abs(total - missing) <= tolerance
    return {
        "video_content_end_sec": round(content_end, 6),
        "duration_sec": round(duration, 6),
        "missing_sec": missing,
        "freeze_total_sec": total,
        "segments": [
            {
                "segment_id": row.get("segment_id"),
                "source_id": row.get("source_id"),
                "source_frame_sec": row.get("source_frame_sec"),
                "output_range_sec": list(row.get("output_range_sec") or []),
                "duration_sec": row.get("duration_sec"),
                "reason": row.get("reason"),
            }
            for row in freeze
        ],
        "threshold": {"tolerance_sec": round(tolerance, 6)},
        "passed": bool(passed),
    }


def measure_bgm_contract(
    timeline: Dict[str, Any], revision_dir: Path, duration: float
) -> Dict[str, Any]:
    """The configured BGM must be in the plan, identity-checked, and ducked over the whole cut."""
    bgm = timeline.get("bgm") or {}
    recorded = str(bgm.get("path") or "").strip()
    if not recorded:
        return {"configured": False, "passed": True}
    path = Path(recorded)
    if not path.is_absolute():
        path = revision_dir / path
    exists = path.is_file()
    digest = sha256(path) if exists else None
    envelope = [row for row in (bgm.get("gain_envelope") or []) if isinstance(row, dict)]
    cursor = 0.0
    contiguous = True
    for row in envelope:
        bounds = row.get("output_range_sec") or [0, 0]
        start, end = float(bounds[0]), float(bounds[1])
        if abs(start - cursor) > 1e-3 or end <= start:
            contiguous = False
        cursor = max(cursor, end)
    gains = [float(row.get("gain") or 0) for row in envelope]
    covered = round(cursor, 6)
    passed = bool(
        exists and digest == str(bgm.get("sha256") or "") and envelope
        and contiguous and abs(covered - duration) <= 0.05
        and all(gain > 0 for gain in gains)
    )
    return {
        "configured": True,
        "path": str(path),
        "sha256": digest,
        "recorded_sha256": bgm.get("sha256"),
        "gain": bgm.get("gain"),
        "envelope_segments": len(envelope),
        "covered_sec": covered,
        "duration_sec": round(float(duration), 6),
        "min_gain": min(gains) if gains else None,
        "max_gain": max(gains) if gains else None,
        "passed": passed,
    }


def _resolve_artifact(work_dir: Path, value: str) -> Path:
    path = Path(value)
    return path if path.is_absolute() else (work_dir / path)


def episode_span(authoring: Dict[str, Any]) -> str:
    """Range label such as 031-033 taken from the locked story_ranges."""
    episodes = [str(row.get("episode_id") or "").strip() for row in (authoring.get("story_ranges") or [])]
    episodes = [item for item in episodes if item]
    if not episodes:
        return ""
    return episodes[0] if len(episodes) == 1 else f"{episodes[0]}-{episodes[-1]}"


def delivery_export_target(
    work_dir: Path, series_title: str, authoring: Dict[str, Any], revision: int,
    root: Optional[Path] = None,
) -> Tuple[Path, str]:
    """Pick the clean delivery folder and the human-facing file stem.

    Deliveries live outside the revision tree so the publishable files never sit
    next to TTS segments, previews and analysis caches.
    """
    title = series_title.strip() or str(authoring.get("series_id") or work_dir.name).strip()
    span = episode_span(authoring)
    folder = f"recap_{title}_{span}" if span else f"recap_{title}"
    if revision > 1:
        folder += f"_r{revision:04d}"
    stem = f"{title}_{span}_解说" if span else f"{title}_解说"
    base = Path(root) if root else Path(work_dir).parent.parent / "output"
    return base / folder, stem


def export_delivery(export_dir: Path, stem: str, mp4: Path, srt: Path) -> Dict[str, Any]:
    """Copy the verified MP4/SRT into the clean folder; identical files are reused."""
    export_dir.mkdir(parents=True, exist_ok=True)
    rows: List[Dict[str, Any]] = []
    for source, suffix in ((mp4, ".mp4"), (srt, ".srt")):
        dst = export_dir / f"{stem}{suffix}"
        digest = sha256(source)
        if dst.exists():
            if sha256(dst) != digest:
                raise ValueError(
                    f"交付目录已有内容不同的 {dst.name}；请换 --export-dir 或先移走旧文件"
                )
            rows.append({"path": str(dst), "sha256": digest, "reused": True})
            continue
        shutil.copy2(source, dst)
        rows.append({"path": str(dst), "sha256": digest, "reused": False})
    return {"dir": str(export_dir), "files": rows}


def _referenced_frames(materials: Dict[str, Any], series_dir: Path) -> set:
    """Frames that materials.yaml points at; Step 2 needs them to read the picture again."""
    refs = set()
    for shot in materials.get("shots") or []:
        value = str(shot.get("keyframe") or "").strip()
        if value:
            refs.add((Path(series_dir) / value).resolve())
    for row in materials.get("visual_evidence") or []:
        for key in ("frame", "keyframe", "path", "image"):
            value = str(row.get(key) or "").strip()
            if value:
                refs.add((Path(series_dir) / value).resolve())
    return refs


def _prune_frames(root: Path, keep: set) -> int:
    """Delete only unreferenced frame files, then drop directories that went empty."""
    if not root.is_dir():
        return 0
    removed = 0
    for path in sorted(root.rglob("*"), key=lambda item: len(item.parts), reverse=True):
        if path.is_file():
            if path.resolve() in keep:
                continue
            path.unlink()
            removed += 1
        elif path.is_dir():
            try:
                path.rmdir()
            except OSError:
                pass
    return removed


def clean_intermediate(
    work_dir: Path, revision_dir: Path, materials: Optional[Dict[str, Any]] = None,
) -> List[str]:
    """Drop regenerable by-products, but never the frames materials.yaml cites."""
    removed: List[str] = []
    for path in (revision_dir / "preview", work_dir / "cosyvoice.log"):
        if path.is_dir():
            shutil.rmtree(path, ignore_errors=True)
            removed.append(str(path))
        elif path.is_file():
            path.unlink()
            removed.append(str(path))
    frames = work_dir / "frames"
    pruned = _prune_frames(frames, _referenced_frames(materials or {}, work_dir.parent))
    if pruned:
        removed.append(f"{frames} ({pruned} unreferenced)")
    for path in sorted((work_dir / "sources").glob("*/frames")):
        shutil.rmtree(path, ignore_errors=True)
        removed.append(str(path))
    return removed


def orchestrate(
    task_arg: str, export_dir: Optional[str] = None, keep_intermediate: bool = False,
) -> Dict[str, Any]:
    task_path, work_dir, state, _data, revision_dir = step2_cut.resolve_paths(task_arg)
    state = load_task_state(work_dir) or state
    cfg = step2_cut.config_from_snapshot(state)
    timeline, authoring, materials = step4.validate_locked_plan(state, work_dir, revision_dir)
    production = state.get("production") or {}
    if not production:
        raise ValueError("task.yaml 缺少 production，请先运行 Step 4")

    lock_fp = str(((timeline.get("lock") or {}).get("plan_fingerprint") or ""))
    if production.get("plan_fingerprint") != lock_fp:
        raise ValueError("production.plan_fingerprint 与锁定时间轴不一致")
    mp4 = _resolve_artifact(work_dir, str(production.get("mp4") or ""))
    srt = _resolve_artifact(work_dir, str(production.get("srt") or ""))
    if not mp4.is_file() or not srt.is_file() or mp4.stat().st_size == 0 or srt.stat().st_size == 0:
        raise FileNotFoundError("交付 MP4 或 SRT 缺失/为空")
    mp4_sha = sha256(mp4)
    srt_sha = sha256(srt)
    if production.get("mp4_sha256") != mp4_sha or production.get("srt_sha256") != srt_sha:
        raise ValueError("交付文件 SHA 与 production 记录不一致")

    # Step 2: probe, full decode and measured visual/audio quality.
    ffmpeg_bin = str(cfg["env"].get("ffmpeg") or "ffmpeg")
    probe = probe_media(str(cfg["env"].get("ffprobe") or "ffprobe"), mp4)
    decoded = decode_check(ffmpeg_bin, mp4)
    thresholds = qc_thresholds(state)
    measurements = measure_technical_quality(ffmpeg_bin, mp4, thresholds, fps=probe["fps"])
    measurements["stream_alignment"] = measure_stream_alignment(probe, thresholds)
    measurements["freeze"] = measure_freeze_coverage(
        timeline, float(probe["duration_sec"]),
        int((timeline.get("output") or {}).get("fps") or 30),
    )
    measurements["bgm"] = measure_bgm_contract(
        timeline, revision_dir, float(probe["duration_sec"]),
    )

    # Step 3: coverage recompute from the verified dry WAVs.
    coverage = recompute_coverage(
        timeline=timeline, revision_dir=revision_dir, state=state, cfg=cfg,
        actual_duration=probe["duration_sec"],
    )

    # Step 4: SRT contract.
    cues = validate_subtitle_contract(
        timeline=timeline, srt_path=srt, production=production,
    )

    target = float((state.get("settings") or {}).get("target_duration_sec") or 0)
    tolerance = float(
        (state.get("settings") or {}).get("duration_tolerance_ratio")
        or ((state.get("rules_snapshot") or {}).get("duration") or {}).get("tolerance_ratio")
        or 0.10
    )
    output_cfg = timeline.get("output") or {}
    audio_placement_ok = True
    for window in ((timeline.get("source_audio") or {}).get("windows") or []):
        if float(window.get("gain") or 0.0) <= 0:
            audio_placement_ok = False
        if float(window["output_range_sec"][1]) > probe["duration_sec"] + 0.001:
            audio_placement_ok = False
    for narration in timeline.get("narration_segments") or []:
        if float(narration.get("gain") or 0.0) <= 0:
            audio_placement_ok = False
        if float(narration["output_range_sec"][0]) >= probe["duration_sec"] + 0.001:
            audio_placement_ok = False

    checks = {
        "files_complete": "passed",
        "full_decode": "passed" if decoded else "failed",
        "audio_video_streams": "passed" if measurements["stream_alignment"]["passed"] else "failed",
        "output_spec": "passed" if (
            probe["width"] == int(output_cfg.get("width") or 0)
            and probe["height"] == int(output_cfg.get("height") or 0)
            and abs(probe["fps"] - int(output_cfg.get("fps") or 0)) < 0.01
        ) else "failed",
        "target_duration": "passed" if (
            target > 0 and abs(probe["duration_sec"] - target) <= target * tolerance
        ) else "failed",
        "narration_coverage": "passed" if coverage["passed"] else "failed",
        "audio_placement": "passed" if audio_placement_ok else "failed",
        "freeze_recorded": "passed" if measurements["freeze"]["passed"] else "failed",
        "bgm_contract": "passed" if measurements["bgm"]["passed"] else "failed",
        "subtitle_contract": "passed",
        "black_frames": "passed" if measurements["black_frames"]["passed"] else "failed",
        "flash_frames": "passed" if measurements["flash_frames"]["passed"] else "failed",
        "abnormal_silence": "passed" if measurements["abnormal_silence"]["passed"] else "failed",
        "loudness": "passed" if measurements["loudness"]["passed"] else "failed",
    }
    if any(value != "passed" for value in checks.values()):
        failed = [key for key, value in checks.items() if value != "passed"]
        raise ValueError("Step 5 技术检查未通过：" + ", ".join(failed))

    revision = int(production.get("revision") or 1)
    series_title = str((read_yaml(work_dir.parent / "series.yaml") or {}).get("title") or "")
    export_root = str((cfg.get("paths") or {}).get("delivery_root") or "").strip()
    if not export_root:
        # 交付目录是本机偏好，不进任务快照；快照没有时回落到 configs/local.yaml。
        export_root = str((load_config().get("paths") or {}).get("delivery_root") or "").strip()
    default_dir, stem = delivery_export_target(
        work_dir, series_title, authoring, revision,
        root=Path(export_root).expanduser().resolve() if export_root else None,
    )
    export = export_delivery(
        Path(export_dir).expanduser().resolve() if export_dir else default_dir, stem, mp4, srt,
    )
    commit_key = ""
    series_updated = False
    next_position_reason = ""
    with task_lock(work_dir):
        state = load_task_state(work_dir) or state
        if state.get("status") != "completed":
            set_stage(state, "step5", "running")
            state["status"] = "finalizing"
            save_task_state(state)

        # Step 5: save file SHAs and enter finalizing, then commit continuity.
        commit_key, series_updated, next_position_reason = commit_series(
            state=state, work_dir=work_dir, timeline=timeline, authoring=authoring,
            materials=materials, production=production, mp4_sha256=mp4_sha,
        )

        state["qc"] = {
            "status": "passed",
            "checked_at": now_iso(),
            "checks": checks,
            "actual_video_duration_sec": probe["duration_sec"],
            "narration_speaking_duration_sec": round(coverage["speaking_duration_sec"], 6),
            "narration_coverage": round(coverage["coverage"], 6),
            "measurements": measurements,
        }
        state["finalization"] = {
            "commit_key": commit_key,
            "files_verified": True,
            # Contract finalization.series_updated means continuity is confirmed in
            # series.yaml, not whether this particular call performed the write.
            "series_updated": True,
            "next_position_reason": next_position_reason,
        }
        state["delivery"] = {
            "revision": revision,
            "plan_fingerprint": lock_fp,
            "mp4": production["mp4"],
            "mp4_sha256": mp4_sha,
            "srt": production["srt"],
            "srt_sha256": srt_sha,
            "duration_sec": probe["duration_sec"],
            "narration_coverage": round(coverage["coverage"], 6),
            "status": "completed",
            "export": export,
        }
        state["last_valid_delivery_revision"] = revision
        for rev in state.get("revisions") or []:
            if rev.get("revision") == revision:
                rev["status"] = "delivered"
        stages = state.setdefault("stages", {})
        for step in STAGE_IDS:
            stage = stages.setdefault(step, {})
            stage["status"] = "completed"
            stage["finished_at"] = stage.get("finished_at") or now_iso()
        state["status"] = "completed"
        state["current_step"] = "step5"
        state["resume"] = {"step": None, "phase": None, "unit_id": None}
        state["last_error"] = None
        save_task_state(state)
        if not keep_intermediate:
            try:
                state["cleanup"] = {"removed": clean_intermediate(work_dir, revision_dir, materials),
                                    "cleaned_at": now_iso()}
            except Exception as exc:  # 清理失败不影响已提交的交付
                state["cleanup"] = {"removed": [], "error": str(exc), "cleaned_at": now_iso()}
            save_task_state(state)

    return {
        "status": "completed",
        "step": "step5_finalize",
        "task": str(task_path),
        "plan_fingerprint": lock_fp,
        "commit_key": commit_key,
        "series_updated": True,
        "series_updated_now": series_updated,
        "next_position_reason": next_position_reason,
        "duration_sec": probe["duration_sec"],
        "narration_speaking_duration_sec": round(coverage["speaking_duration_sec"], 6),
        "narration_coverage": round(coverage["coverage"], 6),
        "checks": checks,
        "measurements": measurements,
        "srt_cues": len(cues),
        "export": export,
    }


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--task", required=True, help="task.yaml or autocut_task.json (batch-1 dual write)")
    parser.add_argument("--config", default=None, help="Recorded only; execution uses task snapshot")
    parser.add_argument("--export-dir", default=None, help="Override the clean delivery folder")
    parser.add_argument("--keep-intermediate", action="store_true",
                        help="Keep preview/frames by-products after a successful delivery")
    args = parser.parse_args(argv)
    try:
        result = orchestrate(
            args.task, export_dir=args.export_dir, keep_intermediate=args.keep_intermediate,
        )
    except Exception as exc:
        try:
            task_path = Path(args.task).expanduser().resolve()
            work_dir = task_path.parent if task_path.name != "task.yaml" else task_path.parent
            state = load_task_state(work_dir)
            if state:
                with task_lock(work_dir):
                    state = load_task_state(work_dir) or state
                    set_stage(state, "step5", "failed")
                    record_error(state, "finalization_failed", str(exc), status="failed")
        except Exception:
            pass
        print_json_result({
            "status": "failed", "step": "step5_finalize", "error": str(exc), "task": args.task,
        })
        return 1
    print_json_result(result)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
