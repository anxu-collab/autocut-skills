# 08 与现有实现的衔接说明（仅供审阅，本轮不实施）

本文档列出 v2 设计通过审阅后需要做的代码与文档迁移范围。**本轮不实施**任何代码改动。

## 1. 产物对照表（v1 → v2）

| v1 产物 | v2 去留 | 说明 |
|---|---|---|
| `autocut_task.json` | 改造 | 变为 `task.yaml`（任务快照、阶段状态、continuity_base、修订记录） |
| `source_dialogue_index.json` / `agent_brief_clips.json` | 改造 | 并入 `materials.yaml`（dialogues、shots、visual_evidence、speech_boundaries） |
| `story_index.json` / `recap_story_plan.json` | 并入 | 人物/剧情索引并入 `materials.yaml` 与 `series.yaml`；叙事计划并入 `authoring.yaml` |
| `story_script.json` | 并入 | 变为 `authoring.yaml.units[]`（旁白单元 + 原声单元 + slots） |
| `story_voice_measurement.json` | 并入 | 测量结果并入 Step 3 过程记录与 `timeline.yaml.narration_segments[].speech_measurement` |
| `visual_audio_board.json` / `clip_plan.json` | 并入 | 变为 `authoring.yaml.units[].shot_plan.slots[]`（候选择一结构） |
| `narration.json` | 并入 | 旁白文本在 `authoring.yaml`，落位在 `timeline.yaml.narration_segments[]` |
| `clip_plan_validated.json` / `preflight_lock.json` | 替换 | 由 `timeline.yaml`（status: locked）＋ `inputs` 四指纹承担 |
| `editorial_diagnostics.json` / `editorial_decision.json` | 改造 | Step 3 集中复核机制保留，记录并入 `timeline.yaml.preview.content_review` |
| `shotcut_mlt`（8 轨）/ `jianying` 导出 | **删除** | v2 交付仅 MP4+SRT，不含任何工程导出 |
| `recap_delivery_manifest.json` | 改造 | 变为 `task.yaml` 的 `production / qc / delivery / finalization` 段 |
| `timeline_map.json`（上游映射） | 复用 | 作为 Step 1 生成 `upstream_mappings` 的数据来源 |

## 2. 脚本职责迁移

| 现有脚本 | v2 职责 |
|---|---|
| `doctor.py` | 适配新 `local.yaml`（validation.components 逐项校验、快照指纹、部分重验证、复用逻辑） |
| `step1_init.py` | → Step 1：产出 `materials.yaml`；`upstream_mappings` 由既有 `timeline_map.json` 生成；硬字幕区域实体化（region_id） |
| `step_story_voice.py` | 测量逻辑并入 Step 3（先生成配音→实测→求解→预览）；TTS 缓存键沿用 |
| `step2_cut.py` | → Step 3：编排求解 + 低清预览 + 占比/时长/保护区间检查；不渲染正式片 |
| `step3_render.py` | 拆为 Step 4（正式渲染，同方案仅换分辨率与编码）+ Step 5（验收、占比复算、幂等接续提交） |
| Shotcut/Jianying 相关导出代码 | 移除（交付仅 MP4+SRT） |

## 3. 文档重写顺序建议

v2 审阅通过后，按以下顺序重写现有文档：

1. `SKILL.md`：责任划分（Step 2 创作 + Step 3 集中复核）、五步流程图、占比硬门槛表述、时长口径、交付定义。
2. `references/json-contracts.md`：指向 `design-v2/` 各契约文档（或直接替换）。
3. `references/workflow-diagram.md`：按五步流程重画。
4. `references/prompts-and-rules.md`：Agent 创作规则改为 authoring 契约口径（slots、证据 ID、placement 枚举、语速估算、接续计划）。
5. `references/manju-mode.md`：创作规则（语气底色、结尾三拍、改稿方法）保留，更新产物名与阶段归属。

## 4. 待实现时确认的开放点

- `speech_activity_intervals` 检测器的具体实现与 `detector_fingerprint` 的计算方式。
- 上游 `timeline_map.json` 无可靠映射段的 `verification: unknown` 判定标准。
- `final_cues` 语音对齐的本地回退方法（引擎时间戳不可用时的既定算法）。
