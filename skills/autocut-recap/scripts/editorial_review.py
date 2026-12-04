#!/usr/bin/env python
"""Validate an opt-in human review and mark its current delivery manifest complete."""
from __future__ import annotations

import argparse
from pathlib import Path

from lib.manju import validate_editorial_review
from lib.runtime import atomic_write_json, print_json_result, read_json, sha256


def check_review(manifest_path: Path) -> dict:
    path = Path(manifest_path).expanduser().resolve()
    manifest = read_json(path)
    if not isinstance(manifest, dict):
        raise FileNotFoundError(f"缺少成片交付清单：{path}")
    video_info = manifest.get("video") or {}
    video = Path(video_info.get("path") or "")
    expected_sha = video_info.get("sha256")
    if not video.is_file() or not expected_sha or sha256(video) != expected_sha:
        raise ValueError("成片已变更或缺失，不能沿用旧的人工复核")
    review_path = (manifest.get("files") or {}).get("editorial_review_json")
    if not review_path:
        raise ValueError("未启用人工复核，请在 step3_render.py 中使用 --editorial-review")
    review = validate_editorial_review(Path(review_path))
    if review.get("video_path") != str(video.resolve()) or review.get("video_sha256") != expected_sha:
        raise ValueError("人工复核对应的成片已变更")
    manifest["editorial_review_status"] = "pass"
    atomic_write_json(path, manifest)
    return manifest


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="Check the optional human editorial review for a finished recap.")
    parser.add_argument("--manifest", required=True, help="Path to recap_delivery_manifest.json")
    args = parser.parse_args(argv)
    manifest = check_review(Path(args.manifest))
    print_json_result({"status": "pass", "editorial_review_status": manifest["editorial_review_status"]})
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
