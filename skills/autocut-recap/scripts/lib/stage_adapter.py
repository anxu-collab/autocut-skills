"""Standalone provider adapter invoked by vendored video-recap stage launcher (zero host-repo imports)."""
from __future__ import annotations

import hashlib
import importlib
import logging
import os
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
from lib.voice_catalog import resolve_voice
from lib.emotion_bridge import install_local_emotion_bridge
from lib.manju import emotion_preset_info

# Keep the selected emotion, but make the common calm narration sound like spoken
# storytelling instead of a soft, breathy performance. This only overrides the
# local instruct2 instruction for calm_explain; no timing or emotion labels change.
CALM_NARRATOR_TONE = (
    "像朋友刚看到一段抓马剧情，忍不住快速讲给人听，声音轻快、有精神。"
    "整体说话偏快，句子连贯往前走；离谱反差轻轻调侃，重点词点一下就走。"
    "语调起伏短而自然，尾字利落收住，不拉长音，保持同一音色。"
)


def understanding(data: dict) -> None:
    import understanding_runner as stage

    if {"--brief-only", "--edited-storyboard-only"}.intersection(sys.argv):
        stage.main()
        return

    def transcribe(video, work_dir):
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

    resolved = resolve_voice(data["voice"], cosy_root)
    voice_id = resolved["voice_id"]
    binding = {
        "provider": "Fun-CosyVoice3",
        "voice_id": voice_id,
        "preset": resolved["preset"],
        "reference_sha256": resolved["reference_sha256"],
        "reference_text": resolved["reference_text"],
    }
    binding_path = task_dir / "autocut_voice.json"
    if binding_path.is_file() and read_json(binding_path) != binding:
        raise ValueError("音色登记已变更，请用新解说任务确认音色")
    atomic_write_json(binding_path, binding)
    fingerprint = hashlib.sha256(binding_path.read_bytes()).hexdigest()[:16]
    key = f"{voice_id}:{fingerprint}"
    active_emotion = lambda: None
    if data.get("genre") == "manju":
        _, preset_sha = emotion_preset_info(cosy_root)
        tone_sha = hashlib.sha256(CALM_NARRATOR_TONE.encode("utf-8")).hexdigest()
        speed_key = data.get("tts_speed")
        gap_key = data.get("tts_sentence_gap_ms")
        cache_sha = hashlib.sha256(
            f"{preset_sha}:{tone_sha}:{speed_key}:{gap_key}".encode("utf-8")
        ).hexdigest()
        active_emotion = install_local_emotion_bridge(stage, emotion_config_sha256=cache_sha)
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
                "default_preset": binding["preset"],
            }
        eng_kwargs = {"output_path": str(output), "emotion": active_emotion()}
        if eng_kwargs["emotion"] == "calm_explain":
            eng_kwargs["instruction"] = CALM_NARRATOR_TONE
        if data.get("tts_seed") is not None:
            eng_kwargs["seed"] = int(data["tts_seed"])
        if data.get("tts_speed") is not None:
            eng_kwargs["speed"] = float(data["tts_speed"])
        if data.get("tts_sentence_gap_ms") is not None:
            eng_kwargs["sentence_gap_ms"] = int(data["tts_sentence_gap_ms"])
        result = eng.generate(text, voice_id, binding["preset"], **eng_kwargs)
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
