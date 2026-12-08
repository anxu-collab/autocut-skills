#!/usr/bin/env python
"""Batch-1 self checks: fp/task_state unit checks + a no-GPU mini end-to-end task.

Run:  python scripts/tests/test_batch1.py
The mini task stubs run_upstream_skill (no ASR/TTS/GPU/network) and uses a locally
generated 2s test video; ffmpeg/ffprobe must be resolvable or the mini test is skipped.
"""
from __future__ import annotations

import json
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

SCRIPTS_DIR = Path(__file__).resolve().parents[1]
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

import yaml

from lib.fp import atomic_write_yaml, canonical_json_sha256, fingerprint_parts
from lib.materials import build_upstream_mappings
from lib.runtime import atomic_write_json
from lib.task_state import (
    load_task_state,
    record_error,
    save_task_state,
    set_resume,
    set_stage,
    task_lock,
    validate_task_state,
)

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


def _write_minimal_task(tmp: Path) -> Path:
    task_dir = tmp / "taskA"
    task_dir.mkdir(parents=True, exist_ok=True)
    state = {
        "schema_version": 1,
        "series_id": "SER001",
        "task_id": "taskA",
        "status": "pending",
        "current_step": "step1",
        "stages": {f"step{n}": {"status": "pending", "started_at": None, "finished_at": None}
                   for n in range(1, 6)},
        "revisions": [{"revision": 1, "status": "draft"}],
        "resume": {"step": "step1", "phase": "input_validation", "unit_id": None},
        "last_error": None,
        "_task_path": str(task_dir / "task.yaml"),
    }
    save_task_state(state)
    return task_dir


def test_fp(tmp: Path) -> None:
    print("[fp]")
    check("canonical_json_sha256 key-order independent",
          canonical_json_sha256({"b": 1, "a": 2}) == canonical_json_sha256({"a": 2, "b": 1}))
    check("canonical_json_sha256 unicode stable",
          canonical_json_sha256({"t": "林峰"}) == canonical_json_sha256({"t": "林峰"}))
    f1 = fingerprint_parts("sha-x", "v1", 1.13, 100, 2026)
    f2 = fingerprint_parts("sha-x", "v1", 1.13, 100, 2026)
    f3 = fingerprint_parts("sha-x", "v1", 1.14, 100, 2026)
    check("fingerprint_parts deterministic", f1 == f2)
    check("fingerprint_parts param-sensitive", f1 != f3)
    check("fingerprint_parts 16 hex chars", len(f1) == 16 and all(c in "0123456789abcdef" for c in f1))
    out = atomic_write_yaml(tmp / "a.yaml", {"k": "值", "n": [1, 2]})
    loaded = yaml.safe_load(out.read_text(encoding="utf-8"))
    check("atomic_write_yaml roundtrip", loaded == {"k": "值", "n": [1, 2]})
    leftovers = list(tmp.glob("a.yaml.*part*"))
    check("atomic_write_yaml no leftover parts", not leftovers, str(leftovers))
    atomic_write_yaml(out, {"k": 2})
    check("atomic_write_yaml overwrite", yaml.safe_load(out.read_text(encoding="utf-8")) == {"k": 2})


def test_task_state(tmp: Path) -> None:
    print("[task_state]")
    task_dir = _write_minimal_task(tmp)
    lock_file = task_dir / ".lock"

    with task_lock(task_dir) as handle:
        check("lock file created", lock_file.is_file())
        # While held, a non-blocking re-lock attempt on a second handle must fail.
        probe = open(lock_file, "a+")
        blocked = False
        try:
            import msvcrt

            probe.seek(0)
            msvcrt.locking(probe.fileno(), msvcrt.LK_NBLCK, 1)
            msvcrt.locking(probe.fileno(), msvcrt.LK_UNLCK, 1)
        except (OSError, ImportError):
            blocked = True
        finally:
            probe.close()
        check("lock is exclusive while held", blocked)

    with task_lock(task_dir):
        check("lock releasable and re-acquirable", True)

    state = load_task_state(task_dir)
    check("load_task_state found", state is not None and state["task_id"] == "taskA")
    state = set_stage(state, "step1", "running")
    check("set_stage running + started_at",
          state["stages"]["step1"]["status"] == "running" and state["stages"]["step1"]["started_at"])
    state = set_stage(state, "step1", "completed")
    check("set_stage completed + finished_at",
          state["stages"]["step1"]["status"] == "completed" and state["stages"]["step1"]["finished_at"])
    check("task handed off to Agent authoring after step1",
          state["status"] == "waiting_agent"
          and state["current_step"] == "step2"
          and state["resume"] == {"step": "step2", "phase": "authoring", "unit_id": None}
          and state["last_error"] is None)
    persisted = load_task_state(task_dir)
    check("set_stage persisted atomically", persisted["stages"]["step1"]["status"] == "completed")

    state = set_resume(state, "step3", "arrangement", "U001")
    check("set_resume", state["resume"] == {"step": "step3", "phase": "arrangement", "unit_id": "U001"})
    state = record_error(state, "insufficient_candidate_duration", "候选不足", ["U001"], retryable=True)
    check("record_error fields",
          state["last_error"]["code"] == "insufficient_candidate_duration"
          and state["last_error"]["unit_ids"] == ["U001"]
          and state["last_error"]["retryable"] is True
          and state["last_error"]["occurred_at"]
          and state["status"] == "failed")

    for bad in ("paused", "done"):
        try:
            set_stage(state, "step2", bad)
            check(f"invalid stage status rejected ({bad})", False)
        except ValueError:
            check(f"invalid stage status rejected ({bad})", True)
    try:
        set_stage(state, "step9", "running")
        check("invalid stage id rejected", False)
    except ValueError:
        check("invalid stage id rejected", True)
    try:
        set_stage(state, "step2", "running")
        state["status"] = "zombie"
        validate_task_state(state)
        check("invalid task status rejected by validate", False)
    except ValueError:
        check("invalid task status rejected by validate", True)
    try:
        record_error(state, "x", "y", status="broken")
        check("invalid record_error status rejected", False)
    except ValueError:
        check("invalid record_error status rejected", True)


def test_upstream_mappings(tmp: Path) -> None:
    print("[upstream_mappings]")
    tmap = {
        "schema": "timeline_map_v1",
        "mode": "warped_by_speed",
        "speed": 1.5,
        "total_src_sec": 2.0,
        "total_target_sec": 2.0,
        "segments": [
            {"episode": "EP001", "video": "ep001.mp4", "source_in_sec": 0.0, "source_out_sec": 1.5,
             "source_duration_sec": 1.5, "output_start_sec": 0.0, "target_start_sec": 0.0,
             "target_end_sec": 1.0, "speed": 1.5},
            {"episode": "EP002", "video": "ep002.mp4", "source_in_sec": 0.0, "source_out_sec": 1.0,
             "source_duration_sec": 1.0, "output_start_sec": 1.0, "target_start_sec": 1.0,
             "target_end_sec": 2.0, "speed": 1.0},
        ],
        "cues": [],
    }
    tmap_path = tmp / "timeline_map.json"
    tmap_path.write_text(json.dumps(tmap), encoding="utf-8")

    rows = build_upstream_mappings(tmap_path, "SRC001", "a" * 64, "a" * 64, "a" * 64)
    check("contiguous segments -> 2 confirmed mappings",
          len(rows) == 2 and all(r["verification"] == "confirmed" for r in rows),
          json.dumps(rows, ensure_ascii=False))
    check("mapping range inversion (speed 1.5)", rows[0]["canonical_range_sec"] == [0.0, 1.5])
    check("mapping speed recorded", rows[1]["speed"] == 1.0)
    check("mapping range inversion (speed 1.0, contiguous)",
          rows[1]["canonical_range_sec"] == [0.0, 1.0] and rows[1]["canonical_episode_id"] == "EP002")

    rows_unknown = build_upstream_mappings(tmap_path, "SRC001", None, "b" * 64, None)
    check("unverifiable identity -> unknown identity_unverified",
          len(rows_unknown) == 2 and rows_unknown[0]["verification"] == "unknown"
          and rows_unknown[0]["reason"] == "identity_unverified")

    # gap between segments -> explicit unknown gap entry
    tmap2 = json.loads(json.dumps(tmap))
    tmap2["segments"][1]["target_start_sec"] = 1.5
    tmap2["segments"][1]["target_end_sec"] = 2.0
    gap_path = tmp / "timeline_map_gap.json"
    gap_path.write_text(json.dumps(tmap2), encoding="utf-8")
    rows_gap = build_upstream_mappings(gap_path, "SRC001", "a" * 64, "a" * 64, "a" * 64)
    check("gap -> 3 mappings with unknown gap entry",
          len(rows_gap) == 3 and rows_gap[1]["verification"] == "unknown"
          and rows_gap[1]["reason"] == "gap"
          and rows_gap[1]["upstream_range_sec"] == [1.0, 1.5]
          and rows_gap[1]["canonical_range_sec"] is None,
          json.dumps(rows_gap, ensure_ascii=False))


def _resolve_ffmpeg_pair():
    for cand in (shutil.which("ffmpeg"), r"E:\software\EVCapture\ffmpeg.exe"):
        if cand and Path(cand).is_file():
            ffprobe = str(Path(cand).with_name("ffprobe.exe"))
            if not Path(ffprobe).is_file():
                ffprobe = shutil.which("ffprobe") or ""
            return cand, ffprobe
    return None, None


def test_mini_task(tmp: Path) -> None:
    print("[mini_task]")
    ffmpeg, ffprobe = _resolve_ffmpeg_pair()
    if not ffmpeg:
        print("  SKIP no ffmpeg available")
        return

    work_root = tmp / "workspace"
    media_dir = tmp / "media"
    batch_work = tmp / "batch"
    (media_dir / "").mkdir(parents=True, exist_ok=True)
    (batch_work / "main_new" / "output_001" / "timeline").mkdir(parents=True, exist_ok=True)
    video = media_dir / "story_001.mp4"
    gen = subprocess.run(
        [ffmpeg, "-y", "-f", "lavfi", "-i", "testsrc=duration=2:size=320x240:rate=10",
         "-pix_fmt", "yuv420p", str(video)],
        capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=120,
    )
    check("test video generated", gen.returncode == 0 and video.is_file())

    tmap = {
        "schema": "timeline_map_v1",
        "mode": "warped_by_speed",
        "speed": 1.5,
        "total_src_sec": 2.0,
        "total_target_sec": 2.0,
        "segments": [
            {"episode": "EP001", "video": "ep001.mp4", "source_in_sec": 0.0, "source_out_sec": 1.5,
             "source_duration_sec": 1.5, "output_start_sec": 0.0, "target_start_sec": 0.0,
             "target_end_sec": 1.0, "speed": 1.5},
            {"episode": "EP002", "video": "ep002.mp4", "source_in_sec": 0.0, "source_out_sec": 0.5,
             "source_duration_sec": 0.5, "output_start_sec": 1.0, "target_start_sec": 1.5,
             "target_end_sec": 2.0, "speed": 1.0},
        ],
        "cues": [
            {"index": 1, "text": "他睁开了眼睛", "src_start_ms": 0, "src_end_ms": 500,
             "target_start_sec": 0.0, "target_end_sec": 0.5},
        ],
    }
    (batch_work / "main_new" / "output_001" / "timeline" / "timeline_map.json").write_text(
        json.dumps(tmap, ensure_ascii=False), encoding="utf-8")

    import step1_init

    def fake_upstream(task_path, **kwargs):
        """Stub of the vendor understanding pipeline (no GPU/ASR)."""
        work = Path(task_path).parent
        from lib.runtime import atomic_write_json

        folder = work / "source_001"
        folder.mkdir(parents=True, exist_ok=True)
        atomic_write_json(work / "multi_source_manifest.json", {
            "schema": "autocut_recap_multi_source_manifest_v1",
            "sources": [{"source_id": "source_001", "source_path": str(video.resolve()),
                         "source_work_dir": "source_001"}],
        })
        atomic_write_json(folder / "asr_result.json", [
            {"start": 0.1, "end": 0.4, "text": "他睁开了眼睛"},
            {"start": 1.55, "end": 1.9, "text": "一切重新开始"},
        ])
        atomic_write_json(folder / "silence_periods.json", [
            {"start": 0.4, "end": 1.5, "duration": 1.1, "has_speech": False},
        ])
        atomic_write_json(folder / "speech_boundary_anchors.json", {
            "schema_version": 2,
            "sentence_anchors": [{"time": 1.5, "boundary_use": "verified", "confidence": "high"}],
        })

    original_upstream = step1_init.run_upstream_skill
    original_gate = step1_init.require_gpu_ready
    step1_init.run_upstream_skill = fake_upstream
    step1_init.require_gpu_ready = lambda cfg: {"available": False, "gate_ok": True}  # CI-safe stub
    try:
        code = step1_init.main([
            "--media-dir", str(media_dir),
            "--batch-work", str(batch_work),
            "--work-root", str(work_root),
            "--skip-calibrate",
            "--config", str(_write_test_config(tmp, ffmpeg, ffprobe)),
        ])
    finally:
        step1_init.run_upstream_skill = original_upstream
        step1_init.require_gpu_ready = original_gate
    check("step1_init.main exit 0", code == 0)

    task_dirs = [p for p in work_root.iterdir() if p.is_dir()]
    check("one task dir created", len(task_dirs) == 1, str(list(work_root.iterdir())))
    task_dir = task_dirs[0]
    task_yaml = task_dir / "task.yaml"
    series_yaml = work_root / "series.yaml"
    materials_yaml = work_root / "materials.yaml"
    check("task.yaml written", task_yaml.is_file())
    check("series.yaml written", series_yaml.is_file())
    check("materials.yaml written", materials_yaml.is_file())
    check("legacy autocut_task.json double-written", (task_dir / "autocut_task.json").is_file())

    task_doc = yaml.safe_load(task_yaml.read_text(encoding="utf-8"))
    check("task.yaml target_duration_sec from --target-minutes",
          task_doc["settings"]["target_duration_sec"] == 180.0, str(task_doc["settings"]))
    check("task.yaml rules_snapshot has no default target duration",
          "default_target_duration_sec" not in (task_doc["rules_snapshot"].get("duration") or {})
          and task_doc["rules_snapshot"]["duration"]["tolerance_ratio"] == 0.10)
    check("task.yaml stages step1 completed", task_doc["stages"]["step1"]["status"] == "completed")
    check("task.yaml step1 handoff to authoring",
          task_doc["status"] == "waiting_agent"
          and task_doc["current_step"] == "step2"
          and task_doc["resume"] == {"step": "step2", "phase": "authoring", "unit_id": None}
          and task_doc["last_error"] is None)
    check("task.yaml sources cached sha256", bool(task_doc["sources"][0]["sha256"]))
    check("task.yaml runtime_snapshot fingerprint", bool(task_doc["runtime_snapshot"]["fingerprint"]))
    snap_voice = task_doc["runtime_snapshot"]["voice"]
    check("task.yaml voice reference fields populated from voice_binding",
          bool(snap_voice.get("reference_audio"))
          and bool(snap_voice.get("reference_sha256"))
          and bool(snap_voice.get("reference_text"))
          and snap_voice.get("id") == "USER_初见玫瑰_参考人声_20261203",
          json.dumps(snap_voice, ensure_ascii=False))
    check("task.yaml voice matches autocut_task.json voice_binding",
          snap_voice.get("reference_sha256") ==
          (task_doc_legacy := yaml.safe_load((task_dir / "autocut_task.json").read_text(encoding="utf-8")))
          .get("voice_binding", {}).get("reference_sha256"))
    check("task.yaml revisions r0001 draft",
          task_doc["revisions"][0]["directory"] == "revisions/r0001"
          and task_doc["revisions"][0]["status"] == "draft")

    series_doc = yaml.safe_load(series_yaml.read_text(encoding="utf-8"))
    check("series.yaml active_task_id", series_doc["active_task_id"] == task_dir.name)
    check("series.yaml draft bound to task", series_doc["draft"]["task_id"] == task_dir.name)

    mat = yaml.safe_load(materials_yaml.read_text(encoding="utf-8"))
    check("materials sources count", len(mat["sources"]) == 1)
    src = mat["sources"][0]
    check("source kind upstream + audio mixed",
          src["kind"] == "upstream" and src["audio"]["mode"] == "mixed"
          and src["duration_sec"] and abs(src["duration_sec"] - 2.0) < 0.3)
    maps = mat["upstream_mappings"]
    check("upstream_mappings 3 entries (2 confirmed + 1 gap)",
          len(maps) == 3
          and maps[0]["verification"] == "confirmed"
          and maps[0]["canonical_episode_id"] == "EP001"
          and maps[0]["canonical_range_sec"] == [0.0, 1.5]
          and maps[1]["verification"] == "unknown" and maps[1]["reason"] == "gap"
          and maps[2]["verification"] == "confirmed"
          and maps[2]["canonical_episode_id"] == "EP002",
          json.dumps(maps, ensure_ascii=False))
    check("dialogues unverified (timeline cues) with ids",
          len(mat["dialogues"]) == 2
          and mat["dialogues"][0]["dialogue_id"] == "DLG001"
          and mat["dialogues"][0]["text_verification"] == "unverified")
    check("speech_boundaries types",
          [b["boundary_type"] for b in mat["speech_boundaries"]] ==
          ["speech_end", "speech_start", "sentence_end"]
          and mat["speech_boundaries"][2]["verification"] == "confirmed")
    check("shots produced with keyframes",
          len(mat["shots"]) >= 1
          and all(s["keyframe"] for s in mat["shots"])
          and all((work_root / s["keyframe"]).is_file() for s in mat["shots"]),
          json.dumps(mat["shots"], ensure_ascii=False)[:400])
    check("shot dialogue_ids linked",
          any("DLG001" in s["dialogue_ids"] for s in mat["shots"]))


def _write_test_config(tmp: Path, ffmpeg: str, ffprobe: str) -> Path:
    cfg = {"env": {"ffmpeg": str(ffmpeg), "ffprobe": str(ffprobe)}}
    path = tmp / "test_config.yaml"
    path.write_text(yaml.safe_dump(cfg), encoding="utf-8")
    return path


def _parse_json_blobs(text: str):
    dec = json.JSONDecoder()
    blobs = []
    idx = 0
    text = text.strip()
    while idx < len(text):
        while idx < len(text) and text[idx] in " \r\n\t":
            idx += 1
        if idx >= len(text):
            break
        obj, end = dec.raw_decode(text, idx)
        blobs.append(obj)
        idx = end
    return blobs


def test_resume_recovery(tmp: Path) -> None:
    """Defect-1/defect-2 regression: --task task.yaml resume + clean GPU-gate failure."""
    print("[resume_recovery]")
    import contextlib
    import io

    import step1_init

    ffmpeg, ffprobe = _resolve_ffmpeg_pair()
    if not ffmpeg:
        print("  SKIP no ffmpeg available")
        return

    media_dir = tmp / "media_r"
    batch_work = tmp / "batch_r/main_new/output_001/timeline"
    batch_work.mkdir(parents=True)
    media_dir.mkdir()
    video = media_dir / "story_001.mp4"
    gen = subprocess.run(
        [ffmpeg, "-y", "-f", "lavfi", "-i", "testsrc=duration=2:size=320x240:rate=10",
         "-pix_fmt", "yuv420p", str(video)],
        capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=120,
    )
    check("test video generated (resume)", gen.returncode == 0 and video.is_file())
    (batch_work / "timeline_map.json").write_text(json.dumps({
        "schema": "timeline_map_v1", "mode": "warped_by_speed", "speed": 1.5,
        "total_src_sec": 2.0, "total_target_sec": 2.0,
        "segments": [
            {"episode": "EP001", "video": "ep001.mp4", "source_in_sec": 0.0, "source_out_sec": 1.5,
             "source_duration_sec": 1.5, "output_start_sec": 0.0, "target_start_sec": 0.0,
             "target_end_sec": 1.0, "speed": 1.5},
        ],
        "cues": [],
    }, ensure_ascii=False), encoding="utf-8")
    cfg_path = _write_test_config(tmp, ffmpeg, ffprobe)
    create_args = ["--media-dir", str(media_dir), "--batch-work", str(tmp / "batch_r"),
                   "--work-root", str(tmp / "workspace_r"), "--skip-calibrate", "--config", str(cfg_path)]

    def fake_upstream(task_path, **kwargs):
        work = Path(task_path).parent
        from lib.runtime import atomic_write_json

        folder = work / "source_001"
        folder.mkdir(parents=True, exist_ok=True)
        atomic_write_json(work / "multi_source_manifest.json", {
            "sources": [{"source_id": "source_001", "source_path": str(video.resolve()),
                         "source_work_dir": "source_001"}],
        })
        atomic_write_json(folder / "asr_result.json", [{"start": 0.1, "end": 0.4, "text": "他睁开了眼睛"}])
        atomic_write_json(folder / "silence_periods.json", [{"start": 0.4, "end": 1.5, "has_speech": False}])
        atomic_write_json(folder / "speech_boundary_anchors.json", {"sentence_anchors": []})

    def failing_gate(cfg):
        raise RuntimeError("GPU busy (test): VRAM 8777 MiB / 6000 MiB exceeds gate")

    original_upstream = step1_init.run_upstream_skill
    original_gate = step1_init.require_gpu_ready

    # Phase 1: creation run must fail cleanly at the GPU gate (no upstream execution).
    step1_init.require_gpu_ready = failing_gate
    step1_init.run_upstream_skill = lambda *a, **k: (_ for _ in ()).throw(
        AssertionError("run_upstream_skill must not run past the GPU gate"))
    buf = io.StringIO()
    try:
        with contextlib.redirect_stdout(buf):
            code = step1_init.main(create_args)
    finally:
        step1_init.require_gpu_ready = original_gate
        step1_init.run_upstream_skill = original_upstream
    check("gate failure exits non-zero", code == 1)
    blobs = _parse_json_blobs(buf.getvalue())
    check("gate failure emits clean JSON (no traceback)",
          len(blobs) == 1 and blobs[0]["status"] == "failed"
          and "GPU busy (test)" in blobs[0].get("error", "")
          and blobs[0]["last_error"]["code"] == "step1_failed",
          buf.getvalue()[:400])
    task_dirs = [p for p in (tmp / "workspace_r").iterdir() if p.is_dir()]
    task_dir = task_dirs[0]
    task_doc = yaml.safe_load((task_dir / "task.yaml").read_text(encoding="utf-8"))
    check("task.yaml records GPU-gate last_error",
          task_doc["status"] == "failed"
          and "GPU busy" in (task_doc["last_error"] or {}).get("message", "")
          and task_doc["last_error"]["occurred_at"],
          json.dumps(task_doc.get("last_error"), ensure_ascii=False))
    check("task.yaml resume points at step1/understanding",
          task_doc["resume"] == {"step": "step1", "phase": "understanding", "unit_id": None})

    # Phase 2: resume via --task task.yaml (v2 snapshot) succeeds with stubs.
    step1_init.require_gpu_ready = lambda cfg: {"available": False, "gate_ok": True}
    step1_init.run_upstream_skill = fake_upstream
    buf2 = io.StringIO()
    try:
        with contextlib.redirect_stdout(buf2):
            code2 = step1_init.main(["--task", str(task_dir / "task.yaml"),
                                     "--skip-calibrate", "--config", str(cfg_path)])
    finally:
        step1_init.require_gpu_ready = original_gate
        step1_init.run_upstream_skill = original_upstream
    check("resume via task.yaml exits 0", code2 == 0, buf2.getvalue()[:500])
    blobs2 = _parse_json_blobs(buf2.getvalue())
    check("resume prints environment snapshot first",
          blobs2 and blobs2[0]["status"] == "resumed"
          and set(blobs2[0]["runtime_snapshot_source"]) == {"config_source", "rules_source", "fingerprint"}
          and blobs2[0]["runtime_snapshot_source"]["fingerprint"],
          buf2.getvalue()[:400])
    resumed_doc = yaml.safe_load((task_dir / "task.yaml").read_text(encoding="utf-8"))
    check("resume completes step1 and hands off to authoring",
          resumed_doc["stages"]["step1"]["status"] == "completed"
          and resumed_doc["status"] == "waiting_agent"
          and resumed_doc["current_step"] == "step2"
          and resumed_doc["resume"] == {"step": "step2", "phase": "authoring", "unit_id": None}
          and resumed_doc["last_error"] is None)
    check("resume rebuilds materials.yaml",
          (tmp / "workspace_r" / "materials.yaml").is_file())


def test_raw_asr_timing(tmp: Path) -> None:
    """Robustness regression: minor faster_whisper tail overruns are clamped, not fatal."""
    print("[raw_asr_timing]")
    from lib import stage_adapter

    rows = [
        {"start": 29.75, "end": 30.39, "text": "尾句轻微越界"},
        {"start": 30.2, "end": 30.5, "text": "整行超出片尾"},
        {"start": 0.0, "end": 1.5, "text": "正常对白"},
    ]
    clean, qc = stage_adapter.normalize_raw_asr_rows(rows, 30.0)
    check("minor tail overrun clamped and row kept",
          len(clean) == 2
          and clean[0] == {"start": 29.75, "end": 30.0, "text": "尾句轻微越界"}
          and clean[1]["text"] == "正常对白")
    check("past-EOF row dropped",
          any(d["reason"] == "start_at_or_after_duration" and d["index"] == 1 for d in qc["dropped"]))
    check("QC sidecar counters recorded",
          qc["input_rows"] == 3 and qc["kept_rows"] == 2
          and len(qc["clamped"]) == 1 and qc["clamped"][0]["original_end_sec"] == 30.39,
          json.dumps(qc, ensure_ascii=False))
    clean_b, qc_b = stage_adapter.normalize_raw_asr_rows(
        [{"start": 29.5, "end": 30.5, "text": "恰在容差边界"}], 30.0)
    check("exact tolerance boundary clamped",
          len(clean_b) == 1 and clean_b[0]["end"] == 30.0 and len(qc_b["clamped"]) == 1)

    bad_cases = [
        ([{"start": 29.75, "end": 30.51, "text": "严重越界"}], "overrun > 0.5s"),
        ([{"start": -0.1, "end": 2.0, "text": "负起始"}], "negative time"),
        ([{"start": 2.0, "end": 1.0, "text": "起止倒序"}], "reversed range"),
    ]
    for bad_rows, label in bad_cases:
        try:
            stage_adapter.normalize_raw_asr_rows(bad_rows, 30.0)
            check(f"reject {label}", False)
        except ValueError:
            check(f"reject {label}", True)


def test_cross_drive_paths(tmp: Path) -> None:
    """Defect-1 regression: cross-drive source (E:) vs workspace (F:) must not raise."""
    print("[cross_drive_paths]")
    import os

    from lib import materials
    from lib.runtime import safe_relative_path

    e_src = Path("E:/hongguo/tv/_t30s/src_30s.mp4")
    f_base = Path("F:/work/v2_accept_batch1")
    if os.name == "nt":
        ref = safe_relative_path(e_src, f_base)
        check("cross-drive reference degrades to absolute path",
              ref == "E:/hongguo/tv/_t30s/src_30s.mp4", ref)
        check("same-drive reference stays relative",
              safe_relative_path(Path("F:/work/series/frames/SH001.jpg"), Path("F:/work/series"))
              == "frames/SH001.jpg")
    else:
        print("  SKIP drive-letter assertions (non-Windows)")

    # Cross-drive source path sample: ffprobe/shot detection are stubbed (no GPU/ASR).
    series_dir = tmp / "cross_drive_series"
    series_dir.mkdir(parents=True)
    work_dir = series_dir / "taskX"
    src_dir = work_dir / "source_001"
    src_dir.mkdir(parents=True)
    tmap_path = tmp / "timeline_cross.json"
    tmap_path.write_text(json.dumps({
        "schema": "timeline_map_v1", "mode": "warped_by_speed", "speed": 1.0,
        "total_src_sec": 2.0, "total_target_sec": 2.0,
        "segments": [{"episode": "EP001", "video": "ep001.mp4", "source_in_sec": 0.0,
                      "source_out_sec": 2.0, "source_duration_sec": 2.0,
                      "output_start_sec": 0.0, "target_start_sec": 0.0,
                      "target_end_sec": 2.0, "speed": 1.0}],
        "cues": [],
    }), encoding="utf-8")
    atomic_write_json(src_dir / "asr_result.json", [{"start": 0.1, "end": 0.5, "text": "跨盘符"}])
    src_key = str(e_src.resolve())
    sha = "a" * 64
    task_data = {
        "source_kind": "raw",
        "sources": [{"path": src_key, "sha256": sha}],
        "timeline_maps": {src_key: str(tmap_path)},
        "source_stems": {},
        "manifest_path": None,
    }
    manifest = {"sources": [{"source_id": "source_001", "source_path": src_key,
                             "source_work_dir": "source_001"}]}
    original_probe = materials.ffprobe_media_info
    original_shots = materials.build_shots
    materials.ffprobe_media_info = lambda ffprobe, video: {"duration_sec": 2.0, "width": 1080, "height": 1920}
    def fake_build_shots(ffmpeg, video, source_id, duration, dialogues, frames_dir, base, next_id=None):
        shot_id = next_id("SH") if next_id else "SH001"
        return [{
            "shot_id": shot_id, "source_id": source_id, "source_range_sec": [0.0, 2.0],
            "characters": [], "dialogue_ids": [], "visual": None,
            "keyframe": safe_relative_path(
                Path("E:/hongguo/tv/_t30s/frames") / f"{source_id}/{shot_id}.jpg", base),
        }]

    materials.build_shots = fake_build_shots
    try:
        out = materials.build_materials(
            series_dir=series_dir, task_dir=work_dir, series_id="SER_CROSS",
            task_data=task_data, manifest=manifest, source_shas={src_key: sha},
            ffprobe="ffprobe", ffmpeg="ffmpeg",
        )
        doc = yaml.safe_load(out.read_text(encoding="utf-8"))
    except Exception as exc:
        print("    build_materials failed:", repr(exc))
        doc = {}
    finally:
        materials.ffprobe_media_info = original_probe
        materials.build_shots = original_shots

    check("cross-drive build_materials completes", bool(doc))
    check("cross-drive source path usable",
          doc.get("sources", [{}])[0].get("path") == src_key.replace("\\", "/"),
          json.dumps(doc.get("sources"), ensure_ascii=False))
    check("cross-drive keyframe path usable",
          doc.get("shots", [{}])[0].get("keyframe", "").endswith("SH001.jpg")
          and (not os.name == "nt" or doc.get("shots", [{}])[0].get("keyframe", "").startswith("E:/")),
          json.dumps(doc.get("shots"), ensure_ascii=False))
    check("cross-drive mappings still verified",
          len(doc.get("upstream_mappings") or []) == 1
          and doc["upstream_mappings"][0]["verification"] == "confirmed")


def _write_stub_analysis(task_dir: Path, folder: str, text: str) -> None:
    src_dir = task_dir / folder
    src_dir.mkdir(parents=True, exist_ok=True)
    atomic_write_json(src_dir / "asr_result.json", [{"start": 0.1, "end": 0.5, "text": text}])
    atomic_write_json(src_dir / "silence_periods.json", [
        {"start": 0.5, "end": 0.8, "duration": 0.3, "has_speech": False},
    ])
    atomic_write_json(src_dir / "speech_boundary_anchors.json", {
        "sentence_anchors": [{"time": 0.9, "boundary_use": "verified", "confidence": "high"}],
    })


def _stub_material_analysis(materials):
    """Stub only ffmpeg/ff_probe work; keep the real materials.yaml assembly code."""
    originals = (materials.ffprobe_media_info, materials.detect_scene_cuts, materials.extract_keyframe)
    materials.ffprobe_media_info = lambda ffprobe, video: {
        "duration_sec": 2.0, "width": 320, "height": 240,
    }
    materials.detect_scene_cuts = lambda ffmpeg, video, threshold=0.3, timeout=600.0: [1.0]

    def fake_extract(ffmpeg, video, time_sec, out_path):
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_bytes(b"frame")
        return True

    materials.extract_keyframe = fake_extract

    def restore():
        materials.ffprobe_media_info, materials.detect_scene_cuts, materials.extract_keyframe = originals

    return restore


def test_dual_source_ids_and_keyframes(tmp: Path) -> None:
    """Scenario 1: two sources share one index with global IDs and per-source keyframes."""
    print("[dual_source_ids_keyframes]")
    from lib import materials

    series_dir = tmp / "dual_series"
    series_dir.mkdir()
    task_dir = series_dir / "taskDual"
    task_dir.mkdir()
    videos = [tmp / "dual_a.mp4", tmp / "dual_b.mp4"]
    folders = []
    for idx, video in enumerate(videos, start=1):
        video.write_bytes(b"video")
        folder = f"source_{idx:03d}"
        folders.append(folder)
        _write_stub_analysis(task_dir, folder, f"对白{idx}")

    manifest = {"sources": [
        {"source_path": str(v.resolve()), "source_work_dir": folder}
        for v, folder in zip(videos, folders)
    ]}
    shas = {str(v.resolve()): str(idx) * 64 for idx, v in enumerate(videos, start=1)}
    task_data = {
        "source_kind": "raw",
        "sources": [{"path": str(v.resolve()), "sha256": shas[str(v.resolve())]} for v in videos],
        "timeline_maps": {}, "source_stems": {}, "manifest_path": None,
    }
    restore = _stub_material_analysis(materials)
    try:
        out = materials.build_materials(
            series_dir=series_dir, task_dir=task_dir, series_id="SER_DUAL",
            task_data=task_data, manifest=manifest, source_shas=shas,
            ffprobe="ffprobe", ffmpeg="ffmpeg", params={"scene_threshold": 0.3},
        )
    finally:
        restore()
    doc = yaml.safe_load(out.read_text(encoding="utf-8"))

    source_ids = [row["source_id"] for row in doc["sources"]]
    check("dual-source source_ids allocated", source_ids == ["SRC001", "SRC002"], str(source_ids))
    shot_ids = [row["shot_id"] for row in doc["shots"]]
    check("shot_ids globally unique across sources",
          len(shot_ids) == 4 and len(set(shot_ids)) == 4 and sorted(shot_ids) == ["SH001", "SH002", "SH003", "SH004"],
          str(shot_ids))
    boundary_ids = [row["boundary_id"] for row in doc["speech_boundaries"]]
    check("boundary_ids globally unique across sources",
          len(boundary_ids) == 6 and len(set(boundary_ids)) == 6,
          str(boundary_ids))
    keyframes_ok = all(
        Path(shot["keyframe"]).parts[-3:-1] == ("frames", shot["source_id"])
        and Path(shot["keyframe"]).name == f"{shot['shot_id']}.jpg"
        and (series_dir / shot["keyframe"]).is_file()
        for shot in doc["shots"]
    )
    check("keyframes at frames/<source_id>/<shot_id>.jpg",
          keyframes_ok, json.dumps(doc["shots"], ensure_ascii=False)[:500])


def test_series_materials_incremental(tmp: Path) -> None:
    """Scenario 2: same-series add/change/removal revalidates and merges a stale index."""
    print("[series_materials_incremental]")
    from lib import materials
    from lib.fp import atomic_write_yaml
    from lib.materials import analysis_fingerprint
    from lib.task_state import read_yaml, save_series_state, save_task_state, series_lock
    import step1_init

    series_id = "SER_MERGE"
    series_dir = tmp / "merge_series"
    series_dir.mkdir()
    old_task = series_dir / "taskOld"
    new_task = series_dir / "taskNew"
    old_task.mkdir()
    new_task.mkdir()

    names = ["merge_a.mp4", "merge_b.mp4", "merge_c.mp4", "merge_d.mp4"]
    videos = [tmp / name for name in names]
    shas = [("a" * 64), ("b" * 64), ("c" * 64), ("d" * 64)]
    for idx, video in enumerate(videos, start=1):
        video.write_bytes(b"video")
        _write_stub_analysis(new_task, f"source_{idx:03d}", f"剧集{idx}")

    def manifest_for(indices):
        return {"sources": [
            {"source_path": str(videos[i].resolve()), "source_work_dir": f"source_{i + 1:03d}"}
            for i in indices
        ]}

    def task_data_for(indices, sha_values):
        return {
            "source_kind": "raw",
            "sources": [
                {"path": str(videos[i].resolve()), "sha256": sha_values[i]}
                for i in indices
            ],
            "timeline_maps": {}, "source_stems": {}, "manifest_path": None,
        }

    def sha_map_for(indices, sha_values):
        return {str(videos[i].resolve()): sha_values[i] for i in indices}

    params1 = {"scene_threshold": 0.3, "keyframe_q": 3}
    params2 = {"scene_threshold": 0.4, "keyframe_q": 5}
    materials_path = series_dir / "materials.yaml"
    restore = _stub_material_analysis(materials)
    try:
        materials.build_materials(
            series_dir=series_dir, task_dir=new_task, series_id=series_id,
            task_data=task_data_for([0, 1, 2], shas), manifest=manifest_for([0, 1, 2]),
            source_shas=sha_map_for([0, 1, 2], shas), ffprobe="ffprobe", ffmpeg="ffmpeg",
            params=params1,
        )
    finally:
        restore()
    initial = yaml.safe_load(materials_path.read_text(encoding="utf-8"))

    def source_id_of(doc, idx):
        return next(row["source_id"] for row in doc["sources"]
                    if Path(row["path"]).name == names[idx])

    sid_a, sid_b, sid_c = (source_id_of(initial, i) for i in range(3))
    stable_shots = [s["shot_id"] for s in initial["shots"] if s["source_id"] == sid_a]
    stable_boundaries = [b["boundary_id"] for b in initial["speech_boundaries"]
                         if b["source_id"] == sid_a]

    # Seed a deliberately duplicated visual-evidence index; the builder must repair it.
    initial["visual_evidence"] = [
        {"evidence_id": "VIS001", "source_id": sid_a, "time_sec": 0.1},
        {"evidence_id": "VIS001", "source_id": sid_b, "time_sec": 0.2},
        {"evidence_id": "VIS002", "source_id": sid_c, "time_sec": 0.3},
    ]
    initial["hard_subtitle_regions"] = [{"region_id": "RC", "source_id": sid_c, "rect": [0, 0, 1, 1]}]
    initial["unknowns"] = [{"unknown_id": "UC", "source_id": sid_c, "reason": "stale"}]
    atomic_write_yaml(materials_path, initial)

    restore = _stub_material_analysis(materials)
    try:
        materials.build_materials(
            series_dir=series_dir, task_dir=new_task, series_id=series_id,
            task_data=task_data_for([0, 1, 2, 3], shas), manifest=manifest_for([0, 1, 2, 3]),
            source_shas=sha_map_for([0, 1, 2, 3], shas), ffprobe="ffprobe", ffmpeg="ffmpeg",
            params=params1, reuse_existing=True,
        )
    finally:
        restore()
    added = yaml.safe_load(materials_path.read_text(encoding="utf-8"))
    sid_d = source_id_of(added, 3)
    check("unchanged source IDs preserved after add",
          [source_id_of(added, i) for i in range(3)] == [sid_a, sid_b, sid_c]
          and sid_d == "SRC004", str([s["source_id"] for s in added["sources"]]))
    check("unchanged source shots/boundaries preserved",
          [s["shot_id"] for s in added["shots"] if s["source_id"] == sid_a] == stable_shots
          and [b["boundary_id"] for b in added["speech_boundaries"] if b["source_id"] == sid_a] == stable_boundaries)
    evidence_ids = [row["evidence_id"] for row in added["visual_evidence"]]
    check("visual_evidence_id globally unique after repair",
          len(evidence_ids) == len(set(evidence_ids)) and len(evidence_ids) == 3,
          str(evidence_ids))

    sha_b_changed = list(shas)
    sha_b_changed[1] = "9" * 64
    restore = _stub_material_analysis(materials)
    try:
        materials.build_materials(
            series_dir=series_dir, task_dir=new_task, series_id=series_id,
            task_data=task_data_for([0, 1, 3], sha_b_changed), manifest=manifest_for([0, 1, 3]),
            source_shas=sha_map_for([0, 1, 3], sha_b_changed), ffprobe="ffprobe", ffmpeg="ffmpeg",
            params=params2, reuse_existing=True,
        )
    finally:
        restore()
    merged = yaml.safe_load(materials_path.read_text(encoding="utf-8"))
    current_ids = {row["source_id"] for row in merged["sources"]}
    all_row_ids = (
        current_ids
        | {row["source_id"] for row in merged["shots"]}
        | {row["source_id"] for row in merged["dialogues"]}
        | {row["source_id"] for row in merged["speech_boundaries"]}
        | {row["source_id"] for row in merged["visual_evidence"]}
        | {row["source_id"] for row in merged["hard_subtitle_regions"] if row.get("source_id")}
        | {row["source_id"] for row in merged["unknowns"] if row.get("source_id")}
    )
    check("removed source has no stale entries", sid_c not in all_row_ids, str(sorted(all_row_ids)))
    check("changed source keeps source_id but updates sha",
          source_id_of(merged, 1) == sid_b
          and next(row["sha256"] for row in merged["sources"]
                   if row["source_id"] == sid_b) == sha_b_changed[1])
    expected_fingerprints = {
        row["source_id"]: analysis_fingerprint(row["sha256"], params2)
        for row in merged["sources"]
    }
    check("analysis fingerprints revalidated for every current source",
          all((row.get("analysis") or {}).get("fingerprint") == expected_fingerprints[row["source_id"]]
              for row in merged["sources"])
          and expected_fingerprints[sid_a] != (initial["sources"][0]["analysis"]["fingerprint"]))
    check("no duplicate shot/boundary/evidence IDs after merge",
          all(len(ids) == len(set(ids)) for ids in (
              [row["shot_id"] for row in merged["shots"]],
              [row["boundary_id"] for row in merged["speech_boundaries"]],
              [row["evidence_id"] for row in merged["visual_evidence"]],
          )))

    # Active-task takeover and continuity_base binding use the same series lock.
    with series_lock(series_dir):
        series = step1_init._init_series_state(series_dir, series_id, "Merge", "taskOld")
        series["continuity"]["commit_id"] = "c1"
        series["continuity"]["audience_known"] = ["林峰"]
        save_series_state(series_dir, series)
    check("series lock file created", (series_dir / ".series.lock").is_file())
    unfinished = {"_task_path": str(old_task / "task.yaml"), "status": "pending",
                  "stages": {}, "revisions": []}
    save_task_state(unfinished)
    for bad_id, label in ((series_id + "_OTHER", "series identity"), (series_id, "unfinished task")):
        try:
            step1_init._init_series_state(series_dir, bad_id, "Merge", "taskNew")
            check(f"takeover rejected on {label}", False)
        except ValueError:
            check(f"takeover rejected on {label}", True)
    unfinished["status"] = "completed"
    save_task_state(unfinished)
    reopened = step1_init._init_series_state(series_dir, series_id, "Merge", "taskNew")
    check("completed task can be replaced and continuity preserved",
          reopened["active_task_id"] == "taskNew"
          and reopened["continuity"]["commit_id"] == "c1"
          and reopened["continuity"]["audience_known"] == ["林峰"])
    task_state = step1_init._build_task_state(
        task_dir=new_task, series_id=series_id, cfg={"env": {}, "recap": {}, "voice": {}},
        rules={}, target_duration_sec=180.0, sources=[],
        continuity_base=reopened["continuity"],
    )
    reopened["continuity"]["commit_id"] = "c2"
    check("continuity_base is a deep copy of series.continuity",
          task_state["continuity_base"]["commit_id"] == "c1"
          and task_state["continuity_base"] is not reopened["continuity"])


def test_config_drift_resume(tmp: Path) -> None:
    """Scenario 3: resume uses the task snapshot, never the current local.yaml or --config values."""
    print("[config_drift_resume]")
    import contextlib
    import copy
    import io

    import step1_init

    ffmpeg, ffprobe = _resolve_ffmpeg_pair()
    if not ffmpeg:
        print("  SKIP no ffmpeg available")
        return

    media_dir = tmp / "media_drift"
    batch_work = tmp / "batch_drift/main_new/output_001/timeline"
    media_dir.mkdir()
    batch_work.mkdir(parents=True)
    video = media_dir / "story_001.mp4"
    gen = subprocess.run(
        [ffmpeg, "-y", "-f", "lavfi", "-i", "testsrc=duration=2:size=320x240:rate=10",
         "-pix_fmt", "yuv420p", str(video)],
        capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=120,
    )
    check("test video generated (config drift)", gen.returncode == 0 and video.is_file())
    (batch_work / "timeline_map.json").write_text(json.dumps({
        "schema": "timeline_map_v1", "mode": "warped_by_speed", "speed": 1.0,
        "total_src_sec": 2.0, "total_target_sec": 2.0,
        "segments": [{"episode": "EP001", "video": "ep001.mp4", "source_in_sec": 0.0,
                      "source_out_sec": 2.0, "source_duration_sec": 2.0,
                      "output_start_sec": 0.0, "target_start_sec": 0.0,
                      "target_end_sec": 2.0, "speed": 1.0}],
        "cues": [],
    }, ensure_ascii=False), encoding="utf-8")

    cfg_a = tmp / "config_snapshot.yaml"
    cfg_b = tmp / "config_drift.yaml"
    cfg_a.write_text(yaml.safe_dump({
        "env": {"ffmpeg": str(ffmpeg), "ffprobe": str(ffprobe)},
        "recap": {"tts_speed": 0.9, "tts_seed": 2026, "tts_sentence_gap_ms": 120},
    }), encoding="utf-8")
    cfg_b.write_text(yaml.safe_dump({
        "env": {"ffmpeg": "Z:/drift/ffmpeg.exe", "ffprobe": "Z:/drift/ffprobe.exe"},
        "recap": {"tts_speed": 1.7, "tts_seed": 9999, "tts_sentence_gap_ms": 400},
    }), encoding="utf-8")

    def fake_upstream(task_path, **kwargs):
        work = Path(task_path).parent
        atomic_write_json(work / "multi_source_manifest.json", {
            "sources": [{"source_id": "source_001", "source_path": str(video.resolve()),
                         "source_work_dir": "source_001"}],
        })
        _write_stub_analysis(work, "source_001", "快照续跑")

    original_upstream = step1_init.run_upstream_skill
    original_gate = step1_init.require_gpu_ready
    original_load = step1_init.load_config
    original_params = step1_init.analysis_config_params
    try:
        step1_init.run_upstream_skill = fake_upstream
        step1_init.require_gpu_ready = lambda cfg: {"available": False, "gate_ok": True}
        with contextlib.redirect_stdout(io.StringIO()):
            code = step1_init.main([
                "--media-dir", str(media_dir), "--batch-work", str(tmp / "batch_drift"),
                "--work-root", str(tmp / "workspace_drift"), "--skip-calibrate",
                "--config", str(cfg_a),
            ])
        check("snapshot config creation exits 0", code == 0)
    finally:
        step1_init.run_upstream_skill = original_upstream
        step1_init.require_gpu_ready = original_gate

    task_dir = next(p for p in (tmp / "workspace_drift").iterdir() if p.is_dir())
    task_yaml = task_dir / "task.yaml"
    before = yaml.safe_load(task_yaml.read_text(encoding="utf-8"))
    snap_before = before["runtime_snapshot"]
    base_fp = snap_before["fingerprint"]
    base_continuity = copy.deepcopy(before["continuity_base"])
    check("snapshot records resolved voice/TTS values",
          snap_before["voice"]["speed"] == 0.9
          and snap_before["voice"]["seed"] == 2026
          and snap_before["voice"]["sentence_gap_ms"] == 120
          and bool(snap_before["voice"]["reference_sha256"]),
          json.dumps(snap_before["voice"], ensure_ascii=False))
    check("snapshot records config_source",
          snap_before["config_source"] == str(cfg_a), str(snap_before["config_source"]))

    captured = {}
    load_calls = []
    upstream_calls = []

    def capture_params(cfg):
        captured["cfg"] = copy.deepcopy(cfg)
        return original_params(cfg)

    def forbidden_load(*args, **kwargs):
        load_calls.append(args)
        raise AssertionError("resume must not call load_config")

    def forbidden_upstream(*args, **kwargs):
        upstream_calls.append(args)
        raise AssertionError("understanding cache should be reused")

    try:
        step1_init.analysis_config_params = capture_params
        step1_init.require_gpu_ready = lambda cfg: (_ for _ in ()).throw(
            AssertionError("understanding cache should avoid GPU gate"))
        step1_init.load_config = forbidden_load
        step1_init.run_upstream_skill = forbidden_upstream
        with contextlib.redirect_stdout(io.StringIO()):
            code2 = step1_init.main(["--task", str(task_yaml), "--skip-calibrate",
                                     "--config", str(cfg_b)])
    finally:
        step1_init.analysis_config_params = original_params
        step1_init.require_gpu_ready = original_gate
        step1_init.load_config = original_load
        step1_init.run_upstream_skill = original_upstream

    check("resume with drifted config exits 0", code2 == 0)
    check("resume never calls load_config or upstream again",
          not load_calls and not upstream_calls, f"{load_calls} {upstream_calls}")
    effective = captured.get("cfg") or {}
    check("resume execution config uses snapshot ffmpeg/ffprobe",
          effective.get("env", {}).get("ffmpeg") == snap_before["runtime"]["ffmpeg"]
          and effective.get("env", {}).get("ffprobe") == snap_before["runtime"]["ffprobe"],
          json.dumps(effective.get("env"), ensure_ascii=False))
    check("resume execution config uses snapshot voice params",
          (effective.get("recap") or {}).get("tts_speed") == 0.9
          and (effective.get("recap") or {}).get("tts_seed") == 2026
          and (effective.get("recap") or {}).get("tts_sentence_gap_ms") == 120,
          json.dumps(effective.get("recap"), ensure_ascii=False)[:400])
    check("--config on resume is recorded only",
          effective.get("_config_source_record") == str(cfg_a)
          and effective.get("_resume_config_arg") == str(cfg_b.resolve()))
    after = yaml.safe_load(task_yaml.read_text(encoding="utf-8"))
    check("runtime_snapshot unchanged after resume",
          after["runtime_snapshot"]["fingerprint"] == base_fp
          and after["continuity_base"] == base_continuity)

    rules = before["rules_snapshot"]
    voice = snap_before["voice"]
    for label, override in (
        ("voice id", {"voice_id": "OTHER_VOICE"}),
        ("reference sha256", {"reference_sha256": "f" * 64}),
        ("reference text", {"reference_text": "另一段参考文本"}),
        ("preset", {"preset": "dramatic"}),
        ("mode", {"mode": "base"}),
        ("speed", {"speed": 1.7}),
        ("sentence gap", {"sentence_gap_ms": 400}),
        ("seed", {"seed": 9999}),
    ):
        vb = copy.deepcopy(voice)
        vb.update(override)
        fp = step1_init._runtime_snapshot(effective, rules, voice_binding=vb)["fingerprint"]
        check(f"fingerprint covers {label}", fp != base_fp)
    runtime_drift = copy.deepcopy(effective)
    runtime_drift["env"]["ffmpeg"] = "Z:/drift/ffmpeg.exe"
    check("fingerprint covers runtime input",
          step1_init._runtime_snapshot(runtime_drift, rules)["fingerprint"] != base_fp)
    rules_drift = copy.deepcopy(rules)
    rules_drift.setdefault("duration", {})["tolerance_ratio"] = 0.25
    check("fingerprint covers rules input",
          step1_init._runtime_snapshot(effective, rules_drift)["fingerprint"] != base_fp)


def test_media_path_shim(tmp: Path) -> None:
    """Defect-2 regression: odd-named ffmpeg gets a stable shim; canonical name needs none."""
    print("[media_path_shim]")
    import os

    from lib import stage_adapter

    old_path = os.environ.get("PATH", "")
    try:
        odd_dir = tmp / "odd_bin"
        odd_dir.mkdir()
        odd_ffmpeg = odd_dir / "ffmpeg-win-x86_64-v7.1.exe"
        odd_ffmpeg.write_bytes(b"fake ffmpeg binary")
        odd_ffprobe = odd_dir / "ffprobe-custom.exe"
        odd_ffprobe.write_bytes(b"fake ffprobe binary")
        work_root = tmp / "shim_root"
        data = {"ffmpeg": str(odd_ffmpeg), "ffprobe": str(odd_ffprobe), "work_root": str(work_root)}

        stage_adapter.configure_media_path(data)
        shim_dir = work_root / ".recap-bin"
        shim_ffmpeg = shim_dir / "ffmpeg.exe"
        shim_ffprobe = shim_dir / "ffprobe.exe"
        check("shim ffmpeg.exe created", shim_ffmpeg.is_file() and shim_ffmpeg.read_bytes() == odd_ffmpeg.read_bytes())
        check("shim ffprobe.exe created", shim_ffprobe.is_file())
        check("shim directory prepended to PATH",
              os.environ["PATH"].split(os.pathsep)[0] == str(shim_dir))
        before = sorted(p.name for p in shim_dir.iterdir())
        mtime = shim_ffmpeg.stat().st_mtime_ns

        stage_adapter.configure_media_path(data)
        after = sorted(p.name for p in shim_dir.iterdir())
        check("shim reused (no extra files / no re-copy)",
              before == after and shim_ffmpeg.stat().st_mtime_ns == mtime,
              f"{before} -> {after}")

        normal_dir = tmp / "normal_bin"
        normal_dir.mkdir()
        normal_ffmpeg = normal_dir / "ffmpeg.exe"
        normal_ffmpeg.write_bytes(b"canonical ffmpeg")
        work_root2 = tmp / "shim_root2"
        stage_adapter.configure_media_path({"ffmpeg": str(normal_ffmpeg), "work_root": str(work_root2)})
        check("canonical ffmpeg.exe creates no shim",
              not (work_root2 / ".recap-bin").exists()
              and os.environ["PATH"].split(os.pathsep)[0] == str(normal_dir))
    finally:
        os.environ["PATH"] = old_path


def test_doctor(tmp: Path) -> None:
    print("[doctor]")
    ffmpeg, ffprobe = _resolve_ffmpeg_pair()
    cmd = [sys.executable, str(SCRIPTS_DIR / "doctor.py"), "--work-root", str(tmp)]
    if ffmpeg:
        cmd += ["--ffmpeg", str(ffmpeg), "--ffprobe", str(ffprobe)]
    bad_cmd = cmd + ["--ffmpeg", "Z:/definitely/missing/ffmpeg.exe"]
    proc = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=300)
    check("doctor exits without uncaught exception", "Traceback" not in (proc.stderr or ""))
    try:
        doc = json.loads(proc.stdout)
    except Exception as exc:
        check("doctor emits JSON", False, f"{exc}: {proc.stdout[:300]} {proc.stderr[:300]}")
        return
    check("doctor emits JSON", True)
    check("doctor has components list", isinstance(doc.get("components"), list) and len(doc["components"]) == 9)
    kinds = {c["component"]: c["kind"] for c in doc["components"]}
    check("doctor component fields", all(
        {"component", "ok", "kind", "detail", "checked_at"} <= set(c) for c in doc["components"]))
    if ffmpeg:
        check("doctor ffmpeg ok", kinds.get("ffmpeg") == "ok", str(doc.get("ffmpeg")))
    print("    sample component:", json.dumps(doc["components"][2] if ffmpeg else doc["components"][0], ensure_ascii=False))

    bad = subprocess.run(bad_cmd, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=300)
    try:
        bad_doc = json.loads(bad.stdout)
    except Exception:
        check("doctor bad-ffmpeg run parses", False, bad.stdout[:300])
        return
    bad_kinds = {c["component"]: c for c in bad_doc["components"]}
    check("doctor path_missing classification",
          bad_kinds["ffmpeg"]["kind"] == "path_missing" and bad_kinds["ffmpeg"]["ok"] is False
          and bad_kinds["ffmpeg"].get("error"),
          json.dumps(bad_kinds["ffmpeg"], ensure_ascii=False))
    check("doctor bad-ffmpeg remediation", any(r["id"] == "ffmpeg_missing" for r in bad_doc["remediation"]))
    check("doctor keeps ready/remediation keys", "ready" in bad_doc and "remediation" in bad_doc)


def main() -> int:
    with tempfile.TemporaryDirectory(prefix="autocut_batch1_") as tmp_raw:
        tmp = Path(tmp_raw)
        test_fp(tmp)
        test_task_state(tmp)
        test_upstream_mappings(tmp)
        test_mini_task(tmp)
        test_resume_recovery(tmp)
        test_raw_asr_timing(tmp)
        test_cross_drive_paths(tmp)
        test_dual_source_ids_and_keyframes(tmp)
        test_series_materials_incremental(tmp)
        test_config_drift_resume(tmp)
        test_media_path_shim(tmp)
        test_doctor(tmp)
    print(f"\nRESULT: {PASS} passed, {FAIL} failed")
    return 1 if FAIL else 0


if __name__ == "__main__":
    raise SystemExit(main())
