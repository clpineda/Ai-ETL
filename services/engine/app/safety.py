import json
import os
import shutil
import stat
import zipfile
from datetime import datetime
from pathlib import Path
from typing import Any


SUPPORTED_EXCEL_EXTENSIONS = {".xlsx"}


class SafetyError(RuntimeError):
    pass


def timestamp() -> str:
    return datetime.now().astimezone().strftime("%Y%m%dT%H%M%S.%f%z")


def make_read_only(path: Path) -> None:
    if not path.is_file():
        raise SafetyError(f"Missing file: {path.name}")
    path.chmod(stat.S_IREAD | stat.S_IRGRP | stat.S_IROTH)
    if os.name == "nt":
        path.chmod(stat.S_IREAD)


def backup_before_overwrite(path: Path, project_dir: Path, category: str) -> Path | None:
    if not path.exists():
        return None
    relative = path.relative_to(project_dir)
    backup_dir = project_dir / "backups" / category / relative.parent
    backup_dir.mkdir(parents=True, exist_ok=True)
    backup_path = backup_dir / f"{path.stem}.{timestamp()}{path.suffix}"
    shutil.copy2(path, backup_path)
    _record_backup(project_dir, path, backup_path, category)
    return backup_path


def replace_with_backup(temporary: Path, destination: Path, project_dir: Path, category: str) -> None:
    backup_before_overwrite(destination, project_dir, category)
    temporary.replace(destination)


def write_json_with_backup(
    path: Path, document: dict[str, Any], project_dir: Path, category: str = "recipes"
) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(f"{path.stem}.tmp{path.suffix}")
    temporary.write_text(json.dumps(document, indent=2, default=str), encoding="utf-8")
    replace_with_backup(temporary, path, project_dir, category)


def undo_last_recipe(project_dir: Path) -> dict[str, str]:
    history_path = project_dir / "backups" / "backup_history.jsonl"
    if not history_path.is_file():
        raise SafetyError("No recipe backup is available to undo")
    entries = [json.loads(line) for line in history_path.read_text(encoding="utf-8").splitlines() if line]
    undone = {entry.get("backup") for entry in entries if entry.get("action") == "undo"}
    candidate = next(
        (
            entry for entry in reversed(entries)
            if entry.get("category") == "recipes"
            and entry.get("action") == "backup"
            and entry.get("backup") not in undone
        ),
        None,
    )
    if not candidate:
        raise SafetyError("No recipe backup is available to undo")
    backup = project_dir / candidate["backup"]
    original = project_dir / candidate["original"]
    if not backup.is_file():
        raise SafetyError("The latest recipe backup file is missing")
    original.parent.mkdir(parents=True, exist_ok=True)
    backup_before_overwrite(original, project_dir, "undo_snapshots")
    shutil.copy2(backup, original)
    with history_path.open("a", encoding="utf-8") as history:
        history.write(json.dumps({**candidate, "action": "undo", "undone_at": timestamp()}) + "\n")
    return {
        "restored_file": candidate["original"],
        "stage": _recipe_stage(original.name),
        "backup_file": candidate["backup"],
    }


def export_logs(project_dir: Path) -> Path:
    logs_dir = project_dir / "logs"
    if not logs_dir.is_dir() or not any(path.is_file() for path in logs_dir.rglob("*")):
        raise SafetyError("No project logs are available to export")
    export_dir = project_dir / "exports"
    export_dir.mkdir(parents=True, exist_ok=True)
    destination = export_dir / f"logs-{timestamp()}.zip"
    with zipfile.ZipFile(destination, "w", compression=zipfile.ZIP_DEFLATED) as archive:
        for path in logs_dir.rglob("*"):
            if path.is_file():
                archive.write(path, path.relative_to(project_dir))
    return destination


def friendly_error(exc: Exception, context: str) -> str:
    message = str(exc).strip()
    lower = message.lower()
    if isinstance(exc, FileNotFoundError) or "could not be found" in lower or "no such file" in lower:
        return f"Missing file: {message or context}"
    if "unknown column" in lower or "column" in lower and "not found" in lower:
        return f"Invalid column name: {message}"
    if "unsupported" in lower or "file format" in lower or "not a zip file" in lower:
        return f"Unsupported Excel format: use a valid .xlsx workbook. {message}"
    if "recipe" in lower or "must be" in lower or "invalid" in lower:
        return f"Invalid recipe: {message}"
    return f"{context}: {message or exc.__class__.__name__}"


def _record_backup(project_dir: Path, original: Path, backup: Path, category: str) -> None:
    history_path = project_dir / "backups" / "backup_history.jsonl"
    history_path.parent.mkdir(parents=True, exist_ok=True)
    entry = {
        "action": "backup",
        "category": category,
        "created_at": timestamp(),
        "original": str(original.relative_to(project_dir)).replace("\\", "/"),
        "backup": str(backup.relative_to(project_dir)).replace("\\", "/"),
    }
    with history_path.open("a", encoding="utf-8") as history:
        history.write(json.dumps(entry) + "\n")


def _recipe_stage(filename: str) -> str:
    for stage in ("extract", "transform", "load"):
        if filename.lower().startswith(stage):
            return stage
    return "unknown"
