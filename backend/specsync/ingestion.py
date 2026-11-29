"""HTTP endpoints for durable import, batch review and authenticated original-file access."""

from collections.abc import Callable, Iterable
from datetime import UTC, datetime, timedelta
from hmac import compare_digest, digest
from itertools import batched
from typing import Annotated, Any, Literal
from uuid import UUID, uuid4

from fastapi import APIRouter, Depends, Query, Request
from fastapi.responses import FileResponse
from pydantic import BaseModel, Field
from sqlalchemy import and_, func, insert, literal_column, or_, select, true, tuple_
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session, aliased

from .auth import Actor, CurrentActor, active_member
from .common import ApiError, DbSession, IdempotencyKey, audit, idempotent
from .config import settings
from .disposition import DRAFT_ITEM_LINK
from .models import (
    IMPORT_ITEM_UNKNOWN_POSITION,
    AuditLog,
    ExtractedClaim,
    ImportChunk,
    ImportItem,
    ImportJob,
    OutboxEvent,
    ProductDraft,
    SourceEvidence,
    SourceFile,
    Supplier,
)
from .pagination import decode_cursor, encode_cursor, invalid_cursor
from .schemas import ReviewIssue
from .storage import LocalObjectStore, UploadSizeError, UploadTooLarge, is_storage_full, lock_upload, object_key
from .supplier_excel import LIMIT_CODE as SUPPLIER_WORKBOOK_LIMIT_ERROR
from .upload import (
    IMPORT_UPLOAD_OPENAPI,
    SOURCE_MEDIA_TYPES,
    ImportUpload,
    insufficient_storage,
    read_import_upload,
    too_large,
)

router = APIRouter(tags=["Import"])
IMPORT_EVENT = "import.requested"
WORKBOOK_LIMIT_RECOVERY_KEY = "supplier_workbook_limit_recovery"
UNSUPPORTED_XLSX_HEADER_ERROR = "supplier_header_unrecognized"
UNSUPPORTED_XLSX_REPLAY_ACTION = "import.unsupported_xlsx_replayed"
RETRIABLE_JOB_ERRORS = (
    "source_unavailable",
    "source_integrity_error",
    "discovery_failed",
    "vision_unavailable",
    "vision_temporarily_unavailable",
    "invalid_vision_response",
)
DOWNLOAD_TTL = timedelta(minutes=5)
REVIEWABLE_STATES = ("ready_for_review", "reviewing", "completed")
DRAFT_REVIEW_STATUSES = ("pending_review", "approved", "rejected", "superseded")
FAILED_REVIEW_ITEM = literal_column("import_items.status = 'failed_final'")
LIST_CLAIM_LIMIT = 25
MAX_SUMMARY_ERROR_CODES = 100
ReviewKind = Literal["all", "drafts", "exceptions"]
ReviewStatus = Literal["pending_review", "approved", "rejected", "superseded", "failed_final"]
DRAFT_REVIEW_COLUMNS = (
    ProductDraft,
    ImportItem.item_id,
    ImportItem.item_locator,
    ImportItem.review_position.label("review_position"),
    ImportItem.unit_payload["review_issues"].label("review_issues"),
)
ImportState = Literal["pending", "running", "ready_for_review", "reviewing", "completed", "failed", "cancelled"]


class ImportCreated(BaseModel):
    job_id: UUID
    file_id: UUID
    status: Literal["pending"]


class ImportStatus(BaseModel):
    job_id: UUID
    file_id: UUID
    status: str
    discovery_complete: bool
    expected_items: int | None
    registered_items: int
    succeeded_items: int
    failed_final_items: int
    active_items: int
    error_code: str | None
    error_detail: str | None
    can_retry: bool


class ImportHistoryItem(BaseModel):
    job_id: UUID
    file_id: UUID
    supplier_id: UUID | None
    original_filename: str
    content_type: str
    status: ImportState
    created_at: datetime
    updated_at: datetime
    expected_items: int | None
    error_code: str | None
    can_retry: bool


class ImportHistory(BaseModel):
    items: list[ImportHistoryItem]
    next_cursor: UUID | None


class ClaimReview(BaseModel):
    claim_id: UUID
    evidence_id: UUID
    attribute_path: str
    proposed_value: Any
    verification_status: str
    extraction_method: Literal["deterministic", "ocr", "vision_ai", "manual"]
    confidence: float | None
    locator: dict[str, Any]
    raw_text: str | None
    review_only: bool = False
    review_issue_ids: list[str] = Field(default_factory=list)


class DraftReview(BaseModel):
    draft_id: UUID
    item_id: UUID
    item_locator: str
    sequence: int | None
    status: str
    rejection_reason: str | None = None
    draft_payload: dict[str, Any]
    source_evidence_ids: list[UUID] = Field(default_factory=list)
    source_claim_ids: list[UUID] = Field(default_factory=list)
    claims: list[ClaimReview] = Field(default_factory=list)
    review_issues: list[ReviewIssue] = Field(default_factory=list)
    evidence_included: bool = True
    next_claim_cursor: str | None = None


class ImportException(BaseModel):
    item_id: UUID
    item_locator: str
    sequence: int | None
    reason: str
    error_code: str | None
    review_issues: list[ReviewIssue] = Field(default_factory=list)


class ImportReview(BaseModel):
    job_id: UUID
    drafts: list[DraftReview]
    exceptions: list[ImportException]
    next_cursor: str | None = None


class DraftStatusCounts(BaseModel):
    pending_review: int = 0
    approved: int = 0
    rejected: int = 0
    superseded: int = 0


class ExceptionCodeCount(BaseModel):
    error_code: str | None
    count: int


class ImportReviewSummary(BaseModel):
    job_id: UUID
    draft_count: int
    exception_count: int
    draft_status_counts: DraftStatusCounts
    exception_code_counts: list[ExceptionCodeCount]
    exception_code_counts_truncated: bool


class SourceDownload(BaseModel):
    url: str
    expires_at: datetime
    original_filename: str
    content_type: str
    byte_size: int


def _store() -> LocalObjectStore:
    return LocalObjectStore(settings.storage_dir)


@router.post(
    "/imports",
    status_code=202,
    response_model=ImportCreated,
    operation_id="createImport",
    openapi_extra=IMPORT_UPLOAD_OPENAPI,
    responses={
        413: {"description": "The upload exceeds the source or request size limit"},
        507: {"description": "The import volume has insufficient storage for the upload"},
    },
)
def create_import(
    request: Request,
    db: DbSession,
    actor: CurrentActor,
    key: IdempotencyKey,
    upload: Annotated[ImportUpload, Depends(read_import_upload)],
) -> dict[str, Any]:
    return persist_import_upload(request, db, actor, key, upload)


def persist_import_upload(
    request: Request,
    db: Session,
    actor: Actor,
    key: str,
    upload: ImportUpload,
    *,
    operation_scope: str = "imports.create",
    attach: Callable[[ImportJob], dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Commit the original, job and optional dependent work inside one idempotent operation."""
    if active_member(db, actor.company_id, actor.user_id) is None:
        raise ApiError(403, "membership_required", "Active company membership is required")
    filename, content_type, supplier_id = upload.filename, upload.content_type, upload.supplier_id
    store = _store()
    file_id = uuid4()
    storage_key = object_key(actor.company_id, file_id)
    job_id = uuid4()
    trace_id = getattr(request.state, "trace_id", str(job_id))
    try:
        lock_upload(db, storage_key)
        with store.stage(
            storage_key, upload.original, max_bytes=upload.max_bytes, byte_size=upload.byte_size
        ) as staged:
            # Release the request spool before the staged bytes are published.
            upload.original.close()
            request_payload = {
                "supplier_id": str(supplier_id) if supplier_id is not None else None,
                "filename": filename,
                "content_type": content_type,
                "sha256": staged.sha256,
            }
            if upload.goal is not None:
                request_payload["goal"] = upload.goal

            def persist() -> dict[str, Any]:
                if supplier_id is not None and not db.scalar(
                    select(Supplier.supplier_id).where(
                        Supplier.company_id == actor.company_id,
                        Supplier.supplier_id == supplier_id,
                    )
                ):
                    raise ApiError(404, "supplier_not_found", "Supplier was not found")
                store.publish(staged)
                db.add(
                    SourceFile(
                        file_id=file_id,
                        company_id=actor.company_id,
                        supplier_id=supplier_id,
                        original_filename=filename,
                        content_type=content_type,
                        byte_size=staged.size,
                        sha256=staged.sha256,
                        object_key=storage_key,
                        state="available",
                        available_at=datetime.now(UTC),
                        uploaded_by=actor.user_id,
                    )
                )
                db.flush()
                job = ImportJob(job_id=job_id, company_id=actor.company_id, file_id=file_id, created_by=actor.user_id)
                db.add(job)
                db.add(
                    OutboxEvent(
                        company_id=actor.company_id,
                        event_type=IMPORT_EVENT,
                        aggregate_id=job_id,
                        payload={"trace_id": trace_id},
                    )
                )
                response = {"job_id": str(job_id), "file_id": str(file_id), "status": "pending"}
                audit(db, actor, "import.created", "import_job", job_id, after=response, request_id=trace_id)
                if attach is None:
                    return response
                db.flush()
                return attach(job)

            response = idempotent(db, actor, operation_scope, key, request_payload, persist)
        db.commit()
    except UploadTooLarge:
        raise too_large(upload.max_bytes) from None
    except UploadSizeError as error:
        raise ApiError(422, "invalid_upload_size", str(error)) from None
    except (OSError, SQLAlchemyError) as error:
        db.rollback()
        if isinstance(error, OSError) and is_storage_full(error):
            raise insufficient_storage() from None
        raise ApiError(
            503, "import_persistence_unavailable", "The upload could not be confirmed. Retry with the same key."
        ) from None
    return response


def _job_for_tenant(db: Session, company_id: UUID, job_id: UUID) -> ImportJob:
    job = db.scalar(select(ImportJob).where(ImportJob.job_id == job_id, ImportJob.company_id == company_id))
    if job is None:
        raise ApiError(404, "import_not_found", "Import job was not found")
    return job


def register_import_units(db: Session, job: ImportJob, units: Iterable[dict], *, chunk_size: int = 100) -> None:
    """Register already verified source units for the same leased import processor."""
    total = 0
    for ordinal, rows in enumerate(batched(units, chunk_size), start=1):
        chunk = ImportChunk(company_id=job.company_id, job_id=job.job_id, chunk_key=f"rows:{ordinal}")
        db.add(chunk)
        db.flush()
        key = {"company_id": job.company_id, "job_id": job.job_id, "chunk_id": chunk.chunk_id}
        db.execute(insert(ImportItem), [{**key, **row} for row in rows])
        total += len(rows)
    job.discovery_complete = True
    job.expected_items = total
    job.status = "running"
    job.updated_at = datetime.now(UTC)
    job.error_code = None
    job.error_detail = None


def _can_retry(job: ImportJob, eligible_errors: tuple[str, ...] = RETRIABLE_JOB_ERRORS) -> bool:
    return (
        job.status == "failed"
        and job.error_code in eligible_errors
        and not job.discovery_complete
        and job.expected_items is None
    )


@router.get("/imports", response_model=ImportHistory, operation_id="listImports")
def list_imports(
    db: DbSession,
    actor: CurrentActor,
    limit: Annotated[int, Query(ge=1, le=100)] = 20,
    cursor: UUID | None = None,
    status: ImportState | None = None,
) -> ImportHistory:
    query = (
        select(ImportJob, SourceFile)
        .join(
            SourceFile,
            and_(SourceFile.company_id == ImportJob.company_id, SourceFile.file_id == ImportJob.file_id),
        )
        .where(ImportJob.company_id == actor.company_id)
    )
    if status is not None:
        query = query.where(ImportJob.status == status)
    if cursor is not None:
        anchor = db.execute(
            select(ImportJob.created_at, ImportJob.job_id).where(
                ImportJob.company_id == actor.company_id, ImportJob.job_id == cursor
            )
        ).one_or_none()
        if anchor is None:
            raise ApiError(422, "invalid_import_cursor", "Use a cursor returned by the import history")
        query = query.where(tuple_(ImportJob.created_at, ImportJob.job_id) < (anchor.created_at, anchor.job_id))
    rows = db.execute(query.order_by(ImportJob.created_at.desc(), ImportJob.job_id.desc()).limit(limit + 1)).all()
    items = [
        ImportHistoryItem(
            job_id=job.job_id,
            file_id=job.file_id,
            supplier_id=source.supplier_id,
            original_filename=source.original_filename,
            content_type=source.content_type,
            status=job.status,
            created_at=job.created_at,
            updated_at=job.updated_at,
            expected_items=job.expected_items,
            error_code=job.error_code,
            can_retry=_can_retry(job),
        )
        for job, source in rows[:limit]
    ]
    return ImportHistory(items=items, next_cursor=items[-1].job_id if len(rows) > limit else None)


def reset_failed_discovery(
    db: Session, company_id: UUID, job_id: UUID, *, workbook_limit_recovery: bool = False
) -> tuple[ImportJob, str] | None:
    """Reopen an eligible failed discovery on its existing outbox and original."""
    event = db.scalar(
        select(OutboxEvent)
        .where(
            OutboxEvent.company_id == company_id,
            OutboxEvent.aggregate_id == job_id,
            OutboxEvent.event_type == IMPORT_EVENT,
        )
        .order_by(OutboxEvent.created_at.desc(), OutboxEvent.event_id.desc())
        .limit(1)
        .with_for_update()
    )
    # Match the discovery worker's lock order to serialize manual and automatic recovery.
    if event is None or event.published_at is None:
        return None
    job = db.scalar(
        select(ImportJob)
        .where(ImportJob.company_id == company_id, ImportJob.job_id == job_id)
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    eligible_errors = (SUPPLIER_WORKBOOK_LIMIT_ERROR,) if workbook_limit_recovery else RETRIABLE_JOB_ERRORS
    if job is None or not _can_retry(job, eligible_errors):
        return None
    if workbook_limit_recovery and WORKBOOK_LIMIT_RECOVERY_KEY in event.payload:
        return None
    source_exists = db.scalar(
        select(SourceFile.file_id).where(
            SourceFile.company_id == company_id, SourceFile.file_id == job.file_id, SourceFile.state == "available"
        )
    )
    has_chunks_or_items = db.scalar(
        select(
            select(ImportChunk.chunk_id)
            .where(ImportChunk.company_id == company_id, ImportChunk.job_id == job_id)
            .exists()
            | select(ImportItem.item_id)
            .where(ImportItem.company_id == company_id, ImportItem.job_id == job_id)
            .exists()
        )
    )
    if source_exists is None or has_chunks_or_items:
        return None
    previous_error = job.error_code
    now = datetime.now(UTC)
    if workbook_limit_recovery:
        event.payload = {**event.payload, WORKBOOK_LIMIT_RECOVERY_KEY: "pending"}
    event.published_at = None
    event.delivery_attempts = 0
    event.available_at = now
    job.status = "pending"
    job.error_code = None
    job.error_detail = None
    job.updated_at = now
    job.finished_processing_at = None
    return job, previous_error


def replay_unsupported_xlsx(db: Session, company_id: UUID, previous_job_id: UUID) -> dict[str, Any] | None:
    """Queue one recovery import for an old, wholly unrecognized XLSX batch."""
    source = db.scalar(
        select(SourceFile)
        .join(ImportJob, and_(SourceFile.company_id == ImportJob.company_id, SourceFile.file_id == ImportJob.file_id))
        .where(
            ImportJob.company_id == company_id,
            ImportJob.job_id == previous_job_id,
            SourceFile.state == "available",
            SourceFile.content_type == SOURCE_MEDIA_TYPES[".xlsx"],
        )
        # Serialize replays of this original while allowing foreign-key checks on it.
        .with_for_update(of=SourceFile, key_share=True)
    )
    if source is None:
        return None
    job = db.scalar(
        select(ImportJob)
        .where(
            ImportJob.company_id == company_id,
            ImportJob.job_id == previous_job_id,
            ImportJob.file_id == source.file_id,
            ImportJob.status.in_(("ready_for_review", "completed")),
            ImportJob.discovery_complete.is_(True),
            ImportJob.expected_items > 0,
        )
        # Batch disposition also takes this lock before changing the job status.
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    if job is None:
        return None
    replay_id = db.scalar(
        select(AuditLog.after_data["job_id"].as_string()).where(
            AuditLog.company_id == company_id,
            AuditLog.entity_type == "import_job",
            AuditLog.entity_id == previous_job_id,
            AuditLog.action == UNSUPPORTED_XLSX_REPLAY_ACTION,
        )
    )
    response = {"previous_job_id": str(previous_job_id), "file_id": str(source.file_id)}
    if replay_id is not None:
        return {**response, "job_id": replay_id, "created": False}

    registered, unrecognized, drafts = db.execute(
        select(
            func.count(ImportItem.item_id),
            func.count().filter(
                ImportItem.status == "failed_final", ImportItem.error_code == UNSUPPORTED_XLSX_HEADER_ERROR
            ),
            func.count(ProductDraft.draft_id),
        )
        .select_from(ImportItem)
        .outerjoin(ProductDraft, DRAFT_ITEM_LINK)
        .where(ImportItem.company_id == company_id, ImportItem.job_id == previous_job_id)
    ).one()
    if drafts or not (registered == unrecognized == job.expected_items):
        return None

    active_replay = db.scalar(
        select(
            select(ImportJob.job_id)
            .where(
                ImportJob.company_id == company_id,
                ImportJob.file_id == source.file_id,
                ImportJob.job_id != previous_job_id,
                ImportJob.status.in_(("pending", "running", "ready_for_review", "reviewing")),
            )
            .exists()
        )
    )
    if active_replay:
        return None

    previous_status = job.status
    if previous_status == "ready_for_review":
        # All items already failed with a terminal parsing error. There are no draft decisions to settle.
        job.status = "completed"
        job.updated_at = datetime.now(UTC)
    job_id = uuid4()
    db.add(ImportJob(job_id=job_id, company_id=company_id, file_id=source.file_id, created_by=job.created_by))
    db.add(
        OutboxEvent(
            company_id=company_id,
            event_type=IMPORT_EVENT,
            aggregate_id=job_id,
            payload={"replayed_from_job_id": str(previous_job_id)},
        )
    )
    response["job_id"] = str(job_id)
    db.add(
        AuditLog(
            company_id=company_id,
            actor_agent="import-worker",
            action=UNSUPPORTED_XLSX_REPLAY_ACTION,
            entity_type="import_job",
            entity_id=previous_job_id,
            before_data={"status": previous_status, "error_code": UNSUPPORTED_XLSX_HEADER_ERROR},
            after_data={**response, "previous_job_status": job.status},
        )
    )
    return {**response, "created": True}


@router.post("/imports/{job_id}/retry", status_code=202, response_model=ImportCreated, operation_id="retryImport")
def retry_import(job_id: UUID, db: DbSession, actor: CurrentActor, key: IdempotencyKey) -> dict[str, Any]:
    def retry() -> dict[str, Any]:
        _job_for_tenant(db, actor.company_id, job_id)
        result = reset_failed_discovery(db, actor.company_id, job_id)
        if result is None:
            raise ApiError(409, "import_retry_conflict", "This import does not have an eligible failed discovery")
        job, previous_error = result
        response = {"job_id": job.job_id, "file_id": job.file_id, "status": "pending"}
        audit(
            db,
            actor,
            "import.discovery_requeued",
            "import_job",
            job.job_id,
            before={"status": "failed", "error_code": previous_error},
            after=response,
        )
        return response

    response = idempotent(db, actor, "imports.retry", key, {"job_id": job_id}, retry)
    db.commit()
    return response


@router.get("/imports/{job_id}", response_model=ImportStatus, operation_id="getImportJob")
def get_import(job_id: UUID, db: DbSession, actor: CurrentActor) -> ImportStatus:
    summary = db.execute(
        select(
            ImportJob,
            func.count(ImportItem.item_id),
            func.count().filter(ImportItem.status == "succeeded"),
            func.count().filter(ImportItem.status == "failed_final"),
            func.count().filter(ImportItem.status.in_(("pending", "processing"))),
        )
        .outerjoin(
            ImportItem,
            and_(ImportItem.company_id == ImportJob.company_id, ImportItem.job_id == ImportJob.job_id),
        )
        .where(ImportJob.company_id == actor.company_id, ImportJob.job_id == job_id)
        .group_by(ImportJob.job_id)
    ).one_or_none()
    if summary is None:
        raise ApiError(404, "import_not_found", "Import job was not found")
    job, registered, succeeded, failed, active = summary
    return ImportStatus(
        job_id=job.job_id,
        file_id=job.file_id,
        status=job.status,
        discovery_complete=job.discovery_complete,
        expected_items=job.expected_items,
        registered_items=registered,
        succeeded_items=succeeded,
        failed_final_items=failed,
        active_items=active,
        error_code=job.error_code,
        error_detail=job.error_detail,
        can_retry=_can_retry(job),
    )


def _review_job(db: Session, company_id: UUID, job_id: UUID) -> ImportJob:
    job = _job_for_tenant(db, company_id, job_id)
    if job.status not in REVIEWABLE_STATES:
        raise ApiError(409, "import_not_ready", "Import items must all reach a terminal state before review")
    return job


def _review_kind(kind: ReviewKind, status: ReviewStatus | None, error_code: str | None) -> ReviewKind:
    if status is None and error_code is None:
        return kind
    requested = "exceptions" if status == "failed_final" or error_code is not None else "drafts"
    if kind not in ("all", requested) or (error_code is not None and status in DRAFT_REVIEW_STATUSES):
        raise ApiError(
            422, "invalid_review_filter", "The review type, status, and error code must refer to the same records"
        )
    return requested


def _review_position(cursor: str | None, scope: tuple[str | None, ...], value_type: type):
    position = decode_cursor(cursor, scope)
    if position is None:
        return None
    if len(position) != 2 or type(position[0]) is not value_type:
        raise invalid_cursor()
    try:
        return position[0], UUID(position[1])
    except (TypeError, ValueError, AttributeError) as exc:
        raise invalid_cursor() from exc


def _claim_scope(company_id: UUID, job_id: UUID, draft_id: UUID) -> tuple[str, ...]:
    return ("draft-claims", str(company_id), str(job_id), str(draft_id))


def _source_sequence(value: int) -> int | None:
    return None if value == IMPORT_ITEM_UNKNOWN_POSITION else value


def _draft_view(row, *, evidence_included: bool = True) -> DraftReview:
    draft = row.ProductDraft
    return DraftReview(
        draft_id=draft.draft_id,
        item_id=row.item_id,
        item_locator=row.item_locator,
        sequence=_source_sequence(row.review_position),
        status=draft.status,
        rejection_reason=draft.rejection_reason,
        draft_payload=draft.draft_payload,
        review_issues=row.review_issues or [],
        evidence_included=evidence_included,
    )


def _claim_view(claim: ExtractedClaim, evidence: SourceEvidence) -> ClaimReview:
    return ClaimReview(
        claim_id=claim.claim_id,
        evidence_id=evidence.evidence_id,
        attribute_path=claim.attribute_path,
        proposed_value=claim.proposed_value,
        verification_status=claim.verification_status,
        extraction_method=evidence.extraction_method,
        confidence=claim.confidence,
        locator=evidence.locator,
        raw_text=evidence.raw_text,
        review_only=evidence.locator.get("review_only") is True,
        review_issue_ids=evidence.locator.get("review_issue_ids") or [],
    )


def _attach_claims(
    db: Session,
    company_id: UUID,
    job_id: UUID,
    drafts: dict[UUID, DraftReview],
    *,
    limit: int,
    position: tuple[str, UUID] | None = None,
) -> None:
    if not drafts:
        return
    claim_order = (ExtractedClaim.attribute_path, ExtractedClaim.claim_id)
    window = select(ExtractedClaim).where(
        ExtractedClaim.company_id == ProductDraft.company_id,
        ExtractedClaim.draft_id == ProductDraft.draft_id,
    )
    if position is not None:
        window = window.where(tuple_(*claim_order) > position)
    claim = aliased(
        ExtractedClaim,
        window.order_by(*claim_order).limit(limit + 1).correlate(ProductDraft).lateral("bounded_claims"),
    )
    rows = db.execute(
        select(ProductDraft.draft_id, claim, SourceEvidence)
        .select_from(ProductDraft)
        .join(claim, true())
        .join(
            SourceEvidence,
            and_(
                SourceEvidence.company_id == claim.company_id,
                SourceEvidence.evidence_id == claim.evidence_id,
            ),
        )
        .where(ProductDraft.company_id == company_id, ProductDraft.draft_id.in_(drafts))
        .order_by(ProductDraft.draft_id, claim.attribute_path, claim.claim_id)
    )
    for draft_id, item, evidence in rows:
        view = drafts[draft_id]
        if len(view.claims) == limit:
            last = view.claims[-1]
            view.next_claim_cursor = encode_cursor(
                _claim_scope(company_id, job_id, draft_id), (last.attribute_path, str(last.claim_id))
            )
            continue
        view.claims.append(_claim_view(item, evidence))
        view.source_evidence_ids.append(evidence.evidence_id)
        view.source_claim_ids.append(item.claim_id)


def _review_page(
    db: Session,
    company_id: UUID,
    job_id: UUID,
    kind: ReviewKind,
    status: ReviewStatus | None,
    error_code: str | None,
    position: tuple[int, UUID] | None,
    limit: int,
):
    query = (
        select(
            *DRAFT_REVIEW_COLUMNS,
            ImportItem.status,
            ImportItem.error_code,
            ImportItem.error_detail,
        )
        .select_from(ImportItem)
        .outerjoin(ProductDraft, DRAFT_ITEM_LINK)
        .where(ImportItem.company_id == company_id, ImportItem.job_id == job_id)
    )
    draft_item = and_(ImportItem.status == "succeeded", ProductDraft.draft_id.is_not(None))
    if kind == "drafts":
        query = query.where(draft_item)
        if status is not None:
            query = query.where(ProductDraft.status == status)
    elif kind == "exceptions":
        query = query.where(FAILED_REVIEW_ITEM)
        if error_code is not None:
            query = query.where(ImportItem.error_code == error_code)
    else:
        query = query.where(or_(draft_item, FAILED_REVIEW_ITEM))
    if position is not None:
        query = query.where(tuple_(ImportItem.review_position, ImportItem.item_id) > position)
    return db.execute(query.order_by(ImportItem.review_position, ImportItem.item_id).limit(limit + 1)).all()


@router.get("/imports/{job_id}/review", response_model=ImportReview, operation_id="getImportReview")
def get_import_review(
    job_id: UUID,
    db: DbSession,
    actor: CurrentActor,
    limit: Annotated[int, Query(ge=1, le=100)] = 25,
    cursor: Annotated[str | None, Query(max_length=1024)] = None,
    kind: ReviewKind = "all",
    status: ReviewStatus | None = None,
    error_code: Annotated[str | None, Query(min_length=1, max_length=100)] = None,
    include_evidence: bool = True,
) -> ImportReview:
    _review_job(db, actor.company_id, job_id)
    effective_kind = _review_kind(kind, status, error_code)
    scope = ("import-review", str(actor.company_id), str(job_id), effective_kind, status, error_code)
    position = _review_position(cursor, scope, int)
    rows = _review_page(db, actor.company_id, job_id, effective_kind, status, error_code, position, limit)
    drafts = {}
    exceptions = []
    for row in rows[:limit]:
        if row.status == "failed_final":
            exceptions.append(
                ImportException(
                    item_id=row.item_id,
                    item_locator=row.item_locator,
                    sequence=_source_sequence(row.review_position),
                    error_code=row.error_code,
                    reason=row.error_detail or "Item processing failed",
                    review_issues=row.review_issues or [],
                )
            )
        else:
            item = _draft_view(row, evidence_included=include_evidence)
            drafts[item.draft_id] = item
    if include_evidence:
        _attach_claims(db, actor.company_id, job_id, drafts, limit=LIST_CLAIM_LIMIT)
    next_cursor = None
    if len(rows) > limit:
        last = rows[limit - 1]
        next_cursor = encode_cursor(scope, (last.review_position, str(last.item_id)))
    return ImportReview(job_id=job_id, drafts=list(drafts.values()), exceptions=exceptions, next_cursor=next_cursor)


@router.get(
    "/imports/{job_id}/review/summary", response_model=ImportReviewSummary, operation_id="getImportReviewSummary"
)
def get_import_review_summary(job_id: UUID, db: DbSession, actor: CurrentActor) -> ImportReviewSummary:
    _review_job(db, actor.company_id, job_id)
    batch = (ImportItem.company_id == actor.company_id, ImportItem.job_id == job_id)
    statuses = dict(
        db.execute(
            select(ProductDraft.status, func.count())
            .select_from(ImportItem)
            .join(ProductDraft, DRAFT_ITEM_LINK)
            .where(*batch, ImportItem.status == "succeeded")
            .group_by(ProductDraft.status)
        ).all()
    )
    error_rows = db.execute(
        select(ImportItem.error_code, func.count().label("item_count"), func.sum(func.count()).over().label("total"))
        .where(*batch, FAILED_REVIEW_ITEM)
        .group_by(ImportItem.error_code)
        .order_by(func.count().desc(), ImportItem.error_code.asc().nulls_last())
        .limit(MAX_SUMMARY_ERROR_CODES + 1)
    ).all()
    return ImportReviewSummary(
        job_id=job_id,
        draft_count=sum(statuses.values()),
        exception_count=error_rows[0].total if error_rows else 0,
        draft_status_counts=DraftStatusCounts(**statuses),
        exception_code_counts=[
            ExceptionCodeCount(error_code=row.error_code, count=row.item_count)
            for row in error_rows[:MAX_SUMMARY_ERROR_CODES]
        ],
        exception_code_counts_truncated=len(error_rows) > MAX_SUMMARY_ERROR_CODES,
    )


@router.get("/imports/{job_id}/drafts/{draft_id}", response_model=DraftReview, operation_id="getImportDraft")
def get_import_draft(
    job_id: UUID,
    draft_id: UUID,
    db: DbSession,
    actor: CurrentActor,
    claim_limit: Annotated[int, Query(ge=1, le=200)] = 100,
    claim_cursor: Annotated[str | None, Query(max_length=1024)] = None,
) -> DraftReview:
    _review_job(db, actor.company_id, job_id)
    row = db.execute(
        select(*DRAFT_REVIEW_COLUMNS)
        .select_from(ImportItem)
        .join(ProductDraft, DRAFT_ITEM_LINK)
        .where(
            ImportItem.company_id == actor.company_id,
            ImportItem.job_id == job_id,
            ImportItem.status == "succeeded",
            ProductDraft.draft_id == draft_id,
        )
    ).one_or_none()
    if row is None:
        raise ApiError(404, "draft_not_found", "Product draft not found in this batch")
    position = _review_position(claim_cursor, _claim_scope(actor.company_id, job_id, draft_id), str)
    view = _draft_view(row)
    _attach_claims(db, actor.company_id, job_id, {draft_id: view}, limit=claim_limit, position=position)
    return view


def _source_for_tenant(db: Session, company_id: UUID, file_id: UUID) -> SourceFile:
    source = db.scalar(
        select(SourceFile).where(
            SourceFile.company_id == company_id,
            SourceFile.file_id == file_id,
            SourceFile.state == "available",
        )
    )
    if source is None:
        raise ApiError(404, "source_file_not_found", "Source file was not found")
    return source


def _download_signature(company_id: UUID, user_id: UUID, file_id: UUID, expires: int) -> str:
    value = f"specsync-original-download-v1:{company_id}:{user_id}:{file_id}:{expires}"
    return digest(settings.jwt_secret.encode(), value.encode(), "sha256").hex()


@router.get("/source-files/{file_id}/download", response_model=SourceDownload, operation_id="getSourceDownload")
def get_download_link(file_id: UUID, request: Request, db: DbSession, actor: CurrentActor) -> SourceDownload:
    source = _source_for_tenant(db, actor.company_id, file_id)
    expires = int((datetime.now(UTC) + DOWNLOAD_TTL).timestamp())
    signature = _download_signature(actor.company_id, actor.user_id, file_id, expires)
    url = request.url_for("download_source_content", file_id=file_id).include_query_params(
        expires=expires, signature=signature
    )
    return SourceDownload(
        url=str(url),
        expires_at=datetime.fromtimestamp(expires, UTC),
        original_filename=source.original_filename,
        content_type=source.content_type,
        byte_size=source.byte_size,
    )


@router.get("/source-files/{file_id}/content", name="download_source_content", include_in_schema=False)
def download_source_content(
    file_id: UUID,
    expires: int,
    signature: str,
    db: DbSession,
    actor: CurrentActor,
) -> FileResponse:
    now = int(datetime.now(UTC).timestamp())
    if (
        len(signature) != 64
        or not signature.isascii()
        or not now < expires <= now + int(DOWNLOAD_TTL.total_seconds())
        or not compare_digest(signature, _download_signature(actor.company_id, actor.user_id, file_id, expires))
    ):
        raise ApiError(403, "invalid_download_link", "Request a fresh authorized download link")
    source = _source_for_tenant(db, actor.company_id, file_id)
    path = _store().original_path(source.object_key)
    if not path.is_file():
        raise ApiError(503, "source_storage_unavailable", "The original file is temporarily unavailable")
    return FileResponse(
        path,
        filename=source.original_filename,
        media_type=source.content_type,
        headers={
            "Cache-Control": "private, no-store",
            "ETag": f'"{source.sha256}"',
            "X-Content-Type-Options": "nosniff",
        },
    )
