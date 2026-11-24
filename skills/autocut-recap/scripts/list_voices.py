#!/usr/bin/env python
"""List curated high-quality narration voices bundled in autocut-recap and discovered in local Fun-CosyVoice3."""
from __future__ import annotations

import argparse
import sys
from pathlib import Path

SCRIPTS_DIR = Path(__file__).resolve().parent
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

from lib.runtime import load_config, print_json_result
from lib.voice_catalog import DEFAULT_VOICE_ID, SAFE_NARRATION_PRESET, merged_voice_catalog


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="List available curated and local Fun-CosyVoice3 narration voices.")
    parser.add_argument("--curated-only", action="store_true", help="Only show bundled curated high-quality voices")
    parser.add_argument("--config", default=None)
    args = parser.parse_args(argv)

    cfg = load_config(args.config)
    cosy_root = Path(cfg["recap"]["cosyvoice_root"]) if cfg["recap"].get("cosyvoice_root") else None
    catalog = merged_voice_catalog(cosy_root)

    curated = []
    local_extra = []
    for vid, entry in sorted(catalog.items()):
        row = {
            "voice_id": vid,
            "display_name": entry.get("display_name") or vid,
            "gender": entry.get("gender") or "",
            "recommended_default": bool(entry.get("recommended_default", False)),
            "note": entry.get("note") or "",
            "preset": SAFE_NARRATION_PRESET,
            "reference_exists": bool(entry.get("reference_exists", False)),
            "source": entry.get("source", "bundled_curated"),
        }
        if entry.get("bundled_curated"):
            curated.append(row)
        elif not args.curated_only:
            local_extra.append(row)

    print_json_result({
        "status": "ok",
        "default_voice_id": cfg["recap"].get("default_voice", DEFAULT_VOICE_ID),
        "preset": SAFE_NARRATION_PRESET,
        "cosyvoice_root": str(cosy_root) if cosy_root else None,
        "curated_count": len(curated),
        "local_extra_count": len(local_extra),
        "curated_voices": curated,
        "local_extra_voices": local_extra,
    })
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
