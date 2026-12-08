#!/usr/bin/env python
"""SAD harness: synthesize four narrator samples with the current voice, validate idempotence.

Run:  python scripts/tests/sad_validate.py [--out-dir DIR] [--reuse DIR]
TTS runs once per sample; a second run with --reuse only re-detects speech ranges.
Changing detector parameters must create a new measurement cache entry and leave the
synthesized WAV bytes untouched.
"""
from __future__ import annotations

import argparse
import json
import subprocess
import sys
import tempfile
from pathlib import Path

SCRIPTS_DIR = Path(__file__).resolve().parents[1]
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

from lib.fp import canonical_json_sha256
from lib.recap_core import isolated_environment
from lib.runtime import atomic_write_json, load_config, print_json_result, sha256
from lib.speech_activity import DEFAULT_PARAMS, detect_speech_ranges, detector_fingerprint
from lib.voice_catalog import NARRATION_MODE, NARRATION_PRESET, NARRATOR_TONE, resolve_voice

SAMPLES = [
    {"id": "soft", "text": "他轻轻地说，声音小得几乎听不见，像怕吵醒屋里的人。"},
    {"id": "tail", "text": "他转过身来，慢慢说道，原来是这样啊……"},
    {"id": "breath", "text": "我先，嗯，先看看桌上的日历，然后再告诉她。"},
    {"id": "long_pause", "text": "那是三年前的事情了。……现在，一切都重新开始。"},
]

_CHILD_CODE = r'''
import json, sys
from pathlib import Path
root, payload_path = Path(sys.argv[1]), Path(sys.argv[2])
sys.path.insert(0, str(root / "app"))
import engine
payload = json.loads(payload_path.read_text(encoding="utf-8"))
eng = engine.get_engine()
voice = payload["voice"]
if voice["voice_id"] not in eng.voices:
    eng.voices[voice["voice_id"]] = {
        "reference_audio": voice["reference_audio"],
        "reference_text": voice["reference_text"],
        "language": "zh",
        "default_preset": "short_video_stable",
    }
out = []
for sample in payload["samples"]:
    target = Path(sample["path"])
    result = eng.generate(
        sample["text"], voice["voice_id"], "short_video_stable",
        output_path=str(target), emotion=payload["preset"],
        instruction=payload["tone"], speed=payload["speed"],
        sentence_gap_ms=payload["gap"], seed=payload["seed"],
    )
    if not result.get("success") or not target.is_file():
        raise RuntimeError(f"sad sample {sample['id']} failed: {result}")
    out.append({"id": sample["id"], "text": sample["text"], "path": str(target),
                "duration_sec": result.get("duration_sec")})
Path(payload["manifest"]).write_text(json.dumps(out, ensure_ascii=False, indent=2), encoding="utf-8")
'''


def synthesize_samples(out_dir: Path, cfg: dict, data: dict) -> Path:
    tts_python = str((cfg.get("recap") or {}).get("tts_python") or "")
    cosy_root = Path(str((cfg.get("recap") or {}).get("cosyvoice_root") or ""))
    if not tts_python or not Path(tts_python).is_file() or not (cosy_root / "app" / "engine.py").is_file():
        raise RuntimeError("缺少本地 Fun-CosyVoice3 环境，无法合成 SAD 样本")
    voice_cfg = cfg.get("voice") or {}
    resolved = resolve_voice(
        str(data.get("voice") or voice_cfg.get("id") or ""), cosy_root,
        preset=NARRATION_PRESET, mode=NARRATION_MODE,
    )
    samples = []
    for sample in SAMPLES:
        wav = out_dir / f"{sample['id']}.wav"
        samples.append({**sample, "path": str(wav)})
    manifest = out_dir / "tts_manifest.json"
    payload_path = out_dir / "tts_payload.json"
    atomic_write_json(payload_path, {
        "voice": resolved,
        "samples": samples,
        "preset": NARRATION_PRESET,
        "tone": NARRATOR_TONE,
        "speed": float(voice_cfg.get("speed") or (cfg.get("recap") or {}).get("tts_speed") or 1.13),
        "gap": int(voice_cfg.get("sentence_gap_ms") or (cfg.get("recap") or {}).get("tts_sentence_gap_ms") or 100),
        "seed": int(voice_cfg.get("seed") if voice_cfg.get("seed") is not None
                    else (cfg.get("recap") or {}).get("tts_seed") or 2026),
        "manifest": str(manifest),
    })
    env = isolated_environment({
        "PYTHONNOUSERSITE": "1",
        "NUMBA_CACHE_DIR": str(out_dir / "numba_cache"),
        "HF_HUB_OFFLINE": "1",
        "TRANSFORMERS_OFFLINE": "1",
    })
    (out_dir / "numba_cache").mkdir(parents=True, exist_ok=True)
    subprocess.run(
        [tts_python, "-c", _CHILD_CODE, str(cosy_root), str(payload_path)],
        cwd=str(cosy_root), env=env, check=True, timeout=900,
    )
    return manifest


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--out-dir", default="", help="Sample/cache directory (default: fresh temp dir)")
    parser.add_argument("--reuse", default="", help="Reuse WAVs from a previous run (no TTS synthesis)")
    parser.add_argument("--noise-db", type=float, default=DEFAULT_PARAMS["noise_db"])
    parser.add_argument("--min-speech-sec", type=float, default=DEFAULT_PARAMS["min_speech_sec"])
    parser.add_argument("--merge-gap-sec", type=float, default=DEFAULT_PARAMS["merge_gap_sec"])
    args = parser.parse_args(argv)

    out_dir = Path(args.out_dir).expanduser().resolve() if args.out_dir else Path(
        tempfile.mkdtemp(prefix="autocut_sad_validate_")
    )
    out_dir.mkdir(parents=True, exist_ok=True)
    cfg = load_config()
    data = {
        "voice": str((cfg.get("voice") or {}).get("id") or (cfg.get("env") or {}).get("voice") or ""),
    }
    source_dir = Path(args.reuse).expanduser().resolve() if args.reuse else out_dir
    manifest = source_dir / "tts_manifest.json"
    tts_reused = False
    if manifest.is_file():
        rows = json.loads(manifest.read_text(encoding="utf-8"))
        if (len(rows) == len(SAMPLES) and all(
                Path(row["path"]).is_file() and Path(row["path"]).parent == source_dir
                for row in rows)):
            tts_reused = True
    if not tts_reused:
        manifest = synthesize_samples(out_dir, cfg, data)
        rows = json.loads(manifest.read_text(encoding="utf-8"))
    else:
        rows = json.loads(manifest.read_text(encoding="utf-8"))
    params = {
        "noise_db": args.noise_db,
        "min_speech_sec": args.min_speech_sec,
        "merge_gap_sec": args.merge_gap_sec,
    }
    cache_dir = out_dir / "cache" / "speech"
    cache_dir.mkdir(parents=True, exist_ok=True)
    ffmpeg = str((cfg.get("env") or {}).get("ffmpeg") or "ffmpeg")
    ffprobe = str((cfg.get("env") or {}).get("ffprobe") or "ffprobe")
    wav_shas = {Path(row["path"]).name: sha256(Path(row["path"])) for row in rows}
    results = []
    for row in rows:
        wav = Path(row["path"])
        first = detect_speech_ranges(wav, cache_dir=cache_dir, params=params,
                                     ffmpeg=ffmpeg, ffprobe=ffprobe)
        second = detect_speech_ranges(wav, cache_dir=cache_dir, params=params,
                                      ffmpeg=ffmpeg, ffprobe=ffprobe)
        if first["speech_ranges_sec"] != second["speech_ranges_sec"]:
            raise AssertionError(f"SAD 非幂等：{wav.name}")
        if second["cached"] is not True:
            raise AssertionError(f"SAD 第二次未命中缓存：{wav.name}")
        # Parameter change must miss the measurement cache but never touch WAV bytes.
        changed = dict(params, noise_db=params["noise_db"] - 2.0)
        alternate = detect_speech_ranges(wav, cache_dir=cache_dir, params=changed,
                                         ffmpeg=ffmpeg, ffprobe=ffprobe)
        if alternate["detector_fingerprint"] == first["detector_fingerprint"]:
            raise AssertionError("换参数后 detector_fingerprint 未变化")
        if alternate["cached"] is True or sha256(wav) != wav_shas[wav.name]:
            raise AssertionError(f"换参数影响了 TTS 音频或错误命中缓存：{wav.name}")
        print(f"  {wav.stem:10s} {first['duration_sec']:.3f}s "
              f"speech={json.dumps(first['speech_ranges_sec'], ensure_ascii=False)} "
              f"fp={first['detector_fingerprint']}")
        print(f"  {'  alt(-2dB)':10s}            speech={json.dumps(alternate['speech_ranges_sec'], ensure_ascii=False)} "
              f"fp={alternate['detector_fingerprint']}")
        results.append({
            "sample": row["id"], "wav": str(wav), "wav_sha256": wav_shas[wav.name],
            "params": params, "detector_fingerprint": first["detector_fingerprint"],
            "speech_ranges_sec": first["speech_ranges_sec"],
            "cached_second_run": second["cached"],
            "alternate": {
                "params": changed, "detector_fingerprint": alternate["detector_fingerprint"],
                "speech_ranges_sec": alternate["speech_ranges_sec"],
            },
        })
    summary = {
        "schema": "autocut_recap_sad_validation_v1",
        "out_dir": str(out_dir),
        "tts_reused": tts_reused,
        "samples": results,
        "idempotent": True,
        "detector_params_only_refresh_measurement": True,
        "params_fingerprint": detector_fingerprint(params),
        "payload_fingerprint": canonical_json_sha256(results),
    }
    atomic_write_json(out_dir / "sad_validation.json", summary)
    print_json_result({
        "status": "passed", "out_dir": str(out_dir), "tts_reused": tts_reused,
        "samples": len(results), "summary": str(out_dir / "sad_validation.json"),
    })
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
