# AutoCut Recap — Host Agent Creative Rules

The host Agent directly owns both creative stages (zero external LLM API keys).

## §1 Agent Takeover 1: UC-Hook Title, Non-Linear Story Remix & Must-Keep Original Dialogue

Read `agent_brief_clips.json` carefully before writing `recap_story_plan.json`, `visual_audio_board.json`, and `clip_plan.json`.

1. **UC-Shock Viral Title First (`hook_title`)**:
   - **Never summarize chronologically like a boring log.** First mine the single sharpest contradiction, betrayal, reversal, or emotional slap in `sources[].cues` and craft a punchy **UC-shock style Chinese hook title** (strong contrast, concrete numbers/stakes, cliffhanger curiosity — grounded 100% in real dialogue facts, zero fabricated plot).
   - Example: `苦熬一年只分三万六，一万七还是自己垫的！年夜饭上嫂子当众掀桌，亮出底牌全家瞬间傻眼`
2. **Evidence-Only Discipline**:
   - Base all plot beats strictly on `sources[].cues`. If a character's name is uncertain due to ASR typos, use their role ("小叔", "婆婆", "弟媳", "老父亲").
3. **Title-Driven Hook-First Remix (`recap_story_plan.json` & `clip_plan.json`)**:
   - **Open with the explosive climax (0–8s cold-open flash-forward)**: Put the sharpest confrontation / reversal line right at the start of `clip_plan.json` to hook viewers in 3 seconds!
   - **Tight non-linear remix structure**:
     `[0–8s 倒叙爆点开场] -> [冲突溯源/羞辱升级] -> [压死骆驼最后一根稻草+反派露馅] -> [亮底牌绝地反杀] -> [温情/高燃收尾]`
   - Cut ruthlessly: drop slow filler/transitions; aim for tight, high-density segments (typically 60–120s per short arc) where every clip directly serves the `hook_title`.
   - Select non-overlapping `[start, end]` intervals per source (`source_id` must match `agent_brief_clips.json`), avoiding choppy micro-cuts (`<=0.20s`).
4. **Must-Keep Original Dialogue (`required_evidence.nodes[]`)**:
   - Inside the selected clips, pick **2–3 high-impact original dialogue moments** (the opening explosion, the trump-card reveal, the emotional punchline).
   - Every node MUST set `"track": "audio"`, valid `"source_id"`, `"source"` (exact `source_path`), and `[start, end]` covering complete dialogue lines.
   - `required_evidence.nodes` MUST NOT be empty.

## §2 Agent Takeover 2: Narration Writing (`narration.json`)

Read `agent_brief_narration.json` (especially `voice_characters_per_second`, `groups[]`, and `all_protected_audio`).

1. **Zero Overlap with Protected Original Audio (Hard Gate)**:
   - Every narration segment `[start, end]` MUST stay completely outside every `[span.start, span.end]` in `all_protected_audio` (enforced at `0.001s` tolerance).
   - Leave a clean handoff gap (`>= 0.15s`) before and after each must-keep original dialogue window so the listener hears the transition naturally.
2. **Speech-Rate Budgeting**:
   - Target character count for a narration window of `W` seconds:
     `chars <= floor((W - 0.3) * voice_characters_per_second * 0.92)`
   - Never cram text into tight windows; upstream locks `narration_cumulative_tempo_max = 1.0` (no speedup distortion).
3. **Style & Continuity**:
   - Concrete, vivid Chinese storytelling grounded in the visual/dialogue facts.
   - Avoid repeating the opening phrase of the previous segment; maintain narrative momentum across `groups[]`.
   - Set `overlaps_speech: false` when speaking over muted/non-protected source regions, and `pause_after_ms` (typically `160`–`300`) for natural phrasing.
