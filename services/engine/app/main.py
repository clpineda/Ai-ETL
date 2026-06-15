import json
import re
import sqlite3
import subprocess
import sys
from contextlib import asynccontextmanager
from datetime import datetime
from pathlib import Path
from typing import Any

from fastapi import FastAPI, File, HTTPException, UploadFile, status
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel, Field

from app.config import DATABASE_PATH, PROJECTS_DIR
from app.ai import DEFAULT_MODEL, OllamaError, propose_recipe
from app.database import (
    create_project as insert_project,
    database_is_ready,
    get_project,
    get_setting,
    initialize_database,
    list_projects,
    save_extract,
    save_load,
    save_pipeline,
    save_profile,
    save_training,
    save_transform,
    set_setting,
)
from app.etl import profile_file, run_extract
from app.load import LoadRecipeError, run_load
from app.pipeline import is_running, start_pipeline
from app.safety import SafetyError, export_logs, friendly_error, make_read_only, undo_last_recipe
from app.training import propose_recipes, save_proposals
from app.transform import RecipeError, run_transform


PROJECT_NAME_PATTERN = re.compile(r"^[A-Za-z0-9][A-Za-z0-9 _-]{0,79}$")
ALLOWED_EXTENSIONS = {".xlsx", ".csv"}


class ProjectCreate(BaseModel):
    name: str = Field(min_length=1, max_length=80)


class ExtractRequest(BaseModel):
    sheet_name: str = Field(min_length=1, max_length=31)


class TransformRequest(BaseModel):
    recipe: dict[str, Any]


class LoadRequest(BaseModel):
    recipe: dict[str, Any]


class PipelineRequest(BaseModel):
    sheet_name: str = Field(min_length=1, max_length=31)
    transform_recipe: dict[str, Any]
    load_recipe: dict[str, Any]


class TrainingSaveRequest(BaseModel):
    extract: dict[str, Any]
    transform: dict[str, Any]
    load: dict[str, Any]


class AssistantRequest(BaseModel):
    stage: str
    task_instruction: str = Field(min_length=1, max_length=4000)
    current_recipe: dict[str, Any]


class SettingsUpdate(BaseModel):
    ollama_model: str = Field(min_length=1, max_length=200)


@asynccontextmanager
async def lifespan(_: FastAPI):
    initialize_database()
    yield


app = FastAPI(
    title="Offline ETL Engine",
    version="0.2.0",
    description="Local-only processing API for Offline ETL Agent.",
    lifespan=lifespan,
)
app.add_middleware(
    CORSMiddleware,
    allow_origins=[
        "http://localhost:1420",
        "http://127.0.0.1:1420",
        "http://tauri.localhost",
        "tauri://localhost",
    ],
    allow_credentials=False,
    allow_methods=["GET", "POST", "PUT"],
    allow_headers=["*"],
)


@app.get("/health")
def health() -> dict[str, str | bool]:
    return {
        "status": "ok",
        "offline": True,
        "database_ready": database_is_ready(),
        "database": str(DATABASE_PATH),
        "projects_directory": str(PROJECTS_DIR),
    }


@app.get("/projects")
def projects() -> list[dict]:
    return list_projects()


@app.get("/projects/{project_id}")
def project(project_id: int) -> dict:
    result = get_project(project_id)
    if not result:
        raise HTTPException(status_code=404, detail="Project not found")
    return result


@app.post("/projects", status_code=status.HTTP_201_CREATED)
def create_project(payload: ProjectCreate) -> dict:
    name = " ".join(payload.name.split())
    if not PROJECT_NAME_PATTERN.fullmatch(name) or name.endswith((".", " ")):
        raise HTTPException(
            status_code=422,
            detail="Use 1-80 letters, numbers, spaces, hyphens, or underscores.",
        )

    project_dir = PROJECTS_DIR / name
    if project_dir.exists():
        raise HTTPException(status_code=409, detail="A project folder with this name already exists")
    try:
        (project_dir / "raw").mkdir(parents=True, exist_ok=False)
        result = insert_project(name, name)
    except sqlite3.IntegrityError as exc:
        (project_dir / "raw").rmdir()
        project_dir.rmdir()
        raise HTTPException(status_code=409, detail="A project with this name already exists") from exc
    return result


@app.post("/projects/{project_id}/profile")
async def import_and_profile(project_id: int, file: UploadFile = File(...)) -> dict:
    project_record = get_project(project_id)
    if not project_record:
        raise HTTPException(status_code=404, detail="Project not found")
    if project_record["source_filename"]:
        raise HTTPException(status_code=409, detail="This project already has a raw file")

    original_name = Path(file.filename or "").name
    extension = Path(original_name).suffix.lower()
    if not original_name or extension not in ALLOWED_EXTENSIONS:
        raise HTTPException(status_code=415, detail="Unsupported Excel format: choose a valid .xlsx or .csv file")

    raw_dir = PROJECTS_DIR / project_record["directory_name"] / "raw"
    raw_dir.mkdir(parents=True, exist_ok=True)
    destination = raw_dir / original_name
    temporary = destination.with_suffix(destination.suffix + ".upload")
    try:
        with temporary.open("wb") as output:
            while chunk := await file.read(1024 * 1024):
                output.write(chunk)
        temporary.replace(destination)
        profile = profile_file(destination)
        make_read_only(destination)
    except Exception as exc:
        temporary.unlink(missing_ok=True)
        destination.unlink(missing_ok=True)
        raise HTTPException(status_code=422, detail=friendly_error(exc, "Could not import workbook")) from exc
    finally:
        await file.close()

    return save_profile(project_id, original_name, profile)


@app.post("/projects/{project_id}/extract")
def extract(project_id: int, payload: ExtractRequest) -> dict:
    project_record = get_project(project_id)
    if not project_record:
        raise HTTPException(status_code=404, detail="Project not found")
    if is_running(project_id):
        raise HTTPException(status_code=409, detail="Pipeline refresh is currently running")
    if not project_record["source_filename"]:
        raise HTTPException(status_code=409, detail="Import a raw file before running Extract")

    project_dir = PROJECTS_DIR / project_record["directory_name"]
    source = project_dir / "raw" / project_record["source_filename"]
    if not source.is_file():
        raise HTTPException(status_code=404, detail="Missing file: the imported raw file could not be found")
    if source.suffix.lower() == ".csv" and payload.sheet_name != "CSV":
        raise HTTPException(status_code=422, detail="CSV sources must use the CSV sheet")

    try:
        summary = run_extract(source, project_dir, payload.sheet_name)
    except (OSError, ValueError) as exc:
        raise HTTPException(status_code=422, detail=friendly_error(exc, "Extract failed")) from exc
    return save_extract(project_id, summary)


@app.post("/projects/{project_id}/transform")
def transform(project_id: int, payload: TransformRequest) -> dict:
    project_record = get_project(project_id)
    if not project_record:
        raise HTTPException(status_code=404, detail="Project not found")
    if is_running(project_id):
        raise HTTPException(status_code=409, detail="Pipeline refresh is currently running")
    if not project_record["extract"]:
        raise HTTPException(status_code=409, detail="Run Extract before running Transform")

    project_dir = PROJECTS_DIR / project_record["directory_name"]
    source = project_dir / "extract" / "Extract.xlsx"
    if not source.is_file():
        raise HTTPException(status_code=404, detail="Missing file: Extract.xlsx could not be found")
    try:
        result = run_transform(source, project_dir, payload.recipe)
    except (OSError, RecipeError, TypeError) as exc:
        raise HTTPException(status_code=422, detail=friendly_error(exc, "Transform failed")) from exc
    return save_transform(project_id, result)


@app.post("/projects/{project_id}/load")
def load(project_id: int, payload: LoadRequest) -> dict:
    project_record = get_project(project_id)
    if not project_record:
        raise HTTPException(status_code=404, detail="Project not found")
    if is_running(project_id):
        raise HTTPException(status_code=409, detail="Pipeline refresh is currently running")
    if not project_record["transform"]:
        raise HTTPException(status_code=409, detail="Run Transform before running Load")

    project_dir = PROJECTS_DIR / project_record["directory_name"]
    source = project_dir / "transform" / "Transform.xlsx"
    if not source.is_file():
        raise HTTPException(status_code=404, detail="Missing file: Transform.xlsx could not be found")
    try:
        result = run_load(source, project_dir, payload.recipe)
    except (OSError, LoadRecipeError, TypeError, ValueError) as exc:
        raise HTTPException(status_code=422, detail=friendly_error(exc, "Load failed")) from exc
    return save_load(project_id, result)


@app.post("/projects/{project_id}/pipeline", status_code=status.HTTP_202_ACCEPTED)
def refresh_pipeline(project_id: int, payload: PipelineRequest) -> dict:
    project_record = get_project(project_id)
    if not project_record:
        raise HTTPException(status_code=404, detail="Project not found")
    if not project_record["source_filename"]:
        raise HTTPException(status_code=409, detail="Import a raw file before refreshing the pipeline")
    if is_running(project_id):
        raise HTTPException(status_code=409, detail="Pipeline is already running")

    project_dir = PROJECTS_DIR / project_record["directory_name"]
    source = project_dir / "raw" / project_record["source_filename"]
    if not source.is_file():
        raise HTTPException(status_code=404, detail="Missing file: the imported raw file could not be found")
    if source.suffix.lower() == ".csv" and payload.sheet_name != "CSV":
        raise HTTPException(status_code=422, detail="CSV sources must use the CSV sheet")
    try:
        pipeline = start_pipeline(
            project_id,
            project_dir,
            source,
            payload.sheet_name,
            payload.transform_recipe,
            payload.load_recipe,
        )
    except RuntimeError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    return {"pipeline": pipeline}


@app.get("/projects/{project_id}/pipeline")
def pipeline_status(project_id: int) -> dict:
    project_record = get_project(project_id)
    if not project_record:
        raise HTTPException(status_code=404, detail="Project not found")
    pipeline = project_record["pipeline"]
    if pipeline and pipeline["running"] and not is_running(project_id):
        pipeline["running"] = False
        pipeline["finished_at"] = datetime.now().astimezone().isoformat(timespec="seconds")
        pipeline["error"] = "Pipeline was interrupted before completion"
        for stage in ("extract", "transform", "load"):
            if pipeline["stages"][stage]["status"] == "Running":
                pipeline["stages"][stage] = {
                    "status": "Failed",
                    "error": "Pipeline was interrupted before completion",
                }
                break
        project_record = save_pipeline(project_id, pipeline)
    return {"pipeline": project_record["pipeline"], "project": project_record}


@app.get("/projects/{project_id}/output-folder")
def output_folder(project_id: int) -> dict[str, str]:
    project_record = get_project(project_id)
    if not project_record:
        raise HTTPException(status_code=404, detail="Project not found")
    project_dir = PROJECTS_DIR / project_record["directory_name"]
    project_dir.mkdir(parents=True, exist_ok=True)
    return {"path": str(project_dir.resolve())}


@app.post("/projects/{project_id}/open-output-folder")
def open_output_folder(project_id: int) -> dict[str, bool]:
    folder = Path(output_folder(project_id)["path"])
    if sys.platform == "win32":
        subprocess.Popen(["explorer", str(folder)])
    elif sys.platform == "darwin":
        subprocess.Popen(["open", str(folder)])
    else:
        subprocess.Popen(["xdg-open", str(folder)])
    return {"opened": True}


@app.post("/projects/{project_id}/recipes/undo")
def undo_recipe(project_id: int) -> dict:
    project_record = get_project(project_id)
    if not project_record:
        raise HTTPException(status_code=404, detail="Project not found")
    if is_running(project_id):
        raise HTTPException(status_code=409, detail="Cannot undo while the pipeline is running")
    project_dir = PROJECTS_DIR / project_record["directory_name"]
    try:
        restored = undo_last_recipe(project_dir)
        document = json.loads((project_dir / restored["restored_file"]).read_text(encoding="utf-8"))
    except (SafetyError, OSError, json.JSONDecodeError) as exc:
        raise HTTPException(status_code=409, detail=friendly_error(exc, "Undo failed")) from exc
    recipe = document.get("rules", document)
    if restored["restored_file"].startswith("training/"):
        training = project_record.get("training") or {"proposals": {}, "paths": {}, "saved": True}
        training.setdefault("proposals", {})[restored["stage"]] = document
        save_training(project_id, training)
    elif restored["stage"] == "extract" and isinstance(document.get("validation"), dict):
        save_extract(project_id, document["validation"])
    elif restored["stage"] == "transform" and isinstance(document.get("validation"), dict):
        save_transform(project_id, {"recipe": recipe, "summary": document["validation"]})
    elif restored["stage"] == "load" and isinstance(document.get("validation"), dict):
        save_load(project_id, {"recipe": recipe, "summary": document["validation"]})
    return {"restored": restored, "recipe": recipe}


@app.post("/projects/{project_id}/logs/export")
def export_project_logs(project_id: int) -> dict[str, str]:
    project_record = get_project(project_id)
    if not project_record:
        raise HTTPException(status_code=404, detail="Project not found")
    project_dir = PROJECTS_DIR / project_record["directory_name"]
    try:
        exported = export_logs(project_dir)
    except (SafetyError, OSError) as exc:
        raise HTTPException(status_code=409, detail=friendly_error(exc, "Log export failed")) from exc
    return {"file": str(exported.resolve()), "folder": str(exported.parent.resolve())}


@app.get("/projects/{project_id}/logs")
def project_logs(project_id: int) -> dict:
    project_record = get_project(project_id)
    if not project_record:
        raise HTTPException(status_code=404, detail="Project not found")
    log_path = PROJECTS_DIR / project_record["directory_name"] / "logs" / "pipeline.log"
    if not log_path.is_file():
        return {"lines": [], "file": "logs/pipeline.log"}
    try:
        lines = log_path.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError as exc:
        raise HTTPException(status_code=409, detail=friendly_error(exc, "Could not read project logs")) from exc
    return {"lines": lines[-200:], "file": "logs/pipeline.log"}


@app.post("/projects/{project_id}/training/analyze")
async def analyze_training_samples(
    project_id: int,
    raw: UploadFile = File(...),
    extract: UploadFile = File(...),
    transform: UploadFile = File(...),
    load: UploadFile = File(...),
) -> dict:
    project_record = get_project(project_id)
    if not project_record:
        raise HTTPException(status_code=404, detail="Project not found")
    uploads = {"raw": raw, "extract": extract, "transform": transform, "load": load}
    for label, upload in uploads.items():
        if Path(upload.filename or "").suffix.lower() != ".xlsx":
            raise HTTPException(status_code=415, detail=f"Unsupported Excel format: {label.title()} sample must be a valid .xlsx file")

    sample_dir = PROJECTS_DIR / project_record["directory_name"] / "training" / "samples"
    sample_dir.mkdir(parents=True, exist_ok=True)
    paths = {label: sample_dir / f"{label.title()}.xlsx" for label in uploads}
    temporary_paths = {label: path.with_suffix(".upload") for label, path in paths.items()}
    try:
        for label, upload in uploads.items():
            with temporary_paths[label].open("wb") as output:
                while chunk := await upload.read(1024 * 1024):
                    output.write(chunk)
            temporary_paths[label].replace(paths[label])
        proposals = propose_recipes(paths["raw"], paths["extract"], paths["transform"], paths["load"])
        make_read_only(paths["raw"])
    except Exception as exc:
        for path in temporary_paths.values():
            path.unlink(missing_ok=True)
        raise HTTPException(status_code=422, detail=friendly_error(exc, "Training analysis failed")) from exc
    finally:
        for upload in uploads.values():
            await upload.close()
    return {"proposals": proposals}


@app.post("/projects/{project_id}/training/save")
def save_training_recipes(project_id: int, payload: TrainingSaveRequest) -> dict:
    project_record = get_project(project_id)
    if not project_record:
        raise HTTPException(status_code=404, detail="Project not found")
    proposals = {"extract": payload.extract, "transform": payload.transform, "load": payload.load}
    transform_rules = payload.transform.get("rules")
    load_rules = payload.load.get("rules")
    if not isinstance(transform_rules, dict) or not isinstance(load_rules, dict):
        raise HTTPException(status_code=422, detail="Transform and Load proposals must contain rule objects")
    project_dir = PROJECTS_DIR / project_record["directory_name"]
    try:
        paths = save_proposals(project_dir, proposals)
    except OSError as exc:
        raise HTTPException(status_code=422, detail=friendly_error(exc, "Could not save training recipes")) from exc
    saved = {"proposals": proposals, "paths": paths, "saved": True}
    return save_training(project_id, saved)


@app.get("/settings")
def settings() -> dict[str, str]:
    return {"ollama_model": get_setting("ollama_model", DEFAULT_MODEL)}


@app.put("/settings")
def update_settings(payload: SettingsUpdate) -> dict[str, str]:
    model = payload.ollama_model.strip()
    if not model:
        raise HTTPException(status_code=422, detail="Ollama model name cannot be blank")
    set_setting("ollama_model", model)
    return {"ollama_model": model}


@app.post("/projects/{project_id}/assistant/propose")
def assistant_proposal(project_id: int, payload: AssistantRequest) -> dict:
    project_record = get_project(project_id)
    if not project_record:
        raise HTTPException(status_code=404, detail="Project not found")
    if payload.stage == "transform":
        source = PROJECTS_DIR / project_record["directory_name"] / "extract" / "Extract.xlsx"
        prerequisite = "Run Extract before asking for Transform recipe help"
    elif payload.stage == "load":
        source = PROJECTS_DIR / project_record["directory_name"] / "transform" / "Transform.xlsx"
        prerequisite = "Run Transform before asking for Load recipe help"
    else:
        raise HTTPException(status_code=422, detail="Assistant stage must be 'transform' or 'load'")
    if not source.is_file():
        raise HTTPException(status_code=409, detail=prerequisite)
    try:
        proposal = propose_recipe(
            payload.stage,
            payload.task_instruction,
            payload.current_recipe,
            source,
            get_setting("ollama_model", DEFAULT_MODEL),
        )
    except OllamaError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    return {"proposal": proposal}
