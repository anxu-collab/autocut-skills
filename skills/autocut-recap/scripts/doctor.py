#!/usr/bin/env python
"""Pre-flight environment doctor for autocut-recap standalone skill."""
from __future__ import annotations

import argparse
import importlib
import os
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any, Dict, List

import yaml

SCRIPTS_DIR = Path(__file__).resolve().parent
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

from lib.manju import emotion_preset_info
from lib.runtime import (
    LOCAL_CONFIG_PATH,
    SKILL_ROOT,
    VENDOR_RECAP_DIR,
    discover_cosyvoice_root,
    load_config,
    print_json_result,
    query_nvidia_smi,
)
from lib.voice_catalog import DEFAULT_VOICE_ID, verify_bundled_voices

REQUIRED_PACKAGES = ["yaml", "PIL", "numpy", "soundfile", "packaging", "cv2"]


def _portrait_cv2_ready(module) -> bool:
    """Check the OpenCV pieces actually used by mandatory portrait framing."""
    cascade_dir = getattr(getattr(module, "data", None), "haarcascades", "")
    return (callable(getattr(module, "CascadeClassifier", None))
            and callable(getattr(module, "VideoCapture", None))
            and bool(cascade_dir)
            and (Path(cascade_dir) / "haarcascade_frontalface_default.xml").is_file())


def _check_binary(bin_path: str) -> Dict[str, Any]:
    resolved = shutil.which(bin_path) or (str(Path(bin_path).resolve()) if Path(bin_path).is_file() else "")
    if not resolved:
        return {"ok": False, "path": bin_path, "version": None}
    try:
        out = subprocess.check_output([resolved, "-version"], text=True, stderr=subprocess.STDOUT, timeout=10)
        first_line = out.splitlines()[0] if out else ""
        return {"ok": True, "path": resolved, "version": first_line}
    except Exception as exc:
        return {"ok": False, "path": resolved, "error": str(exc)}


def _check_tts_python(tts_python: str) -> Dict[str, Any]:
    if not tts_python or not Path(tts_python).is_file():
        return {"ok": False, "path": tts_python, "cuda_available": False, "error": "tts_python not found"}
    try:
        code = (
            "import json, torch; "
            "print(json.dumps({'torch': torch.__version__, 'cuda': torch.cuda.is_available(), "
            "'device': torch.cuda.get_device_name(0) if torch.cuda.is_available() else None}))"
        )
        env = dict(os.environ, PYTHONNOUSERSITE="1")
        out = subprocess.check_output([tts_python, "-c", code], text=True, env=env, timeout=30).strip()
        import json
        info = json.loads(out.splitlines()[-1])
        return {"ok": bool(info.get("cuda")), "path": str(Path(tts_python).resolve()), **info}
    except Exception as exc:
        return {"ok": False, "path": tts_python, "cuda_available": False, "error": str(exc)}


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="Pre-flight check for autocut-recap skill.")
    parser.add_argument("--work-root", default="", help="Optional work root for disk space check")
    parser.add_argument("--min-disk-gb", type=float, default=5.0)
    parser.add_argument("--ffmpeg", default="")
    parser.add_argument("--ffprobe", default="")
    parser.add_argument("--cosyvoice-root", default="")
    parser.add_argument("--tts-python", default="")
    parser.add_argument("--default-voice", default="")
    parser.add_argument("--genre", choices=["short_drama", "manju"], default="short_drama")
    parser.add_argument("--save-local", action="store_true", help="Persist overrides into configs/local.yaml")
    parser.add_argument("--config", default=None)
    args = parser.parse_args(argv)

    if args.save_local:
        local = yaml.safe_load(LOCAL_CONFIG_PATH.read_text(encoding="utf-8")) if LOCAL_CONFIG_PATH.is_file() else {}
        local = local or {}
        if args.ffmpeg:
            local.setdefault("env", {})["ffmpeg"] = str(Path(args.ffmpeg).expanduser().resolve())
        if args.ffprobe:
            local.setdefault("env", {})["ffprobe"] = str(Path(args.ffprobe).expanduser().resolve())
        if args.cosyvoice_root:
            local.setdefault("recap", {})["cosyvoice_root"] = str(Path(args.cosyvoice_root).expanduser().resolve())
        if args.tts_python:
            local.setdefault("recap", {})["tts_python"] = str(Path(args.tts_python).expanduser().resolve())
        if args.default_voice:
            local.setdefault("recap", {})["default_voice"] = args.default_voice.strip()
        LOCAL_CONFIG_PATH.parent.mkdir(parents=True, exist_ok=True)
        LOCAL_CONFIG_PATH.write_text(yaml.safe_dump(local, allow_unicode=True, sort_keys=False), encoding="utf-8")

    cfg = load_config(args.config)
    if args.ffmpeg:
        cfg["env"]["ffmpeg"] = args.ffmpeg
    if args.ffprobe:
        cfg["env"]["ffprobe"] = args.ffprobe
    if args.cosyvoice_root:
        cfg["recap"]["cosyvoice_root"] = str(Path(args.cosyvoice_root).expanduser().resolve())
    if args.tts_python:
        cfg["recap"]["tts_python"] = str(Path(args.tts_python).expanduser().resolve())

    ffmpeg_info = _check_binary(cfg["env"]["ffmpeg"])
    ffprobe_info = _check_binary(cfg["env"]["ffprobe"])

    pkg_status = {}
    missing_pkgs = []
    for pkg in REQUIRED_PACKAGES:
        try:
            module = importlib.import_module(pkg)
            if pkg == "cv2" and not _portrait_cv2_ready(module):
                raise RuntimeError("OpenCV 缺少 CascadeClassifier、VideoCapture 或 Haar 人脸检测资源")
            pkg_status[pkg] = True
        except Exception:
            pkg_status[pkg] = False
            missing_pkgs.append(pkg)

    vendor_entry = VENDOR_RECAP_DIR / "scripts" / "recap.py"
    vendor_ok = vendor_entry.is_file()

    bundled_voices = verify_bundled_voices()
    voices_ok = bool(bundled_voices) and all(v["sha256_ok"] for v in bundled_voices)

    configured_cosy = str(cfg["recap"].get("cosyvoice_root") or "").strip()
    if configured_cosy:
        cosy_root_path = Path(configured_cosy).expanduser()
        cosy_engine_ok = (cosy_root_path / "app" / "engine.py").is_file()
    else:
        cosy_root_path = discover_cosyvoice_root("")
        cosy_engine_ok = cosy_root_path is not None
    cosy_root = str(cosy_root_path) if cosy_root_path else ""
    emotion_presets_ok = False
    emotion_presets_count = 0
    emotion_presets_error = None
    emotion_presets_path = str(cosy_root_path / "app" / "emotion_presets.yaml") if cosy_root_path else ""
    if cosy_engine_ok and cosy_root_path is not None:
        try:
            presets, _ = emotion_preset_info(cosy_root_path)
            emotion_presets_ok = True
            emotion_presets_count = len(presets)
        except Exception as exc:
            emotion_presets_error = str(exc)
    tts_py_info = _check_tts_python(cfg["recap"].get("tts_python") or "")
    nvidia_info = query_nvidia_smi(
        max_memory_mib=int((cfg.get("gpu") or {}).get("max_memory_mib", 6000)),
        max_utilization_pct=int((cfg.get("gpu") or {}).get("max_utilization_pct", 95)),
    )

    disk_target = Path(args.work_root).expanduser().resolve() if args.work_root else SKILL_ROOT
    while not disk_target.exists() and disk_target.parent != disk_target:
        disk_target = disk_target.parent
    usage = shutil.disk_usage(disk_target)
    free_gb = round(usage.free / (1024 ** 3), 2)
    disk_ok = free_gb >= float(args.min_disk_gb)

    remediation: List[Dict[str, Any]] = []
    if not ffmpeg_info["ok"] or not ffprobe_info["ok"]:
        remediation.append({
            "id": "ffmpeg_missing",
            "severity": "blocking",
            "message": "FFmpeg/FFprobe not found. Locate existing binaries and persist via --ffmpeg / --ffprobe --save-local.",
        })
    if missing_pkgs:
        remediation.append({
            "id": "python_packages_missing",
            "severity": "blocking",
            "missing": missing_pkgs,
            "suggested_command": f"{sys.executable} -m pip install -r {SKILL_ROOT / 'requirements.txt'}",
        })
    if not cosy_engine_ok or not tts_py_info["ok"]:
        remediation.append({
            "id": "cosyvoice_tts_missing",
            "severity": "blocking",
            "message": (
                "Local Fun-CosyVoice3 CUDA engine is required for high-quality narration TTS. "
                "Locate Fun-CosyVoice3 (containing app/engine.py and env/python.exe) and persist via "
                "scripts/doctor.py --cosyvoice-root <DIR> --tts-python <PYTHON> --save-local."
            ),
        })
    if cosy_engine_ok and not emotion_presets_ok:
        remediation.append({
            "id": "cosyvoice_emotion_presets_missing",
            "severity": "blocking" if args.genre == "manju" else "warning",
            "message": (
                f"Fun-CosyVoice3 is missing valid app/emotion_presets.yaml ({emotion_presets_error or 'not found'}). "
                "Standard short_drama works, but --genre manju requires emotion_presets.yaml."
            ),
        })
    if not voices_ok:
        remediation.append({
            "id": "bundled_voices_corrupt",
            "severity": "blocking",
            "message": "Bundled curated narration WAVs failed SHA-256 verification under voices/.",
        })
    if nvidia_info.get("available") and not nvidia_info.get("gate_ok"):
        remediation.append({
            "id": "gpu_busy",
            "severity": "warning",
            "message": "GPU VRAM or utilization exceeds threshold; free VRAM before running TTS.",
        })
    if not disk_ok:
        remediation.append({
            "id": "disk_space_low",
            "severity": "warning",
            "message": f"Free disk space {free_gb} GB < {args.min_disk_gb} GB at {disk_target}.",
        })

    base_ready = all([
        ffmpeg_info["ok"],
        ffprobe_info["ok"],
        not missing_pkgs,
        vendor_ok,
        voices_ok,
        cosy_engine_ok,
        tts_py_info["ok"],
    ])
    manju_ready = bool(base_ready and emotion_presets_ok)
    ready = manju_ready if args.genre == "manju" else base_ready

    print_json_result({
        "ready": ready,
        "manju_ready": manju_ready,
        "genre": args.genre,
        "skill": "autocut-recap",
        "skill_root": str(SKILL_ROOT),
        "python": sys.executable,
        "ffmpeg": ffmpeg_info,
        "ffprobe": ffprobe_info,
        "python_packages": pkg_status,
        "vendor_video_recap": {"ok": vendor_ok, "entry": str(vendor_entry)},
        "curated_voices": {
            "ok": voices_ok,
            "default_voice": cfg["recap"].get("default_voice", DEFAULT_VOICE_ID),
            "preset": "short_video_stable",
            "bundled": bundled_voices,
        },
        "cosyvoice": {
            "ok": cosy_engine_ok and tts_py_info["ok"],
            "root": cosy_root,
            "engine_found": cosy_engine_ok,
            "emotion_presets_ok": emotion_presets_ok,
            "emotion_presets_count": emotion_presets_count,
            "emotion_presets_path": emotion_presets_path,
            "emotion_presets_error": emotion_presets_error,
            "tts_python": tts_py_info,
        },
        "gpu": {"nvidia_smi": nvidia_info},
        "disk": {"ok": disk_ok, "path": str(disk_target), "free_gb": free_gb, "min_gb": args.min_disk_gb},
        "saved_local_config": str(LOCAL_CONFIG_PATH) if args.save_local else None,
        "remediation": remediation,
    })
    return 0 if ready else 1


if __name__ == "__main__":
    raise SystemExit(main())
