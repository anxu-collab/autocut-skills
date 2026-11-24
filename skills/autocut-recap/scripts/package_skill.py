#!/usr/bin/env python
"""Export the autocut-recap standalone skill as a clean, externally portable zip bundle."""
from __future__ import annotations

import argparse
import json
import sys
import zipfile
from pathlib import Path

SKILL_ROOT = Path(__file__).resolve().parents[1]
SKIP_PARTS = {"__pycache__", ".pytest_cache", ".git", "tests"}
SKIP_SUFFIXES = {".pyc", ".pyo"}
SKIP_REL_PATHS = {"configs/local.yaml", "configs/local.yml"}


def build_zip(output_zip: Path, include_voices: bool = True, wrap_root: bool = False) -> dict:
    output_zip = Path(output_zip).expanduser().resolve()
    output_zip.parent.mkdir(parents=True, exist_ok=True)
    added = 0
    total_bytes = 0
    with zipfile.ZipFile(output_zip, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        for path in sorted(SKILL_ROOT.rglob("*")):
            if not path.is_file():
                continue
            rel = path.relative_to(SKILL_ROOT)
            if any(part in SKIP_PARTS for part in rel.parts):
                continue
            if path.suffix.lower() in SKIP_SUFFIXES:
                continue
            if rel.as_posix().lower() in SKIP_REL_PATHS:
                continue
            if not include_voices and rel.parts[0] == "voices" and path.suffix.lower() == ".wav":
                continue
            arcname = (Path(SKILL_ROOT.name) / rel) if wrap_root else rel
            zf.write(path, arcname.as_posix())
            added += 1
            total_bytes += path.stat().st_size
    return {
        "status": "ok",
        "output_zip": str(output_zip),
        "files_added": added,
        "uncompressed_bytes": total_bytes,
        "zip_bytes": output_zip.stat().st_size,
        "included_curated_voices": include_voices,
        "wrap_root": wrap_root,
    }


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="Package autocut-recap skill into a standalone zip archive.")
    parser.add_argument("--output", required=True, help="Destination .zip path")
    parser.add_argument("--no-voices", action="store_true", help="Exclude bundled curated voice WAVs (~4.9 MB)")
    parser.add_argument("--wrap-root", action="store_true", help="Nest archive under autocut-recap/ folder")
    args = parser.parse_args(argv)
    res = build_zip(Path(args.output), include_voices=not args.no_voices, wrap_root=bool(args.wrap_root))
    sys.stdout.write(json.dumps(res, ensure_ascii=False, indent=2) + "\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
