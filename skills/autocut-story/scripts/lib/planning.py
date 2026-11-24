"""Step 3 planning: opening evidence fingerprint, Agent opening commitment, and playback_dp_v2 whole-episode DP."""
from __future__ import annotations

import hashlib
import json
import math
import os
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple

from lib.runtime import atomic_write_json, norm_dir, stamp
from lib.srt_io import parse_srt_file

PLAYBACK_CONTRACT = "playback_dp_v2"
RUN_PARAMS_SCHEMA = "run_params_v3"
PLAN_READY = "ready_requires_audio_review"
FIRST_CLIP_COMPLETE = "complete_first_episode"
SPEED_RANGE = (0.5, 2.0)
SCALE_RANGE = (1.0, 1.1)
EPS = 1e-6
OUTPUT_ID_WIDTH = 3
_OUT_OF_RANGE_WEIGHT = 1e6
DEFAULT_CANDIDATES = (3, 4, 5, 6)


def check_speed(value: Any) -> float:
    speed = float(value)
    if not math.isfinite(speed) or not SPEED_RANGE[0] <= speed <= SPEED_RANGE[1]:
        raise ValueError(f"playback_speed must be in {SPEED_RANGE[0]}..{SPEED_RANGE[1]} (got {value})")
    return speed


def check_scale(value: Any) -> float:
    scale = float(value)
    if not math.isfinite(scale) or not SCALE_RANGE[0] <= scale <= SCALE_RANGE[1]:
        raise ValueError(f"picture_scale must be in {SCALE_RANGE[0]}..{SCALE_RANGE[1]} (got {value})")
    return scale


def decoded_peak_limit(limiter: float) -> float:
    return float(limiter) + 0.02


def source_bounds(lo: float, hi: float, speed: float) -> Tuple[float, float]:
    return round(lo * speed, 6), round(hi * speed, 6)


def output_id(index: int) -> str:
    return f"{index:0{OUTPUT_ID_WIDTH}d}"


@dataclass(frozen=True)
class EpisodeInput:
    number: int
    duration_sec: float
    path: str = ""
    source_start_sec: float = 0.0


def build_timeline(episodes: Sequence[EpisodeInput]) -> Dict[str, Any]:
    if not episodes:
        raise ValueError("At least one episode is required")
    meta: List[Dict[str, Any]] = []
    cursor = 0.0
    for ep in episodes:
        if ep.duration_sec <= 0 or not 0 <= ep.source_start_sec < ep.duration_sec:
            raise ValueError(f"Episode {ep.number} has invalid duration: {ep.duration_sec}")
        usable = ep.duration_sec - ep.source_start_sec
        meta.append({
            "episode": ep.number,
            "path": ep.path,
            "duration_sec": round(ep.duration_sec, 6),
            "source_start_sec": round(ep.source_start_sec, 6),
            "usable_duration_sec": round(usable, 6),
            "global_start_sec": round(cursor, 6),
        })
        cursor += usable
    return {"episodes": meta, "total_sec": round(cursor, 6)}


def build_clips(meta: Sequence[Dict[str, Any]], start: float, end: float,
                speed: float) -> List[Dict[str, Any]]:
    rate = check_speed(speed)
    clips: List[Dict[str, Any]] = []
    for ep in meta:
        ep_start = ep["global_start_sec"]
        ep_end = ep_start + ep["usable_duration_sec"]
        a, b = max(start, ep_start), min(end, ep_end)
        if b - a <= EPS:
            continue
        clips.append({
            "episode": ep["episode"],
            "video": ep["path"],
            "episode_duration_sec": ep["duration_sec"],
            "source_in_sec": round(a - ep_start + ep["source_start_sec"], 6),
            "source_out_sec": round(b - ep_start + ep["source_start_sec"], 6),
            "duration_sec": round(b - a, 6),
            "target_start_sec": round((a - start) / rate, 6),
            "target_end_sec": round((b - start) / rate, 6),
            "speed": round(rate, 6),
        })
    return clips


def split_dp(durations: Sequence[float], k: int, mean: float, strict: bool,
             lo: float = 300.0, hi: float = 480.0, stable: bool = True) -> Optional[List[int]]:
    n = len(durations)
    prefix = [0.0]
    for d in durations:
        prefix.append(prefix[-1] + d)
    inf = float("inf")
    dp = [[inf] * (n + 1) for _ in range(k + 1)]
    paths: List[List[Optional[Tuple[int, ...]]]] = [[None] * (n + 1) for _ in range(k + 1)]
    dp[0][0], paths[0][0] = 0.0, (0,)
    for j in range(1, k + 1):
        for i in range(j, n + 1):
            for q in range(j - 1, i):
                if dp[j - 1][q] == inf:
                    continue
                seg = prefix[i] - prefix[q]
                tol = EPS if stable else 0.0
                if strict and not lo - tol <= seg <= hi + tol:
                    continue
                cost = dp[j - 1][q] + (seg - mean) ** 2
                path = paths[j - 1][q] + (i,)
                tied = stable and math.isclose(cost, dp[j][i], rel_tol=1e-12, abs_tol=1e-7)
                if (cost < dp[j][i] and not tied) or (tied and paths[j][i] is not None and path < paths[j][i]):
                    dp[j][i], paths[j][i] = cost, path
    return list(paths[k][n]) if paths[k][n] is not None else None


def _out_of_range(value: float, lo: float, hi: float) -> float:
    return max(0.0, lo - value, value - hi)


def _relaxed_split(durations: Sequence[float], k: int, lo: float, hi: float) -> Optional[List[int]]:
    n = len(durations)
    prefix = [0.0]
    for d in durations:
        prefix.append(prefix[-1] + d)
    mean = prefix[-1] / k
    inf = float("inf")
    dp = [[inf] * (n + 1) for _ in range(k + 1)]
    paths: List[List[Optional[Tuple[int, ...]]]] = [[None] * (n + 1) for _ in range(k + 1)]
    dp[0][0], paths[0][0] = 0.0, (0,)
    for j in range(1, k + 1):
        for i in range(j, n - (k - j) + 1):
            for q in range(j - 1, i):
                if dp[j - 1][q] == inf:
                    continue
                seg = prefix[i] - prefix[q]
                cost = dp[j - 1][q] + _OUT_OF_RANGE_WEIGHT * (_out_of_range(seg, lo, hi) ** 2) + (seg - mean) ** 2
                path = paths[j - 1][q] + (i,)
                tied = math.isclose(cost, dp[j][i], rel_tol=1e-12, abs_tol=1e-7)
                if (cost < dp[j][i] and not tied) or (tied and paths[j][i] is not None and path < paths[j][i]):
                    dp[j][i], paths[j][i] = cost, path
    return list(paths[k][n]) if paths[k][n] is not None else None


def balanced_partition(durations: Sequence[float], lo: float = 300.0, hi: float = 480.0) -> Optional[Dict[str, Any]]:
    durs = [float(x) for x in durations]
    if not durs or any(not math.isfinite(x) or x <= 0 for x in durs):
        raise ValueError("Episode durations must be finite positive numbers")
    if not all(math.isfinite(x) and x > 0 for x in (lo, hi)) or lo > hi:
        raise ValueError("Playback duration bounds must be finite positive numbers with lo <= hi")
    total, n = sum(durs), len(durs)
    best = None
    for k in range(max(1, math.ceil((total - EPS) / hi)), min(n, math.floor((total + EPS) / lo)) + 1):
        bounds = split_dp(durs, k, total / k, True, lo, hi, stable=True)
        if bounds is None:
            continue
        sums = [sum(durs[a:b]) for a, b in zip(bounds, bounds[1:])]
        variance = sum((s - total / k) ** 2 for s in sums) / k
        tied = best is not None and math.isclose(variance, best["variance"], rel_tol=1e-12, abs_tol=1e-7)
        if best is None or (variance < best["variance"] and not tied):
            best = {"bounds": bounds, "count": k, "mean_sec": total / k, "variance": variance}
    return best


def playback_partition(source_durations: Sequence[float], speed: float, lo: float, hi: float) -> Dict[str, Any]:
    """Group continuous whole episodes by playback seconds (source_sec / speed)."""
    rate = check_speed(speed)
    playback = [float(x) / rate for x in source_durations]
    strict = balanced_partition(playback, lo, hi)
    if strict is not None:
        return {**strict, "relaxed": False, "needs_review": []}
    total, n = sum(playback), len(playback)
    low_k = max(1, math.ceil((total - EPS) / hi) - 1)
    high_k = min(n, max(low_k, math.floor((total + EPS) / lo) + 1))
    best = None
    for k in range(low_k, high_k + 1):
        bounds = _relaxed_split(playback, k, lo, hi)
        if bounds is None:
            continue
        sums = [sum(playback[a:b]) for a, b in zip(bounds, bounds[1:])]
        excess = sum(_out_of_range(x, lo, hi) ** 2 for x in sums)
        variance = sum((x - total / k) ** 2 for x in sums) / k
        key = (round(excess, 6), round(variance, 6), k)
        if best is None or key < best[0]:
            best = (key, bounds, sums)
    _, bounds, sums = best
    return {
        "bounds": bounds,
        "count": len(sums),
        "mean_sec": total / len(sums),
        "variance": sum((x - total / len(sums)) ** 2 for x in sums) / len(sums),
        "relaxed": True,
        "needs_review": [i for i, x in enumerate(sums) if _out_of_range(x, lo, hi) > EPS],
    }


def source_identity(sources: Dict[str, Any]) -> List[Dict[str, Any]]:
    return [{key: row.get(key) for key in ("episode", "video", "sha256", "duration_sec")}
            for row in sources["episodes"]]


# ---- Opening evidence & Agent selection commit -----------------------------

def build_opening_evidence(planning_dir: Path, sources: Dict[str, Any],
                           candidates: Sequence[int]) -> Tuple[Dict[int, List[Dict[str, Any]]], str, Dict[int, str]]:
    """Load candidate episode SRTs and compute byte-stable evidence_sha256."""
    cands = tuple(sorted(set(int(x) for x in candidates)))
    relevant = {int(x["episode"]): x for x in sources["episodes"] if int(x["episode"]) in cands}
    if set(relevant) != set(cands):
        raise ValueError(f"Opening candidates {list(cands)} are not all present in sources.json")

    evidence: Dict[int, List[Dict[str, Any]]] = {}
    scripts: Dict[int, str] = {}
    for ep in cands:
        srt_path = Path(planning_dir) / f"ep_{ep:03d}" / "asr" / "source.srt"
        cues = parse_srt_file(srt_path)
        if not cues:
            raise ValueError(f"Candidate episode {ep} has empty SRT: {srt_path}")
        evidence[ep] = [{"id": c.index, "start": c.start_ms / 1000.0, "end": c.end_ms / 1000.0, "text": c.text}
                        for c in cues]
        scripts[ep] = "\n".join(c.text for c in cues).strip()

    raw = json.dumps(evidence, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    ident = [{key: relevant[ep].get(key) for key in ("episode", "video", "size", "mtime", "duration_sec")}
             for ep in cands]
    fingerprint = hashlib.sha256((raw + json.dumps(ident, ensure_ascii=False, sort_keys=True)).encode("utf8")).hexdigest()
    return evidence, fingerprint, scripts


def commit_opening_selection(
    planning_dir: Path,
    sources: Dict[str, Any],
    *,
    candidates: Sequence[int],
    episode: int,
    reason: str,
    selection_name: str = "opening_episode_v2",
) -> Dict[str, Any]:
    """Validate and atomically persist Agent's opening selection."""
    cands = tuple(sorted(set(int(x) for x in candidates)))
    ep = int(episode)
    if ep not in cands:
        raise ValueError(f"Chosen opening episode {ep} not in candidates {list(cands)}")
    reason_text = str(reason or "").strip()
    if not reason_text:
        raise ValueError("Opening selection reason must be non-empty")

    _, fingerprint, _ = build_opening_evidence(planning_dir, sources, cands)
    sel_dir = Path(planning_dir) / "selection" / selection_name
    sel_dir.mkdir(parents=True, exist_ok=True)
    selection = {
        "episode": ep,
        "start_sec": 0.0,
        "reason": reason_text,
        "basis": "asr_only",
        "status": "candidate_requires_review",
        "model": "agent",
    }
    atomic_write_json(sel_dir / "result.json", {
        "evidence_sha256": fingerprint,
        "selection": selection,
        "usage": None,
    })
    atomic_write_json(sel_dir / "submission.json", {
        "status": "complete",
        "evidence_sha256": fingerprint,
        "auto_retry": False,
        "provider": "agent",
    })
    return selection


def build_plan_document(
    *,
    cfg: Dict[str, Any],
    sources: Dict[str, Any],
    selection: Dict[str, Any],
    source_dir: Path,
    job_id: str,
    candidates: Sequence[int],
    output_offset: int = 0,
) -> Dict[str, Any]:
    """Compute playback_dp_v2 whole-episode grouping and produce validated plan.json document."""
    story = cfg.get("story") or {}
    draft = story.get("draft") or {}
    cut = story.get("cut") or {}
    newfilm = story.get("newfilm") or {}
    first_cfg = newfilm.get("first_clip") or {}
    if first_cfg.get("complete") is False:
        raise ValueError("story.newfilm.first_clip.complete must be true")
    allow_cont = bool(first_cfg.get("allow_continuation", True))

    speed = check_speed(draft.get("playback_speed", 1.3))
    scale = check_scale(draft.get("picture_scale", 1.1))
    lo = float(cut.get("min_playback_sec", 300.0))
    hi = float(cut.get("max_playback_sec", 480.0))
    src_lo, src_hi = source_bounds(lo, hi, speed)

    opening_ep = int(selection["episode"])
    selected = [int(x["episode"]) for x in sources["episodes"]]
    if opening_ep not in selected:
        raise ValueError(f"Opening episode {opening_ep} not in probed episodes")

    episodes = [
        EpisodeInput(int(x["episode"]), float(x["duration_sec"]), str(x["video"]))
        for x in sources["episodes"] if int(x["episode"]) >= opening_ep
    ]
    timeline = build_timeline(episodes)
    total, meta = timeline["total_sec"], timeline["episodes"]
    partition = playback_partition([e.duration_sec for e in episodes], speed, lo, hi)
    review = set(partition["needs_review"])

    outputs: List[Dict[str, Any]] = []
    cursor = 0.0
    for index, (a, b) in enumerate(zip(partition["bounds"], partition["bounds"][1:]), 1):
        duration = sum(e.duration_sec for e in episodes[a:b])
        end = cursor + duration
        playback = duration / speed
        outputs.append({
            "id": output_id(index + output_offset),
            "start_sec": round(cursor, 6),
            "end_sec": round(end, 6),
            "duration_sec": round(duration, 6),
            "playback_sec": round(playback, 6),
            "episode_count": b - a,
            "clips": build_clips(meta, cursor, end, speed),
            "over_max": playback > hi + EPS,
            "short": playback < lo - EPS,
            "needs_review": (index - 1) in review,
            "first": index == 1,
        })
        cursor = end

    head_numbers = [int(c["episode"]) for c in outputs[0]["clips"]]
    first_clip = {
        "mode": FIRST_CLIP_COMPLETE,
        "episode": episodes[0].number,
        "duration_sec": round(episodes[0].duration_sec, 6),
        "source_start_sec": 0.0,
        "allow_continuation": allow_cont,
        "cut_episode": head_numbers[1] if len(head_numbers) > 1 else None,
        "spans_episodes": len(set(head_numbers)),
    }

    run_params = {
        "schema": RUN_PARAMS_SCHEMA,
        "grouping_algorithm": PLAYBACK_CONTRACT,
        "job_id": str(job_id),
        "source_dir": norm_dir(source_dir),
        "opening_candidates": sorted(set(int(x) for x in candidates)),
        "opening_episode": opening_ep,
        "episode_range": {"start": 0, "end": 0},
        "selected_episodes": selected,
        "first_clip": {"complete": True, "allow_continuation": allow_cont},
        "min_playback_sec": lo,
        "max_playback_sec": hi,
        "min_source_sec": src_lo,
        "max_source_sec": src_hi,
        "playback_speed": speed,
        "picture_scale": scale,
        "sample_rate_source": int((story.get("separate") or {}).get("sample_rate", 44100)),
        "sample_rate_render": int((story.get("render") or {}).get("sample_rate", 48000)),
    }

    note = (
        "Grouped by playback seconds: all outputs fall within range."
        if not partition["relaxed"]
        else f"Grouped by playback seconds (relaxed): {len(review)} output(s) outside {lo:g}-{hi:g}s flagged for review."
    )
    doc = stamp({
        "status": PLAN_READY,
        "grouping_contract": PLAYBACK_CONTRACT,
        "selected_episodes": selected,
        "effective_episodes": [e.number for e in episodes],
        "excluded_before_opening": [n for n in selected if n < opening_ep],
        "params": {
            "min_playback_sec": lo, "max_playback_sec": hi,
            "min_source_sec": src_lo, "max_source_sec": src_hi,
            "playback_speed": speed,
        },
        "source_count": len(meta),
        "total_sec": total,
        "outputs": outputs,
        "blocked": [],
        "opening": selection,
        "first_clip": first_clip,
        "opening_mode": "whole_episodes",
        "kept_episodes": [e.number for e in episodes],
        "partition": partition,
        "playback_speed": speed,
        "canvas": sources["canvas"],
        "run_params": run_params,
        "job_id": str(job_id),
        "source_identity": source_identity(sources),
        "note": note,
        "grouping_relaxed": partition["relaxed"],
    }, source_dir)
    validate_plan(doc)
    return doc


def validate_plan(doc: Dict[str, Any]) -> None:
    outputs = doc.get("outputs") or []
    if doc.get("status") == PLAN_READY and not outputs:
        raise ValueError("Plan is ready but has no outputs")
    expected_start = 0.0
    first_id = int(outputs[0]["id"]) if outputs else 1
    for pos, out in enumerate(outputs):
        if out["id"] != output_id(first_id + pos):
            raise ValueError(f"Non-contiguous output id: {out['id']}")
        if abs(out["start_sec"] - expected_start) > EPS:
            raise ValueError(f"Output {out['id']} start_sec gap/overlap")
        if out["end_sec"] - out["start_sec"] <= EPS:
            raise ValueError(f"Output {out['id']} non-positive duration")
        covered = sum(float(c["duration_sec"]) for c in out["clips"])
        if abs(covered - float(out["duration_sec"])) > 1e-3:
            raise ValueError(f"Output {out['id']} clip sum mismatch")
        expected_start = float(out["end_sec"])
    if outputs and abs(expected_start - float(doc["total_sec"])) > 1e-3:
        raise ValueError("Plan outputs do not cover total_sec")
