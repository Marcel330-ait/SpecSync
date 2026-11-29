"""SQLAlchemy mappings for the PostgreSQL catalog and import transaction boundary."""

from datetime import datetime
from decimal import Decimal
from typing import Any
from uuid import UUID

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column


class Base(DeclarativeBase):
    pass


class Company(Base):
    __tablename__ = "companies"
    __table_args__ = (sa.CheckConstraint("length(btrim(name)) > 0"),)

    company_id: Mapped[UUID] = mapped_column(
        sa.Uuid,
        primary_key=True,
        server_default=sa.text("gen_random_uuid()"),
    )
    name: Mapped[str] = mapped_column(sa.Text)
    created_at: Mapped[datetime] = mapped_column(
        sa.DateTime(timezone=True),
        server_default=sa.text("now()"),
    )


class AppUser(Base):
    __tablename__ = "app_users"

    user_id: Mapped[UUID] = mapped_column(
        sa.Uuid,
        primary_key=True,
        server_default=sa.text("gen_random_uuid()"),
    )
    auth_subject: Mapped[str] = mapped_column(sa.Text, unique=True)
    display_name: Mapped[str] = mapped_column(sa.Text)
    password_hash: Mapped[str | None] = mapped_column(sa.Text)
    created_at: Mapped[datetime] = mapped_column(
        sa.DateTime(timezone=True),
        server_default=sa.text("now()"),
    )


class CompanyMember(Base):
    __tablename__ = "company_members"
    __table_args__ = (
        sa.CheckConstraint("role IN ('owner','manager','employee')"),
        sa.CheckConstraint("status IN ('active','suspended')"),
        sa.PrimaryKeyConstraint("company_id", "user_id"),
    )

    company_id: Mapped[UUID] = mapped_column(sa.Uuid, sa.ForeignKey("companies.company_id"))
    user_id: Mapped[UUID] = mapped_column(sa.Uuid, sa.ForeignKey("app_users.user_id"))
    role: Mapped[str] = mapped_column(sa.Text)
    status: Mapped[str] = mapped_column(sa.Text, server_default=sa.text("'active'"))
    created_at: Mapped[datetime] = mapped_column(
        sa.DateTime(timezone=True),
        server_default=sa.text("now()"),
    )


class MemberInvitation(Base):
    __tablename__ = "member_invitations"
    __table_args__ = (
        sa.ForeignKeyConstraint(
            ["company_id", "created_by"],
            ["company_members.company_id", "company_members.user_id"],
        ),
        sa.CheckConstraint("role IN ('manager','employee')", name="ck_member_invitations_role"),
        sa.CheckConstraint("status IN ('pending','accepted','revoked','expired')", name="ck_member_invitations_status"),
        sa.CheckConstraint("expires_at > created_at", name="ck_member_invitations_expiry"),
        sa.CheckConstraint("octet_length(token_hash) = 32", name="ck_member_invitations_token_hash"),
        sa.Index(
            "uq_member_invitations_pending_username",
            "company_id",
            "username",
            unique=True,
            postgresql_where=sa.text("status = 'pending'"),
        ),
        sa.Index("idx_member_invitations_company_history", "company_id", "created_at", "invitation_id"),
    )

    invitation_id: Mapped[UUID] = mapped_column(sa.Uuid, primary_key=True, server_default=sa.text("gen_random_uuid()"))
    company_id: Mapped[UUID] = mapped_column(sa.Uuid)
    created_by: Mapped[UUID] = mapped_column(sa.Uuid)
    username: Mapped[str] = mapped_column(sa.String(120))
    display_name: Mapped[str] = mapped_column(sa.String(160))
    role: Mapped[str] = mapped_column(sa.String(16))
    status: Mapped[str] = mapped_column(sa.String(16), server_default=sa.text("'pending'"))
    token_hash: Mapped[bytes] = mapped_column(sa.LargeBinary, unique=True)
    created_at: Mapped[datetime] = mapped_column(sa.DateTime(timezone=True), server_default=sa.text("now()"))
    expires_at: Mapped[datetime] = mapped_column(sa.DateTime(timezone=True))


class Category(Base):
    __tablename__ = "categories"
    __table_args__ = (
        sa.CheckConstraint("length(btrim(name)) > 0"),
        sa.UniqueConstraint("company_id", "category_id"),
        sa.UniqueConstraint("company_id", "name"),
    )

    category_id: Mapped[UUID] = mapped_column(
        sa.Uuid,
        primary_key=True,
        server_default=sa.text("gen_random_uuid()"),
    )
    company_id: Mapped[UUID] = mapped_column(sa.Uuid, sa.ForeignKey("companies.company_id"))
    name: Mapped[str] = mapped_column(sa.Text)


class MemberCategoryGrant(Base):
    __tablename__ = "member_category_grants"
    __table_args__ = (
        sa.PrimaryKeyConstraint("company_id", "user_id", "category_id"),
        sa.ForeignKeyConstraint(
            ["company_id", "user_id"],
            ["company_members.company_id", "company_members.user_id"],
        ),
        sa.ForeignKeyConstraint(
            ["company_id", "granted_by"],
            ["company_members.company_id", "company_members.user_id"],
        ),
        sa.ForeignKeyConstraint(
            ["company_id", "category_id"],
            ["categories.company_id", "categories.category_id"],
        ),
    )

    company_id: Mapped[UUID] = mapped_column(sa.Uuid)
    user_id: Mapped[UUID] = mapped_column(sa.Uuid)
    category_id: Mapped[UUID] = mapped_column(sa.Uuid)
    can_publish: Mapped[bool] = mapped_column(sa.Boolean, server_default=sa.text("false"))
    granted_by: Mapped[UUID] = mapped_column(sa.Uuid)
    granted_at: Mapped[datetime] = mapped_column(
        sa.DateTime(timezone=True),
        server_default=sa.text("now()"),
    )


class Supplier(Base):
    __tablename__ = "suppliers"
    __table_args__ = (
        sa.CheckConstraint("length(btrim(display_name)) > 0"),
        sa.UniqueConstraint("company_id", "supplier_id"),
    )

    supplier_id: Mapped[UUID] = mapped_column(
        sa.Uuid,
        primary_key=True,
        server_default=sa.text("gen_random_uuid()"),
    )
    company_id: Mapped[UUID] = mapped_column(sa.Uuid, sa.ForeignKey("companies.company_id"))
    display_name: Mapped[str] = mapped_column(sa.Text)
    notes: Mapped[str | None] = mapped_column(sa.Text)
    created_at: Mapped[datetime] = mapped_column(
        sa.DateTime(timezone=True),
        server_default=sa.text("now()"),
    )


class SourceFile(Base):
    __tablename__ = "source_files"
    __table_args__ = (
        sa.CheckConstraint("byte_size >= 0"),
        sa.CheckConstraint("sha256 ~ '^[0-9a-f]{64}$'"),
        sa.CheckConstraint("state IN ('staged','available','failed')"),
        sa.ForeignKeyConstraint(
            ["company_id", "supplier_id"],
            ["suppliers.company_id", "suppliers.supplier_id"],
        ),
        sa.ForeignKeyConstraint(
            ["company_id", "uploaded_by"],
            ["company_members.company_id", "company_members.user_id"],
        ),
        sa.UniqueConstraint("company_id", "file_id"),
        sa.CheckConstraint("state <> 'available' OR available_at IS NOT NULL"),
        sa.Index(
            "idx_source_files_supplier",
            "company_id",
            "supplier_id",
            sa.text("created_at DESC"),
        ),
    )

    file_id: Mapped[UUID] = mapped_column(
        sa.Uuid,
        primary_key=True,
        server_default=sa.text("gen_random_uuid()"),
    )
    company_id: Mapped[UUID] = mapped_column(sa.Uuid, sa.ForeignKey("companies.company_id"))
    supplier_id: Mapped[UUID | None] = mapped_column(sa.Uuid)
    original_filename: Mapped[str] = mapped_column(sa.Text)
    content_type: Mapped[str] = mapped_column(sa.Text)
    byte_size: Mapped[int] = mapped_column(sa.BigInteger)
    sha256: Mapped[str] = mapped_column(sa.CHAR(64))
    object_key: Mapped[str] = mapped_column(sa.Text, unique=True)
    state: Mapped[str] = mapped_column(sa.Text, server_default=sa.text("'staged'"))
    uploaded_by: Mapped[UUID] = mapped_column(sa.Uuid)
    created_at: Mapped[datetime] = mapped_column(
        sa.DateTime(timezone=True),
        server_default=sa.text("now()"),
    )
    available_at: Mapped[datetime | None] = mapped_column(sa.DateTime(timezone=True))
    retention_until: Mapped[datetime | None] = mapped_column(sa.DateTime(timezone=True))


class ImportJob(Base):
    __tablename__ = "import_jobs"
    __table_args__ = (
        sa.CheckConstraint(
            "status IN ('pending','running','ready_for_review','reviewing','completed','failed','cancelled')",
        ),
        sa.CheckConstraint("expected_items IS NULL OR expected_items >= 0"),
        sa.ForeignKeyConstraint(
            ["company_id", "file_id"],
            ["source_files.company_id", "source_files.file_id"],
        ),
        sa.ForeignKeyConstraint(
            ["company_id", "created_by"],
            ["company_members.company_id", "company_members.user_id"],
        ),
        sa.UniqueConstraint("company_id", "job_id"),
        sa.Index("idx_import_jobs_status", "company_id", "status", "created_at"),
    )

    job_id: Mapped[UUID] = mapped_column(
        sa.Uuid,
        primary_key=True,
        server_default=sa.text("gen_random_uuid()"),
    )
    company_id: Mapped[UUID] = mapped_column(sa.Uuid, sa.ForeignKey("companies.company_id"))
    file_id: Mapped[UUID] = mapped_column(sa.Uuid)
    created_by: Mapped[UUID] = mapped_column(sa.Uuid)
    status: Mapped[str] = mapped_column(sa.Text, server_default=sa.text("'pending'"))
    discovery_complete: Mapped[bool] = mapped_column(sa.Boolean, server_default=sa.text("false"))
    expected_items: Mapped[int | None] = mapped_column(sa.Integer)
    created_at: Mapped[datetime] = mapped_column(
        sa.DateTime(timezone=True),
        server_default=sa.text("now()"),
    )
    updated_at: Mapped[datetime] = mapped_column(
        sa.DateTime(timezone=True),
        server_default=sa.text("now()"),
    )
    finished_processing_at: Mapped[datetime | None] = mapped_column(sa.DateTime(timezone=True))
    error_code: Mapped[str | None] = mapped_column(sa.Text)
    error_detail: Mapped[str | None] = mapped_column(sa.Text)


class ImportChunk(Base):
    __tablename__ = "import_chunks"
    __table_args__ = (
        sa.CheckConstraint("state IN ('pending','leased','succeeded','failed_final')"),
        sa.CheckConstraint("lease_generation >= 0"),
        sa.CheckConstraint("attempts >= 0"),
        sa.CheckConstraint("max_attempts >= 1"),
        sa.ForeignKeyConstraint(
            ["company_id", "job_id"],
            ["import_jobs.company_id", "import_jobs.job_id"],
        ),
        sa.UniqueConstraint("company_id", "job_id", "chunk_id"),
        sa.UniqueConstraint("job_id", "chunk_key"),
        sa.Index("idx_import_chunks_claim", "state", "lease_expires_at"),
    )

    chunk_id: Mapped[UUID] = mapped_column(
        sa.Uuid,
        primary_key=True,
        server_default=sa.text("gen_random_uuid()"),
    )
    company_id: Mapped[UUID] = mapped_column(sa.Uuid)
    job_id: Mapped[UUID] = mapped_column(sa.Uuid)
    chunk_key: Mapped[str] = mapped_column(sa.Text)
    state: Mapped[str] = mapped_column(sa.Text, server_default=sa.text("'pending'"))
    lease_generation: Mapped[int] = mapped_column(sa.BigInteger, server_default=sa.text("0"))
    lease_owner: Mapped[str | None] = mapped_column(sa.Text)
    lease_expires_at: Mapped[datetime | None] = mapped_column(sa.DateTime(timezone=True))
    attempts: Mapped[int] = mapped_column(sa.Integer, server_default=sa.text("0"))
    max_attempts: Mapped[int] = mapped_column(sa.Integer, server_default=sa.text("5"))
    updated_at: Mapped[datetime] = mapped_column(
        sa.DateTime(timezone=True),
        server_default=sa.text("now()"),
    )


IMPORT_ITEM_UNKNOWN_POSITION = 2147483647
IMPORT_ITEM_REVIEW_POSITION_SQL = (
    "CASE WHEN (unit_payload ->> 'sequence') ~ '^[0-9]{1,9}$' "
    f"THEN (unit_payload ->> 'sequence')::integer ELSE {IMPORT_ITEM_UNKNOWN_POSITION} END"
)


class ImportItem(Base):
    __tablename__ = "import_items"
    __table_args__ = (
        sa.CheckConstraint("status IN ('pending','processing','succeeded','failed_final')"),
        sa.ForeignKeyConstraint(
            ["company_id", "job_id"],
            ["import_jobs.company_id", "import_jobs.job_id"],
        ),
        sa.ForeignKeyConstraint(
            ["company_id", "job_id", "chunk_id"],
            ["import_chunks.company_id", "import_chunks.job_id", "import_chunks.chunk_id"],
        ),
        sa.UniqueConstraint("company_id", "item_id"),
        sa.UniqueConstraint("job_id", "item_locator"),
        sa.Index("idx_import_items_status", "job_id", "status"),
        sa.Index("idx_import_items_chunk_status", "company_id", "job_id", "chunk_id", "status"),
        sa.Index(
            "idx_import_items_review_page",
            "company_id",
            "job_id",
            "review_position",
            "item_id",
        ),
        sa.Index(
            "idx_import_items_review_failed",
            "company_id",
            "job_id",
            "review_position",
            "item_id",
            postgresql_where=sa.text("status = 'failed_final'"),
        ),
        sa.Index(
            "idx_import_items_review_error",
            "company_id",
            "job_id",
            "error_code",
            "review_position",
            "item_id",
            postgresql_where=sa.text("status = 'failed_final'"),
        ),
        sa.CheckConstraint(
            "jsonb_typeof(unit_payload) = 'object'",
            name="ck_import_items_unit_payload",
        ),
    )

    item_id: Mapped[UUID] = mapped_column(
        sa.Uuid,
        primary_key=True,
        server_default=sa.text("gen_random_uuid()"),
    )
    company_id: Mapped[UUID] = mapped_column(sa.Uuid)
    job_id: Mapped[UUID] = mapped_column(sa.Uuid)
    chunk_id: Mapped[UUID | None] = mapped_column(sa.Uuid)
    item_locator: Mapped[str] = mapped_column(sa.Text)
    status: Mapped[str] = mapped_column(sa.Text, server_default=sa.text("'pending'"))
    error_code: Mapped[str | None] = mapped_column(sa.Text)
    error_detail: Mapped[str | None] = mapped_column(sa.Text)
    updated_at: Mapped[datetime] = mapped_column(
        sa.DateTime(timezone=True),
        server_default=sa.text("now()"),
    )
    unit_payload: Mapped[dict[str, Any]] = mapped_column(
        JSONB,
        server_default=sa.text("'{}'::jsonb"),
        nullable=False,
    )
    review_position: Mapped[int] = mapped_column(
        sa.Integer, sa.Computed(IMPORT_ITEM_REVIEW_POSITION_SQL, persisted=True), nullable=False
    )


class Product(Base):
    __tablename__ = "products"
    __table_args__ = (
        sa.CheckConstraint("lifecycle_status IN ('active','inactive','archived')"),
        sa.CheckConstraint("revision >= 1"),
        sa.ForeignKeyConstraint(
            ["company_id", "category_id"],
            ["categories.company_id", "categories.category_id"],
        ),
        sa.UniqueConstraint("company_id", "product_id"),
        sa.Index(
            "idx_products_search",
            "company_id",
            "name",
            postgresql_where=sa.text("deleted_at IS NULL"),
        ),
        sa.Index(
            "idx_products_deleted",
            "company_id",
            "deleted_at",
            postgresql_where=sa.text("deleted_at IS NOT NULL"),
        ),
    )

    product_id: Mapped[UUID] = mapped_column(
        sa.Uuid,
        primary_key=True,
        server_default=sa.text("gen_random_uuid()"),
    )
    company_id: Mapped[UUID] = mapped_column(sa.Uuid, sa.ForeignKey("companies.company_id"))
    category_id: Mapped[UUID | None] = mapped_column(sa.Uuid)
    name: Mapped[str] = mapped_column(sa.Text)
    description: Mapped[str | None] = mapped_column(sa.Text)
    lifecycle_status: Mapped[str] = mapped_column(sa.Text, server_default=sa.text("'active'"))
    revision: Mapped[int] = mapped_column(sa.Integer, server_default=sa.text("1"))
    created_at: Mapped[datetime] = mapped_column(
        sa.DateTime(timezone=True),
        server_default=sa.text("now()"),
    )
    updated_at: Mapped[datetime] = mapped_column(
        sa.DateTime(timezone=True),
        server_default=sa.text("now()"),
    )
    deleted_at: Mapped[datetime | None] = mapped_column(sa.DateTime(timezone=True))


class ProductVariant(Base):
    __tablename__ = "product_variants"
    __table_args__ = (
        sa.CheckConstraint("jsonb_typeof(material_details) = 'array'"),
        sa.CheckConstraint("jsonb_typeof(specifications) = 'object'"),
        sa.CheckConstraint("revision >= 1"),
        sa.CheckConstraint("status IN ('active','inactive')"),
        sa.ForeignKeyConstraint(
            ["company_id", "product_id"],
            ["products.company_id", "products.product_id"],
        ),
        sa.UniqueConstraint("company_id", "variant_id"),
        sa.UniqueConstraint("company_id", "product_id", "variant_id"),
        sa.Index("idx_variants_product", "company_id", "product_id"),
    )

    variant_id: Mapped[UUID] = mapped_column(
        sa.Uuid,
        primary_key=True,
        server_default=sa.text("gen_random_uuid()"),
    )
    company_id: Mapped[UUID] = mapped_column(sa.Uuid)
    product_id: Mapped[UUID] = mapped_column(sa.Uuid)
    color_label: Mapped[str | None] = mapped_column(sa.Text)
    material_details: Mapped[list[dict[str, Any]]] = mapped_column(
        JSONB,
        server_default=sa.text("'[]'::jsonb"),
        nullable=False,
    )
    specifications: Mapped[dict[str, Any]] = mapped_column(
        JSONB,
        server_default=sa.text("'{}'::jsonb"),
        nullable=False,
    )
    revision: Mapped[int] = mapped_column(sa.Integer, server_default=sa.text("1"))
    status: Mapped[str] = mapped_column(sa.Text, server_default=sa.text("'active'"))
    created_at: Mapped[datetime] = mapped_column(
        sa.DateTime(timezone=True),
        server_default=sa.text("now()"),
    )
    updated_at: Mapped[datetime] = mapped_column(
        sa.DateTime(timezone=True),
        server_default=sa.text("now()"),
    )
    deleted_at: Mapped[datetime | None] = mapped_column(sa.DateTime(timezone=True))


class SKU(Base):
    __tablename__ = "skus"
    __table_args__ = (
        sa.CheckConstraint("jsonb_typeof(packaging_spec) = 'object'"),
        sa.CheckConstraint("status IN ('active','inactive')"),
        sa.ForeignKeyConstraint(
            ["company_id", "variant_id"],
            ["product_variants.company_id", "product_variants.variant_id"],
        ),
        sa.UniqueConstraint("company_id", "sku_id"),
        sa.Index(
            "uq_company_sku_code",
            "company_id",
            "internal_sku_code",
            unique=True,
            postgresql_where=sa.text("internal_sku_code IS NOT NULL"),
        ),
    )

    sku_id: Mapped[UUID] = mapped_column(
        sa.Uuid,
        primary_key=True,
        server_default=sa.text("gen_random_uuid()"),
    )
    company_id: Mapped[UUID] = mapped_column(sa.Uuid)
    variant_id: Mapped[UUID] = mapped_column(sa.Uuid)
    internal_sku_code: Mapped[str | None] = mapped_column(sa.Text)
    size_label: Mapped[str | None] = mapped_column(sa.Text)
    packaging_spec: Mapped[dict[str, Any]] = mapped_column(
        JSONB,
        server_default=sa.text("'{}'::jsonb"),
        nullable=False,
    )
    status: Mapped[str] = mapped_column(sa.Text, server_default=sa.text("'active'"))


class SupplierIdentifier(Base):
    __tablename__ = "supplier_identifiers"
    __table_args__ = (
        sa.CheckConstraint("verification_status IN ('unverified','verified','rejected')"),
        sa.ForeignKeyConstraint(
            ["company_id", "supplier_id"],
            ["suppliers.company_id", "suppliers.supplier_id"],
        ),
        sa.ForeignKeyConstraint(
            ["company_id", "product_id"],
            ["products.company_id", "products.product_id"],
        ),
        sa.ForeignKeyConstraint(
            ["company_id", "product_id", "variant_id"],
            ["product_variants.company_id", "product_variants.product_id", "product_variants.variant_id"],
        ),
        sa.ForeignKeyConstraint(
            ["company_id", "verified_by"],
            ["company_members.company_id", "company_members.user_id"],
        ),
        sa.CheckConstraint("variant_id IS NULL OR product_id IS NOT NULL"),
        sa.CheckConstraint("verification_status <> 'verified' OR product_id IS NOT NULL"),
        sa.UniqueConstraint("company_id", "identifier_id"),
        sa.Index("idx_supplier_code_candidates", "company_id", "supplier_id", "normalized_code"),
        sa.ForeignKeyConstraint(
            ["company_id", "source_evidence_id"],
            ["source_evidence.company_id", "source_evidence.evidence_id"],
            name="fk_identifier_source_evidence",
        ),
    )

    identifier_id: Mapped[UUID] = mapped_column(
        sa.Uuid,
        primary_key=True,
        server_default=sa.text("gen_random_uuid()"),
    )
    company_id: Mapped[UUID] = mapped_column(sa.Uuid)
    supplier_id: Mapped[UUID] = mapped_column(sa.Uuid)
    raw_code: Mapped[str] = mapped_column(sa.Text)
    normalized_code: Mapped[str | None] = mapped_column(sa.Text)
    product_id: Mapped[UUID | None] = mapped_column(sa.Uuid)
    variant_id: Mapped[UUID | None] = mapped_column(sa.Uuid)
    verification_status: Mapped[str] = mapped_column(
        sa.Text,
        server_default=sa.text("'unverified'"),
    )
    verified_by: Mapped[UUID | None] = mapped_column(sa.Uuid)
    verified_at: Mapped[datetime | None] = mapped_column(sa.DateTime(timezone=True))
    created_at: Mapped[datetime] = mapped_column(
        sa.DateTime(timezone=True),
        server_default=sa.text("now()"),
    )
    source_evidence_id: Mapped[UUID | None] = mapped_column(sa.Uuid)


class SourceEvidence(Base):
    __tablename__ = "source_evidence"
    __table_args__ = (
        sa.CheckConstraint("jsonb_typeof(locator) = 'object'"),
        sa.CheckConstraint("extraction_method IN ('deterministic','ocr','vision_ai','manual')"),
        sa.ForeignKeyConstraint(
            ["company_id", "file_id"],
            ["source_files.company_id", "source_files.file_id"],
        ),
        sa.UniqueConstraint("company_id", "evidence_id"),
        sa.Index("idx_evidence_file", "company_id", "file_id"),
    )

    evidence_id: Mapped[UUID] = mapped_column(
        sa.Uuid,
        primary_key=True,
        server_default=sa.text("gen_random_uuid()"),
    )
    company_id: Mapped[UUID] = mapped_column(sa.Uuid)
    file_id: Mapped[UUID] = mapped_column(sa.Uuid)
    locator: Mapped[dict[str, Any]] = mapped_column(
        JSONB,
        server_default=sa.text("'{}'::jsonb"),
        nullable=False,
    )
    raw_text: Mapped[str | None] = mapped_column(sa.Text)
    extraction_method: Mapped[str] = mapped_column(sa.Text)
    created_at: Mapped[datetime] = mapped_column(
        sa.DateTime(timezone=True),
        server_default=sa.text("now()"),
    )


class ProductDraft(Base):
    __tablename__ = "product_drafts"
    __table_args__ = (
        sa.CheckConstraint("jsonb_typeof(draft_payload) = 'object'"),
        sa.CheckConstraint("status IN ('pending_review','approved','rejected','superseded')"),
        sa.CheckConstraint(
            "rejection_reason IS NULL OR (status = 'rejected' AND length(btrim(rejection_reason)) BETWEEN 1 AND 1000)",
            name="ck_product_drafts_rejection_reason",
        ),
        sa.ForeignKeyConstraint(
            ["company_id", "import_item_id"],
            ["import_items.company_id", "import_items.item_id"],
        ),
        sa.ForeignKeyConstraint(
            ["company_id", "created_by"],
            ["company_members.company_id", "company_members.user_id"],
        ),
        sa.ForeignKeyConstraint(
            ["company_id", "proposed_product_id"],
            ["products.company_id", "products.product_id"],
        ),
        sa.ForeignKeyConstraint(
            ["company_id", "proposed_variant_id"],
            ["product_variants.company_id", "product_variants.variant_id"],
        ),
        sa.ForeignKeyConstraint(
            ["company_id", "proposed_product_id", "proposed_variant_id"],
            ["product_variants.company_id", "product_variants.product_id", "product_variants.variant_id"],
        ),
        sa.CheckConstraint("proposed_variant_id IS NULL OR proposed_product_id IS NOT NULL"),
        sa.UniqueConstraint("company_id", "draft_id"),
        sa.Index("idx_product_drafts_review_status", "company_id", "status", "import_item_id"),
        sa.Index(
            "uq_product_drafts_import_item",
            "company_id",
            "import_item_id",
            unique=True,
            postgresql_where=sa.text("import_item_id IS NOT NULL"),
        ),
    )

    draft_id: Mapped[UUID] = mapped_column(
        sa.Uuid,
        primary_key=True,
        server_default=sa.text("gen_random_uuid()"),
    )
    company_id: Mapped[UUID] = mapped_column(sa.Uuid, sa.ForeignKey("companies.company_id"))
    import_item_id: Mapped[UUID | None] = mapped_column(sa.Uuid)
    created_by: Mapped[UUID | None] = mapped_column(sa.Uuid)
    proposed_product_id: Mapped[UUID | None] = mapped_column(sa.Uuid)
    proposed_variant_id: Mapped[UUID | None] = mapped_column(sa.Uuid)
    draft_payload: Mapped[dict[str, Any]] = mapped_column(JSONB, nullable=False)
    status: Mapped[str] = mapped_column(sa.Text, server_default=sa.text("'pending_review'"))
    rejection_reason: Mapped[str | None] = mapped_column(sa.Text)
    created_at: Mapped[datetime] = mapped_column(
        sa.DateTime(timezone=True),
        server_default=sa.text("now()"),
    )


class ExtractedClaim(Base):
    __tablename__ = "extracted_claims"
    __table_args__ = (
        sa.CheckConstraint("confidence IS NULL OR (confidence BETWEEN 0 AND 1)"),
        sa.CheckConstraint(
            "verification_status IN ('unverified','verified','rejected','conflicting')",
        ),
        sa.ForeignKeyConstraint(
            ["company_id", "draft_id"],
            ["product_drafts.company_id", "product_drafts.draft_id"],
        ),
        sa.ForeignKeyConstraint(
            ["company_id", "evidence_id"],
            ["source_evidence.company_id", "source_evidence.evidence_id"],
        ),
        sa.UniqueConstraint("company_id", "claim_id"),
        sa.Index("idx_extracted_claims_review", "company_id", "draft_id", "attribute_path", "claim_id"),
    )

    claim_id: Mapped[UUID] = mapped_column(
        sa.Uuid,
        primary_key=True,
        server_default=sa.text("gen_random_uuid()"),
    )
    company_id: Mapped[UUID] = mapped_column(sa.Uuid)
    draft_id: Mapped[UUID] = mapped_column(sa.Uuid)
    evidence_id: Mapped[UUID] = mapped_column(sa.Uuid)
    attribute_path: Mapped[str] = mapped_column(sa.Text)
    proposed_value: Mapped[Any] = mapped_column(JSONB, nullable=False)
    confidence: Mapped[Decimal | None] = mapped_column(sa.Numeric(5, 4))
    verification_status: Mapped[str] = mapped_column(
        sa.Text,
        server_default=sa.text("'unverified'"),
    )
    created_at: Mapped[datetime] = mapped_column(
        sa.DateTime(timezone=True),
        server_default=sa.text("now()"),
    )


class ChangeSet(Base):
    __tablename__ = "change_sets"
    __table_args__ = (
        sa.CheckConstraint(
            "change_kind IN ('create_product','update_product','create_variant','update_variant')",
        ),
        sa.CheckConstraint("expected_product_revision IS NULL OR expected_product_revision >= 1"),
        sa.CheckConstraint("expected_variant_revision IS NULL OR expected_variant_revision >= 1"),
        sa.CheckConstraint("jsonb_typeof(operations) = 'array'"),
        sa.CheckConstraint(
            "jsonb_typeof(review_decisions) = 'array'",
            name="ck_change_sets_review_decisions_array",
        ),
        sa.CheckConstraint(
            "(review_decisions = '[]'::jsonb AND review_issues_sha256 IS NULL) OR ("
            "review_decisions <> '[]'::jsonb AND review_issues_sha256 IS NOT NULL "
            "AND review_issues_sha256 ~ '^[0-9a-f]{64}$' "
            "AND approved_by IS NOT NULL AND approved_at IS NOT NULL)",
            name="ck_change_sets_review_decisions_approval",
        ),
        sa.CheckConstraint(
            "status IN ('proposed','approved','rejected','published','conflicted')",
        ),
        sa.CheckConstraint(
            "rejection_reason IS NULL OR (status = 'rejected' AND length(btrim(rejection_reason)) BETWEEN 1 AND 1000)",
            name="ck_change_sets_rejection_reason",
        ),
        sa.ForeignKeyConstraint(
            ["company_id", "product_id"],
            ["products.company_id", "products.product_id"],
        ),
        sa.ForeignKeyConstraint(
            ["company_id", "product_id", "variant_id"],
            ["product_variants.company_id", "product_variants.product_id", "product_variants.variant_id"],
        ),
        sa.ForeignKeyConstraint(
            ["company_id", "requested_by"],
            ["company_members.company_id", "company_members.user_id"],
        ),
        sa.ForeignKeyConstraint(
            ["company_id", "approved_by"],
            ["company_members.company_id", "company_members.user_id"],
        ),
        sa.UniqueConstraint("company_id", "change_set_id"),
        sa.CheckConstraint(
            " (change_kind = 'create_product' AND product_id IS NULL AND variant_id IS "
            "NULL AND expected_product_revision IS NULL) OR (change_kind <> "
            "'create_product' AND product_id IS NOT NULL AND expected_product_revision "
            "IS NOT NULL) ",
        ),
        sa.CheckConstraint(
            "variant_id IS NULL OR (change_kind = 'update_variant' AND expected_variant_revision IS NOT NULL)",
        ),
        sa.CheckConstraint("change_kind <> 'update_variant' OR variant_id IS NOT NULL"),
        sa.CheckConstraint(
            "change_kind = 'update_variant' OR (variant_id IS NULL AND expected_variant_revision IS NULL)",
        ),
        sa.CheckConstraint(
            "status NOT IN ('approved','published') OR (approved_by IS NOT NULL AND approved_at IS NOT NULL)",
        ),
        sa.Index("idx_change_sets_review", "company_id", "status", "created_at"),
        sa.ForeignKeyConstraint(
            ["company_id", "draft_id"],
            ["product_drafts.company_id", "product_drafts.draft_id"],
            name="fk_change_sets_draft",
        ),
    )

    change_set_id: Mapped[UUID] = mapped_column(
        sa.Uuid,
        primary_key=True,
        server_default=sa.text("gen_random_uuid()"),
    )
    company_id: Mapped[UUID] = mapped_column(sa.Uuid, sa.ForeignKey("companies.company_id"))
    change_kind: Mapped[str] = mapped_column(sa.Text)
    product_id: Mapped[UUID | None] = mapped_column(sa.Uuid)
    variant_id: Mapped[UUID | None] = mapped_column(sa.Uuid)
    requested_by: Mapped[UUID] = mapped_column(sa.Uuid)
    expected_product_revision: Mapped[int | None] = mapped_column(sa.Integer)
    expected_variant_revision: Mapped[int | None] = mapped_column(sa.Integer)
    operations: Mapped[list[dict[str, Any]]] = mapped_column(JSONB, nullable=False)
    review_decisions: Mapped[list[dict[str, Any]]] = mapped_column(
        JSONB, server_default=sa.text("'[]'::jsonb"), nullable=False
    )
    review_issues_sha256: Mapped[str | None] = mapped_column(sa.CHAR(64))
    status: Mapped[str] = mapped_column(sa.Text, server_default=sa.text("'proposed'"))
    rejection_reason: Mapped[str | None] = mapped_column(sa.Text)
    approved_by: Mapped[UUID | None] = mapped_column(sa.Uuid)
    approved_at: Mapped[datetime | None] = mapped_column(sa.DateTime(timezone=True))
    published_at: Mapped[datetime | None] = mapped_column(sa.DateTime(timezone=True))
    created_at: Mapped[datetime] = mapped_column(
        sa.DateTime(timezone=True),
        server_default=sa.text("now()"),
    )
    draft_id: Mapped[UUID | None] = mapped_column(sa.Uuid)


class ProductVersion(Base):
    __tablename__ = "product_versions"
    __table_args__ = (
        sa.CheckConstraint("revision >= 1"),
        sa.CheckConstraint("jsonb_typeof(snapshot) = 'object'"),
        sa.ForeignKeyConstraint(
            ["company_id", "product_id"],
            ["products.company_id", "products.product_id"],
        ),
        sa.ForeignKeyConstraint(
            ["company_id", "change_set_id"],
            ["change_sets.company_id", "change_sets.change_set_id"],
        ),
        sa.UniqueConstraint("product_id", "revision"),
        sa.UniqueConstraint("company_id", "product_version_id"),
        sa.Index(
            "uq_product_versions_change_set",
            "company_id",
            "change_set_id",
            unique=True,
            postgresql_where=sa.text("change_set_id IS NOT NULL"),
        ),
    )

    product_version_id: Mapped[UUID] = mapped_column(
        sa.Uuid,
        primary_key=True,
        server_default=sa.text("gen_random_uuid()"),
    )
    company_id: Mapped[UUID] = mapped_column(sa.Uuid)
    product_id: Mapped[UUID] = mapped_column(sa.Uuid)
    revision: Mapped[int] = mapped_column(sa.Integer)
    snapshot: Mapped[dict[str, Any]] = mapped_column(JSONB, nullable=False)
    change_set_id: Mapped[UUID | None] = mapped_column(sa.Uuid)
    created_at: Mapped[datetime] = mapped_column(
        sa.DateTime(timezone=True),
        server_default=sa.text("now()"),
    )


class VariantVersion(Base):
    __tablename__ = "variant_versions"
    __table_args__ = (
        sa.CheckConstraint("revision >= 1"),
        sa.CheckConstraint("jsonb_typeof(snapshot) = 'object'"),
        sa.ForeignKeyConstraint(
            ["company_id", "variant_id"],
            ["product_variants.company_id", "product_variants.variant_id"],
        ),
        sa.ForeignKeyConstraint(
            ["company_id", "change_set_id"],
            ["change_sets.company_id", "change_sets.change_set_id"],
        ),
        sa.UniqueConstraint("variant_id", "revision"),
        sa.UniqueConstraint("company_id", "variant_version_id"),
    )

    variant_version_id: Mapped[UUID] = mapped_column(
        sa.Uuid,
        primary_key=True,
        server_default=sa.text("gen_random_uuid()"),
    )
    company_id: Mapped[UUID] = mapped_column(sa.Uuid)
    variant_id: Mapped[UUID] = mapped_column(sa.Uuid)
    revision: Mapped[int] = mapped_column(sa.Integer)
    snapshot: Mapped[dict[str, Any]] = mapped_column(JSONB, nullable=False)
    change_set_id: Mapped[UUID | None] = mapped_column(sa.Uuid)
    created_at: Mapped[datetime] = mapped_column(
        sa.DateTime(timezone=True),
        server_default=sa.text("now()"),
    )


class PublishedClaimLink(Base):
    __tablename__ = "published_claim_links"
    __table_args__ = (
        sa.ForeignKeyConstraint(
            ["company_id", "product_version_id"],
            ["product_versions.company_id", "product_versions.product_version_id"],
        ),
        sa.ForeignKeyConstraint(
            ["company_id", "variant_version_id"],
            ["variant_versions.company_id", "variant_versions.variant_version_id"],
        ),
        sa.ForeignKeyConstraint(
            ["company_id", "claim_id"],
            ["extracted_claims.company_id", "extracted_claims.claim_id"],
        ),
        sa.CheckConstraint("num_nonnulls(product_version_id, variant_version_id) = 1"),
    )

    link_id: Mapped[UUID] = mapped_column(
        sa.Uuid,
        primary_key=True,
        server_default=sa.text("gen_random_uuid()"),
    )
    company_id: Mapped[UUID] = mapped_column(sa.Uuid)
    product_version_id: Mapped[UUID | None] = mapped_column(sa.Uuid)
    variant_version_id: Mapped[UUID | None] = mapped_column(sa.Uuid)
    claim_id: Mapped[UUID] = mapped_column(sa.Uuid)
    attribute_path: Mapped[str] = mapped_column(sa.Text)


class AgentTask(Base):
    __tablename__ = "agent_tasks"
    __table_args__ = (
        sa.CheckConstraint(
            "status IN ('queued','running','waiting_for_review','waiting_for_input','paused',"
            "'succeeded','failed','cancelled')",
            name="agent_tasks_status_check",
        ),
        sa.CheckConstraint(
            "task_kind IN ('legacy','product_ingestion','catalog_edit','sourcing','diagnose')",
            name="ck_agent_tasks_kind",
        ),
        sa.CheckConstraint(
            "jsonb_typeof(input_payload) = 'object' AND jsonb_typeof(resume_payload) = 'object'",
            name="ck_agent_tasks_inputs",
        ),
        sa.CheckConstraint("provider_override = 'fallback'", name="ck_agent_tasks_provider_override"),
        sa.CheckConstraint(
            "task_kind = 'legacy' OR (num_nonnulls(lease_token, lease_expires_at) = "
            "CASE WHEN status = 'running' THEN 2 ELSE 0 END)",
            name="ck_agent_tasks_lease",
        ),
        sa.CheckConstraint(
            "steps_used BETWEEN 0 AND max_steps AND model_calls_used BETWEEN 0 AND max_model_calls "
            "AND tool_calls_used BETWEEN 0 AND max_tool_calls AND tokens_used BETWEEN 0 AND max_tokens "
            "AND cost_micros_used BETWEEN 0 AND max_cost_micros AND step_attempts >= 0",
            name="ck_agent_tasks_budget",
        ),
        sa.ForeignKeyConstraint(
            ["company_id", "requested_by"],
            ["company_members.company_id", "company_members.user_id"],
        ),
        sa.UniqueConstraint("company_id", "task_id"),
        sa.Index("idx_agent_tasks_requester", "company_id", "requested_by", "created_at", "task_id"),
        sa.Index(
            "idx_agent_tasks_queue",
            "next_available_at",
            "task_id",
            postgresql_where=sa.text("status = 'queued' AND task_kind <> 'legacy'"),
        ),
        sa.Index(
            "idx_agent_tasks_lease",
            "lease_expires_at",
            "task_id",
            postgresql_where=sa.text("status = 'running' AND task_kind <> 'legacy'"),
        ),
    )

    task_id: Mapped[UUID] = mapped_column(
        sa.Uuid,
        primary_key=True,
        server_default=sa.text("gen_random_uuid()"),
    )
    company_id: Mapped[UUID] = mapped_column(sa.Uuid, sa.ForeignKey("companies.company_id"))
    requested_by: Mapped[UUID] = mapped_column(sa.Uuid)
    task_goal: Mapped[str] = mapped_column(sa.Text)
    task_kind: Mapped[str] = mapped_column(sa.Text, server_default=sa.text("'legacy'"))
    status: Mapped[str] = mapped_column(sa.Text, server_default=sa.text("'queued'"))
    current_step: Mapped[str | None] = mapped_column(sa.Text)
    source_file_ids: Mapped[list[UUID]] = mapped_column(sa.ARRAY(sa.Uuid), server_default=sa.text("'{}'::uuid[]"))
    input_payload: Mapped[dict[str, Any]] = mapped_column(JSONB, server_default=sa.text("'{}'::jsonb"))
    resume_payload: Mapped[dict[str, Any]] = mapped_column(JSONB, server_default=sa.text("'{}'::jsonb"))
    result_payload: Mapped[dict[str, Any] | None] = mapped_column(JSONB(none_as_null=True), nullable=True)
    provider_override: Mapped[str | None] = mapped_column(sa.Text)
    error_code: Mapped[str | None] = mapped_column(sa.Text)
    lease_token: Mapped[UUID | None] = mapped_column(sa.Uuid)
    lease_expires_at: Mapped[datetime | None] = mapped_column(sa.DateTime(timezone=True))
    step_attempts: Mapped[int] = mapped_column(sa.Integer, server_default=sa.text("0"))
    steps_used: Mapped[int] = mapped_column(sa.Integer, server_default=sa.text("0"))
    model_calls_used: Mapped[int] = mapped_column(sa.Integer, server_default=sa.text("0"))
    tool_calls_used: Mapped[int] = mapped_column(sa.Integer, server_default=sa.text("0"))
    tokens_used: Mapped[int] = mapped_column(sa.Integer, server_default=sa.text("0"))
    cost_micros_used: Mapped[int] = mapped_column(sa.BigInteger, server_default=sa.text("0"))
    max_steps: Mapped[int] = mapped_column(sa.Integer, server_default=sa.text("240"))
    max_model_calls: Mapped[int] = mapped_column(sa.Integer, server_default=sa.text("12"))
    max_tool_calls: Mapped[int] = mapped_column(sa.Integer, server_default=sa.text("240"))
    max_tokens: Mapped[int] = mapped_column(sa.Integer, server_default=sa.text("160000"))
    max_cost_micros: Mapped[int] = mapped_column(sa.BigInteger, server_default=sa.text("2000000"))
    workshop_sequence: Mapped[int] = mapped_column(sa.BigInteger, server_default=sa.text("0"))
    next_available_at: Mapped[datetime] = mapped_column(sa.DateTime(timezone=True), server_default=sa.text("now()"))
    deadline_at: Mapped[datetime] = mapped_column(
        sa.DateTime(timezone=True), server_default=sa.text("now() + interval '7 days'")
    )
    finished_at: Mapped[datetime | None] = mapped_column(sa.DateTime(timezone=True))
    created_at: Mapped[datetime] = mapped_column(
        sa.DateTime(timezone=True),
        server_default=sa.text("now()"),
    )
    updated_at: Mapped[datetime] = mapped_column(
        sa.DateTime(timezone=True),
        server_default=sa.text("now()"),
    )


class AgentExecution(Base):
    __tablename__ = "agent_executions"
    __table_args__ = (
        sa.ForeignKeyConstraint(["company_id", "task_id"], ["agent_tasks.company_id", "agent_tasks.task_id"]),
        sa.CheckConstraint(
            "status IN ('running','succeeded','failed','interrupted')", name="ck_agent_executions_status"
        ),
        sa.CheckConstraint("(status = 'running') = (finished_at IS NULL)", name="ck_agent_executions_finished"),
        sa.CheckConstraint("attempt > 0", name="ck_agent_executions_attempt"),
        sa.CheckConstraint("jsonb_typeof(trace_payload) = 'array'", name="ck_agent_executions_trace"),
        sa.Index("idx_agent_executions_task", "company_id", "task_id", "started_at", "execution_id"),
    )

    execution_id: Mapped[UUID] = mapped_column(sa.Uuid, primary_key=True)
    company_id: Mapped[UUID] = mapped_column(sa.Uuid)
    task_id: Mapped[UUID] = mapped_column(sa.Uuid)
    role: Mapped[str] = mapped_column(sa.Text)
    step: Mapped[str] = mapped_column(sa.Text)
    status: Mapped[str] = mapped_column(sa.Text, server_default=sa.text("'running'"))
    attempt: Mapped[int] = mapped_column(sa.Integer)
    trace_payload: Mapped[list[dict[str, Any]]] = mapped_column(JSONB, server_default=sa.text("'[]'::jsonb"))
    started_at: Mapped[datetime] = mapped_column(sa.DateTime(timezone=True), server_default=sa.text("now()"))
    finished_at: Mapped[datetime | None] = mapped_column(sa.DateTime(timezone=True))
    error_code: Mapped[str | None] = mapped_column(sa.Text)


class AgentWorkshopEvent(Base):
    __tablename__ = "agent_workshop_events"
    __table_args__ = (
        sa.ForeignKeyConstraint(
            ["company_id", "task_id"], ["agent_tasks.company_id", "agent_tasks.task_id"], ondelete="CASCADE"
        ),
        sa.CheckConstraint("sequence > 0", name="ck_agent_workshop_sequence"),
        sa.CheckConstraint("origin IN ('langgraph','baseline','worker')", name="ck_agent_workshop_origin"),
    )

    company_id: Mapped[UUID] = mapped_column(sa.Uuid, primary_key=True)
    task_id: Mapped[UUID] = mapped_column(sa.Uuid, primary_key=True)
    sequence: Mapped[int] = mapped_column(sa.BigInteger, primary_key=True, autoincrement=False)
    recorded_at: Mapped[datetime] = mapped_column(
        sa.DateTime(timezone=True), server_default=sa.text("clock_timestamp()")
    )
    event_type: Mapped[str] = mapped_column(sa.String(40))
    status: Mapped[str] = mapped_column(sa.String(32))
    origin: Mapped[str] = mapped_column(sa.String(16))
    role: Mapped[str | None] = mapped_column(sa.String(32))
    target_role: Mapped[str | None] = mapped_column(sa.String(32))
    step: Mapped[str | None] = mapped_column(sa.String(100))
    tool_name: Mapped[str | None] = mapped_column(sa.String(100))
    error_code: Mapped[str | None] = mapped_column(sa.String(100))
    operation_id: Mapped[UUID | None] = mapped_column(sa.Uuid)
    execution_id: Mapped[UUID | None] = mapped_column(sa.Uuid)


class OutboxEvent(Base):
    __tablename__ = "outbox_events"
    __table_args__ = (
        sa.CheckConstraint("jsonb_typeof(payload) = 'object'"),
        sa.CheckConstraint("delivery_attempts >= 0"),
        sa.Index(
            "idx_outbox_unpublished",
            "available_at",
            "created_at",
            postgresql_where=sa.text("published_at IS NULL"),
        ),
    )

    event_id: Mapped[UUID] = mapped_column(
        sa.Uuid,
        primary_key=True,
        server_default=sa.text("gen_random_uuid()"),
    )
    company_id: Mapped[UUID] = mapped_column(sa.Uuid, sa.ForeignKey("companies.company_id"))
    event_type: Mapped[str] = mapped_column(sa.Text)
    aggregate_id: Mapped[UUID] = mapped_column(sa.Uuid)
    payload: Mapped[dict[str, Any]] = mapped_column(
        JSONB,
        server_default=sa.text("'{}'::jsonb"),
        nullable=False,
    )
    created_at: Mapped[datetime] = mapped_column(
        sa.DateTime(timezone=True),
        server_default=sa.text("now()"),
    )
    published_at: Mapped[datetime | None] = mapped_column(sa.DateTime(timezone=True))
    delivery_attempts: Mapped[int] = mapped_column(sa.Integer, server_default=sa.text("0"))
    available_at: Mapped[datetime] = mapped_column(
        sa.DateTime(timezone=True),
        server_default=sa.text("now()"),
    )


class IdempotencyRecord(Base):
    __tablename__ = "idempotency_records"
    __table_args__ = (
        sa.CheckConstraint("request_sha256 ~ '^[0-9a-f]{64}$'"),
        sa.CheckConstraint("status IN ('in_progress','succeeded','failed')"),
        sa.UniqueConstraint("company_id", "operation_scope", "idempotency_key"),
    )

    idempotency_id: Mapped[UUID] = mapped_column(
        sa.Uuid,
        primary_key=True,
        server_default=sa.text("gen_random_uuid()"),
    )
    company_id: Mapped[UUID] = mapped_column(sa.Uuid, sa.ForeignKey("companies.company_id"))
    operation_scope: Mapped[str] = mapped_column(sa.Text)
    idempotency_key: Mapped[str] = mapped_column(sa.Text)
    request_sha256: Mapped[str] = mapped_column(sa.CHAR(64))
    status: Mapped[str] = mapped_column(sa.Text, server_default=sa.text("'in_progress'"))
    response_payload: Mapped[dict[str, Any] | None] = mapped_column(JSONB(none_as_null=True), nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        sa.DateTime(timezone=True),
        server_default=sa.text("now()"),
    )
    updated_at: Mapped[datetime] = mapped_column(
        sa.DateTime(timezone=True),
        server_default=sa.text("now()"),
    )


class AuditLog(Base):
    __tablename__ = "audit_logs"
    __table_args__ = (
        sa.ForeignKeyConstraint(
            ["company_id", "actor_user_id"],
            ["company_members.company_id", "company_members.user_id"],
        ),
        sa.CheckConstraint("actor_user_id IS NOT NULL OR actor_agent IS NOT NULL"),
        sa.Index(
            "idx_audit_entity",
            "company_id",
            "entity_type",
            "entity_id",
            sa.text("occurred_at DESC"),
        ),
    )

    audit_id: Mapped[UUID] = mapped_column(
        sa.Uuid,
        primary_key=True,
        server_default=sa.text("gen_random_uuid()"),
    )
    company_id: Mapped[UUID] = mapped_column(sa.Uuid, sa.ForeignKey("companies.company_id"))
    actor_user_id: Mapped[UUID | None] = mapped_column(sa.Uuid)
    actor_agent: Mapped[str | None] = mapped_column(sa.Text)
    action: Mapped[str] = mapped_column(sa.Text)
    entity_type: Mapped[str] = mapped_column(sa.Text)
    entity_id: Mapped[UUID | None] = mapped_column(sa.Uuid)
    before_data: Mapped[dict[str, Any] | None] = mapped_column(JSONB(none_as_null=True), nullable=True)
    after_data: Mapped[dict[str, Any] | None] = mapped_column(JSONB(none_as_null=True), nullable=True)
    request_id: Mapped[str | None] = mapped_column(sa.Text)
    occurred_at: Mapped[datetime] = mapped_column(
        sa.DateTime(timezone=True),
        server_default=sa.text("now()"),
    )


Sku = SKU
