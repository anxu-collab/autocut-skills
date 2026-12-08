"""Core runtime utilities: config loading, atomic JSON, SHA-256, title sanitization, GPU gate, and process isolation."""
from __future__ import annotations

import copy
import ctypes
import hashlib
import json
import logging
import os
import re
import shutil
import signal
import subprocess
import sys
import tempfile
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence

import yaml

LOG = logging.getLogger("autocut_recap.runtime")

SKILL_ROOT = Path(__file__).resolve().parents[2]
SCRIPTS_DIR = Path(__file__).resolve().parents[1]
VENDOR_RECAP_DIR = SKILL_ROOT / "vendor" / "video-recap"
VOICES_DIR = SKILL_ROOT / "voices"
DEFAULT_CONFIG_PATH = SKILL_ROOT / "configs" / "default.yaml"
LOCAL_CONFIG_PATH = SKILL_ROOT / "configs" / "local.yaml"

_WIN_JOB_HANDLE = None


def now_iso() -> str:
    return datetime.now().isoformat(timespec="seconds")


def atomic_write_json(path: Path, value: Any) -> Path:
    """Write JSON atomically using temp file + fsync + os.replace."""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(dir=str(path.parent), prefix=path.name + ".", suffix=".part")
    tmp = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(value, handle, ensure_ascii=False, indent=2)
            handle.flush()
            try:
                os.fsync(handle.fileno())
            except OSError:
                pass
        os.replace(tmp, path)
    finally:
        if tmp.exists():
            tmp.unlink(missing_ok=True)
    return path


def read_json(path: Path) -> Optional[Dict[str, Any]]:
    path = Path(path)
    if not path.is_file():
        return None
    return json.loads(path.read_text(encoding="utf-8-sig"))


def sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with Path(path).open("rb") as handle:
        for chunk in iter(lambda: handle.read(1 << 20), b""):
            digest.update(chunk)
    return digest.hexdigest()


def safe_relative_path(path: Path, base: Path) -> str:
    """Reference a file relative to `base` when possible, otherwise keep an absolute path.

    design-v2/03 §3 defines relative bases for each artifact. On Windows, os.path.relpath
    raises ValueError for paths on different drives (e.g. source E: and workspace F:);
    such paths must degrade to a resolvable absolute path, never a fabricated relative one.
    Returned strings always use forward slashes for stable YAML records.
    """
    path = Path(path)
    base = Path(base)
    try:
        rel = os.path.relpath(path, base)
    except ValueError:
        return str(path.resolve()).replace("\\", "/")
    return Path(rel).as_posix()


def sanitize_title_dirname(title: str, max_len: int = 60) -> str:
    """Convert a Chinese/English drama title into a safe Windows/POSIX directory or file stem."""
    cleaned = re.sub(r'[<>:"/\\|?*\x00-\x1f]+', "_", str(title or "").strip())
    cleaned = re.sub(r"\s+", " ", cleaned).strip(" ._-")
    return cleaned[:max_len].strip(" ._-")


def print_json_result(payload: Dict[str, Any]) -> None:
    sys.stdout.write(json.dumps(payload, ensure_ascii=False, indent=2) + "\n")
    sys.stdout.flush()


def _deep_merge(base: Dict[str, Any], override: Dict[str, Any]) -> Dict[str, Any]:
    out = copy.deepcopy(base)
    for k, v in (override or {}).items():
        if isinstance(v, dict) and isinstance(out.get(k), dict):
            out[k] = _deep_merge(out[k], v)
        else:
            out[k] = copy.deepcopy(v)
    return out


def discover_cosyvoice_root(configured: str = "") -> Optional[Path]:
    """Auto-discover local Fun-CosyVoice3 installation without hardcoding a single drive."""
    candidates: List[Path] = []
    env_val = os.environ.get("AUTOCUT_COSYVOICE_ROOT", "").strip()
    if env_val:
        candidates.append(Path(env_val).expanduser())
    if configured and str(configured).strip():
        candidates.append(Path(str(configured)).expanduser())
    candidates.extend([
        SKILL_ROOT / "models" / "Fun-CosyVoice3",
        Path("F:/AI/Fun-CosyVoice3"),
        Path("D:/AI/Fun-CosyVoice3"),
        Path("E:/AI/Fun-CosyVoice3"),
        Path.home() / "Fun-CosyVoice3",
        Path.home() / "AI" / "Fun-CosyVoice3",
    ])
    for cand in candidates:
        try:
            resolved = cand.resolve()
        except OSError:
            continue
        if (resolved / "app" / "engine.py").is_file():
            return resolved
    return None


def discover_tts_python(cosyvoice_root: Optional[Path], configured: str = "") -> Optional[Path]:
    """Resolve the Python executable inside Fun-CosyVoice3's dedicated CUDA venv."""
    candidates: List[Path] = []
    env_val = os.environ.get("AUTOCUT_RECAP_TTS_PYTHON", "").strip()
    if env_val:
        candidates.append(Path(env_val).expanduser())
    if configured and str(configured).strip():
        candidates.append(Path(str(configured)).expanduser())
    if cosyvoice_root is not None:
        candidates.extend([
            cosyvoice_root / "env" / "python.exe",
            cosyvoice_root / "env" / "bin" / "python",
            cosyvoice_root / ".venv" / "Scripts" / "python.exe",
            cosyvoice_root / ".venv" / "bin" / "python",
            cosyvoice_root / "venv" / "Scripts" / "python.exe",
            cosyvoice_root / "venv" / "bin" / "python",
        ])
    for cand in candidates:
        if cand.is_file():
            return cand.resolve()
    return None


def resolve_binary(name: str, configured: str = "") -> str:
    env_key = f"AUTOCUT_{name.upper()}"
    env_val = os.environ.get(env_key, "").strip()
    if env_val and Path(env_val).is_file():
        return str(Path(env_val).resolve())
    if configured and configured != name:
        p = Path(configured).expanduser()
        if p.is_file():
            return str(p.resolve())
    found = shutil.which(configured or name)
    if found:
        return found
    return configured or name


def _apply_v2_config_aliases(cfg: Dict[str, Any]) -> None:
    """Surface v2 runtime./voice. keys onto legacy env./recap. keys (dual compatibility)."""
    env_cfg = cfg.setdefault("env", {})
    runtime_cfg = cfg.setdefault("runtime", {})
    voice_cfg = cfg.setdefault("voice", {})
    recap_v2 = cfg.setdefault("recap", {})
    if runtime_cfg.get("ffmpeg"):
        env_cfg["ffmpeg"] = str(runtime_cfg["ffmpeg"])
    if runtime_cfg.get("ffprobe"):
        env_cfg["ffprobe"] = str(runtime_cfg["ffprobe"])
    if runtime_cfg.get("tts_python"):
        recap_v2["tts_python"] = str(runtime_cfg["tts_python"])
    if runtime_cfg.get("cosyvoice_root"):
        recap_v2["cosyvoice_root"] = str(runtime_cfg["cosyvoice_root"])
    if runtime_cfg.get("controller_python"):
        recap_v2["controller_python"] = str(runtime_cfg["controller_python"])
    if runtime_cfg.get("timeouts_sec"):
        recap_v2["timeouts_sec"] = dict(runtime_cfg["timeouts_sec"])
    if cfg.get("asr_python"):
        recap_v2["asr_python"] = str(cfg["asr_python"])
    if voice_cfg:
        if voice_cfg.get("id"):
            recap_v2["default_voice"] = str(voice_cfg["id"])
        if voice_cfg.get("preset"):
            recap_v2["default_preset"] = str(voice_cfg["preset"])
        if voice_cfg.get("mode"):
            recap_v2["voice_mode"] = str(voice_cfg["mode"])
        if voice_cfg.get("speed") is not None:
            recap_v2["tts_speed"] = float(voice_cfg["speed"])
        if voice_cfg.get("sentence_gap_ms") is not None:
            recap_v2["tts_sentence_gap_ms"] = int(voice_cfg["sentence_gap_ms"])
        if voice_cfg.get("seed") is not None:
            recap_v2["tts_seed"] = int(voice_cfg["seed"])
        if voice_cfg.get("reference_audio"):
            recap_v2["voice_reference_audio"] = str(voice_cfg["reference_audio"])
        if voice_cfg.get("reference_text"):
            recap_v2["voice_reference_text"] = str(voice_cfg["reference_text"])
        if voice_cfg.get("reference_sha256"):
            recap_v2["voice_reference_sha256"] = str(voice_cfg["reference_sha256"])


def load_config(config_path: Optional[str] = None) -> Dict[str, Any]:
    """Load default.yaml -> local.yaml (v2 aliases) -> optional --config -> resolution."""
    cfg = yaml.safe_load(DEFAULT_CONFIG_PATH.read_text(encoding="utf-8")) or {}
    if LOCAL_CONFIG_PATH.is_file():
        local = yaml.safe_load(LOCAL_CONFIG_PATH.read_text(encoding="utf-8")) or {}
        cfg = _deep_merge(cfg, local)
    _apply_v2_config_aliases(cfg)
    if config_path:
        custom = yaml.safe_load(Path(config_path).expanduser().read_text(encoding="utf-8")) or {}
        # Normalize only the explicit override's own v2 keys, then merge. Re-applying all
        # aliases to the merged cfg would let local.yaml's runtime.ffmpeg clobber an
        # explicit --config env.ffmpeg override.
        overrides = copy.deepcopy(custom)
        _apply_v2_config_aliases(overrides)
        cfg = _deep_merge(cfg, overrides)

    env_cfg = cfg.setdefault("env", {})
    env_cfg["ffmpeg"] = resolve_binary("ffmpeg", str(env_cfg.get("ffmpeg") or "ffmpeg"))
    env_cfg["ffprobe"] = resolve_binary("ffprobe", str(env_cfg.get("ffprobe") or "ffprobe"))

    recap_cfg = cfg.setdefault("recap", {})
    cosy = discover_cosyvoice_root(str(recap_cfg.get("cosyvoice_root") or ""))
    recap_cfg["cosyvoice_root"] = str(cosy) if cosy else str(recap_cfg.get("cosyvoice_root") or "")
    tts_py = discover_tts_python(cosy, str(recap_cfg.get("tts_python") or ""))
    recap_cfg["tts_python"] = str(tts_py) if tts_py else str(recap_cfg.get("tts_python") or "")
    if not recap_cfg.get("numba_cache_dir"):
        recap_cfg["numba_cache_dir"] = os.environ.get(
            "AUTOCUT_RECAP_NUMBA_CACHE",
            str(Path(tempfile.gettempdir()) / "autocut-recap-numba-cache"),
        )
    return cfg


def query_nvidia_smi(max_memory_mib: int = 6000, max_utilization_pct: int = 95) -> Dict[str, Any]:
    smi = shutil.which("nvidia-smi")
    if not smi:
        return {"available": False, "gate_ok": True, "reason": "nvidia-smi not found"}
    try:
        out = subprocess.check_output(
            [smi, "--query-gpu=name,memory.used,memory.total,utilization.gpu", "--format=csv,noheader,nounits"],
            text=True, encoding="utf-8", errors="replace",
            timeout=10,
        ).strip()
    except Exception as exc:
        return {"available": False, "gate_ok": True, "reason": str(exc)}
    gpus = []
    for line in out.splitlines():
        parts = [p.strip() for p in line.split(",")]
        if len(parts) >= 4:
            used, total, util = int(float(parts[1])), int(float(parts[2])), int(float(parts[3]))
            gpus.append({"name": parts[0], "memory_used_mib": used, "memory_total_mib": total, "utilization_pct": util})
    if not gpus:
        return {"available": False, "gate_ok": True, "reason": "no GPU rows"}
    g0 = gpus[0]
    gate_ok = g0["memory_used_mib"] <= max_memory_mib and g0["utilization_pct"] <= max_utilization_pct
    return {"available": True, "gate_ok": gate_ok, "gpus": gpus, "max_memory_mib": max_memory_mib, "max_utilization_pct": max_utilization_pct}


def require_gpu_ready(cfg: Dict[str, Any]) -> Dict[str, Any]:
    gpu_cfg = cfg.get("gpu") or {}
    info = query_nvidia_smi(
        max_memory_mib=int(gpu_cfg.get("max_memory_mib", 6000)),
        max_utilization_pct=int(gpu_cfg.get("max_utilization_pct", 95)),
    )
    if info.get("available") and not info.get("gate_ok"):
        g0 = info["gpus"][0]
        raise RuntimeError(
            f"GPU busy ({g0['name']}: VRAM {g0['memory_used_mib']} MiB / {info['max_memory_mib']} MiB, "
            f"util {g0['utilization_pct']}% / {info['max_utilization_pct']}%). "
            "Free VRAM or wait for concurrent GPU jobs to finish before running local TTS."
        )
    return info


def _create_windows_kill_on_close_job():
    if os.name != "nt":
        return None
    try:
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        job = kernel32.CreateJobObjectW(None, None)
        if not job:
            return None

        class JOBOBJECT_BASIC_LIMIT_INFORMATION(ctypes.Structure):
            _fields_ = [
                ("PerProcessUserTimeLimit", ctypes.c_int64),
                ("PerJobUserTimeLimit", ctypes.c_int64),
                ("LimitFlags", ctypes.c_uint32),
                ("MinimumWorkingSetSize", ctypes.c_size_t),
                ("MaximumWorkingSetSize", ctypes.c_size_t),
                ("ActiveProcessLimit", ctypes.c_uint32),
                ("Affinity", ctypes.c_size_t),
                ("PriorityClass", ctypes.c_uint32),
                ("SchedulingClass", ctypes.c_uint32),
            ]

        class IO_COUNTERS(ctypes.Structure):
            _fields_ = [(name, ctypes.c_uint64) for name in (
                "ReadOperationCount", "WriteOperationCount", "OtherOperationCount",
                "ReadTransferCount", "WriteTransferCount", "OtherTransferCount",
            )]

        class JOBOBJECT_EXTENDED_LIMIT_INFORMATION(ctypes.Structure):
            _fields_ = [
                ("BasicLimitInformation", JOBOBJECT_BASIC_LIMIT_INFORMATION),
                ("IoInfo", IO_COUNTERS),
                ("ProcessMemoryLimit", ctypes.c_size_t),
                ("JobMemoryLimit", ctypes.c_size_t),
                ("PeakProcessMemoryUsed", ctypes.c_size_t),
                ("PeakJobMemoryUsed", ctypes.c_size_t),
            ]

        info = JOBOBJECT_EXTENDED_LIMIT_INFORMATION()
        # JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE = 0x2000
        info.BasicLimitInformation.LimitFlags = 0x2000
        ok = kernel32.SetInformationJobObject(
            job, 9, ctypes.byref(info), ctypes.sizeof(info)
        )
        if not ok:
            kernel32.CloseHandle(job)
            return None
        return job
    except Exception:
        return None


def run_isolated(
    cmd: Sequence[str],
    *,
    cwd: Optional[Path] = None,
    env: Optional[Dict[str, str]] = None,
    timeout: Optional[float] = None,
    check: bool = True,
) -> subprocess.CompletedProcess:
    """Run a child process inside an isolated OS job/process-group so exit/timeout/crash reclaims 100% of child trees & VRAM."""
    cmd_list = [str(c) for c in cmd]
    if os.name == "nt":
        job = _create_windows_kill_on_close_job()
        proc = subprocess.Popen(
            cmd_list,
            cwd=str(cwd) if cwd else None,
            env=env,
            stdout=sys.stderr,
            stderr=sys.stderr,
        )
        try:
            if job:
                kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
                kernel32.AssignProcessToJobObject(job, int(proc._handle))
            returncode = proc.wait(timeout=timeout)
        except BaseException:
            if job:
                ctypes.WinDLL("kernel32", use_last_error=True).TerminateJobObject(job, 1)
            else:
                proc.kill()
            proc.wait()
            raise
        finally:
            if job:
                ctypes.WinDLL("kernel32", use_last_error=True).CloseHandle(job)
        if check and returncode != 0:
            raise subprocess.CalledProcessError(returncode, cmd_list)
        return subprocess.CompletedProcess(cmd_list, returncode)

    proc = subprocess.Popen(
        cmd_list,
        cwd=str(cwd) if cwd else None,
        env=env,
        stdout=sys.stderr,
        stderr=sys.stderr,
        start_new_session=True,
    )
    try:
        returncode = proc.wait(timeout=timeout)
    except BaseException:
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except OSError:
            proc.kill()
        proc.wait()
        raise
    if check and returncode != 0:
        raise subprocess.CalledProcessError(returncode, cmd_list)
    return subprocess.CompletedProcess(cmd_list, returncode)
