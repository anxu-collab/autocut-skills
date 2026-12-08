# 01 环境配置与制作规则

`local.yaml` 保存本机确定的环境和配音配置。路径和参考信息由程序读取既有配置并核验，不重新选择音色。

## 1. `local.yaml`

```yaml
schema_version: 1

runtime:
  controller_python: "C:/Python314/python.exe"
  tts_python: "F:/AI/Fun-CosyVoice3/env/python.exe"
  cosyvoice_root: "F:/AI/Fun-CosyVoice3"
  ffmpeg: "<本机已确定的绝对路径>"
  ffprobe: "<本机已确定的绝对路径>"

  timeouts_sec:
    analysis: 1800
    tts: 900
    render: 1800

voice:
  id: "<沿用已确定的voice_id>"
  reference_audio: "<已确定的参考音频绝对路径>"
  reference_sha256: "<程序计算>"
  reference_text: "<参考音频对应的已核对文本>"

  preset: calm_explain
  mode: instruct2
  speed: 1.13
  sentence_gap_ms: 100
  seed: 2026

validation:
  status: pending
  checked_at: null
  validated_fingerprint: null

  components:
    controller_python: pending
    tts_python: pending
    ffmpeg: pending
    ffprobe: pending
    cosyvoice_interface: pending
    required_local_assets: pending
    voice_reference: pending
    emotion_presets: pending

  error: null
```

配音语气定稿：`preset: calm_explain` + `mode: instruct2` + `speed: 1.13`，即用户试听认可的明亮、机灵、整体偏快的讲故事语气，与 `manju-mode.md` 的「全片锁单一主底色、默认 1.13」规则同源，不使用 `zero_shot` 基线表述。

上述时限、±10% 时长偏差和输出帧率是本设计为对齐执行口径给出的默认值，不代表此前已实测认可。

## 2. `rules.yaml`

```yaml
schema_version: 1

duration:
  tolerance_ratio: 0.10

narration:
  coverage_threshold: 0.70
  coverage_operator: gt

  # 对正式旁白音频使用固定版本的语音活动检测。
  # 检测器版本及参数进入测量缓存指纹。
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

  # 仅在存在独立背景分轨时生效。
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
```

目标时长口径（已按裁定修正）：

- `rules.yaml` 的 `duration` 段**不再保留 `default_target_duration_sec`**，只保留 `tolerance_ratio`。
- 任务创建后，唯一生效的目标时长是 `task.settings.target_duration_sec`；「默认 180 秒」只是任务创建时写入该字段的初始值，不是规则字段。
- 时长检查（Step 3 编排检查与 Step 5 验收）一律读取任务快照中的 `settings.target_duration_sec` 与 `rules_snapshot.duration.tolerance_ratio`。

## 3. 环境规则

1. 新任务解析配置后保存完整快照。
2. 续跑直接使用快照，终端环境变量不得偷偷覆盖。
3. 指纹未变化且验证有效时复用；环境变化只重新验证相关部分。
4. 「路径不存在」「依赖错误」「检查超时」「能力缺失」分别记录。
5. 健康检查不加载模型；制作模型运行完成后退出或真正卸载。
6. 不静默切换解释器、模型、参考声音、推理设备或增加 CPU 回退。

## 4. 情绪预设与增益语义

配音情绪必须能映射到已验证的本地预设。未知标签在配音前报告，不能临时换外部服务或静默改成另一种声音。

无分轨时，`original_dialogue_gain` 控制保留窗口内的整条混合原声，窗口外按 `source_other_gain` 处理；`source_background_gain` 不生效。
