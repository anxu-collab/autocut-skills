# 05 最终制作结构契约：`timeline.yaml`

该文件保存可直接执行的制作决定。预览和正式成片共享这些内容，正式输出只切换分辨率和编码质量。

`timeline.status` 枚举只有 `draft` / `locked` 两个值；`rendered / verified / delivered` 由 `task.yaml` 的修订记录维护，timeline 不再推进交付状态。

示例中：

- 视频总时长为 16 秒。
- 原声保留在 `0.4–2.2` 秒。
- 旁白 WAV 长 13.7 秒，放在 `2.3–16.0` 秒。
- WAV 中有效说话区间共 13 秒。
- 映射后的旁白占比为 `13 ÷ 16 = 0.8125`。

```yaml
schema_version: 1
series_id: SERIES001
task_id: RECAP001
revision: 1
status: locked

inputs:
  authoring_fingerprint: "<AUTHORING_FP>"
  selected_materials_fingerprint: "<仅本期引用素材及证据的指纹>"
  runtime_fingerprint: "<RUNTIME_FP>"
  rules_fingerprint: "<RULES_FP>"

output:
  width: 1080
  height: 1920
  fps: 30
  duration_sec: 16.0

video_segments:
  - segment_id: V001
    unit_id: U001
    slot_id: SLOT001
    shot_id: SH001

    source_id: SRC001
    source_sha256: "<SRC001_SHA>"
    source_range_sec: [40.0, 48.0]
    output_range_sec: [0.0, 8.0]
    playback_rate: 1.0

    composition:
      coordinate_space: source_display_pixels
      # 相对方向归一后的源画面；格式为左、上、宽、高
      crop_rect_px: [0, 0, 1080, 1920]
      fit: scale

    hard_subtitle_mask:
      enabled: true
      region_ref: REGION_SRC001_01
      method: local_blur

    preserved_evidence_ids: [VIS001]

  - segment_id: V002
    unit_id: U001
    slot_id: SLOT002
    shot_id: SH002

    source_id: SRC001
    source_sha256: "<SRC001_SHA>"
    source_range_sec: [48.0, 56.0]
    output_range_sec: [8.0, 16.0]
    playback_rate: 1.0

    composition:
      coordinate_space: source_display_pixels
      crop_rect_px: [0, 0, 1080, 1920]
      fit: scale

    hard_subtitle_mask:
      enabled: false

    preserved_evidence_ids: [VIS002]

# 视频内容止于旁白/原声之后的尾段：必须显式记录，渲染器只执行记录过的定格。
# 缺失时渲染器不得自行补帧（只允许 1 帧取整容差）。
freeze_segments:
  - segment_id: FZ001
    after_segment_id: V002
    source_id: SRC001
    source_frame_sec: 55.966667      # 定格取自该源时间点的那一帧
    output_range_sec: [16.0, 16.4]   # 从视频内容末尾开始，连续覆盖到输出时长
    duration_sec: 0.4
    reason: narration_tail           # narration_tail | protected_dialogue_tail | output_rounding

narration_segments:
  - unit_id: U001
    path: audio/U001.wav
    audio_sha256: "<U001_AUDIO_SHA>"
    tts_cache_key: "<TTS_CACHE_KEY>"

    audio_range_sec: [0.0, 13.7]
    output_range_sec: [2.3, 16.0]
    playback_rate: 1.0
    gain: 1.0
    emotion: surprised

    speech_measurement:
      method: speech_activity_intervals   # 来源：task.rules_snapshot.narration
      detector_fingerprint: "<固定检测器版本及参数指纹>"

      audio_speech_ranges_sec:
        - [0.1, 6.1]
        - [6.4, 13.4]

      output_speech_ranges_sec:
        - [2.4, 8.4]
        - [8.7, 15.7]

      speaking_duration_sec: 13.0

source_audio:
  default_gain: 0.0

  windows:
    - dialogue_id: DLG001
      source_id: SRC001
      audio_mode: mixed

      source_range_sec: [40.4, 42.2]
      output_range_sec: [0.4, 2.2]
      playback_rate: 1.0
      gain: 1.0

      # 淡变发生在完整对白区间外，不削掉保护区间。
      fade_in_range_sec: [0.3, 0.4]
      fade_out_range_sec: [2.2, 2.3]

# 来自 task.settings.bgm_path（无 BGM 时 path/sha256/gain 为 null、envelope 为空）。
# gain 是无人声段基准音量（settings.bgm_gain > rules.mixing.bgm_gain，默认 0.22）；
# 规划时按实际使用时长实测素材 RMS（source_rms_db），算出 normalize_gain 归一到
# target_rms_db（默认 -20 dBFS），避免 -30 dBFS 级的音乐乘 0.22 后等于静音。
# gain_envelope 按旁白/保留对白边界切段，覆盖 [0, duration] 且每段 gain > 0，
# 旁白下压到 mixing.bgm_narration_gain(0.12)、保留对白下压到 bgm_original_gain(0.05)。
# 该块参与 plan_fingerprint，音量或曲目变化即视为新计划。
bgm:
  path: "<BGM 绝对路径或 null>"
  sha256: "<BGM 文件 SHA-256 或 null>"
  source_path: "<解析前的 settings.bgm_path 或 null>"
  gain: 0.22
  source_rms_db: -30.7
  target_rms_db: -20.0
  normalize_gain: 3.41
  gain_envelope:
    - output_range_sec: [0.0, 1.2]
      gain: 0.22
      fade_in: 0.6
      fade_out: 0.10
    - output_range_sec: [1.2, 5.4]
      gain: 0.12
      fade_in: 0.10
      fade_out: 0.10

subtitles:
  style:
    font: "<已验证字体>"
    font_size_px: 48
    bottom_margin_px: 100
    color: "#FFFFFF"
    outline_color: "#000000"
    outline_width_px: 2

  cues:
    - cue_id: SUB001
      kind: original_dialogue
      dialogue_id: DLG001
      output_range_sec: [0.4, 2.2]
      text: "我没死？这是三年前？"

    - cue_id: SUB002
      kind: narration
      unit_id: U001
      output_range_sec: [2.3, 5.0]
      text: "别人睡醒第一件事是摸手机"

    - cue_id: SUB003
      kind: narration
      unit_id: U001
      output_range_sec: [5.0, 8.5]
      text: "林峰倒好，一睁眼直接回到了三年前"

    - cue_id: SUB004
      kind: narration
      unit_id: U001
      output_range_sec: [8.5, 11.0]
      text: "看着桌上的旧日历，他终于意识到"

    - cue_id: SUB005
      kind: narration
      unit_id: U001
      output_range_sec: [11.0, 16.0]
      text: "自己竟然真有了重来一次的机会"

coverage:
  # 门槛参数（threshold / operator / method）来自 task.rules_snapshot.narration，
  # 这里只是计算结果的来源记录，不是另一套可修改配置。
  video_duration_sec: 16.0
  narration_speaking_duration_sec: 13.0
  ratio: 0.8125
  operator: gt
  threshold: 0.70
  passed: true

preview:
  path: preview/review.mp4
  width: 540
  height: 960
  plan_fingerprint: "<PLAN_FP>"

  content_review:
    status: passed
    reviewed_plan_fingerprint: "<PLAN_FP>"
    issues: []
    checks:
      cross_episode_causality: "<一句依据>"
      information_progress: "<一句依据>"
      visual_match: "<一句依据>"
      outline_payment: "<一句依据>"

lock:
  plan_fingerprint: "<PLAN_FP>"
  locked_at: "<实际锁定时间>"
```

## 1. 字段口径

- `composition.coordinate_space: source_display_pixels`：裁剪矩形相对**方向归一后的源画面**像素，格式 `[左, 上, 宽, 高]`。画面处理的统一顺序见 [06 §4](./06-formulas-and-validation.md)。
- `hard_subtitle_mask.region_ref` 必须能解析到素材索引中属于**该片段实际输入源**的区域实体（`region_id`、所属源、坐标定义、指纹）。Agent 不在 timeline 手抄矩形；改区域须更新素材索引并使相关预览失效（见 [02 §1](./02-materials-contract.md)）。
- 素材构图、模糊、字幕尺寸均以正式画布定义，预览按比例缩放。

## 2. 指纹与门槛来源

- `PLAN_FP` 计算制作内容及输入身份，**不包含** `preview`、`lock`、状态和时间戳，避免指纹自引用。
- `inputs.selected_materials_fingerprint` 只算本期引用素材及证据，素材索引新增无关集分析不使 timeline 失效。
- `coverage.threshold / operator` 与 `speech_measurement.method` 读取 `task.rules_snapshot.narration`；timeline 中的对应字段只是计算结果的来源记录，不是另一套可修改配置。

## 3. 数值口径

- 占比比较使用未四舍五入的时长或采样数量，显示值可以保留小数；恰好 `0.70` 不通过。
- `output_speech_ranges_sec` 是可复算的派生结果，不由 Agent 手填后直接作为验收依据；复算公式见 [06 §1](./06-formulas-and-validation.md)。
- BGM 存在时，`gain_envelope` 保存实际落位后的增益区间和淡变；不能只记录一个默认音量。
- 原声窗口淡变示例中，`fade_in_range_sec: [0.3, 0.4]` 与 `fade_out_range_sec: [2.2, 2.3]` 均在完整对白保护区间 `[0.4, 2.2)` 之外，不削掉保护区间。
