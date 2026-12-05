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
  1. **Agent Takeover 1 (Cross-Episode Story Remix)**: Read the locally extracted `source_dialogue_index.json` once, then inspect only relevant storyboards/footage. Index character identities and source-timed plot beats, choose one conflict arc, and write its story, shot plan and a few decisive original lines. Reuse the source analysis cache; do not rerun ASR or reread full episode logs for each revision.
  2. **Agent Takeover 2 (Narration-Led Storytelling)**: Read the **pre-render** `agent_brief_narration.json` (normalized output timeline, protected dialogue windows, measured voice rate), then write `narration.json` before any video encoding. Narration adds causes, contrasts, a brief grounded tease or suspense; it does not translate, paraphrase or repeat lines that the selected original dialogue already says. Leave the original line its own audible window. Actual TTS speech must occupy at least 60% of the final timeline.
- **漫剧模式 (`--genre manju`)**: Default to 3:15 and keep the finished target in 3:00–3:30; task creation and Steps 2–3 reject out-of-range targets. The two Agent takeovers remain mandatory. First build `story_index.json` with source-timed characters and plot beats for every selected episode; Step 2 and Step 3 reject a missing or incomplete index. Use [manju-mode.md](./references/manju-mode.md) to track character emotion evidence, cut causally meaningful short shots instead of joining long excerpts, revise the hook and narration for actual story beats, and label each narration segment with a supported local TTS emotion. Human editorial review and 剪映 export remain opt-in.
- **Multi-episode ending**: Default to a source-grounded unresolved conflict, a timecoded teaser when next-episode footage exists, and one short spoken follow invitation. If no next-episode evidence exists, frame the uncertainty as a question instead of inventing a preview. Follow the ending rules in [manju-mode.md](./references/manju-mode.md); do not add a fixed corner label.
- **Local Scripts own (deterministic media, voiceover, stem-aware mixing & 8-track export)**:
  - Title-aligned task directory creation (`<work_root>/<新标题>-解说-<uid8>/`), source SHA/stat locking, automatic `shotcut_vocals.wav` / `shotcut_background.wav` stem discovery, local `timeline_map.json` understanding, and voice speech-rate calibration (`scripts/step1_init.py`).
  - Strict `clip_plan.json` validation and a manju edit-density gate. For manju, `scripts/step2_cut.py` defaults to the vendored `cut.py --normalize-only`: it snaps/QCs the plan and builds the narration brief **without rendering any video**. Once the Agent has written the script, Step 3 performs the single planned cut, portrait framing, TTS and final render. `shot_review.py` still guards flash slivers; any exceptional repair must be based on a concrete QC finding. Local OpenCV records one 9:16 crop decision per clip.
  - Audible-source handoff guard (`0.001s` tolerance), local `Fun-CosyVoice3` CUDA synthesis and stem-aware remix. In **manju**, original vocal stems are admitted only in the explicitly protected original-dialogue windows; narrator and source speech cannot compete. Original BGM remains underneath when separate stems exist. Ordinary `short_drama` retains its existing soft-duck mix. Step 3 exports the MP4 and optional Shotcut project; Jianying remains opt-in.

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

## Low-Quota Execution for Manju

- Treat local ASR, cut normalization, FFmpeg and TTS as batch code. Read the cached `source_dialogue_index.json` once; do creative story selection and narration in the two Agent takeovers. Never run a new Agent turn for routine progress polling or paste full stage logs into context.
- Default sequence: Step 1 cached source analysis → Agent story/clip plan → Step 2 plan-only QC → Agent narration and original-dialogue handoff check → Step 3 single cut/TTS/render → compact QC report. Step 2 must not encode a throwaway rough cut.
- The manju 60% narrator-coverage gate runs immediately after TTS metadata is available, before final video assembly. A sparse draft can be revised while keeping the cut and unchanged TTS segments cached.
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

    B1 --> A1[["AGENT TAKEOVER 1: Read cached dialogue once; write story and clip plan"]]
    A1 --> S2["Step 2 manju: normalize/QC plan only; no video render"]
    S2 --> B2[("planned clip_plan_validated.json + agent_brief_narration.json")]

    B2 --> A2[["AGENT TAKEOVER 2: Write narration.json Obeying Voice CPS & Protected Original Audio"]]
    A2 --> S3["Step 3: one cut + portrait crop + TTS + assemble + QC"]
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

1. Read `agent_brief_clips.json` and, for `manju`, its `source_dialogue_index.json` path **once**; inspect only relevant source footage. Apply [prompts-and-rules.md](./references/prompts-and-rules.md) (§1).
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

- For `manju`, validates and snaps `clip_plan.json` with the existing `cut.py --normalize-only` path, emits `agent_brief_narration.json`, and leaves `edited_source.mp4` unrendered. Ordinary mode keeps cut-first behavior. `--render-now` is only for a deliberate legacy/repair run.

### Agent Takeover 2: Write Narration Script

1. Read `agent_brief_narration.json` **before the first video cut** and [prompts-and-rules.md](./references/prompts-and-rules.md) (§2).
   For `manju`, use the `local_emotion_presets` listed in the brief and the writing pass in [manju-mode.md](./references/manju-mode.md).
2. Write `<TASK_DIR>/narration.json` — a JSON array of `{start, end, narration, overlaps_speech, pause_after_ms}` in edited timeline seconds. `manju` also requires an `emotion` on every segment (`neutral` or a listed local preset), with at least one expressive segment.
3. Size each narration line using `voice_characters_per_second` (leaving breathing room) and **never overlap any `protected_audio` window** (enforced at `0.001s` tolerance).

### Step 3: Synthesize Voiceover, Stem-Aware BGM/Vocal Remix & Export 8-Track Shotcut MLT

```bash
python scripts/step3_render.py --task "<TASK_PATH>" [--bgm "<INSTRUMENTAL_BGM_MP3>"] [--delivery-dir "<DELIVERY_DIR>"] [--remix-only] [--skip-shotcut]
```

- In `manju`, when source stems exist, `step3_render.py` keeps source BGM and plays source vocals only during protected original-dialogue windows. The narrator speaks in separate windows. Ordinary mode retains the configured `0.14` vocal duck mix.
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
