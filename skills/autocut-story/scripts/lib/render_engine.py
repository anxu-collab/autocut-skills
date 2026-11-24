"""Video encoding, streaming peak-safe mix derivation, AAC decode peak verification, and evidence generation."""
from __future__ import annotations

import json
import logging
import math
import os
import subprocess
import threading
from datetime import datetime
from fractions import Fraction
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence

import numpy as np
import soundfile as sf

from lib import stage_state, timeline_map
from lib.planning import check_scale, check_speed, decoded_peak_limit
from lib.runtime import atomic_write_json, ffprobe_json, sha256

LOG = logging.getLogger("autocut_skill.render")

TECH_STATUS = "technical_checks_passed_pending_review"
MIX_SCHEMA = "mix_v2"


def ffmpeg_paths(cfg: Dict[str, Any]) -> Dict[str, str]:
    env = cfg.get("env") or {}
    return {
        "ffmpeg": str(env.get("ffmpeg") or "ffmpeg"),
        "ffprobe": str(env.get("ffprobe") or "ffprobe"),
    }


def _stream_fps(probe: Dict[str, Any]) -> float:
    for stream in probe.get("streams") or []:
        if stream.get("codec_type") == "video":
            fps = stream.get("r_frame_rate") or "0/1"
            return float(Fraction(fps))
    raise RuntimeError("No video stream found in ffprobe output")


def render_codec(cfg: Dict[str, Any]) -> str:
    return str(((cfg.get("story") or {}).get("render") or {}).get("codec") or "h264_nvenc")


def nvenc_cq(cfg: Dict[str, Any]) -> int:
    return int(((cfg.get("story") or {}).get("render") or {}).get("nvenc_cq") or 26)


def render_profile(cfg: Dict[str, Any]) -> str:
    render_cfg = (cfg.get("story") or {}).get("render") or {}
    codec = render_codec(cfg)
    quality = int(render_cfg.get("crf", 19)) if codec == "libx264" else nvenc_cq(cfg)
    return f"{codec}@{quality}"


def video_codec_args(cfg: Dict[str, Any]) -> List[str]:
    render_cfg = (cfg.get("story") or {}).get("render") or {}
    codec = render_codec(cfg)
    pix_fmt = str(render_cfg.get("pix_fmt") or "yuv420p")
    args = ["-c:v", codec, "-pix_fmt", pix_fmt]
    if codec == "libx264":
        return args + ["-preset", str(render_cfg.get("preset") or "veryfast"),
                       "-crf", str(render_cfg.get("crf", 19))]
    if codec != "h264_nvenc":
        raise ValueError(f"Unsupported video codec: {codec} (allowed: h264_nvenc, libx264)")
    return args + ["-preset", str(render_cfg.get("nvenc_preset") or "p4"),
                   "-rc", "vbr", "-cq", str(nvenc_cq(cfg)), "-b:v", "0"]


def render_picture(output_dir: Path, clips: Sequence[Dict[str, Any]], cfg: Dict[str, Any],
                   target_sec: Optional[float] = None) -> Path:
    output_dir = Path(output_dir)
    target = output_dir / "picture.mp4"
    done = output_dir / "picture.done"
    part = output_dir / "picture.part.mp4"
    draft_cfg = (cfg.get("story") or {}).get("draft") or {}
    scale = check_scale(draft_cfg.get("picture_scale", 1.1))
    speed = check_speed(draft_cfg.get("playback_speed", 1.3))
    if target_sec is None:
        target_sec = sum(float(c["source_out_sec"]) - float(c["source_in_sec"]) for c in clips) / speed
    target_sec = round(float(target_sec), 6)

    if target.is_file() and done.is_file():
        saved = done.read_text(encoding="utf8").strip()
        fields = dict(item.split("=", 1) for item in saved.split(";") if "=" in item)
        try:
            same = (abs(float(fields.get("scale", 1.0)) - scale) < 1e-9
                    and abs(float(fields.get("speed", 1.0)) - speed) < 1e-9)
        except ValueError:
            same = False
        if not same:
            raise RuntimeError("Existing picture.mp4 scale/speed mismatch; use a clean workspace")
        if fields.get("sync") == "v5" and fields.get("profile") == render_profile(cfg):
            return target

    for leftover in (target, part):
        leftover.unlink(missing_ok=True)

    paths = ffmpeg_paths(cfg)
    ffmpeg, ffprobe = paths["ffmpeg"], paths["ffprobe"]
    command = [ffmpeg, "-hide_banner", "-loglevel", "error", "-y", "-nostdin"]
    filters: List[str] = []
    labels: List[str] = []
    probe_cache: Dict[str, Dict[str, Any]] = {}
    for idx, clip in enumerate(clips):
        vid_key = str(Path(clip["video"]).resolve())
        command += ["-i", str(clip["video"])]
        if vid_key not in probe_cache:
            probe_cache[vid_key] = ffprobe_json(Path(clip["video"]), ffprobe)
        stream = next(s for s in probe_cache[vid_key]["streams"] if s["codec_type"] == "video")
        width, height = int(stream["width"]), int(stream["height"])
        framing = (f",crop=trunc(iw/{scale}/2)*2:trunc(ih/{scale}/2)*2,scale={width}:{height}"
                   if scale != 1.0 else "")
        fps = stream.get("r_frame_rate") or "0/1"
        if speed != 1.0 and _stream_fps({"streams": [stream]}) <= 0:
            raise ValueError("Cannot determine video frame rate for speed adjustment")
        resample = f",fps={fps}" if speed != 1.0 else ""
        filters.append(
            f"[{idx}:v]trim=start={clip['source_in_sec']}:end={clip['source_out_sec']},"
            f"setpts=(PTS-STARTPTS)/{speed}{resample}{framing}[v{idx}]"
        )
        labels.append(f"[v{idx}]")
    filters.append("".join(labels) + f"concat=n={len(labels)}:v=1:a=0[v]")
    command += ["-filter_complex", ";".join(filters), "-map", "[v]", "-an"]
    command += video_codec_args(cfg)
    command += ["-t", f"{target_sec:.6f}", str(part)]
    subprocess.run(command, check=True, stdin=subprocess.DEVNULL)
    part.replace(target)
    done.write_text(f"scale={scale:.4f};speed={speed:.4f};sync=v5;profile={render_profile(cfg)}\n", encoding="utf8")
    return target


def _db(value: float) -> float:
    return 20.0 * math.log10(value) if value > 0 else -120.0


def _now() -> str:
    return datetime.now().isoformat(timespec="seconds")


def _stems(output_dir: Path) -> tuple[Path, Path]:
    output_dir = Path(output_dir)
    sp = output_dir / "timeline" / "source_plan.json"
    if sp.is_file():
        try:
            files = (json.loads(sp.read_text(encoding="utf8")) or {}).get("files") or {}
            voc = Path(files["vocals"]) if files.get("vocals") else None
            bg = Path(files["background"]) if files.get("background") else None
            if voc and voc.is_file() and bg and bg.is_file():
                return voc, bg
        except (OSError, ValueError, TypeError):
            pass
    return output_dir / "audio" / "vocals.wav", output_dir / "audio" / "background.wav"


def mix_options(cfg: Dict[str, Any]) -> Dict[str, Any]:
    mix = ((cfg.get("story") or {}).get("newfilm") or {}).get("mix") or {}
    options = {
        "target_peak_db": float(mix.get("target_peak_db", -3.0)),
        "ceiling_db": float(mix.get("ceiling_db", -1.0)),
        "min_gain_db": float(mix.get("min_gain_db", -18.0)),
        "max_attempts": int(mix.get("max_attempts", 3)),
        "step_db": float(mix.get("step_db", 1.0)),
        "aac_overshoot": float(mix.get("aac_overshoot", 1.75)),
    }
    if options["step_db"] <= 0:
        raise ValueError("mix.step_db must be positive")
    if options["max_attempts"] < 1:
        raise ValueError("mix.max_attempts must be >= 1")
    if options["ceiling_db"] >= 0:
        raise ValueError("mix.ceiling_db must be < 0 dBFS")
    if not 1.0 <= options["aac_overshoot"] <= 3.0:
        raise ValueError("mix.aac_overshoot must be in 1.0..3.0")
    return options


def measure_mix(output_dir: Path, gain_db: float = 0.0) -> Dict[str, float]:
    vocals_path, background_path = _stems(Path(output_dir))
    gain = 10 ** (float(gain_db) / 20.0)
    with sf.SoundFile(str(vocals_path)) as vocals, sf.SoundFile(str(background_path)) as background:
        if len(vocals) != len(background) or vocals.samplerate != background.samplerate:
            raise RuntimeError("Vocals and background stem length or sample rate mismatch")
        peak_v = peak_b = peak = 0.0
        over = 0
        while True:
            a = vocals.read(262144, dtype="float32", always_2d=True)
            b = background.read(262144, dtype="float32", always_2d=True)
            if not len(a):
                break
            peak_v = max(peak_v, float(np.max(np.abs(a))))
            peak_b = max(peak_b, float(np.max(np.abs(b))))
            mixed = (a + b) * gain
            peak = max(peak, float(np.max(np.abs(mixed))))
            over += int(np.count_nonzero(np.abs(mixed) > 1.0))
    return {
        "gain_db": round(float(gain_db), 3),
        "peak": peak,
        "samples_above_full_scale": over,
        "peak_vocals": peak_v,
        "peak_background": peak_b,
    }


def save_mix_profile(output_dir: Path, profile: Dict[str, Any]) -> Path:
    return atomic_write_json(Path(output_dir) / "newfilm" / "mix_profile.json", profile)


def derive_mix_profile(output_dir: Path, cfg: Dict[str, Any], *, save: bool = True) -> Dict[str, Any]:
    output_dir = Path(output_dir)
    options = mix_options(cfg)
    overshoot = options["aac_overshoot"]
    limiter = 10 ** (options["ceiling_db"] / 20.0)
    pcm_budget = decoded_peak_limit(limiter) / overshoot
    unity = measure_mix(output_dir)
    peak_unity = max(unity["peak"], 1e-9)
    target = min(10 ** (options["target_peak_db"] / 20.0), 10 ** (options["ceiling_db"] / 20.0), pcm_budget)
    needed_db = 20.0 * math.log10(target / peak_unity)
    floor_db = options["min_gain_db"]
    gain_db = min(0.0, max(floor_db, needed_db))
    clamped = None
    if needed_db < floor_db:
        clamped = "min_gain_db"
    elif needed_db > 0.0:
        clamped = "no_positive_gain"
    elif pcm_budget < 10 ** (min(options["target_peak_db"], options["ceiling_db"]) / 20.0):
        clamped = "decode_budget"

    scaled_peak = unity["peak"] * (10 ** (gain_db / 20.0))
    if scaled_peak <= 1.0:
        measured = {
            "gain_db": round(float(gain_db), 3),
            "peak": scaled_peak,
            "samples_above_full_scale": 0,
            "peak_vocals": unity["peak_vocals"],
            "peak_background": unity["peak_background"],
        }
    else:
        measured = measure_mix(output_dir, gain_db)

    vocals_path, background_path = _stems(output_dir)
    profile = {
        "schema": MIX_SCHEMA,
        "gain_db": round(gain_db, 3),
        "limiter": round(limiter, 4),
        "target_peak_db": options["target_peak_db"],
        "ceiling_db": options["ceiling_db"],
        "min_gain_db": options["min_gain_db"],
        "max_attempts": options["max_attempts"],
        "step_db": options["step_db"],
        "needed_gain_db": round(needed_db, 3),
        "clamped": clamped,
        "aac_overshoot": overshoot,
        "pcm_budget": round(pcm_budget, 4),
        "peak_vocals_db": round(_db(unity["peak_vocals"]), 2),
        "peak_background_db": round(_db(unity["peak_background"]), 2),
        "peak_unity_db": round(_db(peak_unity), 2),
        "peak_unity": round(peak_unity, 6),
        "measured_peak": round(measured["peak"], 4),
        "measured_peak_db": round(_db(measured["peak"]), 2),
        "measured_over_samples": measured["samples_above_full_scale"],
        "sample_rate": int(sf.info(str(vocals_path)).samplerate),
        "stems": {"vocals": sha256(vocals_path), "background": sha256(background_path)},
        "attempts": [],
        "derived_at": _now(),
    }
    if save:
        save_mix_profile(output_dir, profile)
    return profile


def _decode_peak(path: Path, ffmpeg: str, sample_rate: int = 48000,
                 timeout: Optional[float] = 300.0) -> Dict[str, float]:
    process = subprocess.Popen(
        [ffmpeg, "-v", "error", "-nostdin", "-i", str(path), "-map", "0:a:0", "-ac", "2",
         "-ar", str(sample_rate), "-f", "f32le", "-"],
        stdout=subprocess.PIPE, stderr=subprocess.PIPE, stdin=subprocess.DEVNULL,
    )
    stderr_chunks: list[bytes] = []
    timed_out = threading.Event()

    def _drain_stderr() -> None:
        if process.stderr is None:
            return
        try:
            while True:
                chunk = process.stderr.read(65536)
                if not chunk:
                    break
                if sum(len(c) for c in stderr_chunks) < 65536:
                    stderr_chunks.append(chunk)
        except OSError:
            pass

    def _on_timeout() -> None:
        timed_out.set()
        try:
            process.kill()
        except OSError:
            pass

    err_thread = threading.Thread(target=_drain_stderr, daemon=True)
    err_thread.start()
    timer = threading.Timer(float(timeout), _on_timeout) if timeout is not None else None
    if timer is not None:
        timer.daemon = True
        timer.start()

    peak, over = 0.0, 0
    tail = b""
    try:
        while True:
            block = process.stdout.read(1 << 20)
            if not block:
                break
            data = tail + block
            rem = len(data) % 4
            if rem:
                tail, data = data[-rem:], data[:-rem]
            else:
                tail = b""
            if data:
                samples = np.frombuffer(data, dtype="<f4")
                peak = max(peak, float(np.max(np.abs(samples))))
                over += int(np.count_nonzero(np.abs(samples) > 1.0))
        code = process.wait()
    finally:
        if timer is not None:
            timer.cancel()
        if timed_out.is_set() and process.poll() is None:
            try:
                process.kill()
                process.wait(timeout=2)
            except OSError:
                pass
        err_thread.join(timeout=2)
        for pipe in (process.stdout, process.stderr):
            if pipe is not None:
                try:
                    pipe.close()
                except OSError:
                    pass

    if timed_out.is_set():
        raise RuntimeError(f"Audio decode peak verification timed out (>{timeout}s)")
    if tail:
        raise RuntimeError("Decoded audio sample stream misaligned")
    if code:
        err = b"".join(stderr_chunks).decode("utf8", errors="replace")
        raise RuntimeError(f"Audio decode failed: {err[-500:]}")
    return {"peak": peak, "samples_above_full_scale": over}


def render_preview(output_dir: Path, final: Path, total_sec: float,
                   cfg: Dict[str, Any], mix: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    render_cfg = (cfg.get("story") or {}).get("render") or {}
    draft_cfg = (cfg.get("story") or {}).get("draft") or {}
    options = mix or {}
    gain_db = float(options.get("gain_db", -6.0))
    limiter = float(options.get("limiter", 10 ** (mix_options(cfg)["ceiling_db"] / 20.0)))
    step_db = float(options.get("step_db", 1.0))
    attempts_allowed = max(1, int(options.get("max_attempts", 3)))
    paths = ffmpeg_paths(cfg)
    ffmpeg, ffprobe = paths["ffmpeg"], paths["ffprobe"]
    speed = check_speed(draft_cfg.get("playback_speed", 1.3))
    vocals_path, bg_path = _stems(output_dir)

    final.parent.mkdir(parents=True, exist_ok=True)
    part = final.with_name(final.stem + ".part.mp4")
    attempts: List[Dict[str, Any]] = []

    for attempt in range(1, attempts_allowed + 1):
        part.unlink(missing_ok=True)
        command = [
            ffmpeg, "-hide_banner", "-loglevel", "error", "-y", "-nostdin",
            "-i", str(output_dir / "picture.mp4"),
            "-i", str(vocals_path),
            "-i", str(bg_path),
            "-filter_complex",
            f"[1:a][2:a]amix=inputs=2:duration=first:normalize=0,"
            f"volume={gain_db}dB,atempo={speed},alimiter=limit={limiter}:level=disabled[a]",
            "-map", "0:v:0", "-map", "[a]", "-c:v", "copy",
            "-c:a", "aac", "-b:a", str(render_cfg.get("audio_bitrate", "192k")),
            "-ar", str(int(render_cfg.get("sample_rate", 48000))),
            "-t", f"{total_sec:.6f}", "-movflags", "+faststart", str(part),
        ]
        subprocess.run(command, check=True, stdin=subprocess.DEVNULL)

        probe = ffprobe_json(part, ffprobe)
        fps = _stream_fps(probe)
        tolerance = 1.0 / fps + 0.01
        actual = float(probe["format"]["duration"])
        if abs(actual - total_sec) > tolerance:
            part.unlink(missing_ok=True)
            raise RuntimeError(
                f"Rendered video duration {actual:.3f}s differs from planned {total_sec:.3f}s by "
                f"{abs(actual - total_sec) * fps:.2f} frames (> 1 frame)"
            )
        decode_rate = int(render_cfg.get("sample_rate", 48000))
        decoded = _decode_peak(part, ffmpeg, sample_rate=decode_rate)
        attempts.append({
            "attempt": attempt,
            "gain_db": round(gain_db, 3),
            "limiter": round(limiter, 4),
            "decoded_peak": round(decoded["peak"], 4),
            "samples_above_full_scale": decoded["samples_above_full_scale"],
        })
        if not decoded["samples_above_full_scale"] and decoded["peak"] <= decoded_peak_limit(limiter):
            return {
                "probe": probe,
                "duration_sec": actual,
                "duration_delta_sec": round(actual - total_sec, 6),
                "decoded": decoded,
                "part": part,
                "gain_db": round(gain_db, 3),
                "limiter": round(limiter, 4),
                "attempts": attempts,
            }
        if attempt == attempts_allowed:
            part.unlink(missing_ok=True)
            raise RuntimeError(
                f"Decoded audio still clips/exceeds limit after {len(attempts)} attempt(s): "
                f"peak={decoded['peak']:.4f}, over_samples={decoded['samples_above_full_scale']}"
            )
        gain_db = round(gain_db - step_db, 3)
        LOG.warning("Decoded peak %.4f exceeded limit; retrying at %.2f dB", decoded["peak"], gain_db)

    raise RuntimeError("Preview render did not produce output")


def write_evidence(output_dir: Path, final: Path, source_plan: Dict[str, Any],
                   assignments: Dict[str, Any], cfg: Dict[str, Any]) -> Dict[str, Optional[str]]:
    """Generate 3x3 keyframe contact sheet (frames.jpg) and optional timeline plot."""
    ffmpeg = ffmpeg_paths(cfg)["ffmpeg"]
    process_dir = Path(output_dir) / "process"
    process_dir.mkdir(parents=True, exist_ok=True)
    frames_jpg = process_dir / "frames.jpg"
    frames_jpg.unlink(missing_ok=True)
    subprocess.run(
        [ffmpeg, "-hide_banner", "-loglevel", "error", "-y", "-skip_frame", "nokey",
         "-i", str(final), "-vf", "fps=1/60,scale=480:-1,tile=3x3", "-frames:v", "1", str(frames_jpg)],
        check=False,
    )
    if not frames_jpg.is_file():
        subprocess.run(
            [ffmpeg, "-hide_banner", "-loglevel", "error", "-y", "-i", str(final),
             "-vf", "fps=1/60,scale=480:-1,tile=3x3", "-frames:v", "1", str(frames_jpg)],
            check=False,
        )
    if not frames_jpg.is_file():
        # Fallback for short videos (< 60s)
        subprocess.run(
            [ffmpeg, "-hide_banner", "-loglevel", "error", "-y", "-i", str(final),
             "-vf", "fps=1/5,scale=480:-1,tile=3x3", "-frames:v", "1", str(frames_jpg)],
            check=False,
        )

    timeline_png: Optional[str] = None
    try:
        import matplotlib
        matplotlib.use("Agg")
        import matplotlib.pyplot as plt

        plt.rcParams["axes.unicode_minus"] = False
        figure, axes = plt.subplots(2, 1, figsize=(14, 6))
        try:
            tmap = timeline_map.load(output_dir)
            if tmap:
                speed = float(tmap["speed"])
                rows = [(r["episode"], r["target_start_sec"], r["target_end_sec"] - r["target_start_sec"])
                        for r in tmap["segments"]]
                total_target = float(tmap["total_target_sec"])
            else:
                speed = check_speed(source_plan.get("speed", 1.3))
                rows = [(c["episode"], float(c.get("output_start_sec", 0.0)) / speed,
                         (float(c["source_out_sec"]) - float(c["source_in_sec"])) / speed)
                        for c in source_plan["clips"]]
                total_target = float(source_plan["total_sec"]) / speed
            for ep, left, width in rows:
                axes[0].barh(0, width, left=left, height=0.45)
                axes[0].text(left + 1.0 / speed, 0, f"Ep {ep}", va="center", color="white")
            axes[0].set(xlim=(0, max(total_target, 0.1)), yticks=[0], yticklabels=["Source"], title="Timeline Segments", xlabel="sec")

            names: List[str] = []
            for row in assignments["intervals"]:
                if row["track"] not in names:
                    names.append(row["track"])
            palette = ["#336699", "#50a09a", "#cd8a48", "#8a5a8a", "#b05050"]
            for row in assignments["intervals"]:
                idx = names.index(row["track"])
                axes[1].barh(idx, (row["end_ms"] - row["start_ms"]) / 1000.0 / speed,
                             left=row["start_ms"] / 1000.0 / speed, height=0.6,
                             color=palette[idx % len(palette)])
            axes[1].set(xlim=(0, max(total_target, 0.1)), yticks=list(range(len(names))),
                        yticklabels=names, title="Dialogue 3-Track Assignment", xlabel="sec")
            figure.tight_layout()
            out_png = process_dir / "timeline_tracks_actual.png"
            figure.savefig(out_png, dpi=150)
            timeline_png = str(out_png)
        finally:
            plt.close(figure)
    except Exception as exc:
        LOG.info("Skipping optional matplotlib timeline plot: %s", exc)

    return {
        "frames_jpg": str(frames_jpg) if frames_jpg.is_file() else None,
        "timeline_png": timeline_png,
    }


def render_output(
    output_dir: Path,
    source_plan: Dict[str, Any],
    assignments: Dict[str, Any],
    canvas: Dict[str, Any],
    cfg: Dict[str, Any],
    final: Path,
    extras: Dict[str, Any],
    *,
    signatures: Optional[Dict[str, str]] = None,
) -> Dict[str, Any]:
    """Render picture.mp4 + final story_NNN.mp4, verify decode peak, write mix_profile.json & status.json."""
    final = Path(final)
    output_dir = Path(output_dir)
    sigs = signatures or {}
    mix = dict(extras.get("mix") or derive_mix_profile(output_dir, cfg))
    draft_cfg = (cfg.get("story") or {}).get("draft") or {}
    speed = check_speed(source_plan.get("speed") or draft_cfg.get("playback_speed", 1.3))
    scale = check_scale(source_plan.get("picture_scale") or draft_cfg.get("picture_scale", 1.1))
    cfg_render = json.loads(json.dumps(cfg))
    cfg_render.setdefault("story", {}).setdefault("draft", {})["playback_speed"] = speed
    cfg_render["story"]["draft"]["picture_scale"] = scale

    planned_sec = float(source_plan["total_sec"]) / speed
    pic_sig = sigs.get("picture", "")
    if not (pic_sig and stage_state.ok(output_dir, "picture", pic_sig)):
        stage_state.begin(output_dir, "picture", signature=pic_sig)
        picture_clips = source_plan["clips"]
        if source_plan.get("merged_video") and Path(source_plan["merged_video"]).is_file():
            picture_clips = [{"video": source_plan["merged_video"], "source_in_sec": 0.0,
                              "source_out_sec": float(source_plan["total_sec"])}]
        render_picture(output_dir, picture_clips, cfg_render, target_sec=planned_sec)
        stage_state.record(output_dir, "picture", signature=pic_sig,
                           artifacts={"picture.mp4": output_dir / "picture.mp4"})

    prev_sig = sigs.get("preview", "")
    stage_state.begin(output_dir, "preview", signature=prev_sig)
    result = render_preview(output_dir, final, planned_sec, cfg_render, mix)
    part = result["part"]
    try:
        evidence = write_evidence(output_dir, part, source_plan, assignments, cfg_render)
    except Exception:
        part.unlink(missing_ok=True)
        raise
    if final.exists():
        final.unlink()
    part.replace(final)

    preview_gain = float(result["gain_db"])
    degraded = abs(preview_gain - float(mix["gain_db"])) > 1e-6
    if degraded:
        mix["degraded_gain_db"] = float(mix["gain_db"])
        mix["gain_db"] = preview_gain
    mix["limiter"] = float(result["limiter"])
    mix["attempts"] = result["attempts"]
    mix["degraded"] = degraded
    save_mix_profile(output_dir, {**mix, "final_gain_db": preview_gain, "verified_at": _now()})

    peak_unity_db = float(mix.get("peak_unity_db") if mix.get("peak_unity_db") is not None else -120.0)
    options = mix_options(cfg_render)
    mix_block = {
        "schema": mix.get("schema"),
        "gain_db": preview_gain,
        "limiter": float(result["limiter"]),
        "attempts": result["attempts"],
        "degraded": degraded,
        "peak_vocals_db": mix.get("peak_vocals_db"),
        "peak_background_db": mix.get("peak_background_db"),
        "peak_unity_db": peak_unity_db,
        "clamped": mix.get("clamped"),
        "config": {k: float(mix.get(k) if mix.get(k) is not None else options[k])
                   for k in ("target_peak_db", "ceiling_db", "min_gain_db")},
        "profile": "newfilm/mix_profile.json",
    }
    artifacts: Dict[str, Path] = {final.name: final}
    if evidence.get("frames_jpg") and Path(evidence["frames_jpg"]).is_file():
        artifacts["process/frames.jpg"] = Path(evidence["frames_jpg"])
    stage_state.record(output_dir, "preview", signature=prev_sig, artifacts=artifacts,
                       detail=f"gain {preview_gain:.2f}dB, attempts={len(result['attempts'])}")

    state = {
        "status": TECH_STATUS,
        "output_id": str(source_plan["output"]),
        "file": str(final.resolve()),
        "sha256": sha256(final),
        "picture_mp4": str((output_dir / "picture.mp4").resolve()),
        "duration_sec": result["duration_sec"],
        "duration_delta_sec": result["duration_delta_sec"],
        "canvas": canvas,
        "draft_mix_peak": round(10 ** ((peak_unity_db + preview_gain) / 20.0), 4),
        "draft_samples_above_full_scale": int(mix.get("measured_over_samples") or 0),
        "decoded_stereo_peak": round(result["decoded"]["peak"], 4),
        "decoded_samples_above_full_scale": result["decoded"]["samples_above_full_scale"],
        "mix": mix_block,
        "tracks": extras.get("tracks"),
        "voice": extras.get("voice"),
        "pipeline": extras.get("pipeline", "autocut_skill_v1"),
        "stage": "preview",
        "render_profile": render_profile(cfg_render),
        "signatures": sigs,
        "picture_scale": scale,
        "playback_speed": speed,
        "timeline": {
            "map": "timeline/timeline_map.json",
            "speed": speed,
            "total_target_sec": round(float(source_plan["total_sec"]) / speed, 6),
        },
        "evidence": evidence,
        "clips": [{
            "episode": c["episode"],
            "source_in_sec": c["source_in_sec"],
            "source_out_sec": c["source_out_sec"],
            "target_start_sec": c.get("target_start_sec"),
            "target_end_sec": c.get("target_end_sec"),
            "speed": c.get("speed", speed),
        } for c in source_plan["clips"]],
        "probe": result["probe"],
    }
    atomic_write_json(output_dir / "status.json", state)
    return state
