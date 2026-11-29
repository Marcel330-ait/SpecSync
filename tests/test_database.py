"""PostgreSQL invariants exercised through a real migrated database."""

from datetime import UTC, datetime
from uuid import UUID, uuid4

import pytest
import sqlalchemy as sa
from specsync.models import (
    SKU,
    AppUser,
    AuditLog,
    Company,
    CompanyMember,
    ImportItem,
    ImportJob,
    Product,
    ProductDraft,
    ProductVariant,
    ProductVersion,
    SourceEvidence,
    SourceFile,
    Supplier,
    SupplierIdentifier,
)
from sqlalchemy.exc import DBAPIError, IntegrityError
from sqlalchemy.orm import Session


def tenant(session: Session) -> tuple[Company, AppUser]:
    company = Company(name="Sample company")
    owner = AppUser(auth_subject=f"test:{uuid4()}", display_name="Database test owner")
    session.add_all([company, owner])
    session.flush()
    session.add(CompanyMember(company_id=company.company_id, user_id=owner.user_id, role="owner"))
    session.flush()
    return company, owner


def source_file(company_id: UUID, owner_id: UUID, supplier_id: UUID | None = None) -> SourceFile:
    return SourceFile(
        company_id=company_id,
        supplier_id=supplier_id,
        original_filename="example.csv",
        content_type="text/csv",
        byte_size=42,
        sha256="a" * 64,
        object_key=f"originals/{company_id}/{uuid4()}",
        state="available",
        uploaded_by=owner_id,
        available_at=datetime.now(UTC),
    )


def test_postgres_rejects_cross_tenant_supplier_and_wrong_product_variant(db_factory):
    with db_factory.begin() as session:
        tenant_a, owner_a = tenant(session)
        tenant_b, _ = tenant(session)
        supplier_a = Supplier(company_id=tenant_a.company_id, display_name="Factory A")
        supplier_b = Supplier(company_id=tenant_b.company_id, display_name="Factory B")
        jacket = Product(company_id=tenant_a.company_id, name="Jacket")
        shirt = Product(company_id=tenant_a.company_id, name="Shirt")
        session.add_all([supplier_a, supplier_b, jacket, shirt])
        session.flush()

        variant = ProductVariant(company_id=tenant_a.company_id, product_id=shirt.product_id)
        session.add(variant)
        session.flush()

        with pytest.raises(IntegrityError) as cross_tenant, session.begin_nested():
            session.add(source_file(tenant_a.company_id, owner_a.user_id, supplier_b.supplier_id))
            session.flush()
        assert cross_tenant.value.orig.sqlstate == "23503"

        with pytest.raises(IntegrityError) as wrong_product, session.begin_nested():
            session.add(
                SupplierIdentifier(
                    company_id=tenant_a.company_id,
                    supplier_id=supplier_a.supplier_id,
                    raw_code="T-100",
                    product_id=jacket.product_id,
                    variant_id=variant.variant_id,
                )
            )
            session.flush()
        assert wrong_product.value.orig.sqlstate == "23503"


def test_external_supplier_code_can_match_multiple_products_but_sku_is_company_unique(db_factory):
    with db_factory.begin() as session:
        company, _ = tenant(session)
        supplier = Supplier(company_id=company.company_id, display_name="Factory")
        products = [
            Product(company_id=company.company_id, name="Wool blazer"),
            Product(company_id=company.company_id, name="Linen blazer"),
        ]
        session.add_all([supplier, *products])
        session.flush()

        variants = [
            ProductVariant(company_id=company.company_id, product_id=product.product_id) for product in products
        ]
        session.add_all(variants)
        session.flush()
        for variant in variants:
            session.add(
                SupplierIdentifier(
                    company_id=company.company_id,
                    supplier_id=supplier.supplier_id,
                    raw_code="SAME-SUPPLIER-CODE",
                    normalized_code="same-supplier-code",
                    product_id=variant.product_id,
                    variant_id=variant.variant_id,
                )
            )
        session.add(
            SKU(
                company_id=company.company_id,
                variant_id=variants[0].variant_id,
                internal_sku_code="INTERNAL-100",
            )
        )
        session.flush()
        matches = session.scalars(
            sa.select(SupplierIdentifier).where(
                SupplierIdentifier.company_id == company.company_id,
                SupplierIdentifier.supplier_id == supplier.supplier_id,
                SupplierIdentifier.normalized_code == "same-supplier-code",
            )
        ).all()
        assert {match.product_id for match in matches} == {product.product_id for product in products}

        with pytest.raises(IntegrityError) as duplicate_sku, session.begin_nested():
            session.add(
                SKU(
                    company_id=company.company_id,
                    variant_id=variants[1].variant_id,
                    internal_sku_code="INTERNAL-100",
                )
            )
            session.flush()
        assert duplicate_sku.value.orig.sqlstate == "23505"


def test_original_evidence_versions_and_audit_cannot_be_rewritten(db_factory):
    with db_factory.begin() as session:
        company, owner = tenant(session)
        original = source_file(company.company_id, owner.user_id)
        product = Product(company_id=company.company_id, name="Jacket")
        session.add_all([original, product])
        session.flush()
        evidence = SourceEvidence(
            company_id=company.company_id,
            file_id=original.file_id,
            locator={"row": 2, "column": "A"},
            raw_text="Jacket",
            extraction_method="deterministic",
        )
        version = ProductVersion(
            company_id=company.company_id,
            product_id=product.product_id,
            revision=1,
            snapshot={"name": "Jacket"},
        )
        audit = AuditLog(
            company_id=company.company_id,
            actor_user_id=owner.user_id,
            action="product_published",
            entity_type="product",
            entity_id=product.product_id,
        )
        session.add_all([evidence, version, audit])
        session.flush()
        forbidden_operations = (
            sa.update(SourceFile).where(SourceFile.file_id == original.file_id).values(sha256="b" * 64),
            sa.delete(SourceFile).where(SourceFile.file_id == original.file_id),
            sa.update(SourceEvidence)
            .where(SourceEvidence.evidence_id == evidence.evidence_id)
            .values(raw_text="Rewritten"),
            sa.update(ProductVersion)
            .where(ProductVersion.product_version_id == version.product_version_id)
            .values(snapshot={"name": "Rewritten"}),
            sa.delete(AuditLog).where(AuditLog.audit_id == audit.audit_id),
        )
        for operation in forbidden_operations:
            with pytest.raises(DBAPIError) as immutable, session.begin_nested():
                session.execute(operation)
            assert immutable.value.orig.sqlstate == "55000"
        assert session.get(SourceFile, original.file_id).sha256 == "a" * 64
        assert session.get(ProductVersion, version.product_version_id).snapshot == {"name": "Jacket"}


def test_retry_cannot_insert_a_second_draft_for_the_same_import_item(db_factory):
    with db_factory.begin() as session:
        company, owner = tenant(session)
        original = source_file(company.company_id, owner.user_id)
        session.add(original)
        session.flush()
        job = ImportJob(
            company_id=company.company_id,
            file_id=original.file_id,
            created_by=owner.user_id,
        )
        session.add(job)
        session.flush()
        item = ImportItem(
            company_id=company.company_id,
            job_id=job.job_id,
            item_locator="sheet=Products;row=2",
            unit_payload={"name": "Jacket"},
        )
        session.add(item)
        session.flush()
        draft_data = {
            "company_id": company.company_id,
            "import_item_id": item.item_id,
            "draft_payload": {"name": "Jacket"},
        }
        session.add(ProductDraft(**draft_data))
        session.flush()

        with pytest.raises(IntegrityError) as duplicate_draft, session.begin_nested():
            session.add(ProductDraft(**draft_data))
            session.flush()
        assert duplicate_draft.value.orig.sqlstate == "23505"
