"""Curated high-quality voice pack + local Fun-CosyVoice3 catalog merger and voice binding."""
from __future__ import annotations

from pathlib import Path
from typing import Any, Dict, List, Optional

import yaml

from lib.runtime import SKILL_ROOT, VOICES_DIR, sha256

BUNDLED_CATALOG_PATH = VOICES_DIR / "catalog.yaml"
SAFE_NARRATION_PRESET = "short_video_stable"
# v2 narration contract: one reference voice, one local instruct2 expression preset.
# Calibration and formal TTS MUST consume this same triple (reference + preset + mode).
NARRATION_PRESET = "calm_explain"
NARRATION_MODE = "instruct2"
NARRATOR_TONE = (
    "像机灵的朋友发现剧情里一段离谱反差，忍不住讲给熟人听。"
    "整体说话偏快，声音明亮灵巧，带一点藏不住的调皮劲儿。"
    "说到真实反差时轻轻上扬，短促点出吐槽词，随即收住。"
    "句子连贯，尾字干脆，不叹气、不拖音，也不端着讲解。"
)
DEFAULT_VOICE_ID = "USER_初见玫瑰_参考人声_20261203"


def load_bundled_catalog() -> Dict[str, Any]:
    if not BUNDLED_CATALOG_PATH.is_file():
        return {"default_voice_id": DEFAULT_VOICE_ID, "default_preset": SAFE_NARRATION_PRESET, "voices": {}}
    data = yaml.safe_load(BUNDLED_CATALOG_PATH.read_text(encoding="utf-8")) or {}
    voices: Dict[str, Dict[str, Any]] = {}
    for vid, entry in (data.get("voices") or {}).items():
        rel_audio = str(entry.get("reference_audio") or "")
        abs_audio = (SKILL_ROOT / rel_audio).resolve() if rel_audio else None
        voices[vid] = {
            **entry,
            "voice_id": vid,
            "source": "bundled_curated",
            "reference_audio_abs": str(abs_audio) if abs_audio else "",
            "reference_exists": bool(abs_audio and abs_audio.is_file()),
            "default_preset": SAFE_NARRATION_PRESET,
        }
    return {
        "schema": data.get("schema", "autocut_recap_voices_v1"),
        "default_voice_id": data.get("default_voice_id", DEFAULT_VOICE_ID),
        "default_preset": SAFE_NARRATION_PRESET,
        "preset_policy": data.get("preset_policy", ""),
        "voices": voices,
    }


def load_local_cosyvoice_catalog(cosyvoice_root: Optional[Path]) -> Dict[str, Dict[str, Any]]:
    if not cosyvoice_root:
        return {}
    voices_yaml = Path(cosyvoice_root) / "app" / "voices.yaml"
    if not voices_yaml.is_file():
        return {}
    raw = yaml.safe_load(voices_yaml.read_text(encoding="utf-8")) or {}
    out: Dict[str, Dict[str, Any]] = {}
    for vid, entry in (raw.get("voices") or {}).items():
        if not isinstance(entry, dict) or not entry.get("reference_audio"):
            continue
        abs_audio = (Path(cosyvoice_root) / str(entry["reference_audio"])).resolve()
        out[vid] = {
            **entry,
            "voice_id": vid,
            "source": "local_cosyvoice",
            "reference_audio_abs": str(abs_audio),
            "reference_exists": abs_audio.is_file(),
            # Force zero_shot safe preset for long narration to avoid instruct2 leakage
            "original_default_preset": entry.get("default_preset", SAFE_NARRATION_PRESET),
            "default_preset": SAFE_NARRATION_PRESET,
        }
    return out


def merged_voice_catalog(cosyvoice_root: Optional[Path] = None) -> Dict[str, Dict[str, Any]]:
    """Merge local Fun-CosyVoice3 voices with the skill's bundled curated narration pack."""
    bundled = load_bundled_catalog()["voices"]
    local = load_local_cosyvoice_catalog(cosyvoice_root)
    merged: Dict[str, Dict[str, Any]] = {}
    for vid, entry in local.items():
        merged[vid] = dict(entry)
    for vid, b_entry in bundled.items():
        if vid in merged and merged[vid].get("reference_exists"):
            merged[vid].update({
                "display_name": b_entry.get("display_name", vid),
                "gender": b_entry.get("gender", ""),
                "recommended_default": bool(b_entry.get("recommended_default", False)),
                "note": b_entry.get("note", ""),
                "bundled_curated": True,
                "bundled_reference_audio_abs": b_entry["reference_audio_abs"],
            })
        else:
            merged[vid] = {**b_entry, "bundled_curated": True}
    return merged


def resolve_voice(
    voice_query: str,
    cosyvoice_root: Optional[Path] = None,
    *,
    preset: Optional[str] = None,
    mode: Optional[str] = None,
) -> Dict[str, Any]:
    """Resolve a voice by exact ID or unique prefix (e.g. 'V027' -> full V027 ID) and verify reference WAV.

    `preset`/`mode` describe the expression layer bound into the task. Catalog defaults stay
    zero_shot for callers that do not opt in; the v2 narration pipeline always passes the
    unified calm_explain/instruct2 values.
    """
    bundled_default = load_bundled_catalog().get("default_voice_id") or DEFAULT_VOICE_ID
    catalog = merged_voice_catalog(cosyvoice_root)
    query = (voice_query or "").strip() or bundled_default
    if query in catalog:
        chosen_id = query
    else:
        matches = [vid for vid in catalog if vid.startswith(query)]
        if len(matches) == 1:
            chosen_id = matches[0]
        elif len(matches) > 1:
            raise ValueError(f"音色前缀 '{query}' 匹配到多个条目：{matches[:5]}，请提供更精确的 voice_id")
        else:
            raise ValueError(f"未在精选或本机音色库中找到音色：'{query}'。请运行 scripts/list_voices.py 查看可用音色。")

    entry = dict(catalog[chosen_id])
    ref_path = Path(entry["reference_audio_abs"])
    if not ref_path.is_file():
        bundled_fallback = entry.get("bundled_reference_audio_abs")
        if bundled_fallback and Path(bundled_fallback).is_file():
            ref_path = Path(bundled_fallback)
        else:
            raise FileNotFoundError(f"音色 '{chosen_id}' 缺少参考音频文件：{ref_path}")

    actual_sha = sha256(ref_path)
    expected_sha = entry.get("reference_sha256")
    if expected_sha and entry.get("source") == "bundled_curated" and actual_sha != expected_sha:
        raise ValueError(f"内置精选音色 '{chosen_id}' 的参考音频校验失败（SHA-256 不匹配）：{ref_path}")

    return {
        "provider": "Fun-CosyVoice3",
        "voice_id": chosen_id,
        "display_name": entry.get("display_name") or chosen_id,
        "preset": str(preset or SAFE_NARRATION_PRESET),
        "mode": str(mode or "zero_shot"),
        "source": entry.get("source", "bundled_curated"),
        "bundled_curated": bool(entry.get("bundled_curated", False)),
        "reference_audio": str(ref_path.resolve()),
        "reference_sha256": actual_sha,
        "reference_text": str(entry["reference_text"]),
    }


def verify_bundled_voices() -> List[Dict[str, Any]]:
    """Verify all bundled curated narration WAVs exist and match recorded SHA-256."""
    bundled = load_bundled_catalog()["voices"]
    results = []
    for vid, entry in bundled.items():
        ref = Path(entry["reference_audio_abs"])
        exists = ref.is_file()
        actual = sha256(ref) if exists else ""
        expected = str(entry.get("reference_sha256") or "")
        ok = exists and (not expected or actual == expected)
        results.append({
            "voice_id": vid,
            "display_name": entry.get("display_name", vid),
            "recommended_default": bool(entry.get("recommended_default", False)),
            "exists": exists,
            "sha256_ok": ok,
            "size_bytes": ref.stat().st_size if exists else 0,
            "path": str(ref),
        })
    return results
