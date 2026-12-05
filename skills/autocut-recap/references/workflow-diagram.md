# AutoCut Recap — Workflow & Audio-Handoff Architecture

## End-to-End Integration with `autocut-story`

```mermaid
flowchart LR
    S["autocut-story\n(Step 1–5)"] --> M["<新标题>-<code8>/\ndelivery_manifest.json\nstory_NNN.mp4 + timeline_map.json"]
    M --> R1["autocut-recap\nStep 1: Init & Calibrate\n(<新标题>-解说-<uid8>/)"]
    R1 --> A1["Agent Takeover 1\nclip_plan.json\n(clips + required_evidence.nodes)"]
    A1 --> R2["Step 2: Cut & Shot Review\nclip_plan_validated.json"]
    R2 --> A2["Agent Takeover 2\nnarration.json"]
    A2 --> R3["Step 3: TTS + Assemble + Shotcut\n<新标题>-解说.mp4\n<新标题>-解说.mlt (8 tracks)"]
```

## Triple Original-Audio Handoff Guard

`manju` first writes an untimed `story_script.json` from the cached local dialogue index. `step_story_voice.py` synthesizes its narrator units and measures their actual durations before any clip plan exists. The Agent then jointly positions narration, chosen original dialogue and visuals. Step 2's existing `cut.py --normalize-only` checks that arrangement without encoding `edited_source.mp4`; Step 3 makes the single planned cut and reuses cached TTS audio. With separated stems, final mixing admits original speech only inside protected dialogue windows.

1. **Contract Gate (`validate_clip_plan` & `protected_audio`)**:
   - Guarantees `required_evidence.nodes` contains valid `track: "audio"` windows and preserves them through `clip_plan_validated.json`.
2. **Pre-TTS & Post-Placement Guard (`validate_original_handoffs`)**:
   - Rejects any narration segment overlapping a protected original dialogue window (`tolerance = 0.001s`), checked both before synthesis (`step3_render.py`) and after actual TTS duration placement (`stage_adapter.py::check_actual_handoffs`).
3. **Audio Mix Gate (`original_gain` + `bind_audible_source_evidence`)**:
   - Generates FFmpeg expression `if(gt(gte(t,s1)*lt(t,e1)+...,0),1,0)` so source audio is muted (`0`) during narration and admitted cleanly (`1`) only during protected original dialogue windows, mirrored identically in `shotcut_background.wav` for the 8-track Shotcut project.
