# `autocut-story` Standalone Agent Skill

A self-contained, externally portable 5-step Agent Skill for short-drama story editing, cover creation, audio separation, ASR, speaker diarization, peak-safe MP4 rendering, 8-track Shotcut `.mlt` export, and structured delivery manifest generation.

- **Zero remote LLM / Image API dependencies**:
  - Title creation is handled directly by the host Agent.
  - Cover image generation **must be provided by the host Agent's image generation tool/model**, verified locally via the deterministic `layout_v2` visual deviation metric (`>= 0.50`).
  - Opening episode selection is handled directly by the host Agent from local Whisper ASR transcripts.
- **GPU On-Demand & Immediate Release**:
  - Zero resident GPU daemon or background model process.
  - Every local GPU inference stage (`vocal_remover`, `faster-whisper-medium`, `campplus_cn_common`) executes inside a dedicated isolated child process (`scripts/lib/runtime.py::run_isolated` with Windows `JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE` / POSIX process group kill). Upon stage exit or error, models are explicitly freed and the worker process terminates immediately so the OS reclaims 100% of VRAM.
  - `h264_nvenc` video encoding runs in short-lived `ffmpeg` processes that release NVENC sessions immediately on completion.
- **Zero dependency on the original AutoCut repository**: Copy this single `autocut-story/` directory into any workspace's `.agents/skills/` or `~/.gemini/config/skills/` and run immediately.

---

## Quick External Deployment

1. **Copy or unzip** `autocut-story/` into your target skills root:
   - Project-scoped: `<target_project>/.agents/skills/autocut-story/`
   - Machine-global: `~/.gemini/config/skills/autocut-story/`
2. **Install Python dependencies** (plus `torch` matching your CUDA/CPU setup and `ffmpeg`/`ffprobe` in `PATH`):
   ```bash
   pip install -r requirements.txt
   ```
3. **Provide the 3 local model assets** (either inside `autocut-story/models/` or anywhere referenced by `AUTOCUT_MODELS_DIR` / `--models-dir`):
   ```text
   <models_dir>/
   ├── vocal_remover/baseline.pth       # CascadedNet UNet weights (~56 MB)
   ├── faster-whisper-medium/           # CTranslate2 faster-whisper-medium directory
   └── campplus_cn_common/              # FunASR CAM++ speaker model directory
   ```
   Or override individually via environment variables:
   - `AUTOCUT_VOCAL_REMOVER_WEIGHTS`
   - `AUTOCUT_ASR_MODEL`
   - `AUTOCUT_DIARIZE_MODEL`
   - `AUTOCUT_FFMPEG` / `AUTOCUT_FFPROBE`
4. **Verify readiness & persist local overrides (`doctor.py`)**:
   ```bash
   # Standard pre-flight check (exit 0 when ready, exit 1 when missing items remain)
   python scripts/doctor.py --work-root "<WORK_ROOT>" [--models-dir "<MODELS_DIR>"]

   # Persist discovered local FFmpeg / model paths into configs/local.yaml (auto-excluded when packaging)
   python scripts/doctor.py \
     --ffmpeg "<FFMPEG_PATH>" --ffprobe "<FFPROBE_PATH>" \
     --models-dir "<MODELS_DIR>" --save-local

   # Or save individual model paths
   python scripts/doctor.py \
     --vocal-remover-weights "<BASELINE_PTH>" \
     --asr-model "<FASTER_WHISPER_DIR>" \
     --diarize-model "<CAMPPLUS_DIR>" --save-local

   # Optional: persist CPU + libx264 fallback defaults on non-CUDA machines
   python scripts/doctor.py --cpu-fallback --save-local
   ```
   `doctor.py` checks FFmpeg/FFprobe, 9 required + 1 optional Python packages, CUDA + `h264_nvenc` + live `nvidia-smi` VRAM/utilization thresholds, target `--work-root` disk space (`--min-disk-gb`, default `5.0`), container/cloud-sandbox detection (`execution_context.likely_sandbox`), and the 3 local models, returning structured `remediation[]` items so any host Agent can guide setup end-to-end.

   Configuration merge precedence (lowest → highest):
   `configs/default.yaml` → `configs/local.yaml` (if present, excluded from zip by `package_skill.py`) → `--config <file>` → CLI flags & environment variables.

5. **Optional — Install Companion Public Visual Showcase Skill**:
   To automatically open an interactive HTML delivery showcase window after Step 5 across any Agent/orchestrator (Claude Code, Codex, Cursor, OpenClaw, LobeHub), install either recommended public skill:
   ```bash
   # Primary (MIT, cross-agent)
   npx skills add https://github.com/nicobailon/visual-explainer --skill visual-explainer

   # Alternative
   npx skills add https://github.com/qingyuna/answer-me-with-html --skill answer-me-with-html
   ```
   If neither is installed, `autocut-story` falls back gracefully to host-native preview tools or a standalone local HTML report.

---

## Exporting as a Distributable Zip

Run from anywhere (`configs/local.yaml` and `configs/local.yml` are automatically skipped so machine-specific paths never leak into distribution zips):

```bash
python scripts/package_skill.py --output ./dist/autocut-story-skill.zip
# Optional: bundle local models/ weights inside the zip as well:
python scripts/package_skill.py --output ./dist/autocut-story-skill-with-models.zip --include-models
```
