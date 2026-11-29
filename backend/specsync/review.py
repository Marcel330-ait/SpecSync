import json
from dataclasses import dataclass
from datetime import UTC, datetime
from hashlib import sha256
from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Query
from fastapi.encoders import jsonable_encoder
from pydantic import TypeAdapter, ValidationError
from sqlalchemy import and_, func, literal, or_, select, tuple_, update
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Session

from .auth import Actor, CurrentActor, require_publish
from .catalog import (
    get_product,
    normalize_supplier_code,
    product_detail,
    product_version,
    revise_product,
    variant_detail,
)
from .common import ApiError, DbSession, IdempotencyKey, audit, idempotent
from .disposition import DRAFT_ITEM_LINK, require_open_review, settle_draft
from .ingestion import _job_for_tenant
from .models import (
    SKU,
    Category,
    ChangeSet,
    ExtractedClaim,
    ImportItem,
    ImportJob,
    Product,
    ProductDraft,
    ProductVariant,
    ProductVersion,
    PublishedClaimLink,
    SourceEvidence,
    Supplier,
    SupplierIdentifier,
    VariantVersion,
)
from .pagination import decode_cursor, encode_cursor, invalid_cursor
from .schemas import (
    MAX_REVIEW_ISSUES,
    PRODUCT_FIELDS,
    VARIANT_FIELDS,
    ApprovalInput,
    ChangeHistory,
    ChangeOperation,
    ChangeProposal,
    ChangeState,
    ChangeView,
    PublishView,
    RejectInput,
    ReviewDecision,
    ReviewIssue,
    validated_operations,
)

router = APIRouter(tags=["ChangeSets"])
REVIEW_ISSUES = TypeAdapter(list[ReviewIssue])
REVIEW_DECISIONS = TypeAdapter(list[ReviewDecision])


@dataclass
class ReviewContext:
    proposal: ChangeProposal
    operations: dict
    product: Product | None
    variant: ProductVariant | None
    categories: set[UUID | None]
    claims: dict[UUID, ExtractedClaim]
    draft: ProductDraft | None
    job: ImportJob | None
    review_issues: list[ReviewIssue]
    review_only_claims: dict[UUID, frozenset[str]]


def get_change(db: Session, company_id: UUID, change_id: UUID, *, lock=False) -> ChangeSet:
    query = select(ChangeSet).where(ChangeSet.company_id == company_id, ChangeSet.change_set_id == change_id)
    change = db.scalar(query.with_for_update() if lock else query)
    if change is None:
        raise ApiError(404, "changeset_not_found", "Change set not found")
    return change


def change_body(change: ChangeSet) -> ChangeProposal:
    return ChangeProposal(
        change_kind=change.change_kind,
        product_id=change.product_id,
        variant_id=change.variant_id,
        draft_id=change.draft_id,
        expected_product_revision=change.expected_product_revision,
        expected_variant_revision=change.expected_variant_revision,
        operations=change.operations,
    )


def change_view(change: ChangeSet, *, job_id: UUID | None = None, published_product_id: UUID | None = None) -> dict:
    return {
        **change_body(change).model_dump(),
        "change_set_id": change.change_set_id,
        "job_id": job_id,
        "published_product_id": published_product_id,
        "created_at": change.created_at,
        "published_at": change.published_at,
        "status": change.status,
        "approved_at": change.approved_at,
        "rejection_reason": change.rejection_reason,
        "review_decisions": change.review_decisions,
    }


def load_draft(
    db: Session, company_id: UUID, draft_id: UUID | None
) -> tuple[ProductDraft | None, ImportJob | None, list[ReviewIssue]]:
    if draft_id is None:
        return None, None, []
    draft = db.scalar(
        select(ProductDraft)
        .where(ProductDraft.company_id == company_id, ProductDraft.draft_id == draft_id)
        .with_for_update()
    )
    if draft is None:
        raise ApiError(404, "draft_not_found", "Product draft not found")
    if draft.status != "pending_review":
        raise ApiError(409, "draft_already_reviewed", "The draft has already been resolved")
    if draft.import_item_id is None:
        return draft, None, []
    row = db.execute(
        select(ImportJob, ImportItem.unit_payload)
        .join(ImportItem, (ImportJob.company_id == ImportItem.company_id) & (ImportJob.job_id == ImportItem.job_id))
        .where(ImportItem.company_id == company_id, ImportItem.item_id == draft.import_item_id)
        .with_for_update(of=(ImportJob, ImportItem))
    ).one_or_none()
    if row is None:
        raise ApiError(409, "batch_not_ready", "The import batch could not be opened for review")
    job, unit_payload = row
    require_open_review(job)
    try:
        issues = REVIEW_ISSUES.validate_python(unit_payload.get("review_issues", []))
    except ValidationError as exc:
        raise ApiError(409, "review_issue_data_invalid", "This draft has invalid source issue data") from exc
    if len(issues) > MAX_REVIEW_ISSUES or len({issue.issue_id for issue in issues}) != len(issues):
        raise ApiError(409, "review_issue_data_invalid", "This draft has invalid source issue data")
    return draft, job, sorted(issues, key=lambda issue: issue.issue_id)


def linked_review_issues(locator: dict) -> frozenset[str]:
    issue_ids = locator.get("review_issue_ids")
    return (
        frozenset(value for value in issue_ids if isinstance(value, str))
        if isinstance(issue_ids, list)
        else frozenset()
    )


def same_json_value(first, second) -> bool:
    return json.dumps(first, sort_keys=True) == json.dumps(second, sort_keys=True)


def load_claims(
    db: Session, company_id: UUID, proposal: ChangeProposal, operations: dict, file_id: UUID | None
) -> tuple[dict[UUID, ExtractedClaim], dict[UUID, frozenset[str]]]:
    claim_ids = {claim_id for op in proposal.operations for claim_id in op.source_claim_ids}
    if not claim_ids:
        if proposal.draft_id is not None and operations.get("material_details"):
            raise ApiError(422, "material_evidence_required", "Imported material requires explicit source evidence")
        return {}, {}
    if proposal.draft_id is None:
        raise ApiError(422, "claim_draft_required", "Include the originating draft to cite an extraction claim")
    evidence_claims = db.execute(
        select(ExtractedClaim, SourceEvidence)
        .join(
            SourceEvidence,
            (SourceEvidence.company_id == ExtractedClaim.company_id)
            & (SourceEvidence.evidence_id == ExtractedClaim.evidence_id),
        )
        .where(
            ExtractedClaim.company_id == company_id,
            ExtractedClaim.draft_id == proposal.draft_id,
            ExtractedClaim.claim_id.in_(claim_ids),
        )
        .with_for_update(of=ExtractedClaim)
    ).all()
    claims = {claim.claim_id: claim for claim, _ in evidence_claims}
    vision_claim_ids = {
        claim.claim_id for claim, evidence in evidence_claims if evidence.extraction_method == "vision_ai"
    }
    review_only_claims = {}
    for claim, evidence in evidence_claims:
        if evidence.locator.get("review_only") is True:
            review_only_claims[claim.claim_id] = (
                linked_review_issues(evidence.locator) if file_id == evidence.file_id else frozenset()
            )
    for op in proposal.operations:
        if op.field_path == "material_details" and op.new_value and not op.source_claim_ids:
            raise ApiError(422, "material_evidence_required", "Imported material requires explicit source evidence")
        for claim_id in op.source_claim_ids:
            claim = claims.get(claim_id)
            if op.field_path == "material_details" and claim_id in vision_claim_ids:
                raise ApiError(422, "material_evidence_required", "Model-only transcription cannot verify composition")
            if (
                claim is None
                or claim.attribute_path != op.field_path
                or claim.verification_status in {"rejected", "conflicting"}
                or not same_json_value(claim.proposed_value, op.new_value)
            ):
                raise ApiError(422, "claim_mismatch", "The cited claim does not support this field and value")
    return claims, review_only_claims


def resolve_change(db: Session, company_id: UUID, proposal: ChangeProposal) -> ReviewContext:
    operations = validated_operations(proposal)
    product = None
    variant = None
    if proposal.product_id is not None:
        product = get_product(db, company_id, proposal.product_id, lock=True)
        if product.revision != proposal.expected_product_revision:
            raise ApiError(409, "revision_conflict", "The product revision has changed")
    if proposal.variant_id is not None:
        variant = db.scalar(
            select(ProductVariant)
            .where(
                ProductVariant.company_id == company_id,
                ProductVariant.product_id == proposal.product_id,
                ProductVariant.variant_id == proposal.variant_id,
                ProductVariant.deleted_at.is_(None),
            )
            .with_for_update()
        )
        if variant is None:
            raise ApiError(404, "variant_not_found", "Product variant not found")
        if variant.revision != proposal.expected_variant_revision:
            raise ApiError(409, "revision_conflict", "The variant revision has changed")
    current_category = product.category_id if product else None
    target_category = operations.get("category_id", current_category)
    if target_category is not None and not db.scalar(
        select(Category.category_id)
        .where(Category.company_id == company_id, Category.category_id == target_category)
        .with_for_update(read=True)
    ):
        raise ApiError(422, "invalid_category", "The category is not in this company")
    categories = {current_category, target_category} if product else {target_category}
    code = operations.get("supplier_identifier")
    if code and not db.scalar(
        select(Supplier.supplier_id)
        .where(Supplier.company_id == company_id, Supplier.supplier_id == code.supplier_id)
        .with_for_update(read=True)
    ):
        raise ApiError(422, "invalid_supplier", "The supplier is not in this company")
    draft, job, review_issues = load_draft(db, company_id, proposal.draft_id)
    claims, review_only_claims = load_claims(db, company_id, proposal, operations, job.file_id if job else None)
    return ReviewContext(
        proposal, operations, product, variant, categories, claims, draft, job, review_issues, review_only_claims
    )


def create_change_proposal(body: ChangeProposal, db: Session, actor: Actor, key: str) -> dict:
    payload = body.model_dump(mode="json")

    def propose() -> dict:
        context = resolve_change(db, actor.company_id, body)
        change = ChangeSet(
            company_id=actor.company_id,
            requested_by=actor.user_id,
            **body.model_dump(exclude={"operations"}),
            operations=payload["operations"],
        )
        db.add(change)
        if context.job is not None:
            context.job.status = "reviewing"
            context.job.updated_at = datetime.now(UTC)
        db.flush()
        view = change_view(change, job_id=context.job.job_id if context.job else None)
        audit(db, actor, "changeset.proposed", "changeset", change.change_set_id, after=view)
        return view

    return idempotent(db, actor, "changeset.propose", key, payload, propose)


@router.post("/changesets", status_code=201, response_model=ChangeView, operation_id="proposeChangeSet")
def propose_change(body: ChangeProposal, db: DbSession, actor: CurrentActor, key: IdempotencyKey) -> dict:
    result = create_change_proposal(body, db, actor, key)
    db.commit()
    return result


def changes_with_history():
    return (
        select(ChangeSet, ImportItem.job_id, ProductVersion.product_id)
        .select_from(ChangeSet)
        .outerjoin(
            ProductDraft,
            and_(ProductDraft.company_id == ChangeSet.company_id, ProductDraft.draft_id == ChangeSet.draft_id),
        )
        .outerjoin(ImportItem, DRAFT_ITEM_LINK)
        .outerjoin(
            ProductVersion,
            and_(
                ProductVersion.company_id == ChangeSet.company_id,
                ProductVersion.change_set_id == ChangeSet.change_set_id,
                ChangeSet.status == "published",
            ),
        )
    )


def change_position(cursor: str | None, scope: tuple[str | None, ...]) -> tuple[datetime, UUID] | None:
    value = decode_cursor(cursor, scope)
    if value is None:
        return None
    if len(value) != 2 or not all(isinstance(part, str) for part in value):
        raise invalid_cursor()
    try:
        created_at = datetime.fromisoformat(value[0])
        if created_at.tzinfo is None:
            raise ValueError
        return created_at, UUID(value[1])
    except ValueError as exc:
        raise invalid_cursor() from exc


@router.get("/changesets", response_model=ChangeHistory, operation_id="listChangeSets")
def list_changes(
    db: DbSession,
    actor: CurrentActor,
    job_id: UUID | None = None,
    status: ChangeState | None = None,
    limit: Annotated[int, Query(ge=1, le=100)] = 25,
    cursor: Annotated[str | None, Query(max_length=1024)] = None,
) -> ChangeHistory:
    scope = ("changesets", str(actor.company_id), str(job_id) if job_id else None, status)
    query = changes_with_history().where(ChangeSet.company_id == actor.company_id)
    if job_id is not None:
        _job_for_tenant(db, actor.company_id, job_id)
        query = query.where(ImportItem.job_id == job_id)
    if status is not None:
        query = query.where(ChangeSet.status == status)
    if (position := change_position(cursor, scope)) is not None:
        query = query.where(tuple_(ChangeSet.created_at, ChangeSet.change_set_id) < position)
    rows = db.execute(
        query.order_by(ChangeSet.created_at.desc(), ChangeSet.change_set_id.desc()).limit(limit + 1)
    ).all()
    next_cursor = None
    if len(rows) > limit:
        last = rows[limit - 1][0]
        next_cursor = encode_cursor(scope, (last.created_at.isoformat(), str(last.change_set_id)))
    return ChangeHistory(
        items=[
            ChangeView(**change_view(change, job_id=origin, published_product_id=product_id))
            for change, origin, product_id in rows[:limit]
        ],
        next_cursor=next_cursor,
    )


@router.get("/changesets/{change_set_id}", response_model=ChangeView, operation_id="getChangeSet")
def read_change(change_set_id: UUID, db: DbSession, actor: CurrentActor) -> dict:
    row = db.execute(
        changes_with_history().where(ChangeSet.company_id == actor.company_id, ChangeSet.change_set_id == change_set_id)
    ).one_or_none()
    if row is None:
        raise ApiError(404, "changeset_not_found", "Change set not found")
    change, job_id, product_id = row
    return change_view(change, job_id=job_id, published_product_id=product_id)


def review_issue_digest(issues: list[ReviewIssue]) -> str | None:
    if not issues:
        return None
    snapshot = [issue.model_dump(mode="json") for issue in issues]
    return sha256(json.dumps(snapshot, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def require_literal_citations(
    db: Session,
    context: ReviewContext,
    uncited: dict[str, ChangeOperation],
    confirmed: dict[str, set[str]],
) -> None:
    if not uncited or context.draft is None or context.job is None:
        return
    exact_values = [
        (ExtractedClaim.attribute_path == field)
        & (ExtractedClaim.proposed_value == literal(operation.new_value, type_=JSONB))
        for field, operation in uncited.items()
    ]
    observed = db.execute(
        select(ExtractedClaim.attribute_path, ExtractedClaim.proposed_value, SourceEvidence.locator)
        .join(
            SourceEvidence,
            (SourceEvidence.company_id == ExtractedClaim.company_id)
            & (SourceEvidence.evidence_id == ExtractedClaim.evidence_id),
        )
        .where(
            ExtractedClaim.company_id == context.draft.company_id,
            ExtractedClaim.draft_id == context.draft.draft_id,
            ExtractedClaim.verification_status.not_in(("rejected", "conflicting")),
            SourceEvidence.file_id == context.job.file_id,
            SourceEvidence.extraction_method.in_(("deterministic", "ocr", "manual")),
            func.length(func.btrim(SourceEvidence.raw_text)) > 0,
            or_(*exact_values),
        )
    )
    for field, proposed_value, locator in observed:
        if locator.get("review_only") is True and not linked_review_issues(locator).intersection(confirmed[field]):
            continue
        if same_json_value(proposed_value, uncited[field].new_value):
            raise ApiError(
                422,
                "review_source_claim_required",
                "Cite the eligible source claim when choosing an exact extracted value",
                {"field": field},
            )


def validate_review_decisions(db: Session, context: ReviewContext, decisions: list[ReviewDecision]) -> None:
    issues = {issue.issue_id: issue for issue in context.review_issues}
    by_id = {decision.issue_id: decision for decision in decisions}
    if len(by_id) != len(decisions) or by_id.keys() - issues.keys():
        raise ApiError(422, "invalid_review_decisions", "Supply at most one decision for each known issue")
    if missing := issues.keys() - by_id.keys():
        raise ApiError(
            409, "review_decisions_required", "Resolve every outstanding draft issue", {"issue_ids": sorted(missing)}
        )

    operations = {operation.field_path: operation for operation in context.proposal.operations}
    confirmed: dict[str, set[str]] = {}
    uncited = {}
    for issue_id, issue in issues.items():
        decision = by_id[issue_id]
        operation = operations.get(issue.field_path)
        details = {"issue_id": issue_id, "field": issue.field_path}
        if issue.field_path is None and decision.disposition == "acknowledge":
            continue
        if issue.field_path is not None and decision.disposition == "leave_unknown" and operation is None:
            continue
        if decision.disposition != "confirm_proposed_value" or operation is None or operation.new_value is None:
            raise ApiError(
                422, "invalid_review_disposition", "The decision does not match the proposed operations", details
            )
        if issue.field_path == "material_details" and (not operation.source_claim_ids or not operation.new_value):
            raise ApiError(
                422, "material_evidence_required", "A composition correction requires exact source evidence", details
            )
        if not operation.source_claim_ids:
            if not decision.note:
                raise ApiError(
                    422,
                    "review_note_required",
                    "Explain the manual correction when it has no exact source citation",
                    details,
                )
            uncited[operation.field_path] = operation
        confirmed.setdefault(operation.field_path, set()).add(issue_id)

    require_literal_citations(db, context, uncited, confirmed)
    for operation in context.proposal.operations:
        for claim_id in operation.source_claim_ids:
            if claim_id not in context.review_only_claims:
                continue
            issue_ids = context.review_only_claims[claim_id]
            if not issue_ids.intersection(confirmed.get(operation.field_path, ())):
                raise ApiError(
                    422,
                    "review_only_confirmation_required",
                    "The cited review-only value requires confirmation of a linked issue on this draft",
                    {"claim_id": str(claim_id), "field": operation.field_path},
                )


@router.post("/changesets/{change_set_id}/approve", response_model=ChangeView, operation_id="approveChangeSet")
def approve_change(
    change_set_id: UUID,
    db: DbSession,
    actor: CurrentActor,
    key: IdempotencyKey,
    body: ApprovalInput | None = None,
) -> dict:
    decisions = sorted(body.review_decisions, key=lambda decision: decision.issue_id) if body else []
    serialized = [decision.model_dump(mode="json") for decision in decisions]

    def approve() -> dict:
        change = get_change(db, actor.company_id, change_set_id, lock=True)
        if change.status != "proposed":
            raise ApiError(409, "changeset_state_conflict", "Only a proposed change can be approved")
        context = resolve_change(db, actor.company_id, change_body(change))
        require_publish(db, actor.company_id, actor.user_id, context.categories)
        validate_review_decisions(db, context, decisions)
        change.status = "approved"
        change.approved_by = actor.user_id
        change.approved_at = datetime.now(UTC)
        change.review_decisions = serialized
        change.review_issues_sha256 = review_issue_digest(context.review_issues)
        result = change_view(change, job_id=context.job.job_id if context.job else None)
        audit(db, actor, "changeset.approved", "changeset", change_set_id, after=result)
        return result

    payload = {"change_set_id": change_set_id}
    if serialized:
        payload["review_decisions"] = serialized
    result = idempotent(db, actor, "changeset.approve", key, payload, approve)
    db.commit()
    return result


@router.post("/changesets/{change_set_id}/reject", response_model=ChangeView, operation_id="rejectChangeSet")
def reject_change(
    change_set_id: UUID, body: RejectInput, db: DbSession, actor: CurrentActor, key: IdempotencyKey
) -> dict:
    def reject() -> dict:
        change = get_change(db, actor.company_id, change_set_id, lock=True)
        if change.status not in {"proposed", "approved", "conflicted"}:
            raise ApiError(409, "changeset_state_conflict", "The change set is already resolved")
        product = (
            get_product(db, actor.company_id, change.product_id, lock=True, include_deleted=True)
            if change.product_id is not None
            else None
        )
        operations = validated_operations(change_body(change))
        current_category = product.category_id if product else None
        target_category = operations.get("category_id", current_category)
        categories = {current_category, target_category} if product else {target_category}
        require_publish(db, actor.company_id, actor.user_id, categories)
        before = {"status": change.status}
        change.status = "rejected"
        change.rejection_reason = body.reason
        job_id = None
        if change.draft_id is not None:
            job_id = db.scalar(
                select(ImportItem.job_id)
                .select_from(ProductDraft)
                .join(ImportItem, DRAFT_ITEM_LINK)
                .where(ProductDraft.company_id == change.company_id, ProductDraft.draft_id == change.draft_id)
            )
        result = change_view(change, job_id=job_id)
        audit(db, actor, "changeset.rejected", "changeset", change_set_id, before=before, after=result)
        return result

    payload = {"change_set_id": change_set_id, "reason": body.reason}
    result = idempotent(db, actor, "changeset.reject", key, payload, reject)
    db.commit()
    return result


def record_supplier_code(db: Session, change: ChangeSet, context: ReviewContext, product, variant) -> None:
    code = context.operations.get("supplier_identifier")
    if code is None:
        return
    variant_id = variant.variant_id if variant else None
    existing = db.scalar(
        select(SupplierIdentifier.identifier_id).where(
            SupplierIdentifier.company_id == product.company_id,
            SupplierIdentifier.supplier_id == code.supplier_id,
            SupplierIdentifier.product_id == product.product_id,
            SupplierIdentifier.variant_id == variant_id,
            SupplierIdentifier.raw_code == code.raw_code,
            SupplierIdentifier.verification_status == "verified",
        )
    )
    if existing:
        return
    operation = next(op for op in context.proposal.operations if op.field_path == "supplier_identifier")
    evidence_id = context.claims[operation.source_claim_ids[0]].evidence_id if operation.source_claim_ids else None
    db.add(
        SupplierIdentifier(
            company_id=product.company_id,
            supplier_id=code.supplier_id,
            product_id=product.product_id,
            variant_id=variant_id,
            raw_code=code.raw_code,
            normalized_code=normalize_supplier_code(code.raw_code),
            verification_status="verified",
            verified_by=change.approved_by,
            verified_at=datetime.now(UTC),
            source_evidence_id=evidence_id,
        )
    )


def apply_change(db: Session, change: ChangeSet, context: ReviewContext) -> tuple[Product, ProductVariant | None]:
    product, variant = context.product, context.variant
    operations = context.operations
    product_fields = {name: value for name, value in operations.items() if name in PRODUCT_FIELDS}
    variant_fields = {name: value for name, value in operations.items() if name in VARIANT_FIELDS}
    if product is None:
        product = Product(company_id=change.company_id, **product_fields)
        db.add(product)
        db.flush()
    else:
        revise_product(db, product, context.proposal.expected_product_revision, **product_fields)
    if change.change_kind == "create_variant" or (
        change.change_kind == "create_product" and (variant_fields or "skus" in operations)
    ):
        variant = ProductVariant(company_id=product.company_id, product_id=product.product_id, **variant_fields)
        db.add(variant)
        db.flush()
        for sku in operations.get("skus", []):
            db.add(SKU(company_id=product.company_id, variant_id=variant.variant_id, **sku.model_dump()))
    if change.change_kind == "update_variant":
        expected = context.proposal.expected_variant_revision
        updated = db.execute(
            update(ProductVariant)
            .where(
                ProductVariant.company_id == product.company_id,
                ProductVariant.product_id == product.product_id,
                ProductVariant.variant_id == variant.variant_id,
                ProductVariant.revision == expected,
            )
            .values(**variant_fields, revision=expected + 1, updated_at=datetime.now(UTC))
            .execution_options(synchronize_session=False)
        )
        if updated.rowcount != 1:
            raise ApiError(409, "revision_conflict", "The variant revision has changed")
        db.refresh(variant)
    record_supplier_code(db, change, context, product, variant)
    db.flush()
    return product, variant


def record_versions(db: Session, change: ChangeSet, context: ReviewContext, product, variant):
    product_entry = product_version(db, product, change.change_set_id)
    variant_entry = None
    if variant is not None:
        skus = db.scalars(
            select(SKU)
            .where(SKU.company_id == product.company_id, SKU.variant_id == variant.variant_id)
            .order_by(SKU.sku_id)
        ).all()
        variant_entry = VariantVersion(
            company_id=product.company_id,
            variant_id=variant.variant_id,
            revision=variant.revision,
            snapshot=jsonable_encoder(variant_detail(variant, skus)),
            change_set_id=change.change_set_id,
        )
        db.add(variant_entry)
        db.flush()
    for operation in context.proposal.operations:
        use_variant = variant_entry is not None and operation.field_path in (
            VARIANT_FIELDS | {"skus", "supplier_identifier"}
        )
        for claim_id in dict.fromkeys(operation.source_claim_ids):
            context.claims[claim_id].verification_status = "verified"
            db.add(
                PublishedClaimLink(
                    company_id=product.company_id,
                    product_version_id=None if use_variant else product_entry.product_version_id,
                    variant_version_id=variant_entry.variant_version_id if use_variant else None,
                    claim_id=claim_id,
                    attribute_path=operation.field_path,
                )
            )
    return product_entry


@router.post(
    "/changesets/{change_set_id}/publish",
    response_model=PublishView,
    response_model_exclude_unset=True,
    operation_id="publishChangeSet",
)
def publish_change(change_set_id: UUID, db: DbSession, actor: CurrentActor, key: IdempotencyKey) -> dict:
    def publish() -> dict:
        change = get_change(db, actor.company_id, change_set_id, lock=True)
        if change.status != "approved":
            raise ApiError(409, "changeset_state_conflict", "The change set requires approval before publication")
        context = resolve_change(db, actor.company_id, change_body(change))
        require_publish(db, actor.company_id, actor.user_id, context.categories)
        require_publish(db, actor.company_id, change.approved_by, context.categories)
        if change.review_issues_sha256 != review_issue_digest(context.review_issues):
            raise ApiError(409, "review_issues_changed", "The draft issues changed after approval")
        try:
            decisions = REVIEW_DECISIONS.validate_python(change.review_decisions)
        except ValidationError as exc:
            raise ApiError(409, "review_decisions_invalid", "The stored review decisions are invalid") from exc
        validate_review_decisions(db, context, decisions)
        before = product_detail(db, context.product) if context.product else None
        product, variant = apply_change(db, change, context)
        entry = record_versions(db, change, context, product, variant)
        if context.draft is not None:
            settle_draft(db, actor, context.draft, context.job, "approved")
        change.status = "published"
        change.published_at = datetime.now(UTC)
        audit(db, actor, "changeset.published", "changeset", change_set_id, before=before, after=entry.snapshot)
        result = {
            "change_set_id": change_set_id,
            "product_id": product.product_id,
            "new_product_revision": product.revision,
        }
        if variant is not None:
            result.update(variant_id=variant.variant_id, new_variant_revision=variant.revision)
        return result

    result = idempotent(db, actor, "changeset.publish", key, {"change_set_id": change_set_id}, publish)
    db.commit()
    return result
