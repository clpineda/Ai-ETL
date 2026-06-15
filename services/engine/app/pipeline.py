import threading
from datetime import datetime
from pathlib import Path
from typing import Any

from app.database import save_extract, save_load, save_pipeline, save_transform
from app.etl import run_extract
from app.load import run_load
from app.safety import friendly_error
from app.transform import run_transform


STAGES = ("extract", "transform", "load")
_running_projects: set[int] = set()
_lock = threading.Lock()


def initial_status() -> dict[str, Any]:
    return {
        "running": True,
        "started_at": _timestamp(),
        "finished_at": None,
        "error": None,
        "stages": {stage: {"status": "Pending", "error": None} for stage in STAGES},
    }


def is_running(project_id: int) -> bool:
    with _lock:
        return project_id in _running_projects


def start_pipeline(
    project_id: int,
    project_dir: Path,
    source: Path,
    sheet_name: str,
    transform_recipe: dict[str, Any],
    load_recipe: dict[str, Any],
) -> dict[str, Any]:
    with _lock:
        if project_id in _running_projects:
            raise RuntimeError("Pipeline is already running")
        _running_projects.add(project_id)

    status = initial_status()
    save_pipeline(project_id, status)
    thread = threading.Thread(
        target=_run_pipeline,
        args=(project_id, project_dir, source, sheet_name, transform_recipe, load_recipe, status),
        daemon=True,
        name=f"pipeline-{project_id}",
    )
    thread.start()
    return status


def _run_pipeline(
    project_id: int,
    project_dir: Path,
    source: Path,
    sheet_name: str,
    transform_recipe: dict[str, Any],
    load_recipe: dict[str, Any],
    status: dict[str, Any],
) -> None:
    log_path = project_dir / "logs" / "pipeline.log"
    log_path.parent.mkdir(parents=True, exist_ok=True)
    _log(log_path, "Pipeline refresh started")
    try:
        _stage_started(project_id, status, "extract", log_path)
        extract_result = run_extract(source, project_dir, sheet_name)
        save_extract(project_id, extract_result)
        _stage_succeeded(project_id, status, "extract", log_path)

        _stage_started(project_id, status, "transform", log_path)
        transform_result = run_transform(
            project_dir / "extract" / "Extract.xlsx", project_dir, transform_recipe
        )
        save_transform(project_id, transform_result)
        _stage_succeeded(project_id, status, "transform", log_path)

        _stage_started(project_id, status, "load", log_path)
        load_result = run_load(
            project_dir / "transform" / "Transform.xlsx", project_dir, load_recipe
        )
        save_load(project_id, load_result)
        _stage_succeeded(project_id, status, "load", log_path)

        status["running"] = False
        status["finished_at"] = _timestamp()
        save_pipeline(project_id, status)
        _log(log_path, "Pipeline refresh completed successfully")
    except Exception as exc:
        failed_stage = next(
            (stage for stage in STAGES if status["stages"][stage]["status"] == "Running"),
            None,
        )
        message = friendly_error(exc, "Stage error")
        if failed_stage:
            status["stages"][failed_stage] = {"status": "Failed", "error": message}
        status["running"] = False
        status["finished_at"] = _timestamp()
        status["error"] = f"{failed_stage.title() if failed_stage else 'Pipeline'} failed: {message}"
        save_pipeline(project_id, status)
        _log(log_path, status["error"])
    finally:
        with _lock:
            _running_projects.discard(project_id)


def _stage_started(
    project_id: int, status: dict[str, Any], stage: str, log_path: Path
) -> None:
    status["stages"][stage] = {"status": "Running", "error": None}
    save_pipeline(project_id, status)
    _log(log_path, f"{stage.title()} started")


def _stage_succeeded(
    project_id: int, status: dict[str, Any], stage: str, log_path: Path
) -> None:
    status["stages"][stage] = {"status": "Success", "error": None}
    save_pipeline(project_id, status)
    _log(log_path, f"{stage.title()} succeeded")


def _log(path: Path, message: str) -> None:
    with path.open("a", encoding="utf-8") as log:
        log.write(f"[{_timestamp()}] {message}\n")


def _timestamp() -> str:
    return datetime.now().astimezone().isoformat(timespec="seconds")
