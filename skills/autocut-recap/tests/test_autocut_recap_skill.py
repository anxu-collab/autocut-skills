"""Unit tests for the standalone autocut-recap skill and autocut-story title-aligned delivery dir."""
from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import pytest

RECAP_SKILL_ROOT = Path(__file__).resolve().parents[1]
RECAP_SCRIPTS = RECAP_SKILL_ROOT / "scripts"
STORY_SCRIPTS = RECAP_SKILL_ROOT.parent / "autocut-story" / "scripts"

if str(RECAP_SCRIPTS) not in sys.path:
    sys.path.insert(0, str(RECAP_SCRIPTS))


def test_bundled_curated_voices_sha256_and_resolution():
    from lib.voice_catalog import DEFAULT_VOICE_ID, resolve_voice, verify_bundled_voices

    results = verify_bundled_voices()
    assert len(results) == 5
    assert all(r["exists"] and r["sha256_ok"] for r in results)

    v_default = resolve_voice("", cosyvoice_root=None)
    assert v_default["voice_id"] == DEFAULT_VOICE_ID == "USER_初见玫瑰_参考人声_20261203"
    assert Path(v_default["reference_audio"]).is_file()

    v = resolve_voice("V027", cosyvoice_root=None)
    assert v["voice_id"] == "V027_男32_阴柔男配高闷快_配角_中性"
    assert v["preset"] == "short_video_stable"
    assert v["mode"] == "zero_shot"
    assert Path(v["reference_audio"]).is_file()

    v_female = resolve_voice("V051", cosyvoice_root=None)
    assert v_female["voice_id"].startswith("V051_")
    assert v_female["preset"] == "short_video_stable"


def test_title_aligned_recap_task_dir_and_source_lock(tmp_path):
    from lib.recap_core import create_task, discover_sources_from_manifest, load_task
    from lib.runtime import atomic_write_json, load_config

    src_dir = tmp_path / "story_out"
    src_dir.mkdir()
    vid = src_dir / "story_001.mp4"
    vid.write_bytes(b"dummy-mp4-bytes")
    tmap = src_dir / "timeline_map.json"
    atomic_write_json(tmap, {"total_target_sec": 10.0, "cues": []})

    manifest = src_dir / "delivery_manifest.json"
    atomic_write_json(manifest, {
        "schema": "autocut_delivery_v1",
        "series_code": "a1b2c3d4e5f6",
        "work_dir": str(tmp_path),
        "series": {"title": "红英的卤味摊", "cover_image": None},
        "outputs": [{
            "output_id": "001",
            "video": {"path": str(vid)},
            "files": {"timeline_map_json": str(tmap)},
        }],
    })

    info = discover_sources_from_manifest(manifest)
    assert info["title"] == "红英的卤味摊"
    cfg = load_config()
    task_path = create_task(
        work_root=tmp_path / "recap_work",
        sources_info=info,
        target_minutes=10.0,
        voice="V027",
        cfg=cfg,
    )
    assert task_path.parent.name.startswith("红英的卤味摊-解说-")
    loaded = load_task(task_path)
    assert loaded["title"] == "红英的卤味摊"
    assert loaded["voice"].startswith("V027_")
    assert loaded["ffmpeg"]
    assert loaded["ffprobe"]

    # Source mutation must be detected
    vid.write_bytes(b"mutated-mp4-bytes")
    with pytest.raises(ValueError, match="已变更"):
        load_task(task_path)


def test_clip_plan_and_triple_original_audio_handoff_guard(tmp_path):
    from lib.recap_core import (
        original_gain,
        protected_audio,
        validate_clip_plan,
        validate_original_handoffs,
    )
    from lib.runtime import atomic_write_json

    atomic_write_json(tmp_path / "multi_source_manifest.json", {
        "sources": [{"source_id": "S01", "source_path": "story_001.mp4", "source_work_dir": "s01"}],
    })

    # Missing required_evidence.nodes must fail
    atomic_write_json(tmp_path / "clip_plan.json", {
        "target_duration": 60,
        "clips": [{"source_id": "S01", "start": 0.0, "end": 30.0, "reason": "hook"}],
        "required_evidence": {"nodes": [], "before": []},
    })
    with pytest.raises(ValueError, match="required_evidence.nodes"):
        validate_clip_plan(tmp_path)

    # Valid clip_plan passes
    atomic_write_json(tmp_path / "clip_plan.json", {
        "target_duration": 60,
        "clips": [{"source_id": "S01", "start": 0.0, "end": 30.0, "reason": "hook"}],
        "required_evidence": {
            "nodes": [{"id": "audio-1-1", "source_id": "S01", "track": "audio", "start": 5.0, "end": 9.0, "content": "反转"}],
            "before": [],
        },
    })
    assert validate_clip_plan(tmp_path)["clips"][0]["source_id"] == "S01"

    # Triple original-audio handoff guard
    validated = {
        "qc": {
            "required_evidence": {
                "nodes": [
                    {"track": "audio", "occurrences": [{"start": 4.0, "end": 6.0}]},
                    {"track": "video", "occurrences": [{"start": 7.0, "end": 8.0}]},
                ]
            }
        }
    }
    atomic_write_json(tmp_path / "clip_plan_validated.json", validated)
    assert original_gain(tmp_path) == "if(gt(gte(t,4.000000)*lt(t,6.000000),0),1,0)"
    validate_original_handoffs([{"start": 0.0, "end": 4.0}], protected_audio(validated))
    with pytest.raises(ValueError, match="必保的原声"):
        validate_original_handoffs([{"start": 0.0, "end": 4.5}], protected_audio(validated))


def test_vendored_video_recap_help():
    from lib.recap_core import skill_command

    cmd = skill_command("--help")
    out = subprocess.check_output(cmd, text=True, encoding="utf-8", errors="replace")
    assert "--edit-mode" in out
    assert "--target-duration" in out


def test_autocut_story_default_delivery_dir_aligns_with_title(tmp_path):
    import importlib.util

    rt_path = STORY_SCRIPTS / "lib" / "runtime.py"
    spec = importlib.util.spec_from_file_location("autocut_story_runtime_test", rt_path)
    story_rt = importlib.util.module_from_spec(spec)
    assert spec and spec.loader
    spec.loader.exec_module(story_rt)

    src = tmp_path / "红英卤味摊-bce85a2e7f06"
    src.mkdir()
    work_root = tmp_path / "work"
    work_dir = work_root / story_rt.job_id_for(src)
    aligned = story_rt.default_delivery_dir(work_root, work_dir, {"title": "红英的卤味摊"}, src)
    assert aligned.parent == work_root
    assert aligned.name.startswith("红英的卤味摊-")
    fallback = story_rt.default_delivery_dir(work_root, work_dir, {"title": ""}, src)
    assert fallback == work_dir / "delivery"


def test_vocal_duck_expression_keeps_vocals_soft_and_opens_on_pauses():
    from lib.stem_mix import build_vocal_duck_expr

    expr = build_vocal_duck_expr([(10.0, 20.0), (25.0, 35.0)], duck_gain=0.14, open_gain=1.0, fade_sec=0.2)
    assert "1.0000-0.8600*" in expr
    assert "9.8000" in expr and "20.2000" in expr
    assert build_vocal_duck_expr([], duck_gain=0.14, open_gain=1.0) == "1.0000"
