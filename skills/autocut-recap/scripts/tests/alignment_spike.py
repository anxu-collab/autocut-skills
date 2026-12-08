#!/usr/bin/env python
"""Spike faster_whisper Chinese word timestamps on a real SAD sample WAV.

Run:  python scripts/tests/alignment_spike.py --wav <sample.wav> --text "<locked text>"
"""
from __future__ import annotations

import argparse
import sys
import tempfile
from pathlib import Path

SCRIPTS_DIR = Path(__file__).resolve().parents[1]
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

from lib.alignment import align_unit, whisper_word_timestamps
from lib.runtime import load_config, print_json_result


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--wav", required=True)
    parser.add_argument("--text", required=True)
    parser.add_argument("--asr-python", default="")
    parser.add_argument("--model-size", default="base")
    args = parser.parse_args(argv)
    cfg = load_config()
    asr_python = args.asr_python or str((cfg.get("recap") or {}).get("asr_python") or "")
    cache_dir = Path(tempfile.mkdtemp(prefix="autocut_align_spike_"))
    wav = Path(args.wav).expanduser().resolve()
    try:
        result = whisper_word_timestamps(
            wav, asr_python=asr_python, model_size=args.model_size, cache_dir=cache_dir,
        )
        words = result["words"]
        print(f"word timestamps: {len(words)} tokens, first={words[:4]}")
        aligned = align_unit(
            unit_id="SPIKE", text=args.text, wav_path=wav,
            output_range=[0.0, 10.0], audio_speech_ranges=[[0.0, 10.0]],
            cache_dir=cache_dir, asr_python=asr_python,
            engine_words=words, model_size=args.model_size,
        )
        print(f"aligned cues: {aligned['cues']}")
        print_json_result({
            "status": "available", "backend": "faster_whisper", "model_size": args.model_size,
            "word_count": len(words), "aligned_status": aligned["status"],
            "cue_count": len(aligned["cues"]), "cache_dir": str(cache_dir),
        })
        return 0
    except Exception as exc:
        print(f"faster_whisper spike error: {type(exc).__name__}: {exc}", file=sys.stderr)
        print_json_result({"status": "unavailable", "backend": "faster_whisper", "error": str(exc)})
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
