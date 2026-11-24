# AutoCut Video Editing Skills

Standalone, Agent-agnostic short-drama video editing & narration recap skills (**zero external LLM or image API keys** — creative steps are owned directly by the host Agent, while deterministic media/GPU steps run locally in isolated processes with immediate VRAM release).

## Included Skills

### 1. [`autocut-story`](./skills/autocut-story/SKILL.md) — 5-Step Short-Drama Editing & Rendering
- Scans full episode directories (`step1_probe.py`), Agent-driven title & 9:16 AI cover with local `layout_v2` deviation check (`step2_title_cover.py`), Agent-driven opening episode selection & whole-episode DP grouping (`step3_plan.py`), whole-series vocal separation / Whisper ASR / CAM++ speaker diarization / subtitle-boundary cut shifting (`step4_analyze.py`), and peak-safe MP4 rendering + 8-track Shotcut `.mlt` export + title-aligned delivery directory (`step5_render.py`).

### 2. [`autocut-recap`](./skills/autocut-recap/SKILL.md) — 3-Step UC-Hook Narration Recap & Remix
- Consumes `autocut-story`'s `delivery_manifest.json` (or `story_NNN.mp4` + `timeline_map.json`).
- **UC-Hook Viral Title & Non-Linear Remix**: Opens with a 0–8s explosive cold-open flash-forward, then remixes the story around the hook title (zero flat chronological logs).
- **Bundled Curated High-Quality Chinese Voices**: Ships with 4 AutoCut-verified narration voices (`V027` default male + `V047`/`V050`/`V051` female narration) locked to `short_video_stable` (`zero_shot`) on local `Fun-CosyVoice3` CUDA, plus auto-discovery of local `Fun-CosyVoice3` catalogs.
- **Stem-Aware BGM & Smooth Vocal Ducking**: Preserves original BGM intact, supports `--bgm <music>` looping underneath, and softly ducks original vocals during narration (`0.14`) while smoothly raising them back to `1.0` whenever narration pauses (`0.20s` fade) — plus `--remix-only` for instant audio tweaks and 8-track Chinese Shotcut `.mlt` export.

## Install

Install both skills at once:
```bash
npx skills add https://github.com/anxu-collab/autocut-skills
```

Or install individually:
```bash
npx skills add https://github.com/anxu-collab/autocut-skills --skill autocut-story
npx skills add https://github.com/anxu-collab/autocut-skills --skill autocut-recap
```

## Quick Pre-Flight Check

```bash
python skills/autocut-story/scripts/doctor.py
python skills/autocut-recap/scripts/doctor.py
```
