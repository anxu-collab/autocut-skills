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
  1. **Agent Takeover 1 (Cross-Episode Story Remix)**: Read the scoped episodes' dialogue and actual storyboards, index character identities and source-timed plot beats, then choose one complete conflict arc. Write a new narrated story with a grounded hook, changing stakes, a real turn and payoff or suspense ending in `recap_story_plan.json.narrative_beats`. Select only shots that prove those beats in `visual_audio_board.json` and `clip_plan.json`; map each shot to a narrative beat and keep only a few decisive original lines in `required_evidence.nodes`. Non-linear order is a creative choice, never a fixed formula or a substitute for causal clarity.
  2. **Agent Takeover 2 (Narration-Led Storytelling)**: Read `agent_brief_narration.json` (post-cut timeline, `protected_audio` windows, real measured `voice_characters_per_second`), and write a lively `narration.json` mapped to the narrative beats. Narration must connect events across episodes, explain changing relationships and stakes, and occupy at least 60% of the finished timeline by actual TTS duration; do not overlap must-keep original dialogue.
- **漫剧模式 (`--genre manju`)**: Default to 3:15 and keep the finished target in 3:00–3:30; task creation and Steps 2–3 reject out-of-range targets. The two Agent takeovers remain mandatory. First build `story_index.json` with source-timed characters and plot beats for every selected episode; Step 2 and Step 3 reject a missing or incomplete index. Use [manju-mode.md](./references/manju-mode.md) to track character emotion evidence, cut causally meaningful short shots instead of joining long excerpts, revise the hook and narration for actual story beats, and label each narration segment with a supported local TTS emotion. Human editorial review and 剪映 export remain opt-in.
- **Multi-episode ending**: Default to a source-grounded unresolved conflict, a timecoded teaser when next-episode footage exists, and one short spoken follow invitation. If no next-episode evidence exists, frame the uncertainty as a question instead of inventing a preview. Follow the ending rules in [manju-mode.md](./references/manju-mode.md); do not add a fixed corner label.
- **Local Scripts own (deterministic media, voiceover, stem-aware mixing & 8-track export)**:
  - Title-aligned task directory creation (`<work_root>/<新标题>-解说-<uid8>/`), source SHA/stat locking, automatic `shotcut_vocals.wav` / `shotcut_background.wav` stem discovery, local `timeline_map.json` understanding, and voice speech-rate calibration (`scripts/step1_init.py`).
  - Strict `clip_plan.json` contract validation, a manju index and edit-density gate (no continuous excerpt over 18s; about one meaningful cut per 12s), upstream `cut.py` + `shot_review.py` (`<=0.20s` flash-sliver guard), mandatory per-clip portrait framing, and post-cut narration brief assembly (`scripts/step2_cut.py`). Local OpenCV samples each selected clip, anchors a stable 9:16 crop on detected faces (or records a centre fallback when no face is visible), and writes `portrait_framing.json` with every decision. Missing OpenCV blocks the doctor/render instead of silently disabling framing. This stage runs locally without an Agent or model call.
  - Audible-source `validate.py` + triple original-audio handoff guard (`0.001s` tolerance), local `Fun-CosyVoice3` CUDA synthesis (`tts_workers=1`, `short_video_stable`, `zero_shot`, SHA-256 voice lock), **stem-aware audio remix** (intact original BGM + optional `--bgm` music track looped cleanly underneath + original vocals softly ducked to `0.14` during narration and smoothly raised to `1.0` when narration pauses; never brutally muted), `-14 LUFS` loudnorm, title-aligned delivery (`<新标题>-解说.mp4`), and 8-track Chinese Shotcut `.mlt` export (`scripts/step3_render.py`, supports `--bgm <music>` and `--remix-only`).

## Bundled Curated High-Quality Voices

To guarantee high-quality human narration on any machine without bloating the skill archive, `autocut-recap` bundles **5 AutoCut-verified curated narration voices** under `voices/` with SHA-256 integrity checks, and automatically merges all additional voices from local `Fun-CosyVoice3/app/voices.yaml` (e.g. `V001`–`V051`):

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

- **Preset Safety Policy**: Ordinary narration stays on `short_video_stable` (`zero_shot`, `speed=1.0`, `sentence_gap_ms=160`). In `manju` mode only, a short segment with a local `emotion` label uses Fun-CosyVoice3's existing emotion preset (`instruct2`) with the same voice reference; a `neutral` segment stays on `short_video_stable`. The wrapper rejects emotion segments over 18s. Listen for instruction leakage or changed timbre before accepting an emotional take; never use `product_explain` on long narration.
  The current `calm_explain` narrator tone is the user-reviewed quick, bright, mischievous delivery: lift briefly on a source-grounded contrast, pop a short teasing word, then end cleanly without a sigh or drawn-out tail. Keep `tts_speed=1.13`. The bundled default reference WAV is `voices/USER_chujian_reference.wav`; its SHA-256 is locked in `voices/catalog.yaml`.
- **Portability Guarantee**: Even if a target machine's `Fun-CosyVoice3` installation does not have `V027`/`V047`/`V050`/`V051` in its `app/voices.yaml`, `stage_adapter.py` automatically registers the bundled reference WAV + `reference_text` in-memory for the short-lived TTS subprocess.

## GPU Resource Policy (On-Demand & Immediate Release)

- Every heavy stage (`calibrate_voice`, `voiceover.py`, `assemble.py`) runs inside `lib/runtime.py::run_isolated` (Windows `JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE` / POSIX `start_new_session` + `killpg`).
- Zero resident GPU daemon; `Fun-CosyVoice3` loads in-process for the TTS stage only (`tts_workers=1`) and exits immediately so the OS reclaims 100% of VRAM.
- `require_gpu_ready()` checks `nvidia-smi` thresholds (`gpu.max_memory_mib: 6000`, `gpu.max_utilization_pct: 95`) before starting TTS.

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

    B1 --> A1[["AGENT TAKEOVER 1: Write recap_story_plan.json, visual_audio_board.json, clip_plan.json"]]
    A1 --> S2["Step 2: scripts/step2_cut.py (Validate required_evidence.nodes, Upstream cut.py + shot_review.py)"]
    S2 --> B2[("clip_plan_validated.json + agent_brief_narration.json")]

    B2 --> A2[["AGENT TAKEOVER 2: Write narration.json Obeying Voice CPS & Protected Original Audio"]]
    A2 --> S3["Step 3: scripts/step3_render.py (Triple Handoff Guard, Fun-CosyVoice3 TTS, Assemble, 8-Track Shotcut MLT)"]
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
  [--target-minutes 12] \
  [--voice USER_初见玫瑰_参考人声_20261203] \
  [--genre manju] \
  [--title "<OVERRIDE_TITLE>"]
```

- Creates `<WORK_ROOT>/<新标题>-解说-<uid8>/` aligned to `series.title` from `delivery_manifest.json`.
- Emits `task_path` (`autocut_task.json`) and `agent_brief_clips_path` (`agent_brief_clips.json`).

### Agent Takeover 1: Story Plan, Clip Selection & Must-Keep Original Dialogue

1. Read `agent_brief_clips.json` and [prompts-and-rules.md](./references/prompts-and-rules.md) (§1).
   For `manju`, read [manju-mode.md](./references/manju-mode.md), check the actual storyboards/footage, and include `hook` plus each selected character emotion and its evidence in the creative files.
2. Write three files inside `<TASK_DIR>`:
   - `recap_story_plan.json` (`{pov, spine, chapters}`)
   - `visual_audio_board.json` (`{clips, protected_dialogue}`)
   - `clip_plan.json` (`{target_duration, clips, required_evidence: {nodes: [...], before: []}}`)
3. Every clip must have valid `source_id`, non-overlapping `[start, end]` inside `safe_quiet_windows`, and `required_evidence.nodes` MUST contain at least one `track: "audio"` must-keep original dialogue node covering complete dialogue lines.

### Step 2: Validate Clip Plan, Execute Rough Cut & Build Narration Brief

```bash
python scripts/step2_cut.py --task "<TASK_PATH>"
```

- Validates `clip_plan.json`, runs upstream `cut.py` + `shot_review.py`, and emits `agent_brief_narration.json`.

### Agent Takeover 2: Write Narration Script

1. Read `agent_brief_narration.json` and [prompts-and-rules.md](./references/prompts-and-rules.md) (§2).
   For `manju`, use the `local_emotion_presets` listed in the brief and the writing pass in [manju-mode.md](./references/manju-mode.md).
2. Write `<TASK_DIR>/narration.json` — a JSON array of `{start, end, narration, overlaps_speech, pause_after_ms}` in edited timeline seconds. `manju` also requires an `emotion` on every segment (`neutral` or a listed local preset), with at least one expressive segment.
3. Size each narration line using `voice_characters_per_second` (leaving breathing room) and **never overlap any `protected_audio` window** (enforced at `0.001s` tolerance).

### Step 3: Synthesize Voiceover, Stem-Aware BGM/Vocal Remix & Export 8-Track Shotcut MLT

```bash
python scripts/step3_render.py --task "<TASK_PATH>" [--bgm "<INSTRUMENTAL_BGM_MP3>"] [--delivery-dir "<DELIVERY_DIR>"] [--remix-only] [--skip-shotcut]
```

- By default (`recap.audio_mix.mode: stem_duck`), `step3_render.py` keeps original BGM (`shotcut_background.wav`) intact throughout, loops optional `--bgm` instrumental music smoothly underneath, and softly ducks original vocals (`shotcut_vocals.wav`) to `0.14` during narration while raising them back to `1.0` whenever narration pauses (`0.20s` smooth fade).
- Pass `--remix-only` after tweaking `configs/default.yaml` gains or switching `--bgm` to re-mix in seconds without re-running TTS.
- Optional modules: `--editorial-review` creates a pending human review sheet; fill every check and run `python scripts/editorial_review.py --manifest "<recap_delivery_manifest.json>"` to close it. `--export-jianying` exports an editable draft through the bundled exporter; `--jianying-no-bundle-media` leaves source paths external. Both are off by default and are not required for a finished automatic recap.

### Verification Checklist

Before reporting completion to the user, verify `recap_delivery_manifest.json`:
1. `video.path` (`<新标题>-解说.mp4`) exists with valid `sha256` and `duration_sec > 0`.
2. `voice.voice_id` and `voice.preset == "short_video_stable"` match the chosen voice with verified `reference_sha256`.
3. `files.audible_source_evidence_json` and `files.final_qc_json` exist.
   Confirm the task's `portrait_framing.json` has one recorded crop decision per validated clip. A `center_no_face` decision is an explicit fallback, not a claim that a subject was tracked.
4. `files.shotcut_mlt` (`<新标题>-解说.mlt`) exists (unless `--skip-shotcut`) with all 8 Chinese tracks (`解说画面`, `原片声音`, `解说旁白`, `旁白字幕`, `原声字幕`, `辅助字幕`, `辅助声音`, `备用声音`).
5. For `manju`, confirm `narration_performance.expressive_segments > 0`, every `tts_meta.json` segment keeps its authored `emotion`, and listen to expressive takes for instruction leakage, changed voice color and fit against the actual picture. Review the hook, character emotion evidence, story continuity and humor against source frames/dialogue before calling the creative quality complete.
