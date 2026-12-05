---
name: autocut-recap
description: >-
  Use when turning autocut-story delivery_manifest.json or story_NNN.mp4 plus timeline_map.json into a Chinese
  narrated short-drama or animated-drama (漫剧) recap, including local voiceover and an editable project.
---

# AutoCut Recap Standalone Skill

This is the **second independent skill** in the AutoCut short-drama pipeline (sibling to `autocut-story`).
It takes rendered story cuts (`delivery_manifest.json` from `autocut-story`, or `story_NNN.mp4` + `timeline_map.json`) and produces a complete narrated recap video + 8-track Chinese Shotcut `.mlt` project with **zero external LLM API keys** and **out-of-the-box high-quality Chinese human voices**.

## Responsibility Split

- **Host Agent owns (2 creative takeovers — zero external LLM API keys)**:
  1. **Story first**: Read the locally extracted `source_dialogue_index.json` once, inspect relevant footage, build `story_index.json` and `recap_story_plan.json`, then write the complete **untimed** `story_script.json` in narrative order. Each unit is narrator text or a chosen original line, with evidence and visual intent. Choose a point of view and conflict before deciding shot lengths.
  2. **Joint arrangement after measured voice**: Run `step_story_voice.py` to measure real TTS durations without cutting video. Then arrange narration, original dialogue and shots together in `narration.json`, `clip_plan.json` and `visual_audio_board.json`. Adjust only the relevant story units if timing needs work, remeasure changed text, and lock the timeline with Step 2's render-free check.
- **漫剧模式 (`--genre manju`)**: Around **3 minutes** is the preferred pacing, not a hard duration limit. A longer conflict may become separate, individually coherent recap parts (`story_script.json.part_number`). The story and measured voice lead the shot plan; no forced 60% narrator quota or filler. Step 2 checks source evidence, line order, actual voice fit and dialogue handoffs before the single planned cut. Human editorial review and 剪映 export remain opt-in.
- **Multi-episode ending**: Default to a source-grounded unresolved conflict, a timecoded teaser when next-episode footage exists, and one short spoken follow invitation. If no next-episode evidence exists, frame the uncertainty as a question instead of inventing a preview. Follow the ending rules in [manju-mode.md](./references/manju-mode.md); do not add a fixed corner label.
- **Local Scripts own (deterministic media, voiceover, stem-aware mixing & 8-track export)**:
  - Title-aligned task directory creation (`<work_root>/<新标题>-解说-<uid8>/`), source SHA/stat locking, automatic `shotcut_vocals.wav` / `shotcut_background.wav` stem discovery, local `timeline_map.json` understanding, and voice speech-rate calibration (`scripts/step1_init.py`).
  - Local TTS measures `story_script.json` before any shot is locked, using a cache keyed by text and voice rather than timeline position. `scripts/step2_cut.py` then uses vendored `cut.py --normalize-only` to validate and snap the jointly authored plan **without rendering video**. Step 3 performs the single planned cut, portrait framing, cached TTS placement and final render. `shot_review.py` guards flash slivers; any exceptional recut needs a concrete QC finding.
  - Audible-source handoff guard (`0.001s` tolerance), local `Fun-CosyVoice3` CUDA synthesis and stem-aware remix. In **manju**, original vocal stems are admitted only in the explicitly protected original-dialogue windows; narrator and source speech cannot compete. Original BGM remains underneath when separate stems exist. Ordinary `short_drama` retains its existing soft-duck mix. Step 3 exports the MP4 and optional Shotcut project; Jianying remains opt-in.

## Bundled Curated High-Quality Voices

`autocut-recap` bundles **5 curated narration references** under `voices/` with SHA-256 integrity checks, and automatically merges additional voices from local `Fun-CosyVoice3/app/voices.yaml` (e.g. `V001`–`V051`). Actual synthesized voice quality requires listening:

| Voice ID (prefix accepted) | Role | Preset (locked) | Notes |
|---|---|---|---|
| `USER_初见玫瑰_参考人声_20261203` (`USER_初见玫瑰`) | **Default Female Narration** | `short_video_stable` (`zero_shot`) | Locked default reference voice (isolated via `vocal_remover`, SHA-256 verified) |
| `V027_男32_阴柔男配高闷快_配角_中性` (`V027`) | Alternative Male Narration | `short_video_stable` (`zero_shot`) | Verified in AutoCut v6 production; crisp, stable, zero instruction leakage |
| `V047_女32_低沉旁白低亮慢_辅助_中性` (`V047`) | Deep Female Narration | `short_video_stable` (`zero_shot`) | Ideal for suspense / emotional / twist dramas |
| `V050_女32_少女旁白高中慢_辅助_中性` (`V050`) | Youthful Female Narration | `short_video_stable` (`zero_shot`) | Ideal for light / urban / romance dramas |
| `V051_女32_知性旁白中闷中_辅助_中性` (`V051`) | Intellectual Female Narration | `short_video_stable` (`zero_shot`) | Ideal for family / workplace / growth dramas |

List all bundled + local voices at any time:
```bash
python scripts/list_voices.py
```

- **Preset Safety Policy**: Task-level `voice.preset` records `short_video_stable` (`zero_shot`) as the baseline, not the actual preset of every segment. In `manju`, a non-neutral local `emotion` uses the corresponding `instruct2` preset with the same voice reference; `neutral` uses the baseline. The wrapper rejects emotion segments over 18s. Listen for instruction leakage or changed timbre before accepting an emotional take; never use `product_explain` on long narration.
  The current `calm_explain` narrator tone is the user-reviewed quick, bright, mischievous delivery: lift briefly on a source-grounded contrast, pop a short teasing word, then end cleanly without a sigh or drawn-out tail. New tasks take `tts_speed` from the merged config (currently 1.13) and persist it in `autocut_task.json`; the stored task value is passed to the engine on resume. If absent, the engine preset default applies. The preset's nominal 1.0 is overridden by an explicit task speed. The bundled default reference WAV is `voices/USER_chujian_reference.wav`; its SHA-256 checks reference file identity and integrity, not generated voice quality. Listen to the actual output.
- **Portability Guarantee**: Even if a target machine's `Fun-CosyVoice3` installation does not have `V027`/`V047`/`V050`/`V051` in its `app/voices.yaml`, `stage_adapter.py` automatically registers the bundled reference WAV + `reference_text` in-memory for the short-lived TTS subprocess.

## GPU Resource Policy (On-Demand & Immediate Release)

- Every heavy stage (`calibrate_voice`, `voiceover.py`, `assemble.py`) runs inside `lib/runtime.py::run_isolated` (Windows `JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE` / POSIX `start_new_session` + `killpg`).
- No resident TTS GPU daemon; `Fun-CosyVoice3` loads in the TTS subprocess (`tts_workers=1`), which exits after inference. The OS and driver reclaim its resources; exact reported free VRAM depends on the environment and other processes.
- `require_gpu_ready()` checks `nvidia-smi` thresholds (`gpu.max_memory_mib: 6000`, `gpu.max_utilization_pct: 95`) before starting TTS.

## Low-Quota Execution for Manju

- Treat local ASR, cut normalization, FFmpeg and TTS as batch code. Read the cached `source_dialogue_index.json` once; do creative story selection and narration in the two Agent takeovers. Never run a new Agent turn for routine progress polling or paste full stage logs into context.
- Default sequence: Step 1 cached source analysis → Agent writes untimed story and chosen original lines → `step_story_voice.py` measures local TTS → Agent jointly arranges text/dialogue/visuals → Step 2 plan-only QC → Step 3 single cut/assembly → compact QC report. Step 2 must not encode a throwaway rough cut.
- Measure narrator coverage as an internal diagnostic, but never insert filler to reach a fixed percentage. Keep original dialogue when it carries the moment better than narration.
- If QC finds a concrete defect, identify its exact source/time window first. For audio gain/music changes use `--remix-only`; for a narration edit reuse per-segment TTS cache; recut only when the source in/out point itself is wrong. Do not rerun all episodes, TTS segments or stages to monitor status.
- Original dialogue and narrator are complementary tracks. Reserve complete original lines in `required_evidence.nodes`, keep narrator windows outside them, and do not restate audible lines. In manju with stems, only protected source dialogue reaches the final mix.

Detailed rules and schemas:
- Complete orchestration & audio-handoff diagram: [workflow-diagram.md](./references/workflow-diagram.md)
- Agent creative rules for Takeovers 1 & 2: [prompts-and-rules.md](./references/prompts-and-rules.md)
- Animated-drama writing, character emotion, and local TTS labels: [manju-mode.md](./references/manju-mode.md)
- Input/output JSON contracts: [json-contracts.md](./references/json-contracts.md)

---

## Complete 3-Step Orchestration Flowchart

```mermaid
flowchart TD
    START(["Input: delivery_manifest.json from autocut-story"]) --> DOC["Pre-flight Gate: scripts/doctor.py --work-root WORK_ROOT"]
    DOC -->|"ready = false (exit 1)"| FIX[["AGENT SETUP: Locate ffmpeg/ffprobe & Fun-CosyVoice3, Persist via --save-local"]]
    FIX --> DOC
    DOC -->|"ready = true (exit 0)"| S1["Step 1: scripts/step1_init.py (Create Title-Aligned Dir, Local Understand, Calibrate Voice)"]
    S1 --> B1[("agent_brief_clips.json + voice_sample/measurement.json")]

    B1 --> A1[["AGENT: story_index + full untimed story_script with chosen original lines"]]
    A1 --> V["step_story_voice.py: synthesize and measure narrator segments"]
    V --> A2[["AGENT: jointly arrange narration, dialogue and shots"]]
    A2 --> S2["Step 2 manju: normalize/QC timing only; no video render"]
    S2 --> B2[("locked planned timeline + original-audio windows")]
    B2 --> S3["Step 3: one cut + portrait crop + cached TTS + assemble + QC"]
    S3 --> OUT[("DELIVERY: <新标题>-解说/<新标题>-解说.mp4 + <新标题>-解说.mlt + recap_delivery_manifest.json")]
```

---

## Pre-Flight Environment Gate (MANDATORY)

Before running Step 1–3, always run `scripts/doctor.py`:

```bash
python scripts/doctor.py --work-root "<WORK_ROOT>"
```

- **Exit 0 (`ready: true`)**: FFmpeg, FFprobe, Python dependencies, vendored `video-recap`, bundled curated voices (SHA-256 verified), and local `Fun-CosyVoice3` CUDA Python are all ready.
- **Exit 1 (`ready: false`)**: Follow `remediation[]` items. If `Fun-CosyVoice3` or `ffmpeg`/`ffprobe` exist on disk in another folder, persist them once into machine-local `configs/local.yaml`:
  ```bash
  python scripts/doctor.py \
    --cosyvoice-root "<COSYVOICE_DIR>" \
    --tts-python "<COSYVOICE_PYTHON>" \
    [--ffmpeg "<FFMPEG>"] [--ffprobe "<FFPROBE>"] \
    --save-local
  ```

---

## 3-Step Execution Procedure

### Step 1: Initialize Title-Aligned Task, Analyze Locally & Calibrate Voice

```bash
python scripts/step1_init.py \
  --manifest "<AUTOCUT_STORY_DELIVERY_MANIFEST_JSON>" \
  --work-root "<WORK_ROOT>" \
  [--outputs 001,002] \
  [--target-minutes 3] \
  [--voice USER_初见玫瑰_参考人声_20261203] \
  [--genre manju] \
  [--title "<OVERRIDE_TITLE>"]
```

- Creates `<WORK_ROOT>/<新标题>-解说-<uid8>/` aligned to `series.title` from `delivery_manifest.json`.
- Emits `task_path` (`autocut_task.json`) and `agent_brief_clips_path` (`agent_brief_clips.json`).
- Directory input is also supported: `python scripts/step1_init.py --media-dir "<STORY_DIR>" --batch-work "<BATCH_WORK>" --work-root "<WORK_ROOT>" --genre manju --title "<TITLE>"`. It discovers `story_NNN.mp4` and the matching `output_NNN/timeline/timeline_map.json` beneath `BATCH_WORK` or `BATCH_WORK/main_new`. This interface does not accept an arbitrary single MP4 path; a valid matching dialogue timeline is required.

### Manju: Write the Story Before Shots

1. Read `source_dialogue_index.json` once and inspect relevant frames. Write `story_index.json`, `recap_story_plan.json` and **untimed** `story_script.json`. The latter lists narration and original-dialogue units in story order, each with evidence beat IDs, visual intent and a narrative beat ID. `part_number` identifies a separate coherent recap when the source conflict is too large for one short video.
2. Measure the narrator text with the approved local voice, **before making `clip_plan.json`**:

   ```bash
   python scripts/step_story_voice.py --task "<TASK_PATH>"
   ```

   This writes `story_voice_measurement.json`; unchanged text reuses cached audio. It does not encode video.
3. Use the measured durations to jointly write `visual_audio_board.json`, `clip_plan.json` and `narration.json`. `clip_plan.json.required_evidence.nodes[].id` matches each chosen original-dialogue `story_script.units[].id`; each `narration.json[]` has matching `story_unit_id`, unchanged text and emotion. Give original dialogue its full sentence and separate narrator windows. Adjust the story text and remeasure only when its wording changes.

### Step 2: Lock the Joint Timeline Without Rendering

```bash
python scripts/step2_cut.py --task "<TASK_PATH>"
```

- For `manju`, checks that the story was measured before the shot plan; validates narration fit, original-dialogue coverage and story order; snaps clips with existing `cut.py --normalize-only`; then locks the plan without creating `edited_source.mp4`. Ordinary mode retains cut-first behavior. `--render-now` is a legacy/repair override.

### Ordinary Short-Drama Mode: Existing Cut-First Handoff

The existing `short_drama` path still writes `clip_plan.json`, runs Step 2 to produce a rough cut, then writes `narration.json` from `agent_brief_narration.json`. This exception does not apply to new `manju` work.

### Step 3: Synthesize Voiceover, Stem-Aware BGM/Vocal Remix & Export 8-Track Shotcut MLT

```bash
python scripts/step3_render.py --task "<TASK_PATH>" [--bgm "<INSTRUMENTAL_BGM_MP3>"] [--delivery-dir "<DELIVERY_DIR>"] [--remix-only] [--skip-shotcut]
```

- In `manju`, when source stems exist, `step3_render.py` keeps source BGM and plays source vocals only during protected original-dialogue windows. The narrator speaks in separate windows. Ordinary mode retains the configured `0.14` vocal duck mix.
- If any source lacks separate stems, manju uses the mixed original track: its gain falls to zero during narration (with a short transition), so original music also drops out; outside narration the original mix returns. Optional external BGM can fill that gap. Check the handoffs by listening.
- Pass `--remix-only` after tweaking `configs/default.yaml` gains or switching `--bgm` to re-mix in seconds without re-running TTS.
- Optional modules: `--editorial-review` creates a pending human review sheet; fill every check and run `python scripts/editorial_review.py --manifest "<recap_delivery_manifest.json>"` to close it. `--export-jianying` exports an editable draft through the bundled exporter; `--jianying-no-bundle-media` leaves source paths external. Both are off by default and are not required for a finished automatic recap.

### Verification Checklist

Before reporting completion to the user, verify `recap_delivery_manifest.json`:
1. `video.path` (`<新标题>-解说.mp4`) exists with valid `sha256` and `duration_sec > 0`.
2. `voice.voice_id` and the task-level baseline `voice.preset == "short_video_stable"` match the chosen voice; verify `reference_sha256` for reference integrity. Check segment emotion metadata and listen to the generated audio for tone, clarity and voice consistency.
3. `files.audible_source_evidence_json` and `files.final_qc_json` exist.
   Confirm the task's `portrait_framing.json` has one recorded crop decision per validated clip. A `center_no_face` decision is an explicit fallback, not a claim that a subject was tracked.
4. `files.shotcut_mlt` (`<新标题>-解说.mlt`) exists (unless `--skip-shotcut`) with all 8 Chinese tracks (`解说画面`, `原片声音`, `解说旁白`, `旁白字幕`, `原声字幕`, `辅助字幕`, `辅助声音`, `备用声音`).
5. For `manju`, confirm `files.story_script_json` and `files.story_voice_measurement_json` exist, the planned order matches the measured story, and `narration_performance.expressive_segments > 0`. Listen to emotional takes for changed voice color and check original dialogue versus narrator handoffs. Treat `duration_advice` as pacing guidance, not a pass/fail gate.
