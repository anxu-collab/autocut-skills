"""Behavioral contracts for the opt-in animated-drama recap extension."""
from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

SCRIPTS = Path(__file__).resolve().parents[1] / "scripts"
if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))


def test_manju_task_persists_mode_without_changing_default(tmp_path):
    from lib.recap_core import create_task, load_task
    from lib.runtime import load_config

    src = tmp_path / "story_001.mp4"
    src.write_bytes(b"source")
    info = {"title": "漫剧测试", "media": [src], "timeline_maps": {}}
    cfg = load_config()
    normal = create_task(work_root=tmp_path, sources_info=info, target_minutes=1, voice="V027", cfg=cfg)
    manju = create_task(work_root=tmp_path, sources_info=info, target_minutes=3.25, voice="V027", cfg=cfg, genre="manju")
    assert load_task(normal)["genre"] == "short_drama"
    assert load_task(manju)["genre"] == "manju"
    assert load_task(manju)["target_minutes"] == 3.25
    for minutes in (2.5, 5.0):
        create_task(work_root=tmp_path, sources_info=info, target_minutes=minutes, voice="V027", cfg=cfg, genre="manju")
    from lib.manju import manju_duration_advice, validate_manju_output_seconds
    validate_manju_output_seconds(300.0)
    assert "拆" in manju_duration_advice(300.0)
    with pytest.raises(ValueError, match="正数"):
        validate_manju_output_seconds(0)


def test_manju_clip_brief_points_to_one_local_dialogue_index(tmp_path):
    from lib.recap_core import build_clip_brief
    from lib.runtime import atomic_write_json, read_json

    source_dir = tmp_path / "sources" / "one"
    source_dir.mkdir(parents=True)
    atomic_write_json(tmp_path / "autocut_task.json", {"genre": "manju", "title": "测试", "target_minutes": 3.25})
    atomic_write_json(tmp_path / "multi_source_manifest.json", {"sources": [{
        "source_id": "S01", "source_path": "source.mp4", "source_work_dir": "sources/one",
    }]})
    cue = {"start": 1.0, "end": 2.0, "text": "原片对白"}
    atomic_write_json(source_dir / "asr_result.json", [cue])
    brief = read_json(build_clip_brief(tmp_path))
    index = read_json(tmp_path / "source_dialogue_index.json")
    assert brief["sources"][0]["cue_count"] == 1
    assert "cues" not in brief["sources"][0]
    assert index["sources"][0]["cues"] == [cue]
    assert brief["source_dialogue_index"] == str(tmp_path / "source_dialogue_index.json")


def test_manju_step2_plans_without_video_render(tmp_path, monkeypatch):
    import step2_cut
    from lib.runtime import atomic_write_json, read_json

    task_path = tmp_path / "autocut_task.json"
    atomic_write_json(task_path, {"genre": "manju"})
    atomic_write_json(tmp_path / "clip_plan.json", {"clips": [{"source_id": "S01", "start": 0, "end": 8}]})
    atomic_write_json(tmp_path / "recap_story_plan.json", {"narrative_beats": [{"id": "n1"}]})
    atomic_write_json(tmp_path / "story_script.json", {"units": []})
    atomic_write_json(tmp_path / "story_voice_measurement.json", {"segments": []})
    atomic_write_json(tmp_path / "narration.json", [{"start": 10, "end": 20}])
    monkeypatch.setattr(step2_cut, "load_task", lambda _: {"genre": "manju", "target_minutes": 3.25, "title": "测试"})
    monkeypatch.setattr(step2_cut, "load_config", lambda _: {"recap": {"narration_group_window_sec": 90}})
    monkeypatch.setattr(step2_cut, "validate_clip_plan", lambda _: {"clips": [{"source_id": "S01", "start": 0, "end": 8}]})
    monkeypatch.setattr(step2_cut, "validate_story_index", lambda *_a, **_kw: None)
    monkeypatch.setattr(step2_cut, "validate_manju_plan", lambda _: None)
    monkeypatch.setattr(step2_cut, "validate_manju_edit_plan", lambda *_a, **_kw: None)
    monkeypatch.setattr(step2_cut, "calibrate_voice", lambda *_a: {"characters_per_second": 4.7})
    monkeypatch.setattr(step2_cut, "protected_audio", lambda _: [{"start": 0.0, "end": 1.0}])
    monkeypatch.setattr(step2_cut, "build_narration_brief", lambda *_a, **_kw: tmp_path / "agent_brief_narration.json")
    monkeypatch.setattr(step2_cut, "validate_story_arrangement", lambda *_a: {"story_units": 2})
    monkeypatch.setattr(step2_cut, "run_upstream_skill", lambda *_a: pytest.fail("video render must not run"))
    monkeypatch.setattr(step2_cut, "print_json_result", lambda _: None)

    def normalized(_):
        atomic_write_json(tmp_path / "clip_plan_validated.json", {"total_duration": 195, "clips": [{"source_id": "S01"}]})

    monkeypatch.setattr(step2_cut, "normalize_clip_plan_without_render", normalized)
    assert step2_cut.main(["--task", str(task_path)]) == 0
    assert read_json(tmp_path / "preflight_lock.json")["video_rendered"] is False
    assert not (tmp_path / "edited_source.mp4").exists()


def test_manju_source_vocals_only_in_protected_dialogue():
    from lib.stem_mix import build_protected_vocal_expr

    plan = {"qc": {"required_evidence": {"nodes": [
        {"track": "audio", "occurrences": [{"start": 4.5, "end": 7.25}]},
        {"track": "audio", "occurrences": [{"start": 20, "end": 23}]},
    ]}}}
    expr = build_protected_vocal_expr(plan)
    assert "gte(t,4.500000)*lt(t,7.250000)" in expr
    assert "gte(t,20.000000)*lt(t,23.000000)" in expr
    with pytest.raises(ValueError, match="必保原声窗口"):
        build_protected_vocal_expr({"qc": {}})


def test_story_script_is_written_and_voiced_before_shot_timing(tmp_path):
    from lib.runtime import atomic_write_json, read_json, sha256
    from lib.story_first import validate_story_arrangement, validate_story_script, write_voice_probe

    atomic_write_json(tmp_path / "multi_source_manifest.json", {"sources": [{"source_id": "S01"}]})
    atomic_write_json(tmp_path / "story_index.json", {"beats": [{"id": "b1"}]})
    atomic_write_json(tmp_path / "recap_story_plan.json", {"pov": "第三人称", "hook": "报告反转", "spine": "真假身份", "chapters": ["追查"], "narrative_beats": [
        {"id": f"n{i}", "role": role, "summary": role, "index_beat_ids": ["b1"]}
        for i, role in enumerate(("hook", "setup", "turn", "cliffhanger"), 1)
    ]})
    story = {"schema": "autocut_recap_story_script_v1", "pov": "第三人称", "core_conflict": "真假身份", "units": [
        {"id": "u1", "kind": "narration", "narrative_beat_id": "n1", "evidence_beat_ids": ["b1"],
         "visual_intent": "先见到报告", "text": "他以为答案到手，结果才刚开始。", "emotion": "calm_explain"},
        {"id": "u2", "kind": "original_dialogue", "narrative_beat_id": "n1", "evidence_beat_ids": ["b1"],
         "visual_intent": "保留追问", "source_id": "S01", "start": 10, "end": 12, "text": "孩子在哪？"},
    ]}
    atomic_write_json(tmp_path / "story_script.json", story)
    validated = validate_story_script(tmp_path, available_emotions={"calm_explain"})
    assert read_json(write_voice_probe(tmp_path, validated))[0]["story_unit_id"] == "u1"
    plan_doc = read_json(tmp_path / "recap_story_plan.json")
    plan_doc["narrative_beats"][1]["index_beat_ids"] = ["missing"]
    atomic_write_json(tmp_path / "recap_story_plan.json", plan_doc)
    with pytest.raises(ValueError, match="配音前叙事节点.*真实剧情索引"):
        validate_story_script(tmp_path, available_emotions={"calm_explain"})
    plan_doc["narrative_beats"][1]["index_beat_ids"] = ["b1"]
    atomic_write_json(tmp_path / "recap_story_plan.json", plan_doc)
    atomic_write_json(tmp_path / "story_voice_measurement.json", {
        "story_script_sha256": sha256(tmp_path / "story_script.json"),
        "segments": [{"story_unit_id": "u1", "audio_duration": 2.0}],
    })
    atomic_write_json(tmp_path / "narration.json", [{
        "story_unit_id": "u1", "start": 0, "end": 2.5,
        "narration": story["units"][0]["text"], "emotion": "calm_explain", "narrative_beat_id": "n1",
    }])
    atomic_write_json(tmp_path / "clip_plan.json", {"required_evidence": {"nodes": [{
        "id": "u2", "track": "audio", "source_id": "S01", "start": 9.8, "end": 12.3,
    }]}})
    plan = {"qc": {"required_evidence": {"nodes": [{"id": "u2", "occurrences": [{"start": 4, "end": 6.5}]}]}}}
    assert validate_story_arrangement(tmp_path, plan)["story_units"] == 2
    atomic_write_json(tmp_path / "narration.json", [{
        "story_unit_id": "u1", "start": 0, "end": 2.5,
        "narration": "把原声照念一遍", "emotion": "calm_explain", "narrative_beat_id": "n1",
    }])
    with pytest.raises(ValueError, match="不一致"):
        validate_story_arrangement(tmp_path, plan)


def test_story_voice_measurement_reuses_cached_audio_without_model(tmp_path, monkeypatch):
    import step_story_voice
    from lib.runtime import atomic_write_json, sha256

    task = tmp_path / "autocut_task.json"
    script = tmp_path / "story_script.json"
    audio = tmp_path / "take.wav"
    atomic_write_json(task, {"genre": "manju"})
    atomic_write_json(script, {"schema": "autocut_recap_story_script_v1", "units": []})
    audio.write_bytes(b"voice")
    atomic_write_json(tmp_path / "story_voice_measurement.json", {
        "story_script_sha256": sha256(script), "task_sha256": sha256(task),
        "adapter_sha256": sha256(step_story_voice.ADAPTER_PATH),
        "emotion_presets_sha256": "preset",
        "segments": [{"story_unit_id": "u1", "audio_path": str(audio), "audio_sha256": sha256(audio), "audio_duration": 2.0}],
    })
    monkeypatch.setattr(step_story_voice, "load_task", lambda _: {"genre": "manju"})
    monkeypatch.setattr(step_story_voice, "discover_cosyvoice_root", lambda _: tmp_path)
    monkeypatch.setattr(step_story_voice, "emotion_preset_info", lambda _: ({"calm_explain"}, "preset"))
    monkeypatch.setattr(step_story_voice, "validate_story_script", lambda *_a, **_kw: {"units": []})
    monkeypatch.setattr(step_story_voice, "require_gpu_ready", lambda _: pytest.fail("cache hit must not load model"))
    monkeypatch.setattr(step_story_voice, "run_isolated", lambda *_a, **_kw: pytest.fail("cache hit must not synthesize"))
    monkeypatch.setattr(step_story_voice, "print_json_result", lambda _: None)
    assert step_story_voice.main(["--task", str(task)]) == 0


def test_manju_plan_requires_creative_outputs(tmp_path):
    from lib.manju import validate_manju_plan

    with pytest.raises(ValueError, match="recap_story_plan.json"):
        validate_manju_plan(tmp_path)
    (tmp_path / "recap_story_plan.json").write_text(json.dumps({"pov": "第三人称", "hook": "她认出失散的哥哥，却先听见他要抓自己", "spine": "兄妹误会后和解", "chapters": ["误会", "和解"], "narrative_beats": [{"id": f"n{i}", "role": role, "summary": role, "index_beat_ids": ["b1"]} for i, role in enumerate(("hook", "setup", "turn", "payoff"))]}), encoding="utf-8")
    (tmp_path / "story_index.json").write_text(json.dumps({"beats": [{"id": "b1"}]}), encoding="utf-8")
    with pytest.raises(ValueError, match="visual_audio_board.json"):
        validate_manju_plan(tmp_path)
    (tmp_path / "visual_audio_board.json").write_text(json.dumps({"clips": [{"source_id": "S01", "reason": "兄妹争执", "character_emotion": "惊讶", "emotion_evidence": "她后退并停住", "narrative_beat_id": "n1"}]}), encoding="utf-8")
    validate_manju_plan(tmp_path)


def test_required_story_index_checks_coverage_evidence_and_character_aliases(tmp_path):
    from lib.manju import validate_story_index
    from lib.runtime import atomic_write_json

    atomic_write_json(tmp_path / "multi_source_manifest.json", {"sources": [{"source_id": "S01"}, {"source_id": "S02"}]})
    with pytest.raises(FileNotFoundError, match="story_index.json"):
        validate_story_index(tmp_path)
    index = {
        "schema": "autocut_recap_story_index_v1",
        "characters": [{"name": "阿月", "aliases": ["小月"], "evidence": [{"source_id": "S01", "start": 1, "end": 3}]}],
        "beats": [
            {"id": "b1", "source_id": "S01", "start": 1, "end": 3, "summary": "阿月寻找哥哥", "kind": "setup"},
            {"id": "b2", "source_id": "S02", "start": 4, "end": 8, "summary": "兄妹重逢", "kind": "reversal"},
        ],
    }
    atomic_write_json(tmp_path / "story_index.json", index)
    assert validate_story_index(tmp_path, selected_source_ids={"S01", "S02"})["beats"][1]["source_id"] == "S02"
    index["beats"].pop(0)
    atomic_write_json(tmp_path / "story_index.json", index)
    with pytest.raises(ValueError, match="缺少入选原集"):
        validate_story_index(tmp_path, selected_source_ids={"S01", "S02"})
    index["beats"][0]["source_id"] = "S03"
    atomic_write_json(tmp_path / "story_index.json", index)
    with pytest.raises(ValueError, match="S03"):
        validate_story_index(tmp_path)
    index["beats"][0]["source_id"] = "S02"
    index["characters"].append({"name": "小月", "aliases": [], "evidence": [{"source_id": "S02", "start": 4, "end": 8}]})
    atomic_write_json(tmp_path / "story_index.json", index)
    with pytest.raises(ValueError, match="称呼"):
        validate_story_index(tmp_path)


def test_manju_edit_plan_rejects_unedited_runs_and_sparse_cuts():
    from lib.manju import validate_manju_edit_plan

    def clip(source_id, start, end):
        return {"source_id": source_id, "start": start, "end": end, "reason": "推动剧情的证据"}

    with pytest.raises(ValueError, match="连续保留"):
        validate_manju_edit_plan({"clips": [clip("S01", 0, 20)]})
    with pytest.raises(ValueError, match="拆行伪装剪辑"):
        validate_manju_edit_plan({"clips": [clip("S01", 0, 10), clip("S01", 10, 20)]})
    with pytest.raises(ValueError, match="选镜过疏"):
        validate_manju_edit_plan({"clips": [clip("S01", 0, 10), clip("S02", 0, 10)]})
    validate_manju_edit_plan({"clips": [clip("S01", 0, 7), clip("S02", 10, 17), clip("S01", 30, 37)]})


def test_manju_narrative_mapping_and_voiceover_coverage(tmp_path):
    from lib.manju import validate_manju_edit_plan, validate_manju_narration, validate_manju_voiceover_coverage
    from lib.runtime import atomic_write_json

    plan = {"clips": [{"source_id": "S01", "start": i * 8, "end": i * 8 + 7,
                       "reason": "推进冲突", "narrative_beat_id": "n1"} for i in range(3)]}
    validate_manju_edit_plan(plan, narrative_beat_ids={"n1"})
    plan["clips"][0]["narrative_beat_id"] = "unknown"
    with pytest.raises(ValueError, match="重组剧情节点"):
        validate_manju_edit_plan(plan, narrative_beat_ids={"n1"})
    line = {"start": 0, "end": 5, "narration": "反转来了。", "emotion": "calm_explain"}
    with pytest.raises(ValueError, match="重组剧情节点"):
        validate_manju_narration([line], available_emotions={"calm_explain"}, narrative_beat_ids={"n1"})
    atomic_write_json(tmp_path / "tts_meta.json", {"segments": [{"audio_duration": 100}]})
    assert 0 < validate_manju_voiceover_coverage(tmp_path, 195) < 0.60
    atomic_write_json(tmp_path / "tts_meta.json", {"segments": [{"audio_duration": 120}]})
    assert validate_manju_voiceover_coverage(tmp_path, 195) > 0.60


def test_optional_editorial_review_stays_pending_until_checked(tmp_path):
    from lib.manju import prepare_editorial_review, validate_editorial_review

    path = prepare_editorial_review(tmp_path, video_path=tmp_path / "final.mp4")
    doc = json.loads(path.read_text(encoding="utf-8"))
    assert doc["status"] == "pending"
    with pytest.raises(ValueError, match="未完成"):
        validate_editorial_review(path)
    for check in doc["checks"]:
        check["result"] = "pass"
        check["note"] = "已复看"
    path.write_text(json.dumps(doc, ensure_ascii=False), encoding="utf-8")
    assert validate_editorial_review(path)["status"] == "pass"


def test_optional_jianying_export_produces_editable_draft_files(tmp_path):
    from lib.optional_exports import export_jianying
    from lib.runtime import atomic_write_json

    timeline = tmp_path / "timeline.json"
    atomic_write_json(timeline, {
        "schema_version": 2,
        "canvas": {"width": 1080, "height": 1920, "fps": 25},
        "duration": 1.0,
        "tracks": [{"kind": "text", "name": "旁白字幕", "segments": [
            {"timeline_start": 0.0, "timeline_end": 1.0, "text": "反转来了"}
        ]}],
    })
    draft = export_jianying(timeline, tmp_path / "delivery", name="漫剧草稿")
    for filename in ("draft_content.json", "draft_info.json", "draft_meta_info.json"):
        assert (draft / filename).is_file()
    content = json.loads((draft / "draft_content.json").read_text(encoding="utf-8"))
    assert content["name"] == "漫剧草稿"


def test_optional_jianying_export_rejects_invalid_timeline(tmp_path):
    from lib.optional_exports import export_jianying

    timeline = tmp_path / "timeline.json"
    timeline.write_text("{}", encoding="utf-8")
    with pytest.raises(RuntimeError, match="剪映"):
        export_jianying(timeline, tmp_path / "delivery", name="坏草稿")


def test_editorial_review_is_bound_to_final_video_and_can_close_manifest(tmp_path):
    from editorial_review import check_review
    from lib.manju import prepare_editorial_review
    from lib.runtime import atomic_write_json, read_json, sha256

    video = tmp_path / "final.mp4"
    video.write_bytes(b"first-render")
    review = prepare_editorial_review(tmp_path, video_path=video, video_sha256=sha256(video))
    doc = read_json(review)
    for check in doc["checks"]:
        check.update(result="pass", note="已按成片复看")
    atomic_write_json(review, doc)
    manifest_path = tmp_path / "recap_delivery_manifest.json"
    atomic_write_json(manifest_path, {
        "video": {"path": str(video), "sha256": sha256(video)},
        "files": {"editorial_review_json": str(review)},
        "editorial_review_status": "pending",
    })
    assert check_review(manifest_path)["editorial_review_status"] == "pass"
    video.write_bytes(b"second-render")
    with pytest.raises(ValueError, match="已变更"):
        check_review(manifest_path)


def test_rerender_creates_a_new_review_without_overwriting_old_notes(tmp_path):
    from lib.manju import prepare_editorial_review

    video = tmp_path / "final.mp4"
    first = prepare_editorial_review(tmp_path, video_path=video, video_sha256="a" * 64)
    first.write_text('{"reviewer_note":"keep"}', encoding="utf-8")
    second = prepare_editorial_review(tmp_path, video_path=video, video_sha256="b" * 64)
    assert second != first
    assert "keep" in first.read_text(encoding="utf-8")


def test_manju_narration_requires_supported_short_emotional_takes():
    from lib.manju import validate_manju_narration

    line = {"start": 0.0, "end": 8.0, "narration": "她刚想开口，哥哥先把门关上。", "overlaps_speech": False}
    with pytest.raises(ValueError, match="emotion"):
        validate_manju_narration([line], available_emotions={"sudden_notice"})
    assert validate_manju_narration([{**line, "emotion": "sudden_notice"}], available_emotions={"sudden_notice"}) == 1
    with pytest.raises(ValueError, match="不支持"):
        validate_manju_narration([{**line, "emotion": "made_up"}], available_emotions={"sudden_notice"})
    with pytest.raises(ValueError, match="过长"):
        validate_manju_narration([{**line, "end": 21.0, "emotion": "sudden_notice"}], available_emotions={"sudden_notice"})
    with pytest.raises(ValueError, match="舞台指令"):
        validate_manju_narration([{**line, "narration": "（震惊）她关上门。", "emotion": "sudden_notice"}], available_emotions={"sudden_notice"})


def test_local_emotion_bridge_routes_emotion_and_separates_cache():
    from types import SimpleNamespace
    from lib.emotion_bridge import install_local_emotion_bridge

    received = []
    stage = SimpleNamespace()
    stage.index_provider = SimpleNamespace(default_controls=lambda seg: ("+0%", "+0Hz"))
    stage._provider_prosody_request = lambda engine, rate, pitch, emotion: {}

    def run(engine, text, output, **kwargs):
        received.append(active_emotion())
        return "ok"

    stage._run_tts_engine = run
    active_emotion = install_local_emotion_bridge(stage, emotion_config_sha256="abc123")
    assert stage.index_provider.default_controls({"emotion": "amused_tease"}) == ("+0%", "+0Hz")
    assert stage._provider_prosody_request("index-tts", "+0%", "+0Hz", "amused_tease") != stage._provider_prosody_request("index-tts", "+0%", "+0Hz", "sudden_notice")
    assert stage._run_tts_engine("index-tts", "一段话", "a.wav", emotion="amused_tease") == "ok"
    assert received == ["amused_tease"]
    assert active_emotion() is None


def test_tts_task_environment_ignores_broken_user_site_packages(tmp_path):
    from lib.recap_core import task_environment

    env = task_environment(tmp_path / "autocut_task.json", data={})
    assert env["PYTHONNOUSERSITE"] == "1"


def test_manju_render_requires_every_authored_emotion_in_tts_output(tmp_path):
    from lib.manju import validate_manju_tts_output
    from lib.runtime import atomic_write_json, sha256

    audio = tmp_path / "narr_000.wav"
    audio.write_bytes(b"RIFF-test")
    script = [{"start": 0, "end": 8, "narration": "她回来了。", "emotion": "sudden_notice"}]
    atomic_write_json(tmp_path / "narration.json", script)
    meta = {"segments": [{"index": 0, "emotion": "sudden_notice", "audio_path": str(audio), "audio_duration": 2.0}], "failures": [], "autocut_narration_sha256": sha256(tmp_path / "narration.json"), "autocut_emotion_presets_sha256": "preset-a"}
    atomic_write_json(tmp_path / "tts_meta.json", meta)
    assert validate_manju_tts_output(tmp_path, script, emotion_presets_sha256="preset-a") == 1
    meta["segments"][0]["emotion"] = "neutral"
    atomic_write_json(tmp_path / "tts_meta.json", meta)
    with pytest.raises(ValueError, match="情绪标签"):
        validate_manju_tts_output(tmp_path, script)
    meta["segments"][0]["emotion"] = "sudden_notice"
    atomic_write_json(tmp_path / "tts_meta.json", meta)
    atomic_write_json(tmp_path / "narration.json", [{**script[0], "narration": "她又回来了。"}])
    with pytest.raises(ValueError, match="文案已变更"):
        validate_manju_tts_output(tmp_path, script)
    atomic_write_json(tmp_path / "narration.json", script)
    with pytest.raises(ValueError, match="情绪模板已变更"):
        validate_manju_tts_output(tmp_path, script, emotion_presets_sha256="preset-b")


def test_manju_briefs_carry_visual_evidence_and_local_emotion_choices(tmp_path):
    from lib.recap_core import build_clip_brief, build_narration_brief
    from lib.runtime import atomic_write_json, read_json

    cosy = tmp_path / "cosy" / "app"
    cosy.mkdir(parents=True)
    (cosy / "emotion_presets.yaml").write_text("emotion_presets:\n  sudden_notice:\n    mode: instruct2\n", encoding="utf-8")
    atomic_write_json(tmp_path / "autocut_task.json", {
        "title": "漫剧", "genre": "manju", "target_minutes": 1,
        "cosyvoice_root": str(cosy.parent),
    })
    atomic_write_json(tmp_path / "multi_source_manifest.json", {"sources": [{
        "source_id": "S01", "source_path": "story_001.mp4", "source_work_dir": "sources/S01"
    }]})
    source_dir = tmp_path / "sources" / "S01"
    (source_dir / "storyboard").mkdir(parents=True)
    atomic_write_json(source_dir / "storyboard" / "source_storyboard.json", {"frames": []})
    atomic_write_json(source_dir / "asr_result.json", [{"start": 1, "end": 3, "text": "哥哥？"}])
    atomic_write_json(source_dir / "silence_periods.json", [])
    atomic_write_json(source_dir / "speech_boundary_anchors.json", {})
    (tmp_path / "voice_sample").mkdir()
    atomic_write_json(tmp_path / "voice_sample" / "measurement.json", {"characters_per_second": 4.0})
    clip_brief = read_json(build_clip_brief(tmp_path))
    assert clip_brief["genre"] == "manju"
    assert Path(clip_brief["sources"][0]["storyboard_json"]).is_file()
    assert clip_brief["creative_requirements"]

    atomic_write_json(tmp_path / "clip_plan_validated.json", {
        "total_duration": 8.0,
        "clips": [{"source_id": "S01", "source_start": 0.0, "source_end": 8.0, "output_start": 0.0, "output_end": 8.0}],
    })
    atomic_write_json(tmp_path / "recap_story_plan.json", {"pov": "第三人称", "hook": "哥哥为何装不认识她", "spine": "重逢", "chapters": ["重逢"]})
    atomic_write_json(tmp_path / "visual_audio_board.json", {"clips": [{"source_id": "S01", "character_emotion": "惊讶", "emotion_evidence": "对白", "reason": "重逢"}]})
    narration_brief = read_json(build_narration_brief(tmp_path))
    assert narration_brief["local_emotion_presets"] == ["neutral", "sudden_notice"]
    assert narration_brief["creative_requirements"]
    assert narration_brief["story_index"] is None
    assert narration_brief["groups"][0]["clips"][0]["cues"] == [{"start": 1, "end": 3, "text": "哥哥？"}]


def test_manju_brief_discovers_cosyvoice_when_task_root_is_empty(tmp_path, monkeypatch):
    from lib.recap_core import build_narration_brief
    from lib.runtime import atomic_write_json, read_json

    cosy_app = tmp_path / "cosy" / "app"
    cosy_app.mkdir(parents=True)
    (cosy_app / "engine.py").write_text("# stub\n", encoding="utf-8")
    (cosy_app / "emotion_presets.yaml").write_text(
        "emotion_presets:\n  calm_explain:\n    mode: instruct2\n", encoding="utf-8"
    )
    monkeypatch.setenv("AUTOCUT_COSYVOICE_ROOT", str(cosy_app.parent))

    atomic_write_json(tmp_path / "autocut_task.json", {
        "title": "漫剧自动探测", "genre": "manju", "target_minutes": 1, "cosyvoice_root": "",
    })
    atomic_write_json(tmp_path / "multi_source_manifest.json", {"sources": [{
        "source_id": "S01", "source_path": "story_001.mp4", "source_work_dir": "sources/S01"
    }]})
    source_dir = tmp_path / "sources" / "S01"
    source_dir.mkdir(parents=True)
    atomic_write_json(source_dir / "asr_result.json", [{"start": 1, "end": 3, "text": "继续"}])
    (tmp_path / "voice_sample").mkdir()
    atomic_write_json(tmp_path / "voice_sample" / "measurement.json", {"characters_per_second": 4.0})
    atomic_write_json(tmp_path / "clip_plan_validated.json", {
        "total_duration": 8.0,
        "clips": [{"source_id": "S01", "source_start": 0.0, "source_end": 8.0, "output_start": 0.0, "output_end": 8.0}],
    })
    atomic_write_json(tmp_path / "recap_story_plan.json", {"pov": "第三人称", "hook": "钩子", "spine": "主线", "chapters": ["一"]})
    atomic_write_json(tmp_path / "visual_audio_board.json", {"clips": [{"source_id": "S01", "character_emotion": "克制", "emotion_evidence": "原声", "reason": "推进"}]})

    brief = read_json(build_narration_brief(tmp_path))
    assert brief["local_emotion_presets"] == ["neutral", "calm_explain"]


def test_vendor_media_normalizes_near_square_sar_1080x1920():
    import subprocess

    vendor_scripts = Path(__file__).resolve().parents[1] / "vendor" / "video-recap" / "scripts"
    code = (
        "import json, media; "
        "geom = media._geometry_from_stream({"
        "'width': 1080, 'height': 1920, 'sample_aspect_ratio': '980:981', "
        "'r_frame_rate': '25/1', 'avg_frame_rate': '25/1'}); "
        "print(json.dumps({'w': geom[0], 'h': geom[1], 'src': geom.facts['display_aspect_source']}))"
    )
    proc = subprocess.run([sys.executable, "-c", code], cwd=vendor_scripts, capture_output=True, text=True, check=True)
    result = json.loads(proc.stdout.strip())
    assert result == {"w": 1080, "h": 1920, "src": "near_square_sar_normalized"}


def test_doctor_checks_emotion_presets_for_manju_mode(tmp_path, monkeypatch, capsys):
    import doctor

    cosy_app = tmp_path / "cosy" / "app"
    cosy_app.mkdir(parents=True)
    (cosy_app / "engine.py").write_text("# stub\n", encoding="utf-8")
    tts_py = tmp_path / "python.exe"
    tts_py.write_text("", encoding="utf-8")

    monkeypatch.setattr(doctor, "_check_binary", lambda p: {"ok": True, "path": p, "version": "6.1"})
    monkeypatch.setattr(doctor, "_check_tts_python", lambda p: {"ok": True, "path": str(tts_py), "cuda": True})
    monkeypatch.setattr(doctor, "query_nvidia_smi", lambda **kw: {"available": True, "gate_ok": True})
    monkeypatch.setattr(doctor, "verify_bundled_voices", lambda: [{"voice_id": "V027", "sha256_ok": True}])
    monkeypatch.setattr(doctor, "_portrait_cv2_ready", lambda module: True)
    monkeypatch.setattr(doctor, "load_config", lambda path=None: {
        "env": {"ffmpeg": "ffmpeg", "ffprobe": "ffprobe"},
        "recap": {"cosyvoice_root": str(cosy_app.parent), "tts_python": str(tts_py), "default_voice": "V027"},
        "gpu": {"max_memory_mib": 6000, "max_utilization_pct": 95},
    })

    rc_short = doctor.main(["--work-root", str(tmp_path)])
    out_short = json.loads(capsys.readouterr().out)
    assert rc_short == 0
    assert out_short["ready"] is True
    assert out_short["manju_ready"] is False
    assert out_short["cosyvoice"]["emotion_presets_ok"] is False

    rc_manju_fail = doctor.main(["--work-root", str(tmp_path), "--genre", "manju"])
    out_manju_fail = json.loads(capsys.readouterr().out)
    assert rc_manju_fail == 1
    assert out_manju_fail["ready"] is False

    (cosy_app / "emotion_presets.yaml").write_text("emotion_presets:\n  calm_explain:\n    mode: instruct2\n", encoding="utf-8")
    rc_manju_ok = doctor.main(["--work-root", str(tmp_path), "--genre", "manju"])
    out_manju_ok = json.loads(capsys.readouterr().out)
    assert rc_manju_ok == 0
    assert out_manju_ok["ready"] is True
    assert out_manju_ok["manju_ready"] is True
    assert out_manju_ok["cosyvoice"]["emotion_presets_count"] == 1
