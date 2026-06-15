import ast
import json
import operator
import re
from datetime import date, datetime
from pathlib import Path
from typing import Any

from openpyxl import Workbook, load_workbook

from app.safety import replace_with_backup, write_json_with_backup


class RecipeError(ValueError):
    pass


DEFAULT_RECIPE = {
    "rename_columns": {},
    "remove_columns": [],
    "remove_duplicates": {"enabled": False, "columns": []},
    "convert_dates": [],
    "convert_numbers": [],
    "fill_blanks": [],
    "filters": [],
    "calculated_columns": [],
}
FILTER_OPERATORS = {
    "eq", "neq", "gt", "gte", "lt", "lte", "contains", "not_contains",
    "is_blank", "not_blank", "in",
}
EXPRESSION_COLUMNS = re.compile(r"\{([^{}]+)\}")
BIN_OPS = {
    ast.Add: operator.add,
    ast.Sub: operator.sub,
    ast.Mult: operator.mul,
    ast.Div: operator.truediv,
    ast.FloorDiv: operator.floordiv,
    ast.Mod: operator.mod,
    ast.Pow: operator.pow,
}
UNARY_OPS = {ast.UAdd: operator.pos, ast.USub: operator.neg}


def _is_blank(value: Any) -> bool:
    return value is None or (isinstance(value, str) and not value.strip())


def _require_list(recipe: dict[str, Any], key: str) -> list[Any]:
    value = recipe.get(key, DEFAULT_RECIPE[key])
    if not isinstance(value, list):
        raise RecipeError(f"'{key}' must be a JSON array")
    return value


def _require_column(columns: list[str], column: Any, path: str) -> str:
    if not isinstance(column, str) or not column:
        raise RecipeError(f"{path} must be a non-empty column name")
    if column not in columns:
        raise RecipeError(f"{path} references unknown column '{column}'")
    return column


def _read_extract(source: Path) -> tuple[list[str], list[dict[str, Any]]]:
    workbook = load_workbook(source, read_only=True, data_only=False)
    try:
        sheet = workbook["Extract"] if "Extract" in workbook.sheetnames else workbook.active
        values = sheet.iter_rows(values_only=True)
        columns = [str(value) for value in next(values, ())]
        return columns, [dict(zip(columns, row)) for row in values]
    finally:
        workbook.close()


def _metrics(columns: list[str], rows: list[dict[str, Any]]) -> dict[str, Any]:
    return {
        "row_count": len(rows),
        "column_count": len(columns),
        "blank_values": sum(_is_blank(row.get(column)) for row in rows for column in columns),
        "columns": columns.copy(),
    }


def _validate_and_rename(
    recipe: dict[str, Any], columns: list[str], rows: list[dict[str, Any]]
) -> list[str]:
    renames = recipe.get("rename_columns", {})
    if not isinstance(renames, dict):
        raise RecipeError("'rename_columns' must be a JSON object")
    for source, target in renames.items():
        _require_column(columns, source, "rename_columns")
        if not isinstance(target, str) or not target.strip():
            raise RecipeError(f"Rename target for '{source}' must be a non-empty string")
    renamed = [renames.get(column, column).strip() for column in columns]
    folded = [column.casefold() for column in renamed]
    if len(folded) != len(set(folded)):
        raise RecipeError("Renamed columns must be unique (case-insensitive)")
    for row in rows:
        original = row.copy()
        row.clear()
        row.update({renames.get(column, column).strip(): original.get(column) for column in columns})
    return renamed


def _parse_date(value: Any, formats: list[str], path: str) -> datetime | date | None:
    if _is_blank(value):
        return None
    if isinstance(value, (datetime, date)):
        return value
    text = str(value).strip()
    for date_format in formats:
        try:
            return datetime.strptime(text, date_format)
        except ValueError:
            pass
    try:
        return datetime.fromisoformat(text)
    except ValueError as exc:
        raise RecipeError(f"{path} could not convert value '{value}' to a date") from exc


def _parse_number(value: Any, thousands: str, decimal: str, path: str) -> int | float | None:
    if _is_blank(value):
        return None
    if isinstance(value, bool):
        raise RecipeError(f"{path} cannot convert boolean '{value}' to a number")
    if isinstance(value, (int, float)):
        return value
    text = str(value).strip()
    if thousands:
        text = text.replace(thousands, "")
    if decimal != ".":
        text = text.replace(decimal, ".")
    try:
        number = float(text)
    except ValueError as exc:
        raise RecipeError(f"{path} could not convert value '{value}' to a number") from exc
    return int(number) if number.is_integer() else number


def _matches(value: Any, rule: dict[str, Any], path: str) -> bool:
    operation = rule["operator"]
    expected = rule.get("value")
    if operation == "is_blank":
        return _is_blank(value)
    if operation == "not_blank":
        return not _is_blank(value)
    if operation == "contains":
        return str(expected) in str(value or "")
    if operation == "not_contains":
        return str(expected) not in str(value or "")
    if operation == "in":
        if not isinstance(expected, list):
            raise RecipeError(f"{path}.value must be an array for operator 'in'")
        return value in expected
    try:
        return {
            "eq": operator.eq, "neq": operator.ne, "gt": operator.gt,
            "gte": operator.ge, "lt": operator.lt, "lte": operator.le,
        }[operation](value, expected)
    except TypeError as exc:
        raise RecipeError(f"{path} cannot compare '{value}' with '{expected}'") from exc


def _evaluate(node: ast.AST, names: dict[str, Any]) -> Any:
    if isinstance(node, ast.Constant) and isinstance(node.value, (int, float, str)):
        return node.value
    if isinstance(node, ast.Name) and node.id in names:
        return names[node.id]
    if isinstance(node, ast.BinOp) and type(node.op) in BIN_OPS:
        return BIN_OPS[type(node.op)](_evaluate(node.left, names), _evaluate(node.right, names))
    if isinstance(node, ast.UnaryOp) and type(node.op) in UNARY_OPS:
        return UNARY_OPS[type(node.op)](_evaluate(node.operand, names))
    raise RecipeError("Calculated expressions may only use column references, values, and arithmetic")


def _expression(expression: str, columns: list[str], row: dict[str, Any], path: str) -> Any:
    names: dict[str, Any] = {}

    def replace(match: re.Match[str]) -> str:
        column = match.group(1)
        _require_column(columns, column, path)
        variable = f"value_{len(names)}"
        names[variable] = row.get(column)
        return variable

    parsed_expression = EXPRESSION_COLUMNS.sub(replace, expression)
    try:
        tree = ast.parse(parsed_expression, mode="eval")
        return _evaluate(tree.body, names)
    except SyntaxError as exc:
        raise RecipeError(f"{path} contains invalid expression syntax") from exc
    except (TypeError, ValueError, ZeroDivisionError, OverflowError) as exc:
        raise RecipeError(f"{path} failed for expression '{expression}': {exc}") from exc


def run_transform(source: Path, project_dir: Path, recipe: dict[str, Any]) -> dict[str, Any]:
    if not isinstance(recipe, dict):
        raise RecipeError("Recipe must be a JSON object")
    unknown = set(recipe) - set(DEFAULT_RECIPE)
    if unknown:
        raise RecipeError(f"Unknown recipe field(s): {', '.join(sorted(unknown))}")

    columns, rows = _read_extract(source)
    if not columns:
        raise RecipeError("Extract.xlsx has no columns")
    before = _metrics(columns, rows)
    columns = _validate_and_rename(recipe, columns, rows)

    remove_columns = _require_list(recipe, "remove_columns")
    for column in remove_columns:
        _require_column(columns, column, "remove_columns")
    if len(remove_columns) != len(set(remove_columns)):
        raise RecipeError("remove_columns cannot contain duplicates")
    if remove_columns:
        columns = [column for column in columns if column not in remove_columns]
        if not columns:
            raise RecipeError("remove_columns cannot remove every column")
        for row in rows:
            for column in remove_columns:
                row.pop(column, None)

    for index, rule in enumerate(_require_list(recipe, "fill_blanks")):
        path = f"fill_blanks[{index}]"
        if not isinstance(rule, dict):
            raise RecipeError(f"{path} must be an object")
        column = _require_column(columns, rule.get("column"), f"{path}.column")
        if "value" not in rule:
            raise RecipeError(f"{path}.value is required")
        if not isinstance(rule["value"], (str, int, float, bool)) and rule["value"] is not None:
            raise RecipeError(f"{path}.value must be a string, number, boolean, or null")
        for row in rows:
            if _is_blank(row.get(column)):
                row[column] = rule["value"]

    for index, rule in enumerate(_require_list(recipe, "convert_dates")):
        path = f"convert_dates[{index}]"
        if not isinstance(rule, dict):
            raise RecipeError(f"{path} must be an object")
        column = _require_column(columns, rule.get("column"), f"{path}.column")
        formats = rule.get("formats", [])
        if not isinstance(formats, list) or not all(isinstance(item, str) for item in formats):
            raise RecipeError(f"{path}.formats must be an array of date format strings")
        for row_number, row in enumerate(rows, start=2):
            row[column] = _parse_date(row.get(column), formats, f"{path} at row {row_number}")

    for index, rule in enumerate(_require_list(recipe, "convert_numbers")):
        path = f"convert_numbers[{index}]"
        if not isinstance(rule, dict):
            raise RecipeError(f"{path} must be an object")
        column = _require_column(columns, rule.get("column"), f"{path}.column")
        thousands = rule.get("thousands_separator", ",")
        decimal = rule.get("decimal_separator", ".")
        if not isinstance(thousands, str) or not isinstance(decimal, str) or len(decimal) != 1:
            raise RecipeError(f"{path} separators must be strings and decimal_separator one character")
        for row_number, row in enumerate(rows, start=2):
            row[column] = _parse_number(
                row.get(column), thousands, decimal, f"{path} at row {row_number}"
            )

    filtered_rows = 0
    for index, rule in enumerate(_require_list(recipe, "filters")):
        path = f"filters[{index}]"
        if not isinstance(rule, dict):
            raise RecipeError(f"{path} must be an object")
        column = _require_column(columns, rule.get("column"), f"{path}.column")
        operation = rule.get("operator")
        if operation not in FILTER_OPERATORS:
            raise RecipeError(f"{path}.operator must be one of: {', '.join(sorted(FILTER_OPERATORS))}")
        kept = [row for row in rows if _matches(row.get(column), rule, path)]
        filtered_rows += len(rows) - len(kept)
        rows = kept

    for index, rule in enumerate(_require_list(recipe, "calculated_columns")):
        path = f"calculated_columns[{index}]"
        if not isinstance(rule, dict):
            raise RecipeError(f"{path} must be an object")
        name = rule.get("name")
        expression = rule.get("expression")
        if not isinstance(name, str) or not name.strip():
            raise RecipeError(f"{path}.name must be a non-empty string")
        name = name.strip()
        if name.casefold() in {column.casefold() for column in columns}:
            raise RecipeError(f"{path}.name '{name}' already exists")
        if not isinstance(expression, str) or not expression.strip():
            raise RecipeError(f"{path}.expression must be a non-empty string")
        for row_number, row in enumerate(rows, start=2):
            row[name] = _expression(expression, columns, row, f"{path} at row {row_number}")
        columns.append(name)

    duplicate_rule = recipe.get("remove_duplicates", DEFAULT_RECIPE["remove_duplicates"])
    if not isinstance(duplicate_rule, dict):
        raise RecipeError("'remove_duplicates' must be an object")
    duplicate_columns = duplicate_rule.get("columns", [])
    enabled = duplicate_rule.get("enabled", False)
    if not isinstance(enabled, bool):
        raise RecipeError("remove_duplicates.enabled must be true or false")
    if not isinstance(duplicate_columns, list):
        raise RecipeError("remove_duplicates.columns must be an array")
    for column in duplicate_columns:
        _require_column(columns, column, "remove_duplicates.columns")
    duplicates_removed = 0
    if enabled:
        keys = duplicate_columns or columns
        seen: set[tuple[Any, ...]] = set()
        unique_rows = []
        for row in rows:
            key = tuple(_hashable(row.get(column)) for column in keys)
            if key in seen:
                duplicates_removed += 1
            else:
                seen.add(key)
                unique_rows.append(row)
        rows = unique_rows

    after = _metrics(columns, rows)
    transform_dir = project_dir / "transform"
    transform_dir.mkdir(parents=True, exist_ok=True)
    output_path = transform_dir / "Transform.xlsx"
    temporary_path = transform_dir / "Transform.tmp.xlsx"
    workbook = Workbook(write_only=True)
    sheet = workbook.create_sheet("Transform")
    sheet.append(columns)
    for row in rows:
        sheet.append([row.get(column) for column in columns])
    workbook.save(temporary_path)

    summary = {
        "before": before,
        "after": after,
        "filtered_rows": filtered_rows,
        "duplicates_removed": duplicates_removed,
        "output_file": "transform/Transform.xlsx",
        "recipe_file": "transform/transform_recipe.json",
    }
    stored_recipe = {**DEFAULT_RECIPE, **recipe}
    recipe_document = {
        "stage": "transform",
        "source_file": "extract/Extract.xlsx",
        "output_file": "Transform.xlsx",
        "rules": stored_recipe,
        "validation": summary,
    }
    replace_with_backup(temporary_path, output_path, project_dir, "outputs")
    write_json_with_backup(transform_dir / "transform_recipe.json", recipe_document, project_dir)
    return {"recipe": stored_recipe, "summary": summary}


def _hashable(value: Any) -> Any:
    if isinstance(value, list):
        return tuple(_hashable(item) for item in value)
    if isinstance(value, dict):
        return tuple(sorted((key, _hashable(item)) for key, item in value.items()))
    return value
