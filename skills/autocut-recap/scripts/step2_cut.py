#!/usr/bin/env python
"""Step 2: Validate Agent clip_plan.json, run upstream cut & shot_review, and emit Agent Takeover 2 narration brief."""
from __future__ import annotations

import argparse
import sys
from pathlib import Path

SCRIPTS_DIR = Path(__file__).resolve().parent
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

from lib.recap_core import (
    build_narration_brief,
    calibrate_voice,
    load_task,
    protected_audio,
    run_upstream_skill,
    validate_clip_plan,
)
from lib.runtime import load_config, print_json_result, read_json
from lib.manju import validate_manju_edit_plan, validate_manju_output_seconds, validate_manju_plan, validate_manju_target_minutes, validate_story_index


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(
        description="Step 2: Validate clip_plan.json, execute rough cut & shot_review, emit narration brief."
    )
    parser.add_argument("--task", required=True, help="Path to autocut_task.json")
    parser.add_argument("--config", default=None)
    args = parser.parse_args(argv)

    cfg = load_config(args.config)
    task_path = Path(args.task).expanduser().resolve()
    data = load_task(task_path)
    work_dir = task_path.parent

    # Enforce strict clip_plan contract (source_id + non-empty required_evidence.nodes audio)
    clip_plan = validate_clip_plan(work_dir)
    if data.get("genre") == "manju":
        validate_manju_target_minutes(data["target_minutes"])
        validate_story_index(work_dir, selected_source_ids={c["source_id"] for c in clip_plan["clips"]})
        validate_manju_plan(work_dir)
        story = read_json(work_dir / "recap_story_plan.json")
        validate_manju_edit_plan(clip_plan, narrative_beat_ids={b["id"] for b in story["narrative_beats"]})

    # Ensure voice calibration exists before narration writing
    voice_sample = calibrate_voice(task_path, cfg)

    # Run upstream cut.py + shot_review.py (stops at Pause Point 2 because narration.json doesn't exist yet)
    run_upstream_skill(task_path)

    validated = read_json(work_dir / "clip_plan_validated.json")
    if not validated:
        raise RuntimeError(f"上游粗剪未产出 clip_plan_validated.json：{work_dir}")
    if data.get("genre") == "manju":
        validate_manju_output_seconds(validated.get("total_duration"))
    framing = read_json(work_dir / "portrait_framing.json")
    if not framing or len(framing.get("decisions") or []) != len(validated.get("clips") or []):
        raise RuntimeError("逐镜头竖屏构图记录缺失或片段数不一致，不能继续写旁白")
    orig_windows = protected_audio(validated)
    if not orig_windows:
        raise RuntimeError("clip_plan_validated.json 中未保留任何必保原声窗口（required_evidence.nodes）")

    group_sec = float((cfg.get("recap") or {}).get("narration_group_window_sec", 90.0))
    brief_path = build_narration_brief(work_dir, group_window_sec=group_sec)

    print_json_result({
        "status": "needs_agent_narration",
        "step": "step2_cut",
        "title": data["title"],
        "genre": data.get("genre", "short_drama"),
        "task_dir": str(work_dir),
        "task_path": str(task_path),
        "edited_duration_sec": float(validated.get("total_duration") or 0),
        "clip_count": len(validated.get("clips") or []),
        "protected_audio_count": len(orig_windows),
        "voice_characters_per_second": voice_sample["characters_per_second"],
        "agent_brief_narration_path": str(brief_path),
        "expected_agent_output": str(work_dir / "narration.json"),
        "next_step": f"Write narration.json obeying protected_audio windows, then run: python scripts/step3_render.py --task \"{task_path}\"",
    })
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
