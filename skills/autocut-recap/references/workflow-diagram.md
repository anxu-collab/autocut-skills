# AutoCut Recap — Workflow (v2)

## End-to-End Pipeline

```mermaid
flowchart LR
    S["autocut-story\ndelivery_manifest.json\nstory_NNN.mp4\n+ timeline_map.json"]
    S --> R1["Step 1 (program)\nmaterials.yaml\nseries.yaml / task.yaml\n(upstream_mappings from timeline_map.json)"]
    R1 --> A2["Step 2 (Agent)\nauthoring.yaml\nunits + slots + keep_original_audio\n+ planned_continuity"]
    A2 --> R3["Step 3 (program + Agent)\nvoice measurement → arrangement → preview\n→ Agent review → locked timeline.yaml"]
    R3 --> R4["Step 4 (program)\nrender formal MP4 + SRT"]
    R4 --> R5["Step 5 (program)\nacceptance + idempotent continuity commit\nupdate series.yaml"]

    style A2 fill:#eef,stroke:#88a
    style R3 fill:#efe,stroke:#8a8
```

Step responsibilities:

- **Step 1 (program):** validate inputs, build the material index (`materials.yaml`), including `upstream_mappings` generated from the story pipeline's `timeline_map.json`; create `series.yaml` and the task record `task.yaml` with config/rules/runtime snapshots.
- **Step 2 (Agent):** author `authoring.yaml` — narration units with locked text, `slots` shot plans referencing evidence IDs, `keep_original_audio` placements, and `planned_continuity`.
- **Step 3 (program with Agent review):** generate narration audio and measure real durations → solve the arrangement (placement, rates, gains) → render a low-resolution preview → Agent content review → lock `timeline.yaml` (`status: locked`). Preview and formal output share the same plan and `final_cues`.
- **Step 4 (program):** render the formal delivery: MP4 + SRT from the locked plan, same composition, only higher resolution and encode quality.
- **Step 5 (program):** acceptance checks (including the single coverage recompute formula), then an idempotent `task_id + revision` continuity commit that updates `series.yaml` and marks the task completed. See [design-v2/07](./design-v2/07-revision-cache-and-finalization.md).

Revision, caching and invalidation rules between steps are defined in [design-v2/07 §1](./design-v2/07-revision-cache-and-finalization.md). Legacy v1 script names and their mapping to these five steps are recorded for reference only in [design-v2/08](./design-v2/08-migration-notes.md); v2 behavior is defined by the design documents, not by those scripts.

## Triple Original-Audio Handoff Guard (v2)

Protected original audio is a first-class constraint of the locked plan, not an after-the-fact mix filter. The authoritative conversion and validation rules are in [design-v2/06-formulas-and-validation.md](./design-v2/06-formulas-and-validation.md); the points below summarize them.

1. **Original-audio windows must be carried by video segments.**
   - A protected original-audio window must be carried by its corresponding video segment(s). If a protected dialogue crosses a shot or segment boundary, it is split into multiple window records, and each carried piece is validated for sync and continuity separately (validation class ① in [06 §2.3](./design-v2/06-formulas-and-validation.md)).
   - Protected original audio defaults to `playback_rate = 1` in this version; do not time-stretch a guard window.
2. **Placement inequalities on the full timeline.**
   - `placement` has only two values: `before_narration` and `after_narration` (see [design-v2/04 §1](./design-v2/04-authoring-contract.md)).
   - `before_narration`: `original_end + handoff_gap <= narration_start`
   - `after_narration`: `narration_end + handoff_gap <= original_start`
   - `handoff_gap` is `task.rules_snapshot.arrangement.source_handoff_gap_sec` (default `0.10`s). All inequalities and conflicts with any narration are resolved on the complete output timeline (cross-unit, cross-shot), never per-segment in isolation ([06 §5](./design-v2/06-formulas-and-validation.md)).
3. **Mixing: with and without separated stems.**
   - With separated stems available (`source_audio_mode: prefer_existing_stems`), original vocals are admitted only inside protected windows at their configured gains; the separate source background is handled by its own gain rules.
   - Without stems, the entire mixed source track is muted during narration windows and restored outside them.
   - In both modes, narration windows and original-audio windows are mutually exclusive on the output timeline, and fades are placed outside the protected dialogue interval so a guard window is never clipped (see the fade example in [design-v2/05 §3](./design-v2/05-timeline-contract.md)).
