"""Advisory, tenant-scoped catalog matching for a reviewed import draft."""

import re
from collections import defaultdict
from dataclasses import dataclass
from typing import Annotated, Literal
from uuid import UUID

from fastapi import APIRouter, Query
from pydantic import BaseModel, JsonValue, ValidationError
from sqlalchemy import and_, or_, select
from sqlalchemy.orm import Session

from .auth import CurrentActor
from .catalog import normalize_supplier_code
from .common import ApiError, DbSession
from .ingestion import REVIEWABLE_STATES, _job_for_tenant
from .models import (
    ExtractedClaim,
    ImportItem,
    Product,
    ProductDraft,
    ProductVariant,
    SourceEvidence,
    SourceFile,
    SupplierIdentifier,
)
from .schemas import SupplierCode

router = APIRouter(tags=["Import"])

MATCH_FIELDS = ("name", "supplier_identifier", "supplier_code", "color_label", "material_details")
MAX_MATCH_CLAIMS = 40
MIN_PATTERN_SAMPLES = 5
MAX_PATTERN_SAMPLES = 50
CODE_SHAPE = re.compile(r"([a-z](?:[a-z0-9_-]*[a-z_-])?)([0-9]{1,12})", re.ASCII)


class MatchReason(BaseModel):
    kind: Literal["verified_supplier_code", "exact_name"]
    claim_id: UUID
    evidence_id: UUID
    identifier_id: UUID | None = None
    identifier_evidence_id: UUID | None = None


class MatchConflict(BaseModel):
    field: Literal["name", "color_label", "material_details"]
    draft_value: JsonValue
    catalog_value: JsonValue
    claim_id: UUID
    evidence_id: UUID


class MatchCandidate(BaseModel):
    product_id: UUID
    product_revision: int
    category_id: UUID | None
    name: str
    lifecycle_status: str
    variant_id: UUID | None
    variant_revision: int | None
    variant_status: str | None
    reasons: list[MatchReason]
    conflicts: list[MatchConflict]


class PatternExample(BaseModel):
    identifier_id: UUID
    normalized_code: str
    evidence_id: UUID | None


class SupplierCodePattern(BaseModel):
    prefix: str
    digit_width: int
    sample_count: int
    sample_truncated: bool
    matches_input: bool | None
    examples: list[PatternExample]


class DraftCandidates(BaseModel):
    job_id: UUID
    draft_id: UUID
    supplier_id: UUID | None
    candidates: list[MatchCandidate]
    ambiguous: bool
    truncated: bool
    source_conflicts: list[str]
    source_claims_truncated: bool
    supplier_code_pattern: SupplierCodePattern | None
    supplier_code_patterns: list[SupplierCodePattern]


@dataclass
class DraftSignals:
    fields: dict[str, ExtractedClaim]
    conflicts: set[str]
    truncated: bool


def load_draft_signals(db: Session, company_id: UUID, file_id: UUID, draft: ProductDraft) -> DraftSignals:
    relevant_claims = db.scalars(
        select(ExtractedClaim)
        .join(
            SourceEvidence,
            and_(
                SourceEvidence.company_id == ExtractedClaim.company_id,
                SourceEvidence.evidence_id == ExtractedClaim.evidence_id,
            ),
        )
        .where(
            ExtractedClaim.company_id == company_id,
            ExtractedClaim.draft_id == draft.draft_id,
            ExtractedClaim.attribute_path.in_(MATCH_FIELDS),
            ExtractedClaim.verification_status != "rejected",
            SourceEvidence.file_id == file_id,
        )
        .order_by(ExtractedClaim.claim_id)
        .limit(MAX_MATCH_CLAIMS + 1)
    ).all()
    if len(relevant_claims) > MAX_MATCH_CLAIMS:
        return DraftSignals(fields={}, conflicts=set(), truncated=True)
    grouped: dict[str, list[ExtractedClaim]] = defaultdict(list)
    for claim in relevant_claims:
        grouped[claim.attribute_path].append(claim)
    fields = {}
    conflicts = set()
    for field, claims in grouped.items():
        expected = draft.draft_payload.get(field)
        if any(claim.verification_status == "conflicting" or claim.proposed_value != expected for claim in claims):
            conflicts.add(field)
        else:
            fields[field] = claims[0]
    return DraftSignals(fields=fields, conflicts=conflicts, truncated=False)


def supplier_code_signal(signals: DraftSignals, supplier_id: UUID | None) -> tuple[str | None, ExtractedClaim | None]:
    if supplier_id is None or signals.conflicts.intersection(("supplier_code", "supplier_identifier")):
        return None, None
    identifier = signals.fields.get("supplier_identifier")
    raw = signals.fields.get("supplier_code")
    if identifier is None:
        return (normalize_supplier_code(raw.proposed_value), raw) if raw and text_value(raw) else (None, None)
    try:
        draft_identifier = SupplierCode.model_validate(identifier.proposed_value)
    except ValidationError:
        signals.conflicts.add("supplier_identifier")
        return None, None
    normalized = normalize_supplier_code(draft_identifier.raw_code)
    if draft_identifier.supplier_id != supplier_id or (raw and normalize_code_claim(raw) != normalized):
        signals.conflicts.add("supplier_identifier")
        return None, None
    return normalized, identifier


def text_value(claim: ExtractedClaim | None) -> str | None:
    if claim is not None and isinstance(claim.proposed_value, str):
        text = claim.proposed_value.strip()
        if 0 < len(text) <= 500:
            return text
    return None


def normalize_code_claim(claim: ExtractedClaim) -> str | None:
    code = text_value(claim)
    return normalize_supplier_code(code) if code else None


def supplier_history(company_id: UUID, supplier_id: UUID, *entities):
    return (
        select(*entities)
        .select_from(SupplierIdentifier)
        .join(
            Product,
            and_(
                Product.company_id == SupplierIdentifier.company_id,
                Product.product_id == SupplierIdentifier.product_id,
            ),
        )
        .outerjoin(
            ProductVariant,
            and_(
                ProductVariant.company_id == SupplierIdentifier.company_id,
                ProductVariant.product_id == SupplierIdentifier.product_id,
                ProductVariant.variant_id == SupplierIdentifier.variant_id,
            ),
        )
        .where(
            SupplierIdentifier.company_id == company_id,
            SupplierIdentifier.supplier_id == supplier_id,
            SupplierIdentifier.verification_status == "verified",
            Product.deleted_at.is_(None),
            or_(
                SupplierIdentifier.variant_id.is_(None),
                and_(ProductVariant.variant_id.is_not(None), ProductVariant.deleted_at.is_(None)),
            ),
        )
    )


def code_shape(code: str | None) -> tuple[str, int] | None:
    match = CODE_SHAPE.fullmatch(code) if code is not None else None
    return (match.group(1), len(match.group(2))) if match else None


def infer_supplier_patterns(
    db: Session, company_id: UUID, supplier_id: UUID, input_code: str | None
) -> tuple[SupplierCodePattern | None, list[SupplierCodePattern]]:
    rows = db.execute(
        supplier_history(
            company_id,
            supplier_id,
            SupplierIdentifier.normalized_code,
            SupplierIdentifier.identifier_id,
            SupplierIdentifier.source_evidence_id,
        )
        .where(SupplierIdentifier.normalized_code.is_not(None))
        .distinct(SupplierIdentifier.normalized_code)
        .order_by(SupplierIdentifier.normalized_code, SupplierIdentifier.identifier_id)
        .limit(MAX_PATTERN_SAMPLES + 1)
    ).all()
    sample = rows[:MAX_PATTERN_SAMPLES]
    by_shape = defaultdict(list)
    for row in sample:
        if shape := code_shape(row.normalized_code):
            by_shape[shape].append(row)
    input_shape = code_shape(input_code)
    supported_shapes = (shape for shape, examples in by_shape.items() if len(examples) >= MIN_PATTERN_SAMPLES)
    patterns = [
        SupplierCodePattern(
            prefix=prefix,
            digit_width=digit_width,
            sample_count=len(by_shape[prefix, digit_width]),
            sample_truncated=len(rows) > MAX_PATTERN_SAMPLES,
            matches_input=input_shape == (prefix, digit_width) if input_code is not None else None,
            examples=[
                PatternExample(
                    identifier_id=row.identifier_id,
                    normalized_code=row.normalized_code,
                    evidence_id=row.source_evidence_id,
                )
                for row in by_shape[prefix, digit_width][:MIN_PATTERN_SAMPLES]
            ],
        )
        for prefix, digit_width in sorted(
            supported_shapes, key=lambda shape: (shape != input_shape, -len(by_shape[shape]), shape)
        )
    ]
    # The original field represents a sample with one consistent pattern.
    single = patterns[0] if len(patterns) == 1 and patterns[0].sample_count == len(sample) else None
    return single, patterns


def comparable_text(value: JsonValue) -> str | None:
    if isinstance(value, str):
        return " ".join(value.split()).casefold() or None
    return None


def composition_text(value: JsonValue) -> str | None:
    if isinstance(value, list) and len(value) == 1 and isinstance(value[0], dict):
        return comparable_text(value[0].get("composition_text"))
    return None


def candidate_conflicts(product: Product, variant: ProductVariant | None, signals: DraftSignals) -> list[MatchConflict]:
    comparisons = [
        ("name", product.name, comparable_text),
        ("color_label", variant.color_label if variant else None, comparable_text),
        ("material_details", variant.material_details if variant else None, composition_text),
    ]
    conflicts = []
    for field, current, comparable in comparisons:
        claim = signals.fields.get(field)
        if claim is None:
            continue
        draft_value = comparable(claim.proposed_value)
        catalog_value = comparable(current)
        if draft_value and catalog_value and draft_value != catalog_value:
            conflicts.append(
                MatchConflict(
                    field=field,
                    draft_value=claim.proposed_value,
                    catalog_value=current,
                    claim_id=claim.claim_id,
                    evidence_id=claim.evidence_id,
                )
            )
    return conflicts


def to_candidate(
    product: Product,
    variant: ProductVariant | None,
    signals: DraftSignals,
    reasons: list[MatchReason],
) -> MatchCandidate:
    return MatchCandidate(
        product_id=product.product_id,
        product_revision=product.revision,
        category_id=product.category_id,
        name=product.name,
        lifecycle_status=product.lifecycle_status,
        variant_id=variant.variant_id if variant else None,
        variant_revision=variant.revision if variant else None,
        variant_status=variant.status if variant else None,
        reasons=reasons,
        conflicts=candidate_conflicts(product, variant, signals),
    )


def find_candidates(
    db: Session,
    company_id: UUID,
    supplier_id: UUID | None,
    code: str | None,
    code_claim: ExtractedClaim | None,
    signals: DraftSignals,
    *,
    limit: int,
    include_exact_name: bool,
) -> tuple[list[MatchCandidate], bool]:
    candidates = []
    truncated = False
    name_claim = signals.fields.get("name") if include_exact_name else None
    exact_name = text_value(name_claim)
    name_reason = (
        MatchReason(kind="exact_name", claim_id=name_claim.claim_id, evidence_id=name_claim.evidence_id)
        if exact_name and name_claim
        else None
    )
    if supplier_id is not None and code and code_claim:
        code_matches = db.execute(
            supplier_history(company_id, supplier_id, Product, ProductVariant, SupplierIdentifier)
            .where(SupplierIdentifier.normalized_code == code)
            .distinct(SupplierIdentifier.product_id, SupplierIdentifier.variant_id)
            .order_by(
                SupplierIdentifier.product_id,
                SupplierIdentifier.variant_id,
                SupplierIdentifier.identifier_id,
            )
            .limit(limit + 1)
        ).all()
        truncated = len(code_matches) > limit
        for product, variant, identifier in code_matches[:limit]:
            reasons = [
                MatchReason(
                    kind="verified_supplier_code",
                    claim_id=code_claim.claim_id,
                    evidence_id=code_claim.evidence_id,
                    identifier_id=identifier.identifier_id,
                    identifier_evidence_id=identifier.source_evidence_id,
                )
            ]
            if name_reason and product.name == exact_name:
                reasons.append(name_reason)
            candidates.append(to_candidate(product, variant, signals, reasons))

    if name_reason and not truncated:
        code_product_ids = {candidate.product_id for candidate in candidates}
        remaining = limit - len(candidates)
        name_matches = db.scalars(
            select(Product)
            .where(
                Product.company_id == company_id,
                Product.name == exact_name,
                Product.deleted_at.is_(None),
                Product.product_id.not_in(code_product_ids),
            )
            .order_by(Product.product_id)
            .limit(remaining + 1)
        ).all()
        truncated = len(name_matches) > remaining
        candidates.extend(to_candidate(product, None, signals, [name_reason]) for product in name_matches[:remaining])
    return candidates, truncated


@router.get(
    "/imports/{job_id}/drafts/{draft_id}/candidates",
    response_model=DraftCandidates,
    operation_id="getDraftProductCandidates",
    summary="Find advisory catalog candidates from draft evidence",
)
def get_draft_candidates(
    job_id: UUID,
    draft_id: UUID,
    db: DbSession,
    actor: CurrentActor,
    limit: Annotated[int, Query(ge=1, le=50)] = 20,
    include_exact_name: bool = True,
) -> DraftCandidates:
    job = _job_for_tenant(db, actor.company_id, job_id)
    if job.status not in REVIEWABLE_STATES:
        raise ApiError(409, "import_not_ready", "Import items must all reach a terminal state before review")
    row = db.execute(
        select(ProductDraft, SourceFile.supplier_id)
        .select_from(ProductDraft)
        .join(
            ImportItem,
            and_(
                ImportItem.company_id == ProductDraft.company_id,
                ImportItem.item_id == ProductDraft.import_item_id,
            ),
        )
        .join(
            SourceFile,
            and_(
                SourceFile.company_id == ProductDraft.company_id,
                SourceFile.file_id == job.file_id,
            ),
        )
        .where(
            ProductDraft.company_id == actor.company_id,
            ProductDraft.draft_id == draft_id,
            ImportItem.job_id == job_id,
        )
    ).one_or_none()
    if row is None:
        raise ApiError(404, "draft_not_found", "Product draft not found in this batch")

    draft, supplier_id = row
    signals = load_draft_signals(db, actor.company_id, job.file_id, draft)
    code, code_claim = supplier_code_signal(signals, supplier_id)
    candidates, truncated = find_candidates(
        db,
        actor.company_id,
        supplier_id,
        code,
        code_claim,
        signals,
        limit=limit,
        include_exact_name=include_exact_name,
    )
    pattern, patterns = (
        infer_supplier_patterns(db, actor.company_id, supplier_id, code)
        if supplier_id is not None and not signals.truncated
        else (None, [])
    )
    return DraftCandidates(
        job_id=job_id,
        draft_id=draft_id,
        supplier_id=supplier_id,
        candidates=candidates,
        ambiguous=len(candidates) > 1 or truncated,
        truncated=truncated,
        source_conflicts=sorted(signals.conflicts),
        source_claims_truncated=signals.truncated,
        supplier_code_pattern=pattern,
        supplier_code_patterns=patterns,
    )
