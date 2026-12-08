"""Standalone provider adapter invoked by vendored video-recap stage launcher (zero host-repo imports)."""
from __future__ import annotations

import hashlib
import importlib
import json
import logging
import math
import os
import shutil
import sys
from pathlib import Path

SCRIPTS_DIR = Path(__file__).resolve().parents[1]
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

from lib.recap_core import (
    load_task,
    original_gain,
    protected_audio,
    validate_original_handoffs,
)
from lib.runtime import (
    SKILL_ROOT,
    VENDOR_RECAP_DIR,
    atomic_write_json,
    discover_cosyvoice_root,
    read_json,
    sha256,
)
from lib.voice_catalog import (
    NARRATION_MODE,
    NARRATION_PRESET,
    NARRATOR_TONE,
    SAFE_NARRATION_PRESET,
    resolve_voice,
)
from lib.emotion_bridge import install_local_emotion_bridge
from lib.manju import emotion_preset_info

# Single narrator expression shared by calibration and formal TTS. The canonical
# value lives in voice_catalog so both paths fingerprint the exact same instruction.
CALM_NARRATOR_TONE = NARRATOR_TONE

# faster_whisper occasionally emits a final cue a few hundred milliseconds past EOF.
# A small tail overrun is clamped, not fatal; only larger overruns are rejected.
RAW_ASR_END_TOLERANCE_SEC = 0.5


def normalize_raw_asr_rows(rows, duration: float, tolerance_sec: float = RAW_ASR_END_TOLERANCE_SEC):
    """Clamp minor tail overruns / drop past-EOF rows; return clean rows plus a QC record.

    `rows` keep their original {start, end, text} contract (end may be clamped).
    Adjustments are tracked separately in the returned QC dict, written next to
    asr_result.json as asr_result.qc.json by the caller.
    """
    duration = float(duration)
    tolerance_sec = float(tolerance_sec)
    if not (math.isfinite(duration) and duration > 0) or not (math.isfinite(tolerance_sec) and tolerance_sec >= 0):
        raise ValueError(f"无效的原片时长/容差：duration={duration}, tolerance={tolerance_sec}")
    qc = {
        "schema": "autocut_recap_raw_asr_timing_qc_v1",
        "duration_sec": round(duration, 6),
        "tolerance_sec": tolerance_sec,
        "input_rows": 0,
        "kept_rows": 0,
        "clamped": [],
        "dropped": [],
    }
    clean = []
    for index, row in enumerate(rows):
        qc["input_rows"] += 1
        start, end = float(row["start"]), float(row["end"])
        if not (math.isfinite(start) and math.isfinite(end)) or start < 0 or end < 0:
            raise ValueError(f"原片转写时间无效（负时间或非有限值）：第 {index} 行 start={start}, end={end}")
        if start >= duration:
            qc["dropped"].append({
                "index": index, "reason": "start_at_or_after_duration",
                "start_sec": round(start, 6), "end_sec": round(end, 6),
                "text": str(row.get("text") or ""),
            })
            continue
        if end <= start:
            raise ValueError(f"原片转写时间无效（起止倒序）：第 {index} 行 start={start}, end={end}")
        if end > duration + tolerance_sec:
            raise ValueError(
                f"原片转写时间无效（尾句越界超过 {tolerance_sec}s）：第 {index} 行 "
                f"end={end}, duration={duration}"
            )
        kept = dict(row)
        if end > duration:
            kept["end"] = duration
            qc["clamped"].append({
                "index": index,
                "original_end_sec": round(end, 6),
                "end_sec": round(duration, 6),
                "text": str(row.get("text") or ""),
            })
        if float(kept["end"]) <= float(kept["start"]):
            qc["dropped"].append({
                "index": index, "reason": "empty_after_clamp",
                "start_sec": round(float(kept["start"]), 6),
                "end_sec": round(float(kept["end"]), 6),
                "text": str(row.get("text") or ""),
            })
            continue
        clean.append(kept)
    qc["kept_rows"] = len(clean)
    return clean, qc


def _shim_marker(shim_dir: Path, name: str) -> Path:
    return shim_dir / f".{name}.target.json"


def _shim_target_matches(shim_path: Path, marker_path: Path, target: Path) -> bool:
    """Reuse an existing shim only when it still points at the same executable."""
    if not shim_path.is_file():
        return False
    try:
        if shim_path.samefile(target):
            return True
    except OSError:
        pass
    if not marker_path.is_file():
        return False
    try:
        meta = json.loads(marker_path.read_text(encoding="utf-8"))
        st = target.stat()
        return (meta.get("path") == str(target)
                and meta.get("size") == st.st_size
                and meta.get("mtime_ns") == st.st_mtime_ns)
    except (OSError, ValueError):
        return False


def _ensure_named_binary_shim(work_root: Path, target: Path, name: str) -> Path:
    """Expose an oddly-named executable as <work_root>/.recap-bin/<name> (hardlink, then copy)."""
    shim_dir = Path(work_root) / ".recap-bin"
    shim_dir.mkdir(parents=True, exist_ok=True)
    shim_path = shim_dir / name
    marker_path = _shim_marker(shim_dir, name)
    target = target.resolve()
    if _shim_target_matches(shim_path, marker_path, target):
        return shim_path
    if shim_path.exists():
        try:
            shim_path.unlink()
        except OSError:
            # File may be held open by a running process; leave PATH untouched for this entry.
            logging.getLogger("autocut_recap.stage_adapter").warning(
                "cannot replace busy media shim %s; using original parent directory", shim_path)
            return target
    try:
        os.link(target, shim_path)
    except OSError:
        try:
            shutil.copy2(target, shim_path)
        except OSError:
            logging.getLogger("autocut_recap.stage_adapter").warning(
                "cannot create media shim %s from %s; using original parent directory", shim_path, target)
            return target
    try:
        st = target.stat()
        atomic_write_json(marker_path, {"path": str(target), "size": st.st_size, "mtime_ns": st.st_mtime_ns})
    except OSError:
        pass
    return shim_path


def _shim_work_root(data: dict) -> Path:
    explicit = str(data.get("work_root") or "").strip()
    if explicit:
        return Path(explicit).expanduser().resolve()
    task_env = os.environ.get("AUTOCUT_RECAP_TASK", "").strip()
    if task_env:
        # <work_root>/<task-name>/autocut_task.json -> <work_root>
        return Path(task_env).expanduser().resolve().parent.parent
    if data.get("batch_work"):
        return Path(str(data["batch_work"])).expanduser().resolve()
    return Path.cwd()


def configure_media_path(data: dict) -> None:
    """Make task-selected executables visible to vendor commands using bare names.

    Some hosts only ship ffmpeg under a versioned filename (e.g.
    ffmpeg-win-x86_64-v7.1.exe). Vendored commands call bare `ffmpeg`, so we publish a
    stable ffmpeg.exe / ffprobe.exe entry once under <work_root>/.recap-bin/ and place
    that directory first on PATH. Already-correct basenames need no shim.
    """
    dirs = []
    work_root = None
    for key in ('ffmpeg', 'ffprobe'):
        value = str(data.get(key) or '')
        path = Path(value)
        if not (value and path.is_absolute() and path.is_file()):
            continue
        parent = str(path.parent)
        expected = f"{key}.exe" if os.name == "nt" else key
        if path.name.lower() == expected.lower():
            chosen_parent = parent
        else:
            if work_root is None:
                work_root = _shim_work_root(data)
            shim = _ensure_named_binary_shim(work_root, path, expected)
            chosen_parent = str(Path(shim).parent) if Path(shim).is_file() else parent
        if chosen_parent not in dirs:
            dirs.append(chosen_parent)
    if dirs:
        os.environ['PATH'] = os.pathsep.join(dirs + [os.environ.get('PATH', '')])


def read_raw_asr(video, task_dir: Path, data: dict) -> list:
    """Load locally transcribed original-video cues only when source and SRT match."""
    video = Path(video).resolve()
    source = next(((i, row) for i, row in enumerate(data.get('sources') or [], 1)
                   if Path(row['path']).resolve() == video), None)
    if source is None:
        raise ValueError(f'原片不在任务中：{video}')
    idx, identity = source
    folder = Path(task_dir) / 'raw_asr' / f'{idx:04d}'
    srt, manifest_path, transcript_path = (folder / n for n in ('source.srt', 'asr_manifest.json', 'transcript.json'))
    if not all(p.is_file() for p in (srt, manifest_path, transcript_path)):
        raise FileNotFoundError(f'原片缺少批量本地 ASR 结果：{video}')
    stat = video.stat()
    manifest = read_json(manifest_path) or {}
    if (stat.st_size != identity.get('size') or stat.st_mtime_ns != identity.get('mtime_ns')
            or manifest.get('input_sha256') != sha256(video)
            or manifest.get('srt_sha256') != sha256(srt)):
        raise ValueError(f'原片或转写缓存已变更：{video}')
    transcript = read_json(transcript_path) or {}
    if not isinstance(transcript, dict) or transcript.get('srt_sha256') != sha256(srt):
        raise ValueError(f'原片转写缓存已变更：{video}')
    rows = transcript.get('rows')
    if not isinstance(rows, list) or not rows:
        raise ValueError(f'原片转写为空或无效：{video}')
    return rows


def understanding(data: dict) -> None:
    import understanding_runner as stage

    if {"--brief-only", "--edited-storyboard-only"}.intersection(sys.argv):
        stage.main()
        return

    def transcribe(video, work_dir):
        if data.get('source_kind') == 'raw':
            task_dir = Path(os.environ['AUTOCUT_RECAP_TASK']).resolve().parent
            rows = read_raw_asr(video, task_dir, data)
            duration = stage.get_video_duration(video)
            rows, timing_qc = normalize_raw_asr_rows(rows, duration)
            atomic_write_json(Path(work_dir) / 'asr_result.json', rows)
            # Timing fixes are tracked out-of-band; rows keep the {start,end,text} contract.
            atomic_write_json(Path(work_dir) / 'asr_result.qc.json', timing_qc)
            if timing_qc['clamped'] or timing_qc['dropped']:
                logging.getLogger('autocut_recap.stage_adapter').info(
                    'raw ASR timing QC for %s: clamped=%d dropped=%d',
                    video, len(timing_qc['clamped']), len(timing_qc['dropped']))
            stage.write_asr_timing_evidence(work_dir, video, 'AVAILABLE_COARSE', final_segments=rows)
            return rows
        vresolved = str(Path(video).resolve())
        mapping = None
        tmaps = data.get("timeline_maps") or {}
        explicit = tmaps.get(vresolved) if isinstance(tmaps, dict) else None
        if explicit and Path(str(explicit)).is_file():
            mapping = Path(str(explicit))
        if mapping is None:
            for row in data.get("sources") or []:
                if isinstance(row, dict) and row.get("timeline_map"):
                    if Path(str(row.get("path") or "")).resolve() == Path(video).resolve():
                        cand = Path(str(row["timeline_map"]))
                        if cand.is_file():
                            mapping = cand
                            break
        if mapping is None and data.get("batch_work"):
            stem_tail = Path(video).stem.split("_")[-1]
            if stem_tail.isdigit():
                number = int(stem_tail)
                batch = Path(data["batch_work"])
                folder = f"output_{number:03d}/timeline/timeline_map.json"
                candidates = (batch / "main_new" / folder, batch / folder)
                mapping = next((item for item in candidates if item.is_file()), None)
        if mapping is None:
            raise ValueError(f"合成片 {Path(video).name} 缺少对应的 timeline_map.json 对白时间线")

        timing = read_json(mapping)
        duration = stage.get_video_duration(video)
        if abs(float(timing["total_target_sec"]) - duration) > 0.25:
            raise ValueError(f"合成片 {Path(video).name} 与对白时间线时长不一致")
        rows = [
            {"start": float(cue["target_start_sec"]), "end": float(cue["target_end_sec"]), "text": cue["text"]}
            for cue in timing["cues"]
            if cue.get("text", "").strip()
        ]
        if not rows or any(not (0 <= row["start"] < row["end"] <= duration + 0.05) for row in rows):
            raise ValueError(f"合成片 {Path(video).name} 缺少经确认的对白时间证据")
        atomic_write_json(Path(work_dir) / "asr_result.json", rows)
        stage.write_asr_timing_evidence(work_dir, video, "AVAILABLE_COARSE", final_segments=rows)
        return rows

    def local_scene_index(scenes, frames, work_dir, **unused):
        indexed = [
            {**scene, "scene_id": index, "description": "本地镜头边界；画面需由故事板复核"}
            for index, scene in enumerate(scenes, 1)
        ]
        atomic_write_json(Path(work_dir) / "vlm_analysis.json", indexed)
        return indexed

    stage.CONFIG["api_key"] = "autocut-local-scene-index"
    stage.CONFIG["vlm_model"] = "autocut-local-scene-index-v2"
    stage.api_call = lambda _payload: None
    stage.analyze_scenes = local_scene_index
    stage.transcribe_audio = transcribe
    stage._refuse_keyless_overwrite = lambda _path: None
    stage.main()


def narrator_cache_sha256(
    *,
    voice_id: str,
    reference_sha256: str,
    reference_text: str,
    preset_sha256: str,
    speed: Any,
    sentence_gap_ms: Any,
    seed: Any,
) -> str:
    """Digest embedded in the TTS provider request; every generator input is bound."""
    return hashlib.sha256("|".join(str(part) for part in (
        "v2-narrator", voice_id, reference_sha256, reference_text,
        NARRATION_PRESET, NARRATION_MODE, preset_sha256,
        hashlib.sha256(CALM_NARRATOR_TONE.encode("utf-8")).hexdigest(),
        speed, sentence_gap_ms, seed,
    )).encode("utf-8")).hexdigest()


def voiceover(data: dict, task_dir: Path) -> None:
    import voiceover as stage

    # Single in-process CUDA model per isolated stage subprocess; exits immediately after stage completes.
    stage.CONFIG["tts_workers"] = 1

    cosy_root = discover_cosyvoice_root(str(data.get("cosyvoice_root") or ""))
    if cosy_root is None:
        raise RuntimeError(
            "未找到本地 Fun-CosyVoice3 引擎目录（缺少 app/engine.py）。"
            "请设置 AUTOCUT_COSYVOICE_ROOT 或运行 scripts/doctor.py --cosyvoice-root <DIR> --save-local。"
        )

    # v2: calibration and formal voiceover share the same reference voice + calm_explain
    # instruct2 expression. Legacy zero_shot task snapshots are migrated here; the changed
    # binding/embedding invalidates old calibration and TTS cache entries by fingerprint.
    resolved = resolve_voice(
        data["voice"], cosy_root, preset=NARRATION_PRESET, mode=NARRATION_MODE
    )
    voice_id = resolved["voice_id"]
    binding = {
        "provider": "Fun-CosyVoice3",
        "voice_id": voice_id,
        "preset": NARRATION_PRESET,
        "mode": NARRATION_MODE,
        "reference_sha256": resolved["reference_sha256"],
        "reference_text": resolved["reference_text"],
    }
    binding_path = task_dir / "autocut_voice.json"
    prior_binding = read_json(binding_path)
    if prior_binding is not None and prior_binding != binding:
        identity_keys = ("voice_id", "reference_sha256", "reference_text")
        if any(prior_binding.get(k) != binding[k] for k in identity_keys):
            raise ValueError("音色登记已变更，请用新解说任务确认音色")
    atomic_write_json(binding_path, binding)
    fingerprint = hashlib.sha256(binding_path.read_bytes()).hexdigest()[:16]
    key = f"{voice_id}:{fingerprint}"
    available_presets, preset_sha = emotion_preset_info(cosy_root)
    if NARRATION_PRESET not in available_presets:
        raise RuntimeError(f"本地情绪模板缺少 {NARRATION_PRESET}：{sorted(available_presets)}")
    tone_sha = hashlib.sha256(CALM_NARRATOR_TONE.encode("utf-8")).hexdigest()
    # Every generator-affecting input is embedded in the emotion bridge's cache digest:
    # expression preset/mode, reference identity, presets file, narrator tone, speed,
    # sentence gap and seed. Changing any one misses the TTS cache for all segments.
    cache_sha = narrator_cache_sha256(
        voice_id=voice_id, reference_sha256=resolved["reference_sha256"],
        reference_text=resolved["reference_text"], preset_sha256=preset_sha,
        speed=data.get("tts_speed"), sentence_gap_ms=data.get("tts_sentence_gap_ms"),
        seed=data.get("tts_seed"),
    )
    install_local_emotion_bridge(stage, emotion_config_sha256=cache_sha)
    original_meta = stage._build_tts_meta

    def build_meta(segments, engine, narration_name, failures):
        meta = original_meta(segments, engine, narration_name, failures)
        if "--narration" in sys.argv:
            authored_path = Path(sys.argv[sys.argv.index("--narration") + 1])
        else:
            authored_path = Path(sys.argv[sys.argv.index("--work-dir") + 1]) / narration_name
        meta["autocut_narration_sha256"] = sha256(authored_path)
        meta["autocut_emotion_presets_sha256"] = preset_sha
        meta["autocut_narrator_tone_sha256"] = tone_sha
        meta["autocut_voice_config_sha256"] = cache_sha
        meta["autocut_voice_preset"] = NARRATION_PRESET
        meta["autocut_voice_mode"] = NARRATION_MODE
        return meta

    stage._build_tts_meta = build_meta

    def configure(config, _environ):
        config["index_tts_voice"] = key

    def synthesize(text, output, _config):
        scripts = str(VENDOR_RECAP_DIR / "scripts")
        if "packaging.version" not in sys.modules:
            if scripts in sys.path:
                sys.path.remove(scripts)
            sys.modules.pop("packaging", None)
            try:
                importlib.import_module("packaging.version")
            finally:
                sys.path.insert(0, scripts)

        app_dir = str(cosy_root / "app")
        if app_dir not in sys.path:
            sys.path.insert(0, app_dir)
        import engine

        if not engine.logger.handlers:
            engine.logger.setLevel(logging.INFO)
            engine.logger.addHandler(logging.FileHandler(task_dir / "cosyvoice.log", encoding="utf-8"))

        eng = engine.get_engine()
        # Portability guarantee: if target Fun-CosyVoice3 doesn't have our curated voice in voices.yaml,
        # register the bundled WAV + reference_text in-memory for this short-lived subprocess.
        if voice_id not in eng.voices:
            eng.voices[voice_id] = {
                "reference_audio": resolved["reference_audio"],
                "reference_text": resolved["reference_text"],
                "language": "zh",
                "default_preset": SAFE_NARRATION_PRESET,
            }
        # All narration segments use the same local instruct2 expression, independent of
        # the authored emotion label (which stays metadata for the timeline).
        emotion = NARRATION_PRESET
        eng_kwargs = {"output_path": str(output), "emotion": emotion}
        eng_kwargs["instruction"] = CALM_NARRATOR_TONE
        if data.get("tts_seed") is not None:
            eng_kwargs["seed"] = int(data["tts_seed"])
        if data.get("tts_speed") is not None:
            eng_kwargs["speed"] = float(data["tts_speed"])
        if data.get("tts_sentence_gap_ms") is not None:
            eng_kwargs["sentence_gap_ms"] = int(data["tts_sentence_gap_ms"])
        # Functional preset only supplies workflow fields; emotion supplies instruct2 mode.
        result = eng.generate(text, voice_id, SAFE_NARRATION_PRESET, **eng_kwargs)
        if not result.get("success") or not Path(output).is_file():
            raise RuntimeError(f"本机配音失败：{result.get('error', '没有音频')}")
        return {"provider": "index-tts", "requested_voice": key}

    cache = Path(
        os.environ.get("AUTOCUT_RECAP_NUMBA_CACHE")
        or data.get("numba_cache_dir")
        or (task_dir / "_numba_cache")
    )
    cache.mkdir(parents=True, exist_ok=True)
    os.environ.update(
        NUMBA_CACHE_DIR=str(cache),
        NUMBA_CACHE_LOCATOR_CLASSES="UserProvidedCacheLocator",
        HF_HUB_OFFLINE="1",
        TRANSFORMERS_OFFLINE="1",
        TEMP=str(task_dir),
        TMP=str(task_dir),
    )
    stage.index_provider.load_private_config = configure
    stage.index_provider.synthesize_configured = synthesize
    stage.main()


def bind_audible_source_evidence(audio_mix, task_dir: Path) -> None:
    """Apply handoff QC to the exact source windows that AutoCut's original_gain admits."""
    plan = read_json(task_dir / "clip_plan_validated.json")
    duration = float(plan["total_duration"])
    windows = sorted((float(span["start"]), float(span["end"])) for span in protected_audio(plan))
    if not windows or any(not 0 <= start < end <= duration for start, end in windows):
        raise ValueError("解说必保原声窗口缺失或无效")

    load_anchors = audio_mix._load_sentence_handoff_anchors
    apply_handoffs = audio_mix._apply_source_sentence_handoffs

    def clip_rows(rows):
        return [
            {**row, "start": max(start, row["start"]), "end": min(end, row["end"])}
            for row in rows
            for start, end in windows
            if max(start, row["start"]) < min(end, row["end"])
        ]

    def load_audible_anchors(work_dir):
        anchors, source_artifact, source = load_anchors(work_dir)
        if source_artifact is None:
            return anchors, source_artifact, source
        quiet = []
        cursor = 0.0
        for start, end in windows:
            if start > cursor:
                quiet.append({"start": cursor, "end": start, "reason": "source_gain_zero"})
            cursor = max(cursor, end)
        if cursor < duration:
            quiet.append({"start": cursor, "end": duration, "reason": "source_gain_zero"})
        audible_anchors = [
            {**anchor, "pause_start": max(start, anchor["pause_start"])}
            for anchor in anchors
            for start, end in windows
            if start <= anchor["time"] <= end
        ]
        artifact = "autocut_audible_source_evidence.json"
        evidence = {
            **source,
            "artifact": artifact,
            "source_artifact": source_artifact,
            "protected_source_windows": [{"start": a, "end": b} for a, b in windows],
            "sentence_anchors": audible_anchors,
            "speech_spans": clip_rows(source.get("speech_spans", [])),
            "acoustic_pauses": clip_rows(source.get("acoustic_pauses", [])),
            "quiet_windows": quiet + clip_rows(source.get("quiet_windows", [])),
        }
        atomic_write_json(Path(work_dir) / artifact, evidence)
        return audible_anchors, artifact, evidence

    def check_actual_handoffs(segments, work_dir, video_duration):
        placed = [
            {"start": item["actual_place_start"], "end": item["actual_place_end"]}
            for item in segments
            if item["actual_place_end"] > item["actual_place_start"]
        ]
        validate_original_handoffs(placed, protected_audio(plan))
        return apply_handoffs(segments, work_dir, video_duration)

    audio_mix._load_sentence_handoff_anchors = load_audible_anchors
    audio_mix._apply_source_sentence_handoffs = check_actual_handoffs


def main() -> None:
    task = Path(os.environ["AUTOCUT_RECAP_TASK"])
    data = load_task(task)
    configure_media_path(data)
    # Upstream video-recap also has a top-level `lib` package under vendor/video-recap/scripts/lib.
    # All autocut-recap helpers are already bound in module globals, so clear our `lib` entry
    # before putting upstream scripts first on sys.path.
    if str(SCRIPTS_DIR) in sys.path:
        sys.path.remove(str(SCRIPTS_DIR))
    for mod_name in [k for k in list(sys.modules) if k == "lib" or k.startswith("lib.")]:
        sys.modules.pop(mod_name, None)
    sys.path.insert(0, str(VENDOR_RECAP_DIR / "scripts"))
    script = sys.argv.pop(1)
    if script == "understand.py":
        understanding(data)
    elif script == "validate.py":
        import narration_lint
        import speech_ownership
        import validate

        plan = read_json(task.parent / "clip_plan_validated.json")
        duration = float(plan["total_duration"])
        windows = sorted((float(span["start"]), float(span["end"])) for span in protected_audio(plan))
        orig_loader = speech_ownership.load_source_sentence_evidence

        def audible_sentence_evidence(work_dir, mode="full"):
            ev = orig_loader(work_dir, mode=mode)
            if mode != "cut_output" or not windows:
                return ev

            def clip_rows(rows):
                return [
                    {**row, "start": max(a, float(row["start"])), "end": min(b, float(row["end"]))}
                    for row in rows
                    for a, b in windows
                    if max(a, float(row["start"])) < min(b, float(row["end"]))
                ]

            quiet = []
            cursor = 0.0
            for a, b in windows:
                if a > cursor:
                    quiet.append({"start": cursor, "end": a, "has_speech": False, "reason": "source_gain_zero"})
                cursor = max(cursor, b)
            if cursor < duration:
                quiet.append({"start": cursor, "end": duration, "has_speech": False, "reason": "source_gain_zero"})

            clipped_spans = clip_rows(ev.get("speech_spans") or [])
            clipped_dialogue = clip_rows(ev.get("dialogue_spans") or [])
            clipped_anchors = [
                anchor for anchor in (ev.get("anchors") or [])
                if any(a <= float(anchor["time"]) <= b for a, b in windows)
            ]
            return {
                **ev,
                "anchors": clipped_anchors,
                "speech_spans": clipped_spans,
                "dialogue_spans": clipped_dialogue,
                "quiet_windows": quiet + clip_rows(ev.get("quiet_windows") or []),
            }

        speech_ownership.load_source_sentence_evidence = audible_sentence_evidence
        narration_lint.load_source_sentence_evidence = audible_sentence_evidence
        validate.main()
    elif script == "voiceover.py":
        voiceover(data, task.parent)
    elif script == "assemble.py":
        import assemble
        import audio_mix
        from lib import CONFIG

        CONFIG["narration_cumulative_tempo_max"] = 1.0
        CONFIG["narration_cumulative_tempo_hard_max"] = 1.0
        audio_mix._duck_envelope = lambda *_: original_gain(task.parent)
        bind_audible_source_evidence(audio_mix, task.parent)
        assemble.main()
    else:
        raise ValueError(f"不支持的上游阶段：{script}")


if __name__ == "__main__":
    main()
