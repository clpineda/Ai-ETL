import json
import math
from collections import OrderedDict
from pathlib import Path
from typing import Any

from openpyxl import load_workbook

from app.load import DEFAULT_LOAD_RECIPE
from app.transform import DEFAULT_RECIPE
from app.safety import write_json_with_backup


class TrainingError(ValueError):
    pass


def read_sample(path: Path) -> dict[str, Any]:
    workbook = load_workbook(path, read_only=True, data_only=True)
    try:
        sheet = workbook.active
        values = list(sheet.iter_rows(values_only=True))
        if not values:
            raise TrainingError(f"{path.name} is empty")
        columns = [str(value).strip() if value is not None else f"Column {index}" for index, value in enumerate(values[0], 1)]
        rows = [list(row[: len(columns)]) for row in values[1:]]
        return {"sheet": sheet.title, "columns": columns, "rows": rows}
    finally:
        workbook.close()


def propose_recipes(raw_path: Path, extract_path: Path, transform_path: Path, load_path: Path) -> dict[str, Any]:
    raw = read_sample(raw_path)
    extract = read_sample(extract_path)
    transform = read_sample(transform_path)
    load = read_sample(load_path)
    extract_proposal = _propose_extract(raw, extract)
    transform_proposal = _propose_transform(extract, transform)
    load_proposal = _propose_load(transform, load)
    return {
        "extract": extract_proposal,
        "transform": transform_proposal,
        "load": load_proposal,
        "files": {
            "raw": raw_path.name,
            "extract": extract_path.name,
            "transform": transform_path.name,
            "load": load_path.name,
        },
    }


def save_proposals(project_dir: Path, proposals: dict[str, Any]) -> dict[str, str]:
    training_dir = project_dir / "training" / "recipes"
    training_dir.mkdir(parents=True, exist_ok=True)
    paths = {}
    for stage in ("extract", "transform", "load"):
        path = training_dir / f"{stage}_recipe.json"
        write_json_with_backup(path, proposals[stage], project_dir)
        paths[stage] = str(path.relative_to(project_dir)).replace("\\", "/")
    return paths


def _propose_extract(raw: dict[str, Any], extract: dict[str, Any]) -> dict[str, Any]:
    raw_empty = sum(_empty_row(row) for row in raw["rows"])
    usable_raw = [row for row in raw["rows"] if not _empty_row(row)]
    extract_rows = [row for row in extract["rows"] if not _empty_row(row)]
    same_values = _normalized_rows(usable_raw) == _normalized_rows(extract_rows)
    warnings = []
    if not same_values:
        warnings.append("Extract values differ beyond fully empty row removal; review the selected sheet and headers.")
    return {
        "selected_sheet": raw["sheet"],
        "remove_fully_empty_rows": raw_empty > 0,
        "trim_column_names": True,
        "standardize_duplicate_column_names": True,
        "detected": {
            "removed_empty_rows": max(len(raw["rows"]) - len(extract["rows"]), 0),
            "values_preserved": same_values,
        },
        "warnings": warnings,
    }


def _propose_transform(source: dict[str, Any], target: dict[str, Any]) -> dict[str, Any]:
    source_columns = source["columns"]
    target_columns = target["columns"]
    source_rows = _dict_rows(source)
    target_rows = _dict_rows(target)
    mappings, warnings = _column_mappings(source, target)
    renames = {source_name: target_name for source_name, target_name in mappings.items() if source_name != target_name}
    mapped_sources = set(mappings)
    removed = [column for column in source_columns if column not in mapped_sources]
    added = [column for column in target_columns if column not in mappings.values()]
    aligned_source = _align_source_rows(source_rows, target_rows, mappings)
    calculated = []
    source_calculations: dict[str, str] = {}
    for column in added:
        expression = _detect_calculation(aligned_source, target_rows, column)
        if expression:
            source_calculations[column] = expression
            calculated.append({"name": column, "expression": _rename_expression(expression, mappings)})
        else:
            warnings.append(f"Could not infer a simple arithmetic expression for added column '{column}'.")

    projected_source = []
    for row in source_rows:
        projected = {target_name: row.get(source_name) for source_name, target_name in mappings.items()}
        for rule in calculated:
            projected[rule["name"]] = _calculate(source_calculations[rule["name"]], row)
        projected_source.append(projected)
    target_projection = [{column: row.get(column) for column in target_columns} for row in target_rows]
    duplicate_columns = [column for column in target_columns if column in projected_source[0]] if projected_source else []
    removed_duplicates = _dedupe(projected_source, duplicate_columns) == target_projection and len(projected_source) > len(target_projection)

    recipe = {**DEFAULT_RECIPE}
    recipe.update({
        "rename_columns": renames,
        "remove_columns": [renames.get(column, column) for column in removed],
        "remove_duplicates": {"enabled": removed_duplicates, "columns": duplicate_columns if removed_duplicates else []},
        "calculated_columns": calculated,
    })
    return {
        "rules": recipe,
        "detected": {
            "renamed_columns": renames,
            "removed_columns": removed,
            "added_calculated_columns": calculated,
            "removed_duplicates": max(len(source_rows) - len(target_rows), 0) if removed_duplicates else 0,
        },
        "warnings": warnings,
    }


def _propose_load(source: dict[str, Any], target: dict[str, Any]) -> dict[str, Any]:
    source_rows = _dict_rows(source)
    target_rows = _dict_rows(target)
    source_columns = source["columns"]
    target_columns = target["columns"]
    warnings = []

    selected = [column for column in target_columns if column in source_columns]
    if _project(source_rows, selected) == target_rows:
        recipe = {**DEFAULT_LOAD_RECIPE, "select_columns": selected}
        return {"rules": recipe, "detected": {"grouped_columns": [], "aggregations": [], "removed_columns": [c for c in source_columns if c not in selected]}, "warnings": []}

    best = _detect_grouping(source_rows, source_columns, target_rows, target_columns)
    if best:
        grouped, aggregations = best
        recipe = {
            **DEFAULT_LOAD_RECIPE,
            "select_columns": source_columns,
            "group_by": grouped,
            "aggregations": aggregations,
            "create_kpi_summary": True,
        }
        return {"rules": recipe, "detected": {"grouped_columns": grouped, "aggregations": aggregations, "removed_columns": []}, "warnings": []}

    warnings.append("Could not deterministically reproduce Load.xlsx as a selection or grouped aggregate table.")
    return {"rules": {**DEFAULT_LOAD_RECIPE, "select_columns": selected or source_columns}, "detected": {"grouped_columns": [], "aggregations": [], "removed_columns": [c for c in source_columns if c not in selected]}, "warnings": warnings}


def _column_mappings(source: dict[str, Any], target: dict[str, Any]) -> tuple[OrderedDict[str, str], list[str]]:
    mappings: OrderedDict[str, str] = OrderedDict()
    warnings = []
    source_signatures = {column: _column_values(source, column) for column in source["columns"]}
    target_signatures = {column: _column_values(target, column) for column in target["columns"]}
    used = set()
    for target_column in target["columns"]:
        if target_column in source_signatures and source_signatures[target_column] == target_signatures[target_column]:
            mappings[target_column] = target_column
            used.add(target_column)
            continue
        matches = [column for column, values in source_signatures.items() if column not in used and values == target_signatures[target_column]]
        if len(matches) == 1:
            mappings[matches[0]] = target_column
            used.add(matches[0])
        elif len(matches) > 1:
            warnings.append(f"Column '{target_column}' matches multiple source columns and was not auto-renamed.")
    return mappings, warnings


def _detect_calculation(source_rows: list[dict[str, Any]], target_rows: list[dict[str, Any]], target_column: str) -> str | None:
    if len(source_rows) != len(target_rows) or not source_rows:
        return None
    numeric = [column for column in source_rows[0] if all(_number(row.get(column)) for row in source_rows)]
    for left in numeric:
        for right in numeric:
            for symbol in ("+", "-", "*", "/"):
                expression = f"{{{left}}} {symbol} {{{right}}}"
                if all(_equal(_calculate(expression, source_row), target_row.get(target_column)) for source_row, target_row in zip(source_rows, target_rows)):
                    return expression
    for column in numeric:
        values = [row.get(column) for row in source_rows]
        targets = [row.get(target_column) for row in target_rows]
        if all(_number(value) and _number(target) for value, target in zip(values, targets)):
            ratios = [target / value for value, target in zip(values, targets) if value != 0]
            if ratios and all(_equal(ratio, ratios[0]) for ratio in ratios) and all(_equal(value * ratios[0], target) for value, target in zip(values, targets)):
                return f"{{{column}}} * {ratios[0]:g}"
    return None


def _rename_expression(expression: str, mappings: OrderedDict[str, str]) -> str:
    for source, target in mappings.items():
        expression = expression.replace(f"{{{source}}}", f"{{{target}}}")
    return expression


def _detect_grouping(source_rows: list[dict[str, Any]], source_columns: list[str], target_rows: list[dict[str, Any]], target_columns: list[str]) -> tuple[list[str], list[dict[str, str]]] | None:
    candidates = [column for column in target_columns if column in source_columns]
    numeric = [column for column in source_columns if source_rows and all(_number(row.get(column)) or _blank(row.get(column)) for row in source_rows)]
    for size in range(1, min(len(candidates), 3) + 1):
        for grouped in _combinations(candidates, size):
            groups = _groups(source_rows, grouped)
            if len(groups) != len(target_rows):
                continue
            aggregations = []
            valid = True
            for output_column in target_columns:
                if output_column in grouped:
                    continue
                found = None
                for source_column in numeric:
                    for function in ("sum", "count", "average", "min", "max"):
                        produced = [_aggregate(rows, source_column, function) for rows in groups.values()]
                        expected = [row.get(output_column) for row in target_rows]
                        if all(_equal(a, b) for a, b in zip(produced, expected)):
                            found = {"column": source_column, "function": function, "alias": output_column}
                            break
                    if found:
                        break
                if not found:
                    valid = False
                    break
                aggregations.append(found)
            if valid and _group_keys_match(groups, target_rows, grouped):
                return grouped, aggregations
    return None


def _groups(rows: list[dict[str, Any]], columns: list[str]) -> OrderedDict[tuple[Any, ...], list[dict[str, Any]]]:
    groups: OrderedDict[tuple[Any, ...], list[dict[str, Any]]] = OrderedDict()
    for row in rows:
        groups.setdefault(tuple(row.get(column) for column in columns), []).append(row)
    return groups


def _aggregate(rows: list[dict[str, Any]], column: str, function: str) -> Any:
    values = [row.get(column) for row in rows if _number(row.get(column))]
    if function == "count": return len(values)
    if not values: return None
    if function == "sum": return sum(values)
    if function == "average": return sum(values) / len(values)
    if function == "min": return min(values)
    return max(values)


def _group_keys_match(groups: OrderedDict, target_rows: list[dict[str, Any]], grouped: list[str]) -> bool:
    return list(groups) == [tuple(row.get(column) for column in grouped) for row in target_rows]


def _dict_rows(table: dict[str, Any]) -> list[dict[str, Any]]:
    return [dict(zip(table["columns"], row)) for row in table["rows"]]


def _column_values(table: dict[str, Any], column: str) -> tuple[Any, ...]:
    index = table["columns"].index(column)
    values = []
    for row in table["rows"]:
        value = row[index] if index < len(row) else None
        if value not in values:
            values.append(value)
    return tuple(values)


def _align_source_rows(
    source_rows: list[dict[str, Any]],
    target_rows: list[dict[str, Any]],
    mappings: OrderedDict[str, str],
) -> list[dict[str, Any]]:
    aligned = []
    for target in target_rows:
        match = next(
            (
                source
                for source in source_rows
                if all(_equal(source.get(source_column), target.get(target_column)) for source_column, target_column in mappings.items())
            ),
            None,
        )
        if match is None:
            return []
        aligned.append(match)
    return aligned


def _normalized_rows(rows: list[list[Any]]) -> list[tuple[Any, ...]]:
    return [tuple(row) for row in rows]


def _empty_row(row: list[Any]) -> bool:
    return all(_blank(value) for value in row)


def _blank(value: Any) -> bool:
    return value is None or (isinstance(value, str) and not value.strip())


def _number(value: Any) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value)


def _equal(left: Any, right: Any) -> bool:
    if _number(left) and _number(right):
        return math.isclose(left, right, rel_tol=1e-9, abs_tol=1e-9)
    return left == right


def _calculate(expression: str, row: dict[str, Any]) -> Any:
    import re
    match = re.fullmatch(r"\{(.+?)\} ([+\-*/]) (?:\{(.+?)\}|(-?\d+(?:\.\d+)?))", expression)
    if not match: return None
    left = row.get(match.group(1))
    right = row.get(match.group(3)) if match.group(3) else float(match.group(4))
    if not _number(left) or not _number(right): return None
    return {"+": lambda: left + right, "-": lambda: left - right, "*": lambda: left * right, "/": lambda: left / right if right else None}[match.group(2)]()


def _dedupe(rows: list[dict[str, Any]], columns: list[str]) -> list[dict[str, Any]]:
    seen = set(); result = []
    for row in rows:
        key = tuple(row.get(column) for column in columns)
        if key not in seen:
            seen.add(key); result.append(row)
    return result


def _project(rows: list[dict[str, Any]], columns: list[str]) -> list[dict[str, Any]]:
    return [{column: row.get(column) for column in columns} for row in rows]


def _combinations(items: list[str], size: int) -> list[list[str]]:
    if size == 0: return [[]]
    return [[items[index], *tail] for index in range(len(items)) for tail in _combinations(items[index + 1:], size - 1)]
