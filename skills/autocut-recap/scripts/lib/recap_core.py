"""Core recap task management, source discovery, triple original-audio guard, and Agent brief builders."""
from __future__ import annotations

import math
import os
import re
import subprocess
import sys
from collections import defaultdict
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence
from uuid import uuid4

from lib.fp import fingerprint_parts
from lib.runtime import (
    SCRIPTS_DIR,
    SKILL_ROOT,
    VENDOR_RECAP_DIR,
    atomic_write_json,
    discover_cosyvoice_root,
    now_iso,
    read_json,
    require_gpu_ready,
    run_isolated,
    sanitize_title_dirname,
    sha256,
)
from lib.stem_mix import resolve_source_stems
from lib.voice_catalog import (
    DEFAULT_VOICE_ID,
    NARRATION_MODE,
    NARRATION_PRESET,
    NARRATOR_TONE,
    resolve_voice,
)

ADAPTER_PATH = SCRIPTS_DIR / "lib" / "stage_adapter.py"
_FILM_RE = re.compile(r"story_(\d+)\.mp4", re.IGNORECASE)


def source_identity(path: Path, include_sha: bool = False) -> Dict[str, Any]:
    """Identity of a source file: stat identity plus (optionally) its content sha256.

    sha256 is expensive for large files; it is computed once at task creation and once
    on recovery (when stat identity changed), then cached in the task record.
    """
    p = Path(path).resolve()
    st = p.stat()
    identity = {"path": str(p), "size": st.st_size, "mtime_ns": st.st_mtime_ns}
    if include_sha:
        identity["sha256"] = sha256(p)
    return identity


def discover_sources_from_manifest(
    manifest_path: Path,
    outputs_filter: Optional[Sequence[str]] = None,
) -> Dict[str, Any]:
    """Read series title, cover, rendered videos, and timeline_maps from autocut-story's delivery_manifest.json."""
    mpath = Path(manifest_path).expanduser().resolve()
    doc = read_json(mpath)
    if not doc or doc.get("schema") != "autocut_delivery_v1":
        raise ValueError(f"无效的 delivery_manifest.json（期望 schema=autocut_delivery_v1）：{mpath}")
    wanted = {str(x).strip().zfill(3) for x in outputs_filter if str(x).strip()} if outputs_filter else None
    media: List[Path] = []
    timeline_maps: Dict[str, str] = {}
    source_stems: Dict[str, Dict[str, Optional[str]]] = {}
    for row in doc.get("outputs") or []:
        oid = str(row.get("output_id") or "").zfill(3)
        if wanted is not None and oid not in wanted:
            continue
        vpath = Path((row.get("video") or {}).get("path") or "").resolve()
        if not vpath.is_file():
            raise FileNotFoundError(f"delivery_manifest 中的成片不存在：{vpath}")
        files_meta = row.get("files") or {}
        tmap_raw = files_meta.get("timeline_map_json")
        if not tmap_raw or not Path(tmap_raw).is_file():
            raise FileNotFoundError(f"成片 {oid} 缺少 timeline_map_json：{tmap_raw}")
        media.append(vpath)
        timeline_maps[str(vpath)] = str(Path(tmap_raw).resolve())
        stems = resolve_source_stems(vpath, files_meta=files_meta, batch_work=str(doc.get("work_dir") or ""))
        if stems.get("vocals") and stems.get("background"):
            source_stems[str(vpath)] = stems
    if not media:
        raise ValueError("delivery_manifest.json 中没有匹配到可用的合成片")
    series = doc.get("series") or {}
    return {
        "title": str(series.get("title") or "").strip(),
        "cover_image": series.get("cover_image"),
        "series_code": doc.get("series_code") or "",
        "batch_work": str(doc.get("work_dir") or mpath.parent),
        "manifest_path": str(mpath),
        "media": media,
        "timeline_maps": timeline_maps,
        "source_stems": source_stems,
    }


def discover_sources_from_dir(
    media_dir: Path,
    batch_work: Optional[Path] = None,
    start: Optional[int] = None,
    end: Optional[int] = None,
) -> Dict[str, Any]:
    """Fallback discovery from a directory of story_NNN.mp4 files (auto-detects delivery_manifest.json if present)."""
    mdir = Path(media_dir).expanduser().resolve()
    manifest_cand = mdir / "delivery_manifest.json"
    if manifest_cand.is_file() and start is None and end is None:
        return discover_sources_from_manifest(manifest_cand)

    found: Dict[int, Path] = {}
    for item in mdir.iterdir():
        m = _FILM_RE.fullmatch(item.name)
        if m and item.is_file():
            num = int(m.group(1))
            if num in found:
                raise ValueError(f"合成片编号重复：{num}")
            found[num] = item.resolve()
    if not found:
        raise ValueError(f"目录中没有找到 story_NNN.mp4：{mdir}")
    ordered = dict(sorted(found.items()))
    first = min(ordered) if start is None else int(start)
    last = max(ordered) if end is None else int(end)
    if first not in ordered or last not in ordered or first > last:
        raise ValueError(f"起止编号无效：start={first}, end={last}, 可用={list(ordered)}")
    media = [p for n, p in ordered.items() if first <= n <= last]

    work_base = Path(batch_work).expanduser().resolve() if batch_work else mdir.parent
    timeline_maps: Dict[str, str] = {}
    for p in media:
        num = int(_FILM_RE.fullmatch(p.name).group(1))
        rel = f"output_{num:03d}/timeline/timeline_map.json"
        for cand in (work_base / "main_new" / rel, work_base / rel, mdir / rel):
            if cand.is_file():
                timeline_maps[str(p)] = str(cand.resolve())
                break
    return {
        "title": "",
        "cover_image": None,
        "series_code": "",
        "batch_work": str(work_base),
        "manifest_path": str(manifest_cand) if manifest_cand.is_file() else None,
        "media": media,
        "timeline_maps": timeline_maps,
    }


def discover_raw_sources(source: Path, start: Optional[int] = None, end: Optional[int] = None) -> Dict[str, Any]:
    """Discover originals without inventing an autocut-story manifest or timeline."""
    source = Path(source).expanduser().resolve()
    extensions = {'.mp4', '.mov', '.mkv', '.webm'}
    if source.is_file():
        if source.suffix.lower() not in extensions:
            raise ValueError(f"不支持的原片格式：{source.suffix}")
        if start is not None or end is not None:
            raise ValueError('单个视频不能指定集数范围')
        media = [source]
        title = source.stem
        base = source.parent
    elif source.is_dir():
        candidates = [p.resolve() for p in source.iterdir() if p.is_file() and p.suffix.lower() in extensions]
        if not candidates:
            raise ValueError(f'原片目录没有视频：{source}')
        numbered = {}
        unnumbered = []
        for path in candidates:
            match = re.search(r'(\d+)\s*(?:集|话|期)?\s*$', path.stem)
            if not match:
                unnumbered.append(path)
                continue
            number = int(match.group(1))
            if number in numbered:
                raise ValueError(f'原片集数编号重复：{number}')
            numbered[number] = path
        if start is not None or end is not None:
            if unnumbered or not numbered:
                raise ValueError('按集数选择时所有候选视频必须有明确编号')
            first = min(numbered) if start is None else int(start)
            last = max(numbered) if end is None else int(end)
            if first < 0 or first > last:
                raise ValueError('原片集数范围无效')
            missing = [n for n in range(first, last + 1) if n not in numbered]
            if missing:
                raise ValueError(f'原片集数缺少：{missing}')
            media = [numbered[n] for n in range(first, last + 1)]
        elif not unnumbered:
            media = [numbered[n] for n in sorted(numbered)]
        else:
            def natural(path):
                return [(1, int(part)) if part.isdigit() else (0, part.casefold())
                        for part in re.split(r'(\d+)', path.name)]
            media = sorted(candidates, key=natural)
        title, base = source.name, source
    else:
        raise FileNotFoundError(f'原片文件或目录不存在：{source}')
    return {'title': title, 'cover_image': None, 'series_code': '', 'batch_work': str(base),
            'manifest_path': None, 'media': media, 'timeline_maps': {}, 'source_kind': 'raw'}


def make_task_dir(work_root: Path, title: str, fallback_stem: str = "recap") -> Path:
    """Create a new title-aligned recap task directory: <work_root>/<新标题>-解说-<uid8>."""
    safe = sanitize_title_dirname(title) or sanitize_title_dirname(fallback_stem) or "recap"
    uid = uuid4().hex[:8]
    task_dir = Path(work_root).expanduser().resolve() / f"{safe}-解说-{uid}"
    task_dir.mkdir(parents=True, exist_ok=False)
    return task_dir


def create_task(
    *,
    work_root: Path,
    sources_info: Dict[str, Any],
    target_minutes: float,
    voice: str,
    cfg: Dict[str, Any],
    title_override: str = "",
    genre: str = "manju",
    source_shas: Optional[Dict[str, str]] = None,
) -> Path:
    if genre not in {"short_drama", "manju"}:
        raise ValueError(f"不支持的解说题材：{genre}")
    # Historical labels are accepted as aliases; new tasks use one story-first workflow.
    genre = "manju"
    minutes = float(target_minutes)
    if not math.isfinite(minutes) or minutes <= 0:
        raise ValueError("目标时长必须大于 0 分钟")
    if genre == "manju":
        from lib.manju import validate_manju_target_minutes
        validate_manju_target_minutes(minutes)

    title = title_override.strip() or str(sources_info.get("title") or "").strip()
    fallback_stem = Path(sources_info["media"][0]).parent.name if sources_info.get("media") else "recap"
    task_dir = make_task_dir(work_root, title, fallback_stem=fallback_stem)

    cosy_root = discover_cosyvoice_root(str(cfg["recap"].get("cosyvoice_root") or ""))
    expression_preset = str((cfg.get("voice") or {}).get("preset") or NARRATION_PRESET)
    expression_mode = str((cfg.get("voice") or {}).get("mode") or NARRATION_MODE)
    voice_binding = resolve_voice(
        voice or cfg["recap"].get("default_voice", DEFAULT_VOICE_ID), cosy_root,
        preset=expression_preset, mode=expression_mode,
    )

    task_path = task_dir / "autocut_task.json"
    payload = {
        "schema": "autocut_recap_task_v1",
        "genre": genre,
        "source_kind": sources_info.get("source_kind", "story"),
        "created_at": now_iso(),
        "title": title or sanitize_title_dirname(fallback_stem) or "短剧解说",
        "series_code": sources_info.get("series_code") or "",
        "manifest_path": sources_info.get("manifest_path"),
        "cover_image": sources_info.get("cover_image"),
        "batch_work": sources_info.get("batch_work") or "",
        "sources": [
            {**source_identity(p), "sha256": (source_shas or {}).get(str(Path(p).resolve()))}
            for p in sources_info["media"]
        ],
        "timeline_maps": dict(sources_info.get("timeline_maps") or {}),
        "source_stems": dict(sources_info.get("source_stems") or {}),
        "target_minutes": minutes,
        "voice": voice_binding["voice_id"],
        "voice_binding": voice_binding,
        "ffmpeg": cfg["env"]["ffmpeg"],
        "ffprobe": cfg["env"]["ffprobe"],
        "cosyvoice_root": cfg["recap"].get("cosyvoice_root") or "",
        "tts_python": cfg["recap"].get("tts_python") or "",
        "numba_cache_dir": cfg["recap"].get("numba_cache_dir") or "",
        "tts_seed": cfg["recap"].get("tts_seed"),
        "tts_speed": cfg["recap"].get("tts_speed"),
        "tts_sentence_gap_ms": cfg["recap"].get("tts_sentence_gap_ms"),
    }
    atomic_write_json(task_path, payload)
    return task_path


def load_task(task_path: Path) -> Dict[str, Any]:
    path = Path(task_path).expanduser().resolve()
    data = read_json(path)
    if not data:
        raise FileNotFoundError(f"解说任务文件不存在：{path}")
    if data.get("genre", "short_drama") in {"short_drama", "manju"}:
        # Normalize in memory without rewriting an existing task or its artifacts.
        data["genre"] = "manju"
    else:
        raise ValueError(f"不支持的解说题材：{data.get('genre')}")
    for src in data.get("sources") or []:
        p = Path(src["path"])
        if not p.is_file():
            raise ValueError(f"解说素材已变更或缺失：{src['path']}")
        if src.get("sha256"):
            # Fast path: stat identity unchanged -> skip the expensive re-hash.
            ident = source_identity(p)
            if ident["size"] == src.get("size") and ident["mtime_ns"] == src.get("mtime_ns"):
                continue
            # stat changed (restore/copy/mtime touch): verify content identity once.
            if sha256(p) == src["sha256"]:
                continue
            raise ValueError(f"解说素材内容已变更：{src['path']}")
        ident = source_identity(p)
        if any(ident.get(key) != src.get(key) for key in ident):
            raise ValueError(f"解说素材已变更或缺失：{src['path']}")
    return data


def isolated_environment(extra: Optional[Dict[str, str]] = None) -> Dict[str, str]:
    env = {
        k: v for k, v in os.environ.items()
        if not k.upper().startswith(("MIMO_", "FISH_", "INDEX_TTS_"))
    }
    for key in ("TTS_PROVIDER", "VOICE_REF", "BGM_PATH", "SFX_DIR", "RECAP_MIN_TTS_COVERAGE"):
        env.pop(key, None)
    env.update(PYTHONUTF8="1", PYTHONIOENCODING="utf-8")
    if extra:
        env.update(extra)
    return env


def task_environment(task_path: Path, data: Optional[Dict[str, Any]] = None) -> Dict[str, str]:
    tpath = Path(task_path).expanduser().resolve()
    tdata = data or read_json(tpath) or {}
    extra = {
        "AUTOCUT_RECAP_TASK": str(tpath),
        "AUTOCUT_RECAP_STAGE_ADAPTER": str(ADAPTER_PATH),
        "AUTOCUT_RECAP_SKILL_ROOT": str(SKILL_ROOT),
        "PYTHONNOUSERSITE": "1",
        "TTS_PROVIDER": "index-tts",
        "ZONE_DUCKING_VOLUME": "0",
        "SPEECH_DUCKING_VOLUME": "0",
        "NARRATION_SPEED": "1",
        "STUDIO_VOCAL_POLISH": "0",
        "DUCKING_NARR_WEIGHT": "1",
        "ALLOW_PARTIAL_TTS": "0",
    }
    if tdata.get("cosyvoice_root"):
        extra["AUTOCUT_COSYVOICE_ROOT"] = str(tdata["cosyvoice_root"])
    if tdata.get("tts_python"):
        extra["AUTOCUT_RECAP_TTS_PYTHON"] = str(tdata["tts_python"])
    if tdata.get("numba_cache_dir"):
        extra["AUTOCUT_RECAP_NUMBA_CACHE"] = str(tdata["numba_cache_dir"])
    return isolated_environment(extra)


def skill_command(*args: Any) -> List[str]:
    return [sys.executable, str(VENDOR_RECAP_DIR / "scripts" / "recap.py"), *(str(a) for a in args)]


def run_upstream_skill(
    task_path: Path,
    *,
    output_dir: Optional[Path] = None,
    timeout: Optional[float] = None,
) -> None:
    tpath = Path(task_path).expanduser().resolve()
    data = load_task(tpath)
    work = tpath.parent
    args = skill_command(
        *(src["path"] for src in data["sources"]),
        "--work-dir", work,
        "--edit-mode", "cut",
        "--audio-mode", "narration",
        "--target-duration", f"{float(data['target_minutes']) * 60:g}",
        "--tts-provider", "index-tts",
        "--require-final-qc",
    )
    if output_dir is not None:
        args += ["--output-dir", str(Path(output_dir).resolve())]
    env = task_environment(tpath, data)
    # Host Python may hold PyYAML/Pillow in user site-packages; recap_runtime.py re-applies PYTHONNOUSERSITE=1 for voiceover.py.
    env.pop("PYTHONNOUSERSITE", None)
    run_isolated(args, cwd=SKILL_ROOT, env=env, timeout=timeout, check=True)


def normalize_clip_plan_without_render(task_path: Path) -> None:
    """Reuse the vendored cut planner to snap/QC clips without encoding a video."""
    tpath = Path(task_path).expanduser().resolve()
    data = load_task(tpath)
    work = tpath.parent
    manifest = work / "multi_source_manifest.json"
    if not manifest.is_file():
        raise FileNotFoundError(f"缺少一次性片源分析结果：{manifest}")
    python = str(data.get("tts_python") or sys.executable)
    args = [
        python, str(VENDOR_RECAP_DIR / "scripts" / "cut.py"),
        str(data["sources"][0]["path"]),
        "--work-dir", str(work),
        "--sources-manifest", str(manifest),
        "--target-duration", f"{float(data['target_minutes']) * 60:g}",
        "--normalize-only",
    ]
    run_isolated(args, cwd=SKILL_ROOT, env=task_environment(tpath, data), check=True)


def calibrate_voice(task_path: Path, cfg: Dict[str, Any]) -> Dict[str, Any]:
    """Measure real speaking rate (characters_per_second) using local Fun-CosyVoice3 inside an isolated subprocess."""
    tpath = Path(task_path).expanduser().resolve()
    data = load_task(tpath)
    sample_dir = tpath.parent / "voice_sample"
    sample_dir.mkdir(parents=True, exist_ok=True)
    meta_path = sample_dir / "measurement.json"

    vb = data.get("voice_binding") or {}
    recap_cfg = cfg.get("recap") or {}
    # Legacy tasks were bound to zero_shot/short_video_stable. Calibration and formal
    # voiceover now share one instruct2 expression; an old record cannot satisfy the new
    # fingerprint and is therefore remeasured automatically.
    preset = (vb.get("preset") if vb.get("preset") == NARRATION_PRESET
              and vb.get("mode") == NARRATION_MODE else NARRATION_PRESET)
    mode = NARRATION_MODE
    text = str(recap_cfg.get("calibration_text") or (
        "顾客已经在门口等着了，后厨还有两箱货没有清点。她把今天接下来的订单排了个顺序，转身就去找人核对。"
    ))
    # Fingerprint must cover every TTS parameter that changes the produced audio.
    fingerprint = fingerprint_parts(
        data.get("voice"),
        vb.get("reference_sha256"),
        vb.get("reference_text"),
        preset,
        mode,
        NARRATOR_TONE,
        text,
        recap_cfg.get("tts_speed", data.get("tts_speed")),
        recap_cfg.get("tts_sentence_gap_ms", data.get("tts_sentence_gap_ms")),
        recap_cfg.get("tts_seed", data.get("tts_seed")),
    )

    cached = read_json(meta_path)
    if cached and cached.get("fingerprint") == fingerprint and Path(cached.get("wav") or "").is_file():
        return cached

    require_gpu_ready(cfg)
    tts_python = str(data.get("tts_python") or cfg["recap"].get("tts_python") or "").strip()
    if not tts_python or not Path(tts_python).is_file():
        raise RuntimeError(
            f"未找到 Fun-CosyVoice3 Python 环境：{tts_python!r}。请先运行 scripts/doctor.py 配置本地 TTS 环境。"
        )

    script_path = sample_dir / "narration.json"
    atomic_write_json(script_path, [{
        "start": 0, "end": 30, "narration": text,
        "emotion": NARRATION_PRESET, "overlaps_speech": False,
    }])
    env = task_environment(tpath, data)
    env["PYTHONNOUSERSITE"] = "1"
    run_isolated(
        [
            tts_python,
            str(ADAPTER_PATH),
            "voiceover.py",
            "--work-dir", str(sample_dir),
            "--narration", str(script_path),
            "--tts-provider", "index-tts",
        ],
        cwd=SKILL_ROOT,
        env=env,
        check=True,
    )
    wav = sample_dir / "tts_segments" / "narr_000.wav"
    if not wav.is_file():
        raise RuntimeError(f"音色校准未生成音频文件：{wav}")
    ffprobe = str(data.get("ffprobe") or cfg["env"]["ffprobe"] or "ffprobe")
    duration = float(
        subprocess.check_output(
            [ffprobe, "-v", "error", "-show_entries", "format=duration", "-of", "csv=p=0", str(wav)],
            text=True, encoding="utf-8", errors="replace",
        ).strip()
    )
    if not math.isfinite(duration) or duration <= 0:
        raise ValueError(f"音色样本时长无效：{duration}")
    char_count = len(re.findall(r"[\u4e00-\u9fff]", text))
    info = {
        "schema": "autocut_voice_calibration_v1",
        "fingerprint": fingerprint,
        "voice_id": data.get("voice"),
        "preset": preset,
        "mode": mode,
        "reference_sha256": vb.get("reference_sha256"),
        "wav": str(wav.resolve()),
        "seconds": round(duration, 4),
        "char_count": char_count,
        "characters_per_second": round(char_count / duration, 4),
        "measured_at": now_iso(),
    }
    atomic_write_json(meta_path, info)
    return info


# ---------------------------------------------------------------------------
# Triple Original-Audio Handoff Guard & Plan Validation
# ---------------------------------------------------------------------------

def protected_audio(plan: Dict[str, Any]) -> List[Dict[str, Any]]:
    checked = plan.get("qc", {}).get("required_evidence", {})
    return [
        span
        for node in checked.get("nodes", [])
        if node.get("track") == "audio"
        for span in node.get("occurrences", [])
    ]


def original_gain(work_dir: Path) -> str:
    """FFmpeg volume expression that ONLY admits protected source dialogue windows."""
    plan = read_json(Path(work_dir) / "clip_plan_validated.json")
    if not plan:
        raise FileNotFoundError(f"缺少 clip_plan_validated.json：{work_dir}")
    spans = []
    for seg in protected_audio(plan):
        start, end = float(seg["start"]), float(seg["end"])
        if not (math.isfinite(end) and 0 <= start < end):
            raise ValueError(f"必保原声时间窗不合法：{seg}")
        spans.append(f"gte(t,{start:.6f})*lt(t,{end:.6f})")
    return f"if(gt({'+'.join(spans)},0),1,0)" if spans else "0"


def validate_original_handoffs(
    narration: Sequence[Dict[str, Any]],
    original: Sequence[Dict[str, Any]],
    tolerance_sec: float = 0.001,
) -> None:
    for idx, seg in enumerate(narration, 1):
        start, end = float(seg["start"]), float(seg["end"])
        if not (math.isfinite(start) and math.isfinite(end) and 0 <= start < end):
            raise ValueError(f"第 {idx} 段旁白时间窗不合法：start={start}, end={end}")
        for span in original:
            if start < float(span["end"]) - tolerance_sec and end > float(span["start"]) + tolerance_sec:
                raise ValueError(
                    f"第 {idx} 段旁白 [{start:.3f}, {end:.3f}] 盖住标记为必保的原声 "
                    f"[{float(span['start']):.3f}, {float(span['end']):.3f}]"
                )


# ---------------------------------------------------------------------------
# Host Agent Brief Builders (Zero External LLM Key)
# ---------------------------------------------------------------------------

def build_clip_brief(work_dir: Path) -> Path:
    """Assemble compact per-source dialogue cues + safe quiet windows for Agent Takeover 1."""
    work = Path(work_dir).resolve()
    task = read_json(work / "autocut_task.json") or {}
    manifest = read_json(work / "multi_source_manifest.json")
    if not manifest:
        raise FileNotFoundError(f"缺少 multi_source_manifest.json：{work}")
    voice_sample = read_json(work / "voice_sample" / "measurement.json") or {}

    sources_brief = []
    dialogue_sources = []
    manju = task.get("genre") == "manju"
    for src in manifest.get("sources") or []:
        folder = work / src["source_work_dir"]
        cues = read_json(folder / "asr_result.json") or []
        silence = read_json(folder / "silence_periods.json") or []
        anchors = read_json(folder / "speech_boundary_anchors.json") or {}
        dialogue_sources.append({
            "source_id": src["source_id"],
            "source_path": src["source_path"],
            "cues": cues,
        })
        source_brief = {
            "source_id": src["source_id"],
            "source_path": src["source_path"],
            "storyboard_json": str((folder / "storyboard" / "source_storyboard.json").resolve()) if (folder / "storyboard" / "source_storyboard.json").is_file() else None,
            "cue_count": len(cues),
            "safe_quiet_windows": [
                [row["start"], row["end"]] for row in silence if row.get("has_speech") is False
            ],
            "sentence_ends": [
                row["time"]
                for row in anchors.get("sentence_anchors", [])
                if row.get("boundary_use") in {"verified", "unverified"}
            ],
        }
        if not manju:
            source_brief["cues"] = cues
        sources_brief.append(source_brief)

    if manju:
        atomic_write_json(work / "source_dialogue_index.json", {
            "schema": "autocut_recap_source_dialogue_index_v1",
            "sources": dialogue_sources,
        })

    target_sec = float(task.get("target_minutes", 12.0)) * 60.0
    brief = {
        "schema": "autocut_recap_clip_brief_v1",
        "genre": task.get("genre", "short_drama"),
        "title": task.get("title", ""),
        "task_dir": str(work),
        "target_duration_sec": round(target_sec, 2),
        "per_source_target_sec": round(target_sec / max(1, len(sources_brief)), 2),
        "voice": {
            "voice_id": task.get("voice"),
            "characters_per_second": voice_sample.get("characters_per_second"),
        },
        "expected_outputs": {
            "recap_story_plan_json": str(work / "recap_story_plan.json"),
            "visual_audio_board_json": str(work / "visual_audio_board.json"),
            "clip_plan_json": str(work / "clip_plan.json"),
        },
        "sources": sources_brief,
    }
    if task.get("genre") == "manju":
        brief["source_dialogue_index"] = str(work / "source_dialogue_index.json")
        brief["expected_outputs"]["story_index_json"] = str(work / "story_index.json")
        brief["expected_outputs"]["story_script_json"] = str(work / "story_script.json")
        brief["expected_outputs"]["story_voice_measurement_json"] = str(work / "story_voice_measurement.json")
        brief["creative_requirements"] = [
            "查看实际故事板/原视频；本地 vlm_analysis.json 只是镜头索引",
            "先建带源时间码的跨集人物与剧情索引；入选原集都要有剧情节点",
            "从索引里选完整冲突弧，先写 recap_story_plan.json 和无镜头时长限制的 story_script.json，再测配音；此时不写 clip_plan.json",
            "在 visual_audio_board.json 为入选片段写 character_emotion、emotion_evidence 与 narrative_beat_id",
            "只取推动剧情的短镜头；单段连续原片不超过18秒，约每12秒至少一次有意义的剪辑",
            "保留关键原声台词，笑点来自原片行为或真实反差",
        ]
    brief_path = work / "agent_brief_clips.json"
    atomic_write_json(brief_path, brief)
    return brief_path


def build_narration_brief(work_dir: Path, group_window_sec: float = 90.0) -> Path:
    """Summarize the already jointly arranged plan and original-audio windows."""
    work = Path(work_dir).resolve()
    task = read_json(work / "autocut_task.json") or {}
    plan = read_json(work / "clip_plan_validated.json")
    manifest = read_json(work / "multi_source_manifest.json")
    if not plan or not manifest:
        raise FileNotFoundError(f"缺少 clip_plan_validated.json 或 multi_source_manifest.json：{work}")

    cues_by_source = {
        item["source_id"]: read_json(work / item["source_work_dir"] / "asr_result.json") or []
        for item in manifest.get("sources") or []
    }
    manju = task.get("genre") == "manju"
    anchors = {} if manju else read_json(work / "speech_boundary_anchors_output.json") or {}
    voice_sample = read_json(work / "voice_sample" / "measurement.json") or {}
    original = protected_audio(plan)

    groups_map = defaultdict(list)
    for clip in plan.get("clips") or []:
        s0, s1 = float(clip["source_start"]), float(clip["source_end"])
        bucket = int(float(clip["output_start"]) // max(1.0, group_window_sec))
        selected_cues = [row for row in cues_by_source.get(clip["source_id"], []) if row["start"] < s1 and row["end"] > s0]
        if manju:
            compact_clip = {key: clip[key] for key in (
                "source_id", "source_start", "source_end", "output_start", "output_end", "narrative_beat_id",
            ) if key in clip}
            compact_clip["cues"] = [{key: row[key] for key in ("start", "end", "text") if key in row} for row in selected_cues]
            groups_map[bucket].append(compact_clip)
        else:
            groups_map[bucket].append({**clip, "cues": selected_cues})

    groups = []
    for bucket in sorted(groups_map):
        clips_in_group = groups_map[bucket]
        begin = float(clips_in_group[0]["output_start"])
        end = float(clips_in_group[-1]["output_end"])
        local_audio = [span for span in original if float(span["start"]) < end and float(span["end"]) > begin]
        safe_windows = {
            key: [row for row in anchors.get(key, []) if begin <= row.get("time", row.get("start", -1)) <= end]
            for key in ("sentence_anchors", "speech_spans", "quiet_windows")
        }
        groups.append({
            "group_index": bucket,
            "output_start": begin,
            "output_end": end,
            "clips": clips_in_group,
            "protected_audio": local_audio,
            "safe_audio": safe_windows,
        })

    brief = {
        "schema": "autocut_recap_narration_brief_v1",
        "genre": task.get("genre", "short_drama"),
        "title": task.get("title", ""),
        "task_dir": str(work),
        "total_duration_sec": float(plan.get("total_duration") or 0),
        "voice_characters_per_second": voice_sample.get("characters_per_second"),
        "story": read_json(work / "recap_story_plan.json") or {},
        "story_index": None if manju else read_json(work / "story_index.json") or None,
        "board": {} if manju else read_json(work / "visual_audio_board.json") or {},
        "all_protected_audio": original,
        "groups": groups,
        "expected_output": str(work / "narration.json"),
    }
    if task.get("genre") == "manju":
        brief["story_index_path"] = str(work / "story_index.json")
        brief["board_path"] = str(work / "visual_audio_board.json")
        from lib.manju import emotion_preset_info
        configured_cosy = str(task.get("cosyvoice_root") or "").strip()
        explicit_cosy = Path(configured_cosy).expanduser() if configured_cosy else None
        if explicit_cosy and (explicit_cosy / "app" / "emotion_presets.yaml").is_file():
            cosy_root = explicit_cosy
        else:
            cosy_root = discover_cosyvoice_root(configured_cosy)
        if cosy_root is None:
            raise RuntimeError("漫剧模式生成旁白简报需要本地 Fun-CosyVoice3 引擎")
        emotions, _ = emotion_preset_info(cosy_root)
        brief["local_emotion_presets"] = ["neutral", *sorted(emotions)]
        brief["local_emotion_note"] = "本封装的 Fun-CosyVoice3 适配器支持短段 emotion；上游通用 index-tts 提示不适用于本地漫剧模式。"
        brief["creative_requirements"] = [
            "故事文案及配音时长在预排前已确定；此简报用于复核声画、原声完整性和窗口，不作为写稿起点",
            "不逐镜复述，不翻译或解释必保原声台词；该台词交给原声，旁白只补因果、反差或一句有依据的调侃",
            "先核人物称呼、事件和伏笔兑现，再删空话、重复句式并调整笑点与停顿",
            "区分原片人物情绪与解说员 emotion；严肃片段不硬加吐槽",
            "全片保持单一主底色 emotion（默认 calm_explain），有证据的荒唐反差可短促调侃；严禁逐句换情绪，仅在高潮转折处允许至多 1–2 次轻量切换",
            "按所选底色模式的真实语速写足连贯词句，保持相对偏快节奏，段间仅留 100–250ms 呼吸间隔，不留无声大空档；单段不超过18秒",
        ]
    brief_path = work / "agent_brief_narration.json"
    atomic_write_json(brief_path, brief)
    return brief_path
