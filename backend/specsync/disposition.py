"""Resolve imported drafts and close batches after their last review decision."""

from datetime import UTC, datetime
from typing import Literal
from uuid import UUID

from fastapi import APIRouter
from pydantic import BaseModel
from sqlalchemy import and_, func, select
from sqlalchemy.orm import Session

from .auth import Actor, CurrentActor
from .common import ApiError, DbSession, IdempotencyKey, audit, idempotent
from .models import ImportItem, ImportJob, ProductDraft
from .schemas import RejectInput

router = APIRouter(tags=["Import"])
OPEN_REVIEW_STATES = {"ready_for_review", "reviewing"}

DRAFT_ITEM_LINK = and_(
    ProductDraft.company_id == ImportItem.company_id,
    ProductDraft.import_item_id == ImportItem.item_id,
)


class DraftDisposition(BaseModel):
    job_id: UUID
    draft_id: UUID
    status: Literal["rejected"]
    rejection_reason: str
    batch_status: Literal["reviewing", "completed"]


class BatchDisposition(BaseModel):
    job_id: UUID
    status: Literal["completed"]
    approved_drafts: int
    rejected_drafts: int
    superseded_drafts: int
    failed_final_items: int


def get_review_job(db: Session, company_id: UUID, job_id: UUID) -> ImportJob:
    job = db.scalar(
        select(ImportJob).where(ImportJob.company_id == company_id, ImportJob.job_id == job_id).with_for_update()
    )
    if job is None:
        raise ApiError(404, "import_not_found", "Import job was not found")
    return job


def require_open_review(job: ImportJob) -> None:
    if job.status not in OPEN_REVIEW_STATES:
        raise ApiError(409, "batch_not_ready", "The batch must be open for review")


def require_owner(actor: Actor) -> None:
    if actor.role != "owner":
        raise ApiError(403, "batch_disposition_forbidden", "Company owner permission is required")


def batch_items(job: ImportJob):
    return (
        ImportItem.company_id == job.company_id,
        ImportItem.job_id == job.job_id,
    )


def complete_batch(db: Session, actor: Actor, job: ImportJob) -> dict:
    registered, succeeded, failed, approved, rejected, superseded, pending = db.execute(
        select(
            func.count(ImportItem.item_id),
            func.count().filter(ImportItem.status == "succeeded"),
            func.count().filter(ImportItem.status == "failed_final"),
            func.count().filter(ProductDraft.status == "approved"),
            func.count().filter(ProductDraft.status == "rejected"),
            func.count().filter(ProductDraft.status == "superseded"),
            func.count().filter(ProductDraft.status == "pending_review"),
        )
        .select_from(ImportItem)
        .outerjoin(ProductDraft, DRAFT_ITEM_LINK)
        .where(*batch_items(job))
    ).one()
    if not job.discovery_complete or registered != job.expected_items or registered != succeeded + failed:
        raise ApiError(409, "batch_not_ready", "All registered import items must reach a terminal state")
    if pending or succeeded != approved + rejected + superseded:
        raise ApiError(
            409,
            "drafts_pending",
            "All successful import items need a final review decision",
            {"pending_drafts": pending, "unresolved_items": succeeded - approved - rejected - superseded},
        )
    result = {
        "job_id": job.job_id,
        "status": "completed",
        "approved_drafts": approved,
        "rejected_drafts": rejected,
        "superseded_drafts": superseded,
        "failed_final_items": failed,
    }
    if job.status != "completed":
        before = {"status": job.status}
        job.status = "completed"
        job.updated_at = datetime.now(UTC)
        audit(db, actor, "import.completed", "import_job", job.job_id, before=before, after=result)
    return result


def settle_draft(
    db: Session,
    actor: Actor,
    draft: ProductDraft,
    job: ImportJob | None,
    status: Literal["approved", "rejected"],
    *,
    rejection_reason: str | None = None,
) -> None:
    # Callers hold the draft lock and then the job lock. Batch closure holds only the job lock.
    draft.status = status
    draft.rejection_reason = rejection_reason
    if job is None:
        return
    db.flush()
    remaining = db.scalar(
        select(ProductDraft.draft_id)
        .join(ImportItem, DRAFT_ITEM_LINK)
        .where(*batch_items(job), ProductDraft.status == "pending_review")
        .limit(1)
    )
    if remaining is not None:
        job.status = "reviewing"
        job.updated_at = datetime.now(UTC)
    else:
        complete_batch(db, actor, job)


@router.post(
    "/imports/{job_id}/drafts/{draft_id}/reject",
    response_model=DraftDisposition,
    operation_id="rejectImportDraft",
)
def reject_import_draft(
    job_id: UUID, draft_id: UUID, body: RejectInput, db: DbSession, actor: CurrentActor, key: IdempotencyKey
) -> dict:
    def reject() -> dict:
        draft = db.scalar(
            select(ProductDraft)
            .join(ImportItem, DRAFT_ITEM_LINK)
            .where(
                ProductDraft.company_id == actor.company_id,
                ProductDraft.draft_id == draft_id,
                ImportItem.job_id == job_id,
            )
            .with_for_update(of=ProductDraft)
        )
        if draft is None:
            raise ApiError(404, "draft_not_found", "Product draft not found in this batch")
        require_owner(actor)
        if draft.status != "pending_review":
            raise ApiError(409, "draft_already_reviewed", "The draft has already been resolved")
        job = get_review_job(db, actor.company_id, job_id)
        require_open_review(job)
        settle_draft(db, actor, draft, job, "rejected", rejection_reason=body.reason)
        result = {
            "job_id": job_id,
            "draft_id": draft_id,
            "status": draft.status,
            "rejection_reason": draft.rejection_reason,
            "batch_status": job.status,
        }
        audit(db, actor, "draft.rejected", "product_draft", draft_id, before={"status": "pending_review"}, after=result)
        return result

    payload = {"job_id": job_id, "draft_id": draft_id, "reason": body.reason}
    result = idempotent(db, actor, "import.draft.reject", key, payload, reject)
    db.commit()
    return result


@router.post("/imports/{job_id}/complete", response_model=BatchDisposition, operation_id="completeImport")
def close_import(job_id: UUID, db: DbSession, actor: CurrentActor, key: IdempotencyKey) -> dict:
    def close() -> dict:
        job = get_review_job(db, actor.company_id, job_id)
        require_owner(actor)
        if job.status != "completed":
            require_open_review(job)
        return complete_batch(db, actor, job)

    result = idempotent(db, actor, "import.complete", key, {"job_id": job_id}, close)
    db.commit()
    return result
