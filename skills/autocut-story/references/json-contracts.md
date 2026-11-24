# Step 1–5 JSON Contracts & Delivery Manifest Schema

Every step communicates solely through atomic intermediate JSON files with explicit asset paths and SHA-256 checksums.

---

## Step-by-Step Artifact Map

| Step | Script | Key Output JSONs | Core Authoritative Fields |
| :--- | :--- | :--- | :--- |
| **Pre-flight** | `doctor.py` | stdout JSON + optional `configs/local.yaml` | `status` (`ok`/`incomplete`), `ready`, `execution_context`, `saved_local_config`, `executables`, `gpu{cuda_available, h264_nvenc, nvidia_smi, recommended_codec, recommended_device}`, `disk`, `packages[]`, `models{}`, `missing_required_packages[]`, `missing_models[]`, `remediation[]` |
| **Step 1** | `step1_probe.py` | `<work>/<job>/timeline/sources.json` | `series_code`, `source_dir`, `episodes[{episode, video, size, mtime, sha256, duration_sec, width, height, fps}]`, `canvas{width, height, fps}`, `total_sec`, `spec_groups` |
| **Step 2** | `step2_title_cover.py` | `<work_root>/_series/<name>-<h8>/record.json` (`series_v1`)<br/>`<delivery>/series_cover_<id>.{jpg,json}`<br/>`<work>/<job>/series_title.json` | `title{title, method, revision, cover_style_suggestion}`, `candidates{titles, cover_style}`, `cover{file, deviation, title_revision, status}`, `flags{title_ok, cover_ok, cover_stale, gate_ok, need, reason}` |
| **Step 3** | `step3_plan.py` | `<work>/<job>/local_planning/opening_brief.{md,json}`<br/>`.../selection/opening_episode_v2/{submission,result}.json`<br/>`<work>/<job>/timeline/plan.json` | `status`, `grouping_contract="playback_dp_v2"`, `run_params` (`run_params_v3`), `opening{episode, start_sec, reason, basis, model}`, `first_clip`, `outputs[{id, start_sec, end_sec, duration_sec, playback_sec, episode_count, needs_review, clips[]}]`, `grouping_relaxed` |
| **Step 4** | `step4_analyze.py` | `<work>/<job>/main_new/result.json` (`main_new_mapping_v1`)<br/>`<work>/<job>/main_new/timeline/frozen_plan.json`<br/>`<work>/<job>/main_new/output_NNN/timeline/{source_plan,global_mapping,speakers_raw,track_assignments}.json` | `source_plan.json`: `output_id`, `speed`, `picture_scale`, `canvas`, `total_sec`, `total_target_sec`, `merged_video`, `files{merged, vocals, background, srt}`<br/>`global_mapping.json`: `global_start_frame`, `global_end_frame`, `fps`, `cross_boundary_cues`, `cut_adjustments`, `source_clips` |
| **Step 5** | `step5_render.py` | `output_NNN/newfilm/mix_profile.json` (`mix_v2`)<br/>`output_NNN/status.json` + `stages.json` (`stages_v1`)<br/>`output_NNN/timeline/timeline_map.json` (`timeline_map_v1`)<br/>`output_NNN/shotcut_display.json` (`shotcut-display-v1`)<br/>`<work>/<job>/batch_status.json` (`batch_v1`)<br/>`<delivery>/delivery_manifest.json` (`autocut_delivery_v1`) | Complete rendered MP4s (`story_NNN.mp4`), SHA-256 digests, duration & decoded audio peak verification, 8-track `.mlt` paths, adopted cover path, and pointers to all intermediate JSONs |

---

## Pre-Flight Environment Output: `scripts/doctor.py`

Exit code `0` when `ready == true` (FFmpeg + FFprobe + all 9 required packages + all 3 local models present); exit code `1` otherwise.

```json
{
  "status": "ok | incomplete",
  "ready": true,
  "python": "3.14.3",
  "execution_context": {
    "os": "windows | linux | darwin",
    "platform": "...",
    "python_executable": "/path/to/python",
    "skill_root": "/abs/path/to/autocut-story",
    "cwd": "/abs/cwd",
    "local_config_path": "/abs/path/to/autocut-story/configs/local.yaml",
    "local_config_exists": false,
    "likely_sandbox": false,
    "sandbox_hints": []
  },
  "saved_local_config": "/abs/path/to/configs/local.yaml | null",
  "executables": {
    "ffmpeg": "/abs/path/to/ffmpeg | null",
    "ffprobe": "/abs/path/to/ffprobe | null"
  },
  "gpu": {
    "cuda_available": true,
    "device_name": "NVIDIA GeForce RTX 3080",
    "h264_nvenc": true,
    "nvidia_smi": {
      "available": true,
      "memory_used_mib": 420,
      "memory_total_mib": 10240,
      "utilization_pct": 3,
      "max_memory_mib_limit": 6000,
      "max_utilization_pct_limit": 95,
      "gate_ok": true,
      "busy_reason": null
    },
    "recommended_codec": "h264_nvenc | libx264",
    "recommended_device": "cuda | cpu"
  },
  "disk": {
    "path": "/abs/work_root",
    "free_gb": 120.5,
    "total_gb": 500.0,
    "min_recommended_gb": 5.0,
    "ok": true
  },
  "packages": [
    {"name": "PyYAML", "module": "yaml", "ok": true, "version": "6.0.2", "required": true}
  ],
  "models": {
    "vocal_remover_weights": {"path": ".../baseline.pth", "ok": true},
    "asr_faster_whisper": {"path": ".../faster-whisper-medium", "ok": true},
    "diarize_campplus": {"path": ".../campplus_cn_common", "ok": true}
  },
  "missing_required_packages": [],
  "missing_models": [],
  "remediation": [
    {
      "id": "execution_environment | ffmpeg_missing | python_packages_missing | model_missing_* | gpu_fallback_advisory | gpu_busy | disk_space_low",
      "severity": "blocker | warning",
      "category": "runtime | executable | python_packages | model | gpu | disk",
      "agent_action": "Concrete step for the host Agent",
      "suggested_command": "Command template to confirm or run",
      "fallback_option": "Optional fallback or null"
    }
  ],
  "llm_and_image_mode": "100% agent-provided (zero remote API keys required)"
}
```

### Machine-Local Overrides: `configs/local.yaml`

Written atomically by `scripts/doctor.py --save-local` via `lib/runtime.py::save_local_config()`. Merged in order:
`configs/default.yaml` → `configs/local.yaml` → `--config <file>` → CLI flags & environment variables.

Automatically excluded from packaged release zips by `scripts/package_skill.py` (`SKIP_REL_PATHS = {"configs/local.yaml", "configs/local.yml"}`).

---

## Unified Final Manifest: `delivery_manifest.json` (`schema: "autocut_delivery_v1"`)

Written to `<delivery_dir>/delivery_manifest.json` at the end of Step 5:

```json
{
  "schema": "autocut_delivery_v1",
  "created_at": "2026-11-23T22:50:00",
  "job_id": "story_<name>_<hash16>",
  "series_code": "<hash12>",
  "source_dir": "/abs/path/to/episodes",
  "work_dir": "/abs/path/to/work/<job_id>",
  "delivery_dir": "/abs/path/to/delivery",
  "series": {
    "title": "正式系列标题",
    "title_revision": 1,
    "record_json": ".../record.json",
    "cover_image": ".../series_cover_<id>.jpg",
    "cover_record_json": ".../series_cover_<id>.json",
    "cover_deviation": 0.642
  },
  "plan": {
    "plan_json": ".../timeline/plan.json",
    "frozen_plan_json": ".../main_new/timeline/frozen_plan.json",
    "sources_json": ".../timeline/sources.json",
    "opening": {"episode": 4, "start_sec": 0.0, "reason": "...", "model": "agent"},
    "canvas": {"width": 1080, "height": 1920, "fps": 30.0},
    "run_params": {},
    "grouping_relaxed": false
  },
  "batch_status": {
    "schema": "batch_v1",
    "status": "technical_checks_passed_pending_review",
    "deliverable": true,
    "outputs_planned": 6,
    "outputs_ok": 6,
    "incomplete": []
  },
  "outputs": [
    {
      "output_id": "001",
      "episodes": [4, 5, 6, 7],
      "episode_count": 4,
      "cut_adjusted": true,
      "needs_review": false,
      "video": {
        "path": ".../story_001.mp4",
        "sha256": "...",
        "size_bytes": 123456789,
        "duration_sec": 362.4,
        "render_profile": "h264_nvenc@26",
        "canvas": {"width": 1080, "height": 1920, "fps": 30.0},
        "playback_speed": 1.3,
        "picture_scale": 1.1
      },
      "audio_mix": {
        "gain_db": -4.25,
        "limiter": 0.8913,
        "degraded": false,
        "decoded_stereo_peak": 0.8421,
        "decoded_samples_above_full_scale": 0,
        "mix_profile_json": ".../newfilm/mix_profile.json"
      },
      "files": {
        "output_dir": ".../output_001",
        "status_json": ".../status.json",
        "stages_json": ".../stages.json",
        "source_plan_json": ".../timeline/source_plan.json",
        "global_mapping_json": ".../timeline/global_mapping.json",
        "speakers_raw_json": ".../timeline/speakers_raw.json",
        "track_assignments_json": ".../timeline/track_assignments.json",
        "timeline_map_json": ".../timeline/timeline_map.json",
        "subtitle_srt": ".../subs/remapped.srt",
        "vocals_wav": ".../audio/vocals.wav",
        "background_wav": ".../audio/background.wav",
        "picture_mp4": ".../picture.mp4",
        "shotcut_mlt": ".../shotcut_001.mlt",
        "shotcut_display_json": ".../shotcut_display.json",
        "evidence_frames_jpg": ".../process/frames.jpg",
        "evidence_timeline_png": ".../process/timeline_tracks_actual.png"
      }
    }
  ]
}
```
