"""task.yaml / series.yaml persistence, mutual-exclusion locking and status transitions.

Contract: references/design-v2/03-task-and-series-contract.md
Statuses (design-v2/03 §4):
  task     : pending / running / waiting_agent / failed / finalizing / completed
  stage    : pending / running / waiting_agent / stale / failed / completed
  revision : draft / locked / rendered / verified / delivered / failed
"""
from __future__ import annotations

import contextlib
import os
from pathlib import Path
from typing import Any, Dict, Iterator, Optional, Union

import yaml

from lib.fp import atomic_write_yaml
from lib.runtime import now_iso

TASK_STATUSES = {"pending", "running", "waiting_agent", "failed", "finalizing", "completed"}
STAGE_STATUSES = {"pending", "running", "waiting_agent", "stale", "failed", "completed"}
REVISION_STATUSES = {"draft", "locked", "rendered", "verified", "delivered", "failed"}
STAGE_IDS = ("step1", "step2", "step3", "step4", "step5")

TASK_FILE = "task.yaml"
SERIES_FILE = "series.yaml"


# ---------------------------------------------------------------------------
# YAML IO
# ---------------------------------------------------------------------------

def read_yaml(path: Union[str, Path]) -> Optional[Dict[str, Any]]:
    path = Path(path)
    if not path.is_file():
        return None
    data = yaml.safe_load(path.read_text(encoding="utf-8-sig"))
    return data if isinstance(data, dict) else None


def load_task_state(task_dir: Path) -> Optional[Dict[str, Any]]:
    """Load task.yaml from a task directory (or a direct task.yaml path)."""
    path = Path(task_dir)
    if path.is_file() and path.name == TASK_FILE:
        path = path.parent
    data = read_yaml(path / TASK_FILE)
    if data is not None:
        data["_task_path"] = str((path / TASK_FILE).resolve())
    return data


def save_task_state(task: Dict[str, Any]) -> Path:
    """Persist a task dict (loaded via load_task_state or carrying _task_path)."""
    path = task.get("_task_path")
    if not path:
        raise ValueError("task 缺少 _task_path，无法确定写入位置")
    payload = {k: v for k, v in task.items() if not k.startswith("_")}
    return atomic_write_yaml(Path(path), payload)


def save_series_state(series_dir: Path, series: Dict[str, Any]) -> Path:
    return atomic_write_yaml(Path(series_dir) / SERIES_FILE, series)


def current_revision_path(task: Dict[str, Any], task_dir: Union[str, Path]) -> Path:
    """Resolve the active revision directory (design-v2/03) for authoring/timeline artifacts."""
    task_dir = Path(task_dir)
    revisions = task.get("revisions") or []
    current = task.get("current_revision")
    rev = next((row for row in revisions if row.get("revision") == current), None)
    if rev is None and revisions:
        rev = revisions[-1]
    if rev is None:
        raise ValueError("task.yaml 缺少 revisions，无法定位当前修订目录")
    rel = str(rev.get("directory") or "").strip()
    if not rel:
        number = int(rev.get("revision") or 1)
        rel = f"revisions/r{number:04d}"
    return task_dir / rel


# ---------------------------------------------------------------------------
# Mutual exclusion
# ---------------------------------------------------------------------------

@contextlib.contextmanager
def _file_lock(lock_path: Path) -> Iterator[object]:
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    handle = open(lock_path, "a+")
    locked = False
    try:
        handle.seek(0)
        if os.name == "nt":
            import msvcrt

            # LK_LOCK retries once per second for 10 seconds before failing.
            msvcrt.locking(handle.fileno(), msvcrt.LK_LOCK, 1)
        else:
            import fcntl

            fcntl.flock(handle.fileno(), fcntl.LOCK_EX)
        locked = True
        yield handle
    finally:
        if locked:
            try:
                handle.seek(0)
                if os.name == "nt":
                    import msvcrt

                    msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
                else:
                    import fcntl

                    fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
            except OSError:
                pass
        handle.close()


@contextlib.contextmanager
def task_lock(task_dir: Union[str, Path]) -> Iterator[object]:
    """Exclusive task lock via <task_dir>/.lock (msvcrt.locking on Windows, fcntl elsewhere)."""
    with _file_lock(Path(task_dir) / ".lock") as handle:
        yield handle


@contextlib.contextmanager
def series_lock(series_dir: Union[str, Path]) -> Iterator[object]:
    """Exclusive series lock via <series_dir>/.series.lock for check+write of series.yaml."""
    with _file_lock(Path(series_dir) / ".series.lock") as handle:
        yield handle


# ---------------------------------------------------------------------------
# Status validation & transitions
# ---------------------------------------------------------------------------

def validate_task_state(task: Dict[str, Any]) -> None:
    status = task.get("status")
    if status is not None and status not in TASK_STATUSES:
        raise ValueError(f"非法任务状态：{status!r}（允许：{sorted(TASK_STATUSES)}）")
    for step, stage in (task.get("stages") or {}).items():
        if step not in STAGE_IDS:
            raise ValueError(f"非法阶段标识：{step!r}（允许：{STAGE_IDS}）")
        stage_status = (stage or {}).get("status")
        if stage_status is not None and stage_status not in STAGE_STATUSES:
            raise ValueError(f"非法阶段状态：{step}.{stage_status!r}（允许：{sorted(STAGE_STATUSES)}）")
    for rev in task.get("revisions") or []:
        rev_status = (rev or {}).get("status")
        if rev_status is not None and rev_status not in REVISION_STATUSES:
            raise ValueError(f"非法修订状态：{rev_status!r}（允许：{sorted(REVISION_STATUSES)}）")


def _persist(task: Union[Dict[str, Any], Path]) -> Dict[str, Any]:
    """Normalize the `task` argument: a loaded dict, or a path to load from."""
    if isinstance(task, dict):
        if not task.get("_task_path"):
            raise ValueError("task dict 缺少 _task_path；请使用 load_task_state 加载")
        return task
    loaded = load_task_state(Path(task))
    if loaded is None:
        raise FileNotFoundError(f"task.yaml 不存在：{task}")
    return loaded


def set_stage(
    task: Union[Dict[str, Any], Path],
    step: str,
    status: str,
) -> Dict[str, Any]:
    """Advance a stage status and persist atomically; timestamps follow the transition."""
    if step not in STAGE_IDS:
        raise ValueError(f"非法阶段标识：{step!r}（允许：{STAGE_IDS}）")
    if status not in STAGE_STATUSES:
        raise ValueError(f"非法阶段状态：{status!r}（允许：{sorted(STAGE_STATUSES)}）")
    state = _persist(task)
    stages = state.setdefault("stages", {})
    stage = stages.setdefault(step, {
        "status": None, "input_fingerprint": None, "output_fingerprint": None,
        "started_at": None, "finished_at": None,
    })
    previous = stage.get("status")
    stage["status"] = status
    if status == "running" and previous != "running":
        stage["started_at"] = now_iso()
    if status in {"completed", "failed", "stale"}:
        stage["finished_at"] = now_iso()
    state["current_step"] = step
    if status == "running" and state.get("status") != "completed":
        # Resuming work (including after a failure) puts the task back into running.
        state["status"] = "running"
    if step == "step1" and status == "completed":
        # Step 1 ends at the authoring handoff: the Agent writes authoring.yaml next.
        # A recovered failure must not leak into the new phase.
        state["status"] = "waiting_agent"
        state["current_step"] = "step2"
        state["resume"] = {"step": "step2", "phase": "authoring", "unit_id": None}
        state["last_error"] = None
    validate_task_state(state)
    save_task_state(state)
    return state


def set_resume(
    task: Union[Dict[str, Any], Path],
    step: str,
    phase: str,
    unit_id: Optional[str] = None,
) -> Dict[str, Any]:
    """Record the exact resume position (step / phase / unit) and persist atomically."""
    if step not in STAGE_IDS:
        raise ValueError(f"非法阶段标识：{step!r}（允许：{STAGE_IDS}）")
    state = _persist(task)
    state["resume"] = {"step": step, "phase": str(phase), "unit_id": unit_id}
    save_task_state(state)
    return state


def record_error(
    task: Union[Dict[str, Any], Path],
    code: str,
    message: str,
    unit_ids: Optional[list] = None,
    retryable: bool = False,
    status: str = "failed",
) -> Dict[str, Any]:
    """Record last_error (code/message/unit_ids/retryable/occurred_at) and persist atomically."""
    if status not in TASK_STATUSES:
        raise ValueError(f"非法任务状态：{status!r}（允许：{sorted(TASK_STATUSES)}）")
    state = _persist(task)
    state["last_error"] = {
        "code": str(code),
        "message": str(message),
        "unit_ids": list(unit_ids or []),
        "retryable": bool(retryable),
        "occurred_at": now_iso(),
    }
    state["status"] = status
    validate_task_state(state)
    save_task_state(state)
    return state
