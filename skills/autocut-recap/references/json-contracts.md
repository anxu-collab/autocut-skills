# AutoCut Recap — JSON Contracts

## 1. Input: `delivery_manifest.json` (from `autocut-story`, `schema: autocut_delivery_v1`)

Required fields consumed by `scripts/step1_init.py`:
- `series.title`: Committed Step 2 series title (used to name `<work_root>/<新标题>-解说-<uid8>/`, `<新标题>-解说.mp4`, and `<新标题>-解说.mlt`).
- `series.cover_image`: Optional adopted 9:16 cover image (copied into recap delivery dir if present).
- `outputs[].output_id`: Output ID (`"001"`, `"002"`, ...).
- `outputs[].video.path`: Rendered story cut MP4 path.
- `outputs[].files.timeline_map_json`: Dialogue timing map (`total_target_sec`, `cues[].{target_start_sec, target_end_sec, text}`).

Alternative `--media-dir` input discovers `story_NNN.mp4`; `--batch-work` locates each matching `output_NNN/timeline/timeline_map.json` (also under `main_new`). An arbitrary MP4 filename or a lone MP4 without a matching dialogue map is not a supported direct input. Source and map times are in source seconds.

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
  "tts_speed": 1.13,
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
This example is `short_drama`; manju defaults to an advisory 3.0 minutes. `tts_speed` is captured from merged configuration at task creation and, when present, overrides the engine preset speed on synthesis; resumed tasks retain their stored value. The binding's `preset` and `mode` describe the task baseline, while a manju segment's `emotion` selects its local `instruct2` preset. `reference_sha256` validates the reference file, not synthesized quality.

## 3. Agent Takeover 1 Outputs

For `manju`, Step 1 writes `source_dialogue_index.json` from the cached per-source `asr_result.json` files. `agent_brief_clips.json` carries its path and per-source counts/quiet windows instead of repeating all dialogue cues. The Agent reads the index once and authors the story and clip plan without another extraction.

`safe_quiet_windows` are source-time candidate pauses for selecting cut boundaries and dialogue handoffs, subject to checking the dialogue evidence. They do not constrain the entire clip: a clip may contain protected original dialogue. These windows are evidence and suggestions, not a guarantee of silent audio or a mandatory boundary for every cut.

With `--genre manju`, `recap_story_plan.json` also requires `hook` and at least four `narrative_beats[]` with unique `id`, `role`, `summary`, and `index_beat_ids[]`. Roles include a hook, a turn, and a payoff or cliffhanger. Required `story_index.json` has `schema: autocut_recap_story_index_v1`, nonempty `characters[].{name,aliases,evidence[]}` and nonempty `beats[].{id,source_id,start,end,summary,kind}`; each evidence span uses a real source and SOURCE timeline seconds. Each scoped source needs a plot beat. The edit gate rejects continuous original excerpts over 18 seconds (including adjacent split clips) and an average clip length over 12 seconds. Around three minutes is advice; narrator coverage is measured, not forced to a percentage.

Coverage calculation currently sums raw `tts_meta.json.segments[].audio_duration` and divides by the validated planned timeline duration. It is an internal diagnostic, not an exact measurement of final audible occupancy after tempo changes; no fixed lower or upper percentage is imposed, but actual narration must be nonempty. Retain useful dialogue and assess pacing by story type.

Before any `clip_plan.json`, author `story_script.json` in story order:
```json
{"schema":"autocut_recap_story_script_v1","pov":"第三人称","core_conflict":"真假身份","part_number":1,"units":[
  {"id":"u1","kind":"narration","narrative_beat_id":"n1","evidence_beat_ids":["b1"],"visual_intent":"先见报告","text":"他以为答案到手，结果才刚开始。","emotion":"calm_explain"},
  {"id":"u2","kind":"original_dialogue","narrative_beat_id":"n1","evidence_beat_ids":["b1"],"visual_intent":"保留追问","source_id":"S01","start":10,"end":12,"text":"孩子在哪？"}
]}
```
`step_story_voice.py` writes `story_voice_measurement.json` with each narration unit's real `audio_duration`. It uses the same per-text TTS cache as final rendering. A longer story may be divided into separate tasks with distinct `part_number` values; each part needs its own coherent arc.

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

For `manju`, `narration.json[]` additionally includes `story_unit_id`, identical text/emotion to its measured story unit, and a window long enough for measured audio. Original-dialogue `required_evidence.nodes[].id` equals its story unit ID and covers the full source line. After the joint arrangement, Step 2 writes `clip_plan_validated.json` using vendored `cut.py --normalize-only`; `preflight_lock.json` binds the story, measurement, narration and shot plan. Step 3 refuses silent changes and renders once. Narration and original-dialogue windows must not overlap. The narrator adds information or a brief grounded tease rather than restating an audible source line.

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
- `title`, `task_dir`, `delivery_dir`, `cover_image`; manju also records `part_number` and nonblocking `duration_advice`
- `voice`: Locked `Fun-CosyVoice3` voice binding (`voice_id`, `preset`, `reference_sha256`)
- `video`: `{path, sha256, size_bytes, duration_sec, canvas}`
- `files`: Paths to `task_json`, `clip_plan_validated_json`, `narration_json`, `timeline_json`, `final_qc_json`, `audible_source_evidence_json`, `shotcut_mlt`; manju also records `story_script_json` and `story_voice_measurement_json`
- Additional paths when present: `narration_wav`, `subtitle_srt`, `subtitle_ass`, optional `editorial_review_json` and `jianying_draft`. For `manju`, `story_index_json` is required. The latter two are opt-in and never required for automatic recap MP4 delivery.
- `final_qc`: Upstream QC verification summary
- `audio_mix` describes the actual mix when produced. With all separated stems, manju limits source vocals to protected dialogue and retains the separate source background. If any stem is missing, the entire mixed source track is muted during narration and restored outside it; original background also disappears in those windows. Optional external music is independent. Transitions use a short fade; listen for overlap at handoffs.
