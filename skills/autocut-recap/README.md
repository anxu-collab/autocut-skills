# autocut-recap

Standalone short-drama narration recap skill (second skill in the AutoCut pipeline, downstream of `autocut-story`). Runs a five-step local pipeline and delivers a burned-subtitle MP4 plus a matching SRT — no editing-project exports.

## Key Capabilities

- **Zero External LLM API Keys**: the Host Agent owns the creative phase (story understanding, narration writing, `authoring.yaml` with narrative units, slots/alternatives, must-keep original audio and the continuity plan).
- **Program-Primary Steps 1/3/4/5**: material analysis, voiceover synthesis with real duration measurement, arrangement solving with preview, formal render and technical acceptance are all deterministic local code; the Agent does one centralized review loop inside Step 3.
- **Bundled Curated High-Quality Voices**: Ships with 5 AutoCut-verified Chinese narration voices (locked default `USER_初见玫瑰_参考人声_20261203`, plus `V027` male and `V047`/`V050`/`V051` female alternatives) on local `Fun-CosyVoice3` CUDA, plus auto-discovery of all 51 standard local voices. Whole video locks a single `calm_explain` base tone (`instruct2`, speed 1.13).
- **Hard Coverage & Duration Gates**: measured narration speaking time must be strictly `> 0.70` of the final video (real narration only, no filler); target duration defaults to 180 s with ±10% tolerance, overridable per task.
- **Title-Aligned Task Directories**: reads `series.title` from `autocut-story`'s `delivery_manifest.json` and names the task directory (`<新标题>-解说-<uid8>`) after the new title; each revision renders into its own `revisions/rNNNN/` directory with the previous valid delivery preserved.
- **Protected Original-Audio Windows**: must-keep original dialogue is placed only `before_narration` / `after_narration` with handoff fade guards, so narration never tramples protected lines.
- **Process & VRAM Isolation**: every heavy stage runs inside an isolated Win32 Job Object / POSIX process group with immediate VRAM release.
- **漫剧模式**: `step1_init.py --genre manju` 默认目标时长 180 秒（±10%，任务可通过 `target_duration_sec` 覆盖）；需要源时间码人物剧情索引、真正压缩的短镜头剪辑、解说创作和本地配音。人工听音复核独立于技术验收。见 [manju-mode.md](./references/manju-mode.md)。

## Quick Start

```bash
# 0. Environment gate
python scripts/doctor.py --work-root "F:\WorkBuddyData\autocut\work"

# Step 1: series material analysis -> materials.yaml
python scripts/step1_init.py --manifest "<delivery_manifest.json>" --work-root "<work_root>"

# Step 2: (Host Agent authoring -> authoring.yaml: units, slots/alternatives,
#         keep_original_audio placement, planned_continuity)

# Step 3: voiceover, arrangement solving & preview -> lock timeline.yaml
python scripts/step2_cut.py --task "<task_dir>/task.yaml"

# Step 4: formal render -> revisions/rNNNN/delivery (burned-subtitle MP4 + SRT)
python scripts/step4_render.py --task "<task_dir>/task.yaml"

# Step 5: technical acceptance & idempotent series continuity commit -> task completed
python scripts/step5_finalize.py --task "<task_dir>/task.yaml"
```

Per-step artifacts and acceptance criteria follow the v2 design in [references/design-v2/](./references/design-v2/00-overview.md).

## Packaging

```bash
python scripts/package_skill.py --output dist/autocut-recap-skill.zip
```
