#!/usr/bin/env python
"""Step 3: Candidate ASR brief -> Agent opening episode selection -> playback_dp_v2 whole-episode plan.json."""
from __future__ import annotations

import argparse
import os
import subprocess
import sys
from pathlib import Path
from typing import Any, Dict, List

SCRIPTS_DIR = Path(__file__).resolve().parent
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

from lib import asr_engine, planning, series_store
from lib.runtime import atomic_write_json, job_id_for, load_config, print_json_result, read_json, sha256


def _extract_candidate_wav(ffmpeg: str, video: Path, out_wav: Path, sample_rate: int = 44100) -> Path:
    out_wav.parent.mkdir(parents=True, exist_ok=True)
    marker = out_wav.with_suffix(".sha.json")
    vsha = sha256(video)
    if out_wav.is_file() and marker.is_file():
        saved = read_json(marker) or {}
        if saved.get("video_sha256") == vsha and saved.get("sample_rate") == sample_rate:
            return out_wav
    part = out_wav.with_suffix(".part.wav")
    part.unlink(missing_ok=True)
    subprocess.run(
        [ffmpeg, "-hide_banner", "-loglevel", "error", "-y", "-nostdin",
         "-i", str(video), "-vn", "-ac", "2", "-ar", str(sample_rate), "-c:a", "pcm_s16le", str(part)],
        check=True,
    )
    os.replace(part, out_wav)
    atomic_write_json(marker, {"video": str(video), "video_sha256": vsha, "sample_rate": sample_rate})
    return out_wav


def _parse_candidates(raw: str, cfg: Dict[str, Any], available_eps: List[int]) -> List[int]:
    if raw and raw.strip():
        cands = sorted(set(int(x.strip()) for x in raw.split(",") if x.strip()))
    else:
        cfg_cands = ((cfg.get("input") or {}).get("episodes") or {}).get("opening_candidates")
        cands = sorted(set(int(x) for x in (cfg_cands or [3, 4, 5, 6])))
    if not cands or any(c <= 0 for c in cands):
        raise ValueError("opening_candidates must be positive integers")
    missing = sorted(set(cands) - set(available_eps))
    if missing:
        raise ValueError(f"Opening candidates {missing} are not present in sources.json (available: {available_eps[:10]}...)")
    return cands


def cmd_prepare_opening(args) -> int:
    cfg = load_config(args.config, models_dir=args.models_dir)
    source_dir = Path(args.input_dir).expanduser().resolve()
    work_root = Path(args.work_root).expanduser().resolve()
    job_id = args.job_id.strip() or job_id_for(source_dir)
    work_dir = work_root / job_id

    sources = read_json(work_dir / "timeline" / "sources.json")
    if not sources:
        raise RuntimeError(f"Missing sources.json in {work_dir / 'timeline'}; run step1_probe.py first")

    available = [int(e["episode"]) for e in sources["episodes"]]
    candidates = _parse_candidates(args.candidates, cfg, available)
    by_num = {int(e["episode"]): e for e in sources["episodes"]}

    planning_dir = work_dir / "local_planning"
    ffmpeg = cfg["env"]["ffmpeg"]
    sample_rate = int(((cfg.get("story") or {}).get("separate") or {}).get("sample_rate", 44100))

    asr_batch = []
    for ep in candidates:
        video = Path(by_num[ep]["video"])
        wav_path = planning_dir / f"ep_{ep:03d}" / "audio" / "original.wav"
        _extract_candidate_wav(ffmpeg, video, wav_path, sample_rate)
        asr_batch.append((ep, wav_path, planning_dir / f"ep_{ep:03d}" / "asr"))

    asr_engine.run_asr_batch(asr_batch, cfg, log_dir=work_dir / "logs", tag="step3_opening_asr")
    evidence, fingerprint, scripts = planning.build_opening_evidence(planning_dir, sources, candidates)

    brief_md_lines = [
        "# 开头候选集台词简报（Opening Selection Brief）",
        "",
        f"- 候选集：`{candidates}`",
        f"- 证据指纹：`{fingerprint}`",
        "- 选片目标：选出一集作为新片的第一个整集（从 00:00 完整播放）。开头要有钩子、冲突清楚，观众不需要前情也能看懂并想往下看。",
        "",
    ]
    for ep in candidates:
        dur = float(by_num[ep]["duration_sec"])
        brief_md_lines.append(f"## 第 {ep} 集台词（时长 {dur:.1f}s，字幕 {len(evidence[ep])} 条）")
        brief_md_lines.append("")
        brief_md_lines.append(scripts[ep])
        brief_md_lines.append("")

    brief_md_path = planning_dir / "opening_brief.md"
    brief_md_path.parent.mkdir(parents=True, exist_ok=True)
    brief_md_path.write_text("\n".join(brief_md_lines), encoding="utf8")

    brief_json_path = planning_dir / "opening_brief.json"
    atomic_write_json(brief_json_path, {
        "schema": "opening_brief_v1",
        "job_id": job_id,
        "candidates": candidates,
        "evidence_sha256": fingerprint,
        "scripts": {str(k): v for k, v in scripts.items()},
        "durations_sec": {str(ep): float(by_num[ep]["duration_sec"]) for ep in candidates},
    })

    print_json_result({
        "status": "needs_agent_decision",
        "step": "step3_plan",
        "action": "prepare-opening",
        "job_id": job_id,
        "candidates": candidates,
        "evidence_sha256": fingerprint,
        "brief_md_path": str(brief_md_path.resolve()),
        "brief_json_path": str(brief_json_path.resolve()),
        "instructions": (
            "Read `brief_md_path`, choose the best opening episode from `candidates`, "
            "and run `step3_plan.py commit-opening --episode <N> --reason \"...\"`."
        ),
    })
    return 0


def cmd_commit_opening(args) -> int:
    cfg = load_config(args.config, models_dir=args.models_dir)
    source_dir = Path(args.input_dir).expanduser().resolve()
    work_root = Path(args.work_root).expanduser().resolve()
    job_id = args.job_id.strip() or job_id_for(source_dir)
    work_dir = work_root / job_id

    if args.min_playback_sec is not None:
        cfg["story"]["cut"]["min_playback_sec"] = float(args.min_playback_sec)
    if args.max_playback_sec is not None:
        cfg["story"]["cut"]["max_playback_sec"] = float(args.max_playback_sec)
    if args.playback_speed is not None:
        cfg["story"]["draft"]["playback_speed"] = planning.check_speed(args.playback_speed)
    if args.picture_scale is not None:
        cfg["story"]["draft"]["picture_scale"] = planning.check_scale(args.picture_scale)
    if args.no_first_continuation:
        cfg["story"]["newfilm"]["first_clip"]["allow_continuation"] = False

    sources = read_json(work_dir / "timeline" / "sources.json")
    if not sources:
        raise RuntimeError(f"Missing sources.json in {work_dir / 'timeline'}; run step1_probe.py first")

    if not args.skip_series_gate:
        series_root = Path(args.series_root).expanduser().resolve() if args.series_root else (work_root / "_series")
        info = series_store.inspect(series_root, source_dir)
        if not info["gate_ok"]:
            raise RuntimeError(f"Step 2 gate not passed ({info['need']}: {info['reason']}). Complete Step 2 first or pass --skip-series-gate.")

    available = [int(e["episode"]) for e in sources["episodes"]]
    planning_dir = work_dir / "local_planning"
    candidates_raw = args.candidates
    if not (candidates_raw and candidates_raw.strip()):
        saved_brief = read_json(planning_dir / "opening_brief.json")
        saved_cands = (saved_brief or {}).get("candidates") if isinstance(saved_brief, dict) else None
        if isinstance(saved_cands, list) and saved_cands:
            candidates_raw = ",".join(str(int(x)) for x in saved_cands)
    candidates = _parse_candidates(candidates_raw, cfg, available)

    if args.manual_without_asr:
        ep = int(args.episode)
        if ep not in available:
            raise ValueError(f"Episode {ep} not found in sources.json")
        selection = {
            "episode": ep,
            "start_sec": 0.0,
            "reason": str(args.reason or "manual selection").strip(),
            "basis": "manual",
            "status": "candidate_requires_review",
            "model": "agent",
        }
    else:
        selection = planning.commit_opening_selection(
            planning_dir, sources,
            candidates=candidates,
            episode=int(args.episode),
            reason=args.reason,
        )

    plan_doc = planning.build_plan_document(
        cfg=cfg,
        sources=sources,
        selection=selection,
        source_dir=source_dir,
        job_id=job_id,
        candidates=candidates,
        output_offset=int(args.output_offset),
    )
    plan_path = work_dir / "timeline" / "plan.json"
    atomic_write_json(plan_path, plan_doc)

    summary_rows = [{
        "id": o["id"],
        "episodes": [c["episode"] for c in o["clips"]],
        "episode_count": o["episode_count"],
        "source_sec": o["duration_sec"],
        "playback_sec": o["playback_sec"],
        "needs_review": o["needs_review"],
    } for o in plan_doc["outputs"]]

    print_json_result({
        "status": "ok",
        "step": "step3_plan",
        "action": "commit-opening",
        "job_id": job_id,
        "plan_path": str(plan_path.resolve()),
        "opening": selection,
        "playback_speed": plan_doc["playback_speed"],
        "picture_scale": plan_doc["run_params"]["picture_scale"],
        "grouping_relaxed": plan_doc["grouping_relaxed"],
        "output_count": len(plan_doc["outputs"]),
        "excluded_before_opening": plan_doc["excluded_before_opening"],
        "outputs_summary": summary_rows,
    })
    return 0


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="Step 3: Agent opening selection and whole-episode DP planning.")
    sub = parser.add_subparsers(dest="command", required=True)

    def add_common(p):
        p.add_argument("--input-dir", required=True, help="Source drama directory")
        p.add_argument("--work-root", required=True, help="Workspace root directory")
        p.add_argument("--job-id", default="", help="Optional job_id")
        p.add_argument("--candidates", default="", help="Comma-separated opening candidate episodes (default: 3,4,5,6)")
        p.add_argument("--config", default=None)
        p.add_argument("--models-dir", default=None)

    p_prep = sub.add_parser("prepare-opening", help="Run local Whisper ASR on candidates and emit opening brief for Agent")
    add_common(p_prep)
    p_prep.set_defaults(func=cmd_prepare_opening)

    p_com = sub.add_parser("commit-opening", help="Commit Agent's opening choice and generate timeline/plan.json")
    add_common(p_com)
    p_com.add_argument("--episode", type=int, required=True, help="Chosen opening episode number")
    p_com.add_argument("--reason", required=True, help="One-sentence reason for choosing this opening episode")
    p_com.add_argument("--min-playback-sec", type=float, default=None)
    p_com.add_argument("--max-playback-sec", type=float, default=None)
    p_com.add_argument("--playback-speed", type=float, default=None)
    p_com.add_argument("--picture-scale", type=float, default=None)
    p_com.add_argument("--no-first-continuation", action="store_true")
    p_com.add_argument("--output-offset", type=int, default=0)
    p_com.add_argument("--series-root", default="")
    p_com.add_argument("--skip-series-gate", action="store_true")
    p_com.add_argument("--manual-without-asr", action="store_true",
                       help="Skip candidate ASR evidence verification when manually specifying opening episode")
    p_com.set_defaults(func=cmd_commit_opening)

    args = parser.parse_args(argv)
    return args.func(args)


if __name__ == "__main__":
    raise SystemExit(main())
