# AutoCut Recap — JSON Contracts

## 1. Input: `delivery_manifest.json` (from `autocut-story`, `schema: autocut_delivery_v1`)

Required fields consumed by `scripts/step1_init.py`:
- `series.title`: Committed Step 2 series title (used to name `<work_root>/<新标题>-解说-<uid8>/`, `<新标题>-解说.mp4`, and `<新标题>-解说.mlt`).
- `series.cover_image`: Optional adopted 9:16 cover image (copied into recap delivery dir if present).
- `outputs[].output_id`: Output ID (`"001"`, `"002"`, ...).
- `outputs[].video.path`: Rendered story cut MP4 path.
- `outputs[].files.timeline_map_json`: Dialogue timing map (`total_target_sec`, `cues[].{target_start_sec, target_end_sec, text}`).

## 2. Task Lock: `autocut_task.json` (`schema: autocut_recap_task_v1`)

Written by `step1_init.py` inside `<work_root>/<新标题>-解说-<uid8>/`:
```json
{
  "schema": "autocut_recap_task_v1",
  "title": "红英的卤味摊",
  "sources": [{"path": "...", "size": 123456, "mtime_ns": 1700000000}],
  "timeline_maps": {"<video_abs_path>": "<timeline_map_abs_path>"},
  "target_minutes": 12.0,
  "voice": "V027_男32_阴柔男配高闷快_配角_中性",
  "voice_binding": {
    "provider": "Fun-CosyVoice3",
    "voice_id": "V027_男32_阴柔男配高闷快_配角_中性",
    "preset": "short_video_stable",
    "mode": "zero_shot",
    "reference_audio": "...",
    "reference_sha256": "55927a8d...",
    "reference_text": "..."
  },
  "ffmpeg": "ffmpeg",
  "ffprobe": "ffprobe"
}
```

## 3. Agent Takeover 1 Outputs

- `recap_story_plan.json`:
  ```json
  {"pov": "第三人称客观解说", "spine": "主线概括（300字以内）", "chapters": ["第一段...", "第二段..."]}
  ```
- `visual_audio_board.json`:
  ```json
  {"clips": [{"source_id": "S01", "start": 10.2, "end": 52.1, "reason": "先立冲突"}], "protected_dialogue": [...]}
  ```
- `clip_plan.json`:
  ```json
  {
    "target_duration": 720.0,
    "clips": [
      {"source_id": "S01", "start": 10.2, "end": 52.1, "reason": "先立冲突"}
    ],
    "required_evidence": {
      "nodes": [
        {
          "id": "audio-1-1",
          "source_id": "S01",
          "track": "audio",
          "source": "<source_path>",
          "start": 20.1,
          "end": 24.7,
          "content": "当场拒绝"
        }
      ],
      "before": []
    }
  }
  ```

## 4. Agent Takeover 2 Output: `narration.json`

JSON array of narration segments in **edited timeline seconds**:
```json
[
  {
    "start": 0.5,
    "end": 18.8,
    "narration": "红英刚把卤味摊支起来，前夫一家就找上门要分账……",
    "overlaps_speech": false,
    "pause_after_ms": 200
  }
]
```

## 5. Final Output: `recap_delivery_manifest.json` (`schema: autocut_recap_delivery_v1`)

Written by `step3_render.py` into `<delivery_dir>/recap_delivery_manifest.json`:
- `title`, `task_dir`, `delivery_dir`, `cover_image`
- `voice`: Locked `Fun-CosyVoice3` voice binding (`voice_id`, `preset`, `reference_sha256`)
- `video`: `{path, sha256, size_bytes, duration_sec, canvas}`
- `files`: Paths to `task_json`, `clip_plan_validated_json`, `narration_json`, `timeline_json`, `final_qc_json`, `audible_source_evidence_json`, `shotcut_mlt`
- `final_qc`: Upstream QC verification summary
