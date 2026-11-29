from datetime import datetime
from uuid import UUID

from fastapi import APIRouter
from pydantic import BaseModel
from sqlalchemy import and_, func, or_, select

from .auth import CurrentActor
from .common import DbSession
from .models import AppUser, AuditLog, ImportItem, ImportJob, Product, ProductDraft, SourceFile, Supplier

router = APIRouter(tags=["Workspace"])


class RecentImport(BaseModel):
    job_id: UUID
    original_filename: str
    status: str
    created_at: datetime
    expected_items: int | None


class RecentActivity(BaseModel):
    audit_id: UUID
    action: str
    entity_type: str
    entity_id: UUID | None
    actor_name: str | None
    occurred_at: datetime


class Overview(BaseModel):
    product_count: int
    supplier_count: int
    pending_draft_count: int
    exception_job_count: int
    recent_imports: list[RecentImport]
    recent_activity: list[RecentActivity]


@router.get("/dashboard", response_model=Overview, operation_id="getWorkspaceOverview")
def overview(db: DbSession, actor: CurrentActor) -> dict:
    company = actor.company_id
    failed_items = select(ImportItem.item_id).where(
        ImportItem.company_id == company, ImportItem.job_id == ImportJob.job_id, ImportItem.status == "failed_final"
    )
    counts = (
        db.execute(
            select(
                select(func.count())
                .where(Product.company_id == company, Product.deleted_at.is_(None))
                .scalar_subquery()
                .label("product_count"),
                select(func.count()).where(Supplier.company_id == company).scalar_subquery().label("supplier_count"),
                select(func.count())
                .where(ProductDraft.company_id == company, ProductDraft.status == "pending_review")
                .scalar_subquery()
                .label("pending_draft_count"),
                select(func.count())
                .where(ImportJob.company_id == company, or_(ImportJob.status == "failed", failed_items.exists()))
                .scalar_subquery()
                .label("exception_job_count"),
            )
        )
        .mappings()
        .one()
    )
    imports = db.execute(
        select(
            ImportJob.job_id,
            SourceFile.original_filename,
            ImportJob.status,
            ImportJob.created_at,
            ImportJob.expected_items,
        )
        .join(SourceFile, and_(SourceFile.company_id == ImportJob.company_id, SourceFile.file_id == ImportJob.file_id))
        .where(ImportJob.company_id == company)
        .order_by(ImportJob.created_at.desc(), ImportJob.job_id.desc())
        .limit(6)
    ).mappings()
    activity = db.execute(
        select(
            AuditLog.audit_id,
            AuditLog.action,
            AuditLog.entity_type,
            AuditLog.entity_id,
            AppUser.display_name.label("actor_name"),
            AuditLog.occurred_at,
        )
        .outerjoin(AppUser, AppUser.user_id == AuditLog.actor_user_id)
        .where(AuditLog.company_id == company, AuditLog.entity_type.in_(("product", "changeset", "supplier")))
        .order_by(AuditLog.occurred_at.desc(), AuditLog.audit_id.desc())
        .limit(8)
    ).mappings()
    return {**counts, "recent_imports": list(imports), "recent_activity": list(activity)}
