#!/usr/bin/env python
"""Batch-2 self checks: authoring validation, SAD, alignment and orchestrator formulas.

Run:  python scripts/tests/test_batch2.py
No GPU/network is used; the SAD check generates a tiny PCM WAV locally.
"""
from __future__ import annotations

import copy
import math
import sys
import tempfile
import wave
from pathlib import Path

SCRIPTS_DIR = Path(__file__).resolve().parents[1]
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

from lib.alignment import (
    align_unit,
    align_words_to_text,
    build_final_cues,
    map_audio_time,
)
from lib.authoring import validate_authoring
from lib.fp import canonical_json_sha256
from lib.runtime import load_config
from lib.speech_activity import (
    DEFAULT_PARAMS,
    detect_speech_ranges,
    detector_fingerprint,
    invert_silences,
)
from lib.emotion_bridge import install_local_emotion_bridge
from lib.stage_adapter import CALM_NARRATOR_TONE, narrator_cache_sha256
from lib.voice_catalog import NARRATION_MODE, NARRATION_PRESET, NARRATOR_TONE, resolve_voice
import step2_cut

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


def authoring_fixture() -> dict:
    return {
        "schema_version": 1, "series_id": "SERIES001", "task_id": "RECAP001", "revision": 1,
        "story_ranges": [{ "episode_id": "EP001", "source_id": "SRC001",
                           "source_range_sec": [0.0, 10.0], "summary": "发现重生" }],
        "story_outline": {
            "perspective": "林峰", "core_question": "他能不能改写结局",
            "ending": "停在第一次重逢", "beats": [
                {"beat_id": "B01", "intent": "交代重生与时间点", "coverage": "detail"},
            ],
        },
        "series_understanding": {
            "characters": [{"name": "林峰", "role": "男主",
                            "evidence": [{"episode_id": "EP001", "source_id": "SRC001",
                                          "source_range_sec": [0.0, 4.0]}]}],
            "episode_summaries": [{"episode_id": "EP001", "summary": "林峰重生回三年前",
                                   "key_events": ["醒来发现回到三年前"]}],
        },
        "units": [{
            "unit_id": "U001", "beat_id": "B01", "narrative_goal": "交代重生",
            "emotion": NARRATION_PRESET,
            "narration": "别人睡醒第一件事是摸手机，林峰一睁眼回到了三年前。",
            "shot_plan": {
                "allow_reorder": False,
                "slots": [
                    {"slot_id": "SLOT001", "required": True, "alternatives": [
                        {"shot_id": "SH001", "allowed_source_range_sec": [0.0, 4.0],
                         "reason": "惊醒", "allow_trim": True, "allow_speed_change": False}]},
                    {"slot_id": "SLOT002", "required": True, "alternatives": [
                        {"shot_id": "SH002", "allowed_source_range_sec": [4.0, 10.0],
                         "reason": "日历", "allow_trim": True, "allow_speed_change": True}]},
                ],
            },
            "required_visual_evidence": ["VIS001"],
            "keep_original_audio": [{"dialogue_id": "DLG001", "placement": "before_narration"}],
        }],
        "planned_continuity": {
            "audience_known_additions": [{"item_id": "KNOW001", "text": "重生",
                                          "supported_by_units": ["U001"]}],
            "resolved_hook_ids": [],
            "new_unresolved_hooks": [{"hook_id": "HOOK001", "text": "后续",
                                      "supported_by_units": ["U001"]}],
            "next_position": {"episode_id": "EP001", "source_id": "SRC001",
                              "source_time_sec": 10.0, "supported_by_units": ["U001"]},
        },
    }


def materials_fixture() -> dict:
    return {
        "sources": [{"source_id": "SRC001", "path": "dummy.mp4", "sha256": "abc",
                     "width": 1080, "height": 1920}],
        "dialogues": [{"dialogue_id": "DLG001", "source_id": "SRC001",
                       "source_range_sec": [0.4, 2.2], "text": "我没死？"}],
        "visual_evidence": [{"evidence_id": "VIS001", "source_id": "SRC001", "shot_id": "SH001"}],
        "shots": [
            {"shot_id": "SH001", "source_id": "SRC001", "source_range_sec": [0.0, 4.0]},
            {"shot_id": "SH002", "source_id": "SRC001", "source_range_sec": [4.0, 10.0]},
        ],
        "hard_subtitle_regions": [],
    }


def measured_fixture() -> list:
    return [{
        "unit_id": "U001", "narration": "别人睡醒第一件事是摸手机，林峰一睁眼回到了三年前。",
        "emotion": NARRATION_PRESET, "wav": "dummy.wav", "audio_sha256": "wavsha",
        "tts_cache_key": "ttskey", "audio_duration": 8.0,
        "audio_speech_ranges_sec": [[0.1, 6.1], [6.4, 7.9]],
        "speech_measurement": {
            "method": "speech_activity_intervals", "detector_fingerprint": "fp",
            "audio_speech_ranges_sec": [[0.1, 6.1], [6.4, 7.9]],
            "speaking_duration_sec": 7.5, "wav_sha256": "wavsha",
        },
    }]


def make_tone_wav(path: Path) -> None:
    import math as _math
    import struct

    rate = 24000
    with wave.open(str(path), "wb") as handle:
        handle.setnchannels(1)
        handle.setsampwidth(2)
        handle.setframerate(rate)
        frames = []
        for index in range(rate * 2):
            t = index / rate
            audible = (0.2 <= t < 0.8) or (1.2 <= t < 1.8)
            value = int(12000 * _math.sin(2 * _math.pi * 220 * t)) if audible else 0
            frames.append(struct.pack("<h", value))
        handle.writeframes(b"".join(frames))


def test_authoring(tmp: Path) -> None:
    print("[authoring]")
    doc = authoring_fixture()
    normalized, errors = validate_authoring(doc, materials=materials_fixture())
    check("valid authoring accepted", not errors, "; ".join(errors))
    check("normalized range is float pair",
          normalized["story_ranges"][0]["source_range_sec"] == [0.0, 10.0]
          and isinstance(normalized["story_ranges"][0]["source_range_sec"][0], float))
    bad = copy.deepcopy(doc)
    bad["units"][0]["required_visual_evidence"] = ["VIS404"]
    bad["units"][0]["keep_original_audio"][0]["placement"] = "inside"
    bad["planned_continuity"]["next_position"]["supported_by_units"] = ["U404"]
    _, errors = validate_authoring(bad, materials=materials_fixture())
    check("unknown visual evidence rejected", any("VIS404" in item for item in errors))
    check("placement enum narrowed", any("before_narration/after_narration" in item for item in errors))
    check("unknown supported_by_units rejected", any("U404" in item for item in errors))
    bad2 = copy.deepcopy(doc)
    bad2["units"][0]["shot_plan"]["slots"][0]["alternatives"][0]["allow_speed_change"] = "yes"
    _, errors = validate_authoring(bad2, materials=materials_fixture())
    check("slot flags must be boolean", any("allow_speed_change" in item for item in errors))

    no_outline = copy.deepcopy(doc)
    no_outline.pop("story_outline")
    _, errors = validate_authoring(no_outline, materials=materials_fixture())
    check("missing story_outline rejected", any("story_outline" in item for item in errors))

    no_beat = copy.deepcopy(doc)
    no_beat["units"][0].pop("beat_id")
    _, errors = validate_authoring(no_beat, materials=materials_fixture())
    check("unit without beat rejected", any("beat_id" in item for item in errors), "; ".join(errors))

    orphan_beat = copy.deepcopy(doc)
    orphan_beat["story_outline"]["beats"].append({"beat_id": "B02", "intent": "未落地"})
    _, errors = validate_authoring(orphan_beat, materials=materials_fixture())
    check("beat without unit rejected", any("B02" in item and "unit 承载" in item for item in errors))

    missing_episode = copy.deepcopy(doc)
    missing_episode["series_understanding"]["episode_summaries"] = []
    _, errors = validate_authoring(missing_episode, materials=materials_fixture())
    check("series understanding must cover this episode",
          any("episode_summaries" in item for item in errors), "; ".join(errors))

    no_evidence = copy.deepcopy(doc)
    no_evidence["series_understanding"]["characters"][0]["evidence"] = []
    _, errors = validate_authoring(no_evidence, materials=materials_fixture())
    check("character without evidence rejected",
          any("evidence" in item for item in errors), "; ".join(errors))


def test_sad(tmp: Path) -> None:
    print("[speech_activity]")
    fp = detector_fingerprint(DEFAULT_PARAMS)
    changed = detector_fingerprint(dict(DEFAULT_PARAMS, noise_db=-20.0))
    check("detector fingerprint deterministic", fp == detector_fingerprint(DEFAULT_PARAMS))
    check("detector fingerprint parameter-sensitive", fp != changed)
    merged = invert_silences([[0.5, 0.8], [0.85, 1.0], [1.5, 1.6]], 2.0,
                             min_speech_sec=0.12, merge_gap_sec=0.22)
    check("short silence merged into speech", merged == [[0.0, 0.5], [1.0, 2.0]], str(merged))
    check("min speech filter applied",
          invert_silences([[0.0, 0.05], [0.06, 2.0]], 2.0, min_speech_sec=0.12) == [])
    wav = tmp / "tone.wav"
    make_tone_wav(wav)
    ffmpeg = str((load_config().get("env") or {}).get("ffmpeg") or "ffmpeg")
    cache_dir = tmp / "cache" / "speech"
    first = detect_speech_ranges(wav, cache_dir=cache_dir, ffmpeg=ffmpeg)
    second = detect_speech_ranges(wav, cache_dir=cache_dir, ffmpeg=ffmpeg)
    check("SAD ranges identical on rerun",
          first["speech_ranges_sec"] == second["speech_ranges_sec"], str(first["speech_ranges_sec"]))
    check("SAD second run cached", first["cached"] is False and second["cached"] is True)
    check("SAD detected two speech islands", len(first["speech_ranges_sec"]) >= 2,
          str(first["speech_ranges_sec"]))
    alternate = detect_speech_ranges(wav, cache_dir=cache_dir, ffmpeg=ffmpeg,
                                     params=dict(DEFAULT_PARAMS, noise_db=-24.0))
    check("parameter change creates new measurement", alternate["detector_fingerprint"] != first["detector_fingerprint"]
          and alternate["cached"] is False)
    check("WAV sha unchanged by detector change", alternate["wav_sha256"] == first["wav_sha256"])


def test_alignment(tmp: Path) -> None:
    print("[alignment]")
    check("06 §1 mapping formula", abs(map_audio_time(6.4, 2.3, 0.0, 1.0) - 8.7) < 1e-9)
    check("06 §1 mapping with rate", abs(map_audio_time(4.0, 1.0, 1.0, 0.8) - 4.75) < 1e-9)
    words = [
        {"start": 0.0, "end": 0.5, "word": "那是三年前"},
        {"start": 0.5, "end": 0.9, "word": "的事情了"},
        {"start": 0.9, "end": 1.4, "word": "现在"},
        {"start": 1.4, "end": 2.0, "word": "重新开始"},
    ]
    cues = align_words_to_text(words, "那是三年前的事情了。现在，重新开始。")
    check("word-timestamp cues split at punctuation",
          len(cues) >= 2 and cues[0]["text"] == "那是三年前的事情了", str(cues))
    noisy_words = [
        {"start": 0.0, "end": 0.4, "word": "只笨"},
        {"start": 0.4, "end": 0.8, "word": "了万局"},
        {"start": 0.8, "end": 1.2, "word": "坚持"},
        {"start": 1.2, "end": 1.6, "word": "要见"},
        {"start": 1.6, "end": 2.0, "word": "即便"},
        {"start": 2.0, "end": 2.4, "word": "最高"},
        {"start": 2.4, "end": 2.8, "word": "的掌关"},
    ]
    noisy_cues = align_words_to_text(
        noisy_words, "直奔龙安局，坚持要见级别最高的长官"
    )
    check("noisy ASR tokens force-align to locked text",
          len(noisy_cues) >= 2
          and "".join(cue["text"] for cue in noisy_cues) == "直奔龙安局坚持要见级别最高的长官",
          str(noisy_cues))
    degraded = align_unit(
        unit_id="U001", text="锁定文案", wav_path=tmp / "missing.wav",
        output_range=[2.3, 4.3], audio_speech_ranges=[[0.1, 1.0], [1.2, 2.0]],
        cache_dir=tmp / "alignment", asr_python="",
    )
    check("failed alignment marked on unit", degraded["status"] == "alignment_failed"
          and degraded["backend"] == "sad_degraded" and degraded["unit_id"] == "U001")
    check("degraded cue uses measured speech, not even split",
          degraded["cues"] == [{"start": 2.4, "end": 4.3, "text": "锁定文案"}], str(degraded["cues"]))
    final = build_final_cues(
        units=[{
            "unit_id": "U001", "narration": "锁定文案", "wav": tmp / "missing.wav",
            "output_range_sec": [2.3, 4.3], "audio_speech_ranges_sec": [[0.1, 2.0]],
        }],
        dialogues=[{"dialogue_id": "DLG001", "output_range_sec": [0.4, 2.2], "text": "我没死？"}],
        cache_dir=tmp / "alignment", asr_python="",
    )
    check("final_cues contain original + narration with ids",
          [cue["kind"] for cue in final["cues"]] == ["original_dialogue", "narration"]
          and final["cues"][0]["cue_id"] == "SUB001")
    check("final_cues fingerprint stable",
          final["fingerprint"] == canonical_json_sha256({
              "cues": final["cues"], "alignment": final["alignment"],
          }))


def solve_fixture(tmp: Path) -> dict:
    authoring = authoring_fixture()
    materials = materials_fixture()
    measured = measured_fixture()
    windows, narrations, spans = step2_cut.place_audio_units(authoring, measured, materials, 0.10)
    segment_kwargs = {
        "authoring": authoring, "materials": materials,
        "subset": {**materials, "sources": [{**materials["sources"][0], "path": str(tmp / "src.mp4")}]},
        "unit_spans": spans, "windows": windows, "target_duration": 10.0,
        "speed_range": [0.90, 1.15], "handoff_gap": 0.10,
    }
    segments = step2_cut.solve_video_segments(**segment_kwargs)
    return {
        "authoring": authoring, "materials": materials, "windows": windows,
        "narrations": narrations, "spans": spans, "segments": segments,
        "measured": measured,
    }


def test_orchestrator(tmp: Path) -> None:
    print("[step2_cut]")
    fixture = solve_fixture(tmp)
    windows, narrations, segments = fixture["windows"], fixture["narrations"], fixture["segments"]
    check("before_narration inequality holds",
          windows[0]["output_range_sec"][1] + 0.10 <= narrations[0]["output_range_sec"][0] + 1e-6)
    check("video mapping rate within [0.90,1.15]",
          all(0.90 <= seg["playback_rate"] <= 1.15 for seg in segments))
    check("source duration / rate == output duration",
          all(abs((seg["source_range_sec"][1] - seg["source_range_sec"][0]) / seg["playback_rate"]
                  - (seg["output_range_sec"][1] - seg["output_range_sec"][0])) < 1e-5
              for seg in segments))
    step2_cut.check_original_windows(windows, segments)
    check("class ① original window carried segment-by-segment", True)
    step2_cut.check_narration_speech(narrations)
    check("class ② narration speech inside placement", True)
    step2_cut.check_timeline_placement(windows, narrations, fixture["spans"], 0.10)
    check("global handoff inequalities hold", True)
    derived = step2_cut.derive_output_speech_ranges([[0.1, 6.1], [6.4, 13.4]], 2.3, 0.0, 1.0)
    check("06 §1 derived output ranges", derived == [[2.4, 8.4], [8.7, 15.7]], str(derived))
    bad = copy.deepcopy(narrations)
    bad[0]["output_speech_ranges_sec"] = [[0.0, 1.0]]
    try:
        step2_cut.check_narration_speech(bad)
        check("out-of-placement speech rejected", False)
    except ValueError:
        check("out-of-placement speech rejected", True)
    final = build_final_cues(
        units=[{
            "unit_id": "U001", "narration": "锁定文案", "wav": tmp / "missing.wav",
            "output_range_sec": narrations[0]["output_range_sec"],
            "audio_speech_ranges_sec": fixture["measured"][0]["audio_speech_ranges_sec"],
        }],
        dialogues=[{**window} for window in windows], cache_dir=tmp / "align2", asr_python="",
    )
    step2_cut.check_final_cues(final["cues"], narrations, windows)
    check("class ③ cues legal across video cuts", True)
    state = {
        "series_id": "SERIES001", "task_id": "RECAP001", "current_revision": 1,
        "rules_snapshot": {
            "narration": {"coverage_threshold": 0.70, "coverage_operator": "gt"},
            "output": {"width": 1080, "height": 1920, "fps": 30},
            "preview": {"width": 540, "height": 960},
        },
        "runtime_snapshot": {"fingerprint": "runtimefp"},
    }
    plan = step2_cut.build_timeline(
        state=state, authoring=fixture["authoring"], materials_fp="materialfp",
        segments=segments, narration_segments=narrations, windows=windows,
        final_cues=final, duration=9.9, preview_path=tmp / "preview" / "review.mp4", review=None,
    )
    check("timeline locked with four input fingerprints",
          plan["status"] == "locked" and set(plan["inputs"]) == {
              "authoring_fingerprint", "selected_materials_fingerprint",
              "runtime_fingerprint", "rules_fingerprint",
          })
    check("composition coordinate space + region ref present",
          all(seg["composition"]["coordinate_space"] == "source_display_pixels"
              and "hard_subtitle_mask" in seg for seg in plan["video_segments"]))
    mutated = copy.deepcopy(plan)
    mutated["preview"]["path"] = "other/review.mp4"
    mutated["lock"]["locked_at"] = "2099-01-01T00:00:00"
    mutated["status"] = "draft"
    check("PLAN_FP excludes preview/lock/status",
          step2_cut.canonical_json_sha256(step2_cut.strip_plan_exclusions(plan)) ==
          step2_cut.canonical_json_sha256(step2_cut.strip_plan_exclusions(mutated)) ==
          plan["lock"]["plan_fingerprint"])
    check("coverage uses unrounded gt threshold",
          plan["coverage"]["passed"] and plan["coverage"]["ratio"] > 0.70,
          str(plan["coverage"]))
    weak = copy.deepcopy(narrations)
    weak[0]["output_speech_ranges_sec"] = [[2.3, 4.0]]
    try:
        step2_cut.build_timeline(
            state=state, authoring=fixture["authoring"], materials_fp="materialfp",
            segments=segments, narration_segments=weak, windows=windows,
            final_cues=final, duration=9.9, preview_path=tmp / "p.mp4", review=None,
        )
        check("coverage below threshold fails clearly", False)
    except ValueError as exc:
        check("coverage below threshold fails clearly", "覆盖率不达标" in str(exc))
    counts_state = {"agent_retry_counts": {}}
    step2_cut.record_semantic_retry(counts_state, "U001", "revision", max_retries=2)
    step2_cut.record_semantic_retry(counts_state, "U001", "revision", max_retries=2)
    try:
        step2_cut.record_semantic_retry(counts_state, "U001", "revision", max_retries=2)
        check("per-unit retry cap enforced", False)
    except ValueError:
        check("per-unit retry cap enforced", True)


def test_preview_smoke(tmp: Path) -> None:
    print("[preview_smoke]")
    import struct
    import subprocess

    ffmpeg = str((load_config().get("env") or {}).get("ffmpeg") or "ffmpeg")
    source = tmp / "preview_src.mp4"
    made = subprocess.run(
        [ffmpeg, "-y", "-loglevel", "error", "-f", "lavfi",
         "-i", "testsrc=duration=2:size=320x240:rate=15", "-pix_fmt", "yuv420p", str(source)],
        capture_output=True, timeout=120,
    )
    if made.returncode != 0:
        check("preview smoke skipped (ffmpeg unavailable)", True)
        return
    audio_dir = tmp / "preview_audio"
    audio_dir.mkdir(parents=True, exist_ok=True)
    wav = audio_dir / "U001.wav"
    with wave.open(str(wav), "wb") as handle:
        handle.setnchannels(1)
        handle.setsampwidth(2)
        handle.setframerate(24000)
        handle.writeframes(b"".join(
            struct.pack("<h", int(8000 * math.sin(2 * math.pi * 220 * i / 24000)))
            for i in range(24000)
        ))
    timeline = {
        "video_segments": [{
            "source_id": "SRC1", "source_range_sec": [0.0, 2.0],
            "output_range_sec": [0.0, 2.0], "playback_rate": 1.0,
        }],
        "narration_segments": [{
            "unit_id": "U001", "path": "preview_audio/U001.wav",
            "audio_range_sec": [0.0, 1.0], "output_range_sec": [0.0, 1.0],
            "playback_rate": 1.0, "gain": 1.0,
        }],
        "source_audio": {"windows": []},
        "subtitles": {"final_cues": [{
            "cue_id": "SUB001", "output_range_sec": [0.2, 0.9], "text": "预览测试",
        }]},
    }
    output = step2_cut.render_preview(
        timeline=timeline, revision_dir=tmp, series_dir=tmp,
        cfg={"env": {"ffmpeg": ffmpeg}},
        materials={"sources": [{"source_id": "SRC1", "path": str(source)}]}, max_duration=2.0,
    )
    check("540x960 preview generated via shared filter chain",
          output.is_file() and output.stat().st_size > 0)


def test_voice_unification() -> None:
    print("[voice_unification]")
    check("calm_explain/instruct2 constants shared",
          NARRATION_PRESET == "calm_explain" and NARRATION_MODE == "instruct2"
          and CALM_NARRATOR_TONE == NARRATOR_TONE)
    resolved = resolve_voice("", None, preset=NARRATION_PRESET, mode=NARRATION_MODE)
    check("resolve_voice binds explicit expression",
          resolved["preset"] == NARRATION_PRESET and resolved["mode"] == NARRATION_MODE)
    legacy = resolve_voice("", None)
    check("catalog default stays zero_shot for unrelated callers",
          legacy["preset"] == "short_video_stable" and legacy["mode"] == "zero_shot")
    digest = narrator_cache_sha256(
        voice_id="V", reference_sha256="ref", reference_text="文本", preset_sha256="preset",
        speed=1.13, sentence_gap_ms=100, seed=2026,
    )
    variants = [
        narrator_cache_sha256(voice_id="V", reference_sha256="ref", reference_text="文本",
                              preset_sha256="preset", speed=speed, sentence_gap_ms=gap, seed=seed)
        for speed, gap, seed in ((1.14, 100, 2026), (1.13, 120, 2026), (1.13, 100, 2027))
    ]
    check("TTS cache digest binds speed/gap/seed", all(value != digest for value in variants))
    class FakeProvider:
        @staticmethod
        def default_controls(segment):
            return "+0%", "+0Hz"
    class FakeStage:
        def __init__(self):
            self.index_provider = FakeProvider()
        @staticmethod
        def _provider_prosody_request(_engine, _rate, _pitch, emotion):
            return {"emotion": emotion} if emotion else {}
        @staticmethod
        def _run_tts_engine(**_kwargs):
            return None
    fake_stage = FakeStage()
    install_local_emotion_bridge(fake_stage, emotion_config_sha256="cfgsha")
    request = fake_stage._provider_prosody_request("index-tts", "+0%", "+0Hz", NARRATION_PRESET)
    check("emotion bridge injects calm_explain cache key",
          request.get("emotion") == NARRATION_PRESET
          and request.get("emotion_config_sha256") == "cfgsha", str(request))


def test_tail_preserved_window(tmp: Path) -> None:
    """A preserved line after the narration must anchor the unit's last slot."""
    print("[tail preserved window]")
    materials = {
        "sources": [{"source_id": "SRC001", "path": "dummy.mp4", "sha256": "abc",
                     "width": 1080, "height": 1920}],
        "dialogues": [{"dialogue_id": "DLG002", "source_id": "SRC001",
                       "source_range_sec": [8.0, 9.5], "text": "你怎么在这"}],
        "visual_evidence": [],
        "shots": [
            {"shot_id": "SH003", "source_id": "SRC001", "source_range_sec": [0.0, 3.0]},
            {"shot_id": "SH004", "source_id": "SRC001", "source_range_sec": [3.0, 8.0]},
            {"shot_id": "SH005", "source_id": "SRC001", "source_range_sec": [8.0, 9.5]},
        ],
        "hard_subtitle_regions": [],
    }
    authoring = {
        "schema_version": 1, "series_id": "SERIES001", "task_id": "RECAP001", "revision": 1,
        "story_ranges": [], "planned_continuity": {},
        "units": [{
            "unit_id": "U001", "narrative_goal": "门口相遇", "emotion": NARRATION_PRESET,
            "narration": "走廊里有人推门出来。",
            "shot_plan": {"allow_reorder": False, "slots": [
                {"slot_id": "SLOT001", "required": True, "alternatives": [
                    {"shot_id": "SH003", "allowed_source_range_sec": [0.0, 3.0],
                     "reason": "走廊", "allow_trim": True, "allow_speed_change": True}]},
                {"slot_id": "SLOT002", "required": True, "alternatives": [
                    {"shot_id": "SH004", "allowed_source_range_sec": [3.0, 8.0],
                     "reason": "开门", "allow_trim": True, "allow_speed_change": True}]},
                {"slot_id": "SLOT003", "required": True, "alternatives": [
                    {"shot_id": "SH005", "allowed_source_range_sec": [8.0, 9.5],
                     "reason": "必保原声承载", "allow_trim": True, "allow_speed_change": False}]},
            ]},
            "required_visual_evidence": [],
            "keep_original_audio": [{"dialogue_id": "DLG002", "placement": "after_narration"}],
        }],
    }
    measured = [{
        "unit_id": "U001", "narration": "走廊里有人推门出来。", "emotion": NARRATION_PRESET,
        "wav": str(tmp / "u001.wav"), "audio_sha256": "wavsha", "tts_cache_key": "ttskey",
        "audio_duration": 6.0, "audio_speech_ranges_sec": [[0.1, 5.9]],
        "speech_measurement": {
            "method": "speech_activity_intervals", "detector_fingerprint": "fp",
            "audio_speech_ranges_sec": [[0.1, 5.9]], "speaking_duration_sec": 5.8,
            "wav_sha256": "wavsha",
        },
    }]
    windows, narrations, spans = step2_cut.place_audio_units(authoring, measured, materials, 0.10)
    segments = step2_cut.solve_video_segments(
        authoring=authoring, materials=materials,
        subset={**materials, "sources": [{**materials["sources"][0], "path": str(tmp / "src.mp4")}]},
        unit_spans=spans, windows=windows, target_duration=spans["U001"]["end"],
        speed_range=[0.90, 1.15], handoff_gap=0.10,
    )
    step2_cut.check_original_windows(windows, segments)
    carrier = segments[-1]
    check("tail window carried by the anchored slot",
          carrier["shot_id"] == "SH005" and carrier["playback_rate"] == 1.0
          and carrier["output_range_sec"] == [round(windows[0]["output_range_sec"][0], 6),
                                              round(windows[0]["output_range_sec"][1], 6)]
          and carrier["source_range_sec"] == [8.0, 9.5], str(carrier))
    check("free slots stop where the preserved line starts",
          segments[1]["output_range_sec"][1] == round(windows[0]["output_range_sec"][0], 6),
          str([seg["output_range_sec"] for seg in segments]))
    check("tail-window unit fills its whole span",
          abs(segments[-1]["output_range_sec"][1] - spans["U001"]["end"]) < 1e-6,
          str(segments[-1]["output_range_sec"]))


def test_duration_tolerance(tmp: Path) -> None:
    materials = materials_fixture()
    authoring = {"units": [{
        "unit_id": "U001", "narrative_goal": "走廊", "emotion": NARRATION_PRESET,
        "narration": "走廊里有人推门出来。",
        "shot_plan": {"allow_reorder": False, "slots": [
            {"slot_id": "SLOT001", "required": False, "alternatives": [
                {"shot_id": "SH002", "allowed_source_range_sec": [4.0, 10.0],
                 "reason": "走廊", "allow_trim": False, "allow_speed_change": False}]},
        ]},
        "keep_original_audio": [],
    }]}
    kwargs = {
        "authoring": authoring, "materials": materials,
        "subset": {**materials, "sources": [{**materials["sources"][0], "path": str(tmp / "src.mp4")}]},
        "unit_spans": {"U001": {"start": 0.0, "end": 6.0, "after": []}},
        "windows": [], "target_duration": 6.4,
        "speed_range": [0.90, 1.15], "handoff_gap": 0.10,
    }
    try:
        step2_cut.solve_video_segments(**kwargs)
        check("default 2% rejects 6.7% duration drift", False)
    except ValueError:
        check("default 2% rejects 6.7% duration drift", True)
    segments = step2_cut.solve_video_segments(**kwargs, duration_tolerance_ratio=0.10)
    check("declared 10% tolerance accepts the same plan",
          abs(segments[-1]["output_range_sec"][1] - 6.0) < 1e-6, str(segments[-1]))


def test_timeline_placement_tolerance() -> None:
    narration = [
        {"unit_id": "U001", "output_range_sec": [49.06, 58.53]},
        {"unit_id": "U002", "output_range_sec": [59.73, 65.55]},
    ]
    spans = {
        "U001": {"start": 49.06, "end": 59.63, "narration_output_range_sec": [49.06, 58.53],
                 "before": [], "after": []},
        "U002": {"start": 59.73, "end": 65.55, "narration_output_range_sec": [59.73, 65.55],
                 "before": [], "after": []},
    }
    adjacent = {"dialogue_id": "DLG072", "output_range_sec": [58.63, 59.63]}
    spans["U001"]["after"] = [adjacent]
    try:
        step2_cut.check_timeline_placement([adjacent], narration, spans, 0.10)
        check("gap-aligned after_narration window is not a float-residue conflict", True)
    except ValueError as exc:
        check("gap-aligned after_narration window is not a float-residue conflict", False, str(exc))
    overlaps = {"dialogue_id": "DLG072", "output_range_sec": [58.63, 59.68]}
    spans["U001"]["after"] = [overlaps]
    try:
        step2_cut.check_timeline_placement([overlaps], narration, spans, 0.10)
        check("real overlap with the next narration still fails", False)
    except ValueError:
        check("real overlap with the next narration still fails", True)


def test_proportional_pacing(tmp: Path) -> None:
    materials = materials_fixture()
    authoring = {"units": [{
        "unit_id": "U001", "narrative_goal": "走廊", "emotion": NARRATION_PRESET,
        "narration": "走廊里有人推门出来。",
        "shot_plan": {"allow_reorder": False, "slots": [
            {"slot_id": "SLOT001", "required": False, "alternatives": [
                {"shot_id": "SH001", "allowed_source_range_sec": [0.0, 4.0],
                 "reason": "短镜", "allow_trim": True, "allow_speed_change": True}]},
            {"slot_id": "SLOT002", "required": False, "alternatives": [
                {"shot_id": "SH002", "allowed_source_range_sec": [4.0, 10.0],
                 "reason": "长镜", "allow_trim": True, "allow_speed_change": True}]},
        ]},
        "keep_original_audio": [],
    }]}
    measured = [{
        "unit_id": "U001", "narration": "走廊里有人推门出来。", "emotion": NARRATION_PRESET,
        "wav": str(tmp / "u001.wav"), "audio_sha256": "wavsha", "tts_cache_key": "ttskey",
        "audio_duration": 9.0, "audio_speech_ranges_sec": [[0.1, 8.9]],
        "speech_measurement": {
            "method": "speech_activity_intervals", "detector_fingerprint": "fp",
            "audio_speech_ranges_sec": [[0.1, 8.9]], "speaking_duration_sec": 8.8,
            "wav_sha256": "wavsha",
        },
    }]
    windows, _, spans = step2_cut.place_audio_units(authoring, measured, materials, 0.10)
    segments = step2_cut.solve_video_segments(
        authoring=authoring, materials=materials,
        subset={**materials, "sources": [{**materials["sources"][0], "path": str(tmp / "src.mp4")}]},
        unit_spans=spans, windows=windows, target_duration=9.0,
        speed_range=[0.90, 1.15], handoff_gap=0.10, duration_tolerance_ratio=0.10,
    )
    outs = [round(seg["output_range_sec"][1] - seg["output_range_sec"][0], 3) for seg in segments]
    check("slots keep their own length share, not an equal split",
          outs == [3.6, 5.4], str(outs))
    check("long slot absorbs the remainder with a bounded rate",
          abs(segments[1]["playback_rate"] - 1.1111) < 1e-3, str(segments[1]["playback_rate"]))


def test_tail_frame_guard() -> None:
    segments = [{"segment_id": "V001", "source_id": "SRC001",
                 "source_range_sec": [0.0, 6.0], "output_range_sec": [0.0, 6.0]}]
    narration = [{"unit_id": "U001", "output_range_sec": [0.0, 6.0]}]
    one_frame = 1.0 / 30
    freezes = step2_cut.plan_freeze_segments(
        segments=segments, windows=[], narration_segments=narration,
        duration=round(6.0 + one_frame, 6), fps=30,
    )
    check("one reserved frame of tail slack is recorded as a freeze",
          len(freezes) == 1 and abs(freezes[0]["duration_sec"] - one_frame) < 1e-6,
          str(freezes))
    check("a plan that ends exactly on the last sample needs no freeze",
          step2_cut.plan_freeze_segments(
              segments=segments, windows=[], narration_segments=narration,
              duration=6.0, fps=30,
          ) == [])


def main() -> int:
    with tempfile.TemporaryDirectory(prefix="autocut_batch2_test_") as temp:
        tmp = Path(temp)
        test_authoring(tmp)
        test_sad(tmp)
        test_alignment(tmp)
        test_orchestrator(tmp)
        test_preview_smoke(tmp)
        test_tail_preserved_window(tmp)
        test_duration_tolerance(tmp)
        test_timeline_placement_tolerance()
        test_proportional_pacing(tmp)
        test_tail_frame_guard()
        test_voice_unification()
    print(f"\nRESULT: {PASS} passed, {FAIL} failed")
    return 0 if FAIL == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())
