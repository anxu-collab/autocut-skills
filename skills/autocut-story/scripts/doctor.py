#!/usr/bin/env python
"""Environment and local model readiness checker (with structured remediation & local config save) for autocut-story."""
from __future__ import annotations

import argparse
import importlib
import os
import platform
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any, Dict, List, Optional

SCRIPTS_DIR = Path(__file__).resolve().parent
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

from lib.runtime import (
    LOCAL_CONFIG_PATH,
    SKILL_ROOT,
    find_executable,
    load_config,
    print_json_result,
    save_local_config,
)


def check_package(module_name: str, pip_name: str, required: bool = True) -> Dict[str, Any]:
    try:
        mod = importlib.import_module(module_name)
        return {
            "name": pip_name,
            "module": module_name,
            "ok": True,
            "version": getattr(mod, "__version__", "installed"),
            "required": required,
        }
    except Exception as exc:
        return {
            "name": pip_name,
            "module": module_name,
            "ok": False,
            "error": f"{type(exc).__name__}: {exc}",
            "required": required,
        }


def query_nvidia_smi(cfg: Dict[str, Any]) -> Dict[str, Any]:
    gpu_cfg = (cfg.get("story") or {}).get("gpu") or {}
    max_mem = int(gpu_cfg.get("max_memory_mib", 6000) or 0)
    max_util = int(gpu_cfg.get("max_utilization_pct", 95) or 100)
    info: Dict[str, Any] = {
        "available": False,
        "memory_used_mib": None,
        "memory_total_mib": None,
        "utilization_pct": None,
        "max_memory_mib_limit": max_mem,
        "max_utilization_pct_limit": max_util,
        "gate_ok": True,
        "busy_reason": None,
    }
    try:
        row = subprocess.check_output(
            [
                "nvidia-smi",
                "--query-gpu=memory.used,memory.total,utilization.gpu",
                "--format=csv,noheader,nounits",
            ],
            text=True,
            encoding="utf8",
            errors="replace",
            timeout=10,
        ).splitlines()[0]
        used, total, util = (int(part.strip()) for part in row.split(",")[:3])
        info["available"] = True
        info["memory_used_mib"] = used
        info["memory_total_mib"] = total
        info["utilization_pct"] = util
        if max_mem > 0 and used > max_mem:
            info["gate_ok"] = False
            info["busy_reason"] = f"GPU memory busy: {used} MiB > limit {max_mem} MiB"
        elif util > max_util:
            info["gate_ok"] = False
            info["busy_reason"] = f"GPU utilization busy: {util}% > limit {max_util}%"
    except Exception as exc:
        info["error"] = f"{type(exc).__name__}: {exc}"
    return info


def check_disk_space(target_path: Optional[str], min_free_gb: float = 5.0) -> Dict[str, Any]:
    probe = Path(target_path).expanduser().resolve() if target_path else SKILL_ROOT
    while not probe.exists() and probe.parent != probe:
        probe = probe.parent
    try:
        usage = shutil.disk_usage(probe)
        free_gb = round(usage.free / (1024 ** 3), 2)
        total_gb = round(usage.total / (1024 ** 3), 2)
        return {
            "path": str(probe),
            "free_gb": free_gb,
            "total_gb": total_gb,
            "min_recommended_gb": min_free_gb,
            "ok": free_gb >= min_free_gb,
        }
    except Exception as exc:
        return {
            "path": str(probe),
            "free_gb": None,
            "total_gb": None,
            "min_recommended_gb": min_free_gb,
            "ok": True,
            "error": f"{type(exc).__name__}: {exc}",
        }


def detect_execution_context() -> Dict[str, Any]:
    sys_name = platform.system().lower()
    cwd_str = str(Path.cwd())
    in_docker = Path("/.dockerenv").exists()
    hints: List[str] = []
    if in_docker:
        hints.append("docker_container")
    if os.environ.get("AWS_EXECUTION_ENV") or os.environ.get("AGENTCORE_SESSION_ID"):
        hints.append("cloud_sandbox")
    return {
        "os": sys_name,
        "platform": platform.platform(),
        "python_executable": sys.executable,
        "skill_root": str(SKILL_ROOT),
        "cwd": cwd_str,
        "local_config_path": str(LOCAL_CONFIG_PATH),
        "local_config_exists": LOCAL_CONFIG_PATH.is_file(),
        "likely_sandbox": bool(hints),
        "sandbox_hints": hints,
    }


def build_remediation(
    *,
    ffmpeg_bin: Optional[str],
    ffprobe_bin: Optional[str],
    missing_required: List[str],
    models: Dict[str, Dict[str, Any]],
    cuda_available: bool,
    nvenc_ok: bool,
    nvidia_info: Dict[str, Any],
    disk_info: Dict[str, Any],
    exec_ctx: Dict[str, Any],
) -> List[Dict[str, Any]]:
    items: List[Dict[str, Any]] = []
    is_win = exec_ctx["os"] == "windows"
    is_mac = exec_ctx["os"] == "darwin"

    if exec_ctx["likely_sandbox"]:
        items.append({
            "id": "execution_environment",
            "severity": "warning",
            "category": "runtime",
            "message": "Detected container/cloud-sandbox environment. Local episode videos, GPU, and large weights usually live on the user's host machine.",
            "agent_action": "Verify with the user whether scripts should run on their local desktop device instead of the cloud sandbox.",
            "fallback_option": "Only proceed inside sandbox if source videos and all 3 local models are mounted here (CPU mode).",
        })

    if not ffmpeg_bin or not ffprobe_bin:
        missing_bins = [n for n, v in (("ffmpeg", ffmpeg_bin), ("ffprobe", ffprobe_bin)) if not v]
        install_cmd = (
            "winget install Gyan.FFmpeg"
            if is_win
            else ("brew install ffmpeg" if is_mac else "sudo apt-get update && sudo apt-get install -y ffmpeg")
        )
        items.append({
            "id": "ffmpeg_missing",
            "severity": "blocker",
            "category": "executable",
            "missing": missing_bins,
            "env_vars": ["AUTOCUT_FFMPEG", "AUTOCUT_FFPROBE"],
            "agent_action": "Search common local install directories for existing ffmpeg/ffprobe binaries first; if found, persist via `doctor.py --ffmpeg <path> --ffprobe <path> --save-local`. Otherwise ask user permission before installing.",
            "suggested_command": install_cmd,
            "save_command": "python scripts/doctor.py --ffmpeg \"<FFMPEG_PATH>\" --ffprobe \"<FFPROBE_PATH>\" --save-local",
            "fallback_option": None,
        })

    if missing_required:
        req_file = str((SKILL_ROOT / "requirements.txt").resolve())
        items.append({
            "id": "python_packages_missing",
            "severity": "blocker",
            "category": "python_packages",
            "missing": missing_required,
            "agent_action": "Confirm the active Python environment with the user, then ask confirmation before running pip install.",
            "suggested_command": f"\"{sys.executable}\" -m pip install -r \"{req_file}\"",
            "partial_install_command": f"\"{sys.executable}\" -m pip install " + " ".join(missing_required),
            "fallback_option": "If user has a dedicated conda/venv with these packages already installed, run all scripts using that Python executable.",
        })

    model_specs = {
        "vocal_remover_weights": {
            "env_var": "AUTOCUT_VOCAL_REMOVER_WEIGHTS",
            "expected_layout": "<models_dir>/vocal_remover/baseline.pth (single PyTorch .pth file, ~56 MB)",
            "flag": "--vocal-remover-weights",
            "download_hint": "tsurumeso/vocal-remover v5.1.0 baseline.pth (or ask user for existing local path; alternative fallback: story.separate.engine=demucs with htdemucs).",
            "fallback_option": "Set story.separate.engine=demucs in configs/local.yaml if demucs is installed.",
        },
        "asr_faster_whisper": {
            "env_var": "AUTOCUT_ASR_MODEL",
            "expected_layout": "<models_dir>/faster-whisper-medium/ (CTranslate2 folder containing model.bin, config.json, tokenizer.json)",
            "flag": "--asr-model",
            "download_hint": "Systran/faster-whisper-medium (HuggingFace / ModelScope mirror), or point to an existing local faster-whisper CTranslate2 folder.",
            "fallback_option": None,
        },
        "diarize_campplus": {
            "env_var": "AUTOCUT_DIARIZE_MODEL",
            "expected_layout": "<models_dir>/campplus_cn_common/ (FunASR CAM++ folder containing campplus_cn_common.pt and configuration.json)",
            "flag": "--diarize-model",
            "download_hint": "iic/speech_campplus_sv_zh-cn_16k-common (ModelScope), or point to an existing local campplus_cn_common folder.",
            "fallback_option": None,
        },
    }
    for key, state in models.items():
        if not state["ok"]:
            spec = model_specs[key]
            items.append({
                "id": f"model_missing_{key}",
                "severity": "blocker",
                "category": "model",
                "model_key": key,
                "checked_path": state["path"],
                "env_var": spec["env_var"],
                "shared_env_var": "AUTOCUT_MODELS_DIR",
                "expected_layout": spec["expected_layout"],
                "agent_action": "First search likely local folders (workspace, parent folders, user home/models) for existing weights; if not found, ask the user for the local path or permission to download, then persist via `--save-local`.",
                "suggested_command": f"python scripts/doctor.py {spec['flag']} \"<LOCAL_PATH>\" --save-local",
                "download_hint": spec["download_hint"],
                "fallback_option": spec["fallback_option"],
            })

    if not cuda_available or not nvenc_ok:
        items.append({
            "id": "gpu_fallback_advisory",
            "severity": "warning",
            "category": "gpu",
            "cuda_available": cuda_available,
            "h264_nvenc": nvenc_ok,
            "message": "CUDA GPU and/or h264_nvenc is unavailable; pipeline can still run in CPU / libx264 fallback mode (slower).",
            "agent_action": "Inform the user clearly that GPU acceleration is unavailable and ask whether to save CPU/libx264 defaults to configs/local.yaml.",
            "suggested_command": "python scripts/doctor.py --cpu-fallback --save-local",
            "fallback_option": "Pass `--codec libx264` to step4_analyze.py / step5_render.py and set separate/asr/diarize device=cpu, asr.compute_type=int8.",
        })
    elif nvidia_info.get("available") and not nvidia_info.get("gate_ok"):
        items.append({
            "id": "gpu_busy",
            "severity": "warning",
            "category": "gpu",
            "message": nvidia_info.get("busy_reason"),
            "agent_action": "Ask the user to close heavy GPU workloads or wait until VRAM/utilization drops below configured thresholds before running Step 3/4/5.",
            "fallback_option": "Adjust story.gpu.max_memory_mib / max_utilization_pct in configs/local.yaml only if user confirms sufficient free VRAM.",
        })

    if disk_info.get("ok") is False:
        items.append({
            "id": "disk_space_low",
            "severity": "warning",
            "category": "disk",
            "message": f"Only {disk_info.get('free_gb')} GB free at {disk_info.get('path')} (recommended >= {disk_info.get('min_recommended_gb')} GB).",
            "agent_action": "Recommend selecting a `--work-root` on a drive with more free space.",
            "fallback_option": None,
        })

    return items


def persist_local_overrides(args) -> Optional[str]:
    overrides: Dict[str, Any] = {}
    if args.ffmpeg:
        overrides.setdefault("env", {})["ffmpeg"] = str(Path(args.ffmpeg).expanduser().resolve())
    if args.ffprobe:
        overrides.setdefault("env", {})["ffprobe"] = str(Path(args.ffprobe).expanduser().resolve())
    if args.vocal_remover_weights:
        overrides.setdefault("story", {}).setdefault("separate", {}).setdefault("vocal_remover", {})["weights"] = str(
            Path(args.vocal_remover_weights).expanduser().resolve()
        )
    if args.asr_model:
        overrides.setdefault("story", {}).setdefault("asr", {})["model"] = str(
            Path(args.asr_model).expanduser().resolve()
        )
    if args.diarize_model:
        overrides.setdefault("story", {}).setdefault("diarize", {})["model_dir"] = str(
            Path(args.diarize_model).expanduser().resolve()
        )
    if args.models_dir:
        base = Path(args.models_dir).expanduser().resolve()
        vr = overrides.setdefault("story", {}).setdefault("separate", {}).setdefault("vocal_remover", {})
        if "weights" not in vr:
            for rel in ("vocal_remover/baseline.pth", "baseline.pth", "vocal_remover/models/baseline.pth"):
                cand = (base / rel).resolve()
                if cand.is_file():
                    vr["weights"] = str(cand)
                    break
        asr = overrides.setdefault("story", {}).setdefault("asr", {})
        if "model" not in asr and (base / "faster-whisper-medium").is_dir():
            asr["model"] = str((base / "faster-whisper-medium").resolve())
        diarize = overrides.setdefault("story", {}).setdefault("diarize", {})
        if "model_dir" not in diarize and (base / "campplus_cn_common").is_dir():
            diarize["model_dir"] = str((base / "campplus_cn_common").resolve())
    if args.cpu_fallback:
        story = overrides.setdefault("story", {})
        story.setdefault("separate", {})["device"] = "cpu"
        story.setdefault("asr", {})["device"] = "cpu"
        story.setdefault("asr", {})["compute_type"] = "int8"
        story.setdefault("diarize", {})["device"] = "cpu"
        story.setdefault("render", {})["codec"] = "libx264"

    if not overrides:
        return None
    saved_path = save_local_config(overrides)
    return str(saved_path.resolve())


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(
        description="Check FFmpeg, Python packages, GPU/VRAM, disk space, and local model paths for autocut-story."
    )
    parser.add_argument("--config", default=None, help="Optional YAML config override")
    parser.add_argument("--models-dir", default=None, help="Directory containing local model weights")
    parser.add_argument("--work-root", default=None, help="Optional target work-root to check disk space against")
    parser.add_argument("--min-disk-gb", type=float, default=5.0, help="Recommended minimum free disk space in GB")
    parser.add_argument("--ffmpeg", default=None, help="Explicit ffmpeg executable path")
    parser.add_argument("--ffprobe", default=None, help="Explicit ffprobe executable path")
    parser.add_argument("--vocal-remover-weights", default=None, help="Explicit vocal_remover baseline.pth path")
    parser.add_argument("--asr-model", default=None, help="Explicit faster-whisper-medium directory path")
    parser.add_argument("--diarize-model", default=None, help="Explicit campplus_cn_common directory path")
    parser.add_argument("--cpu-fallback", action="store_true", help="Configure CPU + libx264 fallback when saving local config")
    parser.add_argument("--save-local", action="store_true",
                        help="Persist provided path/device overrides into configs/local.yaml (auto-excluded from packaged zip)")
    args = parser.parse_args(argv)

    saved_local_config: Optional[str] = None
    if args.save_local:
        saved_local_config = persist_local_overrides(args)

    cfg = load_config(
        args.config,
        models_dir=args.models_dir,
        ffmpeg=args.ffmpeg,
        ffprobe=args.ffprobe,
    )
    if args.vocal_remover_weights:
        cfg["story"]["separate"]["vocal_remover"]["weights"] = str(Path(args.vocal_remover_weights).expanduser().resolve())
    if args.asr_model:
        cfg["story"]["asr"]["model"] = str(Path(args.asr_model).expanduser().resolve())
    if args.diarize_model:
        cfg["story"]["diarize"]["model_dir"] = str(Path(args.diarize_model).expanduser().resolve())

    ffmpeg_bin = find_executable(cfg["env"]["ffmpeg"])
    ffprobe_bin = find_executable(cfg["env"]["ffprobe"])

    packages: List[Dict[str, Any]] = [
        check_package("yaml", "PyYAML", True),
        check_package("numpy", "numpy", True),
        check_package("soundfile", "soundfile", True),
        check_package("PIL", "Pillow", True),
        check_package("torch", "torch", True),
        check_package("librosa", "librosa", True),
        check_package("sklearn", "scikit-learn", True),
        check_package("faster_whisper", "faster-whisper", True),
        check_package("funasr", "funasr", True),
        check_package("matplotlib", "matplotlib", False),
    ]

    cuda_available = False
    cuda_device = ""
    try:
        import torch
        cuda_available = bool(torch.cuda.is_available())
        if cuda_available:
            cuda_device = str(torch.cuda.get_device_name(0))
    except Exception:
        pass

    nvenc_ok = False
    if ffmpeg_bin:
        try:
            enc = subprocess.check_output(
                [ffmpeg_bin, "-hide_banner", "-encoders"],
                text=True,
                encoding="utf8",
                errors="replace",
                timeout=15,
            )
            nvenc_ok = "h264_nvenc" in enc
        except Exception:
            pass

    nvidia_info = query_nvidia_smi(cfg)
    disk_info = check_disk_space(args.work_root, min_free_gb=float(args.min_disk_gb))
    exec_ctx = detect_execution_context()

    vr_weights = Path(cfg["story"]["separate"]["vocal_remover"]["weights"])
    asr_dir = Path(cfg["story"]["asr"]["model"])
    diarize_dir = Path(cfg["story"]["diarize"]["model_dir"])
    models = {
        "vocal_remover_weights": {"path": str(vr_weights), "ok": vr_weights.is_file()},
        "asr_faster_whisper": {"path": str(asr_dir), "ok": asr_dir.is_dir() and any(asr_dir.iterdir())},
        "diarize_campplus": {"path": str(diarize_dir), "ok": diarize_dir.is_dir() and any(diarize_dir.iterdir())},
    }

    missing_required = [p["name"] for p in packages if p["required"] and not p["ok"]]
    missing_models = [k for k, v in models.items() if not v["ok"]]
    ready = bool(ffmpeg_bin and ffprobe_bin and not missing_required and not missing_models)

    remediation = build_remediation(
        ffmpeg_bin=ffmpeg_bin,
        ffprobe_bin=ffprobe_bin,
        missing_required=missing_required,
        models=models,
        cuda_available=cuda_available,
        nvenc_ok=nvenc_ok,
        nvidia_info=nvidia_info,
        disk_info=disk_info,
        exec_ctx=exec_ctx,
    )

    print_json_result({
        "status": "ok" if ready else "incomplete",
        "ready": ready,
        "python": sys.version.split()[0],
        "execution_context": exec_ctx,
        "saved_local_config": saved_local_config,
        "executables": {"ffmpeg": ffmpeg_bin, "ffprobe": ffprobe_bin},
        "gpu": {
            "cuda_available": cuda_available,
            "device_name": cuda_device,
            "h264_nvenc": nvenc_ok,
            "nvidia_smi": nvidia_info,
            "recommended_codec": "h264_nvenc" if (cuda_available and nvenc_ok) else "libx264",
            "recommended_device": "cuda" if cuda_available else "cpu",
        },
        "disk": disk_info,
        "packages": packages,
        "models": models,
        "missing_required_packages": missing_required,
        "missing_models": missing_models,
        "remediation": remediation,
        "llm_and_image_mode": "100% agent-provided (zero remote API keys required)",
    })
    return 0 if ready else 1


if __name__ == "__main__":
    raise SystemExit(main())
