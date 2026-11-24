"""Local CAM++ speaker embedding, AgglomerativeClustering, and 3-track dialogue assignment."""
from __future__ import annotations

import gc
import json
import logging
from collections import defaultdict
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple

import numpy as np

from lib.runtime import atomic_write_json, require_gpu_ready, run_isolated
from lib.srt_io import SrtCue

LOG = logging.getLogger("autocut_skill.diarize")

MIN_EMBED_MS = 500
MIN_CLUSTER_MS = 1200
THRESHOLDS = (0.45, 0.38, 0.55, 0.30, 0.65, 0.70)
MAX_K = 6

TRACK_NAMES = (
    "picture",
    "subtitle_protagonist_hidden",
    "subtitle_supporting_hidden",
    "subtitle_auxiliary_hidden",
    "original_background",
    "dialogue_protagonist",
    "dialogue_supporting",
    "dialogue_auxiliary",
)
ROLE_TRACKS = {
    "protagonist": "dialogue_protagonist",
    "supporting": "dialogue_supporting",
    "auxiliary": "dialogue_auxiliary",
}


def _load_reserved(work: Path) -> List[Dict[str, int]]:
    path = Path(work) / "timeline" / "segments.json"
    if not path.is_file():
        raise FileNotFoundError(f"Missing segments.json: {path}")
    rows = json.loads(path.read_text(encoding="utf8")).get("segments") or []
    if not rows:
        raise ValueError(f"Empty segments in {path}")
    return rows


def _out_to_src(segments: Sequence[Dict[str, int]], start_ms: int, end_ms: int) -> Optional[Tuple[int, int]]:
    parts: List[Tuple[int, int]] = []
    for seg in segments:
        out_a = int(seg["out_start_ms"])
        out_b = out_a + (int(seg["src_out_ms"]) - int(seg["src_in_ms"]))
        a, b = max(start_ms, out_a), min(end_ms, out_b)
        if b <= a:
            continue
        parts.append((int(seg["src_in_ms"]) + (a - out_a), int(seg["src_in_ms"]) + (b - out_a)))
    return max(parts, key=lambda p: p[1] - p[0]) if parts else None


def _load_vocals(path: Path, sr: int = 16000):
    import librosa
    import soundfile as sf

    y, sr0 = sf.read(str(path), dtype="float32", always_2d=False)
    if getattr(y, "ndim", 1) > 1:
        y = y.mean(axis=1)
    y = np.asarray(y, dtype=np.float32)
    if sr0 != sr:
        y = librosa.resample(y, orig_sr=sr0, target_sr=sr)
    return y, sr


def _cluster_embeddings(embs: List[Optional[np.ndarray]], cue_ms: Sequence[int]) -> Tuple[np.ndarray, float, np.ndarray]:
    from sklearn.cluster import AgglomerativeClustering

    long_idx = [i for i, e in enumerate(embs) if e is not None and cue_ms[i] >= MIN_CLUSTER_MS]
    if len(long_idx) < 3:
        long_idx = [i for i, e in enumerate(embs) if e is not None]
    if not long_idx:
        raise RuntimeError("No valid speaker embeddings extracted; check vocals.wav and subtitle durations")

    mat = np.vstack([embs[i] for i in long_idx])
    chosen = None
    fallback = None
    for thr in THRESHOLDS:
        labels = AgglomerativeClustering(
            n_clusters=None, distance_threshold=thr, metric="cosine", linkage="average"
        ).fit_predict(mat)
        k = len(set(labels.tolist()))
        if 2 <= k <= MAX_K:
            chosen = (labels, thr)
            break
        if fallback is None or abs(k - 4) < abs(len(set(fallback[0].tolist())) - 4):
            fallback = (labels, thr)
    labels, thr = chosen or fallback

    centroids = []
    for lab in sorted(set(labels.tolist())):
        c = mat[[j for j, l in enumerate(labels.tolist()) if l == lab]].mean(axis=0)
        centroids.append(c / (np.linalg.norm(c) + 1e-9))
    cent = np.vstack(centroids)

    out = np.full(len(embs), -1, dtype=int)
    conf = np.zeros(len(embs), dtype="float32")
    for i, e in enumerate(embs):
        if e is None:
            continue
        sims = cent @ e
        out[i] = int(np.argmax(sims))
        conf[i] = float(np.max(sims))
    return out, thr, conf


def _worker_cluster(output_dir_str: str, cues_raw: List[Dict[str, Any]],
                    model_dir_str: str, device: str, cfg: Dict[str, Any]) -> Dict[str, Any]:
    import soundfile as sf
    from funasr import AutoModel

    require_gpu_ready(cfg)
    output_dir = Path(output_dir_str)
    model_dir = Path(model_dir_str)
    if not model_dir.is_dir():
        raise FileNotFoundError(
            f"Local CAM++ speaker model directory not found: {model_dir}. "
            "Place campplus_cn_common in models/campplus_cn_common or set AUTOCUT_DIARIZE_MODEL."
        )

    cues = [SrtCue(int(c["index"]), int(c["start_ms"]), int(c["end_ms"]), str(c["text"])) for c in cues_raw]
    segments = _load_reserved(output_dir)
    audio, rate = _load_vocals(output_dir / "audio" / "vocals.wav")
    utt_dir = output_dir / "audio" / "utts"
    utt_dir.mkdir(parents=True, exist_ok=True)

    logging.getLogger("funasr").setLevel(logging.WARNING)
    model = AutoModel(model=str(model_dir), device=device, disable_update=True, disable_pbar=True, log_level="ERROR")
    print(f"[diarize] CAM++ loaded from {model_dir} ({device}), embedding {len(cues)} cues", flush=True)

    embs: List[Optional[np.ndarray]] = []
    try:
        for cue in cues:
            if cue.end_ms - cue.start_ms < MIN_EMBED_MS:
                embs.append(None)
                continue
            wav_path = utt_dir / f"cue_{cue.index:03d}.wav"
            mem_wave = None
            if not wav_path.is_file():
                span = _out_to_src(segments, cue.start_ms, cue.end_ms)
                if not span:
                    embs.append(None)
                    continue
                y = audio[max(0, int(span[0] * rate / 1000)):min(len(audio), int(span[1] * rate / 1000))]
                if len(y) < int(rate * 0.3):
                    embs.append(None)
                    continue
                sf.write(str(wav_path), y, rate, subtype="PCM_16")
                mem_wave = np.asarray(y, dtype="float32")
            try:
                try:
                    res = model.generate(input=mem_wave if mem_wave is not None else str(wav_path))
                except Exception:
                    res = model.generate(input=str(wav_path))
                emb = res[0]["spk_embedding"]
                emb = emb.detach().cpu().float().numpy() if hasattr(emb, "detach") else np.asarray(emb, "float32")
                v = np.asarray(emb, dtype="float32").reshape(-1)
                embs.append(v / (np.linalg.norm(v) + 1e-9))
            except Exception as exc:
                LOG.warning("Embedding failed for cue %d: %s", cue.index, exc)
                embs.append(None)
    finally:
        del model
        gc.collect()
        try:
            import torch
            if torch.cuda.is_available():
                torch.cuda.empty_cache()
        except Exception:
            pass

    lengths = [cue.end_ms - cue.start_ms for cue in cues]
    labels, threshold, confidence = _cluster_embeddings(embs, lengths)
    emb_path = output_dir / "timeline" / "embeddings.npz"
    emb_path.parent.mkdir(parents=True, exist_ok=True)
    np.savez(
        emb_path,
        vectors=np.vstack([e if e is not None else np.zeros(192, dtype="float32") for e in embs]),
        valid=np.array([e is not None for e in embs], dtype=bool),
    )
    payload = {
        "method": "CAM++ + agglomerative cosine average; unembedded remain unknown",
        "threshold": threshold,
        "cues": [
            {
                "idx": cue.index,
                "start_ms": cue.start_ms,
                "end_ms": cue.end_ms,
                "text": cue.text,
                "cluster": int(labels[i]) if labels[i] >= 0 else None,
                "similarity": round(float(confidence[i]), 4),
            }
            for i, cue in enumerate(cues)
        ],
    }
    atomic_write_json(output_dir / "timeline" / "speakers_raw.json", payload)
    print(f"[diarize] Clustering complete: {len({c['cluster'] for c in payload['cues'] if c['cluster'] is not None})} clusters", flush=True)
    return payload


def cluster_speakers(output_dir: Path, cues: Sequence[SrtCue], model_dir: Path, device: str,
                     cfg: Dict[str, Any], *, log_dir: Optional[Path] = None, tag: str = "") -> Dict[str, Any]:
    output_dir = Path(output_dir)
    raw_path = output_dir / "timeline" / "speakers_raw.json"
    emb_path = output_dir / "timeline" / "embeddings.npz"
    if raw_path.is_file() and emb_path.is_file():
        return json.loads(raw_path.read_text(encoding="utf8"))
    if raw_path.exists() != emb_path.exists():
        raise RuntimeError(f"Incomplete speaker clustering cache in {output_dir}")
    cues_raw = [{"index": c.index, "start_ms": c.start_ms, "end_ms": c.end_ms, "text": c.text} for c in cues]
    return run_isolated(
        "lib.diarize_engine", "_worker_cluster",
        (str(output_dir), cues_raw, str(Path(model_dir).resolve()), str(device), cfg),
        log_dir=log_dir, tag=tag or "diarize",
    )


def _cluster_rank(cues: Sequence[Dict[str, Any]]):
    lengths: Dict[int, int] = defaultdict(int)
    for cue in cues:
        if cue["cluster"] is not None:
            lengths[cue["cluster"]] += int(cue["end_ms"]) - int(cue["start_ms"])
    ranked = sorted(lengths, key=lambda k: lengths[k], reverse=True)
    roles: Dict[int, str] = {}
    if ranked:
        roles[ranked[0]] = "protagonist"
    if len(ranked) > 1:
        roles[ranked[1]] = "supporting"
    return ranked, dict(lengths), roles


def track_intervals(cues: Sequence[Dict[str, Any]], total_ms: int, mode: str = "cluster_rank") -> Dict[str, Any]:
    if total_ms <= 0:
        raise ValueError("total_ms must be positive")
    ranked, lengths, roles = _cluster_rank(cues)
    predictions = []
    for cue in cues:
        cluster = cue["cluster"]
        if cluster is None:
            predictions.append({"role": "auxiliary", "review": True, "reason": "no_embedding", "scores": {}})
        elif cluster not in roles:
            predictions.append({"role": "auxiliary", "review": True, "reason": "extra_cluster", "scores": {}})
        else:
            predictions.append({"role": roles[cluster], "review": True, "reason": "cluster_rank",
                                "scores": {"similarity": cue.get("similarity")}})

    bounds = sorted({0, total_ms, *[max(0, min(total_ms, int(c[k]))) for c in cues for k in ("start_ms", "end_ms")]})
    intervals: List[Dict[str, Any]] = []
    overlaps: List[Dict[str, Any]] = []
    for start, end in zip(bounds, bounds[1:]):
        if end <= start:
            continue
        hits = [idx for idx, c in enumerate(cues) if int(c["start_ms"]) < end and int(c["end_ms"]) > start]
        if not hits:
            track, reason, review = "dialogue_auxiliary", "gap", False
        elif len(hits) > 1:
            track, reason, review = "dialogue_auxiliary", "overlap_unseparated", True
            overlaps.append({"start_ms": start, "end_ms": end,
                             "cues": [cues[idx]["idx"] for idx in hits],
                             "reason": "overlapping ASR cues; not separated"})
        else:
            pred = predictions[hits[0]]
            track, reason, review = ROLE_TRACKS[pred["role"]], pred["reason"], bool(pred["review"])
        if (intervals and intervals[-1]["track"] == track and intervals[-1]["reason"] == reason
                and intervals[-1]["review"] == review and intervals[-1]["end_ms"] == start):
            intervals[-1]["end_ms"] = end
            intervals[-1]["cues"].extend(cues[idx]["idx"] for idx in hits)
        else:
            intervals.append({"start_ms": start, "end_ms": end, "track": track,
                              "reason": reason, "review": review,
                              "cues": [cues[idx]["idx"] for idx in hits]})

    if not intervals or intervals[0]["start_ms"] != 0 or intervals[-1]["end_ms"] != total_ms:
        raise ValueError("Track intervals do not cover [0, total_ms]")
    if any(a["end_ms"] != b["start_ms"] for a, b in zip(intervals, intervals[1:])):
        raise ValueError("Track intervals have gaps or overlaps")
    reviews = [{"cue": c["idx"], "role": p["role"], "reason": p["reason"], "scores": p.get("scores") or {}}
               for c, p in zip(cues, predictions) if p["review"]]
    return {
        "mode": mode,
        "primary_clusters": ranked[:2],
        "cluster_ms": lengths,
        "intervals": intervals,
        "overlaps": overlaps,
        "reviews": reviews,
        "voice_signature": "cluster_rank",
        "note": "3-track anonymous speaker cluster ranking; overlaps and gaps routed to dialogue_auxiliary.",
    }


def assign_tracks(output_dir: Path, cues: Sequence[Dict[str, Any]], total_ms: int) -> Dict[str, Any]:
    path = Path(output_dir) / "timeline" / "track_assignments.json"
    if path.is_file():
        prior = json.loads(path.read_text(encoding="utf8"))
        if prior.get("voice_signature") == "cluster_rank":
            return prior
    payload = track_intervals(cues, total_ms)
    atomic_write_json(path, payload)
    return payload
