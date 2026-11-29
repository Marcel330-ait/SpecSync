"""Allowlisted access to ingestion, catalog, and the existing proposal service."""

import json
import re
from io import BytesIO
from typing import Annotated, Any, Literal
from uuid import UUID

import pypdfium2 as pdfium
from PIL import Image, ImageOps
from pydantic import Field, JsonValue, StringConstraints, model_validator
from sqlalchemy import func, or_, select

from ..catalog import normalize_supplier_code, supplier_match
from ..common import audit
from ..documents import _PDFIUM_LOCK, _page_units, _pdf_raster, _SourceLine
from ..ingestion import (
    REVIEWABLE_STATES,
    _job_for_tenant,
    _source_for_tenant,
    get_import_draft,
    get_import_review,
    get_import_review_summary,
    register_import_units,
)
from ..matching import get_draft_candidates
from ..models import ImportJob, Product, ProductVariant, SourceFile, SupplierIdentifier
from ..review import create_change_proposal, get_change
from ..schemas import ChangeProposal, Input, Name
from ..verified_original import verified_original
from ..vision import VisionLine
from .contracts import AgentContext, AgentFault, ModelImage, Tool

IMAGE_TYPES = ("image/jpeg", "image/png")
VISION_TYPES = ("application/pdf", *IMAGE_TYPES)


class JobInput(Input):
    import_job_id: UUID
    draft_id: UUID | None = None


class ReviewDocument(Input):
    import_job_id: UUID
    status: str
    summary: dict[str, Any] | None = None
    drafts: list[dict[str, Any]] = Field(default_factory=list)


class ModelDocument(JobInput):
    page: Annotated[int, Field(ge=1, le=100)] = 1


class ModelDocumentResult(Input):
    model_review_job_id: UUID | None = None
    model_outcome: Literal["separate_review_batch", "no_supported_values"]


class Transcription(Input):
    lines: Annotated[list[VisionLine], Field(max_length=100)]


class DraftCandidates(Input):
    results: list[dict[str, Any]]


class ChangeId(Input):
    change_set_id: UUID


class ChangeStatus(Input):
    status: str


EditValue = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=10000)]
EditField = Literal["description", "color_label"]


class EditTarget(Input):
    target: Name | None = None
    color: Annotated[str, Field(max_length=100)] | None = None
    material: Annotated[str, Field(max_length=100)] | None = None


class EditIntent(EditTarget):
    operation: Literal["rename_product", "rename_variant", "unsupported"]
    new_name: Name | None = None


class LocateEdit(EditTarget):
    target: Name
    scope: Literal["product", "variant"]
    product_id: UUID | None = None
    variant_id: UUID | None = None
    supplier_id: UUID | None = None


class EditCandidate(Input):
    product_id: UUID
    product_revision: int
    name: str
    variant_id: UUID | None = None
    variant_revision: int | None = None
    color_label: str | None = None
    material: list[dict[str, Any]] = Field(default_factory=list)


class EditCandidates(Input):
    candidates: list[EditCandidate]
    truncated: bool


class PrepareRename(Input):
    candidate: EditCandidate
    new_name: Name


class PrepareFieldEdit(Input):
    candidate: EditCandidate
    field: EditField
    new_value: EditValue

    @model_validator(mode="after")
    def match_scope(self):
        variant_id = self.candidate.variant_id
        revision = self.candidate.variant_revision
        if self.field == "description" and (variant_id is not None or revision is not None):
            raise ValueError("A product description requires a product target")
        if self.field == "color_label" and (variant_id is None or revision is None or len(self.new_value) > 300):
            raise ValueError("A variant color requires a versioned variant and at most 300 characters")
        return self


class PrepareDraft(JobInput):
    draft_id: UUID
    field_names: Annotated[list[str], Field(min_length=1, max_length=20)]


class ProposalResult(Input):
    change_set_id: UUID


def document_review(ctx: AgentContext, request: JobInput) -> ReviewDocument:
    job = _job_for_tenant(ctx.db, ctx.actor.company_id, request.import_job_id)
    if job.status not in REVIEWABLE_STATES:
        return ReviewDocument(import_job_id=job.job_id, status=job.status)
    summary = get_import_review_summary(job.job_id, ctx.db, ctx.actor).model_dump(mode="json")
    drafts = (
        [get_import_draft(job.job_id, request.draft_id, ctx.db, ctx.actor, claim_limit=15)]
        if request.draft_id
        else get_import_review(job.job_id, ctx.db, ctx.actor, kind="drafts", limit=8).drafts
    )
    # The browser opens the complete evidence and all pages in the existing review workflow.
    result = []
    for draft in drafts:
        claims = [
            {
                "claim_id": str(claim.claim_id),
                "evidence_id": str(claim.evidence_id),
                "attribute_path": claim.attribute_path,
                "extraction_method": claim.extraction_method,
                "review_only": claim.review_only,
                "locator": claim.locator,
            }
            for claim in draft.claims[:12]
        ]
        result.append(
            {
                "draft_id": str(draft.draft_id),
                "sequence": draft.sequence,
                "status": draft.status,
                "item_locator": draft.item_locator,
                "claims": claims,
                "review_issue_count": len(draft.review_issues),
            }
        )
    return ReviewDocument(import_job_id=job.job_id, status=job.status, summary=summary, drafts=result)


def _model_image(ctx: AgentContext, source: SourceFile, page: int) -> ModelImage:
    try:
        with verified_original(source, ctx.storage.root) as original:
            if source.content_type == "application/pdf":
                with _PDFIUM_LOCK:
                    document = pdfium.PdfDocument(original)
                try:
                    with _PDFIUM_LOCK:
                        if page > len(document):
                            raise AgentFault("model_page_not_found")
                    content = _pdf_raster(document, page - 1)
                finally:
                    with _PDFIUM_LOCK:
                        document.close()
                stream = BytesIO(content)
            else:
                if page != 1:
                    raise AgentFault("model_page_not_found")
                stream = original
            with Image.open(stream) as image, BytesIO() as output:
                if (
                    image.width * image.height > 12_000_000
                    or max(image.size) > 6000
                    or getattr(image, "n_frames", 1) != 1
                ):
                    raise AgentFault("model_input_limit")
                ImageOps.exif_transpose(image, in_place=True)
                image.thumbnail((1600, 1600))
                with image.convert("RGB") as rgb:
                    rgb.save(output, "JPEG", quality=90)
                return ModelImage(output.getvalue(), "image/jpeg")
    except (OSError, ValueError, pdfium.PdfiumError, Image.DecompressionBombError):
        raise AgentFault("source_unreadable") from None


def model_document(ctx: AgentContext, request: ModelDocument) -> ModelDocumentResult:
    job = _job_for_tenant(ctx.db, ctx.actor.company_id, request.import_job_id)
    source = _source_for_tenant(ctx.db, ctx.actor.company_id, job.file_id)
    if source.content_type not in VISION_TYPES:
        raise AgentFault("model_source_format_unsupported")
    image = _model_image(ctx, source, request.page)
    transcript = ctx.infer("transcribe_document", {}, Transcription, image=image)
    lines = [_SourceLine(line.text, line.bbox_xyxy) for line in transcript.lines]
    units = []
    for sequence, unit in enumerate(
        _page_units(
            lines,
            page=request.page,
            source_format="pdf" if source.content_type == "application/pdf" else "image",
            method="vision_ai",
            supplier_id=source.supplier_id,
        ),
        start=1,
    ):
        payload = unit["unit_payload"]
        payload["sequence"] = sequence
        for index, claim in enumerate(payload.get("fields", []), start=1):
            issue_id = f"model-source-{index}"
            path = claim["field"]
            # An unscoped supplier code is evidence, not a formal supplier identifier.
            if path == "supplier_code":
                path = None
            claim.update(review_only=True, review_issue_ids=[issue_id])
            if source.content_type in IMAGE_TYPES and "bbox_xyxy" in claim["locator"]:
                claim["locator"]["coordinate_space"] = "oriented_image"
            payload.setdefault("review_issues", []).append(
                {
                    "issue_id": issue_id,
                    "code": "agent_transcription_review",
                    "field_path": path,
                    "message": "Compare the model transcription directly with this original before confirming.",
                    "observations": [{"raw_text": claim["raw_text"], "locator": claim["locator"]}],
                }
            )
        units.append(unit)
    if not any(unit["unit_payload"].get("fields") for unit in units):
        return ModelDocumentResult(model_outcome="no_supported_values")
    derived = ImportJob(company_id=ctx.actor.company_id, file_id=source.file_id, created_by=ctx.actor.user_id)
    ctx.db.add(derived)
    ctx.db.flush()
    register_import_units(ctx.db, derived, units)
    audit(
        ctx.db,
        ctx.actor,
        "import.agent_review_created",
        "import_job",
        derived.job_id,
        after={"agent_task_id": str(ctx.task.task_id), "previous_job_id": str(job.job_id), "page": request.page},
    )
    return ModelDocumentResult(model_review_job_id=derived.job_id, model_outcome="separate_review_batch")


def draft_candidates(ctx: AgentContext, request: JobInput) -> DraftCandidates:
    ids = (
        [request.draft_id]
        if request.draft_id
        else [
            draft.draft_id
            for draft in get_import_review(
                request.import_job_id, ctx.db, ctx.actor, kind="drafts", limit=8, include_evidence=False
            ).drafts
        ]
    )
    results = []
    for draft_id in ids:
        result = get_draft_candidates(request.import_job_id, draft_id, ctx.db, ctx.actor, limit=5)
        results.append(result.model_dump(mode="json"))
    return DraftCandidates(results=results)


def _normalized(value: str) -> str:
    return " ".join(value.casefold().split())


def locate_edit(ctx: AgentContext, request: LocateEdit) -> EditCandidates:
    company = ctx.actor.company_id
    code_match = supplier_match(company, request.supplier_id, request.target)
    products_query = select(Product).where(
        Product.company_id == company,
        Product.deleted_at.is_(None),
        or_(func.lower(Product.name) == request.target.lower(), code_match),
    )
    if request.product_id:
        products_query = products_query.where(Product.product_id == request.product_id)
    products = ctx.db.scalars(products_query.order_by(Product.product_id).limit(11)).all()
    candidates = []
    truncated = len(products) > 10
    for product in products[:10]:
        base = {"product_id": product.product_id, "product_revision": product.revision, "name": product.name}
        if request.scope == "product":
            candidates.append(EditCandidate(**base))
            continue
        identifiers = select(SupplierIdentifier.variant_id).where(
            SupplierIdentifier.company_id == company,
            SupplierIdentifier.product_id == product.product_id,
            SupplierIdentifier.normalized_code == normalize_supplier_code(request.target),
            SupplierIdentifier.verification_status == "verified",
        )
        if request.supplier_id:
            identifiers = identifiers.where(SupplierIdentifier.supplier_id == request.supplier_id)
        variants_query = select(ProductVariant).where(
            ProductVariant.company_id == company,
            ProductVariant.product_id == product.product_id,
            ProductVariant.deleted_at.is_(None),
            or_(
                ~identifiers.exists(),
                identifiers.where(SupplierIdentifier.variant_id.is_(None)).exists(),
                ProductVariant.variant_id.in_(identifiers),
            ),
        )
        if request.variant_id:
            variants_query = variants_query.where(ProductVariant.variant_id == request.variant_id)
        variants = ctx.db.scalars(variants_query.order_by(ProductVariant.variant_id).limit(65)).all()
        truncated = truncated or len(variants) > 64
        for variant in variants[:64]:
            color = variant.color_label
            material = variant.material_details
            if request.color and _normalized(color or "") != _normalized(request.color):
                continue
            if request.material and not any(
                re.search(r"(?<!\w)" + re.escape(_normalized(request.material)) + r"(?!\w)", _normalized(value))
                for entry in material
                if isinstance(entry, dict)
                if isinstance(value := entry.get("composition_text"), str)
            ):
                continue
            candidates.append(
                EditCandidate(
                    **base,
                    variant_id=variant.variant_id,
                    variant_revision=variant.revision,
                    color_label=color,
                    material=material,
                )
            )
            if len(candidates) > 10:
                return EditCandidates(candidates=candidates[:10], truncated=True)
    return EditCandidates(candidates=candidates, truncated=truncated)


def propose_rename(ctx: AgentContext, request: PrepareRename) -> ProposalResult:
    candidate = request.candidate
    if candidate.variant_id:
        variant = ctx.db.scalar(
            select(ProductVariant).where(
                ProductVariant.company_id == ctx.actor.company_id,
                ProductVariant.product_id == candidate.product_id,
                ProductVariant.variant_id == candidate.variant_id,
                ProductVariant.deleted_at.is_(None),
            )
        )
        if not variant:
            raise AgentFault("variant_not_found")
        field = "specifications"
        value = {**variant.specifications, "display_name": request.new_name}
    else:
        field = "name"
        value = request.new_name
    return _propose_edit(ctx, candidate, field, value, key_suffix="rename")


def _propose_edit(
    ctx: AgentContext, candidate: EditCandidate, field: str, value: JsonValue, *, key_suffix: str
) -> ProposalResult:
    proposal = ChangeProposal(
        change_kind="update_variant" if candidate.variant_id else "update_product",
        product_id=candidate.product_id,
        variant_id=candidate.variant_id,
        expected_product_revision=candidate.product_revision,
        expected_variant_revision=candidate.variant_revision,
        operations=[{"field_path": field, "new_value": value}],
    )
    result = create_change_proposal(proposal, ctx.db, ctx.actor, f"agent:{ctx.task.task_id}:{key_suffix}")
    return ProposalResult(change_set_id=result["change_set_id"])


def propose_field_edit(ctx: AgentContext, request: PrepareFieldEdit) -> ProposalResult:
    return _propose_edit(ctx, request.candidate, request.field, request.new_value, key_suffix="field-update")


def propose_draft(ctx: AgentContext, request: PrepareDraft) -> ProposalResult:
    draft = get_import_draft(request.import_job_id, request.draft_id, ctx.db, ctx.actor, claim_limit=200)
    if draft.status != "pending_review" or "name" not in request.field_names:
        raise AgentFault("draft_proposal_requires_current_name")
    operations = []
    supported = {"name", "description", "color_label", "material_details", "supplier_identifier", "skus"}
    for field in dict.fromkeys(request.field_names):
        claims = [
            claim
            for claim in draft.claims
            if claim.attribute_path == field
            and claim.verification_status not in ("rejected", "conflicted", "conflicting")
            and not (field == "material_details" and claim.extraction_method == "vision_ai")
        ]
        distinct = {json.dumps(claim.proposed_value, sort_keys=True, ensure_ascii=False) for claim in claims}
        if field not in supported or len(distinct) != 1:
            raise AgentFault("draft_field_needs_manual_selection")
        chosen = claims[0]
        operations.append(
            {"field_path": field, "new_value": chosen.proposed_value, "source_claim_ids": [chosen.claim_id]}
        )
    proposal = ChangeProposal(change_kind="create_product", draft_id=draft.draft_id, operations=operations)
    result = create_change_proposal(proposal, ctx.db, ctx.actor, f"agent:{ctx.task.task_id}:{draft.draft_id}")
    return ProposalResult(change_set_id=result["change_set_id"])


def read_change_status(ctx: AgentContext, request: ChangeId) -> ChangeStatus:
    return ChangeStatus(status=get_change(ctx.db, ctx.actor.company_id, request.change_set_id).status)


DOCUMENT_REVIEW = Tool("get_import_evidence", frozenset({"document"}), JobInput, ReviewDocument, document_review)
MODEL_DOCUMENT = Tool("extract_document", frozenset({"document"}), ModelDocument, ModelDocumentResult, model_document)
DRAFT_CANDIDATES = Tool("find_product_candidates", frozenset({"catalog"}), JobInput, DraftCandidates, draft_candidates)
LOCATE_EDIT = Tool("locate_edit_target", frozenset({"catalog"}), LocateEdit, EditCandidates, locate_edit)
PROPOSE_RENAME = Tool("propose_rename", frozenset({"change"}), PrepareRename, ProposalResult, propose_rename)
PROPOSE_FIELD_EDIT = Tool(
    "propose_field_edit", frozenset({"change"}), PrepareFieldEdit, ProposalResult, propose_field_edit
)
PROPOSE_DRAFT = Tool("submit_draft_proposal", frozenset({"change"}), PrepareDraft, ProposalResult, propose_draft)
READ_CHANGE_STATUS = Tool("check_change_status", frozenset({"change"}), ChangeId, ChangeStatus, read_change_status)

CORE_TOOLS = (
    DOCUMENT_REVIEW,
    MODEL_DOCUMENT,
    DRAFT_CANDIDATES,
    LOCATE_EDIT,
    PROPOSE_RENAME,
    PROPOSE_FIELD_EDIT,
    PROPOSE_DRAFT,
    READ_CHANGE_STATUS,
)
