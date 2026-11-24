"""Self-contained Shotcut 8-track MLT generator, frame-quantized verifier, and delivery builder."""
from __future__ import annotations

import json
import os
import subprocess
import xml.etree.ElementTree as ET
from datetime import datetime
from fractions import Fraction
from pathlib import Path
from typing import Any, Dict, Mapping, Optional

from lib import diarize_engine, render_engine, stage_state, timeline_map
from lib.planning import check_speed
from lib.runtime import atomic_write_json, read_json, sha256
from lib.srt_io import parse_srt_file

DISPLAY_SCHEMA = "shotcut-display-v1"
DISPLAY_FILE = "shotcut_display.json"


def _resolve_media(base: Path, files_map: Mapping[str, Any], key: str, fallback_rel: str) -> Path:
    raw = files_map.get(key) if isinstance(files_map, Mapping) else None
    if raw:
        cand = Path(str(raw))
        if not cand.is_absolute():
            cand = base / cand
        if cand.is_file():
            return cand
    return base / fallback_rel


def generate_mlt(output_dir: Path, mlt_path: Path, fps_val: Any, width: int, height: int) -> Dict[str, int]:
    """Generate an 8-track Shotcut .mlt project using timeline_map.json and track_assignments.json."""
    p = Path(output_dir).resolve()
    output = Path(mlt_path).resolve()
    if output.exists():
        raise RuntimeError(f"Refusing to overwrite existing MLT file: {output}")

    m = json.loads((p / "timeline" / "timeline_map.json").read_text(encoding="utf8"))
    a = json.loads((p / "timeline" / "track_assignments.json").read_text(encoding="utf8"))
    speed = check_speed(m["speed"])
    fps = Fraction(str(fps_val)).limit_denominator(1001)
    width, height = int(width), int(height)
    if fps <= 0 or width <= 0 or height <= 0:
        raise ValueError("Invalid video canvas parameters for MLT generation")

    files_map = m.get("files") or {}
    pic_path = _resolve_media(p, files_map, "picture", "picture.mp4")
    voc_path = _resolve_media(p, files_map, "shotcut_vocals", "audio/shotcut_vocals.wav")
    bg_path = _resolve_media(p, files_map, "shotcut_background", "audio/shotcut_background.wav")
    for f in (pic_path, voc_path, bg_path):
        if not f.is_file():
            raise FileNotFoundError(f"Missing media for Shotcut MLT: {f}")

    root = ET.Element("mlt", {
        "LC_NUMERIC": "C", "version": "7.41.0",
        "title": "Shotcut version 26.9.27", "producer": "main_bin",
    })
    ET.SubElement(root, "profile", {
        "description": "Shotcut",
        "width": str(width), "height": str(height),
        "progressive": "1",
        "sample_aspect_num": "1", "sample_aspect_den": "1",
        "display_aspect_num": str(width), "display_aspect_den": str(height),
        "frame_rate_num": str(fps.numerator), "frame_rate_den": str(fps.denominator),
        "colorspace": "709",
    })

    def prop(el: ET.Element, name: str, val: Any) -> None:
        ET.SubElement(el, "property", name=name).text = str(val)

    def frames(sec: float) -> int:
        return round(float(sec) * fps)

    def tc(frame_count: int) -> str:
        ms = round(max(0, frame_count) * 1000 / float(fps))
        h, ms = divmod(ms, 3_600_000)
        mi, ms = divmod(ms, 60_000)
        sec, ms = divmod(ms, 1000)
        return f"{h:02}:{mi:02}:{sec:02}.{ms:03}"

    total_frames = max(1, frames(m["total_target_sec"]))
    black = ET.SubElement(root, "producer", id="black")
    prop(black, "resource", "0")
    prop(black, "mlt_service", "color")
    bg = ET.SubElement(root, "playlist", id="background")
    ET.SubElement(bg, "entry", {"producer": "black", "in": tc(0), "out": tc(total_frames - 1)})

    def chain(cid: str, path: Path, is_video: bool) -> None:
        x = ET.SubElement(root, "chain", id=cid)
        prop(x, "resource", str(path).replace("\\", "/"))
        prop(x, "mlt_service", "avformat-novalidate")
        prop(x, "seekable", 1)
        prop(x, "video_index", 0 if is_video else -1)
        prop(x, "audio_index", -1 if is_video else 0)
        prop(x, "shotcut:caption", path.name)

    chain("picture", pic_path, True)
    chain("vocals", voc_path, False)
    chain("ambient", bg_path, False)

    main_bin = ET.SubElement(root, "playlist", id="main_bin")
    prop(main_bin, "xml_retain", 1)
    for media_id in ("picture", "vocals", "ambient"):
        ET.SubElement(main_bin, "entry", {"producer": media_id, "in": tc(0), "out": tc(total_frames - 1)})

    tracks = [
        ("picture", "video"),
        ("subtitle_protagonist_hidden", "video"),
        ("subtitle_supporting_hidden", "video"),
        ("subtitle_auxiliary_hidden", "video"),
        ("original_background", "audio"),
        ("dialogue_protagonist", "audio"),
        ("dialogue_supporting", "audio"),
        ("dialogue_auxiliary", "audio"),
    ]
    rows: Dict[str, list] = {n: [] for n, _ in tracks}
    for seg in m["segments"]:
        s = frames(seg["target_start_sec"])
        e = frames(seg["target_end_sec"])
        rows["picture"].append((s, e, "picture", s))
        rows["original_background"].append((s, e, "ambient", s))
    for interval in a["intervals"]:
        s = frames(interval["start_ms"] / (1000.0 * speed))
        e = frames(interval["end_ms"] / (1000.0 * speed))
        if e > s:
            rows[interval["track"]].append((s, e, "vocals", s))
    for c in m["cues"]:
        s = frames(c["target_start_sec"])
        e = frames(c["target_end_sec"])
        if e <= s:
            continue
        cid = "text" + str(c["index"])
        pr = ET.SubElement(root, "producer", id=cid)
        prop(pr, "resource", "#00000000")
        prop(pr, "mlt_service", "color")
        prop(pr, "mlt_image_format", "rgba")
        prop(pr, "shotcut:caption", c["text"])
        fl = ET.SubElement(pr, "filter")
        prop(fl, "mlt_service", "dynamictext")
        prop(fl, "shotcut:filter", "dynamicText")
        prop(fl, "argument", c["text"])
        prop(fl, "geometry", f"0 {int(height * 0.75)} {width} {int(height * 0.1)} 1")
        prop(fl, "opacity", "0")
        prop(fl, "family", "Microsoft YaHei")
        prop(fl, "size", 48)
        prop(fl, "fgcolour", "#ffffffff")
        rows[c["track"]].append((s, e, cid, 0))

    for i, (name, kind) in enumerate(tracks):
        pl = ET.SubElement(root, "playlist", id=f"track{i}")
        prop(pl, "shotcut:" + kind, 1)
        prop(pl, "shotcut:name", name)
        cursor = 0
        for s, e, cid, src in sorted(rows[name]):
            if s < cursor:
                src += cursor - s
                s = cursor
            if e <= s:
                continue
            if s > cursor:
                ET.SubElement(pl, "blank", length=tc(s - cursor))
            ET.SubElement(pl, "entry", {"producer": cid, "in": tc(src), "out": tc(src + e - s - 1)})
            cursor = e

    tr = ET.SubElement(root, "tractor", {"id": "tractor0", "in": tc(0), "out": tc(total_frames - 1)})
    prop(tr, "shotcut", 1)
    prop(tr, "shotcut:projectAudioChannels", 2)
    ET.SubElement(tr, "track", producer="background")
    for i, (name, kind) in enumerate(tracks):
        ET.SubElement(tr, "track", {"producer": f"track{i}", "hide": "audio" if kind == "video" else "video"})
        mix = ET.SubElement(tr, "transition")
        prop(mix, "a_track", 0)
        prop(mix, "b_track", i + 1)
        prop(mix, "mlt_service", "mix")
        prop(mix, "always_active", 1)
        prop(mix, "sum", 1)
        if kind == "video":
            t = ET.SubElement(tr, "transition")
            prop(t, "a_track", 0 if i == 0 else 1)
            prop(t, "b_track", i + 1)
            prop(t, "mlt_service", "frei0r.cairoblend")
            prop(t, "disable", 1 if i == 0 else 0)

    output.parent.mkdir(parents=True, exist_ok=True)
    ET.ElementTree(root).write(output, encoding="utf-8", xml_declaration=True)
    return {k: len(v) for k, v in rows.items()}


def verify_mlt_frame_mapping(output_dir: Path, mlt_path: Path, fps_val: Any) -> Dict[str, int]:
    """Strictly verify frame-quantized MLT track entries against timeline_map.json & track_assignments.json."""
    p = Path(output_dir)
    m = json.loads((p / "timeline" / "timeline_map.json").read_text(encoding="utf8"))
    a = json.loads((p / "timeline" / "track_assignments.json").read_text(encoding="utf8"))
    root = ET.parse(mlt_path).getroot()
    fps = float(Fraction(str(fps_val)).limit_denominator(1001))
    speed = float(m["speed"])

    def ft(t: str) -> int:
        h, mi, s = t.split(":")
        return round((int(h) * 3600 + int(mi) * 60 + float(s)) * fps)

    tracks = {
        x.find("property[@name='shotcut:name']").text: x
        for x in root.findall("playlist")
        if x.find("property[@name='shotcut:name']") is not None
    }
    actual: Dict[str, list] = {}
    for name, pl in tracks.items():
        cursor = 0
        seg = []
        for x in pl:
            if x.tag == "blank":
                cursor += ft(x.get("length"))
            elif x.tag == "entry":
                start = ft(x.get("in"))
                end = ft(x.get("out"))
                length = end - start + 1
                seg.append((cursor, cursor + length, x.get("producer"), start))
                cursor += length
        actual[name] = seg

    expected: Dict[str, list] = {n: [] for n in tracks}
    for x in m["segments"]:
        s = round(x["target_start_sec"] * fps)
        e = round(x["target_end_sec"] * fps)
        expected["picture"].append((s, e, "picture", s))
        expected["original_background"].append((s, e, "ambient", s))
    for x in a["intervals"]:
        s = round(x["start_ms"] * fps / (1000.0 * speed))
        e = round(x["end_ms"] * fps / (1000.0 * speed))
        if e > s:
            expected[x["track"]].append((s, e, "vocals", s))
    for x in m["cues"]:
        s = round(x["target_start_sec"] * fps)
        e = round(x["target_end_sec"] * fps)
        if e > s:
            expected[x["track"]].append((s, e, "text" + str(x["index"]), 0))

    counts: Dict[str, int] = {}
    for name in tracks:
        exp = sorted(expected[name])
        act = actual[name]
        if exp != act:
            first_diff = next(((x, y) for x, y in zip(exp, act) if x != y), None)
            raise RuntimeError(f"Shotcut MLT track mismatch on {name}: expected {len(exp)}, actual {len(act)}, diff={first_diff}")
        counts[name] = len(act)
    return counts


def _render_shotcut_stems(ffmpeg: str, vocals_src: Path, bg_src: Path,
                          vocals_dst: Path, bg_dst: Path,
                          gain_db: float, speed: float, sample_rate: int) -> None:
    vocals_dst.parent.mkdir(parents=True, exist_ok=True)
    bg_dst.parent.mkdir(parents=True, exist_ok=True)
    v_part = vocals_dst.with_suffix(".part.wav")
    b_part = bg_dst.with_suffix(".part.wav")
    v_part.unlink(missing_ok=True)
    b_part.unlink(missing_ok=True)
    filters = [f"volume={float(gain_db):.4f}dB"]
    if abs(speed - 1.0) > 1e-6:
        filters.append(f"atempo={speed:.6f}")
    chain = ",".join(filters)
    cmd = [
        ffmpeg, "-hide_banner", "-loglevel", "error", "-nostdin", "-y",
        "-i", str(vocals_src), "-i", str(bg_src),
        "-filter_complex", f"[0:a]{chain}[av];[1:a]{chain}[ab]",
        "-map", "[av]", "-ar", str(sample_rate), "-ac", "2", "-c:a", "pcm_s16le", str(v_part),
        "-map", "[ab]", "-ar", str(sample_rate), "-ac", "2", "-c:a", "pcm_s16le", str(b_part),
    ]
    try:
        subprocess.run(cmd, check=True)
        os.replace(v_part, vocals_dst)
        os.replace(b_part, bg_dst)
    finally:
        v_part.unlink(missing_ok=True)
        b_part.unlink(missing_ok=True)


def build_timeline_and_shotcut(
    cfg: Dict[str, Any],
    output_id: str,
    output_dir: Path,
    final_video: Path,
    source_plan: Dict[str, Any],
    assignments: Dict[str, Any],
    state: Dict[str, Any],
    canvas: Dict[str, Any],
    *,
    export_shotcut: bool = True,
) -> Dict[str, Any]:
    """Ensure timeline_map.json exists and optionally generate & verify 8-track Shotcut .mlt + shotcut_display.json."""
    oid = str(output_id)
    output_dir = Path(output_dir)
    final_video = Path(final_video)
    speed = check_speed(state.get("playback_speed") or source_plan.get("speed") or 1.3)
    gain_db = float((state.get("mix") or {})["gain_db"])

    files = source_plan.get("files") or {}
    vocals_src = Path(files["vocals"]) if files.get("vocals") else (output_dir / "audio" / "vocals.wav")
    bg_src = Path(files["background"]) if files.get("background") else (output_dir / "audio" / "background.wav")
    srt_src = Path(files["srt"]) if files.get("srt") else (output_dir / "subs" / "remapped.srt")

    # Ensure timeline_map.json
    tmap = timeline_map.load(output_dir)
    if not tmap or abs(float(tmap.get("speed") or 0) - speed) > 1e-6:
        cues = parse_srt_file(srt_src) if srt_src.is_file() else []
        total_src = float(source_plan.get("total_src_sec") or source_plan.get("total_sec") or 0.0)
        tmap = timeline_map.build_map(source_plan.get("clips") or [], cues, total_src, speed)
        timeline_map.assign_subtitles(tmap, assignments)
        if source_plan.get("merged_video"):
            tmap["picture_source"] = source_plan["merged_video"]
        tmap["canvas"] = canvas
        tmap["files"] = {
            "picture": str((output_dir / "picture.mp4").resolve()),
            "vocals": str(vocals_src.resolve()),
            "background": str(bg_src.resolve()),
            "shotcut_vocals": str((output_dir / "audio" / "shotcut_vocals.wav").resolve()),
            "shotcut_background": str((output_dir / "audio" / "shotcut_background.wav").resolve()),
        }
        timeline_map.dump(tmap, output_dir)

    if not export_shotcut:
        return {
            "timeline_map": str(timeline_map.map_path(output_dir).resolve()),
            "shotcut_project": None,
            "shotcut_display": None,
        }

    project = output_dir / f"shotcut_{oid}.mlt"
    record_path = output_dir / DISPLAY_FILE
    existing = read_json(record_path)
    if existing is not None:
        if (project.is_file() and final_video.is_file()
                and sha256(project) == existing.get("project_sha256")
                and sha256(final_video) == existing.get("video_sha256")):
            return {
                "timeline_map": str(timeline_map.map_path(output_dir).resolve()),
                "shotcut_project": str(project.resolve()),
                "shotcut_display": str(record_path.resolve()),
                "reused": True,
            }
        raise RuntimeError(f"Existing shotcut_display.json hash mismatch for output {oid}")

    ffmpeg = render_engine.ffmpeg_paths(cfg)["ffmpeg"]
    sample_rate = int(((cfg.get("story") or {}).get("render") or {}).get("sample_rate") or 48000)
    _render_shotcut_stems(
        ffmpeg, vocals_src, bg_src,
        output_dir / "audio" / "shotcut_vocals.wav",
        output_dir / "audio" / "shotcut_background.wav",
        gain_db, speed, sample_rate,
    )

    eff_canvas = canvas or source_plan.get("canvas") or state.get("canvas") or {}
    fps, width, height = eff_canvas.get("fps"), eff_canvas.get("width"), eff_canvas.get("height")
    if not (fps and width and height):
        raise ValueError(f"Missing valid canvas for output {oid}")

    part_mlt = output_dir / f"shotcut_{oid}.part.mlt"
    part_mlt.unlink(missing_ok=True)
    try:
        generate_mlt(output_dir, part_mlt, fps, int(width), int(height))
        track_counts = verify_mlt_frame_mapping(output_dir, part_mlt, fps)
        os.replace(part_mlt, project)
    finally:
        part_mlt.unlink(missing_ok=True)

    record = {
        "schema": DISPLAY_SCHEMA,
        "output": oid,
        "output_id": oid,
        "project": str(project.resolve()),
        "video": str(final_video.resolve()),
        "project_sha256": sha256(project),
        "video_sha256": sha256(final_video),
        "playback_speed": speed,
        "gain_db": gain_db,
        "track_counts": track_counts,
        "created_at": datetime.now().isoformat(timespec="seconds"),
    }
    atomic_write_json(record_path, record)
    stage_state.record(output_dir, "shotcut", signature="",
                       artifacts={project.name: project, DISPLAY_FILE: record_path},
                       detail="8-track MLT generated and frame-verified")
    return {
        "timeline_map": str(timeline_map.map_path(output_dir).resolve()),
        "shotcut_project": str(project.resolve()),
        "shotcut_display": str(record_path.resolve()),
        "track_counts": track_counts,
        "reused": False,
    }
