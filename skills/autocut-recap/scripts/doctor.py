#!/usr/bin/env python
"""Pre-flight environment doctor for autocut-recap standalone skill.

v2 contract (references/design-v2/01-environment-and-rules.md):
- every component reports {component, ok, kind, detail, checked_at};
- kind ∈ ok | path_missing | dependency_missing | timeout | capability_missing;
- --save-local persists the v2 local.yaml schema atomically (runtime/voice/validation/asr_python).
"""
from __future__ import annotations

import argparse
import importlib
import os
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any, Dict, List, Optional

import yaml

SCRIPTS_DIR = Path(__file__).resolve().parent
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

from lib.fp import atomic_write_yaml
from lib.manju import emotion_preset_info
from lib.runtime import (
    LOCAL_CONFIG_PATH,
    SKILL_ROOT,
    VENDOR_RECAP_DIR,
    _deep_merge,
    discover_cosyvoice_root,
    load_config,
    now_iso,
    print_json_result,
    query_nvidia_smi,
)
from lib.voice_catalog import DEFAULT_VOICE_ID, verify_bundled_voices

REQUIRED_PACKAGES = ["yaml", "PIL", "numpy", "soundfile", "packaging", "cv2"]

COMPONENT_NAMES = [
    "controller_python", "tts_python", "ffmpeg", "ffprobe", "cosyvoice_interface",
    "required_local_assets", "voice_reference", "emotion_presets",
]

DEFAULT_TIMEOUTS_SEC = {"analysis": 1800, "tts": 900, "render": 1800}


def _component(name: str, ok: bool, kind: str, detail: str, **extra: Any) -> Dict[str, Any]:
    row: Dict[str, Any] = {
        "component": name,
        "ok": bool(ok),
        "kind": kind,
        "detail": detail,
        "checked_at": now_iso(),
    }
    row.update(extra)
    return row


def _portrait_cv2_ready(module) -> bool:
    """Check the OpenCV pieces actually used by mandatory portrait framing."""
    cascade_dir = getattr(getattr(module, "data", None), "haarcascades", "")
    return (callable(getattr(module, "CascadeClassifier", None))
            and callable(getattr(module, "VideoCapture", None))
            and bool(cascade_dir)
            and (Path(cascade_dir) / "haarcascade_frontalface_default.xml").is_file())


def _check_binary(bin_path: str, component: str) -> Dict[str, Any]:
    """Probe an external binary; classify path_missing / timeout / capability_missing."""
    resolved = shutil.which(bin_path) or (str(Path(bin_path).resolve()) if Path(bin_path).is_file() else "")
    if not resolved:
        return {
            "component": component, "ok": False, "kind": "path_missing",
            "detail": f"binary not found: {bin_path}", "path": bin_path,
            "version": None, "error": f"path not found: {bin_path}", "checked_at": now_iso(),
        }
    try:
        out = subprocess.check_output([resolved, "-version"], text=True, encoding="utf-8", errors="replace",
                                      stderr=subprocess.STDOUT, timeout=10)
        first_line = out.splitlines()[0] if out else ""
        return {
            "component": component, "ok": True, "kind": "ok",
            "detail": first_line, "path": resolved, "version": first_line, "checked_at": now_iso(),
        }
    except subprocess.TimeoutExpired:
        return {
            "component": component, "ok": False, "kind": "timeout",
            "detail": f"{component} -version timed out after 10s", "path": resolved,
            "version": None, "error": "timeout", "checked_at": now_iso(),
        }
    except Exception as exc:
        return {
            "component": component, "ok": False, "kind": "capability_missing",
            "detail": f"{component} failed to execute: {exc}", "path": resolved,
            "version": None, "error": str(exc), "checked_at": now_iso(),
        }


def _check_controller_python() -> Dict[str, Any]:
    exe = sys.executable or "python"
    if not Path(exe).is_file():
        return _component("controller_python", False, "path_missing", f"controller python not found: {exe}", path=exe)
    missing_pkgs = []
    broken_pkgs = []
    for pkg in REQUIRED_PACKAGES:
        try:
            module = importlib.import_module(pkg)
            if pkg == "cv2" and not _portrait_cv2_ready(module):
                raise RuntimeError("OpenCV 缺少 CascadeClassifier、VideoCapture 或 Haar 人脸检测资源")
        except Exception as exc:
            if pkg == "cv2":
                broken_pkgs.append(f"{pkg}: {exc}")
            else:
                missing_pkgs.append(pkg)
    if missing_pkgs or broken_pkgs:
        detail = []
        if missing_pkgs:
            detail.append("missing: " + ", ".join(missing_pkgs))
        if broken_pkgs:
            detail.append("broken: " + "; ".join(broken_pkgs))
        return _component(
            "controller_python", False, "dependency_missing", "; ".join(detail),
            path=exe, missing=missing_pkgs, broken=broken_pkgs,
        )
    version = f"{sys.version_info.major}.{sys.version_info.minor}.{sys.version_info.micro}"
    return _component("controller_python", True, "ok", f"python {version} ({exe})", path=exe, missing=[])


def _check_tts_python(tts_python: str) -> Dict[str, Any]:
    if not tts_python or not Path(tts_python).is_file():
        return _component(
            "tts_python", False, "path_missing",
            f"tts_python not found: {tts_python or '(未配置)'}", path=tts_python, cuda_available=False,
        )
    code = (
        "import json, torch; "
        "print(json.dumps({'torch': torch.__version__, 'cuda': torch.cuda.is_available(), "
        "'device': torch.cuda.get_device_name(0) if torch.cuda.is_available() else None}))"
    )
    env = dict(os.environ, PYTHONNOUSERSITE="1")
    try:
        out = subprocess.check_output([tts_python, "-c", code], text=True, encoding="utf-8",
                                      errors="replace", env=env, timeout=30).strip()
    except subprocess.TimeoutExpired:
        return _component(
            "tts_python", False, "timeout", "tts python torch probe timed out after 30s",
            path=tts_python, cuda_available=False,
        )
    except Exception as exc:
        return _component(
            "tts_python", False, "dependency_missing",
            f"tts python failed to import torch: {exc}", path=tts_python, cuda_available=False,
        )
    import json
    info = json.loads(out.splitlines()[-1])
    if not info.get("cuda"):
        return _component(
            "tts_python", False, "capability_missing",
            f"torch {info.get('torch')} available but CUDA is not usable", path=tts_python, cuda_available=False,
        )
    return _component(
        "tts_python", True, "ok",
        f"torch {info.get('torch')} on {info.get('device')}", path=str(Path(tts_python).resolve()),
        cuda_available=True, **{k: info[k] for k in ("torch", "device") if k in info},
    )


def _check_cosyvoice_interface(configured: str) -> Dict[str, Any]:
    root: Optional[Path] = None
    if configured and str(configured).strip():
        candidate = Path(configured).expanduser()
        if (candidate / "app" / "engine.py").is_file():
            root = candidate
        else:
            root = discover_cosyvoice_root(configured) or candidate
    else:
        root = discover_cosyvoice_root("")
    if root is None:
        return _component(
            "cosyvoice_interface", False, "path_missing",
            "Fun-CosyVoice3 root not found; configure runtime.cosyvoice_root via --cosyvoice-root --save-local",
            root="",
        )
    if not (root / "app" / "engine.py").is_file():
        return _component(
            "cosyvoice_interface", False, "path_missing",
            f"app/engine.py not found under {root}", root=str(root),
        )
    return _component("cosyvoice_interface", True, "ok", f"engine found at {root}", root=str(root))


def _check_required_local_assets(cfg: Dict[str, Any]) -> Dict[str, Any]:
    vendor_entry = VENDOR_RECAP_DIR / "scripts" / "recap.py"
    missing = []
    if not vendor_entry.is_file():
        missing.append(str(vendor_entry))
    try:
        bundled_voices = verify_bundled_voices()
        voices_ok = bool(bundled_voices) and all(v["sha256_ok"] for v in bundled_voices)
    except Exception:
        bundled_voices = []
        voices_ok = False
    if not bundled_voices:
        missing.append(str(SKILL_ROOT / "voices"))
    if missing:
        return _component(
            "required_local_assets", False, "path_missing",
            "missing skill assets: " + ", ".join(missing), missing=missing,
        )
    if not voices_ok:
        return _component(
            "required_local_assets", False, "dependency_missing",
            "bundled curated narration WAVs failed SHA-256 verification under voices/",
        )
    return _component(
        "required_local_assets", True, "ok",
        f"vendor entry + {len(bundled_voices)} curated voices verified",
    )


def _check_voice_reference(cfg: Dict[str, Any]) -> Dict[str, Any]:
    voice_cfg = cfg.get("voice") or {}
    ref = str(voice_cfg.get("reference_audio") or "").strip()
    if not ref:
        return _component(
            "voice_reference", True, "ok",
            "voice.reference_audio not configured; bundled curated voices stay in use",
        )
    ref_path = Path(ref).expanduser()
    if not ref_path.is_file():
        return _component(
            "voice_reference", False, "path_missing", f"reference audio not found: {ref}", path=ref,
        )
    from lib.runtime import sha256 as file_sha256

    digest = file_sha256(ref_path)
    recorded = str(voice_cfg.get("reference_sha256") or "").strip()
    if recorded and recorded != digest:
        return _component(
            "voice_reference", False, "dependency_missing",
            f"reference audio sha256 mismatch (recorded {recorded[:12]}…, actual {digest[:12]}…)", path=str(ref_path),
        )
    return _component(
        "voice_reference", True, "ok", f"reference audio verified ({digest[:12]}…)",
        path=str(ref_path), reference_sha256=digest,
    )


def _check_emotion_presets(cosy_component: Dict[str, Any]) -> Dict[str, Any]:
    root = cosy_component.get("root") or ""
    if not root or not cosy_component.get("ok"):
        return _component(
            "emotion_presets", False, "dependency_missing",
            "emotion presets depend on cosyvoice_interface which is not available", path=str(root or ""),
        )
    presets_path = Path(root) / "app" / "emotion_presets.yaml"
    if not presets_path.is_file():
        return _component(
            "emotion_presets", False, "path_missing",
            f"app/emotion_presets.yaml not found under {root}", path=str(presets_path),
        )
    try:
        presets, _ = emotion_preset_info(Path(root))
    except Exception as exc:
        return _component(
            "emotion_presets", False, "dependency_missing",
            f"emotion_presets.yaml failed to load: {exc}", path=str(presets_path),
        )
    return _component(
        "emotion_presets", True, "ok", f"{len(presets)} emotion presets loaded", path=str(presets_path),
        count=len(presets),
    )


def _check_asr_python(cfg: Dict[str, Any]) -> Dict[str, Any]:
    """Probe a Python with faster_whisper (same logic as step1_init.find_asr_python, 10s timeout)."""
    recap_cfg = cfg.get("recap") or {}
    explicit = str(recap_cfg.get("asr_python") or os.environ.get("AUTOCUT_ASR_PYTHON") or "").strip()
    candidates = [explicit] if explicit else list(dict.fromkeys(filter(None, [sys.executable, shutil.which("python")])))
    probe = 'import importlib.util,sys; sys.exit(0 if importlib.util.find_spec("faster_whisper") else 1)'
    for python in candidates:
        try:
            result = subprocess.run([python, "-c", probe], capture_output=True, text=True,
                                    encoding="utf-8", errors="replace", timeout=10, check=False)
        except subprocess.TimeoutExpired:
            return _component(
                "asr_python", False, "timeout", f"faster_whisper probe timed out after 10s on {python}", path=python,
            )
        except OSError as exc:
            if explicit:
                return _component(
                    "asr_python", False, "path_missing", f"configured asr_python not executable: {exc}", path=python,
                )
            continue
        except Exception as exc:
            return _component(
                "asr_python", False, "capability_missing", f"asr python probe failed: {exc}", path=python,
            )
        if result.returncode == 0:
            return _component(
                "asr_python", True, "ok", f"faster_whisper importable via {python}", path=python,
            )
        if explicit:
            return _component(
                "asr_python", False, "dependency_missing",
                f"faster_whisper not importable in configured asr_python: {python}", path=python,
            )
    return _component(
        "asr_python", False, "dependency_missing",
        "no Python with faster_whisper found; set asr_python in configs/local.yaml or AUTOCUT_ASR_PYTHON",
    )


def _build_v2_local_config(cfg: Dict[str, Any]) -> Dict[str, Any]:
    """Assemble the v2 local.yaml skeleton (design-v2/01 §1), preserving existing keys."""
    runtime = {
        "controller_python": str(Path(sys.executable).resolve()),
        "tts_python": str(cfg["recap"].get("tts_python") or "") or None,
        "cosyvoice_root": str(cfg["recap"].get("cosyvoice_root") or "") or None,
        "ffmpeg": str(cfg["env"].get("ffmpeg") or "ffmpeg"),
        "ffprobe": str(cfg["env"].get("ffprobe") or "ffprobe"),
        "timeouts_sec": dict(DEFAULT_TIMEOUTS_SEC),
    }
    voice = {
        "id": str(cfg["recap"].get("default_voice") or DEFAULT_VOICE_ID),
        "reference_audio": (cfg.get("voice") or {}).get("reference_audio"),
        "reference_sha256": (cfg.get("voice") or {}).get("reference_sha256"),
        "reference_text": (cfg.get("voice") or {}).get("reference_text"),
        "preset": "calm_explain",
        "mode": "instruct2",
        "speed": 1.13,
        "sentence_gap_ms": 100,
        "seed": 2026,
    }
    validation = {
        "status": "pending",
        "checked_at": None,
        "validated_fingerprint": None,
        "components": {name: "pending" for name in COMPONENT_NAMES},
        "error": None,
    }
    return {"schema_version": 1, "runtime": runtime, "voice": voice, "validation": validation, "asr_python": None}


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="Pre-flight check for autocut-recap skill.")
    parser.add_argument("--work-root", default="", help="Optional work root for disk space check")
    parser.add_argument("--min-disk-gb", type=float, default=5.0)
    parser.add_argument("--ffmpeg", default="")
    parser.add_argument("--ffprobe", default="")
    parser.add_argument("--cosyvoice-root", default="")
    parser.add_argument("--tts-python", default="")
    parser.add_argument("--asr-python", default="")
    parser.add_argument("--default-voice", default="")
    parser.add_argument("--genre", choices=["short_drama", "manju"], default="manju", help="旧标签保留为统一流程的兼容别名")
    parser.add_argument("--save-local", action="store_true", help="Persist overrides into configs/local.yaml (v2 schema)")
    parser.add_argument("--config", default=None)
    args = parser.parse_args(argv)
    args.genre = "manju"  # Historical labels share the same readiness requirements.

    if args.save_local and LOCAL_CONFIG_PATH.is_file():
        # Keep legacy env./recap. keys of an existing local.yaml; v2 keys are re-derived below.
        cfg = load_config(args.config)
        cfg["env"]["ffmpeg"] = args.ffmpeg or cfg["env"]["ffmpeg"]
        cfg["env"]["ffprobe"] = args.ffprobe or cfg["env"]["ffprobe"]
        if args.cosyvoice_root:
            cfg["recap"]["cosyvoice_root"] = str(Path(args.cosyvoice_root).expanduser().resolve())
        if args.tts_python:
            cfg["recap"]["tts_python"] = str(Path(args.tts_python).expanduser().resolve())
    else:
        cfg = load_config(args.config)
    if args.ffmpeg:
        cfg["env"]["ffmpeg"] = args.ffmpeg
    if args.ffprobe:
        cfg["env"]["ffprobe"] = args.ffprobe
    if args.cosyvoice_root:
        cfg["recap"]["cosyvoice_root"] = str(Path(args.cosyvoice_root).expanduser().resolve())
    if args.tts_python:
        cfg["recap"]["tts_python"] = str(Path(args.tts_python).expanduser().resolve())
    if args.asr_python:
        cfg["recap"]["asr_python"] = args.asr_python

    components: List[Dict[str, Any]] = []
    components.append(_check_controller_python())
    components.append(_check_tts_python(cfg["recap"].get("tts_python") or ""))
    components.append(_check_binary(cfg["env"]["ffmpeg"], "ffmpeg"))
    components.append(_check_binary(cfg["env"]["ffprobe"], "ffprobe"))
    cosy_component = _check_cosyvoice_interface(str(cfg["recap"].get("cosyvoice_root") or ""))
    components.append(cosy_component)
    components.append(_check_required_local_assets(cfg))
    components.append(_check_voice_reference(cfg))
    components.append(_check_emotion_presets(cosy_component))
    asr_component = _check_asr_python(cfg)
    components.append(asr_component)

    by_name = {c["component"]: c for c in components}
    missing_pkgs = list(by_name["controller_python"].get("missing") or [])
    ffmpeg_info = {
        "ok": by_name["ffmpeg"]["ok"], "path": by_name["ffmpeg"].get("path"),
        "version": by_name["ffmpeg"].get("version"), "kind": by_name["ffmpeg"]["kind"],
        **({"error": by_name["ffmpeg"]["error"]} if by_name["ffmpeg"].get("error") else {}),
    }
    ffprobe_info = {
        "ok": by_name["ffprobe"]["ok"], "path": by_name["ffprobe"].get("path"),
        "version": by_name["ffprobe"].get("version"), "kind": by_name["ffprobe"]["kind"],
        **({"error": by_name["ffprobe"]["error"]} if by_name["ffprobe"].get("error") else {}),
    }
    pkg_status = {pkg: pkg not in missing_pkgs for pkg in REQUIRED_PACKAGES}

    vendor_entry = VENDOR_RECAP_DIR / "scripts" / "recap.py"
    vendor_ok = vendor_entry.is_file()
    bundled_voices = verify_bundled_voices()
    voices_ok = bool(bundled_voices) and all(v["sha256_ok"] for v in bundled_voices)

    configured_cosy = str(cfg["recap"].get("cosyvoice_root") or "").strip()
    cosy_root = cosy_component.get("root") or ""
    cosy_engine_ok = bool(cosy_component["ok"])
    emotion_presets_ok = bool(by_name["emotion_presets"]["ok"])
    emotion_presets_count = int(by_name["emotion_presets"].get("count") or 0)
    emotion_presets_error = None if emotion_presets_ok else by_name["emotion_presets"]["detail"]
    emotion_presets_path = str(Path(cosy_root) / "app" / "emotion_presets.yaml") if cosy_root else ""
    tts_py_info = {
        "ok": by_name["tts_python"]["ok"], "path": by_name["tts_python"].get("path"),
        "cuda_available": bool(by_name["tts_python"].get("cuda_available")),
        "kind": by_name["tts_python"]["kind"], "detail": by_name["tts_python"]["detail"],
    }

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
    if by_name["ffmpeg"]["kind"] == "path_missing" or by_name["ffprobe"]["kind"] == "path_missing":
        remediation.append({
            "id": "ffmpeg_missing",
            "severity": "blocking",
            "message": "FFmpeg/FFprobe path not found. Locate existing binaries and persist via --ffmpeg / --ffprobe --save-local.",
        })
    elif by_name["ffmpeg"]["kind"] == "timeout" or by_name["ffprobe"]["kind"] == "timeout":
        remediation.append({
            "id": "ffmpeg_probe_timeout",
            "severity": "blocking",
            "message": "FFmpeg/FFprobe did not respond within 10s; check antivirus locks or replace the binary.",
        })
    elif not ffmpeg_info["ok"] or not ffprobe_info["ok"]:
        remediation.append({
            "id": "ffmpeg_broken",
            "severity": "blocking",
            "message": "FFmpeg/FFprobe exists but failed to execute; verify the build is runnable on this machine.",
        })
    if missing_pkgs:
        remediation.append({
            "id": "python_packages_missing",
            "severity": "blocking",
            "missing": missing_pkgs,
            "suggested_command": f"{sys.executable} -m pip install -r {SKILL_ROOT / 'requirements.txt'}",
        })
    if not vendor_ok:
        remediation.append({
            "id": "vendor_video_recap_missing",
            "severity": "blocking",
            "message": f"vendor/video-recap entry missing: {vendor_entry}. Reinstall the skill package.",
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
            "severity": "blocking",
            "message": (
                f"Fun-CosyVoice3 is missing valid app/emotion_presets.yaml ({emotion_presets_error or 'not found'})."
            ),
        })
    if not voices_ok:
        remediation.append({
            "id": "bundled_voices_corrupt",
            "severity": "blocking",
            "message": "Bundled curated narration WAVs failed SHA-256 verification under voices/.",
        })
    if not asr_component["ok"]:
        remediation.append({
            "id": "asr_python_missing",
            "severity": "warning",
            "message": (
                "No Python with faster_whisper found; raw-source understanding (Step 1 ASR) will fail until "
                "asr_python is configured via --asr-python --save-local or AUTOCUT_ASR_PYTHON."
            ),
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

    saved_local_config: Optional[str] = None
    if args.save_local:
        v2_local = _build_v2_local_config(cfg)
        v2_local["runtime"]["ffmpeg"] = str(cfg["env"]["ffmpeg"])
        v2_local["runtime"]["ffprobe"] = str(cfg["env"]["ffprobe"])
        v2_local["runtime"]["tts_python"] = str(cfg["recap"].get("tts_python") or "") or None
        v2_local["runtime"]["cosyvoice_root"] = str(cfg["recap"].get("cosyvoice_root") or "") or None
        v2_local["asr_python"] = (
            str(cfg["recap"].get("asr_python") or "")
            or (str(asr_component.get("path")) if asr_component["ok"] and asr_component.get("path") else "")
        ) or None
        v2_local["validation"]["checked_at"] = now_iso()
        for row in components:
            v2_local["validation"]["components"][row["component"]] = "passed" if row["ok"] else "failed"
        if LOCAL_CONFIG_PATH.is_file():
            existing = yaml.safe_load(LOCAL_CONFIG_PATH.read_text(encoding="utf-8")) or {}
            v2_local = _deep_merge(existing, v2_local)
        saved_local_config = str(atomic_write_yaml(LOCAL_CONFIG_PATH, v2_local))

    print_json_result({
        "schema": "autocut_recap_doctor_v2",
        "ready": ready,
        "manju_ready": manju_ready,
        "genre": args.genre,
        "skill": "autocut-recap",
        "skill_root": str(SKILL_ROOT),
        "python": sys.executable,
        "components": components,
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
        "asr_python": {
            "ok": asr_component["ok"], "kind": asr_component["kind"], "path": asr_component.get("path"),
        },
        "gpu": {"nvidia_smi": nvidia_info},
        "disk": {"ok": disk_ok, "path": str(disk_target), "free_gb": free_gb, "min_gb": args.min_disk_gb},
        "saved_local_config": saved_local_config,
        "remediation": remediation,
    })
    return 0 if ready else 1


if __name__ == "__main__":
    raise SystemExit(main())
