import json
import sqlite3
from typing import Any

from app.config import DATABASE_PATH, ensure_data_directories


SCHEMA = """
CREATE TABLE IF NOT EXISTS projects (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT NOT NULL COLLATE NOCASE UNIQUE,
    directory_name TEXT NOT NULL UNIQUE,
    source_filename TEXT,
    profile_json TEXT,
    extract_json TEXT,
    transform_json TEXT,
    load_json TEXT,
    pipeline_json TEXT,
    training_json TEXT,
    status TEXT NOT NULL DEFAULT 'created',
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);
CREATE TABLE IF NOT EXISTS app_settings (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);
"""


def connect() -> sqlite3.Connection:
    connection = sqlite3.connect(DATABASE_PATH)
    connection.row_factory = sqlite3.Row
    return connection


def initialize_database() -> None:
    ensure_data_directories()
    with connect() as connection:
        connection.executescript(SCHEMA)
        columns = {
            row["name"] for row in connection.execute("PRAGMA table_info(projects)").fetchall()
        }
        if "directory_name" not in columns:
            connection.execute("ALTER TABLE projects ADD COLUMN directory_name TEXT")
            connection.execute("UPDATE projects SET directory_name = name")
        if "profile_json" not in columns:
            connection.execute("ALTER TABLE projects ADD COLUMN profile_json TEXT")
        if "extract_json" not in columns:
            connection.execute("ALTER TABLE projects ADD COLUMN extract_json TEXT")
        if "transform_json" not in columns:
            connection.execute("ALTER TABLE projects ADD COLUMN transform_json TEXT")
        if "load_json" not in columns:
            connection.execute("ALTER TABLE projects ADD COLUMN load_json TEXT")
        if "pipeline_json" not in columns:
            connection.execute("ALTER TABLE projects ADD COLUMN pipeline_json TEXT")
        if "training_json" not in columns:
            connection.execute("ALTER TABLE projects ADD COLUMN training_json TEXT")


def database_is_ready() -> bool:
    with connect() as connection:
        row = connection.execute(
            "SELECT name FROM sqlite_master WHERE type = 'table' AND name = 'projects'"
        ).fetchone()
    return row is not None


def serialize_project(row: sqlite3.Row) -> dict[str, Any]:
    project = dict(row)
    project["profile"] = json.loads(project.pop("profile_json")) if project["profile_json"] else None
    project["extract"] = json.loads(project.pop("extract_json")) if project["extract_json"] else None
    project["transform"] = (
        json.loads(project.pop("transform_json")) if project["transform_json"] else None
    )
    project["load"] = json.loads(project.pop("load_json")) if project["load_json"] else None
    project["pipeline"] = (
        json.loads(project.pop("pipeline_json")) if project["pipeline_json"] else None
    )
    project["training"] = (
        json.loads(project.pop("training_json")) if project["training_json"] else None
    )
    return project


def create_project(name: str, directory_name: str) -> dict[str, Any]:
    with connect() as connection:
        cursor = connection.execute(
            "INSERT INTO projects (name, directory_name) VALUES (?, ?)",
            (name, directory_name),
        )
        row = connection.execute(
            "SELECT * FROM projects WHERE id = ?", (cursor.lastrowid,)
        ).fetchone()
    return serialize_project(row)


def list_projects() -> list[dict[str, Any]]:
    with connect() as connection:
        rows = connection.execute(
            "SELECT * FROM projects ORDER BY updated_at DESC, id DESC"
        ).fetchall()
    return [serialize_project(row) for row in rows]


def get_project(project_id: int) -> dict[str, Any] | None:
    with connect() as connection:
        row = connection.execute(
            "SELECT * FROM projects WHERE id = ?", (project_id,)
        ).fetchone()
    return serialize_project(row) if row else None


def save_profile(project_id: int, filename: str, profile: dict[str, Any]) -> dict[str, Any]:
    with connect() as connection:
        connection.execute(
            """
            UPDATE projects
            SET source_filename = ?, profile_json = ?, status = 'profiled',
                updated_at = CURRENT_TIMESTAMP
            WHERE id = ?
            """,
            (filename, json.dumps(profile), project_id),
        )
        row = connection.execute(
            "SELECT * FROM projects WHERE id = ?", (project_id,)
        ).fetchone()
    return serialize_project(row)


def save_extract(project_id: int, summary: dict[str, Any]) -> dict[str, Any]:
    with connect() as connection:
        connection.execute(
            """
            UPDATE projects
            SET extract_json = ?, transform_json = NULL, load_json = NULL,
                status = 'extracted', updated_at = CURRENT_TIMESTAMP
            WHERE id = ?
            """,
            (json.dumps(summary), project_id),
        )
        row = connection.execute(
            "SELECT * FROM projects WHERE id = ?", (project_id,)
        ).fetchone()
    return serialize_project(row)


def save_transform(project_id: int, result: dict[str, Any]) -> dict[str, Any]:
    with connect() as connection:
        connection.execute(
            """
            UPDATE projects
            SET transform_json = ?, load_json = NULL,
                status = 'transformed', updated_at = CURRENT_TIMESTAMP
            WHERE id = ?
            """,
            (json.dumps(result), project_id),
        )
        row = connection.execute(
            "SELECT * FROM projects WHERE id = ?", (project_id,)
        ).fetchone()
    return serialize_project(row)


def save_load(project_id: int, result: dict[str, Any]) -> dict[str, Any]:
    with connect() as connection:
        connection.execute(
            """
            UPDATE projects
            SET load_json = ?, status = 'loaded', updated_at = CURRENT_TIMESTAMP
            WHERE id = ?
            """,
            (json.dumps(result), project_id),
        )
        row = connection.execute(
            "SELECT * FROM projects WHERE id = ?", (project_id,)
        ).fetchone()
    return serialize_project(row)


def save_pipeline(project_id: int, pipeline: dict[str, Any]) -> dict[str, Any]:
    with connect() as connection:
        connection.execute(
            "UPDATE projects SET pipeline_json = ?, updated_at = CURRENT_TIMESTAMP WHERE id = ?",
            (json.dumps(pipeline), project_id),
        )
        row = connection.execute(
            "SELECT * FROM projects WHERE id = ?", (project_id,)
        ).fetchone()
    return serialize_project(row)


def save_training(project_id: int, training: dict[str, Any]) -> dict[str, Any]:
    with connect() as connection:
        connection.execute(
            "UPDATE projects SET training_json = ?, updated_at = CURRENT_TIMESTAMP WHERE id = ?",
            (json.dumps(training), project_id),
        )
        row = connection.execute(
            "SELECT * FROM projects WHERE id = ?", (project_id,)
        ).fetchone()
    return serialize_project(row)


def get_setting(key: str, default: str) -> str:
    with connect() as connection:
        row = connection.execute("SELECT value FROM app_settings WHERE key = ?", (key,)).fetchone()
    return row["value"] if row else default


def set_setting(key: str, value: str) -> None:
    with connect() as connection:
        connection.execute(
            "INSERT INTO app_settings (key, value) VALUES (?, ?) "
            "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
            (key, value),
        )
