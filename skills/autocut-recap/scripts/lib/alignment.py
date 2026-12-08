"""final_cues alignment with engine timestamps → local forced alignment → SAD fallback.

design-v2/06 §3: never distribute text evenly over audio duration. A failed unit is marked
`alignment_failed`, keeps its TTS cache, and degrades to one cue built from measured speech.
"""
from __future__ import annotations

import json
import re
import subprocess
import sys
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple

from lib.fp import canonical_json_sha256
from lib.runtime import atomic_write_json, read_json, sha256

_KEEP_RE = re.compile(r"[\u4e00-\u9fff0-9A-Za-z]")
_PUNCT_RE = re.compile(r"[，。！？；：、,.!?;:…\n]")
DEFAULT_MAX_CUE_CHARS = 18
DEFAULT_MODEL_SIZE = "base"

_WHISPER_CODE = r'''
import gc, json, sys, torch
from pathlib import Path
payload = json.loads(Path(sys.argv[1]).read_text(encoding="utf-8"))
from faster_whisper import WhisperModel
device = str(payload.get("device") or "auto")
compute_type = str(payload.get("compute_type") or "auto")
if device == "auto":
    device = "cuda" if torch.cuda.is_available() else "cpu"
if compute_type == "auto":
    compute_type = "float16" if device == "cuda" else "int8"
model = WhisperModel(payload["model_size"], device=device, compute_type=compute_type)
try:
    segments, info = model.transcribe(
        payload["audio"], language="zh", word_timestamps=True, vad_filter=False,
        beam_size=5,
    )
    words = []
    for segment in segments:
        for word in (segment.words or []):
            words.append({
                "start": round(float(word.start), 4),
                "end": round(float(word.end), 4),
                "word": str(word.word),
            })
    Path(payload["output"]).write_text(
        json.dumps({"language": info.language, "words": words}, ensure_ascii=False), encoding="utf-8"
    )
finally:
    del model
    gc.collect()
    if device == "cuda":
        torch.cuda.empty_cache()
'''


def map_audio_time(audio_time: float, output_start: float, audio_start: float,
                   playback_rate: float) -> float:
    """design-v2/06 §1: output = o0 + (audio - a0) / rate."""
    return output_start + (float(audio_time) - float(audio_start)) / float(playback_rate)


def detect_engine_timestamps(tts_meta: Dict[str, Any], work_dir: Path) -> Optional[List[Dict[str, Any]]]:
    """Backend A: use word/segment timestamps only when they belong to the final WAV."""
    for key in ("word_timestamps", "words", "timestamps", "subtitle_cues"):
        value = tts_meta.get(key)
        if isinstance(value, list) and value:
            return value
    sidecar = Path(work_dir) / "narration_timestamps.json"
    doc = read_json(sidecar)
    if isinstance(doc, dict) and isinstance(doc.get("words"), list) and doc["words"]:
        return doc["words"]
    return None


def normalized_chars(text: str) -> Tuple[str, List[int]]:
    kept: List[str] = []
    positions: List[int] = []
    for index, char in enumerate(text or ""):
        if _KEEP_RE.match(char):
            kept.append(char.lower())
            positions.append(index)
    return "".join(kept), positions


def _punctuation_between(text: str, left: int, right: int) -> bool:
    return bool(_PUNCT_RE.search(text[max(0, left):max(0, right)]))


def align_words_to_text(words: Sequence[Dict[str, Any]], text: str,
                        *, max_chars: int = DEFAULT_MAX_CUE_CHARS) -> List[Dict[str, Any]]:
    """Forced-align ASR tokens to the locked text, then merge by punctuation/display length.

    Chinese ASR often substitutes a few characters (e.g. 直→只, 级→即). A monotone
    character-level sequence alignment keeps those noisy tokens in order, so their real
    timestamps still anchor the locked text. No text is distributed evenly over time.
    """
    norm, positions = normalized_chars(text)
    if not norm:
        raise ValueError("锁定文案没有可对齐字符")
    chars: List[Tuple[str, float, float]] = []
    for word in words:
        token, _ = normalized_chars(str(word.get("word") or ""))
        if not token:
            continue
        try:
            start, end = float(word["start"]), float(word["end"])
        except (KeyError, TypeError, ValueError):
            continue
        if not (start < end):
            continue
        for index, char in enumerate(token):
            left = start + (end - start) * index / len(token)
            right = start + (end - start) * (index + 1) / len(token)
            chars.append((char, left, right))
    if len(chars) < 2:
        raise ValueError("词级时间戳不足以对齐")
    n, m = len(chars), len(norm)
    match_score, substitution_score, gap_score = 2.0, -0.5, -1.0
    dp = [[0.0] * (m + 1) for _ in range(n + 1)]
    for i in range(1, n + 1):
        dp[i][0] = i * gap_score
    for j in range(1, m + 1):
        dp[0][j] = j * gap_score
    for i in range(1, n + 1):
        for j in range(1, m + 1):
            diagonal = dp[i - 1][j - 1] + (
                match_score if chars[i - 1][0] == norm[j - 1] else substitution_score
            )
            dp[i][j] = max(
                diagonal,
                dp[i - 1][j] + gap_score,
                dp[i][j - 1] + gap_score,
            )
    pairs: List[Tuple[int, int]] = []
    i, j = n, m
    while i > 0 and j > 0:
        diagonal = dp[i - 1][j - 1] + (
            match_score if chars[i - 1][0] == norm[j - 1] else substitution_score
        )
        if abs(dp[i][j] - diagonal) < 1e-9:
            pairs.append((i - 1, j - 1))
            i -= 1
            j -= 1
        elif abs(dp[i][j] - (dp[i - 1][j] + gap_score)) < 1e-9:
            i -= 1
        else:
            j -= 1
    pairs.reverse()
    matched: List[Dict[str, Any]] = []
    for char_index, norm_index in pairs:
        _, start, end = chars[char_index]
        if end <= start:
            continue
        matched.append({
            "start": start, "end": end,
            "norm_start": norm_index, "norm_end": norm_index + 1,
            "orig_start": positions[norm_index],
            "orig_end": positions[norm_index],
        })
    covered = sum(item["norm_end"] - item["norm_start"] for item in matched)
    if len(matched) < 2 or covered < max(2, int(len(norm) * 0.6)):
        raise ValueError(f"词级时间戳与锁定文本匹配不足（covered={covered}/{len(norm)}）")
    cues: List[Dict[str, Any]] = []
    chunk: List[Dict[str, Any]] = []
    for word in matched:
        if chunk and (
            word["norm_start"] - chunk[-1]["norm_end"] >= max_chars
            or _punctuation_between(text, chunk[-1]["orig_end"], word["orig_start"])
            or word["norm_end"] - chunk[0]["norm_start"] >= max_chars
        ):
            cues.append(_cue_from_words(chunk, text))
            chunk = []
        chunk.append(word)
    if chunk:
        cues.append(_cue_from_words(chunk, text))
    return [cue for cue in cues if cue["text"]]


def _cue_from_words(chunk: Sequence[Dict[str, Any]], text: str) -> Dict[str, Any]:
    left = chunk[0]["orig_start"]
    right = min(chunk[-1]["orig_end"] + 1, len(text))
    piece = text[left:right].strip()
    return {
        "start": round(float(chunk[0]["start"]), 4),
        "end": round(float(chunk[-1]["end"]), 4),
        "text": piece or "".join(str(w.get("word") or "") for w in chunk).strip(),
    }


def whisper_word_timestamps(
    wav_path: Path,
    *,
    asr_python: str,
    model_size: str = DEFAULT_MODEL_SIZE,
    cache_dir: Path,
    timeout: float = 600,
    device: str = "auto",
    compute_type: str = "auto",
) -> Dict[str, Any]:
    """Backend B: faster_whisper forced recognition with word-level timestamps."""
    path = Path(wav_path).resolve()
    key = canonical_json_sha256({
        "wav": sha256(path), "model": model_size, "backend": "faster_whisper_v1",
        "device": device, "compute_type": compute_type,
    })
    cache_dir = Path(cache_dir)
    cache_dir.mkdir(parents=True, exist_ok=True)
    cache_path = cache_dir / f"{key}.json"
    cached = read_json(cache_path)
    if cached and isinstance(cached.get("words"), list):
        return {**cached, "cached": True}
    if not asr_python or not Path(asr_python).is_file():
        raise RuntimeError(f"faster_whisper Python 不存在：{asr_python!r}")
    payload_path = cache_dir / f"{key}.payload.json"
    output_path = cache_dir / f"{key}.words.json"
    atomic_write_json(payload_path, {
        "audio": str(path), "model_size": model_size, "output": str(output_path),
        "device": device, "compute_type": compute_type,
    })
    proc = subprocess.run(
        [asr_python, "-c", _WHISPER_CODE, str(payload_path)],
        capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=timeout,
        check=False,
    )
    if proc.returncode != 0:
        raise RuntimeError(f"faster_whisper 对齐失败：{(proc.stderr or '')[-1200:]}")
    doc = read_json(output_path)
    if not doc or not doc.get("words"):
        raise RuntimeError("faster_whisper 未返回词级时间戳")
    payload = {**doc, "backend": "faster_whisper_v1", "model_size": model_size}
    atomic_write_json(cache_path, payload)
    return {**payload, "cached": False}


def align_unit(
    *,
    unit_id: str,
    text: str,
    wav_path: Path,
    output_range: Sequence[float],
    audio_speech_ranges: Sequence[Sequence[float]],
    cache_dir: Path,
    asr_python: str,
    tts_meta: Optional[Dict[str, Any]] = None,
    engine_words: Optional[Sequence[Dict[str, Any]]] = None,
    audio_start: float = 0.0,
    playback_rate: float = 1.0,
    model_size: str = DEFAULT_MODEL_SIZE,
    device: str = "auto",
    compute_type: str = "auto",
) -> Dict[str, Any]:
    """Return aligned cues in output coordinates, or a measured-SAD degraded single cue."""
    out_start, out_end = float(output_range[0]), float(output_range[1])
    a0, rate = float(audio_start), float(playback_rate)
    if rate <= 0 or out_end <= out_start:
        raise ValueError(f"无效落位/速率：{output_range} rate={rate}")
    words = list(engine_words or [])
    backend = "engine_timestamps"
    reason = None
    if not words and tts_meta:
        words = list(detect_engine_timestamps(tts_meta, Path(wav_path).parent) or [])
    if not words:
        try:
            words = list(whisper_word_timestamps(
                wav_path, asr_python=asr_python, model_size=model_size, cache_dir=cache_dir,
                device=device, compute_type=compute_type,
            ).get("words") or [])
            backend = "faster_whisper"
        except Exception as exc:  # degraded path keeps the TTS cache intact
            reason = f"faster_whisper_unavailable: {str(exc)[:300]}"
            words = []
    cues: List[Dict[str, Any]] = []
    if words:
        try:
            for cue in align_words_to_text(words, text):
                start = map_audio_time(cue["start"], out_start, a0, rate)
                end = map_audio_time(cue["end"], out_start, a0, rate)
                if start >= out_end or end <= out_start:
                    continue
                cues.append({
                    "start": round(max(start, out_start), 4),
                    "end": round(min(end, out_end), 4),
                    "text": cue["text"],
                })
        except Exception as exc:
            reason = f"word_text_mismatch: {str(exc)[:300]}"
            cues = []
    if not cues:
        speech = sorted((float(a), float(b)) for a, b in audio_speech_ranges if b > a)
        if not speech:
            return {
                "unit_id": unit_id, "status": "alignment_failed", "backend": backend,
                "reason": reason or "no_speech_measurement", "cues": [],
                "fingerprint": canonical_json_sha256({"unit_id": unit_id, "status": "alignment_failed"}),
            }
        start = map_audio_time(speech[0][0], out_start, a0, rate)
        end = map_audio_time(speech[-1][1], out_start, a0, rate)
        cues = [{
            "start": round(max(start, out_start), 4),
            "end": round(min(end, out_end), 4),
            "text": text.strip(),
        }]
        return {
            "unit_id": unit_id, "status": "alignment_failed", "backend": "sad_degraded",
            "reason": reason or "no_reliable_word_timestamps", "cues": cues,
            "fingerprint": canonical_json_sha256({
                "unit_id": unit_id, "status": "alignment_failed", "cues": cues,
            }),
        }
    return {
        "unit_id": unit_id, "status": "aligned", "backend": backend, "reason": reason, "cues": cues,
        "fingerprint": canonical_json_sha256({"unit_id": unit_id, "status": "aligned", "cues": cues}),
    }


def build_final_cues(
    *,
    units: Sequence[Dict[str, Any]],
    dialogues: Optional[Sequence[Dict[str, Any]]] = None,
    cache_dir: Path,
    asr_python: str,
    device: str = "auto",
    compute_type: str = "auto",
) -> Dict[str, Any]:
    """Generate one canonical final_cues list shared by burn-in and SRT export."""
    cues: List[Dict[str, Any]] = []
    alignment: Dict[str, Dict[str, Any]] = {}
    for dialogue in dialogues or []:
        start, end = float(dialogue["output_range_sec"][0]), float(dialogue["output_range_sec"][1])
        cues.append({
            "kind": "original_dialogue", "dialogue_id": dialogue["dialogue_id"],
            "output_range_sec": [round(start, 4), round(end, 4)],
            "text": str(dialogue.get("text") or ""),
        })
    for unit in units:
        result = align_unit(
            unit_id=unit["unit_id"], text=unit["narration"], wav_path=Path(unit["wav"]),
            output_range=unit["output_range_sec"],
            audio_speech_ranges=unit.get("audio_speech_ranges_sec") or [],
            cache_dir=cache_dir, asr_python=asr_python,
            device=device, compute_type=compute_type,
            tts_meta=unit.get("tts_meta"), engine_words=unit.get("engine_words"),
            audio_start=float(unit.get("audio_start_sec") or 0.0),
            playback_rate=float(unit.get("playback_rate") or 1.0),
        )
        alignment[unit["unit_id"]] = result
        for cue in result["cues"]:
            cues.append({
                "kind": "narration", "unit_id": unit["unit_id"],
                "output_range_sec": [cue["start"], cue["end"]], "text": cue["text"],
            })
    cues.sort(key=lambda cue: (cue["output_range_sec"][0], cue["output_range_sec"][1]))
    for index, cue in enumerate(cues, 1):
        cue["cue_id"] = f"SUB{index:03d}"
    payload = {"cues": cues, "alignment": alignment}
    return {**payload, "fingerprint": canonical_json_sha256(payload)}
