# 02 素材索引契约：`materials.yaml`

Step 1（程序为主）的产物。同源映射按分段保存；每段不能跨越来源切换或变速变化点；映射斜率由两侧时间区间计算。

仅有上游成片而缺少可靠原始映射时，以实际可用输入的时间轴建立索引，将原始映射标为未知，不虚构原集时间。

```yaml
schema_version: 1
series_id: SERIES001
time_unit: seconds
range_convention: half_open

sources:
  - source_id: SRC001
    kind: episode
    episode_id: EP001
    path: source/episode_001.mp4
    sha256: "<SRC001_SHA>"
    duration_sec: 128.5
    width: 1080
    height: 1920

    audio:
      mode: mixed
      stream_index: 0
      vocals_path: null
      background_path: null

    analysis:
      fingerprint: "<源文件及分析参数指纹>"
      status: completed
      asr: completed
      shots: completed
      visual_index: completed

  - source_id: UP001
    kind: upstream
    episode_id: null
    path: upstream/story_001.mp4
    sha256: "<UP001_SHA>"
    duration_sec: 60.0
    width: 1080
    height: 1920
    audio:
      mode: mixed
      stream_index: 0
      vocals_path: null
      background_path: null

hard_subtitle_regions:
  - region_id: REGION_SRC001_01
    source_id: SRC001
    coordinate_space: source_normalized
    rect: [0.05, 0.78, 0.95, 0.92]
    verification: confirmed
    fingerprint: "<区域定义内容指纹>"

upstream_mappings:
  - mapping_id: MAP001
    upstream_source_id: UP001
    upstream_range_sec: [10.0, 18.0]
    canonical_source_id: SRC001
    canonical_range_sec: [40.0, 48.0]
    verification: confirmed

dialogues:
  - dialogue_id: DLG001
    source_id: SRC001
    source_range_sec: [40.4, 42.2]
    speaker_id: CHAR001
    text: "我没死？这是三年前？"
    evidence_source: asr
    text_verification: confirmed
    timing_verification: confirmed

shots:
  - shot_id: SH001
    source_id: SRC001
    source_range_sec: [40.0, 48.0]
    characters: [CHAR001]
    dialogue_ids: [DLG001]
    visual: "林峰突然惊醒，环顾房间"
    keyframe: frames/SH001.jpg

  - shot_id: SH002
    source_id: SRC001
    source_range_sec: [48.0, 56.0]
    characters: [CHAR001]
    dialogue_ids: []
    visual: "日历显示三年前的日期，林峰握紧拳头"
    keyframe: frames/SH002.jpg

visual_evidence:
  - evidence_id: VIS001
    source_id: SRC001
    shot_id: SH001
    source_range_sec: [40.0, 41.2]
    description: "林峰惊醒"
    evidence_source: vlm
    verification: confirmed

  - evidence_id: VIS002
    source_id: SRC001
    shot_id: SH002
    source_range_sec: [48.2, 49.8]
    description: "日历日期特写"
    evidence_source: vlm
    verification: confirmed

speech_boundaries:
  - boundary_id: BND001
    source_id: SRC001
    time_sec: 42.2
    boundary_type: sentence_end
    evidence_source: dialogue_and_pause
    verification: confirmed

unknowns:
  - unknown_id: UNK001
    source_id: ''
    reason: "三集 visual_index 仍为 pending，选镜只有分镜时间轴与 ASR 台词"
```

## 0. `unknowns`：Step 1 的待核实清单

Step 1 交付的是证据，不是剧情结论。判不清的地方写进 `unknowns`，不要让「分析完成」掩盖空的 `visual_index`、空的人物表或没量准的字幕区：

- 每行 `unknown_id` 唯一，`reason` 写清缺口是什么、影响哪一步；`source_id` 指向具体来源，跨集的整体缺口留空字符串。
- `unknowns` 只做清单，不是第二套配置：Step 2A 读素材时**刷新**这张表（补齐已核实项、改写仍缺的项），不再另开 `pending_checks` 之类的并行字段。补跑与分析会按 `source_id` 保留当前来源的行、丢弃失效来源的行。
- 填不满不等于失败，但 `unknowns` 为空又被实际发现的缺口骗过去，等于把判断留给了下游。

## 1. 硬字幕区域实体（可引用）

硬字幕区域是独立实体，不再是渲染阶段手抄的矩形：

- 每个区域有唯一 `region_id`，命名规则 `REGION_<source_id>_<序号>`。
- 区域记录所属源 `source_id`、坐标定义（`coordinate_space: source_normalized` ＋ 归一化 `rect: [left, top, right, bottom]`）与区域定义内容指纹。
- 下游（`timeline.yaml` 的 `hard_subtitle_mask`）通过 `region_ref` 引用区域；引用必须属于该片段的实际输入源（见 [05](./05-timeline-contract.md)）。
- 需要修改区域时，更新素材索引中的区域定义并使相关预览失效；渲染阶段不另行抄写矩形。

模型推测的区域可记为 `unverified`；影响人物身份、关键剧情或必保边界的信息，进入锁定时间轴前需由 Agent 核对或改用可靠证据。

## 2. `speech_boundaries` 的用途边界

`speech_boundaries` 属于**源音频坐标**，仅用于：

- 保留原声的完整性判断（对白句子是否完整落在保留窗口内）；
- 安全裁剪与扩边的候选边界。

它**不用于**直接切分旁白字幕。旁白字幕由「锁定文案 → 语音对齐 → final_cues」流水线生成，见 [06](./06-formulas-and-validation.md)。

## 3. 坐标记录规则（实际输入优先）

实际使用区间始终记录**实际输入**的 `source_id` 和对应坐标：

- 有已验证映射（`upstream_mappings.verification: confirmed`）时，程序在使用该区间的下游记录（`used_source_ranges`、`narrated_story_ranges`）中同时生成规范原集坐标。
- 映射未知时，保留实际输入坐标，不伪装成原集时间。

记录示例——画面取自已验证映射的上游成片段：

```yaml
used_source_ranges:
  - source_id: UP001                 # 实际输入
    source_range_sec: [10.0, 18.0]   # 实际输入坐标
    canonical_ref:
      source_id: SRC001              # 程序生成的规范原集坐标
      source_range_sec: [40.0, 48.0]
      mapping_id: MAP001
```

映射未知时（`verification: unknown` 或无映射条目）：

```yaml
used_source_ranges:
  - source_id: UP001
    source_range_sec: [10.0, 18.0]
    canonical_ref: null               # 不虚构原集时间
```

`narrated_story_ranges` 同规则：有验证映射时附 `canonical_ref`，否则只记实际输入坐标。

### 判定细则（按实际使用区间）

映射的 `confirmed / unknown` 按实际使用的区间逐段判定。`confirmed` 需同时满足：

1. 上游成片身份匹配（文件 sha 与素材索引一致）；
2. 该区间被 `upstream_mappings` 完整覆盖（无缺口）；
3. 各分段唯一指向可识别的原集与合法时间范围（无冲突指向）。

区间跨映射剪点时拆成分段分别判定。遇到缺口、分段冲突或源文件身份无法核实时，只把受影响的分段记 `unknown` 并保存原因（`reason`）。未知段仍可用于剪辑，但不得凭它推进原集 `next_position`；若本期结尾另有已确认的剧情证据，可据此提交接续位置。

## 4. 其他约定

- 时间单位为秒，区间统一为半开区间 `[start, end)`。
- 源内相对路径（如 `frames/SH001.jpg`）以系列目录为基准。
- 输入与计划指纹只计算规范化后的有效内容；排除指纹自身、状态、时间戳和输出文件哈希，避免循环引用。
