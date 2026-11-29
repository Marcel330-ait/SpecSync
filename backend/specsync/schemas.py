from datetime import datetime
from typing import Annotated, Literal
from uuid import UUID

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    JsonValue,
    StringConstraints,
    TypeAdapter,
    ValidationError,
)

from .common import ApiError

Name = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=300)]
Code = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=500)]
Revision = Annotated[int, Field(ge=1)]
ChangeKind = Literal["create_product", "update_product", "create_variant", "update_variant"]
ChangeState = Literal["proposed", "approved", "rejected", "published", "conflicted"]
Lifecycle = Literal["active", "inactive", "archived"]


class Input(BaseModel):
    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)


class SupplierIn(Input):
    display_name: Name
    notes: Annotated[str, Field(max_length=4000)] | None = None


class SupplierCode(Input):
    supplier_id: UUID
    raw_code: Code


class SkuIn(Input):
    internal_sku_code: Code | None = None
    size_label: Name | None = None
    packaging_spec: dict[str, JsonValue] = Field(default_factory=dict)


class ChangeOperation(Input):
    field_path: Annotated[str, Field(min_length=1, max_length=100)]
    new_value: JsonValue
    source_claim_ids: Annotated[list[UUID], Field(max_length=100)] = Field(default_factory=list)


class ChangeProposal(Input):
    change_kind: ChangeKind
    product_id: UUID | None = None
    variant_id: UUID | None = None
    draft_id: UUID | None = None
    expected_product_revision: Revision | None = None
    expected_variant_revision: Revision | None = None
    operations: Annotated[list[ChangeOperation], Field(min_length=1, max_length=20)]


class ApiErrorBody(BaseModel):
    code: str
    message: str
    trace_id: str
    details: dict | None = None


class SupplierView(BaseModel):
    supplier_id: UUID
    display_name: str
    notes: str | None


class CategoryView(BaseModel):
    category_id: UUID
    name: str


class SkuView(BaseModel):
    sku_id: UUID
    internal_sku_code: str | None
    size_label: str | None
    packaging_spec: dict
    status: Literal["active", "inactive"]


class VariantView(BaseModel):
    variant_id: UUID
    revision: int
    color_label: str | None
    material_details: list[dict]
    specifications: dict
    skus: list[SkuView]


class ProductSummary(BaseModel):
    product_id: UUID
    name: str
    revision: int
    category_id: UUID | None


class SupplierIdentifierView(SupplierCode):
    variant_id: UUID | None


class ProductView(ProductSummary):
    description: str | None
    lifecycle_status: Lifecycle
    deleted_at: datetime | None
    variants: list[VariantView]
    supplier_identifiers: list[SupplierIdentifierView]


class ProductResults(BaseModel):
    items: list[ProductSummary]
    next_cursor: UUID | None


class ProductVersionView(BaseModel):
    revision: int
    snapshot: dict
    created_at: datetime
    change_set_id: UUID | None = None


class ProductSourceView(BaseModel):
    file_id: UUID
    supplier_id: UUID | None
    original_filename: str
    content_type: str
    byte_size: int
    created_at: datetime


class ProductSourceResults(BaseModel):
    items: list[ProductSourceView]
    next_cursor: UUID | None


MAX_REVIEW_ISSUES = 100
ReviewIssueId = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=100)]


class ReviewObservation(Input):
    raw_text: str | None
    locator: dict[str, JsonValue]


class ReviewIssue(Input):
    issue_id: ReviewIssueId
    code: str
    field_path: str | None = None
    message: str
    observations: list[ReviewObservation] = Field(default_factory=list)


class ReviewDecision(Input):
    issue_id: ReviewIssueId
    disposition: Literal["leave_unknown", "confirm_proposed_value", "acknowledge"]
    note: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=1000)] | None = None


class ApprovalInput(Input):
    """Explicit decisions for outstanding issues on the attached import draft."""

    review_decisions: Annotated[list[ReviewDecision], Field(max_length=MAX_REVIEW_ISSUES)] = Field(default_factory=list)


class ChangeView(ChangeProposal):
    change_set_id: UUID
    status: ChangeState
    job_id: UUID | None = None
    published_product_id: UUID | None = None
    created_at: datetime | None = None
    published_at: datetime | None = None
    approved_at: datetime | None
    rejection_reason: str | None = None
    review_decisions: list[ReviewDecision] = Field(default_factory=list)


class ChangeHistory(BaseModel):
    items: list[ChangeView]
    next_cursor: str | None = None


class RejectInput(Input):
    reason: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=1000)]


class PublishView(BaseModel):
    change_set_id: UUID
    product_id: UUID
    new_product_revision: int
    variant_id: UUID | None = None
    new_variant_revision: int | None = None


PRODUCT_FIELDS = {"name", "description", "category_id", "lifecycle_status"}
VARIANT_FIELDS = {"color_label", "material_details", "specifications"}
IDENTIFIER_FIELD = {"supplier_identifier"}
FIELDS = {
    "create_product": PRODUCT_FIELDS | VARIANT_FIELDS | IDENTIFIER_FIELD | {"skus"},
    "update_product": PRODUCT_FIELDS | IDENTIFIER_FIELD,
    "create_variant": VARIANT_FIELDS | IDENTIFIER_FIELD | {"skus"},
    "update_variant": VARIANT_FIELDS | IDENTIFIER_FIELD,
}
TYPES = {
    "name": TypeAdapter(Name),
    "description": TypeAdapter(Annotated[str, Field(max_length=10000)] | None),
    "category_id": TypeAdapter(UUID | None),
    "lifecycle_status": TypeAdapter(Lifecycle),
    "color_label": TypeAdapter(Name | None),
    "material_details": TypeAdapter(Annotated[list[dict[str, JsonValue]], Field(max_length=100)]),
    "specifications": TypeAdapter(dict[str, JsonValue]),
    "supplier_identifier": TypeAdapter(SupplierCode),
    "skus": TypeAdapter(Annotated[list[SkuIn], Field(min_length=1, max_length=1000)]),
}


def validated_operations(proposal: ChangeProposal) -> dict:
    kind = proposal.change_kind
    valid_product = proposal.product_id is not None and proposal.expected_product_revision is not None
    valid_variant = proposal.variant_id is not None and proposal.expected_variant_revision is not None
    no_product = proposal.product_id is None and proposal.expected_product_revision is None
    no_variant = proposal.variant_id is None and proposal.expected_variant_revision is None
    if not (
        (no_product if kind == "create_product" else valid_product)
        and (valid_variant if kind == "update_variant" else no_variant)
    ):
        raise ApiError(422, "invalid_change_target", "Supply the required target IDs and revisions")
    operations = {}
    for operation in proposal.operations:
        path = operation.field_path
        if path not in FIELDS[kind] or path in operations:
            raise ApiError(422, "invalid_change_field", "A field is unsupported or repeated", {"field": path})
        try:
            operations[path] = TYPES[path].validate_python(operation.new_value)
        except ValidationError as exc:
            raise ApiError(422, "invalid_change_value", "The field value is invalid", {"field": path}) from exc
    if kind == "create_product" and "name" not in operations:
        raise ApiError(422, "name_required", "A product name is required")
    return operations
