"""Shared ffmpeg graph for Step 3 preview and Step 4 formal render.

The two steps may differ only in output resolution and encoding parameters. All
composition, hard-subtitle masking, burn-in subtitles, narration trimming, original
audio fade margins and BGM envelopes are built here from the locked timeline.
"""
from __future__ import annotations

import hashlib
import json
import math
import subprocess
import unicodedata
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple

ASS_SIDE_MARGIN_PX = 20
ASS_MAX_LINES = 2
_BREAK_AFTER = "，。！？、；：,.!?;:）)》」』…"
# 混音母线峰值天花板（线性值）。amix(normalize=0) 后旁白与原声叠加实测可到 +1.0 dBFS，
# 不做限幅会直接顶穿 AAC 编码器，真峰超过 Step 5 的 -0.5 dBTP 上限。0.80 约 -1.9 dBFS。
MIX_PEAK_CEILING = 0.80
# amix 会跟随第一路输入的格式；旁白 WAV 是 24k 单声道，不显式归一就会把原片对白与 BGM
# 一起压成 24k 单声道。每条输入链先统一到 48k 立体声。
AUDIO_INPUT_FORMAT = "aresample=48000,aformat=sample_fmts=fltp:channel_layouts=stereo"


def write_filter_script(filters: Sequence[str], path: Path) -> Path:
    """Persist filter_complex to a file instead of one argv string.

    59+ 路混音（每段旁白、每个原声窗口、每段 BGM 各一条链）拼出来的滤镜串已经接近
    Windows 32767 字符的命令行上限，再长就直接 CreateProcess 失败，必须走脚本文件。
    """
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(";\n".join(filters) + "\n", encoding="utf-8")
    return path


def _ass_time(seconds: float) -> str:
    centiseconds = max(0, int(round(float(seconds) * 100)))
    hours, centiseconds = divmod(centiseconds, 360000)
    minutes, centiseconds = divmod(centiseconds, 6000)
    secs, cs = divmod(centiseconds, 100)
    return f"{hours}:{minutes:02d}:{secs:02d}.{cs:02d}"


def _ass_color(value: Any, default: str) -> str:
    text = str(value or default).strip().lstrip("#")
    if len(text) != 6:
        return default
    return f"&H00{text[4:6]}{text[2:4]}{text[0:2]}".upper()


def _char_units(char: str) -> float:
    """Rough advance width in em: CJK is full width, Latin/narrow is about half."""
    return 1.0 if unicodedata.east_asian_width(char) in ("W", "F") else 0.55


def _wrap_line(text: str, budget: float) -> List[str]:
    """Break one logical line so every row stays inside the burn-in width."""
    rows: List[str] = []
    current: List[str] = []
    used = 0.0
    last_break = -1
    for char in text:
        width = _char_units(char)
        if current and used + width > budget:
            cut = last_break + 1 if last_break + 1 > len(current) * 0.6 else len(current)
            rows.append("".join(current[:cut]))
            current = current[cut:]
            used = sum(_char_units(item) for item in current)
            last_break = -1
        current.append(char)
        used += width
        if char in _BREAK_AFTER:
            last_break = len(current) - 1
    if current:
        rows.append("".join(current))
    return rows


def _fit_cue(text: str, base_font: int, available_px: float) -> Tuple[int, List[str]]:
    """Wrap a cue, shrinking the font only when two rows still cannot hold it."""
    font = base_font
    floor = max(12, int(base_font * 0.55))
    while True:
        rows: List[str] = []
        for logical in text.split("\n"):
            rows.extend(_wrap_line(logical, available_px / font))
        if len(rows) <= ASS_MAX_LINES or font <= floor:
            return font, rows
        font -= 2


def write_final_ass(
    cues: Sequence[Dict[str, Any]], style: Dict[str, Any], path: Path,
    *, width: int, height: int,
) -> Path:
    font_size = max(12, int(round(float(style.get("font_size_px") or 48) * width / 1080.0)))
    margin_v = max(0, int(round(float(style.get("bottom_margin_px") or 100) * height / 1920.0)))
    available_px = max(1.0, width - 2 * ASS_SIDE_MARGIN_PX)
    primary = _ass_color(style.get("color"), "&H00FFFFFF")
    outline = _ass_color(style.get("outline_color"), "&H00000000")
    outline_width = max(0, int(style.get("outline_width_px") or 2))
    font = str(style.get("font") or "Microsoft YaHei")
    lines = [
        "[Script Info]", "ScriptType: v4.00+", f"PlayResX: {width}", f"PlayResY: {height}",
        "[V4+ Styles]",
        "Format: Name,Fontname,Fontsize,PrimaryColour,SecondaryColour,OutlineColour,BackColour,"
        "Bold,Italic,Underline,StrikeOut,ScaleX,ScaleY,Spacing,Angle,BorderStyle,Outline,Shadow,"
        "Alignment,MarginL,MarginR,MarginV,Encoding",
        f"Style: Default,{font},{font_size},{primary},&H000000FF,{outline},&H00000000,"
        f"0,0,0,0,100,100,0,0,1,{outline_width},0,2,{ASS_SIDE_MARGIN_PX},{ASS_SIDE_MARGIN_PX},"
        f"{margin_v},1",
        "[Events]", "Format: Layer,Start,End,Style,Name,MarginL,MarginR,MarginV,Effect,Text",
    ]
    for cue in cues:
        start, end = cue["output_range_sec"]
        raw = str(cue.get("text") or "").replace(",", "，")
        size, rows = _fit_cue(raw, font_size, available_px)
        text = "\\N".join(rows)
        if size != font_size:
            text = f"{{\\fs{size}}}" + text
        lines.append(f"Dialogue: 0,{_ass_time(start)},{_ass_time(end)},Default,,0,0,0,,{text}")
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return path


def _source_path(
    source_id: str, materials: Dict[str, Any], series_dir: Path
) -> Path:
    row = next((item for item in materials.get("sources") or []
                if item.get("source_id") == source_id), None)
    if not row:
        raise FileNotFoundError(f"materials.yaml 缺少 source_id：{source_id}")
    path = Path(str(row.get("path") or ""))
    if not path.is_absolute():
        path = series_dir / path
    path = path.resolve()
    if not path.is_file():
        raise FileNotFoundError(f"素材文件不存在：{source_id} -> {path}")
    return path


def _hard_subtitle_chain(
    *, index: int, source_id: str, segment: Dict[str, Any],
    materials: Dict[str, Any],
) -> Tuple[str, str]:
    """Return (prefix, unused label) around the optional region blur."""
    mask = segment.get("hard_subtitle_mask") or {}
    base_label = f"[{index}:v:0]setsar=1"
    if not mask.get("enabled"):
        return base_label + ",", f"base{index}"
    region_ref = str(mask.get("region_ref") or "")
    region = next((row for row in materials.get("hard_subtitle_regions") or []
                   if row.get("region_id") == region_ref), None)
    if not region or region.get("source_id") != source_id:
        raise ValueError(f"硬字幕区域 {region_ref!r} 不属于片段源 {source_id}")
    rect = region.get("rect") or []
    if len(rect) != 4 or region.get("coordinate_space") not in {None, "source_normalized"}:
        raise ValueError(f"硬字幕区域 {region_ref!r} 的 rect/coordinate_space 无效")
    left, top, right, bottom = (float(value) for value in rect)
    if not (0 <= left < right <= 1 and 0 <= top < bottom <= 1):
        raise ValueError(f"硬字幕区域 {region_ref!r} 的归一化 rect 越界")
    width = right - left
    height = bottom - top
    prefix = (
        f"[{index}:v:0]setsar=1,split=2[hs{index}base][hs{index}src];"
        f"[hs{index}src]crop=iw*{width:.6f}:ih*{height:.6f}:iw*{left:.6f}:ih*{top:.6f},"
        f"boxblur=20:3:10:3,eq=brightness=-0.02:saturation=0.75[hs{index}blur];"
        f"[hs{index}base][hs{index}blur]overlay=main_w*{left:.6f}:main_h*{top:.6f}:shortest=1[hs{index}done];"
        f"[hs{index}done]"
    )
    return prefix, f"masked{index}"


def _fps_value(rate: Any) -> float:
    text = str(rate or "30/1")
    if "/" in text:
        numerator, denominator = text.split("/", 1)
        try:
            value = float(numerator) / float(denominator)
        except (ValueError, ZeroDivisionError):
            value = 30.0
    else:
        try:
            value = float(text)
        except ValueError:
            value = 30.0
    return value if math.isfinite(value) and value > 0 else 30.0


def _media_duration(ffprobe: str, path: Path, cache: Dict[str, float]) -> float:
    key = str(path.resolve())
    if key in cache:
        return cache[key]
    command = [
        ffprobe, "-v", "error", "-show_entries", "format=duration",
        "-of", "csv=p=0", key,
    ]
    proc = subprocess.run(
        command, capture_output=True, text=True, encoding="utf-8", errors="replace",
        timeout=60, check=False,
    )
    if proc.returncode != 0:
        raise RuntimeError(f"源媒体时长解析失败：{(proc.stderr or '')[-400:]}")
    duration = float((proc.stdout or "").strip())
    if not math.isfinite(duration) or duration <= 0:
        raise ValueError(f"源媒体时长无效：{path} -> {duration}")
    cache[key] = duration
    return duration


def _filter_path(path: Path) -> str:
    return path.as_posix().replace(":", "\\:")


def _window_margins(window: Dict[str, Any], out_start: float, out_end: float,
                    default: float) -> Tuple[float, float]:
    fade_in = window.get("fade_in_range_sec") or []
    fade_out = window.get("fade_out_range_sec") or []
    pre = default
    if len(fade_in) == 2:
        pre = out_start - float(fade_in[0])
    post = default
    if len(fade_out) == 2:
        post = float(fade_out[1]) - out_end
    pre = max(0.0, min(pre, out_start, max(default, pre)))
    post = max(0.0, min(post, max(default, post)))
    return pre, post


def _bgm_segments(
    envelope: Sequence[Any], duration: float, rules: Dict[str, Any]
) -> List[Dict[str, float]]:
    mixing = rules.get("mixing") or {}
    default_gain = float(mixing.get("bgm_narration_gain") or 0.12)
    fade = float(mixing.get("handoff_fade_sec") or 0.10)
    rows: List[Dict[str, float]] = []
    for item in envelope or []:
        if not isinstance(item, dict):
            continue
        bounds = item.get("output_range_sec") or [item.get("start"), item.get("end")]
        if len(bounds) != 2 or bounds[0] is None or bounds[1] is None:
            continue
        start = max(0.0, float(bounds[0]))
        end = min(duration, float(bounds[1]))
        if end <= start:
            continue
        rows.append({
            "start": start,
            "end": end,
            "gain": float(item.get("gain") or default_gain),
            "fade_in": max(0.0, float(item.get("fade_in_sec") or item.get("fade_in") or 0.0)),
            "fade_out": max(0.0, float(item.get("fade_out_sec") or item.get("fade_out") or 0.0)),
        })
    if not rows:
        rows = [{
            "start": 0.0, "end": duration, "gain": default_gain,
            "fade_in": fade, "fade_out": fade,
        }]
    return rows


def _validate_freeze_segments(
    freezes: Sequence[Dict[str, Any]], *, video_content_end: float, duration: float,
    fps: int, segments: Sequence[Dict[str, Any]],
) -> float:
    """Return the recorded freeze padding; refuse to invent padding on the fly."""
    tolerance = 1.0 / max(1, int(fps)) + 1e-6
    missing = duration - video_content_end
    if not freezes:
        if missing > tolerance:
            raise ValueError(
                f"锁定时间轴缺少定格段：视频内容止于 {video_content_end:.6f}s，"
                f"输出时长 {duration:.6f}s，差值 {missing:.6f}s 必须先在时间轴中记录"
            )
        return 0.0
    if missing < -tolerance:
        raise ValueError(
            f"锁定时间轴已记录定格段，但视频内容 {video_content_end:.6f}s 已超过输出时长 {duration:.6f}s"
        )
    last = max(segments or [{"segment_id": "", "source_id": "", "output_range_sec": [0, 0]}],
               key=lambda row: float((row.get("output_range_sec") or [0, 0])[1]))
    cursor = video_content_end
    for item in freezes:
        start, end = (float(value) for value in item.get("output_range_sec") or [0, 0])
        if end <= start:
            raise ValueError(f"定格段 {item.get('segment_id')} 的输出区间无效")
        if abs(start - cursor) > tolerance:
            raise ValueError(
                f"定格段 {item.get('segment_id')} 未与视频内容连续：起点 {start:.6f}s，"
                f"期望 {cursor:.6f}s"
            )
        recorded = float(item.get("duration_sec") or (end - start))
        if abs(recorded - (end - start)) > tolerance:
            raise ValueError(f"定格段 {item.get('segment_id')} 的 duration_sec 与输出区间不一致")
        after = str(item.get("after_segment_id") or "")
        if after and after != str(last.get("segment_id") or ""):
            raise ValueError(
                f"定格段 {item.get('segment_id')} 引用的上一片段 {after} 不是最后一段"
                f" {last.get('segment_id')}"
            )
        source_id = str(item.get("source_id") or "")
        if source_id and source_id != str(last.get("source_id") or ""):
            raise ValueError(
                f"定格段 {item.get('segment_id')} 的 source_id {source_id} 与最后一段不一致"
            )
        cursor = end
    if abs(cursor - duration) > tolerance:
        raise ValueError(
            f"定格段未覆盖到输出时长：定格止于 {cursor:.6f}s，输出时长 {duration:.6f}s"
        )
    return cursor - video_content_end


def build_render_graph(
    *, timeline: Dict[str, Any], revision_dir: Path, series_dir: Path,
    materials: Dict[str, Any], width: int, height: int, fps: int, duration: float,
    ffmpeg: str, ffprobe: str, ass_path: Optional[Path], rules: Dict[str, Any],
) -> Dict[str, Any]:
    """Build the shared ffmpeg input list and filter_complex graph."""
    if width <= 0 or height <= 0 or fps <= 0 or duration <= 0:
        raise ValueError("渲染画布/帧率/时长无效")
    if ass_path is not None:
        subtitles = timeline.get("subtitles") or {}
        write_final_ass(
            subtitles.get("final_cues") or [], subtitles.get("style") or {},
            Path(ass_path), width=width, height=height,
        )
    command: List[str] = [ffmpeg, "-y", "-nostdin", "-hide_banner", "-loglevel", "error"]
    filters: List[str] = []
    video_inputs: List[str] = []
    audio_inputs: List[str] = []
    duration_cache: Dict[str, float] = {}
    video_content_end = 0.0
    content_frames = 0

    for index, segment in enumerate(timeline.get("video_segments") or []):
        source = _source_path(str(segment.get("source_id") or ""), materials, series_dir)
        src_start, src_end = (float(value) for value in segment["source_range_sec"])
        if src_end <= src_start:
            raise ValueError(f"片段 {segment.get('segment_id')} 源时间区间无效")
        rate = float(segment.get("playback_rate") or 1.0)
        if rate <= 0:
            raise ValueError(f"片段 {segment.get('segment_id')} playback_rate 无效")
        length = (src_end - src_start) / rate
        frames_before = int(round(video_content_end * fps))
        video_content_end += length
        frames = max(1, int(round(video_content_end * fps)) - frames_before)
        content_frames += frames
        command += ["-ss", f"{src_start:.6f}", "-t", f"{src_end - src_start:.6f}", "-i", str(source)]
        prefix, _ = _hard_subtitle_chain(
            index=index, source_id=str(segment.get("source_id") or ""),
            segment=segment, materials=materials,
        )
        composition = segment.get("composition") or {}
        crop = composition.get("crop_rect_px") or [0, 0, 0, 0]
        x, y, crop_w, crop_h = (int(round(float(value))) for value in crop)
        crop_chain = (
            f"crop={crop_w if crop_w > 0 else 'iw'}:{crop_h if crop_h > 0 else 'ih'}:{x}:{y}"
            if crop_w > 0 and crop_h > 0 else ""
        )
        filters.append("".join([
            prefix,
            crop_chain + "," if crop_chain else "",
            f"scale={width}:{height}:force_original_aspect_ratio=increase,crop={width}:{height},",
            f"setsar=1,settb=AVTB,setpts=(PTS-STARTPTS)/{rate:.6f},fps={fps},",
            f"tpad=stop_mode=clone:stop_duration={length + 1.0 / fps:.6f},"
            f"trim=end_frame={frames},setpts=PTS-STARTPTS[v{index}]",
        ]))
        video_inputs.append(f"[v{index}]")
    if not video_inputs:
        raise ValueError("锁定时间轴没有视频片段")

    input_index = len(timeline.get("video_segments") or [])
    audio_filters: List[str] = []
    mixing = rules.get("mixing") or {}
    fade_default = float(mixing.get("handoff_fade_sec") or 0.10)

    for narration in timeline.get("narration_segments") or []:
        wav = revision_dir / str(narration.get("path") or "")
        if not wav.is_file():
            raise FileNotFoundError(f"缺少正式旁白 WAV：{wav}")
        a0, a1 = (float(value) for value in narration.get("audio_range_sec") or [0.0, 0.0])
        if a1 <= a0:
            raise ValueError(f"旁白 {narration.get('unit_id')} 的 audio_range_sec 无效")
        o0, _ = (float(value) for value in narration.get("output_range_sec") or [0.0, 0.0])
        rate = float(narration.get("playback_rate") or 1.0)
        if rate <= 0:
            raise ValueError(f"旁白 {narration.get('unit_id')} 的 playback_rate 无效")
        delay = int(round(o0 * 1000))
        command += ["-i", str(wav)]
        chain = (
            f"[{input_index}:a:0]{AUDIO_INPUT_FORMAT},"
            f"atrim=start={a0:.6f}:end={a1:.6f},asetpts=PTS-STARTPTS"
        )
        if abs(rate - 1.0) > 1e-9:
            chain += f",atempo={rate:.6f}"
        chain += (
            f",adelay={delay}|{delay},volume={float(narration.get('gain') or 1.0):.6f},"
            f"asetpts=PTS-STARTPTS[a{input_index}]"
        )
        audio_filters.append(chain)
        audio_inputs.append(f"[a{input_index}]")
        input_index += 1

    for window in ((timeline.get("source_audio") or {}).get("windows") or []):
        source = _source_path(str(window.get("source_id") or ""), materials, series_dir)
        src_start, src_end = (float(value) for value in window["source_range_sec"])
        if src_end <= src_start:
            raise ValueError(f"原声窗口 {window.get('dialogue_id')} 源时间区间无效")
        out_start, out_end = (float(value) for value in window["output_range_sec"])
        rate = float(window.get("playback_rate") or 1.0)
        if rate <= 0:
            raise ValueError(f"原声窗口 {window.get('dialogue_id')} playback_rate 无效")
        source_duration = _media_duration(ffprobe, source, duration_cache)
        pre_out, post_out = _window_margins(window, out_start, out_end, fade_default)
        pre_src = min(pre_out * rate, max(0.0, src_start))
        post_src = min(post_out * rate, max(0.0, source_duration - src_end))
        pre_out = pre_src / rate
        post_out = post_src / rate
        input_start = src_start - pre_src
        input_duration = (src_end - src_start) + pre_src + post_src
        delay = int(round((out_start - pre_out) * 1000))
        command += [
            "-ss", f"{input_start:.6f}", "-t", f"{input_duration:.6f}", "-i", str(source),
        ]
        chain = f"[{input_index}:a:0]{AUDIO_INPUT_FORMAT},atrim=duration={input_duration:.6f},asetpts=PTS-STARTPTS"
        if pre_out > 1e-6:
            chain += f",afade=t=in:st=0:d={pre_out:.6f}"
        if post_out > 1e-6:
            chain += f",afade=t=out:st={pre_out + (out_end - out_start):.6f}:d={post_out:.6f}"
        chain += (
            f",adelay={delay}|{delay},volume={float(window.get('gain') or 1.0):.6f},"
            f"asetpts=PTS-STARTPTS[a{input_index}]"
        )
        audio_filters.append(chain)
        audio_inputs.append(f"[a{input_index}]")
        input_index += 1

    bgm = timeline.get("bgm") or {}
    bgm_path = str(bgm.get("path") or "").strip()
    if bgm_path:
        path = Path(bgm_path)
        if not path.is_absolute():
            path = revision_dir / path
        path = path.resolve()
        if not path.is_file():
            raise FileNotFoundError(f"BGM 不存在：{path}")
        segments = _bgm_segments(bgm.get("gain_envelope") or [], duration, rules)
        command += ["-stream_loop", "-1", "-i", str(path)]
        split_labels = "".join(f"[bgmpart{i}]" for i in range(len(segments)))
        base = f"[{input_index}:a:0]{AUDIO_INPUT_FORMAT},atrim=duration={duration:.6f},asetpts=PTS-STARTPTS"
        normalize = float(bgm.get("normalize_gain") or 1.0)
        if abs(normalize - 1.0) > 1e-6:
            base += f",volume={normalize:.6f}"
        if len(segments) > 1:
            base += f",asplit={len(segments)}{split_labels}"
        audio_filters.append(base)
        for index, segment in enumerate(segments):
            label = f"[bgmpart{index}]" if len(segments) > 1 else f"[{input_index}:a:0]"
            length = segment["end"] - segment["start"]
            chain = (
                f"{label}atrim=start={segment['start']:.6f}:end={segment['end']:.6f},"
                f"asetpts=PTS-STARTPTS,volume={segment['gain']:.6f}"
            )
            fade_in = min(segment["fade_in"], length / 2.0)
            fade_out = min(segment["fade_out"], length / 2.0)
            if fade_in > 1e-6:
                chain += f",afade=t=in:st=0:d={fade_in:.6f}"
            if fade_out > 1e-6:
                chain += f",afade=t=out:st={length - fade_out:.6f}:d={fade_out:.6f}"
            delay = int(round(segment["start"] * 1000))
            chain += f",adelay={delay}|{delay}[bgm{index}]"
            audio_filters.append(chain)
            audio_inputs.append(f"[bgm{index}]")
        input_index += 1

    if not audio_inputs:
        raise ValueError("锁定时间轴没有可用音频输入")

    burn = ass_path is not None
    if burn:
        escaped = _filter_path(Path(ass_path))
        suffix = f",subtitles='{escaped}'[vcat]"
    else:
        suffix = "[vcat]"
    recorded_pad = _validate_freeze_segments(
        timeline.get("freeze_segments") or [], video_content_end=video_content_end,
        duration=duration, fps=fps, segments=timeline.get("video_segments") or [],
    )
    total_frames = max(1, int(round(duration * fps)))
    pad_frames = max(0, total_frames - content_frames)
    pad = pad_frames / fps
    if timeline.get("freeze_segments") and abs(pad - recorded_pad) > 1.0 / fps + 1e-6:
        raise ValueError(
            f"定格段时长 {recorded_pad:.6f}s 与帧取整后的补帧 {pad:.6f}s 相差超过一帧"
        )
    tail = (
        f"tpad=stop_mode=clone:stop_duration={(pad_frames + 1) / fps:.6f},"
        if pad_frames > 0 else ""
    )
    filters.append(
        "".join(video_inputs) + f"concat=n={len(video_inputs)}:v=1:a=0,fps={fps},"
        f"{tail}"
        f"trim=end_frame={total_frames},setpts=PTS-STARTPTS{suffix}"
    )
    filters.extend(audio_filters)
    # 混音限幅：amix 不做归一，旁白与原声叠一起时母线实测会冲到 +1.0 dBFS，
    # 交给 AAC 就是在编码器里硬削。这里用 alimiter 压到 0.80（-1.9 dBFS），
    # 给 AAC 编码的采样间过冲留出余量，真峰才能守住 Step 5 的 -0.5 dBTP。
    # latency=true 必须开，否则限幅器 5ms 前瞻会原样留在输出里、音画错位。
    ceiling = float(mixing.get("mix_peak_ceiling") or MIX_PEAK_CEILING)
    filters.append(
        "".join(audio_inputs) + f"amix=inputs={len(audio_inputs)}:normalize=0,"
        f"alimiter=limit={ceiling:.2f}:level=false:latency=true,"
        f"atrim=duration={duration:.6f},asetpts=PTS-STARTPTS[acat]"
    )
    fingerprint = hashlib.sha256(json.dumps(
        {"command": command, "filters": filters}, ensure_ascii=False, sort_keys=True,
    ).encode("utf-8")).hexdigest()
    return {
        "command": command,
        "filters": filters,
        "ass_path": ass_path if burn else None,
        "fingerprint": fingerprint,
    }
