import json
import shutil
import tempfile
from datetime import date, datetime
from pathlib import Path
from typing import Any
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen

from openpyxl import load_workbook

from app.load import LoadRecipeError, run_load
from app.transform import RecipeError, run_transform


OLLAMA_URL = "http://127.0.0.1:11434/api/chat"
DEFAULT_MODEL = "qwen2.5-coder:7b"
MAX_SAMPLE_ROWS = 20
RESPONSE_SCHEMA = {
    "type": "object",
    "properties": {
        "recipe": {"type": "object"},
        "summary": {"type": "string"},
    },
    "required": ["recipe", "summary"],
    "additionalProperties": False,
}


class OllamaError(RuntimeError):
    pass


def build_dataset_context(source: Path, sheet_name: str) -> dict[str, Any]:
    workbook = load_workbook(source, read_only=True, data_only=True)
    try:
        sheet = workbook[sheet_name] if sheet_name in workbook.sheetnames else workbook.active
        values = sheet.iter_rows(values_only=True)
        columns = [str(value) for value in next(values, ())]
        sample_rows = []
        type_sets = [set() for _ in columns]
        row_count = 0
        for row in values:
            row_count += 1
            serialized = []
            for index, column in enumerate(columns):
                value = row[index] if index < len(row) else None
                if value is not None:
                    type_sets[index].add(_type_name(value))
                serialized.append(_json_value(value))
            if len(sample_rows) < MAX_SAMPLE_ROWS:
                sample_rows.append(dict(zip(columns, serialized)))
        return {
            "columns": [
                {"name": column, "data_type": _merged_type(types)}
                for column, types in zip(columns, type_sets)
            ],
            "row_count": row_count,
            "sample_rows": sample_rows,
        }
    finally:
        workbook.close()


def propose_recipe(
    stage: str,
    task_instruction: str,
    current_recipe: dict[str, Any],
    source: Path,
    model: str,
) -> dict[str, Any]:
    if stage not in {"transform", "load"}:
        raise OllamaError("AI recipe assistance supports Transform and Load stages")
    sheet_name = "Extract" if stage == "transform" else "Transform"
    context = build_dataset_context(source, sheet_name)
    allowed_context = {
        "task_instruction": (
            f"{task_instruction}\nReturn only a complete {stage} recipe JSON proposal. "
            "Do not request or infer access to data beyond the provided metadata and sample rows."
        ),
        "column_names": [column["name"] for column in context["columns"]],
        "data_types": {column["name"]: column["data_type"] for column in context["columns"]},
        "row_count": context["row_count"],
        "sample_rows": context["sample_rows"],
        "current_recipe_json": current_recipe,
    }
    body = {
        "model": model,
        "messages": [{"role": "user", "content": json.dumps(allowed_context, default=str)}],
        "stream": False,
        "format": RESPONSE_SCHEMA,
        "options": {"temperature": 0},
    }
    request = Request(
        OLLAMA_URL,
        data=json.dumps(body).encode("utf-8"),
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    try:
        with urlopen(request, timeout=120) as response:
            ollama_response = json.loads(response.read().decode("utf-8"))
    except HTTPError as exc:
        detail = exc.read().decode("utf-8", errors="replace")
        raise OllamaError(f"Ollama returned HTTP {exc.code}: {detail}") from exc
    except URLError as exc:
        raise OllamaError("Could not connect to local Ollama at 127.0.0.1:11434") from exc
    except (TimeoutError, json.JSONDecodeError) as exc:
        raise OllamaError(f"Ollama response failed: {exc}") from exc

    content = ollama_response.get("message", {}).get("content")
    if not isinstance(content, str):
        raise OllamaError("Ollama returned no JSON message content")
    try:
        proposal = json.loads(content)
    except json.JSONDecodeError as exc:
        raise OllamaError(f"Ollama returned invalid JSON: {exc}") from exc
    if set(proposal) != {"recipe", "summary"} or not isinstance(proposal["recipe"], dict):
        raise OllamaError("Ollama response must contain only 'recipe' and 'summary'")
    if not isinstance(proposal["summary"], str):
        raise OllamaError("Ollama proposal summary must be a string")
    _validate_recipe(stage, source, proposal["recipe"])
    return {
        **proposal,
        "stage": stage,
        "model": model,
        "context_summary": {
            "column_count": len(context["columns"]),
            "row_count": context["row_count"],
            "sample_rows_sent": len(context["sample_rows"]),
        },
    }


def _validate_recipe(stage: str, source: Path, recipe: dict[str, Any]) -> None:
    with tempfile.TemporaryDirectory(prefix="offline-etl-ai-") as temporary:
        directory = Path(temporary)
        copied_source = directory / source.name
        shutil.copy2(source, copied_source)
        try:
            if stage == "transform":
                run_transform(copied_source, directory, recipe)
            else:
                run_load(copied_source, directory, recipe)
        except (RecipeError, LoadRecipeError, OSError, TypeError, ValueError) as exc:
            raise OllamaError(f"AI recipe validation failed: {exc}") from exc


def _type_name(value: Any) -> str:
    if isinstance(value, bool):
        return "boolean"
    if isinstance(value, datetime):
        return "datetime"
    if isinstance(value, date):
        return "date"
    if isinstance(value, int):
        return "integer"
    if isinstance(value, float):
        return "number"
    return "string"


def _merged_type(types: set[str]) -> str:
    if not types:
        return "blank"
    if types <= {"integer", "number"}:
        return "number" if "number" in types else "integer"
    return next(iter(types)) if len(types) == 1 else "mixed"


def _json_value(value: Any) -> Any:
    if isinstance(value, (date, datetime)):
        return value.isoformat()
    return value
