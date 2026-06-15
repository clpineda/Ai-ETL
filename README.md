# Offline ETL Agent

Offline ETL Agent is a standalone desktop foundation for processing Excel files entirely on the local machine. It combines a Tauri + React interface with a Python FastAPI engine, DuckDB analytics, SQLite application storage, and Excel readers/writers.

No cloud service is used. Optional recipe suggestions run through a locally installed Ollama model, and no complete dataset is sent to it.

## Repository layout

```text
apps/desktop/          Tauri 2 + React + TypeScript desktop app
services/engine/       FastAPI local ETL engine
data/projects/         Per-project inputs and generated workbooks
data/app.db            Local SQLite database (created/initialized by the engine)
```

Each ETL project is designed to produce:

```text
Extract.xlsx
Transform.xlsx
Load.xlsx
```

## Prerequisites

- Node.js 20 or newer
- npm 10 or newer
- Rust stable toolchain
- Python 3.11 or newer
- Tauri 2 operating-system prerequisites: https://v2.tauri.app/start/prerequisites/

Internet access is only needed once to install npm, Cargo, and Python dependencies. After dependencies are installed, development and runtime processing are local and offline.

## Install

From the repository root:

```powershell
npm install

python -m venv services/engine/.venv
services/engine/.venv/Scripts/Activate.ps1
pip install -r services/engine/requirements.txt
```

## Run the local engine

```powershell
services/engine/.venv/Scripts/Activate.ps1
cd services/engine
uvicorn app.main:app --host 127.0.0.1 --port 8765 --reload
```

The health endpoint is available at `http://127.0.0.1:8765/health`. On first startup the engine initializes `data/app.db` and `data/projects/`.

## Run the desktop app

In another terminal, from the repository root:

```powershell
npm run desktop:dev
```

For browser-only UI development:

```powershell
npm run desktop:web
```

## Full workflow

1. Open the Dashboard and create a project. Its files are stored under `data/projects/{project_name}/`.
2. Use **Import Raw** on the Raw stage card to add one `.xlsx` or `.csv` file. The app profiles its rows, columns, and sheets without modifying the source.
3. Select the source sheet, review the **Extract Recipe** tab, and run **Extract** to create `extract/Extract.xlsx`.
4. Edit the JSON in **Transform Recipe**, then run **Transform** to create `transform/Transform.xlsx`.
5. Edit the JSON in **Load Recipe**, then run **Load** to create the formatted `load/Load.xlsx` workbook and optional KPI sheet.
6. Use **Refresh Pipeline** to run Extract, Transform, and Load in sequence. The run stops at the first failed stage.
7. Review validation summaries and the Logs panel. **Open Output Folder** opens the local project directory, while **Export Logs** creates a ZIP under the project's `exports/` folder.
8. Optionally use the local AI assistant to propose Transform or Load recipe JSON. Review and approve every proposal before running a stage.

Training Mode is optional. It compares example Raw, Extract, Transform, and Load workbooks and proposes deterministic starter recipes without using AI.

## Tests

```powershell
services/engine/.venv/Scripts/Activate.ps1
cd services/engine
pip install -e .[dev]
pytest
```

## Current scope

The app can create and reopen local projects, import and profile one `.xlsx` or `.csv` file, run Extract/Transform/Load individually or as a monitored full refresh, inspect local logs, open generated output folders, learn starter recipes from sample files, and request validated recipe proposals from local Ollama.

### Project API

- `GET /projects` lists saved projects.
- `POST /projects` creates a project from `{ "name": "Monthly Sales" }`.
- `GET /projects/{id}` opens one project and its saved profile.
- `POST /projects/{id}/profile` accepts one multipart `.xlsx` or `.csv` upload.
- `POST /projects/{id}/extract` accepts `{ "sheet_name": "Sales" }` and creates `extract/Extract.xlsx` plus `extract/extract_recipe.json`.
- `POST /projects/{id}/transform` accepts `{ "recipe": { ... } }` and creates `transform/Transform.xlsx` plus `transform/transform_recipe.json`.
- `POST /projects/{id}/load` accepts `{ "recipe": { ... } }` and creates `load/Load.xlsx` plus `load/load_recipe.json`.
- `POST /projects/{id}/pipeline` starts a background Extract -> Transform -> Load refresh using the supplied sheet and recipes.
- `GET /projects/{id}/pipeline` returns live Pending, Running, Success, or Failed stage states.
- `POST /projects/{id}/training/analyze` accepts four multipart `.xlsx` samples and returns unsaved deterministic proposals.
- `POST /projects/{id}/training/save` persists the user-reviewed Extract, Transform, and Load proposals.

The Extract stage uses the selected sheet's first row as headers, trims and safely deduplicates those headers, removes fully empty data rows, and preserves the remaining source values. The imported raw file is opened read-only and is never edited.

### Transform recipe

Transform reads only `extract/Extract.xlsx`. Rules execute in this order: rename columns, fill blanks, convert dates, convert numbers, filter rows, create calculated columns, and remove duplicates.

```json
{
  "rename_columns": {"Amount": "Revenue"},
  "remove_duplicates": {"enabled": true, "columns": ["Order ID"]},
  "convert_dates": [{"column": "Order Date", "formats": ["%Y-%m-%d", "%m/%d/%Y"]}],
  "convert_numbers": [{"column": "Revenue", "thousands_separator": ",", "decimal_separator": "."}],
  "fill_blanks": [{"column": "Status", "value": "Unknown"}],
  "filters": [{"column": "Revenue", "operator": "gte", "value": 0}],
  "calculated_columns": [{"name": "Tax", "expression": "{Revenue} * 0.12"}]
}
```

Calculated expressions permit column references, literal values, and arithmetic only. Invalid recipes return a clear `422` response and do not replace the previous successful output.

### Load recipe

Load reads only `transform/Transform.xlsx`. It can select detail columns or group rows and calculate named numeric aggregates. The output is an Excel table with frozen headers, filters, alternating row styling, fitted columns, and an optional KPI sheet.

```json
{
  "select_columns": ["Region", "Revenue", "Units"],
  "group_by": ["Region"],
  "aggregations": [
    {"column": "Revenue", "function": "sum", "alias": "Total Revenue"},
    {"column": "Revenue", "function": "average", "alias": "Average Revenue"},
    {"column": "Units", "function": "count", "alias": "Sale Count"}
  ],
  "sort": [{"column": "Total Revenue", "direction": "desc"}],
  "create_kpi_summary": true
}
```

Supported aggregation functions are `sum`, `count`, `average`, `min`, and `max`. Invalid recipes do not replace the last successful Load output.

### Full pipeline refresh

The dashboard's **Refresh Pipeline** action runs Extract, Transform, and Load in order. A failed stage stops the run immediately, leaving later stages Pending. Each run appends timestamped events to `data/projects/{project_name}/logs/pipeline.log`. After outputs are generated, **Open Output Folder** opens the local project directory through Tauri (or the local engine during browser-only development).

### Training Mode

Training Mode accepts completed `Raw.xlsx`, `Extract.xlsx`, `Transform.xlsx`, and `Load.xlsx` samples. The local Python engine compares each adjacent stage and proposes recipes using deterministic value and structure matching only. It detects empty-row removal, column renames/removals, simple arithmetic columns, duplicate removal, detail-column selection, and grouped numeric aggregates.

Analysis does not save recipes. The user reviews and edits all three JSON drafts first, then **Save Reviewed Recipes** writes them under `data/projects/{project_name}/training/recipes/`, records the reviewed proposal in SQLite, and seeds the normal Dashboard recipe editors. Ambiguous or unsupported differences are listed as warnings instead of invoking an AI model.

### Local AI assistant

The Dashboard recipe chat connects only to the local Ollama API at `http://127.0.0.1:11434/api/chat`. Its default model is `qwen2.5-coder:7b`, configurable under Settings.

For each request, the backend sends only the task instruction, column names, inferred data types, row count, at most 20 sample rows, and the current recipe JSON. It never sends the complete workbook or dataset. Ollama is required to return structured JSON containing a recipe proposal and short summary. The backend runs the proposed recipe against a temporary copy of the stage input before displaying it.

Proposals are not applied automatically. The user must select **Approve Recipe Changes**, which copies the validated JSON into the corresponding editor. The recipe is persisted only when that stage or the full pipeline is subsequently run.

### Safety and recovery

- Imported raw files are marked read-only after successful validation and are never used as output targets.
- Before replacing `Extract.xlsx`, `Transform.xlsx`, or `Load.xlsx`, the previous workbook is copied to a timestamped path under `backups/outputs/`.
- Before replacing a persisted recipe, the previous JSON is copied under `backups/recipes/` and recorded in `backups/backup_history.jsonl`.
- **Undo Last Recipe Change** restores the newest unused recipe backup and synchronizes the restored recipe with SQLite.
- **Open Project Folder** opens the selected local project directory.
- **Export Logs** creates a timestamped ZIP under `exports/` containing the project's `logs/` directory.

User-facing failures distinguish missing files, invalid recipes, invalid column names, and unsupported Excel formats.
