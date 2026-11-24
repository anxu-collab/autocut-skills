"""Standalone 8-track Chinese Shotcut MLT exporter for autocut-recap."""
from __future__ import annotations

import math
import shutil
import subprocess
import sys
import xml.etree.ElementTree as ET
from pathlib import Path
from uuid import uuid4

from lib.recap_core import original_gain
from lib.runtime import SCRIPTS_DIR, atomic_write_json, read_json, sanitize_title_dirname

SHOTCUT_GENERAL = SCRIPTS_DIR / "lib" / "shotcut_general.py"

CHINESE_TRACK_LABELS = {
    "picture": "解说画面",
    "original_background": "原片声音",
    "dialogue_protagonist": "解说旁白",
    "subtitle_protagonist_hidden": "旁白字幕",
    "subtitle_supporting_hidden": "原声字幕",
    "subtitle_auxiliary_hidden": "辅助字幕",
    "dialogue_supporting": "辅助声音",
    "dialogue_auxiliary": "备用声音",
}


def export_shotcut(work_dir: Path, title: str = "") -> Path:
    work = Path(work_dir).resolve()
    timeline = read_json(work / "timeline.json")
    if not timeline:
        raise FileNotFoundError(f"缺少 timeline.json：{work}")
    canvas = timeline["canvas"]
    total = float(timeline["duration"])
    subtitles = [
        seg for track in timeline["tracks"] if track["kind"] == "text"
        for seg in track["segments"]
    ]
    narration = [
        seg for track in timeline["tracks"] if track.get("role") == "narration"
        for seg in track["segments"]
    ]

    task_meta = read_json(work / "autocut_task.json") or {}
    safe_title = sanitize_title_dirname(title or task_meta.get("title") or "") or "recap"
    delivery = work / "shotcut" / f"{safe_title}-{uuid4().hex[:8]}"
    (delivery / "timeline").mkdir(parents=True)
    audio = delivery / "audio"
    audio.mkdir()

    for source, target in (
        (work / "edited_source.mp4", delivery / "picture.mp4"),
        (work / "narration.wav", audio / "shotcut_vocals.wav"),
    ):
        shutil.copyfile(source, target)

    ffmpeg = str(task_meta.get("ffmpeg") or "ffmpeg")
    edited_bgm = work / "edited_bgm.wav"
    ducked_vocals = work / "edited_source_vocals_ducked.wav"
    if edited_bgm.is_file() and ducked_vocals.is_file():
        # Combine intact BGM + smooth-ducked source vocals into shotcut_background.wav
        # so Shotcut's 原片声音 track preserves complete BGM + soft/open original vocals.
        command = [
            ffmpeg, "-nostdin", "-y", "-v", "error",
            "-i", str(edited_bgm), "-i", str(ducked_vocals),
            "-filter_complex", "[0:a]volume=0.85,aresample=48000[b];[1:a]aresample=48000[v];[b][v]amix=inputs=2:duration=longest:normalize=0[out]",
            "-map", "[out]", "-ar", "48000", "-ac", "2", str(audio / "shotcut_background.wav"),
        ]
    else:
        command = [
            ffmpeg, "-nostdin", "-v", "error", "-i", str(work / "edited_source.mp4"),
            "-vn", "-af", f"volume='{original_gain(work)}':eval=frame",
            "-ar", "48000", "-ac", "2", str(audio / "shotcut_background.wav"),
        ]
    subprocess.run(command, check=True)

    mapping = {
        "speed": 1.0,
        "total_target_sec": total,
        "segments": [{"target_start_sec": 0, "target_end_sec": total}],
        "cues": [
            {
                "index": index,
                "target_start_sec": cue["timeline_start"],
                "target_end_sec": cue["timeline_end"],
                "text": cue["text"],
                "track": "subtitle_protagonist_hidden",
            }
            for index, cue in enumerate(subtitles, 1)
        ],
    }
    assignments = {
        "intervals": [
            {
                "start_ms": math.floor(seg["timeline_start"] * 1000),
                "end_ms": math.ceil(seg["timeline_end"] * 1000),
                "track": "dialogue_protagonist",
            }
            for seg in narration
        ]
    }
    atomic_write_json(delivery / "timeline" / "timeline_map.json", mapping)
    atomic_write_json(delivery / "timeline" / "track_assignments.json", assignments)

    project = delivery / f"{safe_title}-解说.mlt"
    subprocess.run(
        [
            sys.executable,
            str(SHOTCUT_GENERAL),
            str(delivery),
            str(project),
            str(canvas["fps"]),
            str(canvas["width"]),
            str(canvas["height"]),
        ],
        check=True,
    )

    tree = ET.parse(project)
    tracks = tree.findall("playlist/property[@name='shotcut:name']")
    if len(tracks) != 8 or {track.text for track in tracks} != set(CHINESE_TRACK_LABELS):
        raise ValueError("Shotcut 解说工程 8 轨结构验证失败")
    for track in tracks:
        track.text = CHINESE_TRACK_LABELS[track.text]
    tree.write(project, encoding="utf-8", xml_declaration=True)
    ET.parse(project)
    atomic_write_json(work / "autocut_shotcut.json", {"project": str(project), "tracks": 8})
    return project
