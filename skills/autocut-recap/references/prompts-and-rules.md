# AutoCut Recap — Host Agent Creative Rules

The host Agent directly owns both creative stages (zero external LLM API keys).

## §1 Agent Takeover 1: UC-Hook Title, Non-Linear Story Remix & Must-Keep Original Dialogue

Read `agent_brief_clips.json` before writing the story and clip plan. For `manju`, its dialogue lives in `source_dialogue_index.json`: read that locally extracted index once, then inspect only relevant source frames; never rerun ASR to rewrite a plan.

For `genre: manju`, apply [manju-mode.md](./manju-mode.md). First write `story_index.json`, `recap_story_plan.json` and untimed `story_script.json`; select shots only after `step_story_voice.py` measures the narration. The fixed cold-open shape below is generic guidance, never a manju requirement.

1. **UC-Shock Viral Title First (`hook_title`)**:
   - **Never summarize chronologically like a boring log.** First mine the sharpest source-grounded contradiction or reversal in the dialogue cues (`source_dialogue_index.json` for manju), then craft a hook grounded in real dialogue facts.
   - Example: `苦熬一年只分三万六，一万七还是自己垫的！年夜饭上嫂子当众掀桌，亮出底牌全家瞬间傻眼`
2. **Evidence-Only Discipline**:
   - Base all plot beats on local source cues and checked frames. If a character's name is uncertain due to ASR typos, use their role ("小叔", "婆婆", "弟媳", "老父亲").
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

For ordinary mode, read `agent_brief_narration.json` after the rough cut. For `manju`, read `story_voice_measurement.json` first, then jointly write `narration.json`, protected original dialogue and `clip_plan.json`; Step 2's normalized brief is a check on that arrangement, not the source of the story.

1. **Zero Overlap with Protected Original Audio (Hard Gate)**:
   - Every narration segment `[start, end]` MUST stay completely outside every `[span.start, span.end]` in `all_protected_audio` (enforced at `0.001s` tolerance).
   - Leave a clean handoff gap (`>= 0.15s`) before and after each must-keep original dialogue window so the listener hears the transition naturally.
2. **Speech-Rate Budgeting**:
   - Target character count for a narration window of `W` seconds:
     `chars <= floor((W - 0.3) * voice_characters_per_second * 0.92)`
   - Never cram text into tight windows; upstream locks `narration_cumulative_tempo_max = 1.0` (no speedup distortion).
3. **Style & Continuity**:
   - Concrete, vivid Chinese storytelling grounded in the visual/dialogue facts. Let a selected original line speak for itself; narrator text adds context, consequences or a short source-grounded tease, never translates or paraphrases that line.
   - Avoid repeating the opening phrase of the previous segment; maintain narrative momentum across `groups[]`.
   - Set `overlaps_speech: false` when speaking over muted/non-protected source regions, and `pause_after_ms` (typically `160`–`300`) for natural phrasing.
   - For `manju`, write and revise the hook and each beat for the selected POV, **lock a single baseline narrator `emotion` across the whole video** (recommended: `calm_explain` throughout, never switching mood every sentence or bouncing between `neutral` (`zero_shot`) and multiple `instruct2` presets; at most 1–2 restrained shifts only on major turning points), and keep character emotion in the visual/audio board with its source evidence. Size narration tightly to the chosen mode's real speaking speed with short `100–250ms` inter-segment pauses so lines flow briskly and continuously without multi-second dead gaps. Never place acting directions inside the spoken `narration` string.
   - End multi-episode recaps with a real unresolved plot question, a brief next-episode teaser only when the next footage/dialogue is available and timecoded, and one natural follow invitation. When next-episode evidence is unavailable, ask what happens next without claiming a preview. Preserve original dialogue handoffs and fit all three beats to the measured voice duration.
