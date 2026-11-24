#!/usr/bin/env python
"""Step 5: Render final MP4s (with peak-safe mix + decode verify), build timeline_map & Shotcut 8-track MLT, and write complete delivery manifests."""
from __future__ import annotations

import argparse
import json
import logging
import shutil
import sys
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List

SCRIPTS_DIR = Path(__file__).resolve().parent
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

from lib import diarize_engine, render_engine, series_store, shotcut_export
from lib.planning import check_scale, check_speed
from lib.runtime import (
    atomic_write_json,
    default_delivery_dir,
    job_id_for,
    load_config,
    print_json_result,
    read_json,
    series_code_for,
    sha256,
    stamp,
)

LOG = logging.getLogger("autocut_skill.step5")


def _sliced_output(output: Dict[str, Any], output_dir: Path) -> Dict[str, Any]:
    path = Path(output_dir) / "timeline" / "global_mapping.json"
    if not path.is_file():
        return output
    mapping = read_json(path) or {}
    clips = mapping.get("source_clips")
    if not clips or clips == output["clips"]:
        return output
    fps = float(mapping["fps"])
    first, last = int(mapping["global_start_frame"]), int(mapping["global_end_frame"])
    duration = (last - first) / fps
    ratio = float(output.get("playback_sec") or 0) / float(output["duration_sec"])
    res = {**output, "clips": clips, "start_sec": round(first / fps, 6),
           "end_sec": round(last / fps, 6), "duration_sec": round(duration, 6), "cut_adjusted": True}
    if ratio:
        res["playback_sec"] = round(duration * ratio, 6)
    return res


def _is_render_reusable(output_dir: Path, final: Path, oid: str, cfg: Dict[str, Any], speed: float) -> bool:
    state = read_json(output_dir / "status.json")
    if not state or not final.is_file():
        return False
    if state.get("status") != render_engine.TECH_STATUS:
        return False
    if str(state.get("output_id")) != oid:
        return False
    if str(state.get("render_profile") or "") != render_engine.render_profile(cfg):
        return False
    if state.get("playback_speed") is None or abs(float(state["playback_speed"]) - speed) > 1e-6:
        return False
    return state.get("sha256") == sha256(final)


def main(argv=None) -> int:
    logging.basicConfig(level=logging.INFO, stream=sys.stderr, format="%(asctime)s %(levelname)s %(message)s")
    parser = argparse.ArgumentParser(description="Step 5: Render final MP4s, Shotcut 8-track MLTs, and full delivery manifests.")
    parser.add_argument("--input-dir", required=True, help="Source drama directory")
    parser.add_argument("--work-root", required=True, help="Workspace root directory")
    parser.add_argument("--job-id", default="", help="Optional job_id")
    parser.add_argument("--series-root", default="", help="Optional series registry root (default: <work-root>/_series)")
    parser.add_argument("--delivery-dir", default="", help="Output delivery directory (default: <work_dir>/delivery)")
    parser.add_argument("--max-output", type=int, default=0, help="Max new outputs to render in this run (0 = all)")
    parser.add_argument("--outputs", default="", help="Optional comma-separated output IDs to render (e.g. 001,002)")
    parser.add_argument("--skip-shotcut", action="store_true", help="Skip generating 8-track Shotcut .mlt projects")
    parser.add_argument("--codec", default="", choices=("", "h264_nvenc", "libx264"))
    parser.add_argument("--config", default=None)
    parser.add_argument("--models-dir", default=None)
    args = parser.parse_args(argv)

    cfg = load_config(args.config, models_dir=args.models_dir)
    if args.codec:
        cfg["story"]["render"]["codec"] = args.codec

    source_dir = Path(args.input_dir).expanduser().resolve()
    work_root = Path(args.work_root).expanduser().resolve()
    job_id = args.job_id.strip() or job_id_for(source_dir)
    work_dir = work_root / job_id
    series_root = Path(args.series_root).expanduser().resolve() if args.series_root else (work_root / "_series")
    series_info = series_store.inspect(series_root, source_dir)
    delivery_dir = (
        Path(args.delivery_dir).expanduser().resolve()
        if args.delivery_dir
        else default_delivery_dir(work_root, work_dir, series_info, source_dir)
    )
    delivery_dir.mkdir(parents=True, exist_ok=True)

    workspace = work_dir / "main_new"
    mapping_manifest = read_json(workspace / "result.json")
    plan_doc = read_json(workspace / "timeline" / "frozen_plan.json") or read_json(work_dir / "timeline" / "plan.json")
    if not mapping_manifest or mapping_manifest.get("status") != "mapped" or not plan_doc:
        raise RuntimeError("Missing Step 4 result.json or plan.json; run step4_analyze.py first")

    run_params = plan_doc["run_params"]
    speed = check_speed(run_params["playback_speed"])
    scale = check_scale(run_params["picture_scale"])
    cfg["story"]["draft"]["playback_speed"] = speed
    cfg["story"]["draft"]["picture_scale"] = scale
    canvas = plan_doc["canvas"]

    selected_ids = None
    if args.outputs.strip():
        selected_ids = {part.strip().zfill(3) for part in args.outputs.split(",") if part.strip()}

    # Copy adopted series cover into delivery_dir if present
    cover_delivery_path = None
    cover_record_delivery_path = None
    if series_info.get("cover_ready") and series_info.get("cover"):
        src_cover = Path(series_info["cover"])
        if src_cover.is_file():
            dst_cover = delivery_dir / src_cover.name
            if src_cover.resolve() != dst_cover.resolve():
                shutil.copy2(src_cover, dst_cover)
            cover_delivery_path = str(dst_cover.resolve())
            src_json = src_cover.with_suffix(".json")
            if src_json.is_file():
                dst_json = delivery_dir / src_json.name
                if src_json.resolve() != dst_json.resolve():
                    shutil.copy2(src_json, dst_json)
                cover_record_delivery_path = str(dst_json.resolve())

    delivered_rows: List[Dict[str, Any]] = []
    manifest_outputs: List[Dict[str, Any]] = []
    rendered_new = 0
    failed_output = None

    for raw_output in plan_doc["outputs"]:
        oid = str(raw_output["id"])
        if selected_ids is not None and oid not in selected_ids:
            continue
        output_dir = workspace / f"output_{oid}"
        final_video = delivery_dir / f"story_{oid}.mp4"
        output = _sliced_output(raw_output, output_dir)

        source_plan = read_json(output_dir / "timeline" / "source_plan.json")
        assignments = read_json(output_dir / "timeline" / "track_assignments.json")
        if not source_plan or not assignments:
            raise RuntimeError(f"Missing source_plan.json or track_assignments.json in {output_dir}")

        reused = _is_render_reusable(output_dir, final_video, oid, cfg, speed)
        if not reused:
            if args.max_output > 0 and rendered_new >= args.max_output:
                continue
            rendered_new += 1
            mix = render_engine.derive_mix_profile(output_dir, cfg, save=True)
            tracks = {name: 0 for name in diarize_engine.TRACK_NAMES}
            tracks["picture"] = len(source_plan.get("clips") or [])
            tracks["original_background"] = len(source_plan.get("clips") or [])
            for interval in assignments.get("intervals") or []:
                tname = str(interval.get("track") or "")
                if tname in tracks:
                    tracks[tname] += 1
            state = render_engine.render_output(
                output_dir,
                source_plan,
                assignments,
                canvas,
                cfg,
                final_video,
                {
                    "tracks": tracks,
                    "voice": {
                        "overlaps": len(assignments.get("overlaps") or []),
                        "review_cues": len(assignments.get("reviews") or []),
                    },
                    "pipeline": "autocut_skill_shotcut" if not args.skip_shotcut else "autocut_skill_render",
                    "mix": mix,
                },
            )
        else:
            state = read_json(output_dir / "status.json")

        sc_info = shotcut_export.build_timeline_and_shotcut(
            cfg, oid, output_dir, final_video, source_plan, assignments, state, canvas,
            export_shotcut=not args.skip_shotcut,
        )

        delivered_rows.append({
            "output": oid,
            "video": str(final_video.resolve()),
            "project": sc_info["shotcut_project"],
            "reused": reused,
            "status": state["status"],
        })
        manifest_outputs.append({
            "output_id": oid,
            "episodes": [int(c["episode"]) for c in output["clips"]],
            "episode_count": len(output["clips"]),
            "cut_adjusted": bool(output.get("cut_adjusted", False)),
            "needs_review": bool(output.get("needs_review", False)),
            "video": {
                "path": str(final_video.resolve()),
                "sha256": state["sha256"],
                "size_bytes": final_video.stat().st_size,
                "duration_sec": state["duration_sec"],
                "duration_delta_sec": state.get("duration_delta_sec"),
                "render_profile": state["render_profile"],
                "canvas": canvas,
                "playback_speed": state["playback_speed"],
                "picture_scale": state["picture_scale"],
            },
            "audio_mix": {
                "gain_db": state["mix"]["gain_db"],
                "limiter": state["mix"]["limiter"],
                "degraded": state["mix"]["degraded"],
                "decoded_stereo_peak": state["decoded_stereo_peak"],
                "decoded_samples_above_full_scale": state["decoded_samples_above_full_scale"],
                "mix_profile_json": str((output_dir / "newfilm" / "mix_profile.json").resolve()),
            },
            "files": {
                "output_dir": str(output_dir.resolve()),
                "status_json": str((output_dir / "status.json").resolve()),
                "stages_json": str((output_dir / "stages.json").resolve()),
                "source_plan_json": str((output_dir / "timeline" / "source_plan.json").resolve()),
                "global_mapping_json": str((output_dir / "timeline" / "global_mapping.json").resolve()),
                "speakers_raw_json": str((output_dir / "timeline" / "speakers_raw.json").resolve()),
                "track_assignments_json": str((output_dir / "timeline" / "track_assignments.json").resolve()),
                "timeline_map_json": sc_info["timeline_map"],
                "subtitle_srt": str((output_dir / "subs" / "remapped.srt").resolve()),
                "vocals_wav": str((output_dir / "audio" / "vocals.wav").resolve()),
                "background_wav": str((output_dir / "audio" / "background.wav").resolve()),
                "picture_mp4": str((output_dir / "picture.mp4").resolve()),
                "shotcut_mlt": sc_info["shotcut_project"],
                "shotcut_display_json": sc_info["shotcut_display"],
                "evidence_frames_jpg": (state.get("evidence") or {}).get("frames_jpg"),
                "evidence_timeline_png": (state.get("evidence") or {}).get("timeline_png"),
            },
        })

    planned_ids = [str(o["id"]) for o in plan_doc["outputs"]]
    done_ids = {row["output_id"] for row in manifest_outputs}
    incomplete = [oid for oid in planned_ids if oid not in done_ids]
    all_done = not incomplete and failed_output is None

    batch_status = stamp({
        "schema": "batch_v1",
        "job_id": job_id,
        "pipeline": "shotcut" if not args.skip_shotcut else "render",
        "status": render_engine.TECH_STATUS if all_done else "incomplete",
        "deliverable": all_done,
        "outputs_planned": len(planned_ids),
        "outputs_ok": len(done_ids),
        "incomplete": incomplete,
        "failed_output": failed_output,
        "updated_at": datetime.now().isoformat(timespec="seconds"),
    }, source_dir)
    batch_status_path = work_dir / "batch_status.json"
    atomic_write_json(batch_status_path, batch_status)

    delivery_result = stamp({
        "schema": "delivery_result_v1",
        "job_id": job_id,
        "delivery_dir": str(delivery_dir),
        "outputs": delivered_rows,
        "updated_at": datetime.now().isoformat(timespec="seconds"),
    }, source_dir)
    delivery_result_path = workspace / "delivery_result.json"
    atomic_write_json(delivery_result_path, delivery_result)

    delivery_manifest = stamp({
        "schema": "autocut_delivery_v1",
        "created_at": datetime.now().isoformat(timespec="seconds"),
        "job_id": job_id,
        "series_code": series_code_for(source_dir),
        "source_dir": str(source_dir),
        "work_dir": str(work_dir),
        "delivery_dir": str(delivery_dir),
        "series": {
            "title": series_info.get("title") or "",
            "title_revision": series_info.get("title_revision") or 0,
            "record_json": series_info.get("record_path"),
            "cover_image": cover_delivery_path or series_info.get("cover") or None,
            "cover_record_json": cover_record_delivery_path,
            "cover_deviation": series_info.get("cover_deviation"),
        },
        "plan": {
            "plan_json": str((work_dir / "timeline" / "plan.json").resolve()),
            "frozen_plan_json": str((workspace / "timeline" / "frozen_plan.json").resolve()),
            "sources_json": str((work_dir / "timeline" / "sources.json").resolve()),
            "opening": plan_doc.get("opening"),
            "canvas": canvas,
            "run_params": run_params,
            "grouping_relaxed": plan_doc.get("grouping_relaxed"),
        },
        "batch_status": batch_status,
        "batch_status_json": str(batch_status_path.resolve()),
        "delivery_result_json": str(delivery_result_path.resolve()),
        "outputs": manifest_outputs,
    }, source_dir)
    manifest_path = delivery_dir / "delivery_manifest.json"
    atomic_write_json(manifest_path, delivery_manifest)

    print_json_result({
        "status": "ok" if all_done else "partial",
        "step": "step5_render",
        "job_id": job_id,
        "delivery_dir": str(delivery_dir),
        "delivery_manifest_path": str(manifest_path.resolve()),
        "batch_status_path": str(batch_status_path.resolve()),
        "outputs_planned": len(planned_ids),
        "outputs_rendered": len(manifest_outputs),
        "incomplete": incomplete,
        "cover_image": cover_delivery_path,
        "videos": [{"output_id": o["output_id"], "path": o["video"]["path"],
                    "duration_sec": o["video"]["duration_sec"],
                    "shotcut_mlt": o["files"]["shotcut_mlt"]} for o in manifest_outputs],
    })
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
