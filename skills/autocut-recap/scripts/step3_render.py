#!/usr/bin/env python
"""Step 3: Validate narration handoffs, synthesize Fun-CosyVoice3 voiceover, assemble final recap MP4 + 8-track Shotcut MLT."""
from __future__ import annotations

import argparse
import shutil
import sys
from pathlib import Path
from uuid import uuid4

SCRIPTS_DIR = Path(__file__).resolve().parent
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

from lib.recap_core import (
    load_task,
    protected_audio,
    run_upstream_skill,
    validate_original_handoffs,
)
from lib.runtime import (
    atomic_write_json,
    load_config,
    now_iso,
    print_json_result,
    read_json,
    require_gpu_ready,
    sanitize_title_dirname,
    sha256,
)
from lib.shotcut_recap import export_shotcut
from lib.stem_mix import remix_with_intact_bgm_and_ducked_vocals
from lib.manju import emotion_preset_info, manju_duration_advice, prepare_editorial_review, validate_manju_edit_plan, validate_manju_narration, validate_manju_output_seconds, validate_manju_plan, validate_manju_target_minutes, validate_manju_tts_output, validate_manju_voiceover_coverage, validate_story_index
from lib.story_first import validate_story_arrangement
from lib.optional_exports import export_jianying


def _find_rendered_mp4(raw_out_dir: Path) -> Path:
    mp4s = sorted(raw_out_dir.glob("*.mp4"), key=lambda p: p.stat().st_size, reverse=True)
    if not mp4s:
        raise FileNotFoundError(f"上游 assemble 未在 {raw_out_dir} 生成成片 MP4")
    return mp4s[0]


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(
        description="Step 3: Validate narration.json, run Fun-CosyVoice3 TTS + assemble + 8-track Shotcut MLT export."
    )
    parser.add_argument("--task", required=True, help="Path to autocut_task.json")
    parser.add_argument("--delivery-dir", default="", help="Optional final delivery directory (defaults to title-aligned delivery/)")
    parser.add_argument("--skip-shotcut", action="store_true", help="Skip 8-track Shotcut .mlt export")
    parser.add_argument("--bgm", default="", help="Optional external instrumental BGM file (.mp3/.wav/.flac) looped smoothly underneath")
    parser.add_argument("--remix-only", action="store_true", help="Reuse existing narration.wav & output.mp4 to remix audio only")
    parser.add_argument("--export-jianying", action="store_true", help="Also export an editable JianYing draft using the bundled exporter")
    parser.add_argument("--jianying-no-bundle-media", action="store_true", help="Reference source media in place instead of bundling it in the JianYing draft")
    parser.add_argument("--editorial-review", action="store_true", help="Create an optional human creative-review checklist; it remains pending until checked")
    parser.add_argument("--config", default=None)
    args = parser.parse_args(argv)

    cfg = load_config(args.config)
    task_path = Path(args.task).expanduser().resolve()
    data = load_task(task_path)
    work_dir = task_path.parent

    narration_path = work_dir / "narration.json"
    if not narration_path.is_file():
        raise FileNotFoundError(f"缺少 narration.json：{narration_path}。请先完成 Agent Takeover 2。")
    plan_validated = read_json(work_dir / "clip_plan_validated.json")
    if not plan_validated:
        raise FileNotFoundError(f"缺少 clip_plan_validated.json：{work_dir}。请先运行 step2_cut.py。")
    preflight_lock = read_json(work_dir / "preflight_lock.json")
    if data.get("genre") == "manju" and preflight_lock:
        if preflight_lock.get("clip_plan_sha256") != sha256(work_dir / "clip_plan.json"):
            raise ValueError("预排后镜头方案已变化；请先重新运行 step2_cut.py 的免渲染检查，再写解说")
        for key, filename in (
            ("story_script_sha256", "story_script.json"),
            ("story_voice_measurement_sha256", "story_voice_measurement.json"),
            ("narration_sha256", "narration.json"),
        ):
            if preflight_lock.get(key) and preflight_lock[key] != sha256(work_dir / filename):
                raise ValueError(f"{filename} 在预排后已变化；请重新运行免渲染编排检查")
        if not (work_dir / "edited_source.mp4").is_file() and preflight_lock.get("validated_plan_sha256") != sha256(work_dir / "clip_plan_validated.json"):
            raise ValueError("预排时间轴已变化；请先重新运行 step2_cut.py 的免渲染检查")
        if preflight_lock.get("story_script_sha256"):
            validate_story_arrangement(work_dir, plan_validated)
    if data.get("genre") == "manju":
        validate_manju_target_minutes(data["target_minutes"])
        authored_plan = read_json(work_dir / "clip_plan.json")
        validate_story_index(work_dir, selected_source_ids={c["source_id"] for c in authored_plan["clips"]})
        validate_manju_plan(work_dir)
        story = read_json(work_dir / "recap_story_plan.json")
        narrative_beat_ids = {b["id"] for b in story["narrative_beats"]}
        validate_manju_edit_plan(authored_plan, narrative_beat_ids=narrative_beat_ids)

    narration = read_json(narration_path)
    if not isinstance(narration, list) or not narration:
        raise ValueError("narration.json 必须是非空数组")
    emotion_preset_sha = None
    expressive_count = 0
    if data.get("genre") == "manju":
        from lib.runtime import discover_cosyvoice_root
        cosy_root = discover_cosyvoice_root(str(data.get("cosyvoice_root") or ""))
        if cosy_root is None:
            raise RuntimeError("漫剧情绪配音需要本地 Fun-CosyVoice3 引擎")
        available_emotions, emotion_preset_sha = emotion_preset_info(cosy_root)
        expressive_count = validate_manju_narration(narration, available_emotions=available_emotions, narrative_beat_ids=narrative_beat_ids)
    tol = float((cfg.get("recap") or {}).get("handoff_tolerance_sec", 0.001))
    validate_original_handoffs(narration, protected_audio(plan_validated), tolerance_sec=tol)

    safe_title = sanitize_title_dirname(data.get("title") or "") or "recap"
    if args.remix_only and (work_dir / "output.mp4").is_file() and (work_dir / "narration.wav").is_file():
        raw_mp4 = work_dir / "output.mp4"
    else:
        require_gpu_ready(cfg)
        raw_out_dir = work_dir / "_upstream_delivery" / uuid4().hex[:8]
        raw_out_dir.mkdir(parents=True, exist_ok=True)
        run_upstream_skill(task_path, output_dir=raw_out_dir)
        raw_mp4 = _find_rendered_mp4(raw_out_dir)

    narration_wav = work_dir / "narration.wav"
    if data.get("genre") == "manju" and (not narration_wav.is_file() or narration_wav.stat().st_size == 0):
        raise RuntimeError("漫剧模式必须生成非空的 narration.wav 配音音频")
    if data.get("genre") == "manju":
        validate_manju_tts_output(work_dir, narration, emotion_presets_sha256=emotion_preset_sha or "")
        validate_manju_voiceover_coverage(work_dir, float(plan_validated.get("total_duration") or 0))

    delivery_dir = (
        Path(args.delivery_dir).expanduser().resolve()
        if args.delivery_dir
        else (work_dir / "delivery" / f"{safe_title}-解说")
    )
    delivery_dir.mkdir(parents=True, exist_ok=True)

    final_mp4 = delivery_dir / f"{safe_title}-解说.mp4"
    mix_mode = str(((cfg.get("recap") or {}).get("audio_mix") or {}).get("mode") or "stem_duck")
    mix_info = None
    if mix_mode == "stem_duck":
        mix_info = remix_with_intact_bgm_and_ducked_vocals(
            work_dir=work_dir,
            input_video=raw_mp4,
            output_video=final_mp4,
            task_data=data,
            cfg=cfg,
            bgm_path=Path(args.bgm).expanduser().resolve() if args.bgm else None,
        )
    else:
        shutil.copy2(raw_mp4, final_mp4)

    shotcut_mlt = None
    if not args.skip_shotcut:
        shotcut_mlt = export_shotcut(work_dir, title=data.get("title") or "")

    jianying_draft = None
    if args.export_jianying:
        jianying_draft = export_jianying(
            work_dir / "timeline.json", delivery_dir,
            name=f"{safe_title}-剪映草稿", bundle_media=not args.jianying_no_bundle_media,
        )

    editorial_review = None
    final_video_sha256 = sha256(final_mp4)
    if args.editorial_review:
        editorial_review = prepare_editorial_review(work_dir, video_path=final_mp4, video_sha256=final_video_sha256)

    cover_dst = None
    if data.get("cover_image") and Path(data["cover_image"]).is_file():
        src_cov = Path(data["cover_image"])
        cover_dst = delivery_dir / src_cov.name
        if src_cov.resolve() != cover_dst.resolve():
            shutil.copy2(src_cov, cover_dst)

    final_qc = read_json(work_dir / "final_qc.json") or {}
    voice_binding = read_json(work_dir / "autocut_voice.json") or data.get("voice_binding") or {}
    timeline_doc = read_json(work_dir / "timeline.json") or {}
    if data.get("genre") == "manju":
        validate_manju_output_seconds(timeline_doc.get("duration"))

    manifest = {
        "schema": "autocut_recap_delivery_v1",
        "created_at": now_iso(),
        "title": data.get("title") or safe_title,
        "genre": data.get("genre", "short_drama"),
        "part_number": (read_json(work_dir / "story_script.json") or {}).get("part_number", 1) if data.get("genre") == "manju" else None,
        "series_code": data.get("series_code") or "",
        "task_dir": str(work_dir),
        "delivery_dir": str(delivery_dir),
        "source_manifest": data.get("manifest_path"),
        "cover_image": str(cover_dst.resolve()) if cover_dst else None,
        "voice": voice_binding,
        "narration_performance": {
            "mode": "local_segment_emotion" if data.get("genre") == "manju" else "stable_zero_shot",
            "expressive_segments": expressive_count,
            "emotion_presets_sha256": emotion_preset_sha,
        },
        "duration_advice": manju_duration_advice(float(timeline_doc.get("duration") or 0)) if data.get("genre") == "manju" else None,
        "audio_mix": mix_info,
        "video": {
            "path": str(final_mp4.resolve()),
            "sha256": final_video_sha256,
            "size_bytes": final_mp4.stat().st_size,
            "duration_sec": float(timeline_doc.get("duration") or 0),
            "canvas": timeline_doc.get("canvas"),
        },
        "files": {
            "task_json": str(task_path),
            "recap_story_plan_json": str((work_dir / "recap_story_plan.json").resolve()) if (work_dir / "recap_story_plan.json").is_file() else None,
            "visual_audio_board_json": str((work_dir / "visual_audio_board.json").resolve()) if (work_dir / "visual_audio_board.json").is_file() else None,
            "clip_plan_validated_json": str((work_dir / "clip_plan_validated.json").resolve()),
            "narration_json": str(narration_path.resolve()),
            "story_index_json": str((work_dir / "story_index.json").resolve()) if (work_dir / "story_index.json").is_file() else None,
            "story_script_json": str((work_dir / "story_script.json").resolve()) if (work_dir / "story_script.json").is_file() else None,
            "story_voice_measurement_json": str((work_dir / "story_voice_measurement.json").resolve()) if (work_dir / "story_voice_measurement.json").is_file() else None,
            "narration_wav": str(narration_wav.resolve()) if narration_wav.is_file() else None,
            "subtitle_srt": str((work_dir / "subtitles.srt").resolve()) if (work_dir / "subtitles.srt").is_file() else None,
            "subtitle_ass": str((work_dir / "subtitles.ass").resolve()) if (work_dir / "subtitles.ass").is_file() else None,
            "timeline_json": str((work_dir / "timeline.json").resolve()) if (work_dir / "timeline.json").is_file() else None,
            "final_qc_json": str((work_dir / "final_qc.json").resolve()) if (work_dir / "final_qc.json").is_file() else None,
            "audible_source_evidence_json": str((work_dir / "autocut_audible_source_evidence.json").resolve()) if (work_dir / "autocut_audible_source_evidence.json").is_file() else None,
            "shotcut_mlt": str(shotcut_mlt.resolve()) if shotcut_mlt else None,
            "jianying_draft": str(jianying_draft.resolve()) if jianying_draft else None,
            "editorial_review_json": str(editorial_review.resolve()) if editorial_review else None,
        },
        "editorial_review_status": "pending" if editorial_review else None,
        "final_qc": final_qc,
    }
    manifest_path = delivery_dir / "recap_delivery_manifest.json"
    atomic_write_json(manifest_path, manifest)

    print_json_result({
        "status": "ok",
        "step": "step3_render",
        "title": manifest["title"],
        "delivery_dir": str(delivery_dir),
        "recap_delivery_manifest_path": str(manifest_path.resolve()),
        "video_path": manifest["video"]["path"],
        "duration_sec": manifest["video"]["duration_sec"],
        "shotcut_mlt": manifest["files"]["shotcut_mlt"],
        "jianying_draft": manifest["files"]["jianying_draft"],
        "editorial_review_status": manifest["editorial_review_status"],
        "voice_id": voice_binding.get("voice_id"),
    })
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
