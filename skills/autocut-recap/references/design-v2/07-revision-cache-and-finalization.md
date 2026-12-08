# 07 返修、验收与接续提交

## 1. 返修、缓存与失效规则

| 变化 | 复用内容 | 重新执行内容 |
|---|---|---|
| 修改单元文案 | 其他单元配音、素材分析 | 该单元配音、测量、受影响编排和字幕 |
| 修改单元情绪或配音参数 | 素材分析、其他未变化配音 | 对应配音与后续时长依赖 |
| 替换候选镜头 | 文案和有效配音 | 选镜、时间映射、保护检查、预览 |
| 调整构图或硬字幕区域 | 配音、剧情方案 | 对应画面处理、预览、正式渲染 |
| 修改 BGM 或混音 | 分析、配音、镜头方案 | 音频包络、预览及正式输出 |
| 修改输入素材内容 | 其他未变化素材分析 | 该素材分析及其下游引用 |
| 仅修改日志或运行状态 | 全部有效制作产物 | 不触发制作重跑 |

TTS 缓存键包含：实际文案、参考音频及参考文本身份、引擎与模型身份、实际情绪指令、预设、速度、句间停顿、种子等影响生成的输入。

每次 Agent 返修都在任务级累计次数，不能通过新建修订版本把同一单元的次数清零。程序只能在明确授权的镜头与参数范围内求解；候选耗尽、超时或两次 Agent 返修后仍失败，任务记录为 `failed`，保留上一有效交付。

已交付的修订不可原地改写：Step 3 发现 `current_revision ≤ last_valid_delivery_revision` 时只读返回已锁定时间轴（`status: already_delivered`，指纹不变、不写文件、不改复核状态），Step 4 遇到同一条件直接拒绝，避免覆盖已交付文件。需要重做时先执行 `step2_cut.py --new-revision`，由程序分配 `revisions/rNNNN+1`、复制 `authoring.yaml` 与 TTS/音频缓存，并重新打开系列草稿；旧修订目录与已交付文件原样保留。新建修订在系列锁内先校验状态并占用草稿，全部通过后才创建目录，因此被拒绝或中断的尝试不会留下半成品目录，可直接重试；残留的半成品目录会在重试时清空重建。

## 2. 最终验收、交付与接续提交

Step 4 生成文件后，任务只标记为 `rendered`，不能立即标记完成。

Step 5 按以下顺序执行：

1. 核对正式文件使用的时间轴、音频、字幕和配置指纹。
2. 解码并探测最终 MP4，检查实际媒体规格和时长；视频流、音频流与容器时长三者相差不得超过 `qc.max_stream_gap_sec`（默认 0.10 s），只确认「两条流都存在」不算通过。同时实测黑帧、闪帧、异常静音、响度与 BGM 合约（`timeline.bgm` 文件存在且 SHA 一致、增益包络连续覆盖全片、各段增益 > 0）并记入 `qc.measurements`。
3. 按占比复算唯一公式重新计算占比（见 [06 §1](./06-formulas-and-validation.md)）：依据已校验身份的旁白 WAV、其实测 speech 区间及正式渲染采用的裁剪、落位和速率换算；**不对混合后的 MP4 音轨做 VAD**；检查没有音频截断或零增益失效，MP4 提供实际总时长。
4. 校验 SRT：可解析、时间合法，与烧录使用的 `final_cues` 同一版本（同一指纹）。
5. 保存最终文件 SHA，进入 `finalizing`。
6. 按 `task_id＋revision` 幂等更新系列接续：同 `commit_key` 且 `mp4_sha256` 相同才算幂等成功；同键但产物哈希不同则拒绝提交（说明该修订被重渲过），必须改走新修订，系列记录、任务记录与磁盘文件三处 SHA 必须一致。
7. 更新有效交付版本，再将任务标记为 `completed`。

不增加内容评分、人工试听或听感评分。

## 3. 任务最终记录

```yaml
status: completed
current_step: step5
current_revision: 1
last_valid_delivery_revision: 1

production:
  revision: 1
  plan_fingerprint: "<PLAN_FP>"
  graph_fingerprint: "<GRAPH_FP>"
  mp4: revisions/r0001/delivery/recap_001.mp4
  srt: revisions/r0001/delivery/recap_001.srt
  status: rendered

qc:
  status: passed
  checked_at: "<实际验收时间>"

  checks:
    files_complete: passed
    full_decode: passed
    audio_video_streams: passed
    output_spec: passed
    target_duration: passed
    narration_coverage: passed
    audio_placement: passed
    freeze_recorded: passed
    bgm_contract: passed
    subtitle_contract: passed
    black_frames: passed
    flash_frames: passed
    abnormal_silence: passed
    loudness: passed

  actual_video_duration_sec: 16.0
  narration_speaking_duration_sec: 13.0
  narration_coverage: 0.8125

  measurements:
    stream_alignment:
      video_duration_sec: 16.0
      audio_duration_sec: 16.0
      container_duration_sec: 16.0
      video_frames: 480
      audio_frames: 750
      max_gap_sec: 0.0
      threshold: {max_gap_sec: 0.10}
      passed: true
    freeze:
      video_content_end_sec: 15.6
      duration_sec: 16.0
      missing_sec: 0.4
      freeze_total_sec: 0.4
      segments:
        - segment_id: FZ001
          source_id: SRC001
          source_frame_sec: 55.966667
          output_range_sec: [15.6, 16.0]
          duration_sec: 0.4
          reason: narration_tail
      threshold: {tolerance_sec: 0.033334}
      passed: true
    black_frames: {count: 0, max_duration_sec: 0.0, total_duration_sec: 0.0, passed: true}
    bgm:
      configured: true
      path: "<BGM 路径>"
      sha256: "<实测 SHA-256>"
      recorded_sha256: "<timeline 记录 SHA-256>"
      gain: 0.22
      envelope_segments: 5
      covered_sec: 16.0
      duration_sec: 16.0
      min_gain: 0.05
      max_gain: 0.22
      passed: true
    flash_frames: {count: 0, passed: true}
    abnormal_silence: {count: 0, max_duration_sec: 0.0, total_duration_sec: 0.0, passed: true}
    loudness: {integrated_lufs: -18.5, true_peak_dbtp: -0.6, passed: true}

finalization:
  commit_key: "RECAP001:r0001"
  files_verified: true
  series_updated: true

delivery:
  revision: 1
  plan_fingerprint: "<PLAN_FP>"

  mp4: revisions/r0001/delivery/recap_001.mp4
  mp4_sha256: "<FINAL_MP4_SHA>"

  srt: revisions/r0001/delivery/recap_001.srt
  srt_sha256: "<FINAL_SRT_SHA>"

  duration_sec: 16.0
  narration_coverage: 0.8125
  status: completed

resume:
  step: null
  phase: null
  unit_id: null

last_error: null
```

同时，全部阶段状态更新为 `completed`，当前修订状态更新为 `delivered`。

## 4. 接续提交：校验、合并与版本

### 4.1 提交前校验（全部通过才允许提交）

- 所有 `supported_by_units` 都存在，并属于当前有效创作版本。
- `series.draft.task_id == series.active_task_id == 当前 task_id`。
- 草稿 `revision` 与本次提交 `revision` 一致。
- 接续基线（`task.continuity_base`）未被其他有效任务改变。

### 4.2 合并规则

```text
audience_known =
    按 item_id 合并(base.audience_known, 本期有效新增信息)

unresolved_hooks =
    base.unresolved_hooks 移除本期已兑现项
    再按 hook_id 合并本期新增悬念

next_position =
    本期最终确认的 planned_continuity.next_position
```

### 4.3 版本与内容重建分开处理

- 同一 `commit_key` 重试：不重复更新，不递增版本。
- 新的有效提交：`continuity.version = 当前 continuity.version + 1`（不是 `base.version + 1`）。

### 4.4 系列接续更新结果

```yaml
active_task_id: null

continuity:
  version: 1
  commit_id: "RECAP001:r0001"
  last_delivered_task: RECAP001

  delivered_tasks:
    - task_id: RECAP001
      active_revision: 1
      commit_id: "RECAP001:r0001"

      narrated_story_ranges:
        - episode_id: EP001
          source_id: SRC001
          source_range_sec: [40.0, 56.0]
          summary: "林峰发现自己重生回三年前"

      used_source_ranges:
        - source_id: SRC001
          source_range_sec: [40.0, 48.0]
        - source_id: SRC001
          source_range_sec: [48.0, 56.0]

      timeline_ref: tasks/RECAP001/revisions/r0001/timeline.yaml
      mp4_ref: tasks/RECAP001/revisions/r0001/delivery/recap_001.mp4
      mp4_sha256: "<FINAL_MP4_SHA>"

  audience_known:
    - item_id: KNOW001
      text: "林峰重生回三年前"
      task_id: RECAP001
      revision: 1

  unresolved_hooks:
    - hook_id: HOOK001
      text: "林峰将如何改变自己的命运"
      task_id: RECAP001
      revision: 1

  protected_spoilers: []

  next_position:
    episode_id: EP001
    source_id: SRC001
    source_time_sec: 56.0

draft: null
```

`used_source_ranges` / `narrated_story_ranges` 的坐标记录规则（实际输入优先、不伪装原集时间）见 [02 §3](./02-materials-contract.md)。

### 4.5 提交规则

- 相同 `commit_key` 重复执行时不重复追加记录。
- 接续已写入但任务尚未标记完成时，续跑只补齐剩余状态。
- 只清除属于当前任务和修订的草稿。
- 最新一期重新交付时，从该任务保存的 `continuity_base` 重建接续，替换该期有效版本，保留旧文件。
- 如果该期之后已有其他有效交付，历史修订不得自动激活或改写当前接续；保存 `continuity_conflict`，原有效系列状态保持不变。
