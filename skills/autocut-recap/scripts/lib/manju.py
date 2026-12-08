"""Animated-drama constants used by the v2 pipeline.

Creative planning and technical acceptance live in authoring.yaml / Step 5; this module
only keeps the two checks still consumed by runtime code.
"""
from __future__ import annotations

import math
from pathlib import Path

import yaml

from lib.runtime import sha256


def validate_manju_target_minutes(minutes: float) -> None:
    """Require a usable positive target; around three minutes is advice, not a gate."""
    if not math.isfinite(float(minutes)) or float(minutes) <= 0:
        raise ValueError("漫剧解说建议目标时长必须为正数")


def emotion_preset_info(cosyvoice_root: Path) -> tuple[set[str], str]:
    """Read local preset names and identity without loading the GPU model."""
    path = Path(cosyvoice_root) / "app" / "emotion_presets.yaml"
    if not path.is_file():
        raise FileNotFoundError(f"缺少本地情绪模板：{path}")
    doc = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    presets = doc.get("emotion_presets")
    if not isinstance(presets, dict) or not presets:
        raise ValueError(f"本地情绪模板为空：{path}")
    return set(presets), sha256(path)
