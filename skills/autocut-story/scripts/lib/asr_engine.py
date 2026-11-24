"""Local faster-whisper ASR engine running in an isolated subprocess."""
from __future__ import annotations

import json
import logging
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from lib.runtime import atomic_write_json, require_gpu_ready, run_isolated, sha256, tree_sha256
from lib.srt_io import ms_to_srt

LOG = logging.getLogger("autocut_skill.asr")


def _worker_asr(pending: List[Tuple[int, str, str]], cfg: Dict[str, Any], model_hash: str) -> None:
    require_gpu_ready(cfg)
    from faster_whisper import WhisperModel

    asr = cfg["story"]["asr"]
    model_dir = Path(asr["model"]).resolve()
    device = str(asr.get("device", "cuda"))
    compute_type = str(asr.get("compute_type", "float16"))
    language = str(asr.get("language", "zh"))
    vad_filter = bool(asr.get("vad_filter", True))

    model = WhisperModel(str(model_dir), device=device, compute_type=compute_type, local_files_only=True)
    print(f"[asr] WhisperModel loaded from {model_dir} ({device}/{compute_type})", flush=True)

    try:
        for idx, (episode, audio_str, out_dir_str) in enumerate(pending, 1):
            audio = Path(audio_str)
            asr_dir = Path(out_dir_str)
            asr_dir.mkdir(parents=True, exist_ok=True)
            target = asr_dir / "source.srt"
            staging = asr_dir / "source.preparing.srt"
            staging.unlink(missing_ok=True)

            print(f"[asr] ep_{episode:03d} started ({idx}/{len(pending)})", flush=True)
            segments, _ = model.transcribe(str(audio), language=language, vad_filter=vad_filter)
            rows: List[str] = []
            for segment in segments:
                text = segment.text.strip()
                if not text:
                    continue
                rows.append(
                    f"{len(rows) + 1}\n"
                    f"{ms_to_srt(round(segment.start * 1000))} --> {ms_to_srt(round(segment.end * 1000))}\n"
                    f"{text}\n"
                )
            if not rows:
                raise RuntimeError(f"Episode {episode} produced zero ASR cues from {audio}")
            staging.write_text("\n".join(rows), encoding="utf8")
            staging.replace(target)
            atomic_write_json(asr_dir / "asr_manifest.json", {
                "episode": episode,
                "model": str(model_dir),
                "model_sha256": model_hash,
                "vad_filter": vad_filter,
                "device": device,
                "compute_type": compute_type,
                "language": language,
                "input_sha256": sha256(audio),
                "srt_sha256": sha256(target),
                "cues": len(rows),
            })
            print(f"[asr] ep_{episode:03d} done: {len(rows)} cues", flush=True)
    finally:
        import gc
        del model
        gc.collect()
        try:
            import torch
            if torch.cuda.is_available():
                torch.cuda.empty_cache()
        except Exception:
            pass


def run_asr_batch(items: List[Tuple[int, Path, Path]], cfg: Dict[str, Any],
                  *, log_dir: Optional[Path] = None, tag: str = "") -> None:
    """Transcribe a batch of (episode_num, audio_wav_path, asr_output_dir) using one Whisper model load."""
    asr = cfg["story"]["asr"]
    model_dir = Path(asr["model"]).resolve()
    if not model_dir.is_dir():
        raise FileNotFoundError(
            f"Local Whisper ASR model directory not found: {model_dir}. "
            "Place faster-whisper-medium in models/faster-whisper-medium or set AUTOCUT_ASR_MODEL."
        )
    model_hash = tree_sha256(model_dir)
    params = {
        "device": str(asr.get("device", "cuda")),
        "compute_type": str(asr.get("compute_type", "float16")),
        "language": str(asr.get("language", "zh")),
        "vad_filter": bool(asr.get("vad_filter", True)),
    }
    pending: List[Tuple[int, str, str]] = []
    for ep, audio, asr_dir in items:
        audio = Path(audio).resolve()
        asr_dir = Path(asr_dir).resolve()
        if not audio.is_file():
            raise FileNotFoundError(f"ASR input audio missing for ep {ep}: {audio}")
        manifest = asr_dir / "asr_manifest.json"
        target = asr_dir / "source.srt"
        if asr_dir.exists() and (manifest.is_file() or target.is_file()):
            try:
                rec = json.loads(manifest.read_text(encoding="utf8"))
                valid = (
                    rec.get("input_sha256") == sha256(audio)
                    and rec.get("model_sha256") == model_hash
                    and all(rec.get(k) == v for k, v in params.items())
                    and target.is_file()
                    and rec.get("srt_sha256") == sha256(target)
                )
            except (OSError, ValueError, TypeError):
                valid = False
            if not valid:
                raise RuntimeError(f"ASR cache mismatch in {asr_dir}; use a clean workspace")
            continue
        pending.append((int(ep), str(audio), str(asr_dir)))

    if not pending:
        return
    run_isolated("lib.asr_engine", "_worker_asr", (pending, cfg, model_hash),
                 log_dir=log_dir, tag=tag or "asr")
