#!/usr/bin/env python
"""Step 1: Initialize title-aligned recap task, run local understanding, calibrate voice speed, emit clip brief."""
from __future__ import annotations

import argparse
import sys
from pathlib import Path

SCRIPTS_DIR = Path(__file__).resolve().parent
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

from lib.recap_core import (
    build_clip_brief,
    calibrate_voice,
    create_task,
    discover_sources_from_dir,
    discover_sources_from_manifest,
    load_task,
    run_upstream_skill,
)
from lib.runtime import load_config, print_json_result


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(
        description="Step 1: Init title-aligned recap task, analyze locally, calibrate voice, emit Agent Takeover 1 brief."
    )
    src_group = parser.add_mutually_exclusive_group(required=True)
    src_group.add_argument("--manifest", default="", help="Path to autocut-story delivery_manifest.json (recommended)")
    src_group.add_argument("--media-dir", default="", help="Directory containing story_NNN.mp4 files")
    src_group.add_argument("--task", default="", help="Resume an existing autocut_task.json")

    parser.add_argument("--work-root", default="", help="Workspace root for new title-aligned recap task dir")
    parser.add_argument("--outputs", default="", help="Optional comma-separated output IDs from manifest (e.g. 001,002)")
    parser.add_argument("--batch-work", default="", help="Optional batch work dir when using --media-dir")
    parser.add_argument("--start", type=int, default=None, help="Optional start story number when using --media-dir")
    parser.add_argument("--end", type=int, default=None, help="Optional end story number when using --media-dir")
    parser.add_argument("--title", default="", help="Optional explicit series title override (defaults to manifest series.title)")
    parser.add_argument("--target-minutes", type=float, default=None, help="Target recap duration in minutes (manju default: 3.25; standard default: 12.0)")
    parser.add_argument("--voice", default="", help="Voice ID or unique prefix (default: USER_初见玫瑰_参考人声_20261203)")
    parser.add_argument("--genre", choices=["short_drama", "manju"], default=None, help="Optional animated-drama creative mode; default short_drama")
    parser.add_argument("--skip-calibrate", action="store_true", help="Skip voice speech-rate calibration in Step 1")
    parser.add_argument("--config", default=None)
    args = parser.parse_args(argv)

    cfg = load_config(args.config)

    if args.task:
        task_path = Path(args.task).expanduser().resolve()
        data = load_task(task_path)
        if args.genre and args.genre != data.get("genre", "short_drama"):
            raise ValueError("续跑不能切换题材模式，请创建新任务")
    else:
        if not args.work_root:
            parser.error("--work-root is required when creating a new task")
        if args.manifest:
            outputs_filter = [x.strip() for x in args.outputs.split(",") if x.strip()] if args.outputs else None
            sources_info = discover_sources_from_manifest(Path(args.manifest), outputs_filter=outputs_filter)
        else:
            sources_info = discover_sources_from_dir(
                Path(args.media_dir),
                batch_work=Path(args.batch_work) if args.batch_work else None,
                start=args.start,
                end=args.end,
            )
        default_minutes = (cfg["recap"].get("manju_target_minutes", 3.25) if args.genre == "manju"
                           else cfg["recap"].get("target_minutes", 12.0))
        target_minutes = args.target_minutes if args.target_minutes is not None else float(default_minutes)
        task_path = create_task(
            work_root=Path(args.work_root),
            sources_info=sources_info,
            target_minutes=target_minutes,
            voice=args.voice or str(cfg["recap"].get("default_voice", "")),
            cfg=cfg,
            title_override=args.title,
            genre=args.genre or "short_drama",
        )
        data = load_task(task_path)

    work_dir = task_path.parent
    manifest_path = work_dir / "multi_source_manifest.json"
    understanding_done = False
    if manifest_path.is_file():
        from lib.runtime import read_json
        mdoc = read_json(manifest_path) or {}
        srcs = mdoc.get("sources") or []
        understanding_done = bool(srcs) and all(
            (work_dir / s["source_work_dir"] / "asr_result.json").is_file()
            and (work_dir / s["source_work_dir"] / "silence_periods.json").is_file()
            for s in srcs
        )
    if not understanding_done:
        run_upstream_skill(task_path)

    voice_sample = None
    if not args.skip_calibrate:
        voice_sample = calibrate_voice(task_path, cfg)

    brief_path = build_clip_brief(work_dir)
    print_json_result({
        "status": "needs_agent_clip_plan",
        "step": "step1_init",
        "title": data["title"],
        "genre": data.get("genre", "short_drama"),
        "task_dir": str(work_dir),
        "task_path": str(task_path),
        "source_count": len(data["sources"]),
        "target_minutes": data["target_minutes"],
        "voice": data["voice"],
        "voice_calibration": voice_sample,
        "agent_brief_clips_path": str(brief_path),
        "expected_agent_outputs": {
            "recap_story_plan_json": str(work_dir / "recap_story_plan.json"),
            "visual_audio_board_json": str(work_dir / "visual_audio_board.json"),
            "clip_plan_json": str(work_dir / "clip_plan.json"),
        },
        "next_step": f"Write recap_story_plan.json, visual_audio_board.json, clip_plan.json, then run: python scripts/step2_cut.py --task \"{task_path}\"",
    })
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
