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
  "genre": "short_drama",
  "title": "红英的卤味摊",
  "sources": [{"path": "...", "size": 123456, "mtime_ns": 1700000000}],
  "timeline_maps": {"<video_abs_path>": "<timeline_map_abs_path>"},
  "target_minutes": 12.0,
  "voice": "USER_初见玫瑰_参考人声_20261203",
  "voice_binding": {
    "provider": "Fun-CosyVoice3",
    "voice_id": "USER_初见玫瑰_参考人声_20261203",
    "preset": "short_video_stable",
    "mode": "zero_shot",
    "reference_audio": "...",
    "reference_sha256": "eab49823...",
    "reference_text": "..."
  },
  "ffmpeg": "ffmpeg",
  "ffprobe": "ffprobe"
}
```

## 3. Agent Takeover 1 Outputs

For `manju`, Step 1 writes `source_dialogue_index.json` from the cached per-source `asr_result.json` files. `agent_brief_clips.json` carries its path and per-source counts/quiet windows instead of repeating all dialogue cues. The Agent reads the index once and authors the story and clip plan without another extraction.

With `--genre manju`, `recap_story_plan.json` also requires `hook` and at least four `narrative_beats[]` with unique `id`, `role`, `summary`, and `index_beat_ids[]`. Roles must include a hook, a turn, and a payoff or cliffhanger. Every `visual_audio_board.json.clips[]`, `clip_plan.json.clips[]`, and `narration.json[]` maps to a `narrative_beat_id`; source-character emotion remains separate from narrator performance. Required `story_index.json` has `schema: autocut_recap_story_index_v1`, nonempty `characters[].{name,aliases,evidence[]}` and nonempty `beats[].{id,source_id,start,end,summary,kind}`; each evidence span uses a real source and SOURCE timeline seconds. Every scoped source needs a plot beat. The edit gate rejects continuous original excerpts over 18 seconds (including adjacent split clips) and an average clip length over 12 seconds. Actual TTS speech must cover at least 60% of the final timeline.

- `story_index.json`:
  ```json
  {"schema": "autocut_recap_story_index_v1", "characters": [{"name": "主角", "aliases": [], "evidence": [{"source_id": "S01", "start": 10.2, "end": 12.5}]}], "beats": [{"id": "b1", "source_id": "S01", "start": 10.2, "end": 17.2, "summary": "主角发现被隐瞒的线索", "kind": "turn"}]}
  ```

- `recap_story_plan.json`:
  ```json
  {"pov": "第三人称客观解说", "hook": "有证据的悬念", "spine": "本片唯一冲突线", "chapters": ["起因", "转折"], "narrative_beats": [{"id": "n1", "role": "hook", "summary": "新故事的开场", "index_beat_ids": ["b1"]}]}
  ```
- `visual_audio_board.json`:
  ```json
  {"clips": [{"source_id": "S01", "start": 10.2, "end": 17.2, "reason": "先立冲突", "narrative_beat_id": "n1", "character_emotion": "疑惑", "emotion_evidence": "停顿并追问"}], "protected_dialogue": [...]}
  ```
- `clip_plan.json`:
  ```json
  {
    "target_duration": 195.0,
    "clips": [
      {"source_id": "S01", "start": 10.2, "end": 17.2, "reason": "先立冲突", "narrative_beat_id": "n1"}
    ],
    "required_evidence": {
      "nodes": [
        {
          "id": "audio-1-1",
          "source_id": "S01",
          "track": "audio",
          "source": "<source_path>",
          "start": 12.1,
          "end": 14.7,
          "content": "当场拒绝"
        }
      ],
      "before": []
    }
  }
  ```

## 4. Agent Takeover 2 Output: `narration.json`

For `manju`, Step 2 first writes `clip_plan_validated.json` and `agent_brief_narration.json` using the vendored `cut.py --normalize-only` path. No `edited_source.mp4` exists yet. `preflight_lock.json` binds the raw and normalized plans; Step 3 refuses a silently changed plan, then cuts and renders once. Narration windows avoid protected original dialogue. The narrator adds information or a brief grounded tease rather than restating an audible source line.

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

With `--genre manju`, every segment also has `emotion` (`neutral` or one of `agent_brief_narration.json.local_emotion_presets`), and at least one segment uses an expressive local preset. An expressive segment may occupy at most 18 seconds. `emotion` is metadata, never text inside `narration`.

## 5. Final Output: `recap_delivery_manifest.json` (`schema: autocut_recap_delivery_v1`)

Written by `step3_render.py` into `<delivery_dir>/recap_delivery_manifest.json`:
- `title`, `task_dir`, `delivery_dir`, `cover_image`
- `voice`: Locked `Fun-CosyVoice3` voice binding (`voice_id`, `preset`, `reference_sha256`)
- `video`: `{path, sha256, size_bytes, duration_sec, canvas}`
- `files`: Paths to `task_json`, `clip_plan_validated_json`, `narration_json`, `timeline_json`, `final_qc_json`, `audible_source_evidence_json`, `shotcut_mlt`
- Additional paths when present: `narration_wav`, `subtitle_srt`, `subtitle_ass`, optional `editorial_review_json` and `jianying_draft`. For `manju`, `story_index_json` is required. The latter two are opt-in and never required for automatic recap MP4 delivery.
- `final_qc`: Upstream QC verification summary
