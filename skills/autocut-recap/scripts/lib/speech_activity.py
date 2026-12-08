"""Speech activity detection on finished narration WAVs (design-v2/06 §1).

FFmpeg `silencedetect` reports quiet intervals. Speech is the complement of those
intervals, filtered by a minimum speech length and re-joined across short breaths.
The detector is versioned; its fingerprint plus the WAV bytes form the measurement
cache key, so changing detector parameters never re-synthesizes narration.
"""
from __future__ import annotations

import math
import re
import subprocess
import wave
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple

from lib.fp import fingerprint_parts
from lib.runtime import atomic_write_json, read_json, sha256

ALGORITHM_ID = "ffmpeg.silencedetect.complement"
IMPLEMENTATION_VERSION = "v1"
PREPROCESS_ID = "wav-as-is"
DEFAULT_PARAMS: Dict[str, float] = {
    "noise_db": -18.0,
    "min_speech_sec": 0.12,
    "merge_gap_sec": 0.22,
}
_SILENCE_START_RE = re.compile(r"silence_start:\s*(?:(\d+):)?(\d+(?:\.\d+)?)")
_SILENCE_END_RE = re.compile(r"silence_end:\s*(?:(\d+):)?(\d+(?:\.\d+)?)")


def normalize_params(params: Optional[Dict[str, Any]] = None) -> Dict[str, float]:
    merged = dict(DEFAULT_PARAMS)
    for key in merged:
        if params and params.get(key) is not None:
            merged[key] = float(params[key])
    if not all(math.isfinite(value) for value in merged.values()):
        raise ValueError(f"SAD 参数必须为有限数：{merged}")
    if merged["noise_db"] > 0 or merged["min_speech_sec"] < 0 or merged["merge_gap_sec"] < 0:
        raise ValueError(f"SAD 参数超出合法范围：{merged}")
    return merged


def detector_fingerprint(
    params: Optional[Dict[str, Any]] = None,
    *,
    ffmpeg_version: str = "",
) -> str:
    """Fingerprint algorithm + implementation + preprocessing + thresholds + merge rule."""
    p = normalize_params(params)
    return fingerprint_parts(
        ALGORITHM_ID,
        IMPLEMENTATION_VERSION,
        PREPROCESS_ID,
        f"{p['noise_db']:g}dB",
        f"{p['min_speech_sec']:.6f}s",
        f"{p['merge_gap_sec']:.6f}s",
        str(ffmpeg_version or "").strip().splitlines()[0] if ffmpeg_version else "",
    )


def ffmpeg_version(ffmpeg: str = "ffmpeg") -> str:
    try:
        out = subprocess.run(
            [ffmpeg, "-version"], capture_output=True, text=True,
            encoding="utf-8", errors="replace", timeout=10, check=False,
        )
        return (out.stdout or out.stderr or "").splitlines()[0] if (out.stdout or out.stderr) else ""
    except (OSError, subprocess.TimeoutExpired):
        return ""


def wav_duration(wav_path: Path, ffprobe: Optional[str] = None) -> float:
    """Probe the exact WAV duration; ffprobe is only a fallback for exotic PCM layouts."""
    path = Path(wav_path)
    try:
        with wave.open(str(path), "rb") as handle:
            rate = handle.getframerate()
            if rate > 0:
                return handle.getnframes() / float(rate)
    except (OSError, EOFError, wave.Error):
        pass
    if not ffprobe:
        raise ValueError(f"无法读取 WAV 时长：{path}")
    out = subprocess.check_output(
        [ffprobe, "-v", "error", "-show_entries", "format=duration", "-of", "csv=p=0", str(path)],
        text=True, encoding="utf-8", errors="replace", timeout=30,
    ).strip()
    duration = float(out)
    if not math.isfinite(duration) or duration <= 0:
        raise ValueError(f"WAV 时长无效：{duration}")
    return duration


def silencedetect_command(wav_path: Path, params: Optional[Dict[str, Any]] = None,
                          ffmpeg: str = "ffmpeg") -> List[str]:
    p = normalize_params(params)
    return [
        ffmpeg, "-nostdin", "-hide_banner", "-v", "info", "-i", str(Path(wav_path)),
        "-af", f"silencedetect=noise={p['noise_db']:g}dB:d={p['min_speech_sec']:g}",
        "-f", "null", "-",
    ]


def parse_silencedetect(stderr: str, duration: float) -> List[List[float]]:
    """Parse silence_start/silence_end pairs and clamp them into [0, duration]."""
    starts = [
        (int(match.group(1) or 0) * 60 + float(match.group(2)))
        for match in _SILENCE_START_RE.finditer(stderr)
    ]
    ends = [
        (int(match.group(1) or 0) * 60 + float(match.group(2)))
        for match in _SILENCE_END_RE.finditer(stderr)
    ]
    ranges: List[List[float]] = []
    for start, end in zip(starts, ends):
        start = min(max(start, 0.0), duration)
        end = min(max(end, start), duration)
        if end > start:
            ranges.append([round(start, 6), round(end, 6)])
    return ranges


def _merge_ranges(ranges: Sequence[Sequence[float]], gap_sec: float = 0.0) -> List[List[float]]:
    merged: List[List[float]] = []
    for start, end in sorted((float(a), float(b)) for a, b in ranges):
        if end <= start:
            continue
        if merged and start <= merged[-1][1] + gap_sec:
            merged[-1][1] = max(merged[-1][1], end)
        else:
            merged.append([start, end])
    return [[round(a, 6), round(b, 6)] for a, b in merged]


def invert_silences(
    silence_ranges: Sequence[Sequence[float]],
    duration: float,
    *,
    min_speech_sec: float = DEFAULT_PARAMS["min_speech_sec"],
    merge_gap_sec: float = DEFAULT_PARAMS["merge_gap_sec"],
) -> List[List[float]]:
    """Complement of (merged) silence, filtered for real speech and short breaths."""
    if not math.isfinite(duration) or duration <= 0:
        raise ValueError(f"无效时长：{duration}")
    silence = _merge_ranges(silence_ranges)
    speech: List[List[float]] = []
    cursor = 0.0
    for start, end in silence:
        if start - cursor >= min_speech_sec:
            speech.append([cursor, start])
        cursor = max(cursor, end)
    if duration - cursor >= min_speech_sec:
        speech.append([cursor, duration])
    return _merge_ranges(speech, gap_sec=merge_gap_sec)


def detect_speech_ranges(
    wav_path: Path,
    *,
    cache_dir: Path,
    params: Optional[Dict[str, Any]] = None,
    ffmpeg: str = "ffmpeg",
    ffprobe: Optional[str] = None,
    use_cache: bool = True,
) -> Dict[str, Any]:
    """Measure speech ranges for one WAV; cache key = WAV sha256 + detector fingerprint."""
    path = Path(wav_path).resolve()
    if not path.is_file():
        raise FileNotFoundError(f"待检测 WAV 不存在：{path}")
    p = normalize_params(params)
    wav_sha = sha256(path)
    fp = detector_fingerprint(p, ffmpeg_version=ffmpeg_version(ffmpeg))
    cache_dir = Path(cache_dir)
    cache_path = cache_dir / f"{wav_sha}_{fp}.json"
    if use_cache and cache_path.is_file():
        cached = read_json(cache_path)
        if (cached and cached.get("wav_sha256") == wav_sha
                and cached.get("detector_fingerprint") == fp
                and isinstance(cached.get("speech_ranges_sec"), list)):
            return {**cached, "cached": True}
    duration = wav_duration(path, ffprobe=ffprobe)
    proc = subprocess.run(
        silencedetect_command(path, p, ffmpeg),
        capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=120,
        check=False,
    )
    stderr = proc.stderr or ""
    if proc.returncode != 0:
        raise RuntimeError(f"silencedetect 失败（{proc.returncode}）：{stderr[-600:]}")
    silences = parse_silencedetect(stderr, duration)
    speech = invert_silences(
        silences, duration,
        min_speech_sec=p["min_speech_sec"], merge_gap_sec=p["merge_gap_sec"],
    )
    result = {
        "schema": "autocut_recap_speech_measurement_v1",
        "wav": str(path),
        "wav_sha256": wav_sha,
        "duration_sec": round(duration, 6),
        "detector": ALGORITHM_ID,
        "detector_version": IMPLEMENTATION_VERSION,
        "detector_fingerprint": fp,
        "params": p,
        "silence_ranges_sec": silences,
        "speech_ranges_sec": speech,
        "speaking_duration_sec": round(sum(end - start for start, end in speech), 6),
    }
    atomic_write_json(cache_path, result)
    return {**result, "cached": False}
