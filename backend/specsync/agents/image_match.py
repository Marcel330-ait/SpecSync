"""Deterministic near-duplicate lookup over approved standalone catalog photos."""

from dataclasses import dataclass
from pathlib import Path
from uuid import UUID

import sqlalchemy as sa
from PIL import Image, ImageOps
from sqlalchemy.orm import Session

from ..models import (
    ExtractedClaim,
    Product,
    ProductVariant,
    ProductVersion,
    PublishedClaimLink,
    SourceEvidence,
    SourceFile,
    VariantVersion,
)
from ..verified_original import verified_original
from .business_models import MessageAttachment

_FORMATS = {"image/png": "PNG", "image/jpeg": "JPEG"}
_MAX_REFERENCE_IMAGES = 3
_MAX_CATALOG_IMAGES = 24
_MAX_FILE_BYTES = 4 * 1024 * 1024
_MAX_SCAN_BYTES = 24 * 1024 * 1024
_MAX_IMAGE_PIXELS = 6_000_000
_MAX_IMAGE_SIDE = 4096
_SAMPLE_SIDE = 16
_MAX_RESULTS = 5


@dataclass(frozen=True)
class ImageMatch:
    product_id: UUID
    reference_file_id: UUID
    catalog_file_id: UUID
    color_distance: float


@dataclass(frozen=True)
class _Signature:
    source_id: UUID
    aspect_ratio: float
    rgb: bytes


def reference_images_for_message(
    db: Session, company_id: UUID, message_id: UUID, selected_ids: list[UUID]
) -> list[SourceFile]:
    query = (
        sa.select(SourceFile)
        .join(
            MessageAttachment,
            (MessageAttachment.company_id == SourceFile.company_id) & (MessageAttachment.file_id == SourceFile.file_id),
        )
        .where(
            SourceFile.company_id == company_id,
            MessageAttachment.message_id == message_id,
            SourceFile.state == "available",
            SourceFile.content_type.in_(_FORMATS),
            SourceFile.byte_size.between(1, _MAX_FILE_BYTES),
        )
    )
    if selected_ids:
        query = query.where(SourceFile.file_id.in_(selected_ids))
    return list(db.scalars(query.order_by(SourceFile.file_id).limit(_MAX_REFERENCE_IMAGES)))


def _catalog_images(db: Session, company_id: UUID, reference_ids: list[UUID]):
    product_id = sa.func.coalesce(ProductVersion.product_id, ProductVariant.product_id)
    approved = (
        sa.select(SourceFile.file_id, sa.cast(sa.func.min(sa.cast(product_id, sa.Text)), sa.Uuid).label("product_id"))
        .select_from(SourceFile)
        .join(
            SourceEvidence,
            (SourceEvidence.company_id == SourceFile.company_id) & (SourceEvidence.file_id == SourceFile.file_id),
        )
        .join(
            ExtractedClaim,
            (ExtractedClaim.company_id == SourceEvidence.company_id)
            & (ExtractedClaim.evidence_id == SourceEvidence.evidence_id),
        )
        .join(
            PublishedClaimLink,
            (PublishedClaimLink.company_id == ExtractedClaim.company_id)
            & (PublishedClaimLink.claim_id == ExtractedClaim.claim_id),
        )
        .outerjoin(
            ProductVersion,
            (ProductVersion.company_id == PublishedClaimLink.company_id)
            & (ProductVersion.product_version_id == PublishedClaimLink.product_version_id),
        )
        .outerjoin(
            VariantVersion,
            (VariantVersion.company_id == PublishedClaimLink.company_id)
            & (VariantVersion.variant_version_id == PublishedClaimLink.variant_version_id),
        )
        .outerjoin(
            ProductVariant,
            (ProductVariant.company_id == VariantVersion.company_id)
            & (ProductVariant.variant_id == VariantVersion.variant_id),
        )
        .where(
            SourceFile.company_id == company_id,
            SourceFile.state == "available",
            SourceFile.content_type.in_(_FORMATS),
            SourceFile.byte_size.between(1, _MAX_FILE_BYTES),
            SourceFile.file_id.not_in(reference_ids),
        )
        .group_by(SourceFile.file_id)
        # Never use a whole raster assigned to more than one product.
        .having(
            sa.func.count(sa.distinct(product_id)) == 1,
            sa.func.bool_or(ExtractedClaim.verification_status == "verified"),
        )
        .subquery()
    )
    return db.execute(
        sa.select(SourceFile, Product.product_id)
        .join(approved, approved.c.file_id == SourceFile.file_id)
        .join(Product, (Product.company_id == SourceFile.company_id) & (Product.product_id == approved.c.product_id))
        .where(Product.deleted_at.is_(None), Product.lifecycle_status == "active")
        .order_by(SourceFile.created_at.desc(), SourceFile.file_id)
        .limit(_MAX_CATALOG_IMAGES)
    ).all()


def _signature(source: SourceFile, storage_root: Path) -> _Signature | None:
    try:
        with (
            verified_original(source, storage_root) as stream,
            Image.open(stream, formats=(_FORMATS[source.content_type],)) as opened,
        ):
            width, height = opened.size
            if (
                min(width, height) < _SAMPLE_SIDE
                or max(width, height) > _MAX_IMAGE_SIDE
                or width * height > _MAX_IMAGE_PIXELS
                or getattr(opened, "is_animated", False)
            ):
                return None
            with ImageOps.exif_transpose(opened) as oriented:
                ratio = oriented.width / oriented.height
                with (
                    oriented.convert("RGBA") as rgba,
                    rgba.resize((_SAMPLE_SIDE, _SAMPLE_SIDE), Image.Resampling.LANCZOS) as reduced,
                    Image.new("RGB", reduced.size, "white") as sample,
                    reduced.getchannel("A") as alpha,
                ):
                    sample.paste(reduced, mask=alpha)
                    with ImageOps.grayscale(sample) as grayscale:
                        tones = sorted(grayscale.tobytes())
                    # Uniform or almost empty thumbnails are weak identification evidence.
                    if tones[-14] - tones[13] < 24:
                        return None
                    return _Signature(source.file_id, ratio, sample.tobytes())
    except (OSError, Image.DecompressionBombError, ValueError, SyntaxError, EOFError):
        return None


def _distance(first: _Signature, second: _Signature) -> float | None:
    if max(first.aspect_ratio, second.aspect_ratio) / min(first.aspect_ratio, second.aspect_ratio) > 1.04:
        return None
    channels = [abs(left - right) for left, right in zip(first.rgb, second.rgb, strict=True)]
    error = sum(channels) / len(channels)
    differing_pixels = sum(max(channels[index : index + 3]) > 32 for index in range(0, len(channels), 3))
    if error <= 8 and differing_pixels <= 20:
        return round(error, 2)
    return None


def find_reference_matches(
    db: Session, storage_root: Path, company_id: UUID, message_id: UUID, selected_ids: list[UUID]
) -> list[ImageMatch]:
    budget = _MAX_SCAN_BYTES
    references = reference_images_for_message(db, company_id, message_id, selected_ids)
    signatures = []
    for reference in references:
        budget -= reference.byte_size
        if signature := _signature(reference, storage_root):
            signatures.append(signature)
    if not signatures:
        return []
    matches: dict[UUID, ImageMatch] = {}
    for source, product_id in _catalog_images(db, company_id, [reference.file_id for reference in references]):
        if source.byte_size > budget:
            continue
        budget -= source.byte_size
        catalog_signature = _signature(source, storage_root)
        if catalog_signature is None:
            continue
        for signature in signatures:
            distance = _distance(signature, catalog_signature)
            if distance is not None and (product_id not in matches or distance < matches[product_id].color_distance):
                matches[product_id] = ImageMatch(product_id, signature.source_id, source.file_id, distance)
    return sorted(matches.values(), key=lambda match: (match.color_distance, match.product_id))[:_MAX_RESULTS]
