# autocut-recap

Standalone short-drama narration recap skill (second skill in the AutoCut pipeline, downstream of `autocut-story`).

## Key Capabilities

- **Zero External LLM API Keys**: Host Agent directly owns the 2 creative pauses (story/clip planning & narration writing).
- **Bundled Curated High-Quality Voices**: Ships with 5 AutoCut-verified Chinese narration voices (locked default `USER_初见玫瑰_参考人声_20261203`, plus `V027` male and `V047`/`V050`/`V051` female alternatives) on local `Fun-CosyVoice3` CUDA, plus auto-discovery of all 51 standard local voices.
- **Title-Aligned Directories & Deliverables**: Reads `series.title` from `autocut-story`'s `delivery_manifest.json` and names both task directories (`<新标题>-解说-<uid8>`) and deliverables (`<新标题>-解说.mp4`, `<新标题>-解说.mlt`) after the new title.
- **Triple Original-Audio Handoff Guard**: Enforces `protected_audio`, FFmpeg `original_gain` gating, and `validate_original_handoffs` (`0.001s` tolerance) so narration never tramples must-keep original dialogue.
- **8-Track Chinese Shotcut MLT Export**: Exports editable Shotcut projects with 8 named Chinese tracks.
- **Process & VRAM Isolation**: Every heavy stage runs inside an isolated Win32 Job Object / POSIX process group with immediate VRAM release.
- **漫剧模式**: `step1_init.py --genre manju` requires a source-timed character/plot index, genuinely condensed short-shot editing, grounded narration and local voiceover, including short per-segment Fun-CosyVoice3 emotion presets. Human editorial review and JianYing draft are optional. See [manju-mode.md](./references/manju-mode.md).

## Quick Start

```bash
# 1. Pre-flight check
python scripts/doctor.py --work-root "F:\WorkBuddyData\autocut\work"

# 2. List curated & local voices
python scripts/list_voices.py

# 3. Step 1: Init task & calibrate voice (defaults to USER_初见玫瑰_参考人声_20261203)
python scripts/step1_init.py --manifest "<delivery_manifest.json>" --work-root "<work_root>"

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
