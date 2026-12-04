"""Opt-in exports that reuse the bundled video-recap implementation."""
from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

from lib.recap_core import isolated_environment
from lib.runtime import VENDOR_RECAP_DIR


def export_jianying(timeline_path: Path, out_dir: Path, *, name: str, bundle_media: bool = True) -> Path:
    """Run the vendored exporter and require a structurally complete draft."""
    timeline = Path(timeline_path).resolve()
    parent = Path(out_dir).resolve()
    if not timeline.is_file():
        raise FileNotFoundError(f"剪映导出缺少时间轴：{timeline}")
    cmd = [
        sys.executable,
        str(VENDOR_RECAP_DIR / "scripts" / "export_jianying.py"),
        str(timeline),
        "--out-dir", str(parent),
        "--name", name,
        "--bundle-media" if bundle_media else "--no-bundle-media",
    ]
    result = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8", errors="replace", env=isolated_environment(), check=False)
    if result.returncode:
        raise RuntimeError(f"剪映导出失败：{(result.stderr or result.stdout).strip()[-1200:]}")
    try:
        payload = json.loads(result.stdout.strip().splitlines()[-1])
        draft = Path(payload["draft_dir"]).resolve()
    except (IndexError, KeyError, ValueError, TypeError) as exc:
        raise RuntimeError("剪映导出未返回草稿目录") from exc
    if not draft.is_relative_to(parent):
        raise RuntimeError(f"剪映草稿目录超出交付目录：{draft}")
    needed = ("draft_content.json", "draft_info.json", "draft_meta_info.json")
    if any(not (draft / item).is_file() for item in needed):
        raise RuntimeError(f"剪映草稿缺少必要文件：{draft}")
    return draft
