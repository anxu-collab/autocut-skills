#!/usr/bin/env python
"""Step 2: Series title & AI cover workflow (100% Agent-provided LLM title + Agent-provided image model)."""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import List

SCRIPTS_DIR = Path(__file__).resolve().parent
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

from lib import cover_engine, series_store
from lib.runtime import default_delivery_dir, job_id_for, load_config, print_json_result, read_json


def _resolve_paths(args):
    source_dir = Path(args.input_dir).expanduser().resolve()
    work_root = Path(args.work_root).expanduser().resolve()
    job_id = (getattr(args, "job_id", "") or "").strip() or job_id_for(source_dir)
    work_dir = work_root / job_id
    series_root = Path(args.series_root).expanduser().resolve() if getattr(args, "series_root", "") else (work_root / "_series")
    return source_dir, work_root, work_dir, series_root, job_id


def cmd_inspect(args) -> int:
    source_dir, _, work_dir, series_root, job_id = _resolve_paths(args)
    info = series_store.inspect(series_root, source_dir)
    print_json_result({
        "status": "ok" if info["gate_ok"] else "needs_agent_decision",
        "step": "step2_title_cover",
        "action": "inspect",
        "job_id": job_id,
        "work_dir": str(work_dir),
        "series_root": str(series_root),
        "available_genres": sorted(cover_engine.GENRES.keys()),
        "available_mediums": sorted(cover_engine.MEDIUMS.keys()),
        **info,
    })
    return 0


def cmd_commit_title(args) -> int:
    source_dir, work_root, work_dir, series_root, job_id = _resolve_paths(args)
    candidates: List[str] = []
    if args.candidates_json:
        raw = json.loads(args.candidates_json)
        if not isinstance(raw, list):
            raise ValueError("--candidates-json must be a JSON list of strings")
        candidates = [str(x) for x in raw]
    elif args.candidates:
        candidates = list(args.candidates)

    info = series_store.commit_title(
        series_root,
        source_dir,
        chosen_title=args.title,
        candidates=candidates or [args.title],
        cover_style=args.cover_style,
        evidence=args.evidence or "",
        method=args.method,
        job_id=job_id,
        work_dir=work_dir,
        allow_same_as_original=bool(args.allow_same_as_original),
    )
    print_json_result({
        "status": "ok",
        "step": "step2_title_cover",
        "action": "commit-title",
        "job_id": job_id,
        "work_dir": str(work_dir),
        "delivery_dir": str(default_delivery_dir(work_root, work_dir, info, source_dir)),
        "next_action": "prepare-cover" if not info["cover_ready"] else "step3_plan",
        **info,
    })
    return 0


def cmd_prepare_cover(args) -> int:
    cfg = load_config(args.config, models_dir=args.models_dir)
    source_dir, _, work_dir, series_root, job_id = _resolve_paths(args)
    info = series_store.inspect(series_root, source_dir)
    if not info["valid"] or not info["title"]:
        raise RuntimeError("No committed series title found; run 'commit-title' first")

    cover_cfg = dict((cfg.get("story") or {}).get("cover") or {})
    if args.prompt:
        cover_cfg["prompt"] = args.prompt
    if args.size:
        cover_cfg["size"] = args.size
    if args.canvas:
        cover_cfg["canvas"] = args.canvas
    if args.title_position:
        cover_cfg["title_position"] = args.title_position
    if args.medium:
        cover_cfg["medium"] = args.medium
    if args.min_deviation is not None:
        cover_cfg["min_deviation"] = args.min_deviation

    style = args.style or "auto"
    if style == "auto":
        style = info.get("cover_style_suggestion") or cover_engine.DEFAULT_GENRE
        style_source = "title_suggestion" if info.get("cover_style_suggestion") else "default"
    else:
        style_source = "explicit"
    cover_cfg["style"] = style

    if args.reference:
        ref_path = Path(args.reference).expanduser().resolve()
        ref_source = "user"
    else:
        # Prefer first video from sources.json if Step 1 already ran
        sources = read_json(work_dir / "timeline" / "sources.json") or {}
        ep0_video = None
        if sources.get("episodes"):
            ep0_video = Path(sources["episodes"][0]["video"])
        ref_path = cover_engine.extract_reference(
            source_dir, work_dir, ffmpeg=cfg["env"]["ffmpeg"],
            video_path=ep0_video, ss_sec=float(args.extract_sec),
        )
        ref_source = "auto_extracted_frame"

    brief = cover_engine.prepare_cover_brief(
        title=info["title"],
        reference=ref_path,
        work_dir=work_dir,
        cover_cfg=cover_cfg,
        title_revision=info["title_revision"],
        reference_source=ref_source,
        style_source=style_source,
        regenerate=bool(args.regenerate),
    )
    print_json_result({
        "status": "needs_agent_image_generation",
        "step": "step2_title_cover",
        "action": "prepare-cover",
        "job_id": job_id,
        "instructions": (
            "Generate a vertical 9:16 cover image using the host Agent's image generation tool/model "
            "with reference image `reference` and prompt `prompt`. Then call `step2_title_cover.py commit-cover` "
            "with `--brief <brief_path> --image <generated_image_path>` for local layout_v2 deviation validation."
        ),
        **brief,
    })
    return 0


def cmd_commit_cover(args) -> int:
    source_dir, work_root, work_dir, series_root, job_id = _resolve_paths(args)
    brief_path = Path(args.brief).expanduser().resolve()
    brief = read_json(brief_path)
    if not brief or brief.get("schema") != "cover_brief_v1":
        raise RuntimeError(f"Invalid cover brief file: {brief_path}")

    series_info = series_store.inspect(series_root, source_dir)
    out_dir = (
        Path(args.delivery_dir).expanduser().resolve()
        if args.delivery_dir
        else default_delivery_dir(work_root, work_dir, series_info, source_dir)
    )
    result = cover_engine.commit_agent_cover(
        generated_image=Path(args.image).expanduser().resolve(),
        brief=brief,
        output_dir=out_dir,
        agent_model=args.agent_model,
        attempt=int(args.attempt),
        used_stronger_prompt=bool(args.used_stronger_prompt),
    )
    if not result["accepted"]:
        print_json_result({
            "status": "rejected_low_deviation",
            "step": "step2_title_cover",
            "action": "commit-cover",
            "job_id": job_id,
            "message": (
                f"Cover deviation {result['deviation']:.3f} < required {result['min_deviation']:.3f}. "
                "Regenerate the cover using `stronger_prompt` with the Agent's image model and re-run `commit-cover --used-stronger-prompt`."
            ),
            **result,
        })
        return 2

    adopted = series_store.adopt_cover(
        series_root, source_dir, Path(result["cover"]),
        job_id=job_id, delivery_dir=out_dir,
    )
    print_json_result({
        "status": "ok",
        "step": "step2_title_cover",
        "action": "commit-cover",
        "job_id": job_id,
        "cover_result": result,
        "series": adopted,
    })
    return 0


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="Step 2: Agent-driven series title and cover management.")
    sub = parser.add_subparsers(dest="command", required=True)

    def add_common(p):
        p.add_argument("--input-dir", required=True, help="Source drama directory")
        p.add_argument("--work-root", required=True, help="Workspace root directory")
        p.add_argument("--job-id", default="", help="Optional job_id")
        p.add_argument("--series-root", default="", help="Optional shared series registry root (default: <work-root>/_series)")

    p_ins = sub.add_parser("inspect", help="Inspect current title/cover gate status")
    add_common(p_ins)
    p_ins.set_defaults(func=cmd_inspect)

    p_title = sub.add_parser("commit-title", help="Validate and commit Agent-generated or manual title")
    add_common(p_title)
    p_title.add_argument("--title", required=True, help="Chosen formal title (1-40 chars, single line)")
    p_title.add_argument("--candidates", nargs="*", default=None, help="Candidate titles proposed by Agent")
    p_title.add_argument("--candidates-json", default="", help="JSON array string of candidate titles")
    p_title.add_argument("--cover-style", default="neutral", choices=sorted(cover_engine.GENRES.keys()))
    p_title.add_argument("--evidence", default="", help="Optional plot evidence text used for title generation")
    p_title.add_argument("--method", default="agent", choices=("agent", "manual", "directory"))
    p_title.add_argument("--allow-same-as-original", action="store_true")
    p_title.set_defaults(func=cmd_commit_title)

    p_prep = sub.add_parser("prepare-cover", help="Extract reference frame and build Agent image-gen prompt brief")
    add_common(p_prep)
    p_prep.add_argument("--reference", default="", help="Optional user reference image; auto-extracts from ep 1 if omitted")
    p_prep.add_argument("--extract-sec", type=float, default=2.0, help="Timestamp in seconds for auto frame extraction")
    p_prep.add_argument("--style", default="auto", choices=("auto", *sorted(cover_engine.GENRES.keys())))
    p_prep.add_argument("--medium", default="", choices=("", *sorted(cover_engine.MEDIUMS.keys())))
    p_prep.add_argument("--title-position", default="", choices=("", "top", "bottom"))
    p_prep.add_argument("--size", default="", help="Generation size hint (default from config: 1440x2560)")
    p_prep.add_argument("--canvas", default="", help="Final fitted canvas (default: 1080x1920)")
    p_prep.add_argument("--min-deviation", type=float, default=None, help="Minimum layout_v2 deviation (default: 0.5)")
    p_prep.add_argument("--prompt", default="", help="Optional custom base English prompt")
    p_prep.add_argument("--regenerate", action="store_true")
    p_prep.add_argument("--config", default=None)
    p_prep.add_argument("--models-dir", default=None)
    p_prep.set_defaults(func=cmd_prepare_cover)

    p_com = sub.add_parser("commit-cover", help="Validate Agent-generated cover via layout_v2 deviation and adopt")
    add_common(p_com)
    p_com.add_argument("--brief", required=True, help="Path to cover_brief_<id>.json from prepare-cover")
    p_com.add_argument("--image", required=True, help="Path to raw image generated by Agent's image model")
    p_com.add_argument("--delivery-dir", default="", help="Delivery directory (default: <work_dir>/delivery)")
    p_com.add_argument("--agent-model", default="agent-image-model", help="Name of Agent image model used")
    p_com.add_argument("--attempt", type=int, default=1)
    p_com.add_argument("--used-stronger-prompt", action="store_true")
    p_com.set_defaults(func=cmd_commit_cover)

    args = parser.parse_args(argv)
    return args.func(args)


if __name__ == "__main__":
    raise SystemExit(main())
