# 03 任务与系列记录契约：`series.yaml` / `task.yaml`

## 1. 系列记录：`series.yaml`

系列记录区分「素材事实」「当前草稿」和「已交付后观众已知的信息」。Step 2 可以补充人物与剧情索引，但不能提前把草稿写成已交付接续。

```yaml
schema_version: 1
series_id: SERIES001
title: "重生归来"
active_task_id: RECAP001

episodes:
  - episode_id: EP001
    order: 1
    canonical_source_id: SRC001

characters:
  - character_id: CHAR001
    name: "林峰"
    aliases: ["男主", "林少"]
    narration_name: "林峰"
    role: "重生后的男主角"
    evidence_refs: [DLG001, VIS001]

main_plot: "林峰重生后改变过去的命运"

episode_summaries:
  - episode_id: EP001
    summary: "林峰发现自己回到三年前"
    evidence_refs: [DLG001, VIS002]

continuity:
  version: 0
  commit_id: null
  last_delivered_task: null
  delivered_tasks: []

  audience_known: []
  unresolved_hooks: []
  protected_spoilers: []

  next_position:
    episode_id: EP001
    source_id: SRC001
    source_time_sec: 40.0

draft:
  task_id: RECAP001
  revision: 1
  authoring_ref: tasks/RECAP001/revisions/r0001/authoring.yaml
  status: authored
```

`next_position` 表示下一期剧情接续点，由 Agent 根据「本期真正讲完的事件」确定。它不由最后选镜位置或最大源时间码自动推导。

`draft.task_id` 必须等于 `active_task_id`（提交前校验见 [07](./07-revision-cache-and-finalization.md)）。

## 2. 任务记录：`task.yaml`

任务记录保存生效配置、阶段状态、版本、异常和提交进度。下面展示初始任务结构；运行中由程序更新。

`rules_snapshot` 完整复制 `rules.yaml` 的内容；`runtime_snapshot` 保存实际解析值。这些是该任务的历史快照，续跑不重新套用当前默认值。

```yaml
schema_version: 1
series_id: SERIES001
task_id: RECAP001

status: pending
current_step: step1
current_revision: 1
last_valid_delivery_revision: null

settings:
  # 本例为16秒演示任务；普通任务默认180秒。
  # 唯一生效目标时长：本字段，不再有 rules 级默认目标时长。
  target_duration_sec: 16.0
  duration_tolerance_ratio: 0.10
  bgm_path: null

runtime_snapshot:
  config_source: "<local.yaml绝对路径>"
  rules_source: "<rules.yaml绝对路径>"
  fingerprint: "<生效环境及配音配置指纹>"

  runtime:
    controller_python: "C:/Python314/python.exe"
    tts_python: "F:/AI/Fun-CosyVoice3/env/python.exe"
    cosyvoice_root: "F:/AI/Fun-CosyVoice3"
    ffmpeg: "<已验证绝对路径>"
    ffprobe: "<已验证绝对路径>"
    timeouts_sec:
      analysis: 1800
      tts: 900
      render: 1800

  voice:
    id: "<已确定voice_id>"
    reference_audio: "<已确定绝对路径>"
    reference_sha256: "<参考声音指纹>"
    reference_text: "<已核对参考文本>"
    preset: calm_explain
    mode: instruct2
    speed: 1.13
    sentence_gap_ms: 100
    seed: 2026

  validation:
    status: passed
    checked_at: "<实际检查时间>"
    validated_fingerprint: "<与本快照对应的验证指纹>"

# 实际记录时，完整嵌入 rules.yaml 的全部字段。
# 注意：duration 段只有 tolerance_ratio，没有 default_target_duration_sec。
rules_snapshot:
  schema_version: 1
  duration:
    tolerance_ratio: 0.10
  narration:
    coverage_threshold: 0.70
    coverage_operator: gt
    speaking_measurement: speech_activity_intervals
  arrangement:
    video_speed_range: [0.90, 1.15]
    source_handoff_gap_sec: 0.10
    protect_original_audio: true
    protect_key_actions: true
    protect_lip_sync: true
  mixing:
    source_audio_mode: prefer_existing_stems
    narration_gain: 1.0
    original_dialogue_gain: 1.0
    source_other_gain: 0.0
    source_background_gain: 0.0
    bgm_narration_gain: 0.12
    bgm_original_gain: 0.05
    handoff_fade_sec: 0.10
  revision:
    max_agent_retries_per_unit: 2
    preserve_last_valid_delivery: true
  output:
    aspect_ratio: "9:16"
    width: 1080
    height: 1920
    fps: 30
    burn_subtitles: true
    export_srt: true
    include_kept_original_dialogue_subtitles: true
    hard_subtitle_policy: per_shot_local_blur
  preview:
    width: 540
    height: 960
    reuse_formal_audio: true
    reuse_composition_and_subtitles: true

# 创建本期任务时保存；修订本期时沿用同一份前序接续基线。
continuity_base:
  version: 0
  commit_id: null
  last_delivered_task: null
  audience_known: []
  unresolved_hooks: []
  protected_spoilers: []
  next_position:
    episode_id: EP001
    source_id: SRC001
    source_time_sec: 40.0

stages:
  step1:
    status: pending
    input_fingerprint: null
    output_fingerprint: null
    started_at: null
    finished_at: null
  step2:
    status: pending
    input_fingerprint: null
    output_fingerprint: null
    started_at: null
    finished_at: null
  step3:
    status: pending
    input_fingerprint: null
    output_fingerprint: null
    started_at: null
    finished_at: null
  step4:
    status: pending
    input_fingerprint: null
    output_fingerprint: null
    started_at: null
    finished_at: null
  step5:
    status: pending
    input_fingerprint: null
    output_fingerprint: null
    started_at: null
    finished_at: null

revisions:
  - revision: 1
    parent_revision: null
    directory: revisions/r0001
    reason: initial
    changed_units: []
    status: draft

agent_retry_counts: {}

resume:
  step: step1
  phase: input_validation
  unit_id: null

last_error: null
log_path: logs/execution.log

production: null
qc: null

finalization:
  commit_key: null
  files_verified: false
  series_updated: false

delivery: null
```

## 3. 文件组织与时间约定

```text
configs/
├── local.yaml
└── spec/
    └── rules.yaml

workspace/SERIES001/
├── series.yaml
├── materials.yaml
├── cache/
│   ├── analysis/
│   └── tts/
└── tasks/RECAP001/
    ├── task.yaml
    ├── logs/
    │   └── execution.log
    └── revisions/
        ├── r0001/
        │   ├── authoring.yaml
        │   ├── timeline.yaml
        │   ├── audio/
        │   ├── preview/
        │   └── delivery/
        │       ├── recap_001.mp4
        │       └── recap_001.srt
        └── r0002/
            └── ...
```

统一约定：

- 时间单位为秒，区间统一为半开区间 `[start, end)`。
- 视频边界最终对齐输出帧网格；音频边界对齐采样点。
- `playback_rate` 表示「源时间推进速度 ÷ 输出时间推进速度」；`1.15` 表示画面加快。
- 原始素材时间、上游成片时间、最终输出时间分别保存，不能混写。
- `materials.yaml`、`series.yaml` 内相对路径以系列目录为基准。
- `task.yaml` 内相对路径以任务目录为基准。
- 修订目录内的 `authoring.yaml`、`timeline.yaml` 相对路径以该修订目录为基准。
- 环境可执行文件和配音参考文件使用绝对路径。
- 输入和计划指纹只计算规范化后的有效内容；排除指纹自身、状态、时间戳和输出文件哈希，避免循环引用。

## 4. 状态口径

| 对象 | 状态 |
|---|---|
| 任务 | `pending / running / waiting_agent / failed / finalizing / completed` |
| 阶段 | `pending / running / waiting_agent / stale / failed / completed` |
| 修订 | `draft / locked / rendered / verified / delivered / failed` |

## 5. 失败示例

```yaml
status: failed
current_step: step3

resume:
  step: step3
  phase: arrangement
  unit_id: U001

last_error:
  code: insufficient_candidate_duration
  message: "保护原声和关键画面后，候选镜头不足以容纳正式旁白"
  unit_ids: [U001]
  retryable: true
  occurred_at: "<实际时间>"
```

## 6. 日志

日志记录命令、阶段、单元、缓存命中情况、异常和退出结果；不输出认证信息。
