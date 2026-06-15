import io
import json
import stat
import time
import zipfile
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from openpyxl import Workbook, load_workbook

from app import ai, database, main
from app.main import app


def make_workbook() -> bytes:
    output = io.BytesIO()
    workbook = Workbook()
    sheet = workbook.active
    sheet.title = "Sales"
    sheet.append(["Order ID", "Amount"])
    sheet.append([1, 10.5])
    sheet.append([2, 20])
    workbook.create_sheet("Empty")
    workbook.save(output)
    return output.getvalue()


@pytest.fixture(autouse=True)
def isolated_storage(tmp_path, monkeypatch):
    projects_dir = tmp_path / "projects"
    projects_dir.mkdir()
    monkeypatch.setattr(database, "DATABASE_PATH", tmp_path / "app.db")
    monkeypatch.setattr(main, "PROJECTS_DIR", projects_dir)


def test_create_and_profile_project() -> None:
    with TestClient(app) as client:
        name = "Test Project"
        created = client.post("/projects", json={"name": name})
        assert created.status_code == 201
        project = created.json()
        response = client.post(
            f"/projects/{project['id']}/profile",
            files={
                "file": (
                    "sales.xlsx",
                    make_workbook(),
                    "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                )
            },
        )
        assert response.status_code == 200
        project = response.json()

    assert project["profile"]["file_name"] == "sales.xlsx"
    assert project["profile"]["row_count"] == 2
    assert project["profile"]["column_count"] == 2
    assert project["profile"]["sheet_names"] == ["Sales", "Empty"]
    assert project["profile"]["columns"][:2] == ["Order ID", "Amount"]


def test_extract_removes_empty_rows_and_standardizes_headers(tmp_path) -> None:
    with TestClient(app) as client:
        created = client.post("/projects", json={"name": "Extract Project"}).json()
        workbook = Workbook()
        sheet = workbook.active
        sheet.title = "Orders"
        sheet.append([" Name ", "Name", "", "NAME_2"])
        sheet.append([" Alice ", 10, "x", "kept"])
        sheet.append([None, "  ", None, None])
        sheet.append(["Bob", 20, "y", "also kept"])
        raw = io.BytesIO()
        workbook.save(raw)
        imported = client.post(
            f"/projects/{created['id']}/profile",
            files={"file": ("orders.xlsx", raw.getvalue())},
        )
        assert imported.status_code == 200

        response = client.post(
            f"/projects/{created['id']}/extract",
            json={"sheet_name": "Orders"},
        )
        assert response.status_code == 200
        result = response.json()["extract"]

    assert result["input_rows"] == 3
    assert result["output_rows"] == 2
    assert result["removed_empty_rows"] == 1
    assert result["columns"] == ["Name", "Name_2", "Column 3", "NAME_2_2"]

    project_dir = main.PROJECTS_DIR / "Extract Project"
    assert (project_dir / "raw" / "orders.xlsx").is_file()
    assert (project_dir / "extract" / "Extract.xlsx").is_file()
    assert (project_dir / "extract" / "extract_recipe.json").is_file()

    extracted = load_workbook(project_dir / "extract" / "Extract.xlsx", data_only=False)
    values = list(extracted["Extract"].values)
    extracted.close()
    assert values[0] == ("Name", "Name_2", "Column 3", "NAME_2_2")
    assert values[1][0] == " Alice "


def test_transform_applies_rules_and_rejects_invalid_recipe() -> None:
    with TestClient(app) as client:
        created = client.post("/projects", json={"name": "Transform Project"}).json()
        workbook = Workbook()
        sheet = workbook.active
        sheet.title = "Orders"
        sheet.append(["ID", "Order Date", "Amount", "Status"])
        sheet.append([1, "2026-01-01", "1,000.50", None])
        sheet.append([1, "2026-01-01", "1,000.50", None])
        sheet.append([2, "01/02/2026", "5", "small"])
        sheet.append([3, "2026-01-03", "20", "ready"])
        raw = io.BytesIO()
        workbook.save(raw)
        client.post(
            f"/projects/{created['id']}/profile",
            files={"file": ("orders.xlsx", raw.getvalue())},
        )
        client.post(
            f"/projects/{created['id']}/extract",
            json={"sheet_name": "Orders"},
        )
        recipe = {
            "rename_columns": {"Amount": "Revenue"},
            "remove_duplicates": {"enabled": True, "columns": ["ID"]},
            "convert_dates": [
                {"column": "Order Date", "formats": ["%Y-%m-%d", "%m/%d/%Y"]}
            ],
            "convert_numbers": [
                {
                    "column": "Revenue",
                    "thousands_separator": ",",
                    "decimal_separator": ".",
                }
            ],
            "fill_blanks": [{"column": "Status", "value": "unknown"}],
            "filters": [{"column": "Revenue", "operator": "gte", "value": 10}],
            "calculated_columns": [
                {"name": "Double Revenue", "expression": "{Revenue} * 2"}
            ],
        }
        response = client.post(
            f"/projects/{created['id']}/transform", json={"recipe": recipe}
        )
        assert response.status_code == 200
        result = response.json()["transform"]

        project_dir = main.PROJECTS_DIR / "Transform Project"
        output_path = project_dir / "transform" / "Transform.xlsx"
        successful_output = output_path.read_bytes()
        invalid = client.post(
            f"/projects/{created['id']}/transform",
            json={"recipe": {"filters": [{"column": "Missing", "operator": "eq", "value": 1}]}},
        )

    assert result["summary"]["before"]["row_count"] == 4
    assert result["summary"]["after"]["row_count"] == 2
    assert result["summary"]["filtered_rows"] == 1
    assert result["summary"]["duplicates_removed"] == 1
    assert result["summary"]["after"]["columns"][-1] == "Double Revenue"
    assert (project_dir / "transform" / "transform_recipe.json").is_file()

    transformed = load_workbook(output_path, data_only=False)
    values = list(transformed["Transform"].values)
    transformed.close()
    assert values[0] == ("ID", "Order Date", "Revenue", "Status", "Double Revenue")
    assert values[1][2:] == (1000.5, "unknown", 2001)
    assert invalid.status_code == 422
    assert "unknown column 'Missing'" in invalid.json()["detail"]
    assert output_path.read_bytes() == successful_output


def test_load_groups_aggregates_sorts_and_creates_kpis() -> None:
    with TestClient(app) as client:
        created = client.post("/projects", json={"name": "Load Project"}).json()
        workbook = Workbook()
        sheet = workbook.active
        sheet.title = "Sales"
        sheet.append(["Region", "Revenue", "Units"])
        sheet.append(["North", 100, 2])
        sheet.append(["South", 40, 1])
        sheet.append(["North", 50, 3])
        raw = io.BytesIO()
        workbook.save(raw)
        client.post(
            f"/projects/{created['id']}/profile",
            files={"file": ("sales.xlsx", raw.getvalue())},
        )
        client.post(f"/projects/{created['id']}/extract", json={"sheet_name": "Sales"})
        client.post(f"/projects/{created['id']}/transform", json={"recipe": {}})

        recipe = {
            "select_columns": ["Region", "Revenue", "Units"],
            "group_by": ["Region"],
            "aggregations": [
                {"column": "Revenue", "function": "sum", "alias": "Total Revenue"},
                {"column": "Revenue", "function": "average", "alias": "Average Revenue"},
                {"column": "Units", "function": "count", "alias": "Sale Count"},
                {"column": "Units", "function": "min", "alias": "Min Units"},
                {"column": "Units", "function": "max", "alias": "Max Units"},
            ],
            "sort": [{"column": "Total Revenue", "direction": "desc"}],
            "create_kpi_summary": True,
        }
        response = client.post(f"/projects/{created['id']}/load", json={"recipe": recipe})
        assert response.status_code == 200
        result = response.json()["load"]

        project_dir = main.PROJECTS_DIR / "Load Project"
        output_path = project_dir / "load" / "Load.xlsx"
        successful_output = output_path.read_bytes()
        invalid = client.post(
            f"/projects/{created['id']}/load",
            json={"recipe": {"group_by": ["Missing"], "aggregations": []}},
        )

    assert result["summary"]["source_rows"] == 3
    assert result["summary"]["output_rows"] == 2
    assert result["summary"]["grouped_columns"] == ["Region"]
    assert len(result["summary"]["aggregations_performed"]) == 5
    assert result["summary"]["kpi_summary_created"] is True
    assert (project_dir / "load" / "load_recipe.json").is_file()

    loaded = load_workbook(output_path, data_only=True)
    assert loaded.sheetnames == ["Load", "KPI Summary"]
    values = list(loaded["Load"].values)
    assert values[0] == (
        "Region", "Total Revenue", "Average Revenue", "Sale Count", "Min Units", "Max Units"
    )
    assert values[1] == ("North", 150, 75, 2, 2, 3)
    assert "LoadData" in loaded["Load"].tables
    assert "KpiSummary" in loaded["KPI Summary"].tables
    loaded.close()
    assert invalid.status_code == 422
    assert "unknown column 'Missing'" in invalid.json()["detail"]
    assert output_path.read_bytes() == successful_output


def _wait_for_pipeline(client: TestClient, project_id: int) -> dict:
    for _ in range(100):
        response = client.get(f"/projects/{project_id}/pipeline")
        pipeline = response.json()["pipeline"]
        if pipeline and not pipeline["running"]:
            return response.json()
        time.sleep(0.02)
    raise AssertionError("Pipeline did not finish")


def test_refresh_pipeline_runs_all_stages_and_writes_log() -> None:
    with TestClient(app) as client:
        created = client.post("/projects", json={"name": "Pipeline Project"}).json()
        workbook = Workbook()
        sheet = workbook.active
        sheet.title = "Sales"
        sheet.append(["Region", "Revenue"])
        sheet.append(["North", 100])
        sheet.append(["South", 40])
        raw = io.BytesIO()
        workbook.save(raw)
        client.post(
            f"/projects/{created['id']}/profile",
            files={"file": ("sales.xlsx", raw.getvalue())},
        )
        started = client.post(
            f"/projects/{created['id']}/pipeline",
            json={
                "sheet_name": "Sales",
                "transform_recipe": {},
                "load_recipe": {
                    "group_by": ["Region"],
                    "aggregations": [
                        {"column": "Revenue", "function": "sum", "alias": "Total Revenue"}
                    ],
                },
            },
        )
        assert started.status_code == 202
        result = _wait_for_pipeline(client, created["id"])

    pipeline = result["pipeline"]
    assert [pipeline["stages"][stage]["status"] for stage in ("extract", "transform", "load")] == [
        "Success", "Success", "Success"
    ]
    project_dir = main.PROJECTS_DIR / "Pipeline Project"
    assert (project_dir / "extract" / "Extract.xlsx").is_file()
    assert (project_dir / "transform" / "Transform.xlsx").is_file()
    assert (project_dir / "load" / "Load.xlsx").is_file()
    log = (project_dir / "logs" / "pipeline.log").read_text(encoding="utf-8")
    assert log.index("Extract started") < log.index("Transform started") < log.index("Load started")
    assert "Pipeline refresh completed successfully" in log


def test_refresh_pipeline_stops_after_failed_stage() -> None:
    with TestClient(app) as client:
        created = client.post("/projects", json={"name": "Failed Pipeline"}).json()
        client.post(
            f"/projects/{created['id']}/profile",
            files={"file": ("sales.xlsx", make_workbook())},
        )
        client.post(
            f"/projects/{created['id']}/pipeline",
            json={
                "sheet_name": "Sales",
                "transform_recipe": {
                    "filters": [{"column": "Missing", "operator": "eq", "value": 1}]
                },
                "load_recipe": {},
            },
        )
        result = _wait_for_pipeline(client, created["id"])

    pipeline = result["pipeline"]
    assert pipeline["stages"]["extract"]["status"] == "Success"
    assert pipeline["stages"]["transform"]["status"] == "Failed"
    assert pipeline["stages"]["load"]["status"] == "Pending"
    assert "unknown column 'Missing'" in pipeline["error"]
    project_dir = main.PROJECTS_DIR / "Failed Pipeline"
    assert not (project_dir / "load" / "Load.xlsx").exists()
    assert "Transform failed" in (project_dir / "logs" / "pipeline.log").read_text(encoding="utf-8")


def _workbook_bytes(columns, rows, title="Sheet1") -> bytes:
    workbook = Workbook()
    sheet = workbook.active
    sheet.title = title
    sheet.append(columns)
    for row in rows:
        sheet.append(row)
    output = io.BytesIO()
    workbook.save(output)
    return output.getvalue()


def test_training_mode_proposes_and_saves_reviewed_recipes() -> None:
    raw = _workbook_bytes(
        ["Region", "Amount", "Units", "Drop"],
        [["North", 10, 2, "x"], [None, None, None, None], ["North", 10, 2, "x"], ["South", 5, 3, "y"]],
        "Raw Data",
    )
    extract = _workbook_bytes(
        ["Region", "Amount", "Units", "Drop"],
        [["North", 10, 2, "x"], ["North", 10, 2, "x"], ["South", 5, 3, "y"]],
        "Extract",
    )
    transform = _workbook_bytes(
        ["Region", "Revenue", "Units", "Total"],
        [["North", 10, 2, 20], ["South", 5, 3, 15]],
        "Transform",
    )
    load = _workbook_bytes(
        ["Region", "Total Revenue", "Sale Count"],
        [["North", 20, 1], ["South", 15, 1]],
        "Load",
    )

    with TestClient(app) as client:
        project = client.post("/projects", json={"name": "Training Project"}).json()
        analyzed = client.post(
            f"/projects/{project['id']}/training/analyze",
            files={
                "raw": ("Raw.xlsx", raw),
                "extract": ("Extract.xlsx", extract),
                "transform": ("Transform.xlsx", transform),
                "load": ("Load.xlsx", load),
            },
        )
        assert analyzed.status_code == 200
        proposals = analyzed.json()["proposals"]
        project_dir = main.PROJECTS_DIR / "Training Project"
        assert not (project_dir / "training" / "recipes" / "transform_recipe.json").exists()

        saved = client.post(
            f"/projects/{project['id']}/training/save",
            json={stage: proposals[stage] for stage in ("extract", "transform", "load")},
        )
        assert saved.status_code == 200
        saved_project = saved.json()

    assert proposals["extract"]["detected"]["removed_empty_rows"] == 1
    transform_rules = proposals["transform"]["rules"]
    assert transform_rules["rename_columns"] == {"Amount": "Revenue"}
    assert transform_rules["remove_columns"] == ["Drop"]
    assert transform_rules["remove_duplicates"]["enabled"] is True
    assert transform_rules["calculated_columns"] == [
        {"name": "Total", "expression": "{Revenue} * {Units}"}
    ]
    load_rules = proposals["load"]["rules"]
    assert load_rules["group_by"] == ["Region"]
    assert {rule["alias"] for rule in load_rules["aggregations"]} == {"Total Revenue", "Sale Count"}
    assert saved_project["training"]["saved"] is True
    for stage in ("extract", "transform", "load"):
        assert (project_dir / "training" / "recipes" / f"{stage}_recipe.json").is_file()


class _OllamaResponse:
    def __init__(self, recipe):
        self.payload = json.dumps({
            "message": {"content": json.dumps({"recipe": recipe, "summary": "Validated proposal"})}
        }).encode("utf-8")

    def __enter__(self):
        return self

    def __exit__(self, *_):
        return False

    def read(self):
        return self.payload


def test_local_ai_caps_context_validates_json_and_uses_saved_model(monkeypatch) -> None:
    captured = {}

    def fake_urlopen(request, timeout):
        captured["body"] = json.loads(request.data.decode("utf-8"))
        captured["timeout"] = timeout
        return _OllamaResponse({})

    monkeypatch.setattr(ai, "urlopen", fake_urlopen)
    rows = [[index, index * 2] for index in range(30)]
    with TestClient(app) as client:
        project = client.post("/projects", json={"name": "AI Project"}).json()
        client.post(
            f"/projects/{project['id']}/profile",
            files={"file": ("values.xlsx", _workbook_bytes(["Value", "Double"], rows, "Data"))},
        )
        client.post(f"/projects/{project['id']}/extract", json={"sheet_name": "Data"})
        settings = client.put("/settings", json={"ollama_model": "local-test-model:latest"})
        assert settings.status_code == 200
        response = client.post(
            f"/projects/{project['id']}/assistant/propose",
            json={
                "stage": "transform",
                "task_instruction": "Keep the current recipe.",
                "current_recipe": {},
            },
        )

    assert response.status_code == 200
    proposal = response.json()["proposal"]
    assert proposal["model"] == "local-test-model:latest"
    assert proposal["context_summary"] == {"column_count": 2, "row_count": 30, "sample_rows_sent": 20}
    request_body = captured["body"]
    assert request_body["model"] == "local-test-model:latest"
    assert request_body["stream"] is False
    assert request_body["options"]["temperature"] == 0
    context = json.loads(request_body["messages"][0]["content"])
    assert set(context) == {
        "task_instruction", "column_names", "data_types", "row_count", "sample_rows", "current_recipe_json"
    }
    assert len(context["sample_rows"]) == 20
    assert context["row_count"] == 30
    assert "dataset" not in context


def test_local_ai_rejects_invalid_recipe(monkeypatch) -> None:
    monkeypatch.setattr(
        ai,
        "urlopen",
        lambda request, timeout: _OllamaResponse(
            {"filters": [{"column": "Missing", "operator": "eq", "value": 1}]}
        ),
    )
    with TestClient(app) as client:
        project = client.post("/projects", json={"name": "Invalid AI"}).json()
        client.post(
            f"/projects/{project['id']}/profile",
            files={"file": ("sales.xlsx", make_workbook())},
        )
        client.post(f"/projects/{project['id']}/extract", json={"sheet_name": "Sales"})
        response = client.post(
            f"/projects/{project['id']}/assistant/propose",
            json={"stage": "transform", "task_instruction": "Filter data", "current_recipe": {}},
        )

    assert response.status_code == 422
    assert "AI recipe validation failed" in response.json()["detail"]
    assert "unknown column 'Missing'" in response.json()["detail"]


def test_safety_backups_read_only_raw_undo_and_log_export() -> None:
    with TestClient(app) as client:
        project = client.post("/projects", json={"name": "Safety Project"}).json()
        imported = client.post(
            f"/projects/{project['id']}/profile",
            files={"file": ("sales.xlsx", make_workbook())},
        )
        assert imported.status_code == 200
        project_dir = main.PROJECTS_DIR / "Safety Project"
        raw_path = project_dir / "raw" / "sales.xlsx"
        assert raw_path.stat().st_mode & stat.S_IWUSR == 0

        client.post(f"/projects/{project['id']}/extract", json={"sheet_name": "Sales"})
        client.post(f"/projects/{project['id']}/extract", json={"sheet_name": "Sales"})
        assert list((project_dir / "backups" / "outputs" / "extract").glob("Extract.*.xlsx"))
        assert list((project_dir / "backups" / "recipes" / "extract").glob("extract_recipe.*.json"))

        client.post(f"/projects/{project['id']}/transform", json={"recipe": {}})
        changed = client.post(
            f"/projects/{project['id']}/transform",
            json={"recipe": {"rename_columns": {"Order ID": "ID"}}},
        )
        assert changed.status_code == 200
        undo = client.post(f"/projects/{project['id']}/recipes/undo")
        assert undo.status_code == 200
        assert undo.json()["restored"]["stage"] == "transform"
        assert undo.json()["recipe"]["rename_columns"] == {}
        reopened = client.get(f"/projects/{project['id']}").json()
        assert reopened["transform"]["recipe"]["rename_columns"] == {}

        logs_dir = project_dir / "logs"
        logs_dir.mkdir(exist_ok=True)
        (logs_dir / "pipeline.log").write_text("safe log\n", encoding="utf-8")
        exported = client.post(f"/projects/{project['id']}/logs/export")
        assert exported.status_code == 200

    export_path = Path(exported.json()["file"])
    assert export_path.is_file()
    with zipfile.ZipFile(export_path) as archive:
        assert "logs/pipeline.log" in archive.namelist()


def test_safety_errors_are_clear() -> None:
    with TestClient(app) as client:
        project = client.post("/projects", json={"name": "Safety Errors"}).json()
        unsupported = client.post(
            f"/projects/{project['id']}/profile",
            files={"file": ("legacy.xls", b"not excel")},
        )
        missing = client.post(
            f"/projects/{project['id']}/transform",
            json={"recipe": {}},
        )

    assert unsupported.status_code == 415
    assert unsupported.json()["detail"].startswith("Unsupported Excel format:")
    assert missing.status_code == 409
    assert "Run Extract" in missing.json()["detail"]
