# 06 统一换算公式与校验规则

本文件是 Step 3 编排求解、预览与 Step 5 验收共用的口径基准。所有时间换算、区间校验、占比复算、字幕生成和画面处理顺序以本文为准，禁止在各阶段另立口径。

时间单位为秒；区间统一为半开区间 `[start, end)`；`playback_rate` 表示「源时间推进速度 ÷ 输出时间推进速度」，`1.15` 表示画面加快。

边界对齐与坐标分离：视频边界最终对齐输出帧网格，音频边界对齐采样点；原始素材时间、上游成片时间、最终输出时间分别保存，不能混写（完整约定见 [03 §3](./03-task-and-series-contract.md)）。

## 1. 占比复算的唯一公式

设旁白实际使用的 WAV 区间为 `[a₀, a₁)`，输出起点为 `o₀`，旁白播放速率为 `r`：

```text
output_time = o₀ + (audio_time - a₀) / r
```

Step 5 复算顺序：

1. 核对旁白 WAV 指纹与正式渲染记录一致。
2. 将 WAV speech 区间裁到实际使用的 `[a₀, a₁)` 内。
3. 按上述公式映射到输出时间。
4. 排除未实际播放或被静音的部分，对所有旁白区间取并集。
5. 用最终 MP4 的实际总时长计算比例：

```text
coverage = duration(union(mapped_narration_speech_ranges)) / actual_mp4_duration
```

口径约束：

- **Step 5 不对混合后的 MP4 音轨做 VAD**。混合音轨含原声窗口和 BGM，检测不可靠。MP4 只提供实际总时长，并用于流完整性、落位长度和截断检查。
- `output_speech_ranges_sec` 是可复算的**派生结果**，不能由 Agent 手填后直接作为验收依据。
- 计算使用未取整数据，最后再格式化显示；恰好等于阈值不通过（`coverage_operator: gt`）。
- 阈值、比较符与测量方法读取 `task.rules_snapshot.narration`（见 [05 §2](./05-timeline-contract.md)）。
- 测量缓存键 = `sha256(WAV 内容字节) + detector_fingerprint`；换检测参数只重测区间，已有配音继续复用（不重合成）。

示例验算（16 秒任务）：WAV speech `[0.1, 6.1)` 与 `[6.4, 13.4)`，`a₀=0`，`o₀=2.3`，`r=1.0` → 输出 `[2.4, 8.4)` 与 `[8.7, 15.7)`，并集时长 13.0，`coverage = 13.0 / 16.0 = 0.8125 > 0.70`，通过。

## 2. 统一视频映射与三类校验

### 2.1 视频片段映射

每个视频片段满足：

```text
output_time = output_start + (source_time - source_start) / playback_rate
output_duration = source_duration / playback_rate
```

### 2.2 上游到原集的已验证分段映射

```text
canonical_time = canonical_start
               + (upstream_time - upstream_start)
                 × canonical_duration / upstream_duration
```

映射按分段保存，每段不跨越来源切换或变速变化点（见 [02](./02-materials-contract.md)）。

### 2.3 三类校验（分开查，不混查）

| 类别 | 校验规则 |
|---|---|
| ① 原声窗口 | 必须由对应画面片段承载；跨片段时拆成多段记录，逐段验证同步和连续性。本版必保原声默认保持 `rate = 1`。 |
| ② 旁白 speech 区间 | 包含于该旁白实际使用与落位范围；**可以跨多个镜头**。 |
| ③ 字幕 cue | 属于对应旁白或原声的合法输出范围；**可以跨视频切点**，不要求对应单个源镜头。 |

不能用一个「所有区间都必须对应某个 `video_segment`」的规则混查三类区间。

## 3. 字幕生成与同源输出

字幕规则固定为：

```text
锁定文案
→ 按标点及显示布局切分字幕块
→ 与实际旁白音频对齐
→ 映射到最终输出坐标
→ 统一时间精度处理
→ final_cues
   ├── 字幕烧录
   └── SRT 导出
```

- 优先使用引擎可靠时间戳；缺少时使用已确定的本地对齐方法。**不能把文本均分音频时长当成精确对齐**。
- `final_cues` 允许包含正常句内停顿；**不要求**完全落在 VAD 判定的发声区间内。
- 每条 cue 必须落在对应旁白的有效落位范围内，并与文本语音对齐（裁定 9）。
- **不要求**所有 cue 吸附到视频帧边界；字幕完成语音对齐和最终时间精度处理后形成唯一的 `final_cues`，烧录与 SRT 都消费它，不各自重新取整（裁定 4）。
- 预览和正式输出都使用这份终稿及其指纹（Step 5 的「SRT 与烧录字幕同版本」检查以此为准）。
- 原声对白 cue 属于原声窗口的合法输出范围，可跨视频切点（三类校验第③类）。

### 对齐回退与失败语义

- 优先使用与正式 WAV 对应的引擎时间戳；缺失时，对已锁定文案与同一条 WAV 做本地强制对齐，再按标点和显示长度合并成字幕条。
- 对齐失败只标记对应 `unit_id`（`alignment_failed`），保留该单元配音缓存，**禁止用字数均摊伪造时间**。
- 降级方案：该单元用 SAD 实测语音区间整体作为单条 cue（来源为实测而非均摊），记录 degraded 原因。

## 4. 画面处理顺序

统一处理顺序（每段视频一致）：

```text
按源时间取片
→ 方向与显示几何归一
→ 按引用区域处理原片硬字幕（region_ref，local_blur）
→ 裁剪（composition.crop_rect_px，source_display_pixels，[左, 上, 宽, 高]）
→ 缩放到目标画布
→ 时间重映射（playback_rate）
→ 叠加输出字幕（final_cues）
```

字段口径：

```yaml
composition:
  coordinate_space: source_display_pixels
  # 相对方向归一后的源画面；格式为左、上、宽、高
  crop_rect_px: [0, 0, 1080, 1920]
  fit: scale

hard_subtitle_mask:
  enabled: true
  region_ref: REGION_SRC001_01
  method: local_blur
```

`region_ref` 必须能查到区域所属源、坐标定义和指纹；需要修改区域时更新素材索引并使相关预览失效，不在渲染阶段另行抄写。

预览按比例缩放使用同一顺序与同一 `final_cues`，只降低输出分辨率与编码质量。

## 5. 原声位置不等式

`placement` 枚举只有 `before_narration` / `after_narration`（见 [04 §1](./04-authoring-contract.md)），位置关系为：

```text
before_narration:
    original_end + handoff_gap <= narration_start

after_narration:
    narration_end + handoff_gap <= original_start
```

其中 `handoff_gap` 取 `task.rules_snapshot.arrangement.source_handoff_gap_sec`（默认 0.10 秒）。

这些关系以及原声与其他旁白的冲突，均在**完整时间轴**上检查（跨单元、跨镜头统一求冲突解，不逐段孤立检查）。

原声窗口的淡变发生在完整对白区间外（如保护窗口 `[0.4, 2.2)` 配 `fade_in [0.3, 0.4)`、`fade_out [2.2, 2.3)`），不削掉保护区间。
