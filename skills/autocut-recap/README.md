# autocut-recap

Standalone short-drama narration recap skill (second skill in the AutoCut pipeline, downstream of `autocut-story`).

## Key Capabilities

- **Zero External LLM API Keys**: Host Agent directly owns the 2 creative pauses (story/clip planning & narration writing).
- **Bundled Curated High-Quality Voices**: Ships with 4 AutoCut-verified Chinese narration voices (`V027` default male, `V047`/`V050`/`V051` female narration; ~4.88 MB) locked to `short_video_stable` (`zero_shot`) on local `Fun-CosyVoice3` CUDA, plus auto-discovery of all 51 standard local voices.
- **Title-Aligned Directories & Deliverables**: Reads `series.title` from `autocut-story`'s `delivery_manifest.json` and names both task directories (`<新标题>-解说-<uid8>`) and deliverables (`<新标题>-解说.mp4`, `<新标题>-解说.mlt`) after the new title.
- **Triple Original-Audio Handoff Guard**: Enforces `protected_audio`, FFmpeg `original_gain` gating, and `validate_original_handoffs` (`0.001s` tolerance) so narration never tramples must-keep original dialogue.
- **8-Track Chinese Shotcut MLT Export**: Exports editable Shotcut projects with 8 named Chinese tracks.
- **Process & VRAM Isolation**: Every heavy stage runs inside an isolated Win32 Job Object / POSIX process group with immediate VRAM release.

## Quick Start

```bash
# 1. Pre-flight check
python scripts/doctor.py --work-root "F:\WorkBuddyData\autocut\work"

# 2. List curated & local voices
python scripts/list_voices.py

# 3. Step 1: Init task & calibrate voice
python scripts/step1_init.py --manifest "<delivery_manifest.json>" --work-root "<work_root>" --voice V027

# 4. (Host Agent Takeover 1: write recap_story_plan.json, visual_audio_board.json, clip_plan.json)

# 5. Step 2: Cut & shot review
python scripts/step2_cut.py --task "<task_dir>/autocut_task.json"

# 6. (Host Agent Takeover 2: write narration.json)

# 7. Step 3: Voiceover, assemble & 8-track Shotcut MLT
python scripts/step3_render.py --task "<task_dir>/autocut_task.json"
```

## Packaging

```bash
python scripts/package_skill.py --output dist/autocut-recap-skill.zip
```
