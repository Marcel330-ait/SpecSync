from datetime import UTC, datetime, timedelta
from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Query, Response
from fastapi.encoders import jsonable_encoder
from sqlalchemy import and_, or_, select, update
from sqlalchemy.orm import Session

from .auth import CurrentActor, require_publish
from .common import ApiError, DbSession, IdempotencyKey, audit, idempotent
from .models import (
    SKU,
    Category,
    ExtractedClaim,
    Product,
    ProductVariant,
    ProductVersion,
    PublishedClaimLink,
    SourceEvidence,
    SourceFile,
    Supplier,
    SupplierIdentifier,
    VariantVersion,
)
from .schemas import (
    CategoryView,
    ProductResults,
    ProductSourceResults,
    ProductVersionView,
    ProductView,
    SupplierIn,
    SupplierView,
)

router = APIRouter()
RESTORE_WINDOW = timedelta(days=90)


def get_product(db: Session, company_id: UUID, product_id: UUID, *, lock=False, include_deleted=False) -> Product:
    query = select(Product).where(Product.product_id == product_id, Product.company_id == company_id)
    if not include_deleted:
        query = query.where(Product.deleted_at.is_(None))
    product = db.scalar(query.with_for_update() if lock else query)
    if product is None:
        raise ApiError(404, "product_not_found", "Product not found")
    return product


def product_summary(product: Product) -> dict:
    return {
        "product_id": product.product_id,
        "name": product.name,
        "revision": product.revision,
        "category_id": product.category_id,
    }


def variant_detail(variant: ProductVariant, skus: list[SKU]) -> dict:
    return {
        "variant_id": variant.variant_id,
        "revision": variant.revision,
        "color_label": variant.color_label,
        "material_details": variant.material_details,
        "specifications": variant.specifications,
        "skus": [
            {
                "sku_id": sku.sku_id,
                "internal_sku_code": sku.internal_sku_code,
                "size_label": sku.size_label,
                "packaging_spec": sku.packaging_spec,
                "status": sku.status,
            }
            for sku in skus
        ],
    }


def product_detail(db: Session, product: Product) -> dict:
    variants = db.scalars(
        select(ProductVariant)
        .where(
            ProductVariant.company_id == product.company_id,
            ProductVariant.product_id == product.product_id,
            ProductVariant.deleted_at.is_(None),
        )
        .order_by(ProductVariant.variant_id)
    ).all()
    skus_by_variant = {variant.variant_id: [] for variant in variants}
    if skus_by_variant:
        skus = db.scalars(
            select(SKU)
            .where(SKU.company_id == product.company_id, SKU.variant_id.in_(skus_by_variant))
            .order_by(SKU.sku_id)
        )
        for sku in skus:
            skus_by_variant[sku.variant_id].append(sku)
    codes = db.scalars(
        select(SupplierIdentifier)
        .where(
            SupplierIdentifier.company_id == product.company_id,
            SupplierIdentifier.product_id == product.product_id,
            SupplierIdentifier.verification_status == "verified",
        )
        .order_by(SupplierIdentifier.identifier_id)
    )
    return {
        **product_summary(product),
        "description": product.description,
        "lifecycle_status": product.lifecycle_status,
        "deleted_at": product.deleted_at,
        "variants": [variant_detail(variant, skus_by_variant[variant.variant_id]) for variant in variants],
        "supplier_identifiers": [
            {
                "supplier_id": code.supplier_id,
                "raw_code": code.raw_code,
                "variant_id": code.variant_id,
            }
            for code in codes
        ],
    }


def revise_product(db: Session, product: Product, expected: int, **values) -> None:
    updated = db.execute(
        update(Product)
        .where(
            Product.company_id == product.company_id,
            Product.product_id == product.product_id,
            Product.revision == expected,
        )
        .values(**values, revision=expected + 1, updated_at=datetime.now(UTC))
        .execution_options(synchronize_session=False)
    )
    if updated.rowcount != 1:
        raise ApiError(409, "revision_conflict", "The product revision has changed")
    db.refresh(product)


def product_version(db: Session, product: Product, change_set_id: UUID | None = None) -> ProductVersion:
    version = ProductVersion(
        company_id=product.company_id,
        product_id=product.product_id,
        change_set_id=change_set_id,
        revision=product.revision,
        snapshot=jsonable_encoder(product_detail(db, product)),
    )
    db.add(version)
    db.flush()
    return version


def supplier_view(supplier: Supplier) -> dict:
    return {
        "supplier_id": supplier.supplier_id,
        "display_name": supplier.display_name,
        "notes": supplier.notes,
    }


@router.get("/suppliers", response_model=list[SupplierView], tags=["Suppliers"], operation_id="listSuppliers")
def list_suppliers(db: DbSession, actor: CurrentActor) -> list[dict]:
    suppliers = db.scalars(
        select(Supplier)
        .where(Supplier.company_id == actor.company_id)
        .order_by(Supplier.display_name, Supplier.supplier_id)
    )
    return [supplier_view(supplier) for supplier in suppliers]


@router.get("/suppliers/{supplier_id}", response_model=SupplierView, tags=["Suppliers"], operation_id="getSupplier")
def read_supplier(supplier_id: UUID, db: DbSession, actor: CurrentActor) -> dict:
    supplier = db.scalar(
        select(Supplier).where(Supplier.company_id == actor.company_id, Supplier.supplier_id == supplier_id)
    )
    if supplier is None:
        raise ApiError(404, "supplier_not_found", "Supplier not found")
    return supplier_view(supplier)


@router.get("/categories", response_model=list[CategoryView], tags=["Products"], operation_id="listCategories")
def list_categories(db: DbSession, actor: CurrentActor) -> list[Category]:
    return list(db.scalars(select(Category).where(Category.company_id == actor.company_id).order_by(Category.name)))


@router.post(
    "/suppliers", status_code=201, response_model=SupplierView, tags=["Suppliers"], operation_id="createSupplier"
)
def create_supplier(body: SupplierIn, db: DbSession, actor: CurrentActor, key: IdempotencyKey) -> dict:
    def create() -> dict:
        supplier = Supplier(company_id=actor.company_id, **body.model_dump())
        db.add(supplier)
        db.flush()
        view = supplier_view(supplier)
        audit(db, actor, "supplier.created", "supplier", supplier.supplier_id, after=view)
        return view

    result = idempotent(db, actor, "supplier.create", key, body.model_dump(), create)
    db.commit()
    return result


def normalize_supplier_code(code: str) -> str:
    return code.strip().casefold()


def supplier_match(company_id: UUID, supplier_id: UUID | None, code: str | None):
    pattern = select(SupplierIdentifier.identifier_id).where(
        SupplierIdentifier.company_id == company_id,
        SupplierIdentifier.product_id == Product.product_id,
        SupplierIdentifier.verification_status == "verified",
    )
    if supplier_id is not None:
        pattern = pattern.where(SupplierIdentifier.supplier_id == supplier_id)
    if code is not None:
        pattern = pattern.where(SupplierIdentifier.normalized_code == normalize_supplier_code(code))
    return pattern.exists()


@router.get("/products", response_model=ProductResults, tags=["Products"], operation_id="searchProducts")
def search_products(
    db: DbSession,
    actor: CurrentActor,
    q: str | None = Query(None, max_length=300),
    supplier_id: UUID | None = None,
    supplier_code: str | None = Query(None, min_length=1, max_length=500),
    limit: int = Query(20, ge=1, le=100),
    cursor: UUID | None = None,
    category_id: UUID | None = None,
) -> dict:
    return find_products(db, actor.company_id, q, supplier_id, supplier_code, limit, cursor, category_id)


def find_products(
    db: Session,
    company_id: UUID,
    q: str | None,
    supplier_id: UUID | None,
    supplier_code: str | None,
    limit: int,
    cursor: UUID | None,
    category_id: UUID | None,
    *,
    product_id: UUID | None = None,
) -> dict:
    query = select(Product).where(Product.company_id == company_id, Product.deleted_at.is_(None))
    if product_id is not None:
        query = query.where(Product.product_id == product_id)
    if category_id is not None:
        query = query.where(Product.category_id == category_id)
    if supplier_id or supplier_code:
        query = query.where(supplier_match(company_id, supplier_id, supplier_code))
    if q and q.strip():
        query = query.where(
            or_(
                Product.name.icontains(q.strip(), autoescape=True),
                supplier_match(company_id, supplier_id, q),
            )
        )
    if cursor is not None:
        query = query.where(Product.product_id > cursor)
    products = db.scalars(query.order_by(Product.product_id).limit(limit + 1)).all()
    return {
        "items": [product_summary(product) for product in products[:limit]],
        "next_cursor": products[limit - 1].product_id if len(products) > limit else None,
    }


@router.get("/products/{product_id}", response_model=ProductView, tags=["Products"], operation_id="getProduct")
def read_product(product_id: UUID, db: DbSession, actor: CurrentActor) -> dict:
    return product_detail(db, get_product(db, actor.company_id, product_id))


@router.get(
    "/products/{product_id}/versions",
    response_model=list[ProductVersionView],
    tags=["Products"],
    operation_id="getProductVersions",
)
def read_versions(product_id: UUID, db: DbSession, actor: CurrentActor) -> list[dict]:
    get_product(db, actor.company_id, product_id, include_deleted=True)
    versions = db.scalars(
        select(ProductVersion)
        .where(ProductVersion.company_id == actor.company_id, ProductVersion.product_id == product_id)
        .order_by(ProductVersion.revision.desc())
    )
    return [
        {
            "revision": entry.revision,
            "snapshot": entry.snapshot,
            "created_at": entry.created_at,
            "change_set_id": entry.change_set_id,
        }
        for entry in versions
    ]


@router.get(
    "/products/{product_id}/sources",
    response_model=ProductSourceResults,
    tags=["Products"],
    operation_id="listProductSources",
)
def read_product_sources(
    product_id: UUID,
    db: DbSession,
    actor: CurrentActor,
    revision: Annotated[int | None, Query(ge=1)] = None,
    cursor: UUID | None = None,
    limit: Annotated[int, Query(ge=1, le=100)] = 20,
) -> dict:
    get_product(db, actor.company_id, product_id)
    product_versions = select(ProductVersion).where(
        ProductVersion.company_id == actor.company_id, ProductVersion.product_id == product_id
    )
    if revision is not None:
        product_versions = product_versions.where(ProductVersion.revision == revision)
    product_links = product_versions.with_only_columns(ProductVersion.product_version_id)
    variant_links = select(VariantVersion.variant_version_id).where(
        VariantVersion.company_id == actor.company_id,
        VariantVersion.change_set_id.in_(product_versions.with_only_columns(ProductVersion.change_set_id)),
    )
    verified_files = (
        select(SourceEvidence.file_id)
        .join(
            ExtractedClaim,
            and_(
                ExtractedClaim.company_id == SourceEvidence.company_id,
                ExtractedClaim.evidence_id == SourceEvidence.evidence_id,
            ),
        )
        .join(
            PublishedClaimLink,
            and_(
                PublishedClaimLink.company_id == ExtractedClaim.company_id,
                PublishedClaimLink.claim_id == ExtractedClaim.claim_id,
            ),
        )
        .where(
            SourceEvidence.company_id == actor.company_id,
            or_(
                PublishedClaimLink.product_version_id.in_(product_links),
                PublishedClaimLink.variant_version_id.in_(variant_links),
            ),
        )
    )
    query = select(SourceFile).where(
        SourceFile.company_id == actor.company_id,
        SourceFile.state == "available",
        SourceFile.file_id.in_(verified_files),
    )
    if cursor is not None:
        query = query.where(SourceFile.file_id > cursor)
    files = list(db.scalars(query.order_by(SourceFile.file_id).limit(limit + 1)))
    return {"items": files[:limit], "next_cursor": files[limit - 1].file_id if len(files) > limit else None}


@router.delete("/products/{product_id}", status_code=204, tags=["Products"], operation_id="softDeleteProduct")
def delete_product(product_id: UUID, db: DbSession, actor: CurrentActor, key: IdempotencyKey) -> Response:
    def delete() -> dict:
        product = get_product(db, actor.company_id, product_id, lock=True)
        require_publish(db, actor.company_id, actor.user_id, {product.category_id})
        before = product_detail(db, product)
        revise_product(db, product, product.revision, deleted_at=datetime.now(UTC))
        version = product_version(db, product)
        audit(db, actor, "product.deleted", "product", product_id, before=before, after=version.snapshot)
        return {}

    idempotent(db, actor, "product.delete", key, {"product_id": product_id}, delete)
    db.commit()
    return Response(status_code=204)


@router.post(
    "/products/{product_id}/restore", response_model=ProductView, tags=["Products"], operation_id="restoreProduct"
)
def restore_product(product_id: UUID, db: DbSession, actor: CurrentActor, key: IdempotencyKey) -> dict:
    def restore() -> dict:
        product = get_product(db, actor.company_id, product_id, lock=True, include_deleted=True)
        require_publish(db, actor.company_id, actor.user_id, {product.category_id})
        if product.deleted_at is None:
            raise ApiError(409, "product_not_deleted", "The product is not deleted")
        if datetime.now(UTC) > product.deleted_at + RESTORE_WINDOW:
            raise ApiError(409, "restore_window_expired", "The 90-day restoration window has expired")
        before = product_detail(db, product)
        revise_product(db, product, product.revision, deleted_at=None)
        version = product_version(db, product)
        audit(db, actor, "product.restored", "product", product_id, before=before, after=version.snapshot)
        return version.snapshot

    result = idempotent(db, actor, "product.restore", key, {"product_id": product_id}, restore)
    db.commit()
    return result
