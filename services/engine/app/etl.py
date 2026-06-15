import csv
import json
from datetime import date, datetime
from pathlib import Path
from typing import Any

import duckdb
import xlsxwriter
from openpyxl import Workbook, load_workbook

from app.safety import replace_with_backup, write_json_with_backup


OUTPUT_NAMES = ("Extract.xlsx", "Transform.xlsx", "Load.xlsx")


def _column_names(values: tuple[Any, ...]) -> list[str]:
    return [
        str(value).strip() if value is not None and str(value).strip() else f"Column {index}"
        for index, value in enumerate(values, start=1)
    ]


def standardize_column_names(values: tuple[Any, ...]) -> list[str]:
    columns: list[str] = []
    used: set[str] = set()
    for index, value in enumerate(values, start=1):
        base = str(value).strip() if value is not None and str(value).strip() else f"Column {index}"
        candidate = base
        suffix = 2
        while candidate.casefold() in used:
            candidate = f"{base}_{suffix}"
            suffix += 1
        columns.append(candidate)
        used.add(candidate.casefold())
    return columns


def _row_is_empty(row: tuple[Any, ...] | list[Any]) -> bool:
    return all(value is None or (isinstance(value, str) and not value.strip()) for value in row)


def _read_extract_rows(source: Path, sheet_name: str) -> tuple[list[str], list[list[Any]], int]:
    if source.suffix.lower() == ".xlsx":
        workbook = load_workbook(source, read_only=True, data_only=False)
        try:
            if sheet_name not in workbook.sheetnames:
                raise ValueError(f"Sheet '{sheet_name}' was not found")
            sheet = workbook[sheet_name]
            rows = sheet.iter_rows(values_only=True)
            header = tuple(next(rows, ()))
            columns = standardize_column_names(header)
            input_rows = 0
            usable_rows: list[list[Any]] = []
            for row in rows:
                input_rows += 1
                values = list(row[: len(columns)])
                if not _row_is_empty(values):
                    usable_rows.append(values)
            return columns, usable_rows, input_rows
        finally:
            workbook.close()

    with source.open("r", encoding="utf-8-sig", newline="") as handle:
        sample = handle.read(8192)
        handle.seek(0)
        try:
            dialect = csv.Sniffer().sniff(sample, delimiters=",;\t|")
        except csv.Error:
            dialect = csv.excel
        reader = csv.reader(handle, dialect)
        header = list(next(reader, []))
        source_rows = [list(row) for row in reader]
        input_rows = len(source_rows)
        width = max([len(header), *(len(row) for row in source_rows)], default=0)
        header.extend([None] * (width - len(header)))
        columns = standardize_column_names(tuple(header))
        usable_rows = []
        for values in source_rows:
            values.extend([None] * (width - len(values)))
            if not _row_is_empty(values):
                usable_rows.append(values)
        return columns, usable_rows, input_rows


def run_extract(source: Path, project_dir: Path, sheet_name: str) -> dict[str, Any]:
    columns, rows, input_rows = _read_extract_rows(source, sheet_name)
    if not columns:
        raise ValueError("The selected sheet does not contain a header row")

    extract_dir = project_dir / "extract"
    extract_dir.mkdir(parents=True, exist_ok=True)
    output_path = extract_dir / "Extract.xlsx"
    temporary_path = extract_dir / "Extract.tmp.xlsx"
    workbook = Workbook(write_only=True)
    output_sheet = workbook.create_sheet("Extract")
    output_sheet.append(columns)
    for row in rows:
        output_sheet.append(row)
    workbook.save(temporary_path)
    replace_with_backup(temporary_path, output_path, project_dir, "outputs")

    summary = {
        "selected_sheet": sheet_name,
        "input_rows": input_rows,
        "output_rows": len(rows),
        "removed_empty_rows": input_rows - len(rows),
        "columns": columns,
        "output_file": "extract/Extract.xlsx",
        "recipe_file": "extract/extract_recipe.json",
    }
    recipe = {
        "stage": "extract",
        "source_file": source.name,
        "selected_sheet": sheet_name,
        "output_file": "Extract.xlsx",
        "steps": [
            "Read the selected sheet using the first row as column names",
            "Trim surrounding whitespace from column names",
            "Standardize empty and duplicate column names",
            "Remove fully empty data rows",
            "Write remaining values without modifying the raw source file",
        ],
        "validation": summary,
    }
    recipe_path = extract_dir / "extract_recipe.json"
    write_json_with_backup(recipe_path, recipe, project_dir)
    return summary


def _json_value(value: Any) -> str:
    if isinstance(value, (datetime, date)):
        return value.isoformat()
    return str(value)


def profile_xlsx(source: Path) -> dict[str, Any]:
    workbook = load_workbook(source, read_only=True, data_only=True)
    try:
        sheets = []
        all_columns: list[str] = []
        total_rows = 0
        max_columns = 0
        for sheet in workbook.worksheets:
            first_row = next(sheet.iter_rows(min_row=1, max_row=1, values_only=True), ())
            columns = _column_names(first_row)
            data_rows = max(sheet.max_row - 1, 0)
            total_rows += data_rows
            max_columns = max(max_columns, len(columns))
            for column in columns:
                if column not in all_columns:
                    all_columns.append(column)
            sheets.append(
                {
                    "name": sheet.title,
                    "row_count": data_rows,
                    "column_count": len(columns),
                    "columns": columns,
                }
            )
        return {
            "file_name": source.name,
            "file_type": "xlsx",
            "row_count": total_rows,
            "column_count": max_columns,
            "sheet_names": [sheet["name"] for sheet in sheets],
            "columns": all_columns,
            "sheets": sheets,
        }
    finally:
        workbook.close()


def profile_csv(source: Path) -> dict[str, Any]:
    with source.open("r", encoding="utf-8-sig", newline="") as handle:
        sample = handle.read(8192)
        handle.seek(0)
        try:
            dialect = csv.Sniffer().sniff(sample, delimiters=",;\t|")
        except csv.Error:
            dialect = csv.excel
        reader = csv.reader(handle, dialect)
        header = next(reader, [])
        columns = _column_names(tuple(header))
        row_count = sum(1 for row in reader if any(cell.strip() for cell in row))

    return {
        "file_name": source.name,
        "file_type": "csv",
        "row_count": row_count,
        "column_count": len(columns),
        "sheet_names": ["CSV"],
        "columns": columns,
        "sheets": [
            {
                "name": "CSV",
                "row_count": row_count,
                "column_count": len(columns),
                "columns": columns,
            }
        ],
    }


def profile_file(source: Path) -> dict[str, Any]:
    if source.suffix.lower() == ".xlsx":
        return profile_xlsx(source)
    if source.suffix.lower() == ".csv":
        return profile_csv(source)
    raise ValueError("Only .xlsx and .csv files are supported")


def create_placeholder_outputs(project_dir: Path) -> list[Path]:
    """Create the three output contracts until pipeline rules are configured."""
    project_dir.mkdir(parents=True, exist_ok=True)
    created = []
    with duckdb.connect(":memory:") as connection:
        engine_version = connection.execute("SELECT version()").fetchone()[0]

    for output_name in OUTPUT_NAMES:
        output_path = project_dir / output_name
        with xlsxwriter.Workbook(output_path) as workbook:
            sheet = workbook.add_worksheet("Status")
            sheet.write_row(0, 0, ["Output", "Status", "Engine"])
            sheet.write_row(1, 0, [output_name, "Ready for pipeline rules", engine_version])
        created.append(output_path)
    return created
