"""PostgreSQL-backed discovery, leased row processing and original-file maintenance."""

import argparse
import csv
import json
import logging
import os
from collections import defaultdict
from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from itertools import chain
from pathlib import Path
from time import monotonic, sleep
from typing import Any
from uuid import UUID, uuid4
from xml.etree.ElementTree import ParseError
from zipfile import BadZipFile

from defusedxml.common import DefusedXmlException
from openpyxl.utils.exceptions import InvalidFileException
from sqlalchemy import and_, func, insert, or_, select, update
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session, sessionmaker

from .agents.gmail_polling import gmail_polling
from .agents.runtime import run_agent_once
from .agents.workshop_events import WorkshopObservation, record_import_observation
from .config import configured_vision_provider, settings
from .db import create_db_engine, session_factory
from .documents import InvalidDocument, document_units
from .ingestion import (
    IMPORT_EVENT,
    WORKBOOK_LIMIT_RECOVERY_KEY,
    register_import_units,
    replay_unsupported_xlsx,
    reset_failed_discovery,
)
from .models import (
    AuditLog,
    ExtractedClaim,
    ImportChunk,
    ImportItem,
    ImportJob,
    OutboxEvent,
    ProductDraft,
    SourceEvidence,
    SourceFile,
)
from .storage import LocalObjectStore, SourceIntegrityError, collect_orphans, verify_original_stream
from .supplier_excel import (
    LIMIT_CODE,
    MAX_WORKBOOK_UNITS,
    InvalidSupplierWorkbook,
    canonical_worksheet_dimensions,
    supplier_excel_units,
)
from .upload import SOURCE_MEDIA_TYPES
from .vision import VisionError, VisionInvalidImage, VisionTimeout, VisionTransportError, VisionUnavailable
from .xlsx_structure import XlsxStructureError, open_structural_archive, read_structural_workbook

logger = logging.getLogger(__name__)
MAX_ROWS = MAX_WORKBOOK_UNITS
CHUNK_SIZE = 100
CHECKPOINT_SIZE = 25
LEASE_DURATION = timedelta(minutes=2)
DISCOVERY_ATTEMPTS = 5
ACTIVE_ITEM_STATES = ("pending", "processing")
FIELDS = {"name": 200, "description": 4000, "supplier_code": 200, "color_label": 200, "material": 2000}
MALFORMED_INPUT = (
    BadZipFile,
    DefusedXmlException,
    InvalidFileException,
    KeyError,
    ParseError,
    UnicodeError,
    csv.Error,
    ValueError,
)


class InvalidImport(ValueError):
    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code


@dataclass(frozen=True)
class SheetRow:
    number: int
    values: tuple[Any, ...]
    formula_columns: frozenset[int] = frozenset()


@dataclass(frozen=True)
class ChunkLease:
    chunk_id: UUID
    company_id: UUID
    job_id: UUID
    generation: int
    owner: str


def _now() -> datetime:
    return datetime.now(UTC)


def _log(
    event_type: str,
    start: float,
    *,
    company_id: UUID | None = None,
    job_id: UUID | None = None,
    item_id: UUID | None = None,
    trace_id: str | None = None,
    error: str | None = None,
) -> None:
    data = {
        "event_type": event_type,
        "duration_ms": round((monotonic() - start) * 1000, 2),
        "company_id": str(company_id) if company_id else None,
        "job_id": str(job_id) if job_id else None,
        "item_id": str(item_id) if item_id else None,
        "trace_id": trace_id or str(job_id or uuid4()),
    }
    if error:
        data["error_code"] = error
    logger.info(json.dumps(data))


def _csv_rows(path: Path) -> Iterator[SheetRow]:
    with path.open(encoding="utf-8-sig", newline="") as stream:
        reader = csv.reader(stream, strict=True)
        while True:
            line = reader.line_num + 1
            try:
                values = next(reader)
            except StopIteration:
                return
            yield SheetRow(line, tuple(values))


def _xlsx_rows(sheet: Any, last_row: int, last_column: int) -> Iterator[SheetRow]:
    if not last_row or not last_column:
        return
    rows = sheet.iter_rows(min_row=1, max_row=last_row, min_col=1, max_col=last_column)
    for number, cells in enumerate(rows, start=1):
        if number > MAX_ROWS + 1:
            raise InvalidImport("row_limit_exceeded", "A worksheet exceeds the maximum of 100,000 data rows")
        yield SheetRow(
            number,
            tuple(cell.value for cell in cells),
            frozenset(index for index, cell in enumerate(cells) if cell.data_type == "f"),
        )


@contextmanager
def _worksheets(path: Path, content_type: str) -> Iterator[Iterator[tuple[str | None, Iterator[SheetRow]]]]:
    if content_type == "text/csv":
        rows = _csv_rows(path)
        try:
            yield iter(((None, rows),))
        finally:
            rows.close()
        return

    try:
        with open_structural_archive(path) as archive:
            dimensions = canonical_worksheet_dimensions(archive)
            workbook = read_structural_workbook(archive)
            try:
                if any(sheet.sheet_state != "visible" for sheet in workbook.worksheets):
                    raise InvalidImport("supplier_workbook_limits", "Large canonical workbooks require visible sheets")
                yield (
                    (sheet.title, _xlsx_rows(sheet, *dimensions[sheet._worksheet_path]))
                    for sheet in workbook.worksheets
                )
            finally:
                workbook.close()
    except XlsxStructureError as error:
        code = LIMIT_CODE if error.reason == "layout_limits" else "invalid_workbook_archive"
        raise InvalidImport(code, str(error)) from error


def _present(value: Any) -> bool:
    return value is not None and (not isinstance(value, str) or bool(value.strip()))


def _headers(row: SheetRow) -> list[str]:
    values = list(row.values)
    while values and not _present(values[-1]):
        values.pop()
    if not values or row.formula_columns or any(not isinstance(value, str) for value in values):
        raise InvalidImport("invalid_headers", "Use named text columns including name")
    fields = [value.strip().lower() for value in values]
    if "name" not in fields or len(fields) != len(set(fields)) or any(field not in FIELDS for field in fields):
        raise InvalidImport(
            "invalid_headers",
            "Use unique headers: name, description, supplier_code, color_label, material; only name is required",
        )
    return fields


def _unit(row: SheetRow, headers: list[str], sheet: str | None, supplier_id: UUID | None) -> dict[str, Any]:
    locator = {"format": "csv" if sheet is None else "xlsx", "row": row.number}
    if sheet is not None:
        locator["sheet"] = sheet
    data: dict[str, Any] = {"fields": []}
    if row.formula_columns:
        return {"error": "Use literal text in import columns. Formula cells require manual review."}
    if any(map(_present, row.values[len(headers) :])):
        return {"error": "The row has data beyond the declared headers"}
    for index, column in enumerate(headers):
        value = row.values[index] if index < len(row.values) else None
        if not _present(value):
            continue
        if not isinstance(value, str) or len(value) > FIELDS[column] or "\x00" in value:
            return {"error": f"The {column} column must be text of at most {FIELDS[column]} characters"}
        field = column
        normalized: Any = value.strip()
        if column == "material":
            field = "material_details"
            normalized = [{"composition_text": value}]
        if column == "supplier_code" and supplier_id is not None:
            field = "supplier_identifier"
            normalized = {"supplier_id": str(supplier_id), "raw_code": value.strip()}
        data["fields"].append(
            {
                "field": field,
                "value": normalized,
                "raw_text": value,
                "locator": {**locator, "column": index + 1, "column_name": column},
            }
        )
    if not any(field["field"] == "name" for field in data["fields"]):
        return {"error": "A nonempty name is required"}
    return data


def _rows(source: SourceFile, path: Path) -> Iterator[dict[str, Any]]:
    if source.content_type in {"application/pdf", "image/png", "image/jpeg"}:
        try:
            vision = configured_vision_provider()
        except VisionUnavailable:
            if source.content_type != "application/pdf":
                raise
            vision = None
        yield from document_units(path, source.content_type, source.supplier_id, vision=vision)
        return
    if source.content_type == SOURCE_MEDIA_TYPES[".xlsx"]:
        units = supplier_excel_units(path, source.supplier_id)
        try:
            first = next(units, None)
        except InvalidSupplierWorkbook as error:
            if error.code != LIMIT_CODE:
                raise
            yield from _structured_rows(source, path, canonical_fallback=True)
        else:
            if first is None:
                raise InvalidImport("empty_import", "The workbook has no reviewable data")
            yield from chain((first,), units)
        finally:
            units.close()
        return
    yield from _structured_rows(source, path)


def _structured_rows(source: SourceFile, path: Path, *, canonical_fallback: bool = False) -> Iterator[dict[str, Any]]:
    sequence = 0
    with _worksheets(path, source.content_type) as worksheets:
        for sheet, rows in worksheets:
            first = next(rows, None)
            if first is None:
                continue
            try:
                columns = _headers(first)
            except InvalidImport:
                if not canonical_fallback:
                    raise
                raise InvalidImport(
                    LIMIT_CODE,
                    "This workbook exceeds the complex-workbook limits. Large workbooks need canonical row-one headers.",
                ) from None
            for row in rows:
                if not any(map(_present, row.values)):
                    continue
                if (
                    canonical_fallback
                    and not row.formula_columns
                    and len(row.values) >= len(columns)
                    and all(
                        isinstance(value, str) and value.strip().lower() == column
                        for value, column in zip(row.values, columns, strict=False)
                    )
                    and not any(map(_present, row.values[len(columns) :]))
                ):
                    continue
                sequence += 1
                if sequence > MAX_ROWS:
                    raise InvalidImport("row_limit_exceeded", "An import can contain at most 100,000 data rows")
                locator = f"row={row.number}" if sheet is None else f"sheet={json.dumps(sheet)};row={row.number}"
                yield {
                    "item_locator": locator,
                    "unit_payload": {"sequence": sequence, **_unit(row, columns, sheet, source.supplier_id)},
                }
    if sequence == 0:
        raise InvalidImport("empty_import", "The file has no data rows")


def _verify_original(source: SourceFile, path: Path) -> None:
    with path.open("rb") as original:
        verify_original_stream(source, original, os.fstat(original.fileno()).st_size)


def _register_import(db: Session, job: ImportJob, source: SourceFile, path: Path) -> None:
    _verify_original(source, path)
    register_import_units(db, job, _rows(source, path), chunk_size=CHUNK_SIZE)


def _observe_import(
    db: Session,
    company_id: UUID,
    job_id: UUID,
    event_type: str,
    status: str,
    step: str,
    *,
    operation_id: UUID,
    error_code: str | None = None,
    once: bool = False,
) -> None:
    try:
        with db.begin_nested():
            record_import_observation(
                db,
                company_id,
                job_id,
                WorkshopObservation(
                    event_type, status, origin="worker", step=step, operation_id=operation_id, error_code=error_code
                ),
                once=once,
            )
    except SQLAlchemyError as error:
        logger.warning("import.workshop_observation_unavailable job_id=%s exception=%s", job_id, type(error).__name__)


def _mark_discovery_failed(event: OutboxEvent, job: ImportJob, code: str, detail: str, *, retryable: bool) -> None:
    now = _now()
    job.error_code = code
    job.error_detail = detail
    job.updated_at = now
    recovery_pending = event.payload.get(WORKBOOK_LIMIT_RECOVERY_KEY) == "pending"
    if retryable and not recovery_pending and event.delivery_attempts < DISCOVERY_ATTEMPTS:
        event.available_at = now + timedelta(seconds=2**event.delivery_attempts)
        return
    event.published_at = now
    job.status = "failed"
    job.finished_processing_at = now


def _discover_once(factory: sessionmaker[Session], storage: LocalObjectStore) -> bool:
    start = monotonic()
    with factory.begin() as db:
        event = db.scalar(
            select(OutboxEvent)
            .where(
                OutboxEvent.event_type == IMPORT_EVENT,
                OutboxEvent.published_at.is_(None),
                OutboxEvent.available_at <= func.clock_timestamp(),
            )
            .order_by(OutboxEvent.available_at, OutboxEvent.created_at, OutboxEvent.event_id)
            .limit(1)
            .with_for_update(skip_locked=True)
        )
        if event is None:
            return False
        job = db.scalar(
            select(ImportJob)
            .where(ImportJob.company_id == event.company_id, ImportJob.job_id == event.aggregate_id)
            .with_for_update()
        )
        if job is None or job.status != "pending":
            event.published_at = _now()
            return True

        source = db.scalar(
            select(SourceFile).where(
                SourceFile.company_id == job.company_id,
                SourceFile.file_id == job.file_id,
                SourceFile.state == "available",
            )
        )
        event.delivery_attempts += 1
        with factory.begin() as observations:
            _observe_import(
                observations,
                job.company_id,
                job.job_id,
                "worker.started",
                "running",
                "import_discovery",
                operation_id=event.event_id,
            )
        standard_message = "Original storage could not be read. An operator can retry using this source reference."
        exception_type = None
        try:
            with db.begin_nested():
                if source is None:
                    raise FileNotFoundError
                _register_import(db, job, source, storage.original_path(source.object_key))
        except (InvalidImport, InvalidDocument, InvalidSupplierWorkbook) as error:
            _mark_discovery_failed(event, job, error.code, str(error), retryable=False)
        except (VisionTimeout, VisionTransportError):
            detail = "Vision processing is temporarily unavailable. The original remains available."
            _mark_discovery_failed(event, job, "vision_temporarily_unavailable", detail, retryable=True)
        except VisionUnavailable:
            detail = "Install or configure a vision provider before retrying this original"
            _mark_discovery_failed(event, job, "vision_unavailable", detail, retryable=False)
        except VisionInvalidImage:
            detail = "The image could not be processed by the configured vision provider"
            _mark_discovery_failed(event, job, "invalid_image", detail, retryable=False)
        except VisionError:
            detail = "The vision service did not return usable text. The original remains available."
            _mark_discovery_failed(event, job, "invalid_vision_response", detail, retryable=False)
        except MALFORMED_INPUT:
            detail = "The original is not a readable structured UTF-8 CSV or Excel workbook"
            _mark_discovery_failed(event, job, "unreadable_original", detail, retryable=False)
        except SourceIntegrityError:
            detail = "Original integrity validation failed; ask an operator to verify storage"
            _mark_discovery_failed(event, job, "source_integrity_error", detail, retryable=True)
        except OSError:
            _mark_discovery_failed(event, job, "source_unavailable", standard_message, retryable=True)
        # Persist a bounded retry at this worker boundary without logging source data or SQL parameters.
        except Exception as error:  # noqa: BLE001
            exception_type = type(error).__name__
            detail = "Import discovery encountered an internal error; the original is retained"
            _mark_discovery_failed(event, job, "discovery_failed", detail, retryable=True)
        else:
            event.published_at = _now()

        if event.payload.get(WORKBOOK_LIMIT_RECOVERY_KEY) == "pending":
            event.payload = {**event.payload, WORKBOOK_LIMIT_RECOVERY_KEY: "consumed"}
        company_id, job_id = job.company_id, job.job_id
        error_code = job.error_code
        trace_id = event.payload.get("trace_id")
        stage_status = ("failed" if job.status == "failed" else "retrying") if error_code else "succeeded"
        _observe_import(
            db,
            company_id,
            job_id,
            "worker.completed" if stage_status == "succeeded" else f"worker.{stage_status}",
            stage_status,
            "import_discovery",
            operation_id=event.event_id,
            error_code=error_code,
        )
    event_type = "import.discovery_failed" if error_code else "import.discovery_completed"
    _log(event_type, start, company_id=company_id, job_id=job_id, trace_id=trace_id, error=exception_type or error_code)
    return True


def _finalize_job(db: Session, chunk: ImportChunk) -> None:
    job = db.scalar(
        select(ImportJob)
        .where(ImportJob.company_id == chunk.company_id, ImportJob.job_id == chunk.job_id)
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    if job is None or job.status != "running" or not job.discovery_complete:
        return
    # Session autoflush is disabled. Include this chunk's terminal state before
    # checking the other chunks under the job lock.
    db.flush()
    active_chunk = db.scalar(
        select(ImportChunk.chunk_id)
        .where(
            ImportChunk.company_id == job.company_id,
            ImportChunk.job_id == job.job_id,
            ImportChunk.state.in_(("pending", "leased")),
        )
        .limit(1)
    )
    if active_chunk is not None:
        return
    registered, active = db.execute(
        select(func.count(), func.count().filter(ImportItem.status.in_(ACTIVE_ITEM_STATES))).where(
            ImportItem.company_id == chunk.company_id,
            ImportItem.job_id == chunk.job_id,
        )
    ).one()
    if registered == job.expected_items and active == 0:
        job.status = "ready_for_review"
        job.finished_processing_at = _now()
        job.updated_at = job.finished_processing_at
        _observe_import(
            db,
            job.company_id,
            job.job_id,
            "worker.completed",
            "succeeded",
            "import_extraction",
            operation_id=job.job_id,
        )


def _fail_chunk(db: Session, chunk: ImportChunk) -> None:
    db.execute(
        update(ImportItem)
        .where(
            ImportItem.company_id == chunk.company_id,
            ImportItem.job_id == chunk.job_id,
            ImportItem.chunk_id == chunk.chunk_id,
            ImportItem.status.in_(ACTIVE_ITEM_STATES),
        )
        .values(
            status="failed_final",
            error_code="processing_attempts_exhausted",
            error_detail="Processing retry limit reached. The original is retained.",
            updated_at=_now(),
        )
    )
    chunk.state = "failed_final"
    chunk.lease_owner = None
    chunk.lease_expires_at = None
    chunk.updated_at = _now()
    _finalize_job(db, chunk)


def _claim_chunk(factory: sessionmaker[Session]) -> tuple[bool, ChunkLease | None]:
    with factory.begin() as db:
        chunk = db.scalar(
            select(ImportChunk)
            .join(
                ImportJob,
                and_(ImportJob.job_id == ImportChunk.job_id, ImportJob.company_id == ImportChunk.company_id),
            )
            .where(
                ImportJob.status == "running",
                ImportJob.discovery_complete,
                or_(
                    ImportChunk.state == "pending",
                    and_(
                        ImportChunk.state == "leased",
                        ImportChunk.lease_expires_at <= func.clock_timestamp(),
                    ),
                ),
            )
            .order_by(ImportChunk.updated_at, ImportChunk.chunk_id)
            .limit(1)
            .with_for_update(of=ImportChunk, skip_locked=True)
        )
        if chunk is None:
            return False, None
        if chunk.attempts >= chunk.max_attempts:
            _fail_chunk(db, chunk)
            return True, None
        chunk.state = "leased"
        chunk.attempts += 1
        chunk.lease_generation += 1
        chunk.lease_owner = f"{os.getpid()}-{uuid4()}"
        chunk.updated_at = _now()
        chunk.lease_expires_at = chunk.updated_at + LEASE_DURATION
        _observe_import(
            db,
            chunk.company_id,
            chunk.job_id,
            "worker.started",
            "running",
            "import_extraction",
            operation_id=chunk.job_id,
            once=True,
        )
        lease = ChunkLease(chunk.chunk_id, chunk.company_id, chunk.job_id, chunk.lease_generation, chunk.lease_owner)
        return True, lease


def _fenced_chunk(db: Session, lease: ChunkLease) -> ImportChunk | None:
    return db.scalar(
        select(ImportChunk)
        .where(
            ImportChunk.chunk_id == lease.chunk_id,
            ImportChunk.company_id == lease.company_id,
            ImportChunk.job_id == lease.job_id,
            ImportChunk.state == "leased",
            ImportChunk.lease_generation == lease.generation,
            ImportChunk.lease_owner == lease.owner,
            ImportChunk.lease_expires_at > func.clock_timestamp(),
        )
        .with_for_update()
    )


def _set_item_results(db: Session, lease: ChunkLease, item_ids: list[UUID], **values: Any) -> None:
    db.execute(
        update(ImportItem)
        .where(
            ImportItem.company_id == lease.company_id,
            ImportItem.job_id == lease.job_id,
            ImportItem.chunk_id == lease.chunk_id,
            ImportItem.status.in_(ACTIVE_ITEM_STATES),
            ImportItem.item_id.in_(item_ids),
        )
        .values(**values)
        .execution_options(synchronize_session=False)
    )


def _persist_checkpoint(
    db: Session,
    lease: ChunkLease,
    file_id: UUID,
    items: Sequence[tuple[UUID, dict[str, Any]]],
    now: datetime,
) -> tuple[list[UUID], dict[tuple[str, str], list[UUID]]]:
    drafts = []
    evidence_rows = []
    claims = []
    has_confidence = False
    succeeded = []
    failed: dict[tuple[str, str], list[UUID]] = defaultdict(list)
    for item_id, payload in items:
        if validation_error := payload.get("error"):
            failed[(payload.get("error_code", "invalid_row"), validation_error)].append(item_id)
            continue

        fields = payload["fields"]
        draft_id = uuid4()
        drafts.append(
            {
                "draft_id": draft_id,
                "company_id": lease.company_id,
                "import_item_id": item_id,
                "draft_payload": {field["field"]: field["value"] for field in fields if not field.get("review_only")},
            }
        )
        succeeded.append(item_id)
        for field in fields:
            evidence_id = uuid4()
            locator = field["locator"]
            if field.get("review_only"):
                locator = {**locator, "review_only": True, "review_issue_ids": field["review_issue_ids"]}
            evidence_rows.append(
                {
                    "evidence_id": evidence_id,
                    "company_id": lease.company_id,
                    "file_id": file_id,
                    "locator": locator,
                    "raw_text": field["raw_text"],
                    "extraction_method": field.get("extraction_method", "deterministic"),
                }
            )
            claim = {
                "claim_id": uuid4(),
                "company_id": lease.company_id,
                "draft_id": draft_id,
                "evidence_id": evidence_id,
                "attribute_path": field["field"],
                "proposed_value": field["value"],
            }
            if (confidence := field.get("confidence")) is not None:
                claim["confidence"] = confidence
                has_confidence = True
            claims.append(claim)

    if drafts:
        if has_confidence:
            for claim in claims:
                claim.setdefault("confidence", None)
        db.execute(insert(ProductDraft).values(drafts))
        if evidence_rows:
            db.execute(insert(SourceEvidence).values(evidence_rows))
            db.execute(insert(ExtractedClaim).values(claims))
        _set_item_results(db, lease, succeeded, status="succeeded", updated_at=now)
    for (code, detail), item_ids in failed.items():
        _set_item_results(
            db,
            lease,
            item_ids,
            status="failed_final",
            error_code=code,
            error_detail=detail,
            updated_at=now,
        )
    return succeeded, failed


def _process_checkpoint(factory: sessionmaker[Session], lease: ChunkLease, *, limit: int) -> bool:
    """Store one bounded batch atomically and return whether the lease has more work."""
    start = monotonic()
    with factory.begin() as db:
        chunk = _fenced_chunk(db, lease)
        if chunk is None:
            return False
        file_id = db.scalar(
            select(ImportJob.file_id).where(
                ImportJob.company_id == lease.company_id,
                ImportJob.job_id == lease.job_id,
                ImportJob.status == "running",
            )
        )
        if file_id is None:
            return False

        items = (
            db.execute(
                select(ImportItem.item_id, ImportItem.unit_payload)
                .where(
                    ImportItem.company_id == lease.company_id,
                    ImportItem.job_id == lease.job_id,
                    ImportItem.chunk_id == lease.chunk_id,
                    ImportItem.status.in_(ACTIVE_ITEM_STATES),
                )
                .order_by(ImportItem.unit_payload["sequence"].as_integer(), ImportItem.item_id)
                .limit(limit + 1)
                .with_for_update()
            )
            .tuples()
            .all()
        )
        more_items = len(items) > limit
        succeeded, failed = _persist_checkpoint(db, lease, file_id, items[:limit], _now())
        now = _now()
        chunk.updated_at = now
        if more_items:
            chunk.lease_expires_at = now + LEASE_DURATION
        else:
            chunk.state = "succeeded"
            chunk.lease_owner = None
            chunk.lease_expires_at = None
            _finalize_job(db, chunk)

    for item_id in succeeded:
        _log("import.item_succeeded", start, company_id=lease.company_id, job_id=lease.job_id, item_id=item_id)
    for (code, _), item_ids in failed.items():
        for item_id in item_ids:
            _log(
                "import.item_failed_final",
                start,
                company_id=lease.company_id,
                job_id=lease.job_id,
                item_id=item_id,
                error=code,
            )
    return more_items


def _defer_chunk(factory: sessionmaker[Session], lease: ChunkLease) -> None:
    with factory.begin() as db:
        chunk = _fenced_chunk(db, lease)
        if chunk is None:
            return
        if chunk.attempts >= chunk.max_attempts:
            _fail_chunk(db, chunk)
            return
        chunk.lease_owner = None
        chunk.updated_at = _now()
        chunk.lease_expires_at = chunk.updated_at + timedelta(seconds=2**chunk.attempts)
        _observe_import(
            db,
            chunk.company_id,
            chunk.job_id,
            "worker.retrying",
            "retrying",
            "import_extraction",
            operation_id=chunk.job_id,
            error_code="import_checkpoint_unavailable",
        )


def _run_import_once(factory: sessionmaker[Session], storage: LocalObjectStore) -> bool:
    """Process one discovery event or one fenced chunk. Return whether work was found."""
    if _discover_once(factory, storage):
        return True
    worked, lease = _claim_chunk(factory)
    if lease is not None:
        start = monotonic()
        try:
            while _process_checkpoint(factory, lease, limit=CHECKPOINT_SIZE):
                continue
        # Abort this checkpoint and defer the chunk, retaining earlier commits.
        except Exception as error:  # noqa: BLE001
            _defer_chunk(factory, lease)
            _log(
                "import.chunk_deferred",
                start,
                company_id=lease.company_id,
                job_id=lease.job_id,
                error=type(error).__name__,
            )
    return worked


def run_once(factory: sessionmaker[Session], storage: LocalObjectStore) -> bool:
    """Give import and agent queues a turn before the next worker poll."""
    import_worked = _run_import_once(factory, storage)
    return run_agent_once(factory, storage) or import_worked


def requeue_discovery(
    factory: sessionmaker[Session], company_id: UUID, job_id: UUID, *, workbook_limit_recovery: bool = False
) -> bool:
    """Operator recovery for failed storage/discovery runs, using the saved original."""
    with factory.begin() as db:
        result = reset_failed_discovery(db, company_id, job_id, workbook_limit_recovery=workbook_limit_recovery)
        if result is None:
            return False
        _, previous_error = result
        after = {"status": "pending"}
        if workbook_limit_recovery:
            after["recovery"] = "supplier_workbook_limit"
        db.add(
            AuditLog(
                company_id=company_id,
                actor_agent="import-worker",
                action="import.discovery_requeued",
                entity_type="import_job",
                entity_id=job_id,
                before_data={"status": "failed", "error_code": previous_error},
                after_data=after,
            )
        )
        return True


def main() -> int:
    parser = argparse.ArgumentParser(description="Process SpecSync import jobs")
    operation = parser.add_mutually_exclusive_group()
    operation.add_argument("--once", action="store_true", help="Drain currently available work and exit")
    operation.add_argument("--report-orphans", action="store_true", help="List aged unreferenced objects")
    operation.add_argument("--prune-orphans", action="store_true", help="Remove aged unreferenced objects")
    operation.add_argument("--retry-job", type=UUID, help="Retry a failed discovery job without reuploading")
    operation.add_argument(
        "--replay-unsupported-xlsx", type=UUID, help="Reprocess an XLSX batch with only unrecognized header errors"
    )
    parser.add_argument("--company-id", type=UUID)
    parser.add_argument(
        "--retry-supplier-workbook-limit",
        action="store_true",
        help="With --retry-job, allow one recovery attempt after fixing a supplier workbook parser limit",
    )
    args = parser.parse_args()
    if bool(args.company_id) != bool(args.retry_job or args.replay_unsupported_xlsx):
        parser.error("--company-id is required with --retry-job or --replay-unsupported-xlsx")
    if args.retry_supplier_workbook_limit and args.retry_job is None:
        parser.error("--retry-supplier-workbook-limit requires --retry-job and --company-id")

    logging.basicConfig(level=logging.INFO, format="%(message)s")
    engine = create_db_engine()
    factory = session_factory(engine)
    storage = LocalObjectStore(settings.storage_dir)
    try:
        if args.report_orphans or args.prune_orphans:
            cutoff = (_now() - timedelta(hours=24)).timestamp()
            for orphan in collect_orphans(factory, storage, cutoff_timestamp=cutoff, prune=args.prune_orphans):
                print(json.dumps(orphan))
            return 0
        if args.retry_job:
            requeued = requeue_discovery(
                factory, args.company_id, args.retry_job, workbook_limit_recovery=args.retry_supplier_workbook_limit
            )
            print(json.dumps({"job_id": str(args.retry_job), "requeued": requeued}))
            return 0 if requeued else 1
        if args.replay_unsupported_xlsx:
            with factory.begin() as db:
                replay = replay_unsupported_xlsx(db, args.company_id, args.replay_unsupported_xlsx)
            if replay is None:
                replay = {
                    "previous_job_id": str(args.replay_unsupported_xlsx),
                    "created": False,
                    "error": "No eligible XLSX batch with only unrecognized header errors was found",
                }
            print(json.dumps(replay))
            return 1 if "error" in replay else 0

        with gmail_polling(factory, run=not args.once):
            while True:
                start = monotonic()
                try:
                    if run_once(factory, storage):
                        continue
                except SQLAlchemyError as error:
                    _log("worker.database_unavailable", start, error=type(error).__name__)
                    if args.once:
                        return 1
                if args.once:
                    return 0
                sleep(1)
    except KeyboardInterrupt:
        return 0
    finally:
        engine.dispose()


if __name__ == "__main__":
    raise SystemExit(main())
