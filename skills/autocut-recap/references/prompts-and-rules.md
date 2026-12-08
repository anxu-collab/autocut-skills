# AutoCut Recap — Host Agent Creative Rules (v2)

The host Agent owns exactly two creative stages in the v2 pipeline. All creative decisions live in `authoring.yaml` (the Step 2 product; contract in `design-v2/04-authoring-contract.md`) and are reviewed against the low-resolution preview in Step 3. The program owns extraction, voice measurement, shot arrangement, rendering and technical checks. Apply [manju-mode.md](./manju-mode.md) to all recap tasks; short drama and manju share the same contract.

## §1 Step 2 — Authoring: write `authoring.yaml`

Read `materials.yaml` once before writing. It consolidates everything Step 1 extracted: dialogues with `dialogue_id`, shots with `shot_id`, `visual_evidence` with `evidence_id`, speech boundaries, and hard-subtitle regions. Inspect only relevant or doubtful frames on demand; never re-run extraction to rewrite a plan.

### Step 2A/2B — cross-episode reading and story choice

- Reuse what `series.yaml` already records, then read this task's episodes against the transcripts and keyframes (`shots[].keyframe`). Cover identity, wordless action, reversals and cross-episode links; what the material cannot settle goes into `materials.yaml.unknowns`, not into a guess.
- Write `series_understanding` while reading: `characters[]` with `source_id` + `source_range_sec` evidence, and one `episode_summaries[]` entry per episode in this task's `story_ranges`.
- Decide the main line before any line of narration: `story_outline` (`perspective`, `core_question`, `ending`, `beats[]` with `coverage: detail|compress|skip`, `keep_original_lines`). Episodes do not get equal time — merge repeated information and skip filler.

### 1. Story scope, causality, and the writing standard

- Determine the story scope per source episode (`story_ranges`, one entry per episode; never bridge multiple source files with one timecode range) and the causal chain this recap narrates.
- The narration text follows the user-locked [narration-prompt.md](./narration-prompt.md): one question worth pursuing, organized by cause and effect, never a chronological episode log, no forced jokes in serious plots.

### 2. Evidence-only discipline

- Base every plot beat on dialogue cues and checked frames recorded in `materials.yaml`. If a character's name is uncertain, use the role appellation ("小叔", "婆婆", "弟媳", "老父亲"); never invent inner thoughts or unsupported facts.

### 3. Narrative units (`units[]`)

- Split the story into natural narrative units. Each unit carries `narrative_goal`, the full `narration` text, an `emotion` tag for how the narrator reads it (tone rules in §1.8), and `beat_id` pointing at one of `story_outline.beats` (every beat must be carried by at least one unit; the program rejects orphans in both directions).
- Writing craft, the original-audio/narration division of labour and the two-pass self-edit come from [narration-prompt.md](./narration-prompt.md); never put acting directions inside `narration`.
- End multi-episode recaps with the three closing beats (unresolved question / evidence-backed teaser / follow invitation) — see manju-mode.md.

### 4. Shot plan (`shot_plan.slots[]`)

- Slots are ordered and together form the unit's picture; `alternatives` inside one slot are choose-one candidates.
- `required: true` slots cannot be dropped by the program; set it only where the plot demands that exact picture.
- Each candidate carries `shot_id`, `allowed_source_range_sec`, a `reason` tying it to the plot, plus `allow_trim` / `allow_speed_change` as the authorized editing bounds.
- Keep source usage tight and non-overlapping in intent; avoid choppy micro-cuts (`<= 0.20s`) when authorizing trims.

### 5. Required visual evidence (`required_visual_evidence`)

- Must-keep actions and reactions reference `evidence_id` values from `materials.yaml` (`visual_evidence[].evidence_id`) — use evidence IDs, not just natural-language descriptions.

### 6. Must-keep original audio (`keep_original_audio`)

- Pick **2–3 high-impact original dialogue moments** (the opening explosion, the trump-card reveal, the emotional punchline). The list must not be empty.
- Each entry references a real `dialogue_id` plus a `placement`; the program preserves complete lines and lip sync when `preserve_complete_dialogue` / `preserve_lip_sync` are set.
- `placement` has exactly two legal values: `before_narration` (the original audio plays completely before the unit's narration) and `after_narration` (it plays completely after). To interleave original audio in the middle of a narration, split the narration into two consecutive units and attach the dialogue to them with `after_narration` (first unit) and `before_narration` (second unit); no `inside` mid-insert semantics exist.

### 7. Continuity plan (`planned_continuity`)

- Record `audience_known_additions`, `resolved_hook_ids`, `new_unresolved_hooks` and `next_position` for the series hand-off.
- Every `supported_by_units` reference must point to unit IDs that actually exist in this `authoring.yaml`.
- The Agent updates the continuity plan whenever a revision changes the narrated content; the program only commits the plan belonging to the final valid version.
- `planned_continuity` is what the audience knows after this video; the series record of characters and episode events lives in `series_understanding` and is merged into `series.yaml` separately.

### 8. Narrator tone: one locked base color

- Lock a single `calm_explain` base color across the whole video (`instruct2` template, speed 1.13). Never switch mood every sentence or bounce between emotion templates; at most 1–2 restrained shifts, only on rare irreplaceable turning points. Everything else stays on the base color.

### 9. Rough speech-rate estimation (hint, not a gate)

- Step 2 has no formal voice measurement. Using the known speaking speed of the fixed TTS configuration (e.g. its characters-per-second), roughly estimate the character budget for each unit's narration and check that the slot candidates' total capacity can plausibly hold the narration plus the protected original audio; revise the text or add candidates when clearly insufficient.
- The estimate is a creative hint only: **no character-count gate, no substitute for Step 3's formal measurement, and shot lengths are not locked before measurement.** Step 3's formal order remains: generate TTS -> measure duration and speech intervals -> solve the arrangement -> preview.

### 10. Original-audio placement inequalities (the v2 zero-overlap gate)

- The v1-style "narration must never overlap protected original audio" hard gate is expressed in v2 as placement inequalities that the program checks on the **complete timeline** (`design-v2/06-formulas-and-validation.md` §5):
  - `before_narration`: `original_end + handoff_gap <= narration_start`
  - `after_narration`: `narration_end + handoff_gap <= original_start`
  - where `handoff_gap` defaults to `0.10s` (`task.rules_snapshot.arrangement.source_handoff_gap_sec`).
- In Step 2 the Agent expresses intent through `placement` and unit ordering; it does not hand-write output timecodes. Conflicts across units and shots are resolved globally by the program in Step 3.

## §2 Step 3 — Concentrated Review (after the preview)

The program generates the low-resolution full preview (real composition, hard-subtitle handling, real voices, real mixing, and the same subtitle layout as the final output). The Agent then reviews plot and audio-visual semantics in one concentrated pass; the review result is recorded in `timeline.yaml.preview.content_review`.

Review checklist — write one concrete sentence per item into `content_review.checks`; a bare `passed` is rejected:

1. **`cross_episode_causality`**: after cuts and merges, every action still has a cause, and relationship changes read clearly across episodes.
2. **`information_progress`**: no repeated beats, no action-by-action reporting; every unit adds something the audience did not have.
3. **`visual_match`**: the shot on screen carries what is being said, especially cross-scene summaries, reactions and protected original lines. Each `reason` names the line or fact the picture proves.
4. **`outline_payment`**: the opening question moves, `story_outline.beats` are all paid off (or explicitly skipped), key original lines stay intact, and the ending lands on real plot.

Also record `issues[]` for anything the review accepted but the user should know (uncovered hard subtitles, merged units, corrected facts from a previous revision).

Invalidate-and-repair rules:

- If plot, shots, composition, subtitles or mixing change substantively after the preview passes, the review result is invalidated; only re-review the affected parts, not the whole plan.
- Repairs are targeted: revise the affected units only; never rewrite the whole script for a localized issue.
- At most **2 semantic revisions per unit**, counted cumulatively at task level; creating a new revision directory does not reset the counter. When the program's bounded search still fails afterwards, the task is recorded as failed and the last valid delivery is kept.
- Final rendering only changes output resolution and encoding; no creative adjustments happen after Step 3.
