# Creative Prompts, Rules & Visual Matrix (Agent Takeover Guide)

All 3 generative points in the pipeline are executed directly by the host Agent rather than calling remote APIs.

---

## 1. Step 2A — Series Title Generation Rules

When proposing titles for `step2_title_cover.py commit-title`:

- **Role**: Short-drama distribution editor creating 3 distinct, natural, concise Chinese titles for a vertical mobile cover.
- **Inputs**:
  - `source_name`: Original drama name (directory name stripped of trailing hex hash).
  - `evidence` (optional): Plot notes provided by the user (or skimmed from candidate subtitles if available).
- **Hard Constraints**:
  1. **Fact Fidelity**: Use ONLY facts explicitly stated in `source_name` and `evidence`. Never fabricate names, surnames, honorifics (especially `老/小/阿 + 姓氏` — enforced programmatically by `check_hallucinated_surname`), identities, kinship, wealth, crimes, twists, or endings.
  2. **Conservative when evidence is empty**: Stay grounded in the known character/place/event from `source_name`; do not force fake plot twists.
  3. **Natural & Readable**: Prefer character situation, concrete action, or relationship angles. Conversational and clear at mobile thumbnail scale.
  4. **No Clichés**: Avoid clickbait fillers such as `竟是`, `没想到`, `谁知`, `开局`, `身份曝光`. No episode numbers, no parenthetical explanations, no mechanical padding.
  5. **Format**: Single line, 1–40 characters, no filename-forbidden characters (`\/:*?"<>|\r\n`), all 3 candidates mutually distinct and different from `source_name`.
- **Genre Selection (`cover_style`)**: Choose one of:
  - `neutral` — 沿用参考图题材 (default when uncertain)
  - `modern` — 现代都市
  - `historical` — 古风传奇
  - `suspense` — 悬疑推理
  - `romance` — 甜宠治愈
  - `action` — 热血冒险

---

## 2. Step 2B — Cover Image Generation & `layout_v2` Deviation Rules

Cover generation is **strictly provided by the host Agent's image generation tool/model**.

### 4 × 6 Visual Direction Matrix

- **Medium (`--medium`)**:
  - `cel` (default): 漫画赛璐璐 — 2D comic ink outlines, flat fills, hard two-tone cel shadows.
  - `painterly`: 厚涂国漫 — thick brush strokes, dramatic rim light, rich color blocking.
  - `watercolor`: 水彩绘本 — soft washes, visible paper grain, airy negative space.
  - `guofeng`: 国潮工笔 — fine-line gongbi outlines, mineral pigments, gold accents.
- **Genre (`--style`)**: `neutral`, `modern`, `historical`, `suspense`, `romance`, `action` (or `auto` to inherit title suggestion).

### Local `layout_v2` Visual Deviation Formula

`commit-cover` resizes the Agent-generated image to `1080×1920` and computes:

```text
deviation = 0.45 * composition_corr_dist(8x8 gray)
          + 0.35 * edge_profile_corr_dist(32x32->8x8 gradient)
          + 0.20 * palette_hist_L1_dist(64x64 RGB 16-bin)
```

- **Pass threshold**: `deviation >= 0.50` (configurable via `--min-deviation`).
- Changing color alone will NOT pass 0.50; layout, crop, character pose, silhouette, and backdrop must genuinely differ from the reference frame while keeping recognizable faces and exact Chinese title characters.
- If `commit-cover` returns exit code `2` (`rejected_low_deviation`), regenerate using `stronger_prompt` from the JSON response and re-submit with `--attempt 2 --used-stronger-prompt`.

---

## 3. Step 3A — Opening Episode Selection Rules

When reading `local_planning/opening_brief.md` for `step3_plan.py commit-opening`:

- **Role**: Short-drama editor selecting ONE episode from `candidates` (default `[3, 4, 5, 6]`) to serve as the complete opening episode (`00:00` to end) of output `001`.
- **Selection Criteria**:
  1. Strong immediate hook in the opening lines/scenes.
  2. Clear conflict and stakes.
  3. Self-contained enough that a cold viewer understands what is happening without prior episodes and wants to keep watching.
- **Output**:
  - `--episode <N>`: Must be an integer inside `candidates`.
  - `--reason "<一句话理由>"`: Concise single-sentence justification grounded in the candidate's dialogue.
