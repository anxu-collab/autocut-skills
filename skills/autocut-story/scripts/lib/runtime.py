"""Core runtime utilities: config loading, model discovery, atomic JSON, SHA-256, FFprobe, GPU gate, and process isolation."""
from __future__ import annotations

import collections
import copy
import hashlib
import importlib
import json
import logging
import os
import pickle
import re
import shutil
import subprocess
import sys
import tempfile
import threading
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import yaml

LOG = logging.getLogger("autocut_skill.runtime")

SKILL_ROOT = Path(__file__).resolve().parents[2]
SCRIPTS_DIR = Path(__file__).resolve().parents[1]
DEFAULT_CONFIG_PATH = SKILL_ROOT / "configs" / "default.yaml"
LOCAL_CONFIG_PATH = SKILL_ROOT / "configs" / "local.yaml"
EPISODE_PATTERN = re.compile(r"(\d+)(?!.*\d)")

_SHA_CACHE: Dict[tuple, str] = {}
_TREE_SHA_CACHE: Dict[tuple, str] = {}
_JOB = None


def now_iso() -> str:
    return datetime.now().isoformat(timespec="seconds")


def norm_dir(path: Any) -> str:
    return os.path.normcase(str(Path(path).resolve()))


def series_code_for(source_dir: Any) -> str:
    """Deterministic 12-hex series identifier derived from normalized source_dir."""
    return hashlib.sha256(norm_dir(source_dir).encode("utf-8")).hexdigest()[:12]


def stamp(payload: Any, source_dir: Any = None) -> Any:
    """Attach series_code to a JSON payload dict if source_dir is available."""
    if isinstance(payload, dict) and source_dir:
        payload.setdefault("series_code", series_code_for(source_dir))
    return payload


def atomic_write_json(path: Path, value: Any) -> Path:
    """Write JSON atomically using temp file + fsync + os.replace."""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(dir=str(path.parent), prefix=path.name + ".", suffix=".part")
    tmp = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf8") as handle:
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
    return json.loads(path.read_text(encoding="utf8"))


def sha256(path: Path) -> str:
    p = Path(path)
    st = p.stat()
    if st.st_size >= 65536:
        key = (str(p.resolve()), st.st_size, st.st_mtime_ns)
        cached = _SHA_CACHE.get(key)
        if cached is not None:
            return cached
    digest = hashlib.sha256()
    with p.open("rb") as handle:
        for block in iter(lambda: handle.read(1 << 20), b""):
            digest.update(block)
    value = digest.hexdigest()
    if st.st_size >= 65536:
        if len(_SHA_CACHE) > 512:
            _SHA_CACHE.clear()
        _SHA_CACHE[key] = value
    return value


def tree_sha256(directory: Path) -> str:
    resolved = Path(directory).resolve()
    files = sorted(p for p in resolved.rglob("*") if p.is_file())
    if not files:
        raise RuntimeError(f"Model directory is empty: {directory}")
    meta_key = (
        str(resolved),
        tuple((p.relative_to(resolved).as_posix(), p.stat().st_size, p.stat().st_mtime_ns) for p in files),
    )
    cached = _TREE_SHA_CACHE.get(meta_key)
    if cached is not None:
        return cached
    digest = hashlib.sha256()
    for item in files:
        digest.update(item.relative_to(resolved).as_posix().encode("utf8"))
        digest.update(b"\0")
        digest.update(bytes.fromhex(sha256(item)))
    value = digest.hexdigest()
    if len(_TREE_SHA_CACHE) > 32:
        _TREE_SHA_CACHE.clear()
    _TREE_SHA_CACHE[meta_key] = value
    return value


def job_id_for(source: Any) -> str:
    path = Path(source).resolve()
    stem = re.sub(r"-[0-9a-fA-F]{8,}$", "", path.name).strip() or path.name
    stem = re.sub(r"[^\w\u4e00-\u9fff.-]+", "_", stem)[:70]
    digest = hashlib.sha256(norm_dir(path).encode("utf8")).hexdigest()[:16]
    return "story_" + stem + "_" + digest


def sanitize_title_dirname(title: str, max_len: int = 60) -> str:
    """Convert a committed Chinese/English series title into a safe Windows/POSIX directory stem."""
    cleaned = re.sub(r'[<>:"/\\|?*\x00-\x1f]+', "_", str(title or "").strip())
    cleaned = re.sub(r"\s+", " ", cleaned).strip(" ._-")
    return cleaned[:max_len].strip(" ._-")


def default_delivery_dir(
    work_root: Path,
    work_dir: Path,
    series_info: Optional[Dict[str, Any]],
    source_dir: Path,
) -> Path:
    """Align default delivery directory name with the committed Step 2 series title."""
    title = sanitize_title_dirname((series_info or {}).get("title") or "")
    if title:
        return Path(work_root) / f"{title}-{series_code_for(source_dir)[:8]}"
    return Path(work_dir) / "delivery"


def resolve_path(value: Any, base: Optional[Path] = None) -> Path:
    path = Path(os.path.expandvars(str(value))).expanduser()
    if path.is_absolute():
        return path
    return ((base or SKILL_ROOT) / path).resolve()


def _deep_merge(base: Dict[str, Any], override: Dict[str, Any]) -> Dict[str, Any]:
    out = copy.deepcopy(base)
    for k, v in (override or {}).items():
        if isinstance(v, dict) and isinstance(out.get(k), dict):
            out[k] = _deep_merge(out[k], v)
        else:
            out[k] = copy.deepcopy(v)
    return out


def discover_model_path(kind: str, configured: str = "", models_dir: Optional[str] = None) -> Path:
    """Resolve local model weights cleanly across standalone or host-repo deployments.

    Search order:
    1. Explicit environment variable (AUTOCUT_VOCAL_REMOVER_WEIGHTS / AUTOCUT_ASR_MODEL / AUTOCUT_DIARIZE_MODEL)
    2. Explicit configured path (if non-empty and exists)
    3. Explicit --models-dir / AUTOCUT_MODELS_DIR
    4. <SKILL_ROOT>/models/...
    5. <CWD>/models/... or <CWD>/tools/...
    """
    env_map = {
        "vocal_remover_weights": ("AUTOCUT_VOCAL_REMOVER_WEIGHTS", ["vocal_remover/baseline.pth", "baseline.pth", "vocal_remover/models/baseline.pth"]),
        "asr": ("AUTOCUT_ASR_MODEL", ["faster-whisper-medium"]),
        "diarize": ("AUTOCUT_DIARIZE_MODEL", ["campplus_cn_common"]),
    }
    env_key, rel_candidates = env_map[kind]
    env_val = os.environ.get(env_key, "").strip()
    if env_val:
        return Path(env_val).expanduser().resolve()

    if configured and str(configured).strip():
        cand = resolve_path(configured, SKILL_ROOT)
        if cand.exists():
            return cand
        cwd_cand = (Path.cwd() / str(configured)).resolve()
        if cwd_cand.exists():
            return cwd_cand

    roots: List[Path] = []
    if models_dir:
        roots.append(Path(models_dir).expanduser().resolve())
    env_root = os.environ.get("AUTOCUT_MODELS_DIR", "").strip()
    if env_root:
        roots.append(Path(env_root).expanduser().resolve())
    roots.extend([
        SKILL_ROOT / "models",
        Path.cwd() / "models",
        Path.cwd() / "tools" / "models",
        Path.cwd() / "tools",
    ])
    for parent in SKILL_ROOT.parents:
        for sub in ("tools/models", "tools", "models"):
            cand_root = parent / sub
            if cand_root.is_dir():
                roots.append(cand_root)
    for root in roots:
        for rel in rel_candidates:
            cand = (root / rel).resolve()
            if cand.exists():
                return cand

    # Return best default target path so error message tells user where to place it
    base_root = Path(models_dir).expanduser().resolve() if models_dir else (SKILL_ROOT / "models")
    return (base_root / rel_candidates[0]).resolve()


def load_config(config_path: Optional[str | Path] = None, *,
                models_dir: Optional[str] = None,
                ffmpeg: Optional[str] = None,
                ffprobe: Optional[str] = None) -> Dict[str, Any]:
    """Load default portable config merged with optional local.yaml, user YAML, and env overrides."""
    base = yaml.safe_load(DEFAULT_CONFIG_PATH.read_text(encoding="utf8")) or {}
    cfg = base
    if LOCAL_CONFIG_PATH.is_file():
        local_cfg = yaml.safe_load(LOCAL_CONFIG_PATH.read_text(encoding="utf8")) or {}
        if isinstance(local_cfg, dict):
            cfg = _deep_merge(cfg, local_cfg)
    if config_path:
        user_path = Path(config_path).expanduser().resolve()
        if not user_path.is_file():
            raise FileNotFoundError(f"Config file not found: {user_path}")
        user_cfg = yaml.safe_load(user_path.read_text(encoding="utf8")) or {}
        cfg = _deep_merge(cfg, user_cfg)

    env = cfg.setdefault("env", {})
    env["ffmpeg"] = ffmpeg or os.environ.get("AUTOCUT_FFMPEG") or env.get("ffmpeg") or "ffmpeg"
    env["ffprobe"] = ffprobe or os.environ.get("AUTOCUT_FFPROBE") or env.get("ffprobe") or "ffprobe"

    story = cfg.setdefault("story", {})
    sep = story.setdefault("separate", {})
    vr = sep.setdefault("vocal_remover", {})
    vr["code_dir"] = str((SCRIPTS_DIR / "lib" / "vocal_remover").resolve())
    vr["weights"] = str(discover_model_path("vocal_remover_weights", str(vr.get("weights") or ""), models_dir))

    asr = story.setdefault("asr", {})
    asr["model"] = str(discover_model_path("asr", str(asr.get("model") or ""), models_dir))

    diarize = story.setdefault("diarize", {})
    diarize["model_dir"] = str(discover_model_path("diarize", str(diarize.get("model_dir") or ""), models_dir))
    return cfg


def save_local_config(overrides: Dict[str, Any], path: Optional[Path] = None) -> Path:
    """Persist machine-local overrides (paths/models/codec/device) to configs/local.yaml atomically."""
    target = Path(path) if path else LOCAL_CONFIG_PATH
    existing: Dict[str, Any] = {}
    if target.is_file():
        loaded = yaml.safe_load(target.read_text(encoding="utf8")) or {}
        if isinstance(loaded, dict):
            existing = loaded
    merged = _deep_merge(existing, overrides)
    target.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(dir=str(target.parent), prefix=target.name + ".", suffix=".part")
    tmp = Path(tmp_name)
    try:
        header = (
            "# Auto-generated machine-local configuration for autocut-story.\n"
            "# Excluded automatically by scripts/package_skill.py when packaging.\n"
        )
        with os.fdopen(fd, "w", encoding="utf8") as handle:
            handle.write(header)
            yaml.safe_dump(merged, handle, allow_unicode=True, sort_keys=False)
            handle.flush()
            try:
                os.fsync(handle.fileno())
            except OSError:
                pass
        os.replace(tmp, target)
    finally:
        if tmp.exists():
            tmp.unlink(missing_ok=True)
    return target


def ffprobe_json(path: Path, ffprobe: str = "ffprobe") -> Dict[str, Any]:
    output = subprocess.check_output(
        [str(ffprobe), "-v", "error", "-show_entries",
         "format=duration:stream=codec_type,width,height,r_frame_rate,duration",
         "-of", "json", str(path)],
        text=True, encoding="utf8",
    )
    return json.loads(output)


def find_executable(name_or_path: str) -> Optional[str]:
    p = Path(name_or_path)
    if p.is_absolute():
        return str(p) if p.is_file() else None
    return shutil.which(name_or_path)


def gpu_busy_reason(cfg: Dict[str, Any]) -> Optional[str]:
    gpu = (cfg.get("story") or {}).get("gpu") or {}
    max_memory = int(gpu.get("max_memory_mib", 0) or 0)
    max_util = int(gpu.get("max_utilization_pct", 100) or 100)
    if max_memory <= 0 and max_util >= 100:
        return None
    try:
        row = subprocess.check_output(
            ["nvidia-smi", "--query-gpu=memory.used,utilization.gpu",
             "--format=csv,noheader,nounits"], text=True
        ).splitlines()[0]
        memory, util = (int(part.strip()) for part in row.split(","))
    except (OSError, ValueError, IndexError, subprocess.SubprocessError) as error:
        LOG.warning("Could not query GPU utilization, skipping GPU gate: %s", error)
        return None
    if max_memory > 0 and memory > max_memory:
        return f"GPU memory busy: {memory} MiB > limit {max_memory} MiB"
    if util > max_util:
        return f"GPU utilization busy: {util}% > limit {max_util}%"
    return None


def require_gpu_ready(cfg: Dict[str, Any]) -> None:
    reason = gpu_busy_reason(cfg)
    if reason:
        raise RuntimeError(reason)


def episode_number(path: Path) -> int:
    match = EPISODE_PATTERN.search(path.stem)
    if not match:
        raise ValueError(f"Cannot infer episode number from filename: {path.name}")
    return int(match.group(1))


def discover_episodes(source_dir: Path, *, pattern: str = "*.mp4",
                      start: int = 0, end: int = 0,
                      selected: Optional[List[int]] = None) -> List[Tuple[int, Path]]:
    source = Path(source_dir).expanduser().resolve()
    if not source.is_dir():
        raise RuntimeError(f"Source directory does not exist: {source}")
    found: Dict[int, Path] = {}
    for path in sorted(source.glob(pattern or "*.mp4")):
        if not path.is_file():
            continue
        number = episode_number(path)
        if selected is not None and number not in selected:
            continue
        if start and number < start:
            continue
        if end and number > end:
            continue
        if number in found:
            raise RuntimeError(f"Duplicate episode number {number}: {found[number].name} vs {path.name}")
        found[number] = path
    if not found:
        raise RuntimeError(f"No video files matching {pattern!r} found in {source}")
    if selected is not None and set(found) != set(selected):
        missing = sorted(set(selected) - set(found))
        raise RuntimeError(f"Selected episodes missing source files: {missing}")
    return sorted(found.items())


def select_canvas(episodes: List[Dict[str, Any]]) -> Dict[str, Any]:
    """Majority (width, height, fps); ties go to first appearance; even dimensions."""
    from collections import Counter
    specs = [(int(e["width"]), int(e["height"]), float(e["fps"])) for e in episodes]
    if not specs:
        raise ValueError("No valid video specs available")
    counts = Counter(specs)
    width, height, fps = max(specs, key=lambda spec: counts[spec])
    width, height = width // 2 * 2, height // 2 * 2
    if width < 2 or height < 2 or fps <= 0:
        raise ValueError("Invalid source resolution or frame rate")
    return {"width": width, "height": height, "fps": fps}


# ---- Cross-platform isolated model subprocess runner -----------------------

class ModelProcessError(RuntimeError):
    def __init__(self, message: str, log_path: str = "", tail: str = ""):
        super().__init__(message)
        self.log_path = str(log_path or "")
        self.tail = tail or ""


def _contain_windows_controller() -> None:
    global _JOB
    if os.name != "nt" or _JOB is not None:
        return
    import ctypes
    from ctypes import wintypes

    class BASIC(ctypes.Structure):
        _fields_ = [
            ("PerProcessUserTimeLimit", ctypes.c_int64), ("PerJobUserTimeLimit", ctypes.c_int64),
            ("LimitFlags", wintypes.DWORD), ("MinimumWorkingSetSize", ctypes.c_size_t),
            ("MaximumWorkingSetSize", ctypes.c_size_t), ("ActiveProcessLimit", wintypes.DWORD),
            ("Affinity", ctypes.c_size_t), ("PriorityClass", wintypes.DWORD),
            ("SchedulingClass", wintypes.DWORD),
        ]

    class IO(ctypes.Structure):
        _fields_ = [(n, ctypes.c_uint64) for n in (
            "ReadOperationCount", "WriteOperationCount", "OtherOperationCount",
            "ReadTransferCount", "WriteTransferCount", "OtherTransferCount",
        )]

    class EXTENDED(ctypes.Structure):
        _fields_ = [
            ("BasicLimitInformation", BASIC), ("IoInfo", IO),
            ("ProcessMemoryLimit", ctypes.c_size_t), ("JobMemoryLimit", ctypes.c_size_t),
            ("PeakProcessMemoryUsed", ctypes.c_size_t), ("PeakJobMemoryUsed", ctypes.c_size_t),
        ]

    k = ctypes.WinDLL("kernel32", use_last_error=True)
    k.CreateJobObjectW.argtypes = [ctypes.c_void_p, wintypes.LPCWSTR]
    k.CreateJobObjectW.restype = wintypes.HANDLE
    k.SetInformationJobObject.argtypes = [wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p, wintypes.DWORD]
    k.SetInformationJobObject.restype = wintypes.BOOL
    k.AssignProcessToJobObject.argtypes = [wintypes.HANDLE, wintypes.HANDLE]
    k.AssignProcessToJobObject.restype = wintypes.BOOL
    k.GetCurrentProcess.restype = wintypes.HANDLE
    k.CloseHandle.argtypes = [wintypes.HANDLE]

    job = k.CreateJobObjectW(None, None)
    if not job:
        return
    info = EXTENDED()
    info.BasicLimitInformation.LimitFlags = 0x2000  # JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
    if not k.SetInformationJobObject(job, 9, ctypes.byref(info), ctypes.sizeof(info)):
        k.CloseHandle(job)
        return
    if not k.AssignProcessToJobObject(job, k.GetCurrentProcess()):
        k.CloseHandle(job)
        return
    _JOB = job


def run_isolated(module: str, name: str, args: tuple = (), kwargs: Optional[dict] = None,
                 *, timeout: Optional[float] = None, log_dir: Optional[Path] = None, tag: str = "") -> Any:
    """Run heavy local GPU model inference in an isolated child process so VRAM is cleanly released."""
    _contain_windows_controller()
    with tempfile.TemporaryDirectory(prefix="autocut_skill_model_") as directory:
        req_path = Path(directory) / "request.pickle"
        res_path = Path(directory) / "result.pickle"
        with req_path.open("wb") as handle:
            pickle.dump((module, name, args, kwargs or {}), handle)

        env = {**os.environ, "PYTHONUNBUFFERED": "1"}
        existing_pp = env.get("PYTHONPATH", "")
        env["PYTHONPATH"] = str(SCRIPTS_DIR) + (os.pathsep + existing_pp if existing_pp else "")

        cmd = [sys.executable, "-X", "utf8", str(Path(__file__).resolve()), str(req_path), str(res_path)]
        popen_kwargs: Dict[str, Any] = {
            "stdout": subprocess.PIPE,
            "stderr": subprocess.STDOUT,
            "text": True,
            "encoding": "utf-8",
            "errors": "replace",
            "bufsize": 1,
            "env": env,
        }
        if os.name != "nt":
            popen_kwargs["start_new_session"] = True

        proc = subprocess.Popen(cmd, **popen_kwargs)
        kept = collections.deque(maxlen=400)

        def _pump() -> None:
            for line in proc.stdout or ():
                kept.append(line.rstrip("\r\n"))
                try:
                    sys.stderr.write(line if line.endswith("\n") else line + "\n")
                    sys.stderr.flush()
                except (OSError, UnicodeEncodeError):
                    pass

        reader = threading.Thread(target=_pump, daemon=True)
        reader.start()
        timed_out = False
        try:
            code = proc.wait(timeout=timeout)
        except subprocess.TimeoutExpired:
            timed_out = True
            if os.name != "nt":
                import signal
                try:
                    os.killpg(proc.pid, signal.SIGKILL)
                except OSError:
                    proc.kill()
            else:
                proc.kill()
            code = proc.wait()
        finally:
            reader.join(timeout=5)
            if proc.stdout is not None:
                try:
                    proc.stdout.close()
                except OSError:
                    pass

        output = "\n".join(kept)
        if timed_out or code != 0:
            log_file = ""
            if log_dir:
                try:
                    ldir = Path(log_dir)
                    ldir.mkdir(parents=True, exist_ok=True)
                    ts = datetime.now().strftime("%Y%m%d-%H%M%S")
                    safe_tag = re.sub(r"[^A-Za-z0-9_.-]+", "_", f"{tag}_{module}_{name}")[:60]
                    lp = ldir / f"{safe_tag}_{ts}_{'timeout' if timed_out else 'failed'}.log"
                    lp.write_text(output or "(empty)", encoding="utf8")
                    log_file = str(lp)
                except OSError:
                    pass
            reason = f"timeout>{timeout}s" if timed_out else f"exit={code}"
            tail = output[-2000:]
            last = next((ln.strip() for ln in reversed(output.splitlines()) if ln.strip()), "")
            raise ModelProcessError(f"{module}.{name} failed ({reason}): {last} (log: {log_file or 'none'})",
                                    log_path=log_file, tail=tail)
        with res_path.open("rb") as handle:
            return pickle.load(handle)


def _worker_main(request_file: str, result_file: str) -> None:
    if str(SCRIPTS_DIR) not in sys.path:
        sys.path.insert(0, str(SCRIPTS_DIR))
    logging.basicConfig(level=logging.INFO, stream=sys.stdout,
                        format="%(asctime)s %(levelname)s %(name)s %(message)s")
    with open(request_file, "rb") as handle:
        module, name, args, kwargs = pickle.load(handle)
    value = getattr(importlib.import_module(module), name)(*args, **kwargs)
    with open(result_file, "wb") as handle:
        pickle.dump(value, handle)


def print_json_result(payload: Dict[str, Any]) -> None:
    """Emit UTF-8 structured JSON to stdout for deterministic Agent consumption."""
    text = json.dumps(payload, ensure_ascii=False, indent=2) + "\n"
    try:
        reconfigure = getattr(sys.stdout, "reconfigure", None)
        if callable(reconfigure):
            reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass
    buf = getattr(sys.stdout, "buffer", None)
    if buf is not None:
        buf.write(text.encode("utf-8", errors="replace"))
        buf.flush()
    else:
        sys.stdout.write(text)
        sys.stdout.flush()


if __name__ == "__main__":
    _worker_main(sys.argv[1], sys.argv[2])
