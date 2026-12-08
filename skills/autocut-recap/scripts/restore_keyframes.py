#!/usr/bin/env python
"""Re-extract shot keyframes that materials.yaml cites but are missing on disk.

Step 5 只清理未被 materials.yaml 引用的帧，但换机、手工清理或旧任务仍可能缺帧。
本脚本按 shots.source_range 的中点从源片补回，不重跑场景检测、ASR 与任何配音。
"""
from __future__ import annotations

import argparse
import sys
from pathlib import Path

SCRIPTS_DIR = Path(__file__).resolve().parent
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

from lib.materials import restore_keyframes
from lib.runtime import print_json_result
from lib.task_state import read_yaml
import step2_cut


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--task", required=True, help="task.yaml or autocut_task.json")
    args = parser.parse_args(argv)
    task_path, work_dir, state, _data, _revision = step2_cut.resolve_paths(args.task)
    cfg = step2_cut.config_from_snapshot(state)
    series_dir = work_dir.parent
    materials_path = series_dir / "materials.yaml"
    materials = read_yaml(materials_path) or {}
    if not materials.get("shots"):
        print_json_result({"status": "failed", "error": f"materials.yaml 没有 shots：{materials_path}"})
        return 1
    result = restore_keyframes(str(cfg["env"].get("ffmpeg") or "ffmpeg"), materials, series_dir)
    print_json_result({
        "status": "restored" if not result["unresolved"] else "partial",
        "task": str(task_path),
        "restored": len(result["restored"]),
        "unresolved": result["unresolved"][:20],
    })
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
