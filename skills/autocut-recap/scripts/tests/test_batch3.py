#!/usr/bin/env python
"""Batch-3 self checks: Step 4 serialization, Step 5 coverage and idempotent commit.

Run:  python scripts/tests/test_batch3.py
No GPU/network is used. A tiny PCM WAV and local ffmpeg are used for SAD verification.
"""
from __future__ import annotations

import copy
import subprocess
import sys
import tempfile
import wave
from pathlib import Path
from typing import Sequence

SCRIPTS_DIR = Path(__file__).resolve().parents[1]
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

import step2_cut
import step4_render
import step5_finalize
import test_batch2
from lib import alignment as alignment_lib
from lib.fp import atomic_write_yaml, canonical_json_sha256
from lib.render_graph import (
    _bgm_segments, _hard_subtitle_chain, _window_margins, build_render_graph,
    write_filter_script, write_final_ass,
)
from lib.runtime import load_config, sha256

PASS = 0
FAIL = 0


def check(name: str, condition: bool, detail: str = "") -> None:
    global PASS, FAIL
    if condition:
        PASS += 1
        print(f"  PASS {name}")
    else:
        FAIL += 1
        print(f"  FAIL {name} {detail}")


def make_tone_wav(path: Path, seconds: float = 2.0) -> None:
    import math
    import struct

    rate = 24000
    with wave.open(str(path), "wb") as handle:
        handle.setnchannels(1)
        handle.setsampwidth(2)
        handle.setframerate(rate)
        frames = []
        for index in range(int(rate * seconds)):
            value = int(12000 * math.sin(2 * math.pi * 220 * index / rate))
            frames.append(struct.pack("<h", value))
        handle.writeframes(b"".join(frames))


def timeline_fixture(authoring_fp: str, materials_fp: str, rules: dict, plan_fp: str = "") -> dict:
    plan = {
        "schema_version": 1,
        "series_id": "SERIES001",
        "task_id": "RECAP001",
        "revision": 1,
        "inputs": {
            "authoring_fingerprint": authoring_fp,
            "selected_materials_fingerprint": materials_fp,
            "runtime_fingerprint": "runtime-fp",
            "rules_fingerprint": canonical_json_sha256(rules),
        },
        "output": {"width": 1080, "height": 1920, "fps": 30, "duration_sec": 2.0},
        "video_segments": [{
            "segment_id": "V001", "unit_id": "U001", "slot_id": "SLOT001",
            "source_id": "SRC001", "source_sha256": "sha",
            "source_range_sec": [0.0, 2.0], "output_range_sec": [0.0, 2.0],
            "playback_rate": 1.0,
            "composition": {"coordinate_space": "source_display_pixels",
                            "crop_rect_px": [0, 0, 1080, 1920], "fit": "scale"},
            "hard_subtitle_mask": {"enabled": False}, "preserved_evidence_ids": [],
        }],
        "narration_segments": [],
        "source_audio": {"default_gain": 0.0, "windows": []},
        "bgm": {"path": None, "sha256": None, "gain_envelope": []},
        "subtitles": {
            "style": {"font": "Microsoft YaHei", "font_size_px": 48,
                      "bottom_margin_px": 100, "color": "#FFFFFF",
                      "outline_color": "#000000", "outline_width_px": 2},
            "final_cues": [{"kind": "narration", "unit_id": "U001",
                            "output_range_sec": [0.1, 1.2], "text": "测试字幕", "cue_id": "SUB001"}],
            "fingerprint": "cues-fp",
            "alignment": {},
        },
        "coverage": {"video_duration_sec": 2.0, "narration_speaking_duration_sec": 2.0,
                     "ratio": 1.0, "operator": "gt", "threshold": 0.7, "passed": True},
    }
    fingerprint = plan_fp or canonical_json_sha256(step2_cut.strip_plan_exclusions(plan))
    plan["status"] = "locked"
    plan["preview"] = {"content_review": {"status": "passed", "reviewed_plan_fingerprint": fingerprint}}
    plan["lock"] = {"plan_fingerprint": fingerprint, "locked_at": "2026-12-08T00:00:00"}
    return plan


def workspace_fixture(tmp: Path) -> tuple[Path, Path, dict, dict, dict]:
    series_dir = tmp
    task_dir = series_dir / "RECAP001"
    revision_dir = task_dir / "revisions" / "r0001"
    revision_dir.mkdir(parents=True, exist_ok=True)
    authoring = test_batch2.authoring_fixture()
    materials = test_batch2.materials_fixture()
    source = series_dir / "dummy.mp4"
    source.write_bytes(b"dummy-source-bytes")
    materials["sources"][0]["path"] = str(source)
    materials["sources"][0]["sha256"] = sha256(source)
    atomic_write_yaml(series_dir / "materials.yaml", materials)
    atomic_write_yaml(revision_dir / "authoring.yaml", authoring)

    rules = {
        "narration": {"coverage_threshold": 0.7, "coverage_operator": "gt"},
        "output": {"burn_subtitles": True},
    }
    state = {
        "series_id": "SERIES001", "task_id": "RECAP001", "status": "running",
        "current_revision": 1,
        "runtime_snapshot": {"fingerprint": "runtime-fp"},
        "rules_snapshot": rules,
        "sources": [{"source_id": "SRC001", "path": str(source), "sha256": sha256(source)}],
        "revisions": [{"revision": 1, "directory": "revisions/r0001", "status": "locked"}],
    }
    atomic_write_yaml(task_dir / "task.yaml", state)
    (task_dir / "autocut_task.json").write_text("{}", encoding="utf-8")
    return task_dir, revision_dir, state, authoring, materials


def srt_serialization(tmp: Path) -> None:
    cues = [
        {"output_range_sec": [1.2345, 2.3456], "text": "第一句"},
        {"output_range_sec": [3.0, 4.876], "text": "第二句"},
    ]
    path = tmp / "test.srt"
    step4_render.write_srt(cues, path)
    parsed = step4_render.parse_srt(path)
    expected = step4_render.subtitle_cues_payload(cues)
    check("SRT roundtrip payload", parsed == expected, f"{parsed} != {expected}")
    check("SRT millisecond format", "00:00:01,234 --> 00:00:02,346" in path.read_text(encoding="utf-8"))
    fp = canonical_json_sha256({"cues": parsed})
    check("SRT fingerprint deterministic", fp == canonical_json_sha256({"cues": expected}))


def locked_plan_gate(tmp: Path) -> None:
    task_dir, revision_dir, state, _authoring, materials = workspace_fixture(tmp)
    identity = step2_cut.validate_material_identity(
        state, test_batch2.authoring_fixture(), materials,
    )
    authoring_fp = canonical_json_sha256(test_batch2.authoring_fixture())
    plan = timeline_fixture(authoring_fp, identity["fingerprint"], state["rules_snapshot"])
    atomic_write_yaml(revision_dir / "timeline.yaml", plan)

    loaded, _, _ = step4_render.validate_locked_plan(state, task_dir, revision_dir)
    check("locked plan accepted", loaded["lock"]["plan_fingerprint"] == plan["lock"]["plan_fingerprint"])

    tampered = copy.deepcopy(plan)
    tampered["output"]["width"] = 720
    atomic_write_yaml(revision_dir / "timeline.yaml", tampered)
    try:
        step4_render.validate_locked_plan(state, task_dir, revision_dir)
        check("tampered plan rejected", False)
    except ValueError:
        check("tampered plan rejected", True)

    frozen = copy.deepcopy(plan)
    frozen["freeze_segments"] = [{
        "segment_id": "FZ001", "after_segment_id": "V001", "source_id": "SRC001",
        "source_frame_sec": 1.966667, "output_range_sec": [2.0, 2.5],
        "duration_sec": 0.5, "reason": "narration_tail",
    }]
    check("freeze record is part of the plan fingerprint",
          canonical_json_sha256(step2_cut.strip_plan_exclusions(frozen))
          != plan["lock"]["plan_fingerprint"])


def coverage_recompute(tmp: Path) -> None:
    cfg = load_config()
    tmp.mkdir(parents=True, exist_ok=True)
    wav = tmp / "speech.wav"
    make_tone_wav(wav, 2.0)
    wav_sha = sha256(wav)
    measured = step5_finalize.detect_speech_ranges(
        wav, cache_dir=tmp / "cache", params=step5_finalize.SAD_PARAMS,
        ffmpeg=str(cfg["env"].get("ffmpeg") or "ffmpeg"),
        ffprobe=str(cfg["env"].get("ffprobe") or "ffprobe"),
        use_cache=False,
    )
    timeline = {
        "narration_segments": [{
            "unit_id": "U001", "path": wav.name, "audio_sha256": wav_sha,
            "audio_range_sec": [0.0, 2.0], "output_range_sec": [0.0, 2.0],
            "playback_rate": 1.0, "gain": 1.0,
            "speech_measurement": {"detector_fingerprint": measured["detector_fingerprint"],
                                   "wav_sha256": wav_sha},
        }]
    }
    state = {"rules_snapshot": {"narration": {"coverage_threshold": 0.7, "coverage_operator": "gt"}}}
    result = step5_finalize.recompute_coverage(
        timeline=timeline, revision_dir=tmp, state=state, cfg=cfg, actual_duration=2.0,
    )
    check("coverage uses dry WAV SAD", result["passed"] and result["coverage"] > 0.7,
          f"coverage={result['coverage']}")
    equal = step5_finalize.recompute_coverage(
        timeline=timeline, revision_dir=tmp, state=state, cfg=cfg,
        actual_duration=2.0 / 0.7,
    )
    check("coverage exactly 0.70 fails", abs(equal["coverage"] - 0.7) < 1e-6 and not equal["passed"],
          f"coverage={equal['coverage']}")

    truncated = copy.deepcopy(timeline)
    truncated["narration_segments"][0]["output_range_sec"] = [0.0, 1.0]
    try:
        step5_finalize.recompute_coverage(
            timeline=truncated, revision_dir=tmp, state=state, cfg=cfg, actual_duration=1.0,
        )
        check("truncated narration rejected", False, "2s speech in 1s video was accepted")
    except ValueError:
        check("truncated narration rejected", True)

    clipped = copy.deepcopy(timeline)
    try:
        step5_finalize.recompute_coverage(
            timeline=clipped, revision_dir=tmp, state=state, cfg=cfg, actual_duration=1.0,
        )
        check("speech beyond final range rejected", False, "2s placement in 1s video was accepted")
    except ValueError:
        check("speech beyond final range rejected", True)


def continuity_commit(tmp: Path) -> None:
    series_dir = tmp
    task_dir = series_dir / "RECAP001"
    task_dir.mkdir(parents=True, exist_ok=True)
    series = {
        "schema_version": 1, "series_id": "SERIES001", "title": "SERIES001",
        "active_task_id": "RECAP001",
        "continuity": {"version": 0, "commit_id": None, "audience_known": [],
                       "unresolved_hooks": [], "protected_spoilers": [], "next_position": None},
        "draft": {"task_id": "RECAP001", "revision": 1, "authoring_ref": None, "status": "pending"},
    }
    atomic_write_yaml(series_dir / "series.yaml", series)
    state = {
        "task_id": "RECAP001", "series_id": "SERIES001", "status": "finalizing",
        "current_revision": 1,
        "runtime_snapshot": {"fingerprint": "runtime-fp"},
        "rules_snapshot": {"narration": {"coverage_threshold": 0.7, "coverage_operator": "gt"}},
        "continuity_base": copy.deepcopy(series["continuity"]),
        "revisions": [{"revision": 1, "directory": "revisions/r0001", "status": "rendered"}],
    }
    atomic_write_yaml(task_dir / "task.yaml", state)
    authoring = test_batch2.authoring_fixture()
    materials = test_batch2.materials_fixture()
    materials["upstream_mappings"] = []
    timeline = timeline_fixture("fp", "fp", state["rules_snapshot"])
    production = {"revision": 1, "mp4": "RECAP001/revisions/r0001/delivery/recap_001.mp4"}

    first = step5_finalize.commit_series(
        state=state, work_dir=task_dir, timeline=timeline, authoring=authoring,
        materials=materials, production=production, mp4_sha256="a" * 64,
    )
    check("first commit updates series", first[1] and first[0] == "RECAP001:r0001", str(first))
    check("unmapped next_position kept base", first[2] == "unmapped_kept_base", first[2])
    updated = step5_finalize.read_yaml(series_dir / "series.yaml")
    check("series version incremented", updated["continuity"]["version"] == 1)
    check("draft cleared", updated["draft"] is None and updated["active_task_id"] is None)

    second = step5_finalize.commit_series(
        state=state, work_dir=task_dir, timeline=timeline, authoring=authoring,
        materials=materials, production=production, mp4_sha256="a" * 64,
    )
    check("repeat commit is idempotent", not second[1] and second[0] == first[0], str(second))
    after = step5_finalize.read_yaml(series_dir / "series.yaml")
    check("series version not incremented twice", after["continuity"]["version"] == 1)

    try:
        step5_finalize.commit_series(
            state=state, work_dir=task_dir, timeline=timeline, authoring=authoring,
            materials=materials, production=production, mp4_sha256="c" * 64,
        )
        check("same key with a different artifact rejected", False)
    except ValueError:
        check("same key with a different artifact rejected", True)
    unchanged = step5_finalize.read_yaml(series_dir / "series.yaml")
    check("rejected re-commit leaves series untouched",
          unchanged["continuity"]["delivered_tasks"][0]["mp4_sha256"] == "a" * 64
          and unchanged["continuity"]["version"] == 1, str(unchanged["continuity"]))

    series2 = copy.deepcopy(after)
    series2["active_task_id"] = "RECAP001"
    series2["draft"] = {"task_id": "RECAP001", "revision": 2, "authoring_ref": None, "status": "pending"}
    atomic_write_yaml(series_dir / "series.yaml", series2)
    state2 = copy.deepcopy(state)
    state2["current_revision"] = 2
    state2["revisions"] = list(state["revisions"]) + [
        {"revision": 2, "directory": "revisions/r0002", "status": "rendered"},
    ]
    production2 = {"revision": 2, "mp4": "RECAP001/revisions/r0002/delivery/recap_002.mp4"}
    replacement = step5_finalize.commit_series(
        state=state2, work_dir=task_dir, timeline=timeline, authoring=authoring,
        materials=materials, production=production2, mp4_sha256="b" * 64,
    )
    check("latest task can replace its own delivery", replacement[1] and replacement[0] == "RECAP001:r0002",
          str(replacement))
    after2 = step5_finalize.read_yaml(series_dir / "series.yaml")
    delivered2 = after2["continuity"]["delivered_tasks"]
    check("old revision replaced", len(delivered2) == 1
          and delivered2[0]["commit_id"] == "RECAP001:r0002"
          and after2["continuity"]["version"] == 2)

    series3 = copy.deepcopy(after2)
    series3["active_task_id"] = "RECAP001"
    series3["draft"] = {"task_id": "RECAP001", "revision": 3, "authoring_ref": None, "status": "pending"}
    series3["continuity"]["delivered_tasks"] = delivered2 + [{
        "task_id": "OTHER001", "commit_id": "OTHER001:r0001", "active_revision": 1,
    }]
    atomic_write_yaml(series_dir / "series.yaml", series3)
    state3 = copy.deepcopy(state2)
    state3["current_revision"] = 3
    state3["revisions"] = state2["revisions"] + [
        {"revision": 3, "directory": "revisions/r0003", "status": "rendered"},
    ]
    production3 = {"revision": 3, "mp4": "RECAP001/revisions/r0003/delivery/recap_003.mp4"}
    try:
        step5_finalize.commit_series(
            state=state3, work_dir=task_dir, timeline=timeline, authoring=authoring,
            materials=materials, production=production3, mp4_sha256="c" * 64,
        )
        check("later other-task delivery conflicts", False)
    except ValueError:
        check("later other-task delivery conflicts", True)

    bad = copy.deepcopy(authoring)
    bad["planned_continuity"]["audience_known_additions"][0]["supported_by_units"] = ["MISSING"]
    try:
        step5_finalize.validate_supported_units(bad, bad["planned_continuity"])
        check("unsupported continuity unit rejected", False)
    except ValueError:
        check("unsupported continuity unit rejected", True)


def shared_render_graph(tmp: Path) -> None:
    cfg = load_config()
    series_dir = tmp
    task_dir = series_dir / "RECAP001"
    revision_dir = task_dir / "revisions" / "r0001"
    revision_dir.mkdir(parents=True, exist_ok=True)
    wav = revision_dir / "narr.wav"
    make_tone_wav(wav, 1.0)
    source = series_dir / "source.mp4"
    source.write_bytes(b"dummy")
    materials = {
        "sources": [{"source_id": "SRC001", "path": str(source),
                     "sha256": sha256(source), "width": 1924, "height": 1080}],
        "hard_subtitle_regions": [],
    }
    rules = {
        "mixing": {"handoff_fade_sec": 0.10, "bgm_narration_gain": 0.12},
        "output": {"burn_subtitles": True},
    }
    timeline = timeline_fixture("fp", "fp", rules)
    timeline["narration_segments"] = [{
        "unit_id": "U001", "path": "narr.wav", "audio_sha256": sha256(wav),
        "audio_range_sec": [0.0, 1.0], "output_range_sec": [0.0, 1.0],
        "playback_rate": 1.0, "gain": 1.0,
    }]
    common = dict(
        timeline=timeline, revision_dir=revision_dir, series_dir=series_dir,
        materials=materials, fps=30, duration=2.0,
        ffmpeg=str(cfg["env"].get("ffmpeg") or "ffmpeg"),
        ffprobe=str(cfg["env"].get("ffprobe") or "ffprobe"),
        rules=rules,
    )
    preview = build_render_graph(
        **common, width=540, height=960, ass_path=revision_dir / "preview.ass",
    )
    formal = build_render_graph(
        **common, width=1080, height=1920, ass_path=revision_dir / "formal.ass",
    )
    preview_filters = ";".join(preview["filters"])
    formal_filters = ";".join(formal["filters"])
    check("preview/formal share composition graph",
          "concat=n=1:v=1:a=0" in preview_filters
          and "concat=n=1:v=1:a=0" in formal_filters
          and "crop_rect" not in preview_filters
          and "crop=540:960" in preview_filters
          and "crop=1080:1920" in formal_filters)
    check("preview/formal share subtitle burn",
          "subtitles=" in preview_filters and "subtitles=" in formal_filters)
    check("concat chain re-establishes fps without inventing padding",
          "concat=n=1:v=1:a=0,fps=30,trim=end_frame=60," in preview_filters
          and "concat=n=1:v=1:a=0,fps=30,trim=end_frame=60," in formal_filters)

    script = write_filter_script(formal["filters"], tmp / "graph.filters.txt")
    body = script.read_text(encoding="utf-8").strip()
    check("filter script keeps every chain intact for -filter_complex_script",
          body == ";\n".join(formal["filters"]))
    check("mix bus is limited and normalised to 48k stereo",
          "alimiter=limit=0.80:level=false:latency=true" in formal_filters
          and formal_filters.count("aresample=48000,aformat=sample_fmts=fltp:channel_layouts=stereo") >= 1)

    frozen = copy.deepcopy(timeline)
    frozen["output"]["duration_sec"] = 2.5
    frozen["freeze_segments"] = [{
        "segment_id": "FZ001", "after_segment_id": "V001", "source_id": "SRC001",
        "source_frame_sec": 1.966667, "output_range_sec": [2.0, 2.5],
        "duration_sec": 0.5, "reason": "narration_tail",
    }]
    frozen_graph = build_render_graph(
        **{**common, "timeline": frozen, "duration": 2.5},
        width=540, height=960, ass_path=revision_dir / "frozen.ass",
    )
    frozen_filters = ";".join(frozen_graph["filters"])
    check("recorded freeze drives the tail padding",
          "tpad=stop_mode=clone:stop_duration=0.533333" in frozen_filters
          and "trim=end_frame=75," in frozen_filters)
    try:
        build_render_graph(
            **{**common, "timeline": {**frozen, "freeze_segments": []}, "duration": 2.5},
            width=540, height=960, ass_path=None,
        )
        check("unrecorded padding rejected", False)
    except ValueError:
        check("unrecorded padding rejected", True)
    try:
        build_render_graph(
            **{**common, "timeline": {**frozen, "freeze_segments": [{
                "segment_id": "FZ001", "output_range_sec": [2.1, 2.5], "duration_sec": 0.4,
            }]}, "duration": 2.5},
            width=540, height=960, ass_path=None,
        )
        check("discontinuous freeze rejected", False)
    except ValueError:
        check("discontinuous freeze rejected", True)
    check("preview/formal share narration trimming",
          "atrim=start=0.000000:end=1.000000" in preview_filters
          and "atrim=start=0.000000:end=1.000000" in formal_filters)

    envelope = _bgm_segments([
        {"output_range_sec": [0.0, 1.0], "gain": 0.12, "fade_in": 0.1, "fade_out": 0.1},
        {"output_range_sec": [1.0, 2.0], "gain": 0.05, "fade_in": 0.0, "fade_out": 0.1},
    ], 2.0, rules)
    check("BGM envelope keeps every segment",
          len(envelope) == 2 and envelope[1]["gain"] == 0.05
          and envelope[0]["fade_in"] == 0.1)
    pre, post = _window_margins(
        {"fade_in_range_sec": [0.3, 0.4], "fade_out_range_sec": [2.2, 2.3]},
        0.4, 2.2, 0.10,
    )
    check("original fade margins outside dialogue",
          abs(pre - 0.1) < 1e-9 and abs(post - 0.1) < 1e-9)


def quality_measurements() -> None:
    thresholds = step5_finalize.qc_thresholds({
        "rules_snapshot": {"qc": {"max_black_duration_sec": 0.2}},
    })
    check("QC threshold override", thresholds["max_black_duration_sec"] == 0.2
          and thresholds["max_flash_frames"] == 2)
    black = step5_finalize.parse_black_log(
        "black_start:1.000 black_end:1.300 black_duration:0.300", thresholds,
    )
    check("black frame measurement", black["count"] == 1
          and abs(black["max_duration_sec"] - 0.3) < 1e-9
          and black["passed"] is False)
    flash = step5_finalize.parse_scene_candidates(
        "n: 0 pts_time:1.200\nn: 1 pts_time:4.500",
    )
    check("scene change candidates parsed", flash["count"] == 2
          and flash["timestamps_sec"] == [1.2, 4.5])
    silence = step5_finalize.parse_silence_log(
        "silence_start: 2.0\nsilence_end: 4.0 | silence_duration: 2.0", thresholds,
    )
    check("silence measurement", silence["count"] == 1
          and abs(silence["max_duration_sec"] - 2.0) < 1e-9
          and silence["passed"] is True)
    loudness = step5_finalize.parse_loudness_log(
        "Integrated loudness:\n I: -15.2 LUFS\nTrue peak:\n Peak: -1.8 dBFS", thresholds,
    )
    check("loudness measurement", loudness["integrated_lufs"] == -15.2
          and loudness["true_peak_dbtp"] == -1.8 and loudness["passed"] is True)
    aligned = step5_finalize.measure_stream_alignment({
        "has_video": True, "has_audio": True, "duration_sec": 16.667,
        "video_duration_sec": 16.666667, "audio_duration_sec": 16.66,
        "video_frames": 500, "audio_frames": 392,
    }, thresholds)
    check("stream alignment accepts matching durations",
          aligned["passed"] is True and aligned["max_gap_sec"] <= 0.10
          and aligned["video_frames"] == 500, str(aligned))
    truncated = step5_finalize.measure_stream_alignment({
        "has_video": True, "has_audio": True, "duration_sec": 16.66,
        "video_duration_sec": 15.833333, "audio_duration_sec": 16.66,
        "video_frames": 475, "audio_frames": 392,
    }, thresholds)
    check("stream alignment rejects short video stream",
          truncated["passed"] is False and truncated["max_gap_sec"] > 0.10, str(truncated))
    missing = step5_finalize.measure_stream_alignment({
        "has_video": True, "has_audio": False, "duration_sec": 16.66,
        "video_duration_sec": 16.66, "audio_duration_sec": 0.0,
    }, thresholds)
    check("stream alignment rejects missing audio",
          missing["passed"] is False and missing["max_gap_sec"] is None, str(missing))
    segments_only = {"video_segments": [{"output_range_sec": [0.0, 2.0]}]}
    recorded = step5_finalize.measure_freeze_coverage(
        {**segments_only, "freeze_segments": [{
            "segment_id": "FZ001", "output_range_sec": [2.0, 2.5], "duration_sec": 0.5,
        }]}, 2.5, 30,
    )
    check("freeze measurement accepts a recorded tail",
          recorded["passed"] is True and abs(recorded["freeze_total_sec"] - 0.5) < 1e-9,
          str(recorded))
    hidden = step5_finalize.measure_freeze_coverage(segments_only, 2.5, 30)
    check("freeze measurement rejects an unrecorded tail",
          hidden["passed"] is False and hidden["missing_sec"] > 0.4, str(hidden))
    check("ASR follows configured device and releases model",
          'payload.get("device")' in alignment_lib._WHISPER_CODE
          and 'payload.get("compute_type")' in alignment_lib._WHISPER_CODE
          and "torch.cuda.empty_cache()" in alignment_lib._WHISPER_CODE)


def _shot_video(path: Path, ffmpeg: str, parts: Sequence[tuple], fps: int = 30) -> None:
    command = [ffmpeg, "-y", "-v", "error", "-nostdin"]
    for color, seconds in parts:
        command += ["-f", "lavfi", "-i", f"color=c={color}:s=160x90:r={fps}:d={seconds:.4f}"]
    command += ["-f", "lavfi", "-i", "anullsrc=r=48000:cl=mono"]
    total = sum(seconds for _, seconds in parts)
    concat = "".join(f"[{index}:v]" for index in range(len(parts)))
    command += ["-filter_complex", f"{concat}concat=n={len(parts)}:v=1:a=0[v]"]
    command += ["-map", "[v]", "-map", f"{len(parts)}:a", "-t", f"{total:.4f}",
                "-c:v", "libx264", "-pix_fmt", "yuv420p", "-c:a", "aac", str(path)]
    proc = subprocess.run(
        command, capture_output=True, text=True, encoding="utf-8", errors="replace",
    )
    if proc.returncode != 0:
        raise RuntimeError(f"合成测试视频失败：{(proc.stderr or '')[-800:]}")


def flash_contrast(tmp: Path) -> None:
    """A normal cut must survive the candidate stage without being reported as a flash."""
    cfg = load_config()
    ffmpeg = str(cfg["env"].get("ffmpeg") or "ffmpeg")
    tmp.mkdir(parents=True, exist_ok=True)
    thresholds = step5_finalize.qc_thresholds({"rules_snapshot": {}})
    cut = tmp / "cut.mp4"
    _shot_video(cut, ffmpeg, [("black", 1.0), ("white", 1.0)])
    inserted = tmp / "flash.mp4"
    _shot_video(inserted, ffmpeg, [("black", 1.0), ("white", 1.0 / 30), ("black", 1.0)])
    cut_qc = step5_finalize.measure_technical_quality(ffmpeg, cut, thresholds, fps=30)
    flash_qc = step5_finalize.measure_technical_quality(ffmpeg, inserted, thresholds, fps=30)
    check("normal cut is not reported as a flash",
          cut_qc["flash_frames"]["count"] == 0
          and cut_qc["flash_frames"]["candidates"]["count"] >= 1,
          str(cut_qc["flash_frames"]))
    check("single-frame insertion is reported as a flash",
          flash_qc["flash_frames"]["count"] >= 1, str(flash_qc["flash_frames"]))


def delivery_identity(tmp: Path) -> None:
    """Series record, task record and the real file must agree after a commit."""
    series_dir = tmp
    task_dir = series_dir / "RECAP003"
    delivery = task_dir / "revisions" / "r0001" / "delivery"
    delivery.mkdir(parents=True, exist_ok=True)
    mp4 = delivery / "recap_001.mp4"
    mp4.write_bytes(b"0" * 4096)
    file_sha = sha256(mp4)
    series = {
        "schema_version": 1, "series_id": "SERIES003", "title": "SERIES003",
        "active_task_id": "RECAP003",
        "continuity": {"version": 0, "commit_id": None, "audience_known": [],
                       "unresolved_hooks": [], "protected_spoilers": [], "next_position": None},
        "draft": {"task_id": "RECAP003", "revision": 1, "authoring_ref": None, "status": "pending"},
    }
    atomic_write_yaml(series_dir / "series.yaml", series)
    state = {
        "task_id": "RECAP003", "series_id": "SERIES003", "status": "finalizing",
        "current_revision": 1,
        "rules_snapshot": {"narration": {"coverage_threshold": 0.7, "coverage_operator": "gt"}},
        "continuity_base": copy.deepcopy(series["continuity"]),
        "revisions": [{"revision": 1, "directory": "revisions/r0001", "status": "rendered"}],
    }
    atomic_write_yaml(task_dir / "task.yaml", state)
    production = {
        "revision": 1, "mp4": "revisions/r0001/delivery/recap_001.mp4", "mp4_sha256": file_sha,
    }
    commit_key, updated, _reason = step5_finalize.commit_series(
        state=state, work_dir=task_dir,
        timeline=timeline_fixture("fp", "fp", state["rules_snapshot"]),
        authoring=test_batch2.authoring_fixture(), materials=test_batch2.materials_fixture(),
        production=production, mp4_sha256=file_sha,
    )
    saved = step5_finalize.read_yaml(series_dir / "series.yaml")
    entry = saved["continuity"]["delivered_tasks"][0]
    check("series/task/file sha agree",
          updated and entry["commit_id"] == commit_key
          and entry["mp4_sha256"] == production["mp4_sha256"] == file_sha
          == sha256(series_dir / entry["mp4_ref"]), str(entry.get("mp4_sha256")))


def subtitle_wrap(tmp: Path) -> None:
    """A long narration cue must wrap inside the frame instead of being clipped."""
    tmp.mkdir(parents=True, exist_ok=True)
    style = {"font": "Microsoft YaHei", "font_size_px": 48, "bottom_margin_px": 100,
             "color": "#FFFFFF", "outline_color": "#000000", "outline_width_px": 2}
    cues = [
        {"output_range_sec": [0.0, 1.0],
         "text": "听说你要找级别最高的人说这件事一定要我说了才算数所以先简单介绍一下"},
        {"output_range_sec": [1.0, 2.0],
         "text": "他说这句话的时候没有抬头只是把手里的文件夹往桌上一放然后转身就走"},
    ]
    ass = tmp / "wrap.ass"
    write_final_ass(cues, style, ass, width=1080, height=1920)
    dialogues = [row for row in ass.read_text(encoding="utf-8").splitlines()
                 if row.startswith("Dialogue:")]
    rows = [row.split(",", 9)[9].split("\\N") for row in dialogues]
    limits = 1040 / 48.0
    check("long cue is wrapped into two rows", all(len(row) <= 2 for row in rows), str(rows))
    check("wrapped rows stay inside the burn-in width",
          all(sum(1.0 if "\u4e00" <= char <= "\u9fff" else 0.55 for char in line) <= limits
              for row in rows for line in row), str(rows))

    tiny = tmp / "shrink.ass"
    write_final_ass([{"output_range_sec": [0.0, 1.0], "text": "一" * 70}], style,
                    tiny, width=1080, height=1920)
    body = tiny.read_text(encoding="utf-8")
    line = [row for row in body.splitlines() if row.startswith("Dialogue:")][0]
    text = line.split(",", 9)[9]
    check("overlong cue shrinks the font instead of adding rows",
          text.startswith("{\\fs") and len(text.split("\\N")) <= 2, text[:40])


def hard_subtitle_mask() -> None:
    """The mask overlay must use main-picture coordinates, not the overlay's own iw/ih."""
    materials = {"hard_subtitle_regions": [{
        "region_id": "HS001", "source_id": "SRC001",
        "coordinate_space": "source_normalized", "rect": [0.0, 0.75, 1.0, 0.9],
    }]}
    prefix, _label = _hard_subtitle_chain(
        index=1, source_id="SRC001",
        segment={"hard_subtitle_mask": {"enabled": True, "region_ref": "HS001"}},
        materials=materials,
    )
    check("hard subtitle mask uses main-picture coordinates",
          "overlay=main_w*" in prefix and "overlay=iw*" not in prefix, prefix[-90:])
    params = [row for row in prefix.split(",") if row.startswith("boxblur=")]
    values = params[0].split("=", 1)[1].split(":") if params else []
    check("mask blur radii stay inside ffmpeg limits (luma<=30, chroma<=15)",
          len(values) == 4 and int(values[0]) <= 30 and int(values[2]) <= 15, params[:1])


def relative_material_paths(tmp: Path) -> None:
    """materials.yaml stores series-relative paths; identity check must resolve them."""
    series = tmp
    source = series / "source_031_033" / "ep031.mp4"
    source.parent.mkdir(parents=True, exist_ok=True)
    source.write_bytes(b"fake-video-bytes")
    materials = test_batch2.materials_fixture()
    materials["sources"][0]["path"] = "source_031_033/ep031.mp4"
    materials["sources"][0]["sha256"] = sha256(source)
    state = {"sources": [{"source_id": "SRC001", "path": str(source),
                          "sha256": sha256(source)}]}
    identity = step2_cut.validate_material_identity(
        state, test_batch2.authoring_fixture(), materials, series_dir=series,
    )
    resolved = identity["subset"]["sources"][0]["path"]
    check("series-relative material path resolves from the series root",
          resolved == str(source.resolve()), resolved)


def step_two_guard(tmp: Path) -> None:
    """A delivered revision must be returned read-only instead of being re-orchestrated."""
    task_dir = tmp / "GUARD001"
    revision_dir = task_dir / "revisions" / "r0001"
    revision_dir.mkdir(parents=True, exist_ok=True)
    plan = timeline_fixture("fp", "fp", {"output": {"fps": 30}})
    atomic_write_yaml(revision_dir / "timeline.yaml", plan)
    before = (revision_dir / "timeline.yaml").read_bytes()
    state = {
        "task_id": "GUARD001", "current_revision": 1, "last_valid_delivery_revision": 1,
        "revisions": [{"revision": 1, "directory": "revisions/r0001"}],
    }
    result = step2_cut.orchestrate(
        task_path=task_dir / "task.yaml", work_dir=task_dir, state=state, data={},
        revision_dir=revision_dir, cfg={"env": {}},
    )
    check("delivered revision is returned read-only",
          result["status"] == "already_delivered" and result["readonly"] is True
          and result["plan_fingerprint"] == plan["lock"]["plan_fingerprint"], str(result)[:200])
    check("guard does not rewrite the locked timeline",
          (revision_dir / "timeline.yaml").read_bytes() == before)


def revision_retry(tmp: Path) -> None:
    """A failed allocation must not leave the task unable to allocate again."""
    series_dir = tmp
    task_dir = series_dir / "RETRY001"
    revision_dir = task_dir / "revisions" / "r0001"
    revision_dir.mkdir(parents=True, exist_ok=True)
    atomic_write_yaml(revision_dir / "authoring.yaml", test_batch2.authoring_fixture())
    atomic_write_yaml(series_dir / "series.yaml", {
        "schema_version": 1, "series_id": "SERIES009", "active_task_id": "OTHER999",
        "continuity": {"version": 1, "delivered_tasks": []},
        "draft": None,
    })
    state = {
        "task_id": "RETRY001", "current_revision": 1, "last_valid_delivery_revision": 1,
        "revisions": [{"revision": 1, "directory": "revisions/r0001"}],
        "_task_path": str(task_dir / "task.yaml"),
    }
    try:
        step2_cut.allocate_new_revision(task_dir, state)
        check("blocked allocation is rejected", False)
    except ValueError:
        check("blocked allocation is rejected", True)
    check("blocked allocation writes no directory",
          not (task_dir / "revisions" / "r0002").exists())

    series = step2_cut.read_yaml(series_dir / "series.yaml")
    series["active_task_id"] = None
    atomic_write_yaml(series_dir / "series.yaml", series)
    target = step2_cut.allocate_new_revision(task_dir, state)
    check("retry allocates the new revision",
          target.name == "r0002" and (target / "authoring.yaml").is_file()
          and int(state["current_revision"]) == 2)

    state2 = copy.deepcopy(state)
    state2["current_revision"] = 2
    state2["last_valid_delivery_revision"] = 2
    state2["revisions"] = list(state["revisions"])
    series["active_task_id"] = None
    atomic_write_yaml(series_dir / "series.yaml", series)
    partial = task_dir / "revisions" / "r0003"
    partial.mkdir(parents=True)
    (partial / "tts_segments").mkdir()
    recovered = step2_cut.allocate_new_revision(task_dir, state2, reason="retry_partial")
    check("half-created revision is rebuilt on retry",
          recovered.name == "r0003" and (recovered / "authoring.yaml").is_file()
          and not (recovered / "tts_segments").exists())


def bgm_plan(tmp: Path) -> None:
    """settings.bgm_path must reach timeline.bgm with identity and a ducking envelope."""
    cfg = load_config()
    tmp.mkdir(parents=True, exist_ok=True)
    wav = tmp / "music.wav"
    make_tone_wav(wav, 3.0)
    state = {"settings": {"bgm_path": str(wav), "bgm_gain": 0.22}}
    rules = {"mixing": {"bgm_narration_gain": 0.12, "bgm_original_gain": 0.05,
                        "handoff_fade_sec": 0.10}}
    plan = step2_cut.plan_bgm(
        state=state, work_dir=tmp, narration_segments=[{"output_range_sec": [1.0, 2.0]}],
        windows=[], duration=3.0, rules=rules,
        ffmpeg=str(cfg["env"].get("ffmpeg") or ""),
    )
    gains = [row["gain"] for row in plan["gain_envelope"]]
    check("configured bgm enters the plan",
          plan["path"] == str(wav.resolve()) and plan["sha256"] == sha256(wav)
          and plan["gain"] == 0.22, str(plan.get("path")))
    check("quiet bgm is normalised to the target level",
          plan["source_rms_db"] is not None and -13.5 < plan["source_rms_db"] < -9.5
          and 0.25 < plan["normalize_gain"] < 0.6, str(plan.get("normalize_gain")))
    check("bgm envelope covers the cut and ducks under narration",
          abs(plan["gain_envelope"][0]["output_range_sec"][0]) < 1e-9
          and abs(plan["gain_envelope"][-1]["output_range_sec"][1] - 3.0) < 1e-9
          and gains[0] == 0.22 and 0.12 in gains, str(plan["gain_envelope"]))
    missing = {"settings": {"bgm_path": str(tmp / "nope.wav")}}
    try:
        step2_cut.plan_bgm(
            state=missing, work_dir=tmp, narration_segments=[], windows=[],
            duration=3.0, rules=rules,
        )
        check("missing bgm file rejected", False)
    except FileNotFoundError:
        check("missing bgm file rejected", True)
    empty = step2_cut.plan_bgm(
        state={"settings": {"bgm_path": None}}, work_dir=tmp, narration_segments=[],
        windows=[], duration=3.0, rules=rules,
    )
    check("no bgm configured stays empty",
          empty["path"] is None and empty["gain_envelope"] == [])


def bgm_acceptance(tmp: Path) -> None:
    tmp.mkdir(parents=True, exist_ok=True)
    wav = tmp / "music.wav"
    make_tone_wav(wav, 2.0)
    timeline = {"bgm": {
        "path": str(wav), "sha256": sha256(wav), "gain": 0.22,
        "gain_envelope": [
            {"output_range_sec": [0.0, 0.5], "gain": 0.22},
            {"output_range_sec": [0.5, 1.5], "gain": 0.12},
            {"output_range_sec": [1.5, 2.0], "gain": 0.22},
        ],
    }}
    ok = step5_finalize.measure_bgm_contract(timeline, tmp, 2.0)
    check("bgm contract accepts a verified track", ok["passed"] is True
          and ok["covered_sec"] == 2.0 and ok["min_gain"] == 0.12, str(ok))
    tampered = copy.deepcopy(timeline)
    tampered["bgm"]["sha256"] = "0" * 64
    bad = step5_finalize.measure_bgm_contract(tampered, tmp, 2.0)
    check("bgm contract rejects a changed file", bad["passed"] is False)
    gap = copy.deepcopy(timeline)
    gap["bgm"]["gain_envelope"] = [{"output_range_sec": [0.0, 1.0], "gain": 0.2}]
    check("bgm contract rejects an uncovered cut",
          step5_finalize.measure_bgm_contract(gap, tmp, 2.0)["passed"] is False)
    empty = step5_finalize.measure_bgm_contract({"bgm": {}}, tmp, 2.0)
    check("bgm contract allows no music",
          empty["passed"] is True and empty["configured"] is False)


def trusted_next_position() -> None:
    base = {"next_position": {"episode_id": "BASE"}}
    materials = {
        "sources": [{"source_id": "SRC001", "sha256": "abc", "duration_sec": 60.0}],
        "upstream_mappings": [{
            "mapping_id": "MAP001", "upstream_source_id": "UP001",
            "upstream_range_sec": [10.0, 12.0], "canonical_source_id": "SRC001",
            "canonical_range_sec": [40.0, 42.0], "verification": "confirmed",
        }],
    }
    planned = {"next_position": {
        "source_id": "SRC001", "source_time_sec": 5.0,
        "verification": "confirmed", "canonical_source_id": "FAKE",
    }}
    value, reason = step5_finalize.resolve_next_position(planned, base, materials)
    check("next_position trusts material identity", reason == "trusted_material_identity"
          and value.get("source_sha256") == "abc"
          and "verification" not in value and "canonical_source_id" not in value, str(value))

    bad = {"next_position": {
        "source_id": "NOPE", "source_time_sec": 999.0,
        "verification": "confirmed", "canonical_source_id": "FAKE",
    }}
    value, reason = step5_finalize.resolve_next_position(bad, base, materials)
    check("self-reported next_position rejected", reason == "unmapped_kept_base"
          and value == base["next_position"], str(value))

    mapped = {"next_position": {"source_id": "UP001", "source_time_sec": 11.0}}
    value, reason = step5_finalize.resolve_next_position(mapped, base, materials)
    check("confirmed mapping advances next_position", reason == "trusted_material_identity"
          and value["canonical_ref"]["source_id"] == "SRC001"
          and value["canonical_ref"]["source_range_sec"] == [41.0, 41.0], str(value))


def series_understanding_merge() -> None:
    series = {
        "series_id": "S",
        "characters": [{"name": "温依", "role": "女主",
                        "evidence": [{"episode_id": "031", "source_id": "SRC001",
                                      "source_range_sec": [0.0, 5.0]}]}],
        "episode_summaries": [],
        "main_plot": "",
        "continuity": {"commit_id": "T:r0001", "delivered_tasks": [{"task_id": "T"}]},
    }
    authoring = {"series_understanding": {
        "characters": [
            {"name": "温依", "role": "女主", "relationship": "与韩沐辰有旧",
             "evidence": [{"episode_id": "032", "source_id": "SRC002",
                           "source_range_sec": [1.0, 9.0]}]},
            {"name": "韩沐辰", "role": "男主",
             "evidence": [{"episode_id": "033", "source_id": "SRC003",
                           "source_range_sec": [2.0, 6.0]}]},
        ],
        "episode_summaries": [
            {"episode_id": "032", "summary": "重逢何警官", "key_events": ["走廊对峙"]},
            {"episode_id": "031", "summary": "搬进公寓", "key_events": []},
        ],
        "main_plot": "温依被安排住进韩沐辰隔壁",
    }}
    merged = step2_cut.merge_series_understanding(series, authoring)
    check("merge leaves continuity untouched", merged["continuity"] == series["continuity"])
    check("merge appends character and keeps prior evidence",
          [row["name"] for row in merged["characters"]] == ["温依", "韩沐辰"]
          and len(merged["characters"][0]["evidence"]) == 2
          and merged["characters"][0]["relationship"] == "与韩沐辰有旧")
    check("merge sorts episode summaries",
          [row["episode_id"] for row in merged["episode_summaries"]] == ["031", "032"])
    check("merge updates main plot", merged["main_plot"].startswith("温依"))
    again = step2_cut.merge_series_understanding(merged, authoring)
    check("merge is idempotent",
          again["characters"] == merged["characters"]
          and again["episode_summaries"] == merged["episode_summaries"])

    passed = {"status": "passed", "checks": {
        "cross_episode_causality": "删掉的两集回顾仍由 U003 交代",
        "information_progress": "U007 合并了重复的请客段落",
        "visual_match": "U011 用走廊对峙镜头",
        "outline_payment": "开场的问题在 U016 得到回应",
    }}
    ok = True
    try:
        step2_cut.validate_content_review(passed)
    except ValueError:
        ok = False
    check("review with four notes accepted", ok)
    try:
        step2_cut.validate_content_review({"status": "passed", "checks": {"visual_match": "x"}})
        rejected = False
    except ValueError:
        rejected = True
    check("review without per-check notes rejected", rejected)


def delivery_export(tmp: Path) -> None:
    work_dir = tmp / "work" / "初见玫瑰" / "TASK001"
    revision_dir = work_dir / "revisions" / "r0001"
    revision_dir.mkdir(parents=True, exist_ok=True)
    (revision_dir / "preview").mkdir()
    (revision_dir / "preview" / "review.mp4").write_bytes(b"preview")
    kept_frame = work_dir / "frames" / "SRC001" / "SH001.jpg"
    kept_frame.parent.mkdir(parents=True)
    kept_frame.write_bytes(b"frame")
    (kept_frame.parent / "SH002.jpg").write_bytes(b"unused")
    (work_dir / "sources" / "SRC001" / "frames").mkdir(parents=True)
    (work_dir / "cosyvoice.log").write_text("log", encoding="utf-8")
    mp4 = revision_dir / "recap_001.mp4"
    mp4.write_bytes(b"video")
    srt = revision_dir / "recap_001.srt"
    srt.write_text("1\n", encoding="utf-8")
    authoring = {"series_id": "初见玫瑰",
                 "story_ranges": [{"episode_id": "031"}, {"episode_id": "033"}]}
    root = tmp / "output"
    target, stem = step5_finalize.delivery_export_target(
        work_dir, "初见玫瑰", authoring, 1, root=root,
    )
    check("export folder and stem follow series plus episode span",
          target == root / "recap_初见玫瑰_031-033" and stem == "初见玫瑰_031-033_解说",
          f"{target} | {stem}")
    first = step5_finalize.export_delivery(target, stem, mp4, srt)
    check("export copies only the publishable mp4 and srt",
          [row["reused"] for row in first["files"]] == [False, False]
          and sorted(p.name for p in target.iterdir()) == sorted([f"{stem}.mp4", f"{stem}.srt"]))
    again = step5_finalize.export_delivery(target, stem, mp4, srt)
    check("re-export reuses identical files", all(row["reused"] for row in again["files"]))
    (target / f"{stem}.mp4").write_bytes(b"other")
    conflict = False
    try:
        step5_finalize.export_delivery(target, stem, mp4, srt)
    except ValueError:
        conflict = True
    check("export refuses to overwrite a different delivery", conflict)
    check("later revisions land in their own folder",
          step5_finalize.delivery_export_target(work_dir, "初见玫瑰", authoring, 2, root=root)[0]
          == root / "recap_初见玫瑰_031-033_r0002")
    materials = {"shots": [{"shot_id": "SH001", "source_id": "SRC001",
                            "keyframe": "TASK001/frames/SRC001/SH001.jpg"}]}
    removed = step5_finalize.clean_intermediate(work_dir, revision_dir, materials)
    check("cleanup keeps frames materials.yaml cites and drops the rest",
          kept_frame.is_file()
          and not (kept_frame.parent / "SH002.jpg").exists()
          and not (revision_dir / "preview").exists()
          and not (work_dir / "sources" / "SRC001" / "frames").exists()
          and not (work_dir / "cosyvoice.log").exists()
          and any("unreferenced" in item for item in removed), str(removed))


def main() -> int:
    with tempfile.TemporaryDirectory(prefix="autocut_batch3_") as raw:
        tmp = Path(raw)
        (tmp / "srt").mkdir(parents=True, exist_ok=True)
        srt_serialization(tmp / "srt")
        locked_plan_gate(tmp / "gate")
        coverage_recompute(tmp / "coverage")
        shared_render_graph(tmp / "graph")
        subtitle_wrap(tmp / "subtitle_wrap")
        hard_subtitle_mask()
        relative_material_paths(tmp / "relpath")
        continuity_commit(tmp / "commit")
        delivery_identity(tmp / "identity")
        quality_measurements()
        flash_contrast(tmp / "flash")
        trusted_next_position()
        step_two_guard(tmp / "guard")
        revision_retry(tmp / "retry")
        bgm_plan(tmp / "bgm_plan")
        bgm_acceptance(tmp / "bgm_accept")
        delivery_export(tmp / "export")
        series_understanding_merge()
    print(f"\nRESULT: {PASS} passed, {FAIL} failed")
    return 1 if FAIL else 0


if __name__ == "__main__":
    raise SystemExit(main())
