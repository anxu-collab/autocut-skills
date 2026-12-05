"""Stem-aware audio mixer: intact BGM, controlled original dialogue and narration."""
from __future__ import annotations

import json
import math
import re
import subprocess
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple

from lib.runtime import read_json


def resolve_source_stems(video_path: Path, files_meta: Optional[Dict[str, Any]] = None, batch_work: str = "") -> Dict[str, Optional[str]]:
    """Locate 1.3x/playback-synced shotcut_vocals.wav and shotcut_background.wav for a story_NNN.mp4."""
    voc = None
    bgm = None
    candidates_dirs: List[Path] = []
    if files_meta:
        for k in ("vocals_wav", "background_wav"):
            p = files_meta.get(k)
            if p:
                candidates_dirs.append(Path(p).parent)
        odir = files_meta.get("output_dir")
        if odir:
            candidates_dirs.append(Path(odir) / "audio")
    if batch_work:
        tail = Path(video_path).stem.split("_")[-1]
        if tail.isdigit():
            num = int(tail)
            bw = Path(batch_work)
            candidates_dirs.extend([
                bw / "main_new" / f"output_{num:03d}" / "audio",
                bw / f"output_{num:03d}" / "audio",
            ])
    for adir in candidates_dirs:
        if not adir.is_dir():
            continue
        sv = adir / "shotcut_vocals.wav"
        sb = adir / "shotcut_background.wav"
        if sv.is_file() and sb.is_file():
            voc = str(sv.resolve())
            bgm = str(sb.resolve())
            break
    return {"vocals": voc, "background": bgm}


def _merge_spans(spans: Sequence[Tuple[float, float]], gap_sec: float = 0.05) -> List[Tuple[float, float]]:
    ordered = sorted((float(a), float(b)) for a, b in spans if float(b) > float(a))
    if not ordered:
        return []
    merged = [ordered[0]]
    for a, b in ordered[1:]:
        pa, pb = merged[-1]
        if a <= pb + gap_sec:
            merged[-1] = (pa, max(pb, b))
        else:
            merged.append((a, b))
    return merged


def build_vocal_duck_expr(
    narration_spans: Sequence[Tuple[float, float]],
    *,
    duck_gain: float = 0.14,
    open_gain: float = 1.0,
    fade_sec: float = 0.20,
) -> str:
    """Build a smooth FFmpeg volume expression (eval=frame):
    - When narration is speaking: original vocals drop smoothly to `duck_gain` (kept audible, not muted).
    - When narration pauses: original vocals rise smoothly back to `open_gain` (1.0).
    """
    merged = _merge_spans(narration_spans, gap_sec=max(0.05, fade_sec * 0.5))
    if not merged:
        return f"{open_gain:.4f}"

    delta = open_gain - duck_gain
    f = max(0.02, float(fade_sec))
    terms = []
    for s, e in merged:
        # Smooth trapezoid in [s - f, e + f] reaching 1.0 during [s, e]
        s0 = max(0.0, s - f)
        e1 = e + f
        ramp_in = f"min(max((t-{s0:.4f})/{f:.4f},0),1)"
        ramp_out = f"min(max(({e1:.4f}-t)/{f:.4f},0),1)"
        terms.append(f"min({ramp_in},{ramp_out})")
    activity = f"min({'+'.join(terms)},1)" if len(terms) > 1 else terms[0]
    return f"{open_gain:.4f}-{delta:.4f}*({activity})"


def build_protected_vocal_expr(plan: Dict[str, Any]) -> str:
    """In manju mode, admit source speech only in authored dialogue windows."""
    checked = (plan.get("qc") or {}).get("required_evidence") or {}
    spans = [
        (float(span["start"]), float(span["end"]))
        for node in checked.get("nodes") or [] if node.get("track") == "audio"
        for span in node.get("occurrences") or []
    ]
    if not spans or any(not math.isfinite(a) or not math.isfinite(b) or not 0 <= a < b for a, b in spans):
        raise ValueError("漫剧混音缺少有效的必保原声窗口")
    terms = [f"gte(t,{a:.6f})*lt(t,{b:.6f})" for a, b in _merge_spans(spans, gap_sec=0.0)]
    return f"if(gt({'+'.join(terms)},0),1,0)"


def slice_stem_for_clips(
    *,
    ffmpeg: str,
    stem_by_source_id: Dict[str, str],
    clips: Sequence[Dict[str, Any]],
    output_wav: Path,
    fade_sec: float = 0.03,
) -> Path:
    """Slice and concatenate a per-source WAV stem to match clip_plan_validated.json frame-for-frame."""
    unique_paths: List[str] = []
    path_to_idx: Dict[str, int] = {}
    for clip in clips:
        sid = clip["source_id"]
        spath = stem_by_source_id.get(sid)
        if not spath or not Path(spath).is_file():
            raise FileNotFoundError(f"缺少片源 {sid} 的分轨音频：{spath}")
        if spath not in path_to_idx:
            path_to_idx[spath] = len(unique_paths)
            unique_paths.append(spath)

    cmd = [ffmpeg, "-nostdin", "-y", "-v", "error"]
    for spath in unique_paths:
        cmd += ["-i", spath]

    parts = []
    labels = []
    for idx, clip in enumerate(clips):
        in_idx = path_to_idx[stem_by_source_id[clip["source_id"]]]
        s0 = float(clip["source_start"])
        s1 = float(clip["source_end"])
        dur = max(0.01, s1 - s0)
        f = min(fade_sec, dur * 0.25)
        lbl = f"a{idx}"
        parts.append(
            f"[{in_idx}:a]atrim=start={s0:.6f}:end={s1:.6f},asetpts=PTS-STARTPTS,"
            f"aresample=48000,aformat=channel_layouts=stereo,"
            f"afade=t=in:st=0:d={f:.4f},afade=t=out:st={max(0.0, dur - f):.4f}:d={f:.4f}[{lbl}]"
        )
        labels.append(f"[{lbl}]")

    if len(labels) == 1:
        filter_str = parts[0] + f";{labels[0]}anull[out]"
    else:
        filter_str = ";".join(parts) + f";{''.join(labels)}concat=n={len(labels)}:v=0:a=1[out]"

    output_wav.parent.mkdir(parents=True, exist_ok=True)
    cmd += ["-filter_complex", filter_str, "-map", "[out]", "-ar", "48000", "-ac", "2", "-c:a", "pcm_s16le", str(output_wav)]
    subprocess.run(cmd, check=True)
    return output_wav


def _extract_narration_spans(work_dir: Path) -> List[Tuple[float, float]]:
    tl = read_json(work_dir / "timeline.json") or {}
    spans = []
    for track in tl.get("tracks") or []:
        if track.get("role") == "narration":
            for seg in track.get("segments") or []:
                s, e = float(seg["timeline_start"]), float(seg["timeline_end"])
                if e > s:
                    spans.append((s, e))
    if spans:
        return spans
    narr = read_json(work_dir / "narration.json") or []
    return [(float(s["start"]), float(s["end"])) for s in narr if float(s["end"]) > float(s["start"])]


def _measure_loudnorm(ffmpeg: str, wav_path: Path, target_lufs: float, true_peak: float) -> Optional[Dict[str, str]]:
    cmd = [
        ffmpeg, "-nostdin", "-hide_banner", "-i", str(wav_path),
        "-af", f"loudnorm=I={target_lufs:.1f}:TP={true_peak:.1f}:LRA=11.0:print_format=json",
        "-f", "null", "-",
    ]
    res = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8", errors="replace")
    matches = re.findall(r"\{[^{}]*\"input_i\"[^{}]*\}", res.stderr, flags=re.S)
    if not matches:
        return None
    try:
        return json.loads(matches[-1])
    except Exception:
        return None


def remix_with_intact_bgm_and_ducked_vocals(
    *,
    work_dir: Path,
    input_video: Path,
    output_video: Path,
    task_data: Dict[str, Any],
    cfg: Dict[str, Any],
    bgm_path: Optional[Path] = None,
) -> Dict[str, Any]:
    """Produce final recap video with:
    1) Intact original BGM (edited_bgm.wav) + optional external music.
    2) In manju, original vocals only in protected dialogue windows when stems exist;
       ordinary mode keeps soft ducking.
    3) Narration (narration.wav) clear on top, loudnorm to -14 LUFS / -1.5 dBTP.
    """
    work = Path(work_dir).resolve()
    ffmpeg = str(task_data.get("ffmpeg") or cfg["env"]["ffmpeg"] or "ffmpeg")
    mix_cfg = (cfg.get("recap") or {}).get("audio_mix") or {}
    bgm_gain = float(mix_cfg.get("source_bgm_gain", 0.85))
    bgm_music_gain = float(mix_cfg.get("bgm_music_gain", 0.22))
    vocal_duck = float(mix_cfg.get("source_vocal_duck_gain", 0.14))
    vocal_open = float(mix_cfg.get("source_vocal_open_gain", 1.0))
    narr_gain = float(mix_cfg.get("narration_gain", 1.55))
    fade_sec = float(mix_cfg.get("duck_fade_sec", 0.20))
    manju = task_data.get("genre") == "manju"
    if manju:
        vocal_duck = 0.0
        fade_sec = min(fade_sec, 0.10)
    target_lufs = float(mix_cfg.get("target_lufs", -14.0))
    true_peak = float(mix_cfg.get("true_peak_db", -1.5))

    ext_bgm = bgm_path
    if ext_bgm is None:
        raw_bgm = str(task_data.get("bgm_path") or mix_cfg.get("bgm_path") or "").strip()
        if raw_bgm and Path(raw_bgm).expanduser().is_file():
            ext_bgm = Path(raw_bgm).expanduser().resolve()
    elif not Path(ext_bgm).is_file():
        raise FileNotFoundError(f"指定的 BGM 文件不存在：{ext_bgm}")
    else:
        ext_bgm = Path(ext_bgm).resolve()

    plan = read_json(work / "clip_plan_validated.json")
    manifest = read_json(work / "multi_source_manifest.json")
    if not plan or not manifest:
        raise FileNotFoundError("缺少 clip_plan_validated.json 或 multi_source_manifest.json")

    stems_map = task_data.get("source_stems") or {}
    voc_by_sid: Dict[str, str] = {}
    bgm_by_sid: Dict[str, str] = {}
    for src in manifest.get("sources") or []:
        sid = src["source_id"]
        spath = str(Path(src["source_path"]).resolve())
        entry = stems_map.get(spath) or resolve_source_stems(Path(spath), batch_work=str(task_data.get("batch_work") or ""))
        if entry.get("vocals") and entry.get("background"):
            voc_by_sid[sid] = entry["vocals"]
            bgm_by_sid[sid] = entry["background"]

    has_all_stems = len(voc_by_sid) == len(manifest.get("sources") or []) and bool(voc_by_sid)
    narration_spans = _extract_narration_spans(work)
    duck_expr = build_vocal_duck_expr(
        narration_spans,
        duck_gain=vocal_duck,
        open_gain=vocal_open,
        fade_sec=fade_sec,
    )
    stem_vocal_expr = build_protected_vocal_expr(plan) if manju and has_all_stems else duck_expr

    total_dur = float(plan.get("total_duration") or 0)
    out_fade_start = max(0.0, total_dur - 0.35)
    narration_wav = work / "narration.wav"
    if not narration_wav.is_file():
        raise FileNotFoundError(f"缺少 narration.wav：{narration_wav}")

    premix_wav = work / "stem_premix.wav"
    ducked_vocals_wav = work / "edited_source_vocals_ducked.wav"
    edited_bgm_wav = work / "edited_bgm.wav"

    if has_all_stems:
        edited_vocals_wav = slice_stem_for_clips(
            ffmpeg=ffmpeg, stem_by_source_id=voc_by_sid, clips=plan["clips"], output_wav=work / "edited_source_vocals.wav"
        )
        slice_stem_for_clips(
            ffmpeg=ffmpeg, stem_by_source_id=bgm_by_sid, clips=plan["clips"], output_wav=edited_bgm_wav
        )
        # Render ducked source vocals separately (also reused by 8-track Shotcut export)
        subprocess.run(
            [
                ffmpeg, "-nostdin", "-y", "-v", "error", "-i", str(edited_vocals_wav),
                "-af", f"volume='{stem_vocal_expr}':eval=frame,afade=t=out:st={out_fade_start:.3f}:d=0.350",
                "-ar", "48000", "-ac", "2", "-c:a", "pcm_s16le", str(ducked_vocals_wav),
            ],
            check=True,
        )
        # Mix intact source BGM + ducked source vocals + narration (+ optional external music BGM)
        inputs = ["-i", str(edited_bgm_wav), "-i", str(ducked_vocals_wav), "-i", str(narration_wav)]
        filter_parts = [
            f"[0:a]volume={bgm_gain:.4f},aresample=48000,afade=t=out:st={out_fade_start:.3f}:d=0.350[bgm]",
            "[1:a]aresample=48000[voc]",
            f"[2:a]volume={narr_gain:.4f},aresample=48000[narr]",
        ]
        mix_labels = "[bgm][voc][narr]"
        mix_count = 3
        if ext_bgm is not None:
            inputs += ["-stream_loop", "-1", "-i", str(ext_bgm)]
            filter_parts.append(
                f"[3:a]atrim=0:{total_dur:.6f},asetpts=PTS-STARTPTS,aresample=48000,aformat=channel_layouts=stereo,"
                f"volume={bgm_music_gain:.4f},afade=t=in:st=0:d=0.8,afade=t=out:st={max(0.0, total_dur - 1.5):.3f}:d=1.5[music]"
            )
            mix_labels += "[music]"
            mix_count = 4
        filter_parts.append(f"{mix_labels}amix=inputs={mix_count}:duration=first:normalize=0,alimiter=limit=0.95:level=false[mix]")
        subprocess.run(
            [
                ffmpeg, "-nostdin", "-y", "-v", "error",
                *inputs,
                "-filter_complex", ";".join(filter_parts), "-map", "[mix]",
                "-ar", "48000", "-ac", "2", "-t", f"{total_dur:.6f}", "-c:a", "pcm_s16le", str(premix_wav),
            ],
            check=True,
        )
        if manju:
            mode_used = "stem_protected_dialogue_with_music_bgm" if ext_bgm is not None else "stem_protected_dialogue_intact_bgm"
        else:
            mode_used = "stem_duck_with_music_bgm" if ext_bgm is not None else "stem_duck_intact_bgm"
    else:
        # Fallback when source has no separated stems: duck full source audio smoothly instead of muting to 0
        inputs = ["-i", str(work / "edited_source.mp4"), "-i", str(narration_wav)]
        filter_parts = [
            f"[0:a]volume='{duck_expr}':eval=frame,aresample=48000,afade=t=out:st={out_fade_start:.3f}:d=0.350[orig]",
            f"[1:a]volume={narr_gain:.4f},aresample=48000[narr]",
        ]
        mix_labels = "[orig][narr]"
        mix_count = 2
        if ext_bgm is not None:
            inputs += ["-stream_loop", "-1", "-i", str(ext_bgm)]
            filter_parts.append(
                f"[2:a]atrim=0:{total_dur:.6f},asetpts=PTS-STARTPTS,aresample=48000,aformat=channel_layouts=stereo,"
                f"volume={bgm_music_gain:.4f},afade=t=in:st=0:d=0.8,afade=t=out:st={max(0.0, total_dur - 1.5):.3f}:d=1.5[music]"
            )
            mix_labels += "[music]"
            mix_count = 3
        filter_parts.append(f"{mix_labels}amix=inputs={mix_count}:duration=first:normalize=0,alimiter=limit=0.95:level=false[mix]")
        subprocess.run(
            [
                ffmpeg, "-nostdin", "-y", "-v", "error",
                *inputs,
                "-filter_complex", ";".join(filter_parts), "-map", "[mix]",
                "-ar", "48000", "-ac", "2", "-t", f"{total_dur:.6f}", "-c:a", "pcm_s16le", str(premix_wav),
            ],
            check=True,
        )
        mode_used = "full_audio_duck_with_music_bgm" if ext_bgm is not None else "full_audio_duck_fallback"

    # Two-pass loudnorm + mux onto burned-subtitle video stream with -c:v copy (zero re-encode)
    stats = _measure_loudnorm(ffmpeg, premix_wav, target_lufs, true_peak)
    if stats and stats.get("input_i") and stats.get("input_tp"):
        af = (
            f"loudnorm=I={target_lufs:.1f}:TP={true_peak:.1f}:LRA=11.0:linear=true:"
            f"measured_I={stats['input_i']}:measured_TP={stats['input_tp']}:"
            f"measured_LRA={stats['input_lra']}:measured_thresh={stats['input_thresh']}:"
            f"offset={stats['target_offset']},alimiter=limit=0.95:level=false"
        )
    else:
        af = f"loudnorm=I={target_lufs:.1f}:TP={true_peak:.1f}:LRA=11.0,alimiter=limit=0.95:level=false"

    output_video.parent.mkdir(parents=True, exist_ok=True)
    subprocess.run(
        [
            ffmpeg, "-nostdin", "-y", "-v", "error",
            "-i", str(input_video), "-i", str(premix_wav),
            "-map", "0:v:0", "-map", "1:a:0",
            "-c:v", "copy", "-af", af,
            "-c:a", "aac", "-b:a", "192k", "-ar", "48000",
            "-movflags", "+faststart", "-shortest",
            str(output_video),
        ],
        check=True,
    )
    return {
        "mode": mode_used,
        "source_vocal_policy": "protected_dialogue_only" if manju and has_all_stems else "no_source_speech_during_narration" if manju else "duck_during_narration",
        "has_separated_stems": has_all_stems,
        "external_bgm_path": str(ext_bgm) if ext_bgm else None,
        "bgm_music_gain": bgm_music_gain if ext_bgm else None,
        "source_bgm_gain": bgm_gain,
        "source_vocal_duck_gain": vocal_duck,
        "source_vocal_open_gain": vocal_open,
        "narration_gain": narr_gain,
        "duck_fade_sec": fade_sec,
        "edited_bgm_wav": str(edited_bgm_wav) if has_all_stems else None,
        "edited_source_vocals_ducked_wav": str(ducked_vocals_wav) if has_all_stems else None,
        "loudnorm_measured": stats,
    }
