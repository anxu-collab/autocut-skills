#!/usr/bin/env python
"""Step 4: Whole-series assembly, vocal separation, ASR, CAM++ diarization, subtitle-boundary cut adjustment, and frame-exact slicing."""
from __future__ import annotations

import argparse
import copy
import json
import logging
import math
import os
import shutil
import subprocess
import sys
import uuid
from fractions import Fraction
from pathlib import Path
from typing import Any, Dict, List, Sequence

import numpy as np
import soundfile as sf

SCRIPTS_DIR = Path(__file__).resolve().parent
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

from lib import asr_engine, audio_separate, diarize_engine, render_engine, timeline_map
from lib.planning import check_scale, check_speed
from lib.runtime import atomic_write_json, ffprobe_json, job_id_for, load_config, print_json_result, read_json, sha256, stamp
from lib.srt_io import parse_srt_file, write_srt_cues

LOG = logging.getLogger("autocut_skill.step4")

_CUT_JITTER_MS = 100
_CUT_MAX_SHIFT_MS = 5000
_CMDLINE_SAFE_CHARS = 30000
_MAPPED_FILES = (
    "newfilm/merged.mkv",
    "audio/vocals.wav",
    "audio/background.wav",
    "subs/remapped.srt",
    "timeline/source_plan.json",
    "timeline/track_assignments.json",
    "timeline/global_mapping.json",
)
_WHOLE_FILES = _MAPPED_FILES[:4]


def adjust_cuts(cut_frames: Sequence[int], cues: Sequence[Dict[str, Any]], fps: float, *,
                preserve_first: bool = False):
    frames, notes = [int(f) for f in cut_frames], []
    for i, frame in enumerate(frames[:-1]):
        origin = target = frame * 1000.0 / fps
        texts: List[str] = []
        for _ in range(8):
            crossing = [c for c in cues if int(c["start_ms"]) < target - _CUT_JITTER_MS
                        and int(c["end_ms"]) > target + _CUT_JITTER_MS]
            if not crossing:
                break
            target = max(int(c["end_ms"]) for c in crossing)
            texts += [str(c.get("text") or "") for c in crossing]
        if target == origin:
            continue
        moved = math.ceil(target * fps / 1000.0)
        note = {"cut_index": i, "planned_frame": frame, "shift_ms": round(target - origin), "cues": texts}
        if target - origin > _CUT_MAX_SHIFT_MS:
            notes.append({**note, "applied": False, "reason": "shift_over_limit"})
        elif i == 0 and preserve_first:
            notes.append({**note, "applied": False, "reason": "first_clip_fixed"})
        elif moved >= frames[i + 1] - round(fps):
            notes.append({**note, "applied": False, "reason": "would_consume_next_output"})
        else:
            frames[i] = moved
            notes.append({**note, "applied": True, "frame": moved})
    return frames, notes


def effective_outputs(outputs: Sequence[Dict[str, Any]], cut_frames: Sequence[int], fps: float) -> List[Dict[str, Any]]:
    result = [copy.deepcopy(o) for o in outputs]
    start = 0
    for i, (output, end) in enumerate(zip(result, cut_frames)):
        planned = round(float(outputs[i]["end_sec"]) * fps)
        if i + 1 < len(result) and end != planned:
            if end < planned:
                raise ValueError("Cut point can only shift forward, not backward")
            moved = (end - planned) / fps
            head = result[i + 1]["clips"][0]
            split = round(float(head["source_in_sec"]) + moved, 6)
            if split >= float(head["source_out_sec"]) - 1.0:
                raise ValueError("Cut shift exceeds next episode length")
            output["clips"].append({**head, "source_out_sec": split})
            head["source_in_sec"] = split
        output["start_frame"], output["end_frame"] = start, end
        start = end
    for i, output in enumerate(result):
        first, last = output.pop("start_frame"), output.pop("end_frame")
        if output["clips"] == outputs[i]["clips"]:
            result[i] = copy.deepcopy(outputs[i])
            continue
        duration = (last - first) / fps
        ratio = float(outputs[i].get("playback_sec") or 0) / float(outputs[i]["duration_sec"])
        cursor = 0.0
        for clip in output["clips"]:
            length = float(clip["source_out_sec"]) - float(clip["source_in_sec"])
            speed = float(clip.get("speed") or 1.0)
            clip.update(duration_sec=round(length, 6),
                        target_start_sec=round(cursor / speed, 6),
                        target_end_sec=round((cursor + length) / speed, 6))
            cursor += length
        if abs(cursor - duration) > 1.5 / fps:
            raise ValueError("Adjusted clip durations do not match frame interval")
        output.update(start_sec=round(first / fps, 6), end_sec=round(last / fps, 6),
                      duration_sec=round(duration, 6), cut_adjusted=True)
        if ratio:
            output["playback_sec"] = round(duration * ratio, 6)
    return result


def map_output(start_ms: int, end_ms: int, cues: Sequence[Dict[str, Any]],
               assignments: Dict[str, Any]) -> Dict[str, Any]:
    start_ms, end_ms = int(start_ms), int(end_ms)
    if start_ms < 0 or end_ms <= start_ms:
        raise ValueError("Invalid output time range")
    mapped = []
    for cue in cues:
        a, b = max(start_ms, int(cue["start_ms"])), min(end_ms, int(cue["end_ms"]))
        if a >= b:
            continue
        lost = (a - int(cue["start_ms"])) + (int(cue["end_ms"]) - b)
        if lost and b - a < _CUT_JITTER_MS:
            continue
        row = dict(cue)
        row.update(global_idx=cue["idx"], idx=len(mapped) + 1,
                   start_ms=a - start_ms, end_ms=b - start_ms,
                   crosses_output_boundary=lost >= _CUT_JITTER_MS)
        mapped.append(row)
    local_ids = {cue["global_idx"]: cue["idx"] for cue in mapped}
    intervals = []
    for item in assignments["intervals"]:
        a, b = max(start_ms, int(item["start_ms"])), min(end_ms, int(item["end_ms"]))
        if a >= b:
            continue
        row = dict(item)
        row.update(start_ms=a - start_ms, end_ms=b - start_ms)
        row["cues"] = [local_ids[idx] for idx in item.get("cues", []) if idx in local_ids]
        intervals.append(row)
    if (not intervals or intervals[0]["start_ms"] != 0
            or intervals[-1]["end_ms"] != end_ms - start_ms
            or any(a["end_ms"] != b["start_ms"] for a, b in zip(intervals, intervals[1:]))):
        raise ValueError("Sliced track intervals do not contiguously cover output")
    result = {k: copy.deepcopy(v) for k, v in assignments.items() if k not in ("intervals", "overlaps", "reviews")}
    overlaps = []
    for item in assignments.get("overlaps", []):
        a, b = max(start_ms, int(item["start_ms"])), min(end_ms, int(item["end_ms"]))
        if a < b:
            row = dict(item)
            row.update(start_ms=a - start_ms, end_ms=b - start_ms,
                       cues=[local_ids[idx] for idx in item.get("cues", []) if idx in local_ids])
            overlaps.append(row)
    result.update(intervals=intervals, overlaps=overlaps, reviews=[])
    return {"cues": mapped, "assignments": result}


def _cut_wav(source: Path, target: Path, start_frame: int, end_frame: int, fps: float, *,
             allow_tail_padding: bool = True) -> Dict[str, Any]:
    target.parent.mkdir(parents=True, exist_ok=True)
    with sf.SoundFile(str(source)) as src:
        start = round(start_frame * src.samplerate / fps)
        end = round(end_frame * src.samplerate / fps)
        padding = max(0, end - len(src))
        if padding and (not allow_tail_padding or start >= len(src) or padding > math.ceil(src.samplerate / fps)):
            raise ValueError(f"Separated stem audio too short: {source}")
        src.seek(start)
        part = target.with_name(target.name + ".part.wav")
        part.unlink(missing_ok=True)
        try:
            with sf.SoundFile(str(part), mode="w", samplerate=src.samplerate,
                              channels=src.channels, subtype=src.subtype) as dst:
                remaining = min(end, len(src)) - start
                while remaining:
                    block = src.read(min(remaining, 262144), dtype="float32", always_2d=True)
                    if not len(block):
                        raise ValueError(f"Unexpected EOF while slicing audio: {source}")
                    dst.write(block)
                    remaining -= len(block)
                if padding:
                    dst.write(np.zeros((padding, src.channels), dtype="float32"))
            os.replace(part, target)
        finally:
            part.unlink(missing_ok=True)
        return {
            "sample_rate": src.samplerate,
            "padded_samples": padding,
            "padding_sec": round(padding / src.samplerate, 6),
        }


def _assemble_whole_film(global_dir: Path, clips: Sequence[Dict[str, Any]],
                         by_ep: Dict[int, Path], cfg: Dict[str, Any],
                         canvas: Dict[str, Any]) -> Dict[str, Any]:
    directory = global_dir / "newfilm"
    final, marker = directory / "merged.mkv", directory / "merged.json"
    rate = int(cfg["story"]["separate"].get("sample_rate", 44100))

    norm_clips = []
    offset = 0.0
    for c in clips:
        video = Path(by_ep[int(c["episode"])]).resolve()
        start, end = float(c["source_in_sec"]), float(c["source_out_sec"])
        if end <= start or not video.is_file():
            raise ValueError(f"Invalid source clip or missing video: {video}")
        norm_clips.append({
            "episode": int(c["episode"]),
            "video": str(video),
            "source_sha256": sha256(video),
            "source_in_sec": start,
            "source_out_sec": end,
            "output_start_sec": round(offset, 6),
        })
        offset += end - start

    signature = {
        "version": "merged_av_v2",
        "source": {"version": 2, "clips": norm_clips, "sample_rate": rate},
        "canvas": canvas,
        "render_profile": render_engine.render_profile(cfg),
    }
    if marker.exists():
        saved = read_json(marker) or {}
        if saved.get("signature") == signature and final.is_file() and saved.get("sha256") == sha256(final):
            return saved
        raise RuntimeError(f"Existing whole merged.mkv cache mismatch in {directory}")

    directory.mkdir(parents=True, exist_ok=True)
    part = directory / "merged.part.mkv"
    part.unlink(missing_ok=True)

    ffmpeg = cfg["env"]["ffmpeg"]
    ffprobe = cfg["env"]["ffprobe"]
    command = [str(ffmpeg), "-hide_banner", "-loglevel", "error", "-nostdin", "-y"]
    filters: List[str] = []
    width, height, fps = int(canvas["width"]), int(canvas["height"]), float(canvas["fps"])
    probe_cache: Dict[str, Dict[str, Any]] = {}

    for i, clip in enumerate(norm_clips):
        vpath = clip["video"]
        if vpath not in probe_cache:
            probe_cache[vpath] = ffprobe_json(Path(vpath), ffprobe)
        if not any(s.get("codec_type") == "audio" for s in probe_cache[vpath].get("streams") or []):
            raise ValueError(f"Episode {clip['episode']} has no audio stream: {vpath}")
        command += ["-i", vpath]
        start, end = clip["source_in_sec"], clip["source_out_sec"]
        dur = end - start
        first_frame = round(clip["output_start_sec"] * fps)
        end_frame = round((clip["output_start_sec"] + dur) * fps)
        count = end_frame - first_frame
        if count <= 0:
            raise ValueError(f"Episode {clip['episode']} clip shorter than 1 output frame")
        samples = round(end_frame * rate / fps) - round(first_frame * rate / fps)
        filters.append(
            f"[{i}:v:0]trim=start={start}:end={end},setpts=PTS-STARTPTS,"
            f"scale={width}:{height}:force_original_aspect_ratio=decrease:force_divisible_by=2,"
            f"pad={width}:{height}:(ow-iw)/2:(oh-ih)/2,setsar=1,fps={fps},"
            f"tpad=stop_mode=clone:stop_duration=1,trim=end_frame={count},setpts=N/({fps}*TB),settb=AVTB[v{i}]"
        )
        filters.append(
            f"[{i}:a:0]atrim=start={start}:end={end},asetpts=PTS-STARTPTS,aresample={rate},"
            f"aformat=sample_fmts=fltp:channel_layouts=stereo,apad=whole_len={samples},"
            f"atrim=end_sample={samples},asetpts=N/SR/TB[a{i}]"
        )
    filters.append("".join(f"[v{i}][a{i}]" for i in range(len(norm_clips))) + f"concat=n={len(norm_clips)}:v=1:a=1[vcat][a]")
    filters.append(f"[vcat]fps={fps}[v]")
    graph = ";".join(filters)
    tail = ["-map", "[v]", "-map", "[a]"] + render_engine.video_codec_args(cfg)
    tail += ["-c:a", "pcm_s16le", "-t", f"{offset:.6f}", str(part)]

    attempts = [command + ["-filter_complex", graph] + tail]
    script = directory / "merged.filter.txt"
    if len(subprocess.list2cmdline(attempts[0])) > _CMDLINE_SAFE_CHARS:
        script.write_text(graph, encoding="ascii")
        attempts = [command + ["-/filter_complex", str(script)] + tail,
                    command + ["-filter_complex_script", str(script)] + tail]
    result = None
    for idx, attempt in enumerate(attempts):
        result = subprocess.run(attempt, capture_output=True, stdin=subprocess.DEVNULL)
        if not result.returncode or part.exists() or idx == len(attempts) - 1:
            break
    if result and not result.returncode:
        script.unlink(missing_ok=True)
    if not result or result.returncode:
        detail = ((result.stderr if result else b"") or b"").decode("utf8", errors="replace")
        raise RuntimeError(f"Failed assembling whole merged.mkv: {detail[-1200:]}")

    probe = ffprobe_json(part, ffprobe)
    streams = probe.get("streams") or []
    vstream = next((s for s in streams if s.get("codec_type") == "video"), None)
    if not vstream or not any(s.get("codec_type") == "audio" for s in streams):
        raise RuntimeError(f"Assembled merged.mkv missing video or audio stream: {part}")
    actual_fps = float(Fraction(vstream.get("r_frame_rate") or "0/1"))
    if (int(vstream["width"]), int(vstream["height"])) != (width, height) or abs(actual_fps - fps) > 0.001:
        raise RuntimeError(f"Assembled merged.mkv canvas mismatch: {part}")
    actual_dur = float((probe.get("format") or {}).get("duration") or 0)
    if abs(actual_dur - offset) > max(0.1, 2.0 / fps):
        raise RuntimeError(f"Assembled merged.mkv duration mismatch {actual_dur:.3f}/{offset:.3f}")

    os.replace(part, final)
    record = {"signature": signature, "sha256": sha256(final), "total_sec": round(offset, 6), "source_clips": norm_clips}
    atomic_write_json(marker, record)
    return record


def _file_hashes(folder: Path, names: Sequence[str]) -> Dict[str, str]:
    return {name: sha256(folder / name) for name in names}


def _mapped_row(workspace: Path, oid: str) -> Dict[str, Any]:
    folder = workspace / f"output_{oid}"
    facts = _file_hashes(folder, _MAPPED_FILES)
    mapping = json.loads((folder / "timeline" / "global_mapping.json").read_text(encoding="utf8"))
    return {
        "output": oid,
        "path": str(folder.resolve()),
        "files": facts,
        "cross_boundary_cues": len(mapping.get("cross_boundary_cues") or []),
    }


def main(argv=None) -> int:
    logging.basicConfig(level=logging.INFO, stream=sys.stderr, format="%(asctime)s %(levelname)s %(message)s")
    parser = argparse.ArgumentParser(description="Step 4: Whole-series assemble, separate, ASR, diarize, adjust cuts, and slice.")
    parser.add_argument("--input-dir", required=True, help="Source drama directory")
    parser.add_argument("--work-root", required=True, help="Workspace root directory")
    parser.add_argument("--job-id", default="", help="Optional job_id")
    parser.add_argument("--config", default=None)
    parser.add_argument("--models-dir", default=None)
    parser.add_argument("--codec", default="", choices=("", "h264_nvenc", "libx264"), help="Override video codec")
    parser.add_argument("--separate-engine", default="", choices=("", "vocal_remover", "demucs"))
    args = parser.parse_args(argv)

    cfg = load_config(args.config, models_dir=args.models_dir)
    if args.codec:
        cfg["story"]["render"]["codec"] = args.codec
    if args.separate_engine:
        cfg["story"]["separate"]["engine"] = args.separate_engine

    source_dir = Path(args.input_dir).expanduser().resolve()
    work_root = Path(args.work_root).expanduser().resolve()
    job_id = args.job_id.strip() or job_id_for(source_dir)
    work_dir = work_root / job_id

    sources = read_json(work_dir / "timeline" / "sources.json")
    plan_doc = read_json(work_dir / "timeline" / "plan.json")
    if not sources or not plan_doc:
        raise RuntimeError(f"Missing sources.json or plan.json in {work_dir / 'timeline'}; run steps 1-3 first")

    run_params = plan_doc["run_params"]
    speed = check_speed(run_params["playback_speed"])
    scale = check_scale(run_params["picture_scale"])
    cfg["story"]["draft"]["playback_speed"] = speed
    cfg["story"]["draft"]["picture_scale"] = scale
    canvas = plan_doc["canvas"]
    fps = float(canvas["fps"])

    workspace = (work_dir / "main_new").resolve()
    workspace.mkdir(parents=True, exist_ok=True)
    global_dir = workspace / "whole"
    log_dir = work_dir / "logs"

    # Persist frozen_plan.json snapshot
    frozen_path = workspace / "timeline" / "frozen_plan.json"
    if not frozen_path.is_file():
        atomic_write_json(frozen_path, plan_doc)

    outputs = plan_doc["outputs"]
    by_ep = {int(e["episode"]): Path(e["video"]) for e in sources["episodes"]}
    whole_clips = [c for o in outputs for c in o["clips"]]

    contract = {
        "canvas": canvas,
        "speed": speed,
        "picture_scale": scale,
        "render_profile": render_engine.render_profile(cfg),
        "outputs": [{"id": str(o["id"]), "start_sec": o["start_sec"], "end_sec": o["end_sec"], "clips": o["clips"]}
                    for o in outputs],
    }

    result_path = workspace / "result.json"
    if result_path.is_file():
        saved_manifest = read_json(result_path) or {}
        if saved_manifest.get("schema") == "main_new_mapping_v1" and saved_manifest.get("contract") == contract:
            current_rows = [_mapped_row(workspace, str(o["id"])) for o in outputs]
            if saved_manifest.get("outputs") == current_rows:
                print_json_result({
                    "status": "ok",
                    "step": "step4_analyze",
                    "reused": True,
                    "job_id": job_id,
                    "workspace": str(workspace),
                    "result_path": str(result_path),
                    "output_count": len(current_rows),
                    "outputs": current_rows,
                })
                return 0

    progress_path = workspace / "mapping_progress.json"
    progress = read_json(progress_path) or {"contract": contract, "slices": {}}
    if progress.get("contract") != contract:
        raise RuntimeError("mapping_progress.json contract mismatch; use a new job_id or clean workspace")

    # 1. Whole-series assemble + separate + ASR
    whole_state = progress.get("whole") or {}
    whole_ready = False
    if whole_state:
        try:
            whole_ready = (_file_hashes(global_dir, _WHOLE_FILES) == whole_state["files"])
        except OSError:
            whole_ready = False

    if whole_ready:
        global_total_sec = float(whole_state["total_sec"])
    else:
        for k in ("whole", "cluster"):
            progress.pop(k, None)
        progress["slices"] = {}
        atomic_write_json(progress_path, progress)
        merged = _assemble_whole_film(global_dir, whole_clips, by_ep, cfg, canvas)
        global_total_sec = float(merged["total_sec"])

        analysis_root = global_dir / "newfilm" / "analysis"
        merged_mkv = global_dir / "newfilm" / "merged.mkv"
        audio_separate.separate_media([{"n": 1, "file_film": str(merged_mkv.resolve())}],
                                      cfg, analysis_root, log_dir=log_dir, tag="whole_separate")
        ep_dir = analysis_root / "ep_001"
        vocals_raw = ep_dir / "audio" / "vocals" / "vocal_source.wav_10.wav"
        bg_raw = ep_dir / "audio" / "background" / "instrument_source.wav_10.wav"
        asr_engine.run_asr_batch([(1, vocals_raw, ep_dir / "asr")], cfg, log_dir=log_dir, tag="whole_asr")

        targets = {
            global_dir / "audio" / "vocals.wav": vocals_raw,
            global_dir / "audio" / "background.wav": bg_raw,
            global_dir / "subs" / "remapped.srt": ep_dir / "asr" / "source.srt",
        }
        for dst, src in targets.items():
            dst.parent.mkdir(parents=True, exist_ok=True)
            if not dst.exists() or sha256(dst) != sha256(src):
                part = dst.with_name(dst.stem + ".part" + dst.suffix)
                shutil.copyfile(src, part)
                os.replace(part, dst)

        total_ms = round(global_total_sec * 1000)
        atomic_write_json(global_dir / "timeline" / "segments.json", {
            "source_total_ms": total_ms,
            "out_total_ms": total_ms,
            "segments": [{"src_in_ms": 0, "src_out_ms": total_ms, "out_start_ms": 0}],
        })
        progress["whole"] = {"total_sec": global_total_sec, "files": _file_hashes(global_dir, _WHOLE_FILES)}
        atomic_write_json(progress_path, progress)

    # 2. Whole-series CAM++ speaker clustering & 3-track assignment
    if "cluster" in progress:
        speakers, tracks = progress["cluster"]["speakers"], progress["cluster"]["tracks"]
    else:
        cues = parse_srt_file(global_dir / "subs" / "remapped.srt")
        speakers = diarize_engine.cluster_speakers(
            global_dir, cues,
            Path(cfg["story"]["diarize"]["model_dir"]),
            str(cfg["story"]["diarize"].get("device", "cuda")),
            cfg, log_dir=log_dir, tag="whole_diarize",
        )
        tracks = diarize_engine.assign_tracks(global_dir, speakers["cues"], round(global_total_sec * 1000))
        progress["cluster"] = {"speakers": speakers, "tracks": tracks}
        atomic_write_json(progress_path, progress)

    # 3. Subtitle-boundary cut adjustment
    preserve_first = (plan_doc.get("first_clip") or {}).get("allow_continuation") is False
    cut_frames, cut_notes = adjust_cuts(
        [round(float(o["end_sec"]) * fps) for o in outputs],
        speakers["cues"], fps, preserve_first=preserve_first,
    )
    eff_outputs = effective_outputs(outputs, cut_frames, fps)

    # 4. Frame-accurate slicing per output
    ffmpeg = cfg["env"]["ffmpeg"]
    ffprobe = cfg["env"]["ffprobe"]
    results: List[Dict[str, Any]] = []
    for output_index, output in enumerate(eff_outputs):
        oid = str(output["id"])
        out_dir = workspace / f"output_{oid}"
        previous = progress["slices"].get(oid)
        if previous:
            try:
                if previous == _mapped_row(workspace, oid):
                    results.append(previous)
                    continue
            except (OSError, ValueError, KeyError):
                pass
        if out_dir.exists():
            rec_dir = workspace / "mapping-recovery" / uuid.uuid4().hex
            rec_dir.mkdir(parents=True)
            out_dir.rename(rec_dir / out_dir.name)

        first = round(float(output["start_sec"]) * fps)
        last = round(float(output["end_sec"]) * fps)
        start_ms = round(first * 1000.0 / fps)
        end_ms = round(last * 1000.0 / fps)
        mapped = map_output(start_ms, end_ms, speakers["cues"], tracks)

        (out_dir / "newfilm").mkdir(parents=True, exist_ok=True)
        target_video = out_dir / "newfilm" / "merged.mkv"
        cmd = [str(ffmpeg), "-hide_banner", "-loglevel", "error", "-nostdin", "-y"]
        if first:
            cmd += ["-ss", f"{(first - 0.5) / fps:.6f}"]
        cmd += ["-i", str(global_dir / "newfilm" / "merged.mkv"),
                "-frames:v", str(last - first),
                "-vf", "setpts=PTS-STARTPTS", "-fps_mode", "passthrough", "-an"]
        cmd += render_engine.video_codec_args(cfg) + [str(target_video)]
        subprocess.run(cmd, check=True)

        sliced_sec = float((ffprobe_json(target_video, ffprobe).get("format") or {}).get("duration") or 0)
        if abs(sliced_sec - (last - first) / fps) > 2.0 / fps:
            raise RuntimeError(f"Sliced video {oid} duration {sliced_sec:.3f}s != planned {(last - first) / fps:.3f}s")

        audio_cuts = {}
        for name in ("vocals", "background"):
            audio_cuts[name] = _cut_wav(
                global_dir / "audio" / f"{name}.wav",
                out_dir / "audio" / f"{name}.wav",
                first, last, fps,
                allow_tail_padding=(output_index == len(eff_outputs) - 1),
            )

        write_srt_cues(out_dir / "subs" / "remapped.srt", mapped["cues"])
        atomic_write_json(out_dir / "timeline" / "speakers_raw.json", {"cues": mapped["cues"], "scope": "whole"})
        atomic_write_json(out_dir / "timeline" / "track_assignments.json", mapped["assignments"])

        clips = [{**clip, "video": str(by_ep[int(clip["episode"])].resolve())} for clip in output["clips"]]
        duration = (last - first) / fps
        clips_sig = [[int(c["episode"]), round(float(c["source_in_sec"]), 6), round(float(c["source_out_sec"]), 6)]
                     for c in output["clips"]]
        atomic_write_json(out_dir / "timeline" / "source_plan.json", stamp({
            "output": oid,
            "output_id": oid,
            "clips": timeline_map.segment_map(clips, speed),
            "source_signature": clips_sig,
            "speed": speed,
            "total_sec": duration,
            "total_src_sec": duration,
            "total_target_sec": round(duration / speed, 6),
            "canvas": canvas,
            "picture_scale": scale,
            "merged_video": str(target_video.resolve()),
            "files": {
                "merged": str(target_video.resolve()),
                "vocals": str((out_dir / "audio" / "vocals.wav").resolve()),
                "background": str((out_dir / "audio" / "background.wav").resolve()),
                "srt": str((out_dir / "subs" / "remapped.srt").resolve()),
            },
            "timeline_mode": "warped_by_speed",
        }, source_dir))

        atomic_write_json(out_dir / "timeline" / "global_mapping.json", {
            "global_start_frame": first,
            "global_end_frame": last,
            "fps": fps,
            "global_start_ms": start_ms,
            "global_end_ms": end_ms,
            "audio_tail_padding": audio_cuts,
            "cross_boundary_cues": [c["global_idx"] for c in mapped["cues"] if c["crosses_output_boundary"]],
            "cut_adjustments": [n for n in cut_notes if n["cut_index"] in (output_index - 1, output_index)],
            "source_clips": output["clips"],
        })

        row = _mapped_row(workspace, oid)
        results.append(row)
        progress["slices"][oid] = row
        atomic_write_json(progress_path, progress)

    atomic_write_json(result_path, {
        "status": "mapped",
        "schema": "main_new_mapping_v1",
        "contract": contract,
        "outputs": results,
    })

    print_json_result({
        "status": "ok",
        "step": "step4_analyze",
        "reused": False,
        "job_id": job_id,
        "workspace": str(workspace),
        "result_path": str(result_path),
        "frozen_plan_path": str(frozen_path),
        "total_sec": global_total_sec,
        "primary_clusters": tracks.get("primary_clusters"),
        "cluster_count": len(tracks.get("cluster_ms") or {}),
        "cut_adjustments": cut_notes,
        "output_count": len(results),
        "outputs": results,
    })
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
