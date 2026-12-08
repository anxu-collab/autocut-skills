# AutoCut Recap — Artifact Contracts (v2)

This file is a v2 overview of the pipeline's input and output contracts. It deliberately does not repeat full schemas: the authoritative contract documents live in [`design-v2/`](./design-v2/08-migration-notes.md) and are the single source of truth. Where this overview and the authoritative documents differ, the latter win.

## 1. Artifact Overview

The v2 pipeline produces five YAML artifacts plus one delivery pair:

| Artifact | Produced by | Authoritative schema |
|---|---|---|
| `materials.yaml` | Step 1 (program) | [02-materials-contract.md](./design-v2/02-materials-contract.md) |
| `series.yaml` | Step 1, updated by Step 5 | [03-task-and-series-contract.md](./design-v2/03-task-and-series-contract.md) |
| `task.yaml` | Step 1, updated by the program throughout | [03-task-and-series-contract.md](./design-v2/03-task-and-series-contract.md) |
| `authoring.yaml` | Step 2 (Agent) | [04-authoring-contract.md](./design-v2/04-authoring-contract.md) |
| `timeline.yaml` | Step 3 (program, Agent-reviewed) | [05-timeline-contract.md](./design-v2/05-timeline-contract.md) |
| Delivery | Step 4 (render) + Step 5 (acceptance) | [07-revision-cache-and-finalization.md](./design-v2/07-revision-cache-and-finalization.md) |

### `materials.yaml` — material index

Key content: `sources` (episodes and upstream story cuts, with `sha256`, duration, audio mode), entity-based `hard_subtitle_regions` (referenced downstream by `region_ref`, never hand-copied at render time), `upstream_mappings` (segmented upstream-to-canonical time mappings with `verification`), `dialogues`, `shots`, `visual_evidence`, and `speech_boundaries` (source-audio coordinates used only for original-audio completeness and safe-boundary candidates, not for splitting narration subtitles). All coordinates are recorded against the actually used input (`used_source_ranges` / `narrated_story_ranges` carry a `canonical_ref` only when a verified mapping exists; unknown mappings are kept unknown, never fabricated). Times are seconds with half-open `[start, end)` ranges.

Full schema and rules: [02-materials-contract.md](./design-v2/02-materials-contract.md).

### `series.yaml` — series record

Key content: `episodes`, `characters` (with `narration_name` and evidence refs), `main_plot`, `episode_summaries`, and `continuity` — the delivered-state record (`audience_known`, `unresolved_hooks`, `protected_spoilers`, `next_position`, `delivered_tasks`) that Step 5 commits. It separates material facts, the current draft (`draft.task_id` must equal `active_task_id`), and what the audience already knows. `next_position` is set by the Agent from what this episode truly finishes telling, not auto-derived from the last selected shot.

Full schema and rules: [03-task-and-series-contract.md](./design-v2/03-task-and-series-contract.md).

### `task.yaml` — task record

Key content: effective `settings` (the single `target_duration_sec` and `duration_tolerance_ratio`), `runtime_snapshot` (verified executables and voice configuration with fingerprints), `rules_snapshot` (a complete copy of `rules.yaml` for this task), `continuity_base` (the baseline this episode's continuity commits against), per-step `stages` state, `revisions` list, `resume` point, and the final `production` / `qc` / `finalization` / `delivery` sections. Statuses follow the v2 state tables (task / stage / revision).

Full schema and rules: [03-task-and-series-contract.md](./design-v2/03-task-and-series-contract.md).

### `authoring.yaml` — authoring structure

Key content: `story_ranges` (one entry per source; a range never spans multiple source files), `units[]` each with a locked narration text, `emotion`, and a `shot_plan` expressed as `slots` (ordered slots compose the unit's visuals; `alternatives` within a slot are either/or; `required: true` slots cannot be dropped by the program), `required_visual_evidence` and `keep_original_audio` referencing material-index evidence IDs. `keep_original_audio.placement` has exactly two legal values: `before_narration` and `after_narration` (no mid-insertion semantics; split the narration into two units instead). `planned_continuity` carries the audience-known additions, resolved hooks, new hooks, and the proposed `next_position`, committed by the program only after final validation.

Full schema and rules: [04-authoring-contract.md](./design-v2/04-authoring-contract.md).

### `timeline.yaml` — final production plan

Key content: `inputs` (four fingerprints binding authoring, selected materials, runtime and rules), `output` spec, `video_segments` (source ranges, output ranges, `playback_rate`, `composition.crop_rect_px` in `source_display_pixels`, `hard_subtitle_mask` via `region_ref`, preserved evidence), `narration_segments` (measured WAV paths with `speech_measurement` and derived output speech ranges), `source_audio.windows` (protected original-audio windows with gains and fades outside the protected interval), `bgm`, `subtitles.cues` (the single `final_cues` set consumed by both burn-in and SRT), and a `coverage` block that records the computed result. `timeline.status` is only `draft` or `locked`; rendered/verified/delivered progress lives in `task.yaml`. Preview and formal output share this plan, differing only in resolution and encode quality.

Full schema and rules: [05-timeline-contract.md](./design-v2/05-timeline-contract.md).

### Delivery — MP4 + SRT only

The delivery is exactly a rendered MP4 and a matching SRT (same `final_cues` version/fingerprint), recorded in `task.yaml` under `production` / `delivery` with SHA-256 and actual measured values. There is no editor project export of any kind in v2. Acceptance, idempotent continuity commit and series update are specified in [07-revision-cache-and-finalization.md](./design-v2/07-revision-cache-and-finalization.md).

## 2. Inputs from `autocut-story`

The recap pipeline consumes the story pipeline's delivery:

- `delivery_manifest.json`:
  - `series.title` — committed story series title, used to name the recap series workspace and outputs.
  - `outputs[].video.path` — path of each rendered story cut MP4.
  - `outputs[].files.timeline_map_json` — the per-output dialogue timing map (`timeline_map.json`).
- Alternative `--media-dir` input: discovers `story_NNN.mp4` files directly; each must pair with its matching `timeline_map.json`. An arbitrary MP4 filename, or a lone MP4 without a matching dialogue map, is not a supported direct input. Source and map times are in source seconds.

### Role of `timeline_map.json` (v2)

In v2, `timeline_map.json` is the data source from which Step 1 generates `upstream_mappings` in `materials.yaml`. Mappings are stored per segment; each segment must not cross a source switch or a speed-change point. Segments without a reliable mapping are recorded with `verification: unknown` and the downstream `canonical_ref` stays `null` — actual-input coordinates are kept and canonical episode times are never fabricated. See [02-materials-contract.md](./design-v2/02-materials-contract.md) and the migration table in [08-migration-notes.md](./design-v2/08-migration-notes.md).

## 3. Original-Audio Protection and Narration Coverage (v2)

- **Placement enum.** `keep_original_audio.placement` accepts only `before_narration` or `after_narration`. Mid-story insertion is achieved by splitting the narration into two units (one consuming the original audio before, one after), never by an `inside`-style placement. See [04-authoring-contract.md §1](./design-v2/04-authoring-contract.md).
- **Handoff gap and position inequalities.** `handoff_gap` comes from `task.rules_snapshot.arrangement.source_handoff_gap_sec` (default `0.10`s). On the full output timeline:
  - `before_narration`: `original_end + handoff_gap <= narration_start`
  - `after_narration`: `narration_end + handoff_gap <= original_start`
  These and all cross-unit conflicts are checked on the complete timeline, not per-segment in isolation. See [06-formulas-and-validation.md §5](./design-v2/06-formulas-and-validation.md).
- **Coverage is a hard gate, strictly greater than the threshold.** The threshold (`0.70`) and operator (`gt`) come from `task.rules_snapshot.narration`; exactly `0.70` does not pass. The one and only recompute formula lives in [06-formulas-and-validation.md §1](./design-v2/06-formulas-and-validation.md): Step 5 maps the verified narration WAV's measured speech ranges into output time via the actual trim, placement and playback rate, unions them, and divides by the final MP4's actual duration. No VAD is run on the mixed MP4 audio track; `output_speech_ranges_sec` is a derived, recomputable result, never an Agent-entered acceptance value.
- **Window exclusivity.** Narration windows and protected original-audio windows are mutually exclusive on the output timeline; original-audio fades sit outside the protected dialogue interval so the guard window is never clipped. The carrying, mixing and validation rules are summarized in [workflow-diagram.md](./workflow-diagram.md) and specified in [06-formulas-and-validation.md](./design-v2/06-formulas-and-validation.md).
