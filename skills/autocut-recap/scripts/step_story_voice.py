#!/usr/bin/env python
"""Measure untimed story narration with local TTS before committing any shot timeline."""
from __future__ import annotations

import argparse
import sys
from pathlib import Path

SCRIPTS_DIR = Path(__file__).resolve().parent
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

from lib.manju import emotion_preset_info
from lib.recap_core import ADAPTER_PATH, load_task, task_environment
from lib.runtime import (
    atomic_write_json, discover_cosyvoice_root, load_config, print_json_result,
    read_json, require_gpu_ready, run_isolated, sha256,
)
from lib.story_first import validate_story_script, write_voice_probe


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="Measure story-first narrator segments without cutting video")
    parser.add_argument("--task", required=True)
    parser.add_argument("--config", default=None)
    args = parser.parse_args(argv)
    task_path = Path(args.task).expanduser().resolve()
    data = load_task(task_path)
    if data.get("genre") != "manju":
        raise ValueError("故事先行配音测量仅用于 manju 模式")
    work_dir = task_path.parent
    cosy_root = discover_cosyvoice_root(str(data.get("cosyvoice_root") or ""))
    if cosy_root is None:
        raise RuntimeError("缺少本地 Fun-CosyVoice3 配音环境")
    available_emotions, preset_sha = emotion_preset_info(cosy_root)
    story = validate_story_script(work_dir, available_emotions=available_emotions)
    story_sha = sha256(work_dir / "story_script.json")
    task_sha = sha256(task_path)
    adapter_sha = sha256(ADAPTER_PATH)
    prior = read_json(work_dir / "story_voice_measurement.json") or {}
    if (prior.get("story_script_sha256") == story_sha and prior.get("task_sha256") == task_sha
            and prior.get("adapter_sha256") == adapter_sha
            and prior.get("emotion_presets_sha256") == preset_sha
            and all(Path(row.get("audio_path") or "").is_file()
                    and row.get("audio_sha256") == sha256(Path(row["audio_path"]))
                    for row in prior.get("segments") or [])
            and prior.get("segments")):
        print_json_result({"status": "reused", "story_voice_measurement": str(work_dir / "story_voice_measurement.json")})
        return 0

    probe_path = write_voice_probe(work_dir, story)
    cfg = load_config(args.config)
    require_gpu_ready(cfg)
    python = str(data.get("tts_python") or sys.executable)
    command = [
        python, str(ADAPTER_PATH), "voiceover.py", "--work-dir", str(work_dir),
        "--narration", str(probe_path), "--tts-provider", "index-tts",
    ]
    run_isolated(command, cwd=work_dir, env=task_environment(task_path, data), check=True)
    meta = read_json(work_dir / "tts_meta.json") or {}
    narrators = [unit for unit in story["units"] if unit["kind"] == "narration"]
    rows = meta.get("segments") or []
    if meta.get("failures") or len(rows) != len(narrators):
        raise RuntimeError("故事配音测量不完整；查看 tts_meta.json")
    by_index = {row.get("index"): row for row in rows}
    measured = []
    for i, unit in enumerate(narrators):
        row = by_index.get(i)
        if not row or float(row.get("audio_duration") or 0) <= 0:
            raise RuntimeError(f"故事单元 {unit['id']} 缺少实际配音时长")
        if unit["emotion"] != "neutral" and float(row["audio_duration"]) > 17.9:
            raise ValueError(f"故事单元 {unit['id']} 情绪配音超过 17.9 秒；请拆成短句后重新测量")
        measured.append({
            "story_unit_id": unit["id"],
            "narrative_beat_id": unit["narrative_beat_id"],
            "audio_duration": float(row["audio_duration"]),
            "audio_path": row["audio_path"],
            "audio_sha256": sha256(Path(row["audio_path"])),
        })
    result = {
        "schema": "autocut_recap_story_voice_measurement_v1",
        "story_script_sha256": story_sha,
        "task_sha256": task_sha,
        "adapter_sha256": adapter_sha,
        "emotion_presets_sha256": preset_sha,
        "segments": measured,
        "narration_total_sec": round(sum(row["audio_duration"] for row in measured), 3),
    }
    output = work_dir / "story_voice_measurement.json"
    atomic_write_json(output, result)
    print_json_result({"status": "measured", "narration_total_sec": result["narration_total_sec"], "story_voice_measurement": str(output)})
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
