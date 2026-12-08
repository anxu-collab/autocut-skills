#!/usr/bin/env python
"""Step 1: Initialize title-aligned recap task, run local understanding, calibrate voice speed, emit clip brief.

v2 batch 1: additionally writes task.yaml / series.yaml (design-v2/03) and materials.yaml
(design-v2/02) alongside the legacy autocut_task.json (kept for step2/step3/stage_adapter).
"""
from __future__ import annotations

import argparse
import copy
import subprocess
import sys
import os
import shutil
from pathlib import Path
from typing import Any, Dict, Optional

import yaml

SCRIPTS_DIR = Path(__file__).resolve().parent
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

from lib.fp import canonical_json_sha256, fingerprint_parts
from lib.materials import analysis_cache_dir_ok, build_materials, write_analysis_fingerprint
from lib.recap_core import (
    build_clip_brief,
    calibrate_voice,
    create_task,
    discover_raw_sources,
    discover_sources_from_dir,
    discover_sources_from_manifest,
    load_task,
    run_upstream_skill,
    sanitize_title_dirname,
)
from lib.runtime import (
    DEFAULT_CONFIG_PATH,
    LOCAL_CONFIG_PATH,
    load_config,
    print_json_result,
    read_json,
    require_gpu_ready,
    run_isolated,
    sha256,
)
from lib.task_state import (
    current_revision_path,
    load_task_state,
    read_yaml,
    record_error,
    save_series_state,
    save_task_state,
    set_resume,
    set_stage,
    series_lock,
    task_lock,
)

RULES_PATH = Path(__file__).resolve().parents[1] / "configs" / "spec" / "rules.yaml"


def find_asr_python(cfg):
    explicit = str((cfg.get('recap') or {}).get('asr_python') or os.environ.get('AUTOCUT_ASR_PYTHON') or '').strip()
    candidates = [explicit] if explicit else list(dict.fromkeys(filter(None, [sys.executable, shutil.which('python')])))
    for python in candidates:
        try:
            result = subprocess.run([python, '-c', 'import importlib.util,sys; sys.exit(0 if importlib.util.find_spec("faster_whisper") else 1)'],
                                    capture_output=True, text=True, encoding="utf-8", errors="replace",
                                    timeout=10, check=False)
        except (OSError, subprocess.TimeoutExpired):
            continue
        if result.returncode == 0:
            return python
    raise RuntimeError('找不到已安装 faster_whisper 的 ASR Python；可配置 AUTOCUT_ASR_PYTHON')


def prepare_raw_asr(task_path, cfg):
    """Transcribe the full selected batch with one short-lived CUDA model process."""
    python = find_asr_python(cfg)
    run_isolated([python, str(SCRIPTS_DIR / 'raw_asr_bridge.py'), str(task_path)], cwd=SCRIPTS_DIR.parent, check=True)


def _binary_first_line(binary: str) -> Optional[str]:
    if not binary or not Path(binary).is_file():
        return None
    try:
        out = subprocess.run([binary, "-version"], capture_output=True, text=True,
                             encoding="utf-8", errors="replace", timeout=10, check=False)
        lines = (out.stdout or out.stderr or "").splitlines()
        return lines[0] if lines else None
    except Exception:
        return None


def _empty_stage() -> Dict[str, Any]:
    return {"status": "pending", "input_fingerprint": None, "output_fingerprint": None,
            "started_at": None, "finished_at": None}


def analysis_config_params(cfg: Dict[str, Any]) -> Dict[str, Any]:
    """Config inputs that invalidate cached analysis when changed."""
    recap = cfg.get("recap") or {}
    asr_cfg = cfg.get("asr") or {}
    return {
        "ffmpeg": str((cfg.get("env") or {}).get("ffmpeg") or ""),
        "ffprobe": str((cfg.get("env") or {}).get("ffprobe") or ""),
        "scene_threshold": 0.3,
        "keyframe_q": 3,
        "asr_python": str(recap.get("asr_python") or ""),
        "asr_device": str(asr_cfg.get("device") or "auto"),
        "asr_compute_type": str(asr_cfg.get("compute_type") or "auto"),
    }


def _runtime_snapshot(
    cfg: Dict[str, Any],
    rules: Dict[str, Any],
    voice_binding: Optional[Dict[str, Any]] = None,
    validation: Optional[Dict[str, Any]] = None,
    config_source: Optional[str] = None,
) -> Dict[str, Any]:
    recap = cfg.get("recap") or {}
    asr_cfg = cfg.get("asr") or {}
    vb = voice_binding or {}
    ffmpeg_version = _binary_first_line(str(cfg["env"].get("ffmpeg") or ""))
    ffprobe_version = _binary_first_line(str(cfg["env"].get("ffprobe") or ""))
    voice = {
        "id": vb.get("voice_id") or vb.get("id") or recap.get("default_voice") or "",
        # Reference identity comes from the resolved voice binding (v1 resolve_voice)
        # so the snapshot carries the exact audio/sha/text this task will speak with.
        "reference_audio": vb.get("reference_audio") or (cfg.get("voice") or {}).get("reference_audio"),
        "reference_sha256": vb.get("reference_sha256") or (cfg.get("voice") or {}).get("reference_sha256"),
        "reference_text": vb.get("reference_text") or (cfg.get("voice") or {}).get("reference_text"),
        "preset": vb.get("preset") or recap.get("default_preset") or "calm_explain",
        "mode": vb.get("mode") or recap.get("voice_mode") or "instruct2",
        "speed": vb.get("speed") if vb.get("speed") is not None else recap.get("tts_speed"),
        "sentence_gap_ms": (vb.get("sentence_gap_ms") if vb.get("sentence_gap_ms") is not None
                            else recap.get("tts_sentence_gap_ms")),
        "seed": vb.get("seed") if vb.get("seed") is not None else recap.get("tts_seed"),
    }
    # Fingerprint must bind every voice/runtime/rule input that changes execution.
    env_fingerprint = fingerprint_parts(
        sys.executable,
        f"{sys.version_info.major}.{sys.version_info.minor}.{sys.version_info.micro}",
        recap.get("asr_python") or "",
        str(asr_cfg.get("device") or "auto"),
        str(asr_cfg.get("compute_type") or "auto"),
        recap.get("tts_python") or "",
        recap.get("cosyvoice_root") or "",
        cfg["env"].get("ffmpeg") or "", ffmpeg_version or "",
        cfg["env"].get("ffprobe") or "", ffprobe_version or "",
        canonical_json_sha256(rules),
        voice["id"], voice["reference_audio"], voice["reference_sha256"], voice["reference_text"],
        voice["preset"], voice["mode"], voice["speed"], voice["sentence_gap_ms"], voice["seed"],
    )
    return {
        "config_source": config_source or str(LOCAL_CONFIG_PATH.resolve()),
        "rules_source": str(RULES_PATH),
        "fingerprint": env_fingerprint,
        "runtime": {
            "controller_python": str(Path(sys.executable).resolve()),
            "asr_python": str(recap.get("asr_python") or ""),
            "tts_python": recap.get("tts_python") or "",
            "cosyvoice_root": recap.get("cosyvoice_root") or "",
            "ffmpeg": str(cfg["env"].get("ffmpeg") or ""),
            "ffprobe": str(cfg["env"].get("ffprobe") or ""),
            "timeouts_sec": recap.get("timeouts_sec") or {"analysis": 1800, "tts": 900, "render": 1800},
        },
        "voice": voice,
        "asr": {
            "device": str(asr_cfg.get("device") or "auto"),
            "compute_type": str(asr_cfg.get("compute_type") or "auto"),
        },
        "validation": validation or {"status": "pending", "checked_at": None, "validated_fingerprint": None},
    }


def execution_config_from_snapshot(snapshot: Dict[str, Any], config_path: Optional[str] = None) -> Dict[str, Any]:
    """Build the effective execution config from a task snapshot (never from current local.yaml).

    An explicit --config path is only recorded; it does not override the snapshot.
    """
    cfg = yaml.safe_load(DEFAULT_CONFIG_PATH.read_text(encoding="utf-8")) or {}
    runtime = snapshot.get("runtime") or {}
    voice = snapshot.get("voice") or {}
    validation = snapshot.get("validation") or {}
    cfg["env"] = {
        "ffmpeg": runtime.get("ffmpeg") or "ffmpeg",
        "ffprobe": runtime.get("ffprobe") or "ffprobe",
    }
    cfg["runtime"] = dict(runtime)
    cfg["voice"] = dict(voice)
    cfg["validation"] = dict(validation)
    cfg["asr"] = dict(cfg.get("asr") or {})
    cfg["asr"].update(snapshot.get("asr") or {})
    recap = cfg.setdefault("recap", {})
    recap.update({
        "asr_python": runtime.get("asr_python") or "",
        "tts_python": runtime.get("tts_python") or "",
        "cosyvoice_root": runtime.get("cosyvoice_root") or "",
        "controller_python": runtime.get("controller_python") or "",
        "timeouts_sec": runtime.get("timeouts_sec") or recap.get("timeouts_sec"),
        "default_voice": voice.get("id") or recap.get("default_voice") or "",
        "default_preset": voice.get("preset") or "calm_explain",
        "voice_mode": voice.get("mode") or "instruct2",
        "tts_speed": voice.get("speed"),
        "tts_sentence_gap_ms": voice.get("sentence_gap_ms"),
        "tts_seed": voice.get("seed"),
        "voice_reference_audio": voice.get("reference_audio"),
        "voice_reference_text": voice.get("reference_text"),
        "voice_reference_sha256": voice.get("reference_sha256"),
    })
    cfg["_config_source_record"] = str(snapshot.get("config_source") or "")
    cfg["_resume_config_arg"] = str(Path(config_path).resolve()) if config_path else None
    return cfg


def bind_runtime_data_to_snapshot(data: Dict[str, Any], snapshot: Dict[str, Any]) -> None:
    """Make the legacy v1 pipeline (task_environment / calibrate_voice) use snapshot values."""
    runtime = snapshot.get("runtime") or {}
    voice = snapshot.get("voice") or {}
    data["ffmpeg"] = runtime.get("ffmpeg") or data.get("ffmpeg")
    data["ffprobe"] = runtime.get("ffprobe") or data.get("ffprobe")
    data["tts_python"] = runtime.get("tts_python") or data.get("tts_python")
    data["cosyvoice_root"] = runtime.get("cosyvoice_root") or data.get("cosyvoice_root")
    data["tts_speed"] = voice.get("speed")
    data["tts_seed"] = voice.get("seed")
    data["tts_sentence_gap_ms"] = voice.get("sentence_gap_ms")
    vb = data.setdefault("voice_binding", {})
    vb.update({
        "voice_id": voice.get("id") or vb.get("voice_id"),
        "preset": voice.get("preset") or vb.get("preset"),
        "mode": voice.get("mode") or vb.get("mode"),
        "reference_audio": voice.get("reference_audio") or vb.get("reference_audio"),
        "reference_sha256": voice.get("reference_sha256") or vb.get("reference_sha256"),
        "reference_text": voice.get("reference_text") or vb.get("reference_text"),
    })


def _empty_continuity() -> Dict[str, Any]:
    return {
        "version": 0,
        "commit_id": None,
        "last_delivered_task": None,
        "audience_known": [],
        "unresolved_hooks": [],
        "protected_spoilers": [],
        "next_position": None,
    }


def _task_active(series_dir: Path, task_id: str) -> bool:
    task_yaml = series_dir / task_id / "task.yaml"
    if not task_yaml.is_file():
        return False
    from lib.task_state import read_yaml

    state = read_yaml(task_yaml) or {}
    return state.get("status") != "completed"


def _init_series_state(series_dir: Path, series_id: str, title: str, task_id: str) -> Dict[str, Any]:
    """Reuse a same-id series; refuse to take over another unfinished active task."""
    existing_path = series_dir / "series.yaml"
    if existing_path.is_file():
        from lib.task_state import read_yaml

        series = read_yaml(existing_path) or {}
        existing_id = str(series.get("series_id") or "").strip()
        if existing_id and existing_id != series_id:
            raise ValueError(
                f"系列身份冲突：series.yaml 为 {existing_id!r}，当前任务为 {series_id!r}"
            )
        active = str(series.get("active_task_id") or "").strip()
        if active and active != task_id and _task_active(series_dir, active):
            raise ValueError(
                f"系列 {series_id} 已有未完成任务 {active!r}，不能占用 active_task_id；"
                "请先完成或交付该任务"
            )
        series["series_id"] = series_id
        series["title"] = series.get("title") or title
        series.setdefault("continuity", _empty_continuity())
        series["active_task_id"] = task_id
        series["draft"] = {"task_id": task_id, "revision": 1, "authoring_ref": None, "status": "pending"}
        return series
    return {
        "schema_version": 1,
        "series_id": series_id,
        "title": title,
        "active_task_id": task_id,
        "episodes": [],
        "characters": [],
        "main_plot": "",
        "episode_summaries": [],
        "continuity": _empty_continuity(),
        "draft": {"task_id": task_id, "revision": 1, "authoring_ref": None, "status": "pending"},
    }


def _build_task_state(
    *,
    task_dir: Path,
    series_id: str,
    cfg: Dict[str, Any],
    rules: Dict[str, Any],
    target_duration_sec: float,
    sources: list,
    voice_binding: Optional[Dict[str, Any]] = None,
    continuity_base: Optional[Dict[str, Any]] = None,
    validation: Optional[Dict[str, Any]] = None,
    config_source: Optional[str] = None,
) -> Dict[str, Any]:
    audio_mix = (cfg.get("recap") or {}).get("audio_mix") or {}
    bgm_path = str(audio_mix.get("bgm_path") or "").strip()
    return {
        "schema_version": 1,
        "series_id": series_id,
        "task_id": task_dir.name,
        "status": "pending",
        "current_step": "step1",
        "current_revision": 1,
        "last_valid_delivery_revision": None,
        "settings": {
            # 唯一生效的目标时长（design-v2/01 §2 目标时长口径）。
            "target_duration_sec": round(float(target_duration_sec), 2),
            "duration_tolerance_ratio": (rules.get("duration") or {}).get("tolerance_ratio", 0.10),
            # 用户选择的 BGM 只有进入 settings 才会被 Step 3 写进时间轴。
            "bgm_path": bgm_path or None,
            "bgm_gain": float(audio_mix.get("bgm_music_gain") or 0.22),
        },
        "runtime_snapshot": _runtime_snapshot(
            cfg, rules, voice_binding=voice_binding,
            validation=validation, config_source=config_source,
        ),
        "rules_snapshot": rules,
        "continuity_base": copy.deepcopy(continuity_base or _empty_continuity()),
        "sources": sources,
        "stages": {f"step{n}": _empty_stage() for n in range(1, 6)},
        "revisions": [{
            "revision": 1,
            "parent_revision": None,
            "directory": "revisions/r0001",
            "reason": "initial",
            "changed_units": [],
            "status": "draft",
        }],
        "agent_retry_counts": {},
        "resume": {"step": "step1", "phase": "input_validation", "unit_id": None},
        "last_error": None,
        "log_path": "logs/execution.log",
        "production": None,
        "qc": None,
        "finalization": {"commit_key": None, "files_verified": False, "series_updated": False},
        "delivery": None,
        "_task_path": str(task_dir / "task.yaml"),
    }


def _source_sha_map(task_data: Dict[str, Any]) -> Dict[str, str]:
    return {
        str(Path(row["path"]).resolve()): row.get("sha256")
        for row in task_data.get("sources") or []
        if row.get("path")
    }


def _understanding_done(work_dir: Path, manifest_doc: Dict[str, Any], sha_map: Dict[str, str],
                        params: Optional[Dict[str, Any]] = None) -> bool:
    """理解完成 = 每源 asr/silence 存在且 analysis_fingerprint 与内容指纹一致（复用判定）。"""
    srcs = manifest_doc.get("sources") or []
    if not srcs:
        return False
    from lib.runtime import sha256 as file_sha256

    for src in srcs:
        folder = work_dir / src["source_work_dir"]
        if not (folder / "asr_result.json").is_file() or not (folder / "silence_periods.json").is_file():
            return False
        video_sha = sha_map.get(str(Path(src["source_path"]).resolve()))
        if video_sha is None:
            try:
                video_sha = file_sha256(Path(src["source_path"]).resolve())
                sha_map[str(Path(src["source_path"]).resolve())] = video_sha
            except OSError:
                return False
        if not analysis_cache_dir_ok(folder, video_sha, params):
            return False
    return True


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(
        description="Step 1: Init title-aligned recap task, analyze locally, calibrate voice, emit Agent Takeover 1 brief."
    )
    src_group = parser.add_mutually_exclusive_group(required=True)
    src_group.add_argument("--manifest", default="", help="Path to autocut-story delivery_manifest.json (recommended)")
    src_group.add_argument("--media-dir", default="", help="Directory containing story_NNN.mp4 files")
    src_group.add_argument("--input", "--input-dir", dest="raw_input", default="", help="Original video file or original episode directory")
    src_group.add_argument("--task", default="", help="Resume an existing task (task.yaml preferred, legacy autocut_task.json supported)")

    parser.add_argument("--work-root", default="", help="Workspace root for new title-aligned recap task dir")
    parser.add_argument("--outputs", default="", help="Optional comma-separated output IDs from manifest (e.g. 001,002)")
    parser.add_argument("--batch-work", default="", help="Optional batch work dir when using --media-dir")
    parser.add_argument("--start", type=int, default=None, help="Optional start story number when using --media-dir")
    parser.add_argument("--end", type=int, default=None, help="Optional end story number when using --media-dir")
    parser.add_argument("--title", default="", help="Optional explicit series title override (defaults to manifest series.title)")
    parser.add_argument("--target-minutes", type=float, default=None, help="Advisory target in minutes (default 3.0)")
    parser.add_argument("--voice", default="", help="Voice ID or unique prefix (default: USER_初见玫瑰_参考人声_20261203)")
    parser.add_argument("--genre", choices=["short_drama", "manju"], default=None, help="Legacy compatibility aliases; both use the unified story-first workflow")
    parser.add_argument("--skip-calibrate", action="store_true", help="Skip voice speech-rate calibration in Step 1")
    parser.add_argument("--skip-shots", action="store_true", help="Skip ffmpeg scene detection / keyframes when building materials.yaml (debug)")
    parser.add_argument("--config", default=None)
    args = parser.parse_args(argv)

    if (args.manifest or args.task) and (args.start is not None or args.end is not None):
        parser.error('--start/--end 仅适用于视频目录或原片输入')
    if args.outputs and not args.manifest:
        parser.error('--outputs 仅适用于 --manifest')
    if args.batch_work and not args.media_dir:
        parser.error('--batch-work 仅适用于 --media-dir')

    # Resume must not consult the current local.yaml; cfg is assigned from the task
    # snapshot in the --task branch, and from load_config() only for new tasks.
    cfg: Optional[Dict[str, Any]] = None

    state = None
    work_dir: Optional[Path] = None
    task_path: Optional[Path] = None
    series_dir: Optional[Path] = None
    series_id = "SERIES"
    try:
        if args.task:
            # --task accepts either the v2 task.yaml snapshot or the legacy autocut_task.json;
            # the v1 pipeline still runs off autocut_task.json, task.yaml is the status source.
            task_path = Path(args.task).expanduser().resolve()
            if task_path.is_file() and task_path.name == "task.yaml":
                legacy_path = task_path.parent / "autocut_task.json"
                if not legacy_path.is_file():
                    raise FileNotFoundError(
                        f"task.yaml 所在任务目录缺少 autocut_task.json（过渡期 v2 快照须与 v1 任务文件并存）：{task_path.parent}"
                    )
                task_path = legacy_path
            work_dir = task_path.parent
            v2_state = load_task_state(work_dir)
            data = load_task(task_path)
            state = v2_state
            series_dir = work_dir.parent
            series_id = str((v2_state or {}).get("series_id") or sanitize_title_dirname(data.get("title", "")) or "SERIES")
            if v2_state is not None:
                snap = v2_state.get("runtime_snapshot") or {}
                if not snap:
                    raise ValueError("task.yaml 缺少 runtime_snapshot，无法按快照续跑")
                # Execution values come only from the task snapshot. An explicit --config
                # is recorded for provenance; it never overrides the snapshot.
                cfg = execution_config_from_snapshot(snap, args.config)
                bind_runtime_data_to_snapshot(data, snap)
                with series_lock(series_dir):
                    existing_series = read_yaml(series_dir / "series.yaml") or {}
                    existing_series_id = str(existing_series.get("series_id") or "").strip()
                    if existing_series_id and existing_series_id != series_id:
                        raise ValueError(
                            f"系列身份冲突：series.yaml 为 {existing_series_id!r}，任务为 {series_id!r}"
                        )
                with task_lock(work_dir):
                    state = load_task_state(work_dir) or v2_state
                    set_stage(state, "step1", "running")
                print_json_result({
                    "status": "resumed",
                    "step": "step1_init",
                    "task_yaml": str(work_dir / "task.yaml"),
                    "task_status": state.get("status"),
                    "resume": state.get("resume"),
                    "settings": state.get("settings"),
                    "runtime_snapshot_source": {
                        "config_source": snap.get("config_source"),
                        "rules_source": snap.get("rules_source"),
                        "fingerprint": snap.get("fingerprint"),
                    },
                })
            else:
                # Legacy task.json without a v2 snapshot keeps the old behavior.
                cfg = load_config(args.config)
        else:
            if not args.work_root:
                parser.error("--work-root is required when creating a new task")
            if args.manifest:
                outputs_filter = [x.strip() for x in args.outputs.split(",") if x.strip()] if args.outputs else None
                sources_info = discover_sources_from_manifest(Path(args.manifest), outputs_filter=outputs_filter)
            elif args.raw_input:
                if args.outputs or args.batch_work:
                    parser.error('--input 使用 --start/--end 选择原片集数；不支持 --outputs 或 --batch-work')
                sources_info = discover_raw_sources(Path(args.raw_input), start=args.start, end=args.end)
            else:
                sources_info = discover_sources_from_dir(
                    Path(args.media_dir),
                    batch_work=Path(args.batch_work) if args.batch_work else None,
                    start=args.start,
                    end=args.end,
                )
            cfg = load_config(args.config)
            default_minutes = cfg["recap"].get("manju_target_minutes", 3.0)
            target_minutes = args.target_minutes if args.target_minutes is not None else float(default_minutes)

            # Content identity: hash each source once at task creation and cache it.
            source_shas: Dict[str, str] = {}
            for media in sources_info["media"]:
                resolved = str(Path(media).resolve())
                source_shas[resolved] = sha256(Path(media))

            task_path = create_task(
                work_root=Path(args.work_root),
                sources_info=sources_info,
                target_minutes=target_minutes,
                voice=args.voice or str(cfg["recap"].get("default_voice", "")),
                cfg=cfg,
                title_override=args.title,
                genre="manju",
                source_shas=source_shas,
            )
            data = load_task(task_path)

            work_dir = task_path.parent
            series_dir = work_dir.parent
            title = data.get("title", "")
            series_id = str(sources_info.get("series_code") or "").strip() or sanitize_title_dirname(title) or "SERIES"

            rules = yaml.safe_load(RULES_PATH.read_text(encoding="utf-8")) or {}
            cached_sources = [
                {
                    "source_id": f"SRC{idx:03d}",
                    "path": src["path"],
                    "size": src.get("size"),
                    "mtime_ns": src.get("mtime_ns"),
                    "sha256": src.get("sha256"),
                }
                for idx, src in enumerate(data.get("sources") or [], start=1)
            ]
            with series_lock(series_dir):
                series = _init_series_state(series_dir, series_id, title, work_dir.name)
                save_series_state(series_dir, series)
            with task_lock(work_dir):
                task_state = _build_task_state(
                    task_dir=work_dir,
                    series_id=series_id,
                    cfg=cfg,
                    rules=rules,
                    target_duration_sec=float(target_minutes) * 60.0,
                    sources=cached_sources,
                    voice_binding=data.get("voice_binding"),
                    continuity_base=series.get("continuity"),
                    config_source=args.config,
                )
                save_task_state(task_state)
                set_stage(task_state, "step1", "running")

        sha_map = _source_sha_map(data)
        state = load_task_state(work_dir)

        params = analysis_config_params(cfg)
        manifest_path = work_dir / "multi_source_manifest.json"
        manifest_doc: Dict[str, Any] = {}
        understanding_done = False
        if manifest_path.is_file():
            manifest_doc = read_json(manifest_path) or {}
            understanding_done = _understanding_done(work_dir, manifest_doc, sha_map, params)
        if not understanding_done:
            if state is not None:
                with task_lock(work_dir):
                    set_resume(state, "step1", "understanding")
            # GPU 门禁：显存/占用超阈值时在此干净失败，不空跑注定失败的模型进程。
            require_gpu_ready(cfg)
            if data.get('source_kind') == 'raw':
                prepare_raw_asr(task_path, cfg)
            run_upstream_skill(task_path)
            manifest_doc = read_json(manifest_path) or {}
            for src in manifest_doc.get("sources") or []:
                folder = work_dir / src["source_work_dir"]
                video_sha = sha_map.get(str(Path(src["source_path"]).resolve()))
                if video_sha:
                    write_analysis_fingerprint(folder, video_sha, params)

        # Always revalidate the series index: stale/incomplete/identity-mismatched
        # materials must not survive just because the file exists.
        materials_path = series_dir / "materials.yaml"
        build_materials(
            series_dir=series_dir,
            task_dir=work_dir,
            series_id=series_id,
            task_data=data,
            manifest=manifest_doc,
            source_shas=sha_map,
            ffprobe=str(cfg["env"].get("ffprobe") or data.get("ffprobe") or ""),
            ffmpeg=str(cfg["env"].get("ffmpeg") or data.get("ffmpeg") or ""),
            skip_shots=args.skip_shots,
            params=params,
            reuse_existing=True,
        )

        voice_sample = None
        if not args.skip_calibrate:
            voice_sample = calibrate_voice(task_path, cfg)

        brief_path = build_clip_brief(work_dir)
        if state is not None:
            with task_lock(work_dir):
                set_stage(state, "step1", "completed")
    except Exception as exc:
        # Clean failure: record last_error into task.yaml, report JSON, exit non-zero,
        # never leak a bare traceback.
        if state is not None and work_dir is not None:
            try:
                with task_lock(work_dir):
                    state = record_error(state, "step1_failed", str(exc), retryable=True)
            except Exception:
                pass
        print_json_result({
            "status": "failed",
            "step": "step1_init",
            "task_dir": str(work_dir) if work_dir else None,
            "task_path": str(task_path) if task_path else None,
            "error": str(exc),
            "last_error": (state or {}).get("last_error"),
            "resume": (state or {}).get("resume"),
        })
        return 1

    revision_dir = current_revision_path(state or {}, work_dir)
    authoring_path = revision_dir / "authoring.yaml"
    print_json_result({
        "status": "needs_agent_authoring",
        "step": "step1_init",
        "title": data["title"],
        "genre": data.get("genre", "short_drama"),
        "task_dir": str(work_dir),
        "task_path": str(task_path),
        "task_yaml": str(work_dir / "task.yaml"),
        "series_yaml": str(series_dir / "series.yaml"),
        "materials_yaml": str(series_dir / "materials.yaml"),
        "series_id": series_id,
        "source_count": len(data["sources"]),
        "target_minutes": data["target_minutes"],
        "target_duration_sec": round(float(data["target_minutes"]) * 60.0, 2),
        "voice": data["voice"],
        "voice_calibration": voice_sample,
        "agent_brief_clips_path": str(brief_path),
        "expected_agent_outputs": {
            "authoring_yaml": str(authoring_path),
        },
        "next_step": (
            f"Step 2: write {authoring_path} (design-v2/04), then run "
            f"python scripts/step2_cut.py --task \"{task_path}\" to orchestrate voiceover, "
            "measurement, shot solving, preview and locked timeline."
        ),
    })
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
