---
name: autocut-recap
description: >-
  Use when turning raw episode videos, a video directory, or autocut-story outputs into a Chinese narrated short-drama or animated-drama recap through a five-step local pipeline (material analysis, Agent authoring, voiceover & timeline arrangement, formal render, technical acceptance), delivering a burned-subtitle MP4 plus a matching SRT with no external LLM API key and no editing-project exports.
---

# AutoCut Recap Standalone Skill

This is the **second independent skill** in the AutoCut short-drama pipeline (sibling to `autocut-story`).
It accepts raw source files or a directory, and autocut-story outputs; it runs a five-step local pipeline (series material analysis → Agent authoring → voiceover & mixdown arrangement → formal render → technical acceptance) and delivers **a burned-subtitle MP4 plus a matching SRT**. Delivery contains no editing-project export of any kind. The Agent's creative phase runs without an external LLM API key.

## Responsibility Split

- **Step 2 — Host Agent owns creation (zero external LLM API keys)**:
  Read the material index and series continuity, inspect important or doubtful footage on demand, decide this episode's story range and causal chain, and write a complete, coherent, entertaining narration script. Split it into natural narrative units and save `authoring.yaml`:
  - `units[]`: narration text, emotion and narrative goal per unit;
  - `shot_plan.slots[]`: ordered slot positions per unit, each with ordered `alternatives` (one is chosen by the program); `required: true` slots cannot be dropped by the program;
  - `keep_original_audio[]`: must-keep original lines with exact evidence IDs and `placement` limited to the enum `before_narration` / `after_narration` (to insert audio mid-speech, split the narration into two units; no `inside` semantics);
  - `planned_continuity`: audience-known additions, resolved hooks, new hooks and the next-position plan for this episode.
  Step 2 also does a rough speech-rate estimate as a creative hint only — no hard character gates, no shot-length locking before formal measurement.
- **Step 3 — Program-primary, one Agent review loop**: the program validates the authoring structure and material references, synthesizes (or reuses cached) formal voiceover, measures real WAV durations, valid speaking intervals and actual speech rate, solves the arrangement (protecting original audio and key visuals first, choosing alternatives per slot, safe trim/extend and bounded speed changes), runs the duration / coverage / protection-window checks, and renders a low-resolution full preview with real composition, real audio and final subtitle layout. The Agent then does **one centralized content review** of story and audio-visual semantics, requests targeted repairs per unit if needed (never a full rewrite), and the program locks the complete `timeline.yaml`.
- **Step 4 & Step 5 — Program only**: Step 4 renders the locked timeline to the current revision directory (same plan, only resolution and encoding change). Step 5 performs technical acceptance of the final MP4 and SRT and commits series continuity idempotently.
- **Human listening stays separate**: automated checks are technical; final audio review by the user remains necessary and is never equated with a passing check.
- **Continuous execution**: carry authorized work through rendering, checks and targeted repairs without routine confirmation stops; respect explicit user review checkpoints and existing authorization.

## Hard Numbers and Locked Choices

| Item | Rule |
|---|---|
| Narration coverage | Union of measured valid speaking intervals of the formal narration WAVs ÷ final video duration, **strictly `> 0.70`** (0.70 exactly fails). Hard acceptance gate — and the only way to pass is real narration: never insert filler to reach the ratio; failure is recorded, not papered over. |
| Target duration | Default **180 s**, written as the initial value of `task.settings.target_duration_sec` at task creation; tolerance ±10%; the task can explicitly override it. No rules-level default duration field exists. |
| Narrator tone | Whole video locked to a single `calm_explain` base tone (`instruct2` mode, speed **1.13**), matching the user-approved bright, brisk storytelling delivery. A uniform tone always satisfies validation; at most 1–2 light switches are allowed at rare, irreplaceable plot turns. |
| Agent repairs | At most **2 semantic revisions per narrative unit**, accumulated at task level (new revision directories do not reset the counter). Unchanged audio is reused; affected timeline, subtitles and checks are recomputed. |
| Revisions | Each revision writes to its own directory `revisions/rNNNN`; the previous valid delivery is preserved until the new one passes acceptance. |
| Series continuity | Idempotent commit keyed by `commit_key` (`<task_id>:rNNNN`): retrying the same key never duplicates records or bumps `continuity.version`; only new valid commits increment the version. |
| Subtitles | Narration plus kept original dialogue; the burned-in subtitles and the exported SRT share the same cue timeline version. |
| Content boundaries | Do not change plot facts; do not add filler; do not add a fixed corner label. |

When target duration and coverage cannot both be met, adjust shots or copy within authorized scope; if that fails, record the failure — never silently change the target duration, the coverage gate, the voice or the content scope.

## Bundled Curated High-Quality Voices

`autocut-recap` bundles **5 curated narration references** under `voices/` with SHA-256 integrity checks, and automatically merges additional voices from local `Fun-CosyVoice3/app/voices.yaml` (e.g. `V001`–`V051`). Actual synthesized voice quality requires listening:

| Voice ID (prefix accepted) | Role | Tone (locked) | Notes |
|---|---|---|---|
| `USER_初见玫瑰_参考人声_20261203` (`USER_初见玫瑰`) | **Default Female Narration** | `calm_explain` (`instruct2`, speed 1.13) | Locked default reference voice (isolated via `vocal_remover`, SHA-256 verified) |
| `V027_男32_阴柔男配高闷快_配角_中性` (`V027`) | Alternative Male Narration | `calm_explain` (`instruct2`, speed 1.13) | Verified in AutoCut v6 production; crisp, stable |
| `V047_女32_低沉旁白低亮慢_辅助_中性` (`V047`) | Deep Female Narration | `calm_explain` (`instruct2`, speed 1.13) | Suited to suspense / emotional / twist dramas |
| `V050_女32_少女旁白高中慢_辅助_中性` (`V050`) | Youthful Female Narration | `calm_explain` (`instruct2`, speed 1.13) | Suited to light / urban / romance dramas |
| `V051_女32_知性旁白中闷中_辅助_中性` (`V051`) | Intellectual Female Narration | `calm_explain` (`instruct2`, speed 1.13) | Suited to family / workplace / growth dramas |

List all bundled + local voices at any time:
```bash
python scripts/list_voices.py
```

- **Preset Policy**: the whole video locks a single `calm_explain` base tone in `instruct2` mode at speed 1.13; legacy preset-baseline framings are retired — the locked tone below is the only narrator tone. Emotion tags must map to validated local presets; unknown labels are reported before synthesis, never silently swapped to another voice or an external service.
- The reference WAV SHA-256 verifies identity, not generated voice quality; final audio remains subject to human listening.
- **Portability Guarantee**: Even if a target machine's `Fun-CosyVoice3` installation does not have `V027`/`V047`/`V050`/`V051` in its `app/voices.yaml`, the bundled reference WAV + `reference_text` are registered in-memory for the short-lived TTS subprocess.

## GPU Resource Policy (On-Demand & Immediate Release)

- Every heavy stage (analysis, TTS, rendering) runs inside `lib/runtime.py::run_isolated` (Windows `JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE` / POSIX `start_new_session` + `killpg`).
- No resident TTS GPU daemon; `Fun-CosyVoice3` loads in the TTS subprocess (`tts_workers=1`), which exits after inference. The OS and driver reclaim its resources; exact reported free VRAM depends on the environment and other processes.
- `require_gpu_ready()` checks `nvidia-smi` thresholds (`gpu.max_memory_mib: 6000`, `gpu.max_utilization_pct: 95`) before starting TTS.

## Low-Quota Execution

- Treat local ASR, cut normalization, FFmpeg and TTS as batch code. Read the cached material index once; do creative work in the Step 2 Agent phase. Never run a new Agent turn for routine progress polling or paste full stage logs into context.
- Default sequence: Step 1 cached material analysis → Step 2 Agent authoring → Step 3 voiceover → measurement → arrangement solving → preview → centralized Agent review → targeted repairs → lock the timeline → Step 4 formal render → Step 5 acceptance. Do not encode throwaway rough cuts.
- Coverage is measured as a hard gate, but only real narration passes it; never insert filler to reach the ratio. Keep original dialogue when it carries the moment better than narration.
- If acceptance finds a concrete defect, identify its exact source/time window first; re-synthesize only the changed units (TTS cache keyed by real text, voice and parameters), and recompute only the affected timeline, subtitles and checks.

---

## Complete 5-Step Orchestration Flowchart

```mermaid
flowchart TD
    START(["Input: raw episode MP4s / directory, or autocut-story outputs"]) --> DOC["Environment Gate: scripts/doctor.py --work-root WORK_ROOT"]
    DOC -->|"ready = false (exit 1)"| FIX[["AGENT SETUP: Locate ffmpeg/ffprobe & Fun-CosyVoice3, Persist via --save-local"]]
    FIX --> DOC
    DOC -->|"ready = true (exit 0)"| S1["Step 1: Series Material Analysis (program) → materials.yaml"]
    S1 --> S2[["Step 2: AGENT AUTHORING → authoring.yaml (units, slots/alternatives, keep_original_audio placement, planned_continuity)"]]
    S2 --> S3["Step 3: Voiceover & Mixdown Arrangement (program) → measure → solve → preview → AGENT centralized review → targeted repair → lock timeline.yaml"]
    S3 --> S4["Step 4: Formal Render (program) → revisions/rNNNN/delivery: burned-subtitle MP4 + SRT"]
    S4 --> S5["Step 5: Technical Acceptance & Idempotent Series Commit (program) → task completed"]
```

---

## Environment Gate (MANDATORY)

## Command entry points and parameters

Run commands from this skill's directory. Use `python scripts/<script>.py --help` for the authoritative current options; step numbers below are the workflow stages, not necessarily script names.

```powershell
python scripts/doctor.py --work-root "<series-work-root>"
python scripts/step1_init.py --input "<episode-file-or-directory>" --start 43 --end 54 --work-root "<series-work-root>" --title "<series-title>" --target-minutes 3 --skip-calibrate
python scripts/step1_init.py --task "<task.yaml>"
python scripts/step2_cut.py --task "<task.yaml>"
python scripts/step2_cut.py --task "<task.yaml>" --content-review "<review.json>"
python scripts/step4_render.py --task "<task.yaml>"
python scripts/step5_finalize.py --task "<task.yaml>"
```

`--input` accepts an original file or directory; `--start` / `--end` select episode numbers for raw input or story outputs, despite older `--help` text mentioning only `--media-dir`. Inspect the discovered source list before analysis. Use the existing series work root and continuity when continuing a series, after checking its active task and actual story position. `--target-minutes` sets the initial task target; keep an existing task's recorded target on resume. `--voice` selects a voice ID or unique prefix; omit it to use the bundled default, or preserve the prior task's explicit selection. `--skip-calibrate` skips Step 1 calibration and does not skip the later formal TTS measurement.

Step 1 generates evidence and a task, not the narration. Write `revisions/rNNNN/authoring.yaml` following the authoring contract before `step2_cut.py`. Its first run can produce the real preview and wait for Agent review; review it, write the four concrete content checks, and pass the review JSON via `--content-review` to lock the timeline. Render and finalize only the locked revision. `--new-revision` is for modifying an already delivered task, not for starting the next episode. `--export-dir` and `--keep-intermediate` are optional finalization arguments; verify choices with `--help`.

Before running any step, always run `scripts/doctor.py`:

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

## 5-Step Execution Procedure

### Step 1: Series Material Analysis (program)
Identify the series, episode order and missing material; fingerprint available files; map same-source footage; run ASR, shot/keyframe extraction, dialogue and silence boundaries, hard-subtitle region detection and visual-semantic tagging as needed, keeping evidence sources and confidence. Output: `materials.yaml` (analysis results are cached and reused when fingerprints match).

Step 1 hands over evidence, not a story verdict: which episodes and ranges are usable, what transcripts / keyframes / series background already exist, and what is still unconfirmed — list those in `materials.yaml.unknowns` instead of letting "analysis complete" hide an empty `visual_index` or empty character lists. Filling the gaps is Step 2's job.

### Step 2: Cross-Episode Understanding, Full Script, Then Shots (Agent)
Story first, shots last. The narration text follows the user-locked [narration-prompt.md](./references/narration-prompt.md); the order below is what makes that prompt land.

**2A Cross-episode understanding.** Reuse what `series.yaml` already records, then read this task's episodes against the transcripts and keyframes (`shots[].keyframe`). Cover every beat of the material, not only the shots you already like: identity, wordless action, reversals and cross-episode links need a closer look. Record what is still unknown instead of guessing. Missing keyframes can be re-extracted without re-running analysis: `python scripts/restore_keyframes.py --task <task.yaml>`.

**2B Story choice.** Pick one main line before writing: main perspective, core question, event chain, what to detail / compress / drop, which original lines deserve to be heard, and where this episode stops. Episodes do not get equal time — merge repeated information and skip filler.

**2C Full script.** Write the whole narration in order, with original-audio handoffs in place, before any shot work. Two passes: first whether the story holds (people, order, causality, prior context, payoff), then whether it is worth listening to (repeats, dead detail, spoken rhythm, handoffs). Fix problems here, not after voiceover.

**2D Units and shots.** Split the finished script by meaning into `units[]`, each tagged with `beat_id` from `story_outline.beats`. Per unit: say what it advances (`narrative_goal`), choose shots for narrative support, reserve `required: true` for positions whose loss would damage the story, and write `reason` as what the picture proves (a line, a fact, a reaction) — never "narrative shot SH015".

**2E Handoff.** Save `authoring.yaml` with `story_outline`, `units`, `planned_continuity` and `series_understanding`. `series_understanding` carries this episode's characters (with evidence ranges) and per-episode summaries; the program folds it into `series.yaml` when the review passes, leaving `continuity` to Step 5. `planned_continuity` stays what the audience knows after watching — it is not a copy of the series record.

### Step 3: Voiceover & Mixdown Arrangement (program-primary, with one Agent review loop)
Synthesize or reuse formal voiceover, measure real durations and valid speaking intervals, generate aligned subtitles, solve the shot arrangement (protecting original audio and key visuals, choosing slot alternatives, bounded trim/speed changes), check target duration, coverage and protection windows, and render a low-resolution full preview. When `task.settings.bgm_path` is set, Step 3 resolves it into `timeline.bgm` (path, SHA-256, measured RMS and a normalization factor to −20 dBFS, base gain, ducking envelope) before locking, so the preview already contains the music at an audible level. The Agent reviews story and audio-visual semantics on the preview once, requests targeted per-unit repairs (at most 2 per unit), and the program locks `timeline.yaml`.

The review checks four things and writes one concrete sentence for each into `content_review.checks` — `cross_episode_causality` (actions still have a cause after cuts and merges, relationship changes read clearly), `information_progress` (no repeated beats, no action-by-action reporting, every paragraph advances), `visual_match` (shots carry what is being said, especially cross-scene summaries and reactions), `outline_payment` (the opening question moves, key original lines stay intact, the ending lands on real plot). A bare `passed` without those notes is rejected by `step2_cut.py`. If the story or causality itself is broken, go back to Step 2 and fix that part — do not patch it with subtitles, mixing or longer shots.

### Step 4: Formal Render (program)
Verify the locked timeline and all input fingerprints, then render with the same plan (cuts, speed, composition, hard-subtitle handling, mixing, burned subtitles + SRT export) into `revisions/rNNNN/delivery/`, recording artifact identity. The task is marked `rendered`, not completed.

### Step 5: Technical Acceptance & Series Continuity (program)
Run the seven-step acceptance below, commit series continuity idempotently, activate the current valid delivery, and only then mark the task `completed`.

Acceptance also publishes the finished files into a clean folder outside the revision tree: `recap_<series>_<ep1-epN>/<series>_<ep1-epN>_解说.mp4|.srt`, rooted at `paths.delivery_root` (default `<work_root>/output`, `--export-dir` overrides, later revisions get a `_rNNNN` suffix). Only the publishable MP4 and SRT are copied; identical files are reused, a differing file is refused rather than overwritten. After that, `revisions/rNNNN/preview/`, `frames/`, `sources/*/frames/` and `cosyvoice.log` are removed as regenerable by-products (`--keep-intermediate` opts out), so the task tree keeps only audit evidence and the delivery folder stays published-ready.

### Verification Checklist

Before reporting completion to the user, verify `task.yaml` (per the v2 contract):

1. **`production`** — `revision`, `plan_fingerprint`, `graph_fingerprint`, `mp4` and `srt` paths exist and `status: rendered`; the artifacts live under `revisions/rNNNN/delivery/`. `graph_fingerprint` hashes the shared render graph, so a reuse without re-encoding is only accepted when the graph that produced the file is byte-identical to the current one.
2. **`qc`** — `status: passed` with all 14 checks passed: `files_complete`, `full_decode`, `audio_video_streams`, `output_spec`, `target_duration`, `narration_coverage`, `audio_placement`, `freeze_recorded`, `bgm_contract`, `subtitle_contract`, `black_frames`, `flash_frames`, `abnormal_silence`, `loudness`. `audio_video_streams` compares the measured video stream, audio stream and container durations (`qc.measurements.stream_alignment.max_gap_sec` ≤ 0.10 s) rather than only checking that both streams exist. `freeze_recorded` verifies that any tail freeze is declared in `timeline.freeze_segments` (`qc.measurements.freeze.freeze_total_sec` ≈ duration − video content end), so the renderer never pads on its own. `bgm_contract` checks that a configured `timeline.bgm` file still exists with the recorded SHA-256, and that its `gain_envelope` is contiguous over the whole duration with every gain > 0 (`qc.measurements.bgm`), so a silent or mismatched music bed cannot pass. The other four are measured, not inferred: black frames from `blackdetect`, abnormal silence from `silencedetect`, loudness from `ebur128`. Flash detection is two-stage: `select=gt(scene,…)` only produces high-difference candidates (normal cuts are candidates), then each candidate is re-decoded and only counted as a flash when one frame differs from both neighbours while those neighbours still match. The SRT must parse, have valid times, and share the same cue-timeline version (same fingerprint) as the burned subtitles. Coverage is recomputed from the identity-verified narration WAVs and their measured speech intervals — never by running VAD on the mixed MP4 track — and must be **strictly greater than 0.70**. Actual duration must be within ±10% of `settings.target_duration_sec`.
3. **`delivery`** — final `mp4_sha256` / `srt_sha256` recorded, `duration_sec` and `narration_coverage` match the QC results, `status: completed`, and `export` points at the clean folder whose files carry the same hashes.
4. **`finalization`** — `commit_key` recorded (`<task_id>:rNNNN`), `files_verified: true`, `series_updated: true`; the series entry's `mp4_sha256` must equal `task.delivery.mp4_sha256`, `task.production.mp4_sha256` and the hash of the file on disk. A repeat commit with the same key is idempotent only when that hash still matches; a different artifact means the revision was re-rendered and must be committed as a new revision instead.
5. **Rendered revisions are immutable** — both Step 3 (`step2_cut.py`) and Step 4 (`step4_render.py`) refuse to touch a revision that is already delivered (`current_revision ≤ last_valid_delivery_revision`). Step 3 only re-reads the locked timeline and returns it read-only (`status: already_delivered`, identical `plan_fingerprint`, no file written, review status untouched); Step 4 refuses because re-encoding would overwrite the delivered file. Re-render in a new revision: `python scripts/step2_cut.py --task <task.yaml> --new-revision` allocates `revisions/rNNNN+1`, copies `authoring.yaml` and the TTS/audio caches, and reopens the series draft. Allocation validates series state and claims the draft inside the series lock before creating any directory, so a rejected or interrupted attempt leaves no partial revision behind and can simply be retried; a half-created directory is cleared and rebuilt on retry.
6. **Step 5 order** — confirm the acceptance ran in the contract order: fingerprint check → decode/probe final MP4 → coverage recompute → SRT validation → save file SHAs and enter `finalizing` → idempotent series update by `task_id` + `revision` → activate delivery and mark the task `completed`. No content scoring, human listening or listening-quality scoring is part of this step.

---

Detailed rules and contracts (v2 design, authoritative):
- [Overview, scope & unified rules](./references/design-v2/00-overview.md)
- [Environment config & production rules](./references/design-v2/01-environment-and-rules.md)
- [Step 1 `materials.yaml` contract](./references/design-v2/02-materials-contract.md)
- [Task & series records (`series.yaml` / `task.yaml`)](./references/design-v2/03-task-and-series-contract.md)
- [Step 2 `authoring.yaml` contract](./references/design-v2/04-authoring-contract.md)
- [Step 3 `timeline.yaml` contract](./references/design-v2/05-timeline-contract.md)
- [Formulas & validation](./references/design-v2/06-formulas-and-validation.md)
- [Repairs, cache, acceptance & continuity commit](./references/design-v2/07-revision-cache-and-finalization.md)
- [Migration notes from the v1 implementation](./references/design-v2/08-migration-notes.md)
- Creative writing rules still in force (ending beats, tone base): [manju-mode.md](./references/manju-mode.md)
- Narration writing prompt (user-locked, Step 2 text only): [narration-prompt.md](./references/narration-prompt.md)
