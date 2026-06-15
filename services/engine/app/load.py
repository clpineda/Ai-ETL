import json
from collections import OrderedDict
from pathlib import Path
from typing import Any

from openpyxl import Workbook, load_workbook
from openpyxl.styles import Alignment, Font, PatternFill
from openpyxl.tables import Table, TableStyleInfo
from openpyxl.utils import get_column_letter

from app.safety import replace_with_backup, write_json_with_backup


class LoadRecipeError(ValueError):
    pass


DEFAULT_LOAD_RECIPE = {
    "select_columns": [],
    "group_by": [],
    "aggregations": [],
    "sort": [],
    "create_kpi_summary": True,
}
AGGREGATE_FUNCTIONS = {"sum", "count", "average", "min", "max"}
SORT_DIRECTIONS = {"asc", "desc"}


def _read_transform(source: Path) -> tuple[list[str], list[dict[str, Any]]]:
    workbook = load_workbook(source, read_only=True, data_only=True)
    try:
        sheet = workbook["Transform"] if "Transform" in workbook.sheetnames else workbook.active
        values = sheet.iter_rows(values_only=True)
        columns = [str(value) for value in next(values, ())]
        return columns, [dict(zip(columns, row)) for row in values]
    finally:
        workbook.close()


def _list(recipe: dict[str, Any], key: str) -> list[Any]:
    value = recipe.get(key, DEFAULT_LOAD_RECIPE[key])
    if not isinstance(value, list):
        raise LoadRecipeError(f"'{key}' must be a JSON array")
    return value


def _column(columns: list[str], value: Any, path: str) -> str:
    if not isinstance(value, str) or not value:
        raise LoadRecipeError(f"{path} must be a non-empty column name")
    if value not in columns:
        raise LoadRecipeError(f"{path} references unknown column '{value}'")
    return value


def _numeric_values(rows: list[dict[str, Any]], column: str, path: str) -> list[int | float]:
    values = []
    for row_number, row in enumerate(rows, start=2):
        value = row.get(column)
        if value is None or (isinstance(value, str) and not value.strip()):
            continue
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            raise LoadRecipeError(f"{path} requires numeric values; row {row_number} contains '{value}'")
        values.append(value)
    return values


def _aggregate(rows: list[dict[str, Any]], rule: dict[str, str], path: str) -> int | float | None:
    values = _numeric_values(rows, rule["column"], path)
    function = rule["function"]
    if function == "count":
        return len(values)
    if not values:
        return None
    if function == "sum":
        return sum(values)
    if function == "average":
        return sum(values) / len(values)
    if function == "min":
        return min(values)
    return max(values)


def _validate_recipe(
    recipe: dict[str, Any], source_columns: list[str]
) -> tuple[list[str], list[str], list[dict[str, str]], list[dict[str, str]], bool]:
    if not isinstance(recipe, dict):
        raise LoadRecipeError("Recipe must be a JSON object")
    unknown = set(recipe) - set(DEFAULT_LOAD_RECIPE)
    if unknown:
        raise LoadRecipeError(f"Unknown recipe field(s): {', '.join(sorted(unknown))}")

    selected = [_column(source_columns, item, "select_columns") for item in _list(recipe, "select_columns")]
    grouped = [_column(source_columns, item, "group_by") for item in _list(recipe, "group_by")]
    if len(selected) != len(set(selected)) or len(grouped) != len(set(grouped)):
        raise LoadRecipeError("Selected and grouped column lists cannot contain duplicates")

    aggregations = []
    aliases: set[str] = set()
    for index, item in enumerate(_list(recipe, "aggregations")):
        path = f"aggregations[{index}]"
        if not isinstance(item, dict):
            raise LoadRecipeError(f"{path} must be an object")
        column = _column(source_columns, item.get("column"), f"{path}.column")
        function = item.get("function")
        if function not in AGGREGATE_FUNCTIONS:
            raise LoadRecipeError(
                f"{path}.function must be one of: {', '.join(sorted(AGGREGATE_FUNCTIONS))}"
            )
        alias = item.get("alias", f"{function}_{column}")
        if not isinstance(alias, str) or not alias.strip():
            raise LoadRecipeError(f"{path}.alias must be a non-empty string")
        alias = alias.strip()
        if alias.casefold() in aliases or alias.casefold() in {name.casefold() for name in grouped}:
            raise LoadRecipeError(f"Aggregation alias '{alias}' must be unique")
        aliases.add(alias.casefold())
        aggregations.append({"column": column, "function": function, "alias": alias})

    if grouped and not aggregations:
        raise LoadRecipeError("group_by requires at least one aggregation")
    if not grouped and not aggregations and not selected:
        selected = source_columns.copy()

    output_columns = grouped + [rule["alias"] for rule in aggregations] if aggregations else selected
    sorting = []
    for index, item in enumerate(_list(recipe, "sort")):
        path = f"sort[{index}]"
        if not isinstance(item, dict):
            raise LoadRecipeError(f"{path} must be an object")
        column = _column(output_columns, item.get("column"), f"{path}.column")
        direction = item.get("direction", "asc")
        if direction not in SORT_DIRECTIONS:
            raise LoadRecipeError(f"{path}.direction must be 'asc' or 'desc'")
        sorting.append({"column": column, "direction": direction})

    create_kpi = recipe.get("create_kpi_summary", True)
    if not isinstance(create_kpi, bool):
        raise LoadRecipeError("create_kpi_summary must be true or false")
    return selected, grouped, aggregations, sorting, create_kpi


def _build_rows(
    source_rows: list[dict[str, Any]],
    selected: list[str],
    grouped: list[str],
    aggregations: list[dict[str, str]],
) -> tuple[list[str], list[dict[str, Any]]]:
    if not aggregations:
        return selected, [{column: row.get(column) for column in selected} for row in source_rows]

    output_columns = grouped + [rule["alias"] for rule in aggregations]
    groups: OrderedDict[tuple[Any, ...], list[dict[str, Any]]] = OrderedDict()
    if grouped:
        for row in source_rows:
            key = tuple(row.get(column) for column in grouped)
            groups.setdefault(key, []).append(row)
    else:
        groups[()] = source_rows

    output_rows = []
    for key, rows in groups.items():
        output = {column: value for column, value in zip(grouped, key)}
        for index, rule in enumerate(aggregations):
            output[rule["alias"]] = _aggregate(rows, rule, f"aggregations[{index}]")
        output_rows.append(output)
    return output_columns, output_rows


def _sort_rows(rows: list[dict[str, Any]], sorting: list[dict[str, str]]) -> None:
    for rule in reversed(sorting):
        column = rule["column"]
        populated = [row for row in rows if not _is_blank(row.get(column))]
        blanks = [row for row in rows if _is_blank(row.get(column))]
        populated.sort(key=lambda row: _sort_value(row.get(column)), reverse=rule["direction"] == "desc")
        rows[:] = populated + blanks


def _sort_value(value: Any) -> tuple[str, Any]:
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return "number", value
    return type(value).__name__, str(value)


def _is_blank(value: Any) -> bool:
    return value is None or (isinstance(value, str) and not value.strip())


def _style_data_sheet(sheet, columns: list[str], rows: list[dict[str, Any]]) -> None:
    header_fill = PatternFill("solid", fgColor="24342A")
    header_font = Font(color="FFFFFF", bold=True)
    for cell in sheet[1]:
        cell.fill = header_fill
        cell.font = header_font
        cell.alignment = Alignment(horizontal="center")
    sheet.freeze_panes = "A2"
    sheet.auto_filter.ref = sheet.dimensions
    for index, column in enumerate(columns, start=1):
        values = [str(column), *(str(row.get(column) or "") for row in rows[:200])]
        sheet.column_dimensions[get_column_letter(index)].width = min(max(map(len, values)) + 2, 40)
    if rows:
        table = Table(displayName="LoadData", ref=f"A1:{get_column_letter(len(columns))}{len(rows) + 1}")
        table.tableStyleInfo = TableStyleInfo(
            name="TableStyleMedium4", showFirstColumn=False, showLastColumn=False,
            showRowStripes=True, showColumnStripes=False,
        )
        sheet.add_table(table)


def _write_kpis(
    workbook: Workbook,
    source_rows: list[dict[str, Any]],
    output_rows: list[dict[str, Any]],
    grouped: list[str],
    aggregations: list[dict[str, str]],
) -> None:
    sheet = workbook.create_sheet("KPI Summary")
    sheet.append(["KPI", "Value"])
    sheet.append(["Source Rows", len(source_rows)])
    sheet.append(["Output Rows", len(output_rows)])
    sheet.append(["Grouped Columns", ", ".join(grouped) if grouped else "None"])
    sheet.append(["Aggregations", len(aggregations)])
    for index, rule in enumerate(aggregations):
        sheet.append([f"Overall {rule['alias']}", _aggregate(source_rows, rule, f"aggregations[{index}]")])
    sheet.freeze_panes = "A2"
    sheet.column_dimensions["A"].width = 28
    sheet.column_dimensions["B"].width = 24
    for cell in sheet[1]:
        cell.fill = PatternFill("solid", fgColor="B7E36D")
        cell.font = Font(color="17211B", bold=True)
    table = Table(displayName="KpiSummary", ref=f"A1:B{sheet.max_row}")
    table.tableStyleInfo = TableStyleInfo(name="TableStyleMedium7", showRowStripes=True)
    sheet.add_table(table)


def run_load(source: Path, project_dir: Path, recipe: dict[str, Any]) -> dict[str, Any]:
    source_columns, source_rows = _read_transform(source)
    if not source_columns:
        raise LoadRecipeError("Transform.xlsx has no columns")
    selected, grouped, aggregations, sorting, create_kpi = _validate_recipe(recipe, source_columns)
    output_columns, output_rows = _build_rows(source_rows, selected, grouped, aggregations)
    _sort_rows(output_rows, sorting)

    load_dir = project_dir / "load"
    load_dir.mkdir(parents=True, exist_ok=True)
    temporary_output = load_dir / "Load.tmp.xlsx"
    workbook = Workbook()
    data_sheet = workbook.active
    data_sheet.title = "Load"
    data_sheet.append(output_columns)
    for row in output_rows:
        data_sheet.append([row.get(column) for column in output_columns])
    _style_data_sheet(data_sheet, output_columns, output_rows)
    if create_kpi:
        _write_kpis(workbook, source_rows, output_rows, grouped, aggregations)
    workbook.save(temporary_output)

    performed = [
        {"column": rule["column"], "function": rule["function"], "alias": rule["alias"]}
        for rule in aggregations
    ]
    summary = {
        "source_rows": len(source_rows),
        "output_rows": len(output_rows),
        "grouped_columns": grouped,
        "aggregations_performed": performed,
        "output_columns": output_columns,
        "kpi_summary_created": create_kpi,
        "output_file": "load/Load.xlsx",
        "recipe_file": "load/load_recipe.json",
    }
    stored_recipe = {**DEFAULT_LOAD_RECIPE, **recipe}
    document = {
        "stage": "load",
        "source_file": "transform/Transform.xlsx",
        "output_file": "Load.xlsx",
        "rules": stored_recipe,
        "validation": summary,
    }
    replace_with_backup(temporary_output, load_dir / "Load.xlsx", project_dir, "outputs")
    write_json_with_backup(load_dir / "load_recipe.json", document, project_dir)
    return {"recipe": stored_recipe, "summary": summary}
