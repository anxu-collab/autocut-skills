"""Local audio separation engine (bundled CascadedNet vocal_remover or demucs)."""
from __future__ import annotations

import gc
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any, Dict, List, Optional

from lib.runtime import atomic_write_json, find_executable, require_gpu_ready, run_isolated, sha256


def engine_cache_ok(audio_dir: Path, film: Path, engine: str, weights_sha: str) -> bool:
    manifest = audio_dir / "engine_manifest.json"
    if not manifest.is_file():
        return False
    try:
        saved = json.loads(manifest.read_text(encoding="utf8"))
    except (OSError, ValueError):
        return False
    required = ["source.wav", "background/instrument_source.wav_10.wav", "vocals/vocal_source.wav_10.wav"]
    hashes = saved.get("output_sha256") or {}
    return (
        saved.get("engine") == engine
        and saved.get("weights_sha256") == weights_sha
        and saved.get("input_sha256") == sha256(film)
        and all((audio_dir / rel).is_file() and (not hashes or hashes.get(rel) == sha256(audio_dir / rel))
                for rel in required)
    )


def _extract_wav(ffmpeg: str, film: Path, audio_dir: Path, sample_rate: int = 44100) -> Path:
    source_wav = audio_dir / "source.wav"
    result = subprocess.run(
        [ffmpeg, "-hide_banner", "-loglevel", "error", "-y", "-i", str(film),
         "-vn", "-ac", "2", "-ar", str(sample_rate), "-c:a", "pcm_s16le", str(source_wav)],
        capture_output=True, text=True, encoding="utf8", errors="replace",
    )
    if result.returncode != 0:
        raise RuntimeError(f"Failed to extract audio from {film.name}: {(result.stderr or '').strip()[-300:]}")
    return source_wav


def _write_manifest(audio_dir: Path, engine: str, weights_sha: str, film: Path, outputs: List[str]) -> None:
    atomic_write_json(audio_dir / "engine_manifest.json", {
        "engine": engine,
        "weights_sha256": weights_sha,
        "input_sha256": sha256(film),
        "outputs": outputs,
        "output_sha256": {rel: sha256(audio_dir / rel) for rel in outputs},
    })


def _load_vocal_remover_modules(code_dir: Path):
    """Import bundled vocal_remover without colliding with scripts/lib in sys.modules."""
    import importlib

    saved_lib = {k: v for k, v in sys.modules.items() if k == "lib" or k.startswith("lib.")}
    saved_inf = sys.modules.pop("inference", None)
    for k in list(saved_lib):
        sys.modules.pop(k, None)
    code_str = str(code_dir)
    added_path = code_str not in sys.path
    if added_path:
        sys.path.insert(0, code_str)
    try:
        nets = importlib.import_module("lib.nets")
        spec_utils = importlib.import_module("lib.spec_utils")
        inference_mod = importlib.import_module("inference")
        return nets, spec_utils, inference_mod.Separator
    finally:
        if added_path and code_str in sys.path:
            sys.path.remove(code_str)
        for k in [k for k in sys.modules if k == "lib" or k.startswith("lib.")]:
            sys.modules.pop(k, None)
        sys.modules.update(saved_lib)
        sys.modules.pop("inference", None)
        if saved_inf is not None:
            sys.modules["inference"] = saved_inf


def _separate_vocal_remover(todo: List[Dict[str, Any]], cfg: Dict[str, Any], root: Path) -> None:
    import numpy as np
    import soundfile as sf
    import torch

    sep_cfg = cfg["story"]["separate"]
    vr_cfg = sep_cfg["vocal_remover"]
    code_dir = Path(vr_cfg["code_dir"]).resolve()
    weights = Path(vr_cfg["weights"]).resolve()
    if not weights.is_file():
        raise FileNotFoundError(
            f"vocal_remover weights not found: {weights}. "
            "Place baseline.pth in models/vocal_remover/baseline.pth or set AUTOCUT_VOCAL_REMOVER_WEIGHTS."
        )
    nets, spec_utils, Separator = _load_vocal_remover_modules(code_dir)

    ffmpeg = find_executable(str(cfg["env"]["ffmpeg"]))
    if not ffmpeg:
        raise RuntimeError(f"ffmpeg not found: {cfg['env']['ffmpeg']}")

    weights_sha = sha256(weights)
    n_fft = int(vr_cfg.get("n_fft", 2048))
    hop = int(vr_cfg.get("hop_length", 1024))
    batchsize = int(vr_cfg.get("batchsize", 4))
    chunk_sec = int(vr_cfg.get("chunk_sec", 600))
    sample_rate = int(sep_cfg.get("sample_rate", 44100))
    device = str(sep_cfg.get("device", "cuda"))
    if device.startswith("cuda") and not torch.cuda.is_available():
        raise RuntimeError("CUDA requested for vocal_remover but torch.cuda.is_available() is False")

    model = nets.CascadedNet(n_fft, hop, 32, 128)
    model.load_state_dict(torch.load(weights, map_location="cpu"))
    model.to(device).eval()
    separator = Separator(model=model, device=device, batchsize=batchsize)
    print(f"[separate] vocal_remover loaded ({device}, chunk_sec={chunk_sec})", flush=True)

    def _run_chunk(arr):
        spec = spec_utils.wave_to_spectrogram(arr, hop, n_fft)
        y_s, v_s = separator.separate(spec)
        bg = spec_utils.spectrogram_to_wave(y_s, hop_length=hop)
        vc = spec_utils.spectrogram_to_wave(v_s, hop_length=hop)
        del spec, y_s, v_s
        return bg, vc

    try:
        for item in todo:
            n = int(item["n"])
            film_path = Path(item["file_film"])
            audio_dir = root / f"ep_{n:03d}" / "audio"
            outputs = ["source.wav", "background/instrument_source.wav_10.wav", "vocals/vocal_source.wav_10.wav"]
            if engine_cache_ok(audio_dir, film_path, "vocal_remover", weights_sha):
                print(f"[separate] ep_{n:03d} cache hit", flush=True)
                continue
            audio_dir.mkdir(parents=True, exist_ok=True)
            source_wav = _extract_wav(ffmpeg, film_path, audio_dir, sample_rate)
            (audio_dir / "background").mkdir(parents=True, exist_ok=True)
            (audio_dir / "vocals").mkdir(parents=True, exist_ok=True)
            bg_target = audio_dir / "background" / "instrument_source.wav_10.wav"
            v_target = audio_dir / "vocals" / "vocal_source.wav_10.wav"
            bg_part = bg_target.with_suffix(".part.wav")
            v_part = v_target.with_suffix(".part.wav")
            bg_part.unlink(missing_ok=True)
            v_part.unlink(missing_ok=True)
            try:
                with sf.SoundFile(str(source_wav), "r") as reader:
                    sr = int(reader.samplerate)
                    total_frames = len(reader)
                    block_frames = (chunk_sec * sr) if (chunk_sec > 0 and total_frames > chunk_sec * sr) else total_frames
                    with sf.SoundFile(str(bg_part), "w", samplerate=sr, channels=2, subtype="PCM_16") as bg_out, \
                            sf.SoundFile(str(v_part), "w", samplerate=sr, channels=2, subtype="PCM_16") as v_out:
                        while True:
                            block = reader.read(block_frames, dtype="float32", always_2d=True)
                            if not len(block):
                                break
                            seg_len = len(block)
                            seg = np.ascontiguousarray(block.T) if block.shape[1] >= 2 else np.vstack([block[:, 0], block[:, 0]])
                            bg_seg, v_seg = _run_chunk(seg)
                            if bg_seg.shape[1] < seg_len:
                                bg_seg = np.pad(bg_seg, ((0, 0), (0, seg_len - bg_seg.shape[1])))
                            if v_seg.shape[1] < seg_len:
                                v_seg = np.pad(v_seg, ((0, 0), (0, seg_len - v_seg.shape[1])))
                            bg_out.write(bg_seg[:, :seg_len].T)
                            v_out.write(v_seg[:, :seg_len].T)
                            del block, seg, bg_seg, v_seg
                            if device.startswith("cuda"):
                                torch.cuda.empty_cache()
                os.replace(bg_part, bg_target)
                os.replace(v_part, v_target)
            finally:
                bg_part.unlink(missing_ok=True)
                v_part.unlink(missing_ok=True)
            _write_manifest(audio_dir, "vocal_remover", weights_sha, film_path, outputs)
            print(f"[separate] ep_{n:03d} done (vocal_remover)", flush=True)
    finally:
        del separator, model
        gc.collect()
        if device.startswith("cuda"):
            torch.cuda.empty_cache()


def _separate_demucs(todo: List[Dict[str, Any]], cfg: Dict[str, Any], root: Path) -> None:
    sep_cfg = cfg["story"]["separate"]
    model = str((sep_cfg.get("demucs") or {}).get("model") or "htdemucs")
    device = str(sep_cfg.get("device", "cuda"))
    sample_rate = int(sep_cfg.get("sample_rate", 44100))
    ffmpeg = find_executable(str(cfg["env"]["ffmpeg"]))
    if not ffmpeg:
        raise RuntimeError(f"ffmpeg not found: {cfg['env']['ffmpeg']}")

    for item in todo:
        n = int(item["n"])
        film_path = Path(item["file_film"])
        audio_dir = root / f"ep_{n:03d}" / "audio"
        outputs = ["source.wav", "background/instrument_source.wav_10.wav", "vocals/vocal_source.wav_10.wav"]
        if engine_cache_ok(audio_dir, film_path, "demucs", model):
            print(f"[separate] ep_{n:03d} cache hit", flush=True)
            continue
        audio_dir.mkdir(parents=True, exist_ok=True)
        source_wav = _extract_wav(ffmpeg, film_path, audio_dir, sample_rate)
        out_root = audio_dir / "demucs_out"
        result = subprocess.run(
            [sys.executable, "-m", "demucs", "--two-stems", "vocals", "-n", model,
             "--device", device, "-o", str(out_root), str(source_wav)],
            capture_output=True, text=True, encoding="utf8", errors="replace",
        )
        if result.returncode != 0:
            raise RuntimeError(f"demucs failed on {film_path.name}: {(result.stderr or '').strip()[-300:]}")
        stems = out_root / model / source_wav.stem
        (audio_dir / "background").mkdir(parents=True, exist_ok=True)
        (audio_dir / "vocals").mkdir(parents=True, exist_ok=True)
        shutil.move(str(stems / "no_vocals.wav"), str(audio_dir / "background" / "instrument_source.wav_10.wav"))
        shutil.move(str(stems / "vocals.wav"), str(audio_dir / "vocals" / "vocal_source.wav_10.wav"))
        shutil.rmtree(out_root, ignore_errors=True)
        _write_manifest(audio_dir, "demucs", model, film_path, outputs)
        print(f"[separate] ep_{n:03d} done (demucs)", flush=True)


def _worker_separate(todo: List[Dict[str, Any]], cfg: Dict[str, Any], engine: str, episode_root: str) -> None:
    require_gpu_ready(cfg)
    root = Path(episode_root)
    if engine == "vocal_remover":
        _separate_vocal_remover(todo, cfg, root)
    elif engine == "demucs":
        _separate_demucs(todo, cfg, root)
    else:
        raise ValueError(f"Unsupported separation engine: {engine} (use 'vocal_remover' or 'demucs')")


def separate_media(items: List[Dict[str, Any]], cfg: Dict[str, Any], episode_root: Path,
                   *, log_dir: Optional[Path] = None, tag: str = "") -> None:
    """Separate vocals/background for items=[{'n': int, 'file_film': str}] in an isolated subprocess."""
    sep_cfg = cfg["story"]["separate"]
    engine = str(sep_cfg.get("engine") or "vocal_remover")
    if engine == "vocal_remover":
        weights = Path(sep_cfg["vocal_remover"]["weights"])
        if not weights.is_file():
            raise FileNotFoundError(
                f"vocal_remover weights not found: {weights}. "
                "Set AUTOCUT_VOCAL_REMOVER_WEIGHTS or --models-dir."
            )
        weights_sha = sha256(weights)
    elif engine == "demucs":
        weights_sha = str((sep_cfg.get("demucs") or {}).get("model") or "htdemucs")
    else:
        raise ValueError(f"Unsupported separation engine: {engine}")

    root = Path(episode_root)
    pending = []
    for item in items:
        audio_dir = root / f"ep_{int(item['n']):03d}" / "audio"
        if audio_dir.exists():
            if not engine_cache_ok(audio_dir, Path(item["file_film"]), engine, weights_sha):
                raise RuntimeError(f"Separation cache mismatch in {audio_dir}; use a clean workspace")
        else:
            pending.append({"n": int(item["n"]), "file_film": str(item["file_film"])})
    if not pending:
        return
    run_isolated("lib.audio_separate", "_worker_separate", (pending, cfg, engine, str(root)),
                 log_dir=log_dir, tag=tag or "separate")
