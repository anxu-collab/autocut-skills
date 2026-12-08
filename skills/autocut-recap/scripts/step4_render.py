#!/usr/bin/env python
"""Step 4: render the locked timeline into one MP4 and its matching SRT.

The authoritative input is revisions/rNNNN/timeline.yaml (status: locked). This step
never re-runs TTS, analysis, shot solving or content review. It renders the same plan
at the formal output resolution, burns the canonical final_cues and exports the SRT
from that exact cue list into revisions/rNNNN/delivery/.
"""
from __future__ import annotations

import argparse
import subprocess
import sys
from pathlib import Path
from typing import Any, Dict, List, Sequence, Tuple

SCRIPTS_DIR = Path(__file__).resolve().parent
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

from lib.authoring import load_authoring
from lib.fp import canonical_json_sha256
from lib.render_graph import build_render_graph, write_filter_script
from lib.runtime import (
    atomic_write_json,
    now_iso,
    print_json_result,
    read_json,
    safe_relative_path,
    sha256,
)
from lib.task_state import (
    current_revision_path,
    load_task_state,
    read_yaml,
    record_error,
    save_task_state,
    set_stage,
    task_lock,
)
import step2_cut


# ---------------------------------------------------------------------------
# Locked-plan validation
# ---------------------------------------------------------------------------

def validate_locked_plan(
    state: Dict[str, Any], work_dir: Path, revision_dir: Path
) -> Tuple[Dict[str, Any], Dict[str, Any], Dict[str, Any]]:
    """Reject any timeline whose lock, inputs or Agent review no longer match."""
    timeline_path = revision_dir / "timeline.yaml"
    timeline = read_yaml(timeline_path)
    if not timeline:
        raise FileNotFoundError(f"缺少锁定时间轴：{timeline_path}")
    if timeline.get("status") != "locked":
        raise ValueError(f"timeline.yaml 状态为 {timeline.get('status')!r}，不是 locked")

    lock_fp = str(((timeline.get("lock") or {}).get("plan_fingerprint") or ""))
    recomputed = canonical_json_sha256(step2_cut.strip_plan_exclusions(timeline))
    if not lock_fp or lock_fp != recomputed:
        raise ValueError(f"PLAN_FP 不一致：lock={lock_fp} recomputed={recomputed}")

    inputs = timeline.get("inputs") or {}
    authoring_path = revision_dir / "authoring.yaml"
    materials_path = work_dir.parent / "materials.yaml"
    authoring, errors = load_authoring(authoring_path, materials_path=materials_path)
    if errors or authoring is None:
        raise ValueError("authoring.yaml 校验失败：" + "; ".join(errors or ["无法加载"]))
    materials = read_yaml(materials_path) or {}

    if canonical_json_sha256(authoring) != inputs.get("authoring_fingerprint"):
        raise ValueError("authoring.yaml 已变化，与锁定时间轴不一致")
    identity = step2_cut.validate_material_identity(state, authoring, materials, series_dir=work_dir.parent)
    if identity["fingerprint"] != inputs.get("selected_materials_fingerprint"):
        raise ValueError("本期素材集合已变化，与锁定时间轴不一致")
    runtime_fp = str(((state.get("runtime_snapshot") or {}).get("fingerprint") or ""))
    if runtime_fp != inputs.get("runtime_fingerprint"):
        raise ValueError("runtime_snapshot 已变化，与锁定时间轴不一致")
    rules_fp = canonical_json_sha256(state.get("rules_snapshot") or {})
    if rules_fp != inputs.get("rules_fingerprint"):
        raise ValueError("rules_snapshot 已变化，与锁定时间轴不一致")

    review = ((timeline.get("preview") or {}).get("content_review") or {})
    if review.get("status") != "passed":
        raise ValueError("Agent 内容复核尚未通过，不能正式渲染")
    if review.get("reviewed_plan_fingerprint") != lock_fp:
        raise ValueError("Agent 复核的 PLAN_FP 与当前锁定时间轴不一致")
    return timeline, authoring, materials


# ---------------------------------------------------------------------------
# Subtitle serialization
# ---------------------------------------------------------------------------

def srt_time(seconds: float) -> str:
    millis = max(0, int(round(float(seconds) * 1000)))
    hours, millis = divmod(millis, 3600000)
    minutes, millis = divmod(millis, 60000)
    secs, millis = divmod(millis, 1000)
    return f"{hours:02d}:{minutes:02d}:{secs:02d},{millis:03d}"


def srt_time_to_seconds(value: str) -> float:
    hours, minutes, rest = value.split(":", 2)
    secs, millis = rest.split(",", 1)
    return int(hours) * 3600 + int(minutes) * 60 + int(secs) + int(millis) / 1000.0


def subtitle_cues_payload(cues: Sequence[Dict[str, Any]]) -> List[Dict[str, Any]]:
    payload: List[Dict[str, Any]] = []
    for cue in cues:
        start, end = cue["output_range_sec"]
        payload.append({
            "start": round(float(start), 3),
            "end": round(float(end), 3),
            "text": str(cue.get("text") or ""),
        })
    return payload


def write_srt(cues: Sequence[Dict[str, Any]], path: Path) -> Path:
    lines: List[str] = []
    for index, cue in enumerate(subtitle_cues_payload(cues), 1):
        if cue["end"] <= cue["start"]:
            continue
        lines.extend([
            str(index),
            f"{srt_time(cue['start'])} --> {srt_time(cue['end'])}",
            cue["text"],
            "",
        ])
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return path


def parse_srt(path: Path) -> List[Dict[str, Any]]:
    """Parse an SRT into the same payload used by subtitle_cues_payload()."""
    text = Path(path).read_text(encoding="utf-8-sig").replace("\r\n", "\n").replace("\r", "\n")
    blocks = [block.strip("\n") for block in text.split("\n\n") if block.strip()]
    cues: List[Dict[str, Any]] = []
    for block in blocks:
        lines = block.split("\n")
        time_index = next((i for i, line in enumerate(lines) if " --> " in line), None)
        if time_index is None:
            continue
        left, right = lines[time_index].split(" --> ", 1)
        try:
            start = srt_time_to_seconds(left.strip())
            end = srt_time_to_seconds(right.strip())
        except (ValueError, TypeError):
            continue
        body = "\n".join(lines[time_index + 1:]).strip()
        cues.append({"start": round(start, 4), "end": round(end, 4), "text": body})
    return cues


# ---------------------------------------------------------------------------
# Formal rendering
# ---------------------------------------------------------------------------


def prepare_formal(
    *, timeline: Dict[str, Any], revision_dir: Path, series_dir: Path,
    cfg: Dict[str, Any], materials: Dict[str, Any],
) -> Dict[str, Any]:
    """Build the delivery graph and paths without encoding anything."""
    ffmpeg = str(cfg["env"].get("ffmpeg") or "ffmpeg")
    ffprobe = str(cfg["env"].get("ffprobe") or "ffprobe")
    output_cfg = timeline.get("output") or {}
    width = int(output_cfg.get("width") or 1080)
    height = int(output_cfg.get("height") or 1920)
    fps = int(output_cfg.get("fps") or 30)
    duration = float(output_cfg.get("duration_sec") or 0)
    if duration <= 0:
        raise ValueError("timeline.output.duration_sec 无效")
    revision = int(timeline.get("revision") or 1)
    delivery_dir = revision_dir / "delivery"
    delivery_dir.mkdir(parents=True, exist_ok=True)
    mp4 = delivery_dir / f"recap_{revision:03d}.mp4"
    srt = delivery_dir / f"recap_{revision:03d}.srt"
    burn = bool((cfg.get("rules_snapshot") or {}).get("output", {}).get("burn_subtitles", True))
    graph = build_render_graph(
        timeline=timeline, revision_dir=revision_dir, series_dir=series_dir,
        materials=materials, width=width, height=height, fps=fps, duration=duration,
        ffmpeg=ffmpeg, ffprobe=ffprobe,
        ass_path=delivery_dir / f"recap_{revision:03d}.ass" if burn else None,
        rules=cfg.get("rules_snapshot") or {},
    )
    return {
        "graph": graph, "mp4": mp4, "srt": srt, "timeline": timeline,
        "fps": fps, "duration": duration,
    }


def render_final(prepared: Dict[str, Any]) -> Tuple[Path, Path]:
    graph = prepared["graph"]
    mp4 = prepared["mp4"]
    srt = prepared["srt"]
    fps = int(prepared["fps"])
    duration = float(prepared["duration"])
    cues = prepared["timeline"].get("subtitles") or {}
    write_srt(cues.get("final_cues") or [], srt)
    filters_path = write_filter_script(graph["filters"], mp4.parent / f"{mp4.stem}.filters.txt")
    try:
        command = graph["command"] + [
            "-filter_complex_script", str(filters_path),
            "-map", "[vcat]", "-map", "[acat]",
            "-t", f"{duration:.6f}",
            "-c:v", "libx264", "-preset", "medium", "-crf", "18",
            "-pix_fmt", "yuv420p", "-r", str(fps),
            "-c:a", "aac", "-b:a", "192k", "-movflags", "+faststart",
            str(mp4),
        ]
        proc = subprocess.run(
            command, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=3600,
        )
    finally:
        filters_path.unlink(missing_ok=True)
    if proc.returncode != 0:
        raise RuntimeError(f"正式渲染失败：{(proc.stderr or '')[-2000:]}")
    if not mp4.is_file() or mp4.stat().st_size == 0:
        raise RuntimeError("正式渲染未生成非空 MP4")
    return mp4, srt


def _delivery_record(
    *, timeline: Dict[str, Any], work_dir: Path, revision_dir: Path,
    mp4: Path, srt: Path, graph_fingerprint: str,
) -> Dict[str, Any]:
    cues = subtitle_cues_payload((timeline.get("subtitles") or {}).get("final_cues") or [])
    return {
        "revision": int(timeline.get("revision") or 1),
        "plan_fingerprint": str(((timeline.get("lock") or {}).get("plan_fingerprint") or "")),
        "graph_fingerprint": graph_fingerprint,
        "mp4": safe_relative_path(mp4, work_dir),
        "srt": safe_relative_path(srt, work_dir),
        "status": "rendered",
        "duration_sec": float((timeline.get("output") or {}).get("duration_sec") or 0),
        "final_cues_fingerprint": str(((timeline.get("subtitles") or {}).get("fingerprint") or "")),
        "srt_cues_fingerprint": canonical_json_sha256({"cues": cues}),
        "mp4_sha256": sha256(mp4),
        "srt_sha256": sha256(srt),
        "rendered_at": now_iso(),
    }


def orchestrate(task_arg: str) -> Dict[str, Any]:
    task_path, work_dir, state, _data, revision_dir = step2_cut.resolve_paths(task_arg)
    cfg = step2_cut.config_from_snapshot(state)
    cfg["rules_snapshot"] = state.get("rules_snapshot") or {}
    timeline, _authoring, materials = validate_locked_plan(state, work_dir, revision_dir)
    plan_fp = str(((timeline.get("lock") or {}).get("plan_fingerprint") or ""))
    revision = int(timeline.get("revision") or 1)
    delivered_revision = int(state.get("last_valid_delivery_revision") or 0)
    if revision <= delivered_revision:
        raise ValueError(
            f"修订 r{revision:04d} 已交付（last_valid_delivery_revision={delivered_revision}），"
            "原地重渲会覆盖已交付文件；请先运行 step2_cut.py --new-revision 生成新修订"
        )
    previous = state.get("production") or {}
    prepared = prepare_formal(
        timeline=timeline, revision_dir=revision_dir, series_dir=work_dir.parent,
        cfg=cfg, materials=materials,
    )
    graph_fp = str(prepared["graph"].get("fingerprint") or "")
    mp4 = work_dir / str(previous.get("mp4") or "")
    srt = work_dir / str(previous.get("srt") or "")
    reusable = (
        previous.get("status") == "rendered"
        and previous.get("plan_fingerprint") == plan_fp
        and previous.get("graph_fingerprint") == graph_fp
        and mp4.is_file() and srt.is_file()
        and previous.get("mp4_sha256") == sha256(mp4)
        and previous.get("srt_sha256") == sha256(srt)
    )
    rendered = bool(reusable)
    with task_lock(work_dir):
        state = load_task_state(work_dir) or state
        set_stage(state, "step4", "running")
        save_task_state(state)
    try:
        if not reusable:
            mp4, srt = render_final(prepared)
            rendered = True
        production = _delivery_record(
            timeline=timeline, work_dir=work_dir, revision_dir=revision_dir,
            mp4=mp4, srt=srt, graph_fingerprint=graph_fp,
        )
        with task_lock(work_dir):
            state = load_task_state(work_dir) or state
            if state.get("status") != "completed":
                stages = state.setdefault("stages", {})
                third = stages.setdefault("step3", {})
                third["status"] = "completed"
                third["output_fingerprint"] = plan_fp
                third["finished_at"] = third.get("finished_at") or now_iso()
                set_stage(state, "step4", "completed")
                stages["step4"]["input_fingerprint"] = plan_fp
                stages["step4"]["output_fingerprint"] = canonical_json_sha256({
                    "mp4": production["mp4_sha256"], "srt": production["srt_sha256"],
                })
                state["status"] = "running"
                state["current_step"] = "step5"
                state["resume"] = {"step": "step5", "phase": "acceptance", "unit_id": None}
                state["last_error"] = None
                for rev in state.get("revisions") or []:
                    if rev.get("revision") == production["revision"]:
                        rev["status"] = "rendered"
            state["production"] = production
            save_task_state(state)
    except Exception as exc:
        with task_lock(work_dir):
            state = load_task_state(work_dir) or state
            set_stage(state, "step4", "failed")
            record_error(state, "render_failed", str(exc), status="failed")
        raise
    return {
        "status": "rendered",
        "step": "step4_render",
        "task": str(task_path),
        "timeline": str(revision_dir / "timeline.yaml"),
        "plan_fingerprint": plan_fp,
        "graph_fingerprint": graph_fp,
        "mp4": str(mp4.resolve()),
        "srt": str(srt.resolve()),
        "duration_sec": production["duration_sec"],
        "reused": reusable,
        "rendered": rendered,
    }


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--task", required=True, help="task.yaml or autocut_task.json (batch-1 dual write)")
    parser.add_argument("--config", default=None, help="Recorded only; execution uses task snapshot")
    args = parser.parse_args(argv)
    try:
        result = orchestrate(args.task)
    except Exception as exc:
        print_json_result({
            "status": "failed", "step": "step4_render", "error": str(exc), "task": args.task,
        })
        return 1
    print_json_result(result)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
