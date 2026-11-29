"""Small inert excerpts from authorized, verified CSV and XLSX originals."""

import csv
from collections.abc import Iterator
from dataclasses import dataclass
from datetime import date, time
from io import StringIO
from threading import BoundedSemaphore
from typing import Annotated, Any, BinaryIO, Literal
from uuid import UUID
from xml.etree.ElementTree import ParseError
from zipfile import BadZipFile
from zlib import error as DeflateError

from defusedxml.common import DefusedXmlException
from fastapi import APIRouter, Query, Response
from openpyxl.utils.exceptions import InvalidFileException
from pydantic import BaseModel

from .auth import CurrentActor
from .common import ApiError, DbSession
from .config import settings
from .ingestion import _source_for_tenant
from .storage import SourceIntegrityError
from .supplier_excel import MAX_SHEET_ROWS
from .upload import SOURCE_MEDIA_TYPES, upload_limit
from .verified_original import verified_original
from .xlsx_structure import MAX_STRUCTURAL_BYTES, XlsxStructureError, open_structural_archive, read_structural_workbook

router = APIRouter(tags=["Import"])
MAX_PREVIEW_CSV_BYTES = 4 * 1024 * 1024
MAX_PREVIEW_EXPANDED_BYTES = MAX_STRUCTURAL_BYTES
MAX_PREVIEW_CSV_ROW = 4096
MAX_PREVIEW_COLUMN = 64
MAX_PREVIEW_CELL_TEXT = 512
MAX_CSV_RECORD_CHARS = 64 * 1024
PREVIEW_SLOTS = BoundedSemaphore(value=2)
MEDIA_FORMATS = {SOURCE_MEDIA_TYPES[".csv"]: "csv", SOURCE_MEDIA_TYPES[".xlsx"]: "xlsx"}
INVALID_INPUT = (
    BadZipFile,
    DeflateError,
    DefusedXmlException,
    InvalidFileException,
    KeyError,
    ParseError,
    UnicodeError,
    csv.Error,
    ValueError,
    TypeError,
    IndexError,
    OverflowError,
    RuntimeError,
)
CellKind = Literal["blank", "text", "number", "boolean", "date", "formula", "error"]


class CellPosition(BaseModel):
    row: int
    column: int


class ExcerptCell(BaseModel):
    column: int
    text: str | None
    kind: CellKind
    truncated: bool
    number_format: str | None = None


class ExcerptRow(BaseModel):
    row: int
    cells: list[ExcerptCell]


class TabularExcerpt(BaseModel):
    file_id: UUID
    format: Literal["csv", "xlsx"]
    sheet: str | None
    selected: CellPosition
    rows: list[ExcerptRow]


class PreviewProblem(Exception):
    def __init__(self, reason: str):
        self.reason = reason
        super().__init__(reason)


@dataclass(frozen=True)
class Window:
    first_row: int
    last_row: int
    first_column: int
    last_column: int


def unavailable(file_id: UUID, reason: str, *, status: int = 422) -> ApiError:
    return ApiError(
        status,
        "source_preview_unavailable",
        "A bounded excerpt is unavailable. Use the original download to inspect the source.",
        {"reason": reason, "download_path": f"/api/v1/source-files/{file_id}/download"},
    )


def excerpt_cell(column: int, value: str | None, kind: CellKind, number_format: str | None = None) -> ExcerptCell:
    return ExcerptCell(
        column=column,
        text=value[:MAX_PREVIEW_CELL_TEXT] if value is not None else None,
        kind=kind,
        truncated=value is not None and len(value) > MAX_PREVIEW_CELL_TEXT,
        number_format=number_format[:256] if number_format is not None else None,
    )


class CsvRecordLines(Iterator[str]):
    """Keep csv.reader on physical lines without allocating an arbitrarily wide record."""

    def __init__(self, stream: StringIO):
        self.stream = stream
        self.remaining = MAX_CSV_RECORD_CHARS

    def __next__(self) -> str:
        line = self.stream.readline(self.remaining + 1)
        if not line:
            raise StopIteration
        self.remaining -= len(line)
        if self.remaining < 0:
            raise PreviewProblem("layout_limits")
        return line


def csv_excerpt(original: BinaryIO, window: Window) -> list[ExcerptRow]:
    result = []
    with StringIO(original.read().decode("utf-8-sig"), newline="") as stream:
        lines = CsvRecordLines(stream)
        reader = csv.reader(lines, strict=True)
        while reader.line_num < window.last_row:
            row_number = reader.line_num + 1
            lines.remaining = MAX_CSV_RECORD_CHARS
            try:
                cells = next(reader)
            except StopIteration:
                break
            if len(cells) > MAX_PREVIEW_COLUMN:
                raise PreviewProblem("layout_limits")
            if row_number >= window.first_row:
                result.append(
                    ExcerptRow(
                        row=row_number,
                        cells=[
                            excerpt_cell(column, cells[column - 1], "text")
                            if column <= len(cells) and cells[column - 1]
                            else excerpt_cell(column, None, "blank")
                            for column in range(window.first_column, window.last_column + 1)
                        ],
                    )
                )
    return result


def worksheet_cell(column: int, cell: Any) -> ExcerptCell:
    value = cell.value
    if value is None:
        return excerpt_cell(column, None, "blank")
    if cell.data_type == "f":
        expression = value if isinstance(value, str) else getattr(value, "text", None)
        return excerpt_cell(column, expression, "formula")
    if cell.data_type == "e":
        return excerpt_cell(column, str(value), "error")
    if isinstance(value, bool):
        return excerpt_cell(column, "TRUE" if value else "FALSE", "boolean")
    if cell.data_type == "d":
        return excerpt_cell(
            column, value.isoformat() if isinstance(value, (date, time)) else str(value), "date", cell.number_format
        )
    if cell.data_type == "n":
        return excerpt_cell(column, str(value), "number", cell.number_format)
    return excerpt_cell(column, str(value), "text")


def xlsx_excerpt(original: BinaryIO, title: str | None, window: Window) -> tuple[str, list[ExcerptRow]]:
    with open_structural_archive(original, max_expanded_bytes=MAX_PREVIEW_EXPANDED_BYTES) as archive:
        workbook = read_structural_workbook(archive)
        try:
            sheet = next(
                (
                    sheet
                    for sheet in workbook.worksheets
                    if sheet.sheet_state == "visible" and (title is None or sheet.title == title)
                ),
                None,
            )
            if sheet is None:
                raise PreviewProblem("sheet_not_available")
            sheet.reset_dimensions()
            rows = sheet.iter_rows(
                min_row=window.first_row,
                max_row=window.last_row,
                min_col=window.first_column,
                max_col=window.last_column,
            )
            return sheet.title, [
                ExcerptRow(
                    row=row_number,
                    cells=[
                        worksheet_cell(column, cell) for column, cell in enumerate(cells, start=window.first_column)
                    ],
                )
                for row_number, cells in enumerate(rows, start=window.first_row)
            ]
        finally:
            workbook.close()


@router.get(
    "/source-files/{file_id}/tabular-excerpt",
    response_model=TabularExcerpt,
    operation_id="getSourceTabularExcerpt",
    summary="Read a bounded excerpt from an authorized CSV or XLSX original",
)
def get_tabular_excerpt(
    file_id: UUID,
    response: Response,
    db: DbSession,
    actor: CurrentActor,
    row: Annotated[int, Query(ge=1, description="One-based XLSX row or physical CSV record start line")],
    column: Annotated[int, Query(ge=1, description="One-based source column")],
    sheet: Annotated[
        str | None, Query(max_length=128, description="Visible XLSX worksheet, defaults to the first visible sheet")
    ] = None,
) -> TabularExcerpt:
    source = _source_for_tenant(db, actor.company_id, file_id)
    media = MEDIA_FORMATS.get(source.content_type)
    if media is None:
        raise unavailable(file_id, "unsupported_media_type")
    if media == "csv" and sheet is not None:
        raise unavailable(file_id, "sheet_not_available")
    max_row = MAX_PREVIEW_CSV_ROW if media == "csv" else MAX_SHEET_ROWS
    if row > max_row or column > MAX_PREVIEW_COLUMN:
        raise unavailable(file_id, "position_outside_preview")
    max_source_bytes = MAX_PREVIEW_CSV_BYTES if media == "csv" else upload_limit(source.content_type)
    if source.byte_size > max_source_bytes:
        raise unavailable(file_id, "source_too_large")
    window = Window(
        max(1, row - 2),
        min(max_row, row + 2),
        max(1, column - 3),
        min(MAX_PREVIEW_COLUMN, column + 3),
    )
    if not PREVIEW_SLOTS.acquire(blocking=False):
        raise unavailable(file_id, "preview_busy", status=429)
    try:
        with verified_original(source, settings.storage_dir.resolve()) as original:
            if media == "csv":
                rows = csv_excerpt(original, window)
            else:
                sheet, rows = xlsx_excerpt(original, sheet, window)
    except PreviewProblem as exc:
        raise unavailable(file_id, exc.reason) from exc
    except SourceIntegrityError as exc:
        raise unavailable(file_id, "integrity_mismatch") from exc
    except XlsxStructureError as exc:
        raise unavailable(file_id, exc.reason) from exc
    except INVALID_INPUT as exc:
        raise unavailable(file_id, "unreadable_source") from exc
    except OSError as exc:
        raise unavailable(file_id, "original_unavailable") from exc
    finally:
        PREVIEW_SLOTS.release()

    if not any(item.row == row for item in rows):
        raise unavailable(file_id, "location_not_found")
    response.headers["Cache-Control"] = "private, no-store"
    return TabularExcerpt(
        file_id=file_id, format=media, sheet=sheet, selected=CellPosition(row=row, column=column), rows=rows
    )
