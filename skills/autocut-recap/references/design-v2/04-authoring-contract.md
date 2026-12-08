# 04 创作结构契约：`authoring.yaml`

Step 2（Agent）的产物。镜头使用 `slots` 表达：

- 不同 slot 按顺序共同组成该单元画面。
- 同一 slot 的 `alternatives` 是择一关系。
- `required: true` 的位置不能被程序删除。
- 必保动作和对白使用素材索引中的证据 ID（`dialogues[].dialogue_id`、`visual_evidence[].evidence_id`），不仅写自然语言名称。

```yaml
schema_version: 1
series_id: SERIES001
task_id: RECAP001
revision: 1

story_ranges:
  - episode_id: EP001
    source_id: SRC001
    source_range_sec: [40.0, 56.0]
    summary: "林峰发现自己重生回三年前"

story_outline:
  perspective: 林峰
  core_question: "重来一次，他会先改哪一步"
  ending: "收在他把旧日历翻回今天"
  beats:
    - beat_id: B01
      intent: "醒来发现时间不对，先确认自己真的回来了"
      coverage: detail
    - beat_id: B02
      intent: "看清旧日历，决定先改掉当年那一步"
      coverage: detail
  keep_original_lines:
    - "我没死？"

units:
  - unit_id: U001
    narrative_goal: "交代林峰发现重生的过程"
    beat_id: B01

    narration: >
      别人睡醒第一件事是摸手机，
      林峰倒好，一睁眼直接回到了三年前。
      看着桌上的旧日历，他终于意识到，
      自己竟然真有了重来一次的机会。

    emotion: surprised

    shot_plan:
      allow_reorder: false

      slots:
        - slot_id: SLOT001
          required: true
          alternatives:
            - shot_id: SH001
              allowed_source_range_sec: [40.0, 48.0]
              reason: "展示惊醒和人物反应"
              allow_trim: true
              allow_speed_change: false

        - slot_id: SLOT002
          required: true
          alternatives:
            - shot_id: SH002
              allowed_source_range_sec: [48.0, 56.0]
              reason: "日历日期支撑重生时间信息"
              allow_trim: true
              allow_speed_change: true

    required_visual_evidence: [VIS001, VIS002]

    keep_original_audio:
      - dialogue_id: DLG001
        placement: before_narration
        preserve_complete_dialogue: true
        preserve_lip_sync: true

series_understanding:
  characters:
    - name: 林峰
      role: 男主
      relationship: "重生回三年前，已经知道接下来会发生什么"
      evidence:
        - episode_id: EP001
          source_id: SRC001
          source_range_sec: [40.0, 48.0]
  episode_summaries:
    - episode_id: EP001
      summary: "林峰一觉醒来回到三年前，看到旧日历才确认重生。"
      key_events:
        - "醒来发现时间不对"
        - "旧日历确认重生"

planned_continuity:
  audience_known_additions:
    - item_id: KNOW001
      text: "林峰重生回三年前"
      supported_by_units: [U001]

  resolved_hook_ids: []

  new_unresolved_hooks:
    - hook_id: HOOK001
      text: "林峰将如何改变自己的命运"
      supported_by_units: [U001]

  next_position:
    episode_id: EP001
    source_id: SRC001
    source_time_sec: 56.0
    supported_by_units: [U001]
    reason: "本期已完整交代发现重生这一事件"
```

跨集时，`story_ranges` 增加对应条目，不使用一组时间码跨越多个源文件。

## 0. 故事方案与跨集理解（写单元之前）

`story_outline` 是整稿与配镜之间唯一的锚点，顺序要求「先故事取舍、再整稿、后拆单元」：

- `perspective` / `core_question` / `ending` 非空：从谁的视角讲、观众要看答案的那个问题、本片停在哪。
- `beats[]`：`beat_id` 唯一，`intent` 非空，`coverage` 只能是 `detail` / `compress` / `skip`（重资料多讲、重复信息压、注水直接跳）。`skip` 也要留一条 beat，说明为什么跳过。
- **每个 beat 至少被一个 unit 以 `beat_id` 承载**，反向每个 unit 的 `beat_id` 必须存在；程序在 `step2_cut.py` 加载 authoring 时就拒绝不成立的组合。
- `keep_original_lines` 只列文字清单（要保留的原声台词），实际承载仍由 `keep_original_audio` 的 `dialogue_id` 完成。

`series_understanding` 是本期要向 `series.yaml` 提交的跨集理解：

- `characters[]`：`name` / `role` 非空，`relationship` 写本期能证实的关系，`evidence[]` 每条给 `source_id` 与 `source_range_sec`。
- `episode_summaries[]`：必须覆盖本期 `story_ranges` 的**每一个** `episode_id`，`summary` 非空，`key_events` 为字符串列表。
- 复核 `status: passed` 后，`step2_cut.py` 在 `series_lock` 内只合并 `characters` / `episode_summaries` / `main_plot`；`continuity` 归 Step 5，不被这里覆盖。合并按 `name` / `episode_id` 取并集，可重复执行。

## 1. `keep_original_audio.placement` 枚举（收窄）

`placement` 只有两个合法值：

- `before_narration`：原声在旁白之前完整播出。
- `after_narration`：原声在旁白之后完整播出。

需要中插原声时，把旁白拆成前后两个叙事单元，分别配合原声的 `before_narration` 与 `after_narration`；**不引入 `inside` 等中插语义**。

位置约束的精确不等式与完整时间轴上的冲突检查见 [06 §5](./06-formulas-and-validation.md)。

## 2. Step 2 的语速估算提示

Step 2 不做正式配音测量，但应使用已知语速做**粗略估算**，减少明显不足的候选：

- 按当前配音配置的实际语速（如按 `characters_per_second` 折算）估算每个单元旁白的字符数预算和所需画面时长。
- 用估算检查各 slot 的候选总容量是否可能容纳旁白与必保原声；明显不足时先改稿或补候选。
- 估算只作创作提示：**不增加字数门禁、不替代 Step 3 正式测量、正式测量前不锁定镜头长度**。Step 3 的正式顺序仍是：生成配音 → 实测时长 → 镜头求解 → 预览。

## 3. 接续计划的提交归属

程序不自动改写旁白、剧情事实或 `planned_continuity`。返修改变了讲述内容时，Agent 同步修改相关接续计划；程序只提交最终有效版本对应的计划。

提交前对 `supported_by_units` 等引用的校验与接续合并规则见 [07](./07-revision-cache-and-finalization.md)。
