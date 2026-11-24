#!/usr/bin/env python
"""Step 1: Discover episode videos, probe specs via ffprobe, select majority even canvas -> sources.json."""
from __future__ import annotations

import argparse
import json
import sys
from fractions import Fraction
from pathlib import Path
from typing import Any, Dict, List

SCRIPTS_DIR = Path(__file__).resolve().parent
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

from lib.runtime import (
    atomic_write_json,
    discover_episodes,
    ffprobe_json,
    job_id_for,
    load_config,
    print_json_result,
    select_canvas,
    series_code_for,
    sha256,
    stamp,
)


def parse_episode_list(raw: str) -> List[int] | None:
    text = str(raw or "").strip()
    if not text:
        return None
    nums = sorted(set(int(part.strip()) for part in text.split(",") if part.strip()))
    if not nums or min(nums) < 1:
        raise ValueError("--episodes must be comma-separated positive integers")
    return nums


def probe_episodes(source_dir: Path, work_dir: Path, cfg: Dict[str, Any],
                   *, pattern: str = "*.mp4", start: int = 0, end: int = 0,
                   selected: List[int] | None = None) -> Dict[str, Any]:
    target = work_dir / "timeline" / "sources.json"
    previous: Dict[str, Dict[str, Any]] = {}
    if target.is_file():
        for item in json.loads(target.read_text(encoding="utf8")).get("episodes") or []:
            previous[str(item["video"])] = item

    ffprobe = cfg["env"]["ffprobe"]
    episodes: List[Dict[str, Any]] = []
    for number, path in discover_episodes(source_dir, pattern=pattern, start=start, end=end, selected=selected):
        stat = path.stat()
        cached = previous.get(str(path))
        if cached and cached.get("episode") == number:
            if cached.get("size") == stat.st_size and cached.get("mtime") == stat.st_mtime:
                episodes.append(cached)
                continue
            source_sha = sha256(path)
            if cached.get("sha256") == source_sha:
                cached["size"] = stat.st_size
                cached["mtime"] = stat.st_mtime
                episodes.append(cached)
                continue
        else:
            source_sha = sha256(path)

        info = ffprobe_json(path, ffprobe)
        video = next((s for s in info.get("streams") or [] if s.get("codec_type") == "video"), None)
        if not video:
            raise RuntimeError(f"Video stream missing in {path}")
        fps = round(float(Fraction(video.get("r_frame_rate") or "0/1")), 6)
        episodes.append({
            "episode": number,
            "video": str(path),
            "size": stat.st_size,
            "mtime": stat.st_mtime,
            "sha256": source_sha,
            "duration_sec": float(video.get("duration") or info["format"]["duration"]),
            "width": int(video["width"]),
            "height": int(video["height"]),
            "fps": fps,
        })

    canvas = select_canvas(episodes)
    spec_groups: Dict[str, List[int]] = {}
    for ep in episodes:
        key = f"{ep['width']}x{ep['height']}@{ep['fps']}"
        spec_groups.setdefault(key, []).append(ep["episode"])

    payload = stamp({
        "source_dir": str(source_dir.resolve()),
        "episodes": episodes,
        "canvas": canvas,
        "total_sec": round(sum(e["duration_sec"] for e in episodes), 6),
        "spec_groups": spec_groups,
    }, source_dir)
    atomic_write_json(target, payload)
    return {"sources_path": str(target.resolve()), "payload": payload}


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="Step 1: Probe episode videos and determine target canvas.")
    parser.add_argument("--input-dir", required=True, help="Directory containing episode videos")
    parser.add_argument("--work-root", required=True, help="Root workspace directory (e.g. ./autocut_work)")
    parser.add_argument("--job-id", default="", help="Optional job_id; auto-derived from input-dir if omitted")
    parser.add_argument("--pattern", default="*.mp4", help="Video filename glob pattern (default: *.mp4)")
    parser.add_argument("--episodes", default="", help="Optional comma-separated episode numbers")
    parser.add_argument("--start", type=int, default=0, help="Optional start episode number")
    parser.add_argument("--end", type=int, default=0, help="Optional end episode number")
    parser.add_argument("--config", default=None, help="Optional YAML config file")
    parser.add_argument("--models-dir", default=None, help="Optional local models directory")
    args = parser.parse_args(argv)

    cfg = load_config(args.config, models_dir=args.models_dir)
    source_dir = Path(args.input_dir).expanduser().resolve()
    job_id = args.job_id.strip() or job_id_for(source_dir)
    work_dir = (Path(args.work_root).expanduser().resolve() / job_id)
    selected = parse_episode_list(args.episodes)

    result = probe_episodes(
        source_dir, work_dir, cfg,
        pattern=args.pattern, start=args.start, end=args.end, selected=selected,
    )
    payload = result["payload"]
    print_json_result({
        "status": "ok",
        "step": "step1_probe",
        "job_id": job_id,
        "series_code": series_code_for(source_dir),
        "source_dir": str(source_dir),
        "work_dir": str(work_dir),
        "sources_path": result["sources_path"],
        "episode_count": len(payload["episodes"]),
        "episode_numbers": [e["episode"] for e in payload["episodes"]],
        "total_sec": payload["total_sec"],
        "canvas": payload["canvas"],
        "mixed_specs": len(payload["spec_groups"]) > 1,
        "spec_groups": payload["spec_groups"],
    })
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
