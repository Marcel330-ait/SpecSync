"""Bounded, source-preserving discovery for supplier XLSX layouts."""

import json
import posixpath
import re
import unicodedata
from collections import defaultdict
from collections.abc import Iterator
from contextlib import closing
from dataclasses import dataclass
from datetime import date, time
from decimal import Decimal
from heapq import heappop, heappush
from itertools import chain, islice, pairwise
from pathlib import Path
from typing import Any
from uuid import NAMESPACE_URL, UUID, uuid5
from xml.etree.ElementTree import Element, ParseError
from zipfile import BadZipFile, ZipFile

from defusedxml.common import DefusedXmlException
from defusedxml.ElementTree import fromstring, iterparse
from openpyxl.utils.cell import coordinate_to_tuple, get_column_letter, range_boundaries
from openpyxl.utils.exceptions import InvalidFileException

from .xlsx_structure import XlsxStructureError, open_structural_archive, read_structural_workbook

MAX_EXPANDED_BYTES = 64 * 1024 * 1024
MAX_MEMBER_BYTES = 16 * 1024 * 1024
MAX_ARCHIVE_MEMBERS = 2000
MAX_WORKSHEETS = 16
HEADER_SEARCH_ROWS = 30
MAX_WORKBOOK_UNITS = 100_000
MAX_SHEET_ROWS = MAX_WORKBOOK_UNITS + HEADER_SEARCH_ROWS
MAX_SHEET_COLUMNS = 64
MAX_WORKBOOK_CELLS = 2_000_000
MAX_MERGED_CELLS = 25_000
MAX_OBSERVATIONS = 12
MAX_OBSERVATION_TEXT = 10_000
LIMIT_CODE = "supplier_workbook_limits"
_INVALID_CODE = "invalid_supplier_workbook"
_XML = "{http://schemas.openxmlformats.org/spreadsheetml/2006/main}"
_XLSX_MAX_ROW = 1_048_576
_XLSX_MAX_COLUMN = 16_384
_ROW_XML = f"{_XML}row"
_CELL_XML = f"{_XML}c"

_ALIASES = {
    "name": (
        "name",
        "product",
        "product name",
        "item name",
        "style name",
        "商品",
        "商品名称",
        "产品名称",
        "品名",
        "货品名称",
    ),
    "description": (
        "description",
        "product description",
        "item description",
        "描述",
        "商品描述",
        "产品描述",
        "款式描述",
    ),
    "supplier_code": (
        "supplier code",
        "supplier item no",
        "supplier item number",
        "style code",
        "style no",
        "style number",
        "article number",
        "article no",
        "货号",
        "供应商货号",
        "款号",
        "款式编号",
        "产品编号",
    ),
    "color_label": ("color", "colour", "color label", "colour label", "product color", "颜色", "色号", "色名"),
    "material_details": (
        "material",
        "material composition",
        "fabric",
        "fabric composition",
        "composition",
        "fiber content",
        "fibre content",
        "面料",
        "面料成分",
        "成分",
        "纤维成分",
        "材质",
    ),
}
_FIELD_LIMITS = {"name": 300, "description": 10_000, "supplier_code": 500, "color_label": 300, "material_details": 2000}
_IDENTITY_FIELDS = {"name", "supplier_code"}
_UNKNOWN_MATERIAL = {"unknown", "n/a", "tbd", "-", "—", "未知", "不详", "待确认"}
_SUMMARY_LABELS = {"total", "subtotal", "grand total", "小计", "合计", "总计"}
_CARD_LABEL = re.compile(r"(material|size|sku)\s*[:：]\s*(.*)", re.IGNORECASE)
_CARD_LETTER_SIZE = re.compile(r"(?:[2-6]X[SL]|X{0,5}[SL]|M)", re.IGNORECASE)
_CARD_SINGLE_SIZE = re.compile(r"(?:one\s+size|os|o/s|(?:(?:us|uk|eu)\s*)?[0-9]{1,3}(?:\.5)?)", re.IGNORECASE)
_CARD_FIBRE = (
    r"(?:(?:organic|recycled)\s+)?"
    r"(?:acrylic|bamboo|cashmere|cotton|elastane|hemp|linen|lyocell|modal|mohair|nylon|"
    r"polyamide|polyester|polypropylene|rayon|silk|spandex|viscose|wool)(?![\w-])"
)
_CARD_PERCENTAGE = r"([0-9]{1,3}(?:\.[0-9]{1,3})?)\s*%"
_CARD_COMPOSITION_COMPONENT = re.compile(rf"{_CARD_PERCENTAGE}\s*{_CARD_FIBRE}", re.IGNORECASE)
_CARD_REVERSED_COMPONENT = re.compile(rf"{_CARD_FIBRE}\s+{_CARD_PERCENTAGE}", re.IGNORECASE)
_CARD_COMPOSITION_SEPARATOR = re.compile(r"\s+|\s*[,;/+&]\s*")
_CARD_FABRIC_WEIGHT = re.compile(r"\s*\(\s*[0-9]+(?:\.[0-9]+)?\s*GSM\s*\)\s*$", re.IGNORECASE)
_CARD_MATERIAL_SECTION = re.compile(r"(?:body|contrast|fabric|fill|lining|mesh|rib|shell|trim)\s*[:：]", re.IGNORECASE)


def _label(text: str) -> str:
    normalized = unicodedata.normalize("NFKC", text).casefold().replace("_", " ").strip().rstrip(".:").strip()
    words = normalized.split()
    return ("" if any("\u3400" <= char <= "\u9fff" for char in normalized) else " ").join(words)


_FIELDS_BY_LABEL = {_label(alias): field for field, aliases in _ALIASES.items() for alias in aliases}


class InvalidSupplierWorkbook(ValueError):
    """Workbook-level malformed input or a bounded supplier-layout limit."""

    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code


@dataclass(frozen=True)
class _Merge:
    reference: str
    left: int
    top: int
    right: int
    bottom: int


@dataclass(frozen=True)
class _Geometry:
    last_row: int
    last_column: int
    cell_count: int
    merges: dict[tuple[int, int], _Merge]


@dataclass(frozen=True)
class _Cell:
    value: Any
    kind: str
    number_format: str


@dataclass(frozen=True)
class _Heading:
    field: str
    label: str
    cells: tuple[str, ...]


@dataclass(frozen=True)
class _ProductCard:
    lines: list[str]
    labels: dict[str, list[tuple[int, str]]]

    def literal(self, label: str, limit: int) -> tuple[int, str] | None:
        entries = self.labels.get(label, [])
        if len(entries) == 1 and 0 < len(entries[0][1]) <= limit:
            return entries[0]
        return None


@dataclass(frozen=True)
class _Header:
    end_row: int
    columns: dict[int, _Heading]

    @property
    def fields(self) -> set[str]:
        return {column.field for column in self.columns.values()}


_SheetRows = dict[int, dict[int, _Cell]]
_RowEntries = Iterator[tuple[int, dict[int, _Cell]]]


def _check_position(row: int, column: int) -> None:
    if not 1 <= row <= MAX_SHEET_ROWS or not 1 <= column <= MAX_SHEET_COLUMNS:
        raise InvalidSupplierWorkbook(LIMIT_CODE, "A supplier worksheet exceeds its data or merge row or column limit")


def worksheet_parts(archive: ZipFile, names: set[str]) -> set[str]:
    parts = set()
    for filename in names:
        if not filename.endswith(".rels"):
            continue
        for relation in fromstring(archive.read(filename)):
            if not relation.get("Type", "").endswith("/worksheet"):
                continue
            target = relation.get("Target", "")
            if relation.get("TargetMode") == "External" or not target or "\\" in target:
                raise InvalidSupplierWorkbook(
                    _INVALID_CODE, "Worksheet relationships must refer to local workbook parts"
                )
            parent = posixpath.dirname(posixpath.dirname(filename))
            path = target[1:] if target.startswith("/") else posixpath.normpath(posixpath.join(parent, target))
            if path not in names or path.startswith("../"):
                raise InvalidSupplierWorkbook(_INVALID_CODE, "A referenced worksheet part is missing or invalid")
            parts.add(path)
    return parts


def _stored_cell(cell: Element) -> bool:
    if cell.find(f"{_XML}f") is not None or cell.findtext(f"{_XML}v"):
        # A formula may have no cached value, and zero is a valid value or shared string index.
        return True
    inline = cell.find(f"{_XML}is")
    if inline is None:
        return False
    return any(text.text for text in (*inline.findall(f"{_XML}t"), *inline.findall(f"{_XML}r/{_XML}t")))


def _sheet_geometry(
    archive: ZipFile, part: str, cells_left: int | None, merged_left: int, *, allow_merges: bool = True
) -> _Geometry:
    last_row = last_column = row = column = cell_count = 0
    merges: dict[tuple[int, int], _Merge] = {}
    parents: list[Element] = []
    cell: Element | None = None
    with archive.open(part) as file:
        for event, element in iterparse(file, events=("start", "end")):
            if event == "start":
                if element.tag == _ROW_XML:
                    next_row = int(element.get("r", str(row + 1)))
                    if not row < next_row <= _XLSX_MAX_ROW:
                        raise InvalidSupplierWorkbook(
                            _INVALID_CODE, "Worksheet row coordinates are invalid or out of order"
                        )
                    row, column = next_row, 0
                elif element.tag == _CELL_XML:
                    if cell is not None or not parents or parents[-1].tag != _ROW_XML:
                        raise InvalidSupplierWorkbook(_INVALID_CODE, "A worksheet cell is outside its row")
                    cell = element
                elif not allow_merges and element.tag in {f"{_XML}mergeCells", f"{_XML}mergeCell"}:
                    raise InvalidSupplierWorkbook(
                        LIMIT_CODE, "This workbook exceeds the size limits for complex workbooks with merged cells"
                    )
                parents.append(element)
                continue
            parents.pop()
            if element is cell:
                reference = element.get("r")
                cell_row, next_column = coordinate_to_tuple(reference) if reference else (row, column + 1)
                if cell_row != row or not column < next_column <= _XLSX_MAX_COLUMN:
                    raise InvalidSupplierWorkbook(_INVALID_CODE, "A cell reference disagrees with its worksheet row")
                column = next_column
                if _stored_cell(element):
                    _check_position(row, column)
                    last_row = max(last_row, row)
                    last_column = max(last_column, column)
                    cell_count += 1
                    if cells_left is not None and cell_count > cells_left:
                        raise InvalidSupplierWorkbook(LIMIT_CODE, "The supplier workbook exceeds its stored-cell limit")
                cell = None
            elif element.tag == f"{_XML}mergeCell":
                reference = element.attrib["ref"]
                left, top, right, bottom = range_boundaries(reference)
                _check_position(top, left)
                _check_position(bottom, right)
                if right < left or bottom < top:
                    raise InvalidSupplierWorkbook(_INVALID_CODE, "A worksheet merge range is invalid")
                area = (right - left + 1) * (bottom - top + 1)
                if len(merges) + area > merged_left:
                    raise InvalidSupplierWorkbook(LIMIT_CODE, "The supplier workbook exceeds its merged-cell limit")
                merged = _Merge(reference, left, top, right, bottom)
                for merge_row in range(top, bottom + 1):
                    for merge_column in range(left, right + 1):
                        key = (merge_row, merge_column)
                        if key in merges:
                            raise InvalidSupplierWorkbook(_INVALID_CODE, "Worksheet merge ranges overlap")
                        merges[key] = merged
                last_row = max(last_row, bottom)
                last_column = max(last_column, right)
            if cell is None:
                if parents:
                    parents[-1].remove(element)
                element.clear()
    return _Geometry(last_row, last_column, cell_count, merges)


def inspect_workbook_archive(
    archive: ZipFile,
    *,
    max_members: int = MAX_ARCHIVE_MEMBERS,
    max_expanded_bytes: int = MAX_EXPANDED_BYTES,
    max_member_bytes: int = MAX_MEMBER_BYTES,
) -> dict[str, _Geometry]:
    """Check ZIP structure and bound data and merge geometry without evaluating formulas."""
    entries = archive.infolist()
    if (
        len(entries) > max_members
        or sum(entry.file_size for entry in entries) > max_expanded_bytes
        or any(entry.file_size > max_member_bytes for entry in entries)
    ):
        raise InvalidSupplierWorkbook(LIMIT_CODE, "The supplier workbook archive exceeds its expansion budget")
    names = {entry.filename for entry in entries}
    if len(names) != len(entries) or any(entry.flag_bits & 1 for entry in entries):
        raise InvalidSupplierWorkbook(_INVALID_CODE, "Provide an unencrypted workbook with unique internal parts")
    return _workbook_geometry(archive, names)


def _workbook_geometry(archive: ZipFile, names: set[str]) -> dict[str, _Geometry]:
    parts = worksheet_parts(archive, names)
    if len(parts) > MAX_WORKSHEETS:
        raise InvalidSupplierWorkbook(LIMIT_CODE, "The supplier workbook contains too many worksheets")
    geometry = {}
    cells_left = MAX_WORKBOOK_CELLS
    merged_left = MAX_MERGED_CELLS
    for part in sorted(parts):
        sheet = _sheet_geometry(archive, part, cells_left, merged_left)
        geometry[part] = sheet
        cells_left -= sheet.cell_count
        merged_left -= len(sheet.merges)
    return geometry


def canonical_worksheet_dimensions(archive: ZipFile) -> dict[str, tuple[int, int]]:
    """Validate actual coordinates for the unmerged canonical fallback."""
    names = set(archive.namelist())
    parts = worksheet_parts(archive, names)
    if len(names) != len(archive.infolist()) or not parts:
        raise InvalidSupplierWorkbook(_INVALID_CODE, "The workbook has invalid internal worksheet parts")
    dimensions = {}
    for part in sorted(parts):
        sheet = _sheet_geometry(archive, part, cells_left=None, merged_left=0, allow_merges=False)
        dimensions[part] = (sheet.last_row, sheet.last_column)
    return dimensions


def _present(value: Any) -> bool:
    return value is not None and (not isinstance(value, str) or bool(value.strip()))


def _read_sheet_rows(sheet: Any, geometry: _Geometry) -> _RowEntries:
    if geometry.last_row and geometry.last_column:
        # Override the XML dimension so styled blanks cannot widen the returned rows.
        for index, cells in enumerate(
            sheet.iter_rows(min_row=1, max_row=geometry.last_row, min_col=1, max_col=geometry.last_column), start=1
        ):
            yield (
                index,
                {
                    column: _Cell(cell.value, cell.data_type, cell.number_format)
                    for column, cell in enumerate(cells, start=1)
                    if _present(cell.value)
                },
            )


def _address(row: int, column: int) -> str:
    return f"{get_column_letter(column)}{row}"


def _heading_text(rows: _SheetRows, row: int, column: int) -> str:
    cell = rows.get(row, {}).get(column)
    if cell and cell.kind == "s" and isinstance(cell.value, str) and len(cell.value) <= 128:
        return cell.value.strip()
    return ""


def _eligible_header(columns: dict[int, _Heading], *, populated: int) -> bool:
    fields = {column.field for column in columns.values()}
    return len(fields) >= 2 or (
        populated == 1
        and bool(fields & _IDENTITY_FIELDS)
        and all(_label(column.label) not in {"product", "商品"} for column in columns.values())
    )


def _header_at(rows: _SheetRows, geometry: _Geometry, row: int) -> _Header | None:
    single: dict[int, _Heading] = {}
    double: dict[int, _Heading] = {}
    upper_cells = rows.get(row, {})
    lower_row = rows.get(row + 1, {})
    pair_labels = 0
    paired_structure = False
    likely_data = False
    lower_cells = 0
    for column in range(1, geometry.last_column + 1):
        top = upper_cells.get(column)
        bottom = lower_row.get(column)
        lower_cells += bottom is not None
        merge = geometry.merges.get((row, column))
        horizontal = merge is not None and merge.left != merge.right
        upper_column = merge.left if horizontal and merge.top == row else column
        upper = _heading_text(rows, row, upper_column)
        lower = _heading_text(rows, row + 1, column)
        upper_field = _FIELDS_BY_LABEL.get(_label(upper)) if not horizontal else None
        lower_field = _FIELDS_BY_LABEL.get(_label(lower))
        paired_field = _FIELDS_BY_LABEL.get(_label(f"{upper} {lower}")) if upper and lower else None
        if upper_field and top is not None:
            single[column] = _Heading(upper_field, upper, (_address(row, column),))
        if upper_field and bottom is not None and not (lower_field or paired_field):
            likely_data = True
        if lower_field or paired_field:
            if paired_field:
                cells = (_address(row, upper_column), _address(row + 1, column))
                double[column] = _Heading(paired_field, f"{upper} {lower}", cells)
                paired_structure = True
            else:
                double[column] = _Heading(lower_field, lower, (_address(row + 1, column),))
                # A lone sheet-wide merged title supplies no column layout.
                paired_structure |= horizontal and len(upper_cells) > 1
            pair_labels += 1
        elif upper_field and bottom is None:
            double[column] = single[column]
            paired_structure |= merge is not None and merge.bottom == row + 1

    single_fields = {heading.field for heading in single.values()}
    double_fields = {heading.field for heading in double.values()}
    if (
        pair_labels
        and not likely_data
        and paired_structure
        and _eligible_header(double, populated=max(len(double), lower_cells))
        and (
            double_fields != single_fields
            or pair_labels < len(double)
            or any(len(item.cells) > 1 for item in double.values())
        )
    ):
        return _Header(row + 1, double)
    if _eligible_header(single, populated=len(upper_cells)):
        return _Header(row, single)
    return None


def _observed_text(cell: _Cell | None) -> str | None:
    if cell is None:
        return ""
    if cell.kind == "f" and not isinstance(cell.value, str):
        return getattr(cell.value, "text", None)
    if isinstance(cell.value, (date, time)):
        return cell.value.isoformat()
    return str(cell.value)


def _observation(
    sheet: str,
    row: int,
    column: int,
    cell: _Cell | None,
    *,
    heading: _Heading | None = None,
    merge: _Merge | None = None,
) -> dict[str, Any]:
    raw = _observed_text(cell)
    locator: dict[str, Any] = {
        "format": "xlsx",
        "sheet": sheet,
        "row": row,
        "column": column,
        "cell": _address(row, column),
    }
    if heading is not None:
        locator.update({"column_name": heading.label, "header_cells": list(heading.cells)})
    if merge is not None:
        locator["merge_range"] = merge.reference
    if cell is not None:
        locator["cell_type"] = cell.kind
        if cell.kind == "n":
            locator["number_format"] = cell.number_format[:256]
            if len(cell.number_format) > 256:
                locator["number_format_truncated"] = True
        elif cell.kind == "f" and not isinstance(cell.value, str):
            locator["formula_type"] = type(cell.value).__name__
    if raw is not None:
        if len(raw) > MAX_OBSERVATION_TEXT:
            locator["truncated"] = True
        raw = raw[:MAX_OBSERVATION_TEXT].replace("\x00", "\ufffd")
    return {"raw_text": raw, "locator": locator}


def _issue(
    source: str,
    sheet: str,
    row: int,
    code: str,
    field: str | None,
    message: str,
    observations: list[dict[str, Any]],
) -> dict[str, Any]:
    key = json.dumps([source, sheet, row, code, field, [entry["locator"]["cell"] for entry in observations]])
    return {
        "issue_id": str(uuid5(NAMESPACE_URL, f"specsync:supplier-excel:{key}")),
        "code": code,
        "field_path": field,
        "message": message,
        "observations": observations[:MAX_OBSERVATIONS],
    }


def _field_name(field: str, supplier_id: UUID | None) -> str:
    return "supplier_identifier" if field == "supplier_code" and supplier_id is not None else field


def _claim(
    cell: _Cell,
    field: str,
    supplier_id: UUID | None,
    observation: dict[str, Any],
) -> dict[str, Any] | None:
    value = cell.value.strip()
    if field == "material_details":
        if value.casefold() in _UNKNOWN_MATERIAL:
            return None
        value = [{"composition_text": value}]
    elif field == "supplier_identifier":
        value = {"supplier_id": str(supplier_id), "raw_code": value}
    return {"field": field, "value": value, **observation, "extraction_method": "deterministic"}


def _row_payload(
    source: str,
    sheet: str,
    observed: dict[int, _Cell],
    row: int,
    geometry: _Geometry,
    header: _Header,
    supplier_id: UUID | None,
    merge_anchors: dict[tuple[int, int], _Cell],
) -> dict[str, Any]:
    candidates: dict[str, list[dict[str, Any]]] = defaultdict(list)
    issue_ids: dict[str, list[str]] = defaultdict(list)
    issues: dict[tuple[str, str | None], dict[str, Any]] = {}

    def add_issue(code: str, field: str | None, message: str, observations: list[dict[str, Any]]) -> None:
        key = (code, field)
        if existing := issues.get(key):
            evidence = existing["observations"]
            evidence.extend(observations[: MAX_OBSERVATIONS - len(evidence)])
            return
        issue = _issue(source, sheet, row, code, field, message, observations)
        issues[key] = issue
        if field is not None:
            issue_ids[field].append(issue["issue_id"])

    for column, heading in header.columns.items():
        cell = observed.get(column)
        merge = geometry.merges.get((row, column))
        field = _field_name(heading.field, supplier_id)
        observation = _observation(sheet, row, column, cell, heading=heading, merge=merge)
        if merge is not None and merge.top > header.end_row:
            anchor = observed.get(merge.left) if merge.top == row else merge_anchors.get((merge.top, merge.left))
            if anchor is not None:
                evidence = _observation(sheet, merge.top, merge.left, anchor, merge=merge)
                locations = [observation] if (row, column) == (merge.top, merge.left) else [observation, evidence]
                add_issue(
                    "merged_supplier_data", field, "Confirm the field represented by this merged range", locations
                )
            if merge.left != merge.right:
                continue
        if cell is None:
            continue
        if cell.kind == "f":
            add_issue(
                "supplier_formula",
                field,
                "Verify the field from source data before using the formula result",
                [observation],
            )
        elif cell.kind == "n" and heading.field == "supplier_code":
            add_issue(
                "numeric_supplier_code",
                field,
                "Confirm the supplier code as text, including any leading zeros",
                [observation],
            )
        elif cell.kind == "e":
            add_issue("supplier_cell_error", field, "Verify the source spreadsheet cell error", [observation])
        elif not isinstance(cell.value, str) or len(cell.value) > _FIELD_LIMITS[heading.field] or "\x00" in cell.value:
            add_issue("invalid_supplier_field", field, "Verify the field type and length in the source", [observation])
        elif claim := _claim(cell, field, supplier_id, observation):
            candidates[field].append(claim)

    unmapped = [
        _observation(sheet, row, column, cell) for column, cell in observed.items() if column not in header.columns
    ]
    if unmapped:
        add_issue("unmapped_supplier_columns", None, "Review source cells with unrecognized headers", unmapped)

    if not candidates.get("name") and "name" not in issue_ids:
        name_cells = [
            _observation(sheet, row, column, observed.get(column), heading=heading)
            for column, heading in header.columns.items()
            if heading.field == "name"
        ]
        add_issue(
            "supplier_identity_missing", "name", "Confirm the product name using the original workbook", name_cells
        )

    fields = []
    for field, claims in candidates.items():
        alternatives = {json.dumps(claim["value"], sort_keys=True) for claim in claims}
        if len(alternatives) > 1:
            locations = [{"raw_text": claim["raw_text"], "locator": claim["locator"]} for claim in claims]
            add_issue(
                "conflicting_supplier_values",
                field,
                "Choose the correct value from conflicting source cells",
                locations,
            )
        if issue_ids[field]:
            fields.extend({**claim, "review_only": True, "review_issue_ids": issue_ids[field]} for claim in claims)
        else:
            fields.append(claims[0])

    if fields:
        return {"fields": fields, "review_issues": list(issues.values())}
    return {
        "error_code": "unresolved_supplier_row",
        "error": "No usable literal product field was found in this row",
        "review_issues": list(issues.values()),
    }


def _sheet_issue(source: str, sheet: str, code: str, message: str, rows: _SheetRows) -> dict[str, Any]:
    observed = (_observation(sheet, row, column, cell) for row, cells in rows.items() for column, cell in cells.items())
    sample = list(islice(observed, MAX_OBSERVATIONS))
    return {
        "error_code": code,
        "error": message,
        "review_issues": [_issue(source, sheet, 1, code, None, message, sample)],
    }


def _style_card_headings(rows: _SheetRows) -> tuple[int, list[dict[int, _Heading]]] | None:
    """Recognize a line sheet with one or more STYLE / CODE / SIZE column groups."""
    for row in sorted(rows):
        if row > HEADER_SEARCH_ROWS:
            break
        labels = {column: _heading_text(rows, row, column) for column in rows[row]}
        starts = [column for column in sorted(labels) if _label(labels[column]) == "style"]
        if not starts:
            continue
        groups = []
        for left, right in zip(starts, [*starts[1:], max(labels) + 1], strict=True):
            columns = sorted(column for column, label in labels.items() if left <= column < right and label)
            normalized = [_label(labels[column]) for column in columns]
            if (
                normalized[:2] != ["style", "code"]
                or normalized.count("code") != 1
                or not any(label.startswith('size "') and label.endswith('"') for label in normalized)
                or not {"total x style", "total units"}.intersection(normalized)
            ):
                break
            groups.append(
                {
                    column: _Heading(
                        "supplier_code" if normalized[index] == "code" else "source_value",
                        labels[column],
                        (_address(row, column),),
                    )
                    for index, column in enumerate(columns)
                }
            )
        if len(groups) == len(starts):
            return row, groups
    return None


def _style_card_units(
    source: str,
    sheet: str,
    rows: _RowEntries,
    geometry: _Geometry,
    header_row: int,
    groups: list[dict[int, _Heading]],
    supplier_id: UUID | None,
) -> Iterator[tuple[int, int, dict[str, Any]]]:
    starts = [next(iter(group)) for group in groups]
    for row, cells in rows:
        if row <= header_row:
            continue
        for start, end, headings in zip(starts, [*starts[1:], geometry.last_column + 1], groups, strict=True):
            values = {column: cell for column, cell in cells.items() if start <= column < end}
            if not values:
                continue
            observations = {
                column: _observation(
                    sheet, row, column, cell, heading=headings.get(column), merge=geometry.merges.get((row, column))
                )
                for column, cell in sorted(values.items())
            }
            code_column = next(column for column, heading in headings.items() if heading.field == "supplier_code")
            code = values.get(code_column)
            next_heading = next(column for column in headings if column > code_column)
            merge = geometry.merges.get((row, code_column))
            if (
                code is None
                or code.kind != "s"
                or not isinstance(code.value, str)
                or len(code.value) > _FIELD_LIMITS["supplier_code"]
                or "\x00" in code.value
                or (merge and (merge.top != row or merge.left != code_column or merge.right >= next_heading))
            ):
                message = "This section has no unambiguous literal code. Review its source cells separately."
                issue = _issue(source, sheet, row, "unresolved_style_card", None, message, list(observations.values()))
                yield row, start, {"error_code": issue["code"], "error": message, "review_issues": [issue]}
                continue

            field = _field_name("supplier_code", supplier_id)
            code_issue = _issue(
                source,
                sheet,
                row,
                "style_card_supplier_code",
                field,
                "Confirm the literal code and the product it belongs to in this visual worksheet.",
                [observations[code_column]],
            )
            name_issue = _issue(
                source,
                sheet,
                row,
                "supplier_identity_missing",
                "name",
                "Confirm the product name from an authorized source before creating a catalog product.",
                [
                    _observation(
                        sheet,
                        row,
                        start,
                        values.get(start),
                        heading=headings[start],
                        merge=geometry.merges.get((row, start)),
                    )
                ],
            )
            claim = _claim(code, field, supplier_id, observations[code_column])
            issues = [code_issue, name_issue]
            extras = [observation for column, observation in observations.items() if column != code_column]
            for offset in range(0, len(extras), MAX_OBSERVATIONS):
                issues.append(
                    _issue(
                        source,
                        sheet,
                        row,
                        "style_card_source_values",
                        None,
                        "Review the size quantities and other source values. Formula cells retain their original expression.",
                        extras[offset : offset + MAX_OBSERVATIONS],
                    )
                )
            yield (
                row,
                start,
                {
                    "fields": [{**claim, "review_only": True, "review_issue_ids": [code_issue["issue_id"]]}],
                    "review_issues": issues,
                },
            )


def _product_card(cell: _Cell) -> _ProductCard | None:
    if (
        cell.kind != "s"
        or not isinstance(cell.value, str)
        or len(cell.value) > MAX_OBSERVATION_TEXT
        or "\x00" in cell.value
    ):
        return None
    lines = cell.value.splitlines()
    if not 3 <= len(lines) <= 30:
        return None
    labels = defaultdict(list)
    for line_number, line in enumerate(lines, start=1):
        if match := _CARD_LABEL.fullmatch(line.strip()):
            labels[match[1].casefold()].append((line_number, match[2].strip()))
    if "material" not in labels or not ({"size", "sku"} & labels.keys()):
        return None
    return _ProductCard(lines, dict(labels))


def _has_product_card_layout(rows: _SheetRows) -> bool:
    matches = 0
    for row, cells in rows.items():
        if row > HEADER_SEARCH_ROWS:
            break
        for cell in cells.values():
            card = _product_card(cell)
            if card and card.literal("material", 2000) and card.literal("size", 300) and card.literal("sku", 500):
                matches += 1
                if matches == 2:
                    return True
    return False


def _literal_card_composition(value: str) -> str | None:
    text = _CARD_FABRIC_WEIGHT.sub("", value).strip()
    if not text:
        return None
    pattern = _CARD_COMPOSITION_COMPONENT if text[0].isdigit() else _CARD_REVERSED_COMPONENT
    parts = list(pattern.finditer(text))
    if not parts or parts[0].start() or parts[-1].end() != len(text):
        return None
    if any(
        not _CARD_COMPOSITION_SEPARATOR.fullmatch(text[left.end() : right.start()]) for left, right in pairwise(parts)
    ):
        return None
    amounts = [Decimal(part[1]) for part in parts]
    if sum(amounts) != 100 or any(amount <= 0 for amount in amounts):
        return None
    return text


def _product_card_composition(card: _ProductCard) -> tuple[int, int, str] | None:
    material = card.literal("material", 2000)
    if material is None or any(_CARD_MATERIAL_SECTION.match(line.strip()) for line in card.lines):
        return None
    material_line, value = material
    end = min(
        (line for label in ("size", "sku") for line, _ in card.labels.get(label, []) if line > material_line),
        default=len(card.lines) + 1,
    )
    continuations = [
        (line, raw.strip())
        for line, raw in enumerate(card.lines[material_line : end - 1], start=material_line + 1)
        if raw.strip()
    ]
    if not continuations and (composition := _literal_card_composition(value)):
        return material_line, material_line, composition
    if len(continuations) == 1:
        line, continuation = continuations[0]
        if line != material_line + 1:
            return None
        if composition := _literal_card_composition(f"{value}\n{continuation}"):
            return material_line, line, composition
        # A descriptive material tag may introduce one separate literal composition line.
        if (
            "%" not in value
            and "％" not in value
            and len(value) <= 128
            and (composition := _literal_card_composition(continuation))
        ):
            return line, line, composition
    return None


def _product_card_sizes(card: _ProductCard) -> tuple[int, list[dict[str, str]]] | None:
    size = card.literal("size", 300)
    if size is None:
        return None
    line, value = size
    if _CARD_SINGLE_SIZE.fullmatch(value):
        return line, [{"size_label": value}]
    sizes = [part.strip() for part in value.split("/")]
    if all(_CARD_LETTER_SIZE.fullmatch(part) for part in sizes) and len({part.casefold() for part in sizes}) == len(
        sizes
    ):
        return line, [{"size_label": part} for part in sizes]
    return None


def _product_card_units(
    source: str, sheet: str, rows: _RowEntries, geometry: _Geometry
) -> Iterator[tuple[int, int, dict[str, Any]]]:
    for row, cells in rows:
        for column, cell in sorted(cells.items()):
            if (card := _product_card(cell)) is None:
                continue
            source_cell = _observation(sheet, row, column, cell, merge=geometry.merges.get((row, column)))
            sku_observations = [
                {
                    "raw_text": raw,
                    "locator": {**source_cell["locator"], "cell_line": line, "column_name": "SKU"},
                }
                for line, raw in card.labels.get("sku", [])[: MAX_OBSERVATIONS - 1]
            ]
            fields = []
            issues = [
                _issue(
                    source,
                    sheet,
                    row,
                    "supplier_identity_missing",
                    "name",
                    "Confirm the product name from the original card.",
                    [source_cell],
                ),
                _issue(
                    source,
                    sheet,
                    row,
                    "product_card_source_values",
                    None,
                    "Review the unlabeled values and supplier SKU as recorded on the card.",
                    [source_cell, *sku_observations],
                ),
            ]
            size = _product_card_sizes(card)
            composition = None
            if material := _product_card_composition(card):
                composition = (material[0], [{"composition_text": material[2]}])
            for field, extracted, label, message in (
                ("skus", size, "Size", "Verify the sizes in the original card."),
                (
                    "material_details",
                    composition,
                    "Material",
                    "Verify the fabric composition against the original card.",
                ),
            ):
                evidence = source_cell
                if extracted is not None:
                    line, value = extracted
                    evidence = {
                        **source_cell,
                        "locator": {**source_cell["locator"], "cell_line": line, "column_name": label},
                    }
                    if field == "material_details" and material is not None and line != material[1]:
                        evidence["locator"]["cell_line_end"] = material[1]
                issue = _issue(source, sheet, row, f"product_card_{field}", field, message, [evidence])
                issues.append(issue)
                if extracted is not None:
                    fields.append(
                        {
                            "field": field,
                            "value": value,
                            **evidence,
                            "extraction_method": "deterministic",
                            "review_only": True,
                            "review_issue_ids": [issue["issue_id"]],
                        }
                    )
            yield row, column, {"fields": fields, "review_issues": issues}


def _sheet_units(
    source: str,
    sheet: str,
    rows: _RowEntries,
    prefix: _SheetRows,
    geometry: _Geometry,
    supplier_id: UUID | None,
) -> Iterator[tuple[int, None, dict[str, Any]]]:
    header = None
    skip_to = 0
    merge_anchors: dict[tuple[int, int], _Cell] = {}
    merge_ends: list[tuple[int, int, int]] = []
    lookahead = next(rows, None)
    while lookahead is not None:
        row, physical = lookahead
        if header is None and row > HEADER_SEARCH_ROWS:
            break
        lookahead = next(rows, None)
        while merge_ends and merge_ends[0][0] < row:
            _, anchor_row, column = heappop(merge_ends)
            del merge_anchors[anchor_row, column]
        if geometry.merges:
            for column, cell in physical.items():
                merge = geometry.merges.get((row, column))
                if merge is not None and merge.top == row and merge.left == column and merge.bottom > row:
                    merge_anchors[row, column] = cell
                    heappush(merge_ends, (merge.bottom, row, column))
        if row <= skip_to:
            continue
        heading_rows = {row: physical}
        if lookahead is not None and lookahead[0] == row + 1:
            heading_rows[lookahead[0]] = lookahead[1]
        candidate = _header_at(heading_rows, geometry, row)
        if candidate is not None and (
            header is None
            or candidate.fields == header.fields
            or (len(candidate.fields) >= 2 and candidate.fields & _IDENTITY_FIELDS)
        ):
            header = candidate
            skip_to = candidate.end_row
            continue
        if header is not None:
            first_column = min(physical)
            first = physical[first_column]
            first_heading = header.columns.get(first_column)
            has_other_identity = any(
                heading.field == "supplier_code" and column in physical for column, heading in header.columns.items()
            )
            if not (
                first_heading
                and first_heading.field == "name"
                and isinstance(first.value, str)
                and len(first.value) <= 64
                and _label(first.value) in _SUMMARY_LABELS
                and not has_other_identity
            ):
                yield (
                    row,
                    None,
                    _row_payload(source, sheet, physical, row, geometry, header, supplier_id, merge_anchors),
                )
    if header is None and (prefix or lookahead):
        observations = dict(prefix)
        count = sum(len(cells) for cells in observations.values())
        while lookahead is not None and count < MAX_OBSERVATIONS:
            anchor_row, cells = lookahead
            if anchor_row not in observations:
                observations[anchor_row] = cells
                count += len(cells)
            lookahead = next(rows, None)
        yield (
            1,
            None,
            _sheet_issue(
                source, sheet, "supplier_header_unrecognized", "No supported table header was found", observations
            ),
        )


def _visible_sheet_units(
    source: str, sheet: Any, geometry: _Geometry, supplier_id: UUID | None
) -> Iterator[tuple[int, int | None, dict[str, Any]]]:
    with closing(_read_sheet_rows(sheet, geometry)) as row_entries:
        prefix = {row: cells for row, cells in islice(row_entries, HEADER_SEARCH_ROWS + 1) if cells}
        rows = ((row, cells) for row, cells in chain(prefix.items(), row_entries) if cells)
        if layout := _style_card_headings(prefix):
            header_row, groups = layout
            yield from _style_card_units(source, sheet.title, rows, geometry, header_row, groups, supplier_id)
        elif _has_product_card_layout(prefix) and not any(
            _header_at(prefix, geometry, row) for row in prefix if row <= HEADER_SEARCH_ROWS
        ):
            yield from _product_card_units(source, sheet.title, rows, geometry)
        else:
            yield from _sheet_units(source, sheet.title, rows, prefix, geometry, supplier_id)


def supplier_excel_units(path: Path, supplier_id: UUID | None) -> Iterator[dict[str, Any]]:
    """Yield real source rows and explicit uncertainty for a bounded supplier workbook."""
    source = path.name
    try:
        with open_structural_archive(path) as archive:
            geometry = _workbook_geometry(archive, set(archive.namelist()))
            workbook = read_structural_workbook(archive)
            try:
                # Read-only worksheets expose their underlying package path, which
                # joins them to geometry validated before any import unit is yielded.
                sheets = [(sheet, geometry[sheet._worksheet_path]) for sheet in workbook.worksheets]
                if len(sheets) > MAX_WORKSHEETS:
                    raise InvalidSupplierWorkbook(LIMIT_CODE, "The supplier workbook contains too many worksheets")
                if any(len(sheet.title) > 31 or "\x00" in sheet.title for sheet, _ in sheets):
                    raise InvalidSupplierWorkbook(_INVALID_CODE, "A worksheet has an invalid name")
                sequence = 0
                for sheet, sheet_geometry in sheets:
                    if sheet.sheet_state != "visible":
                        units = iter(
                            (
                                (
                                    1,
                                    None,
                                    _sheet_issue(
                                        source,
                                        sheet.title,
                                        "hidden_supplier_sheet",
                                        "Review the hidden worksheet separately",
                                        {},
                                    ),
                                ),
                            )
                        )
                    else:
                        units = _visible_sheet_units(source, sheet, sheet_geometry, supplier_id)
                    for row, group, payload in units:
                        sequence += 1
                        if sequence > MAX_WORKBOOK_UNITS:
                            raise InvalidSupplierWorkbook(LIMIT_CODE, "The workbook exceeds 100,000 review records")
                        locator = f"sheet={json.dumps(sheet.title)};row={row}"
                        if group is not None:
                            locator += f";group={get_column_letter(group)}"
                        yield {
                            "item_locator": locator,
                            "unit_payload": {"sequence": sequence, **payload},
                        }
                if sequence == 0:
                    raise InvalidSupplierWorkbook("empty_supplier_workbook", "No supplier product rows were found")
            finally:
                workbook.close()
    except InvalidSupplierWorkbook:
        raise
    except XlsxStructureError as error:
        code = LIMIT_CODE if error.reason == "layout_limits" else _INVALID_CODE
        raise InvalidSupplierWorkbook(code, str(error)) from error
    except (
        BadZipFile,
        DefusedXmlException,
        InvalidFileException,
        KeyError,
        ParseError,
        TypeError,
        ValueError,
    ) as error:
        raise InvalidSupplierWorkbook(
            _INVALID_CODE, "The original is not a readable supplier Excel workbook"
        ) from error
