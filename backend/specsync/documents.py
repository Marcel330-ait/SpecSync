"""Bounded literal-field discovery for text PDFs, scanned pages, and image OCR."""

import re
from collections.abc import Iterator, Sequence
from contextlib import closing
from dataclasses import dataclass, replace
from io import BytesIO
from math import isfinite
from pathlib import Path
from threading import Lock
from typing import Any, Literal
from uuid import UUID

import pypdfium2 as pdfium
from PIL import Image

from .storage import MAX_DOCUMENT_UPLOAD_BYTES
from .supplier_pdf import (
    Box,
    LayoutIssue,
    LayoutLimit,
    PageLayout,
    ParsedLayout,
    Span,
    capture_layout,
    grid_ocr_image,
    grounded_image_spans,
    has_ruled_grid,
    image_field_regions,
    parse_layout,
    parse_mixed_labels,
    raster_layout,
    unmatched_image_regions,
)
from .vision import (
    TesseractVisionProvider,
    VisionInvalidImage,
    VisionInvalidResponse,
    VisionProvider,
    VisionUnavailable,
)

PDF_CONTENT_TYPE = "application/pdf"
IMAGE_FORMATS = {"image/png": "PNG", "image/jpeg": "JPEG"}
MAX_DOCUMENT_BYTES = MAX_DOCUMENT_UPLOAD_BYTES
MAX_PDF_PAGES = 100
MAX_OCR_PAGES = 10
MAX_PAGE_CHARACTERS = 100_000
MAX_PAGE_LINES = 2048
MAX_DOCUMENT_ITEMS = 2000
MAX_IMAGE_SIDE = 6000
MAX_IMAGE_PIXELS = 12_000_000
MAX_RASTER_SIDE = 2400
TARGET_RASTER_SCALE = 2.5
MAX_OCR_LAYOUT_WORDS = 4000
MAX_MIXED_IMAGE_REGIONS = 32

# PDFium's native calls must be serialized even for unrelated document handles.
_PDFIUM_LOCK = Lock()
_FIELD_LINE = re.compile(r"^\s*([^:：]{1,64})[:：](.*)$")
_LABELS = {
    "name": "name",
    "product": "name",
    "product name": "name",
    "商品": "name",
    "商品名称": "name",
    "品名": "name",
    "description": "description",
    "描述": "description",
    "商品描述": "description",
    "supplier code": "supplier_code",
    "供应商货号": "supplier_code",
    "货号": "supplier_code",
    "color": "color_label",
    "colour": "color_label",
    "color label": "color_label",
    "颜色": "color_label",
    "material": "material_details",
    "material composition": "material_details",
    "fabric composition": "material_details",
    "面料": "material_details",
    "面料成分": "material_details",
    "成分": "material_details",
}
_PACKED_LABEL = re.compile(
    r"(?<!\S)(?:" + "|".join(re.escape(label).replace(r"\ ", r"[\s_]+") for label in _LABELS) + r")\s*[:：]",
    re.IGNORECASE,
)
_FIELD_LIMITS = {"name": 300, "description": 10_000, "supplier_code": 500, "color_label": 300, "material_details": 2000}
_UNKNOWN_MATERIAL = frozenset({"unknown", "n/a", "tbd", "-", "—", "未知", "不详", "待确认"})
_OCR_REVIEW_FIELDS = frozenset({"name", "supplier_code", "supplier_identifier", "material_details"})
# Tesseract scores are a provisional review heuristic, with no probability calibration.
_OCR_REVIEW_THRESHOLD = 0.90


class InvalidDocument(ValueError):
    """A document-level limit or input error that requires user or operator review."""

    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code


@dataclass(frozen=True)
class _SourceLine:
    text: str
    bbox_xyxy: tuple[float, float, float, float] | None = None
    confidence: float | None = None
    word_confidences: tuple[float | None, ...] = ()
    word_boxes: tuple[Box, ...] = ()


@dataclass(frozen=True)
class _FieldLine:
    number: int
    source: _SourceLine
    field: str | None
    label: str
    value: str
    value_start: int = 0


def _label_field(label: str) -> str | None:
    words = label.replace("_", " ").casefold().split()
    # OCR may segment Chinese labels into separate words.
    return _LABELS.get((" " if label.isascii() else "").join(words))


def _read_field(number: int, source: _SourceLine) -> _FieldLine:
    match = _FIELD_LINE.match(source.text)
    if match is None:
        return _FieldLine(number, source, None, "", "")
    label = match[1].strip()
    return _FieldLine(number, source, _label_field(label), label, match[2].strip(), match.start(2))


def _group_lines(lines: Sequence[_SourceLine]) -> Iterator[list[_FieldLine]]:
    """Group consecutive labeled rows under an explicit product name on this page."""
    group: list[_FieldLine] = []
    for number, source in enumerate(lines, start=1):
        if not source.text.strip():
            if group:
                yield group
                group = []
            continue
        line = _read_field(number, source)
        if group and (line.field == "name" or (group[0].field == "name" and line.field is None)):
            yield group
            group = []
        group.append(line)
    if group:
        yield group


def _unit_locator(page: int, block: int = 1, line: int = 1) -> str:
    return f"page={page};block={block};line={line}"


def _issue(locator: str, code: str, message: str) -> dict[str, Any]:
    return {"item_locator": locator, "unit_payload": {"error_code": code, "error": message}}


def _ocr_value_score(line: _FieldLine) -> tuple[float | None, str]:
    if line.source.word_confidences:
        scores = [
            score
            for match, score in zip(re.finditer(r"\S+", line.source.text), line.source.word_confidences, strict=True)
            if match.end() > line.value_start and score is not None
        ]
        if scores:
            return min(scores), "minimum_value_word"
    return line.source.confidence, "line"


def _flag_ocr_claims(fields: list[dict[str, Any]]) -> list[dict[str, Any]]:
    issues = []
    for claim in fields:
        locator = claim["locator"]
        if "ocr_value_confidence" not in locator:
            continue
        field = claim["field"]
        issue_id = f"ocr-value-{field}"
        claim.update(review_only=True, review_issue_ids=[issue_id])
        issues.append(
            {
                "issue_id": issue_id,
                "code": "low_ocr_value_confidence",
                "field_path": field,
                "message": "This value has a low OCR score. Compare it with the original before confirming.",
                "observations": [{"raw_text": claim["raw_text"], "locator": locator}],
            }
        )
    return issues


def _block_fields(
    group: list[_FieldLine],
    *,
    page: int,
    block: int,
    source_format: str,
    method: str,
    supplier_id: UUID | None,
) -> list[dict[str, Any]]:
    fields: dict[str, dict[str, Any]] = {}
    for line in group:
        field, value = line.field, line.value
        if not field or not value:
            continue
        if len(value) > _FIELD_LIMITS[field] or "\x00" in line.source.text:
            raise InvalidDocument(
                "invalid_document_field", "A labeled field exceeds the text limit or has invalid data"
            )
        if _PACKED_LABEL.search(value):
            raise InvalidDocument("ambiguous_document_line", "The source line contains more than one labeled field")

        normalized: Any = value
        if field == "material_details":
            if method == "vision_ai" or value.casefold() in _UNKNOWN_MATERIAL:
                continue
            normalized = [{"composition_text": value}]
        elif field == "supplier_code" and supplier_id is not None:
            field = "supplier_identifier"
            normalized = {"supplier_id": str(supplier_id), "raw_code": value}

        if field in fields:
            if fields[field]["value"] != normalized:
                raise InvalidDocument(
                    "conflicting_document_fields", "The product block has conflicting values for a field"
                )
            continue

        locator = {"format": source_format, "page": page, "block": block, "line": line.number, "label": line.label}
        if line.source.bbox_xyxy is not None:
            locator["bbox_xyxy"] = list(line.source.bbox_xyxy)
            locator["coordinate_unit"] = "normalized"
        if method == "ocr" and field in _OCR_REVIEW_FIELDS:
            score, basis = _ocr_value_score(line)
            if score is not None and score < _OCR_REVIEW_THRESHOLD:
                locator.update(
                    ocr_value_confidence=score,
                    ocr_confidence_basis=basis,
                    ocr_review_threshold=_OCR_REVIEW_THRESHOLD,
                )
        claim = {
            "field": field,
            "value": normalized,
            "raw_text": line.source.text,
            "locator": locator,
            "extraction_method": method,
        }
        if line.source.confidence is not None:
            claim["confidence"] = line.source.confidence
        fields[field] = claim
    return list(fields.values())


def _page_units(
    lines: Sequence[_SourceLine],
    *,
    page: int,
    source_format: str,
    method: str,
    supplier_id: UUID | None,
) -> Iterator[dict[str, Any]]:
    if len(lines) > MAX_PAGE_LINES or sum(len(line.text) for line in lines) > MAX_PAGE_CHARACTERS:
        yield _issue(_unit_locator(page), "document_page_text_limit", "The extracted page text exceeds parser limits")
        return
    block = 0
    for block, group in enumerate(_group_lines(lines), start=1):
        locator = _unit_locator(page, block, group[0].number)
        if group[0].field != "name" or not group[0].value:
            yield _issue(locator, "unassigned_document_text", "This text does not start with an explicit product name")
            continue
        try:
            fields = _block_fields(
                group, page=page, block=block, source_format=source_format, method=method, supplier_id=supplier_id
            )
        except InvalidDocument as error:
            yield _issue(locator, error.code, str(error))
        else:
            payload = {"fields": fields}
            if issues := _flag_ocr_claims(fields):
                payload["review_issues"] = issues
            yield {"item_locator": locator, "unit_payload": payload}
    if block == 0:
        yield _issue(_unit_locator(page), "document_page_no_text", "No source text was found for this page or image")


def _read_vision(
    vision: VisionProvider, image: bytes, content_type: str, *, ruled_grid: bool = False
) -> tuple[list[_SourceLine], str]:
    method = vision.extraction_method
    if method not in ("ocr", "vision_ai"):
        raise InvalidDocument("vision_invalid_provider", "The vision provider has an unsupported extraction method")
    reader = vision.read_grid_lines if ruled_grid and isinstance(vision, TesseractVisionProvider) else vision.read_lines
    lines = reader(image, content_type)
    return [
        _SourceLine(line.text, line.bbox_xyxy, line.confidence, line.word_confidences, line.word_boxes)
        for line in lines
    ], method


def _layout_units(
    parsed: ParsedLayout,
    layout: PageLayout,
    page: int,
    supplier_id: UUID | None,
    *,
    source_format: Literal["pdf", "image"] = "pdf",
) -> Iterator[dict[str, Any]]:
    for record in parsed.records:
        locator = f"page={page};{record.position}"
        position_key, position_value = record.position.rsplit("=", 1)
        position_kind = position_key.rsplit(";", 1)[-1]
        base = {"format": source_format, "page": page, "layout": parsed.kind, position_kind: int(position_value)}

        def locate(span: Span, context: dict[str, Any] = base) -> dict[str, Any]:
            return {**context, "bbox_xyxy": layout.normalize(span.bounds), "coordinate_unit": "normalized"}

        claims = []
        row_issues = list(record.issues)
        for reading in record.fields:
            source = _SourceLine(reading.source.text, confidence=reading.source.confidence)
            field_line = _FieldLine(1, source, reading.field, reading.label, reading.value)
            try:
                fields = _block_fields(
                    [field_line],
                    page=page,
                    block=1,
                    source_format=source_format,
                    method=reading.source.method,
                    supplier_id=supplier_id,
                )
            except InvalidDocument as error:
                row_issues.append(LayoutIssue(error.code, str(error), (reading.source,), reading.field))
                continue
            for field in fields:
                field["locator"] = {**locate(reading.source), "column": reading.column, "label": reading.label}
                issue_ids = []
                if reading.review_issue_index is not None:
                    issue_ids.append(f"layout-{reading.review_issue_index + 1}")
                if reading.source.method == "ocr" and not issue_ids:
                    row_issues.append(
                        LayoutIssue(
                            f"{source_format}_ocr_layout_value",
                            "Compare this OCR value and its position in the original before confirming.",
                            (reading.source,),
                            reading.field,
                        )
                    )
                    issue_ids.append(f"layout-{len(row_issues)}")
                if issue_ids:
                    field.update(review_only=True, review_issue_ids=issue_ids)
                claims.append(field)

        issues = [
            {
                "issue_id": f"layout-{index}",
                "code": f"{source_format}_{issue.code[4:]}" if issue.code.startswith("pdf_") else issue.code,
                "field_path": "supplier_identifier" if issue.field == "supplier_code" and supplier_id else issue.field,
                "message": issue.message,
                "observations": [
                    {"raw_text": span.text.replace("\x00", "")[:2000] or None, "locator": locate(span)}
                    for span in issue.observations
                ],
            }
            for index, issue in enumerate(row_issues, start=1)
        ]
        payload: dict[str, Any] = {"fields": claims, "review_issues": issues}
        if not any(field["field"] == "name" for field in claims):
            name = "PDF" if source_format == "pdf" else "image"
            error = f"The {name} layout has no unambiguous product name for this item."
            payload = {"error_code": f"unanchored_{source_format}_layout", "error": error, "review_issues": issues}
        yield {"item_locator": locator, "unit_payload": payload}


def _pdf_text(document: pdfium.PdfDocument, index: int) -> tuple[str, PageLayout | None]:
    with _PDFIUM_LOCK, closing(document[index]) as page, closing(page.get_textpage()) as text_page:
        if text_page.count_chars() > MAX_PAGE_CHARACTERS:
            raise InvalidDocument("document_page_text_limit", "The PDF page exceeds the text length limit")
        text = text_page.get_text_bounded(errors="strict")
        if len(text) > MAX_PAGE_CHARACTERS:
            raise InvalidDocument("document_page_text_limit", "The PDF page exceeds the text length limit")
        try:
            return text, capture_layout(page, text_page)
        except LayoutLimit:
            if text.strip():
                raise
            return text, None


def _pdf_raster(document: pdfium.PdfDocument, index: int) -> bytes:
    with _PDFIUM_LOCK, closing(document[index]) as page:
        width, height = page.get_size()
        if not (isfinite(width) and isfinite(height) and width > 0 and height > 0):
            raise InvalidDocument("invalid_pdf_page", "The PDF page has invalid dimensions")
        scale = min(TARGET_RASTER_SCALE, MAX_RASTER_SIDE / max(width, height))
        bitmap = page.render(
            scale=scale,
            grayscale=True,
            may_draw_forms=False,
            draw_annots=False,
            limit_image_cache=True,
        )
        with closing(bitmap), bitmap.to_pil() as image, BytesIO() as buffer:
            if max(image.size) > MAX_RASTER_SIDE + 1:
                raise InvalidDocument("document_raster_limit", "The rendered PDF page exceeds raster limits")
            image.save(buffer, format="PNG")
            return buffer.getvalue()


def _ocr_spans(lines: list[_SourceLine], layout: PageLayout, *, words: bool) -> tuple[Span, ...]:
    def span(text: str, box: Box, confidence: float | None) -> Span:
        left, top, right, bottom = box
        return Span(
            text,
            (left * layout.width, top * layout.height, right * layout.width, bottom * layout.height),
            "ocr",
            confidence,
        )

    if not words:
        return tuple(span(line.text, line.bbox_xyxy, line.confidence) for line in lines if line.bbox_xyxy is not None)
    if sum(len(line.word_boxes) for line in lines) > MAX_OCR_LAYOUT_WORDS:
        raise LayoutLimit("The PDF page exceeds the OCR word geometry limit")
    observations = []
    for line in lines:
        if not line.word_boxes:
            if line.bbox_xyxy is not None:
                observations.append(span(line.text, line.bbox_xyxy, line.confidence))
            continue
        scores = line.word_confidences or (line.confidence,) * len(line.word_boxes)
        observations.extend(
            span(value, box, score)
            for value, box, score in zip(line.text.split(), line.word_boxes, scores, strict=True)
        )
    return tuple(observations)


def _read_raster_lines(
    vision: VisionProvider, image: bytes, content_type: str, layout: PageLayout | None = None
) -> tuple[list[_SourceLine], str, PageLayout | None]:
    ocr_image = image
    geometry = None
    if vision.extraction_method == "ocr":
        try:
            candidate = raster_layout(image, layout)
            if has_ruled_grid(candidate):
                ocr_image, geometry = grid_ocr_image(image, candidate)
            elif layout is not None and has_ruled_grid(layout):
                geometry = layout
        except (LayoutLimit, OSError):
            # Labeled text can still be readable when no bounded grid can be prepared.
            pass
    ocr_type = content_type if ocr_image is image else "image/png"
    lines, method = _read_vision(vision, ocr_image, ocr_type, ruled_grid=geometry is not None)
    return lines, method, geometry


def _embedded_pdf_issue(
    page: int,
    layout: PageLayout,
    regions: tuple[Box, ...],
    code: str,
    message: str,
    observations: tuple[Span, ...] = (),
) -> dict[str, Any]:
    spans = (*tuple(Span("", box) for box in regions[:MAX_MIXED_IMAGE_REGIONS]), *observations[:12])
    return {
        "item_locator": f"page={page};image_regions=1",
        "unit_payload": {
            "error_code": code,
            "error": message,
            "review_issues": [
                {
                    "issue_id": "image-regions",
                    "code": code,
                    "message": message,
                    "observations": [
                        {
                            "raw_text": span.text or None,
                            "locator": {
                                "format": "pdf",
                                "page": page,
                                "bbox_xyxy": layout.normalize(span.bounds),
                                "coordinate_unit": "normalized",
                            },
                        }
                        for span in spans
                    ],
                }
            ],
        },
    }


def _mixed_pdf_layout(
    layout: PageLayout, regions: tuple[Box, ...], lines: list[_SourceLine], seen_table: bool
) -> tuple[ParsedLayout | None, PageLayout, tuple[Span, ...]]:
    if has_ruled_grid(layout):
        bounds = grounded_image_spans(_ocr_spans(lines, layout, words=True), regions, layout.spans)
        overlay = replace(layout, spans=(*layout.spans, *bounds))
        return parse_layout(overlay, _label_field, seen_table) if bounds else None, overlay, bounds
    bounds = grounded_image_spans(_ocr_spans(lines, layout, words=False), regions, layout.spans)
    overlay = replace(layout, spans=(*layout.spans, *bounds))
    parsed = parse_layout(overlay, _label_field, seen_table) or parse_mixed_labels(layout, bounds, _label_field)
    return parsed if bounds else None, overlay, bounds


def _pdf_units(path: Path, supplier_id: UUID | None, vision: VisionProvider | None) -> Iterator[dict[str, Any]]:
    try:
        with _PDFIUM_LOCK:
            document = pdfium.PdfDocument(path)
    except pdfium.PdfiumError as error:
        raise InvalidDocument("invalid_pdf", "The PDF could not be opened. Provide a valid, unlocked PDF.") from error
    try:
        with _PDFIUM_LOCK:
            page_count = len(document)
        if not 1 <= page_count <= MAX_PDF_PAGES:
            raise InvalidDocument("document_page_limit", "The PDF must contain between 1 and 100 pages")
        ocr_pages = 0
        unavailable_pages = 0
        seen_table = False
        for index in range(page_count):
            page = index + 1
            locator = _unit_locator(page)
            try:
                text, layout = _pdf_text(document, index)
                if text.strip():
                    parsed = parse_layout(layout, _label_field, seen_table)
                    embedded_issue = None
                    regions = (
                        image_field_regions(layout, _label_field, MAX_MIXED_IMAGE_REGIONS + 1)
                        if layout and layout.images
                        else ()
                    )
                    if layout is not None and regions:
                        default_code = "pdf_image_field_review"
                        if vision is None or vision.extraction_method != "ocr":
                            embedded_issue = _embedded_pdf_issue(
                                page, layout, regions, default_code, "Compare embedded image fields in the original."
                            )
                        elif len(regions) > MAX_MIXED_IMAGE_REGIONS or len(layout.spans) > MAX_OCR_LAYOUT_WORDS:
                            embedded_issue = _embedded_pdf_issue(
                                page,
                                layout,
                                regions,
                                "pdf_image_layout_limit",
                                "Review embedded image fields on this page outside the supported layout limits.",
                            )
                        elif ocr_pages >= MAX_OCR_PAGES:
                            embedded_issue = _embedded_pdf_issue(
                                page,
                                layout,
                                regions,
                                "pdf_ocr_page_limit",
                                "Review embedded image fields beyond the PDF OCR page budget.",
                            )
                        else:
                            ocr_pages += 1
                            try:
                                image_lines, _ = _read_vision(
                                    vision, _pdf_raster(document, index), "image/png", ruled_grid=has_ruled_grid(layout)
                                )
                                mixed, overlay, observations = _mixed_pdf_layout(
                                    layout, regions, image_lines, seen_table
                                )
                                if mixed is not None:
                                    unmatched = unmatched_image_regions(mixed, regions)
                                    if len(unmatched) < len(regions):
                                        parsed, layout = mixed, overlay
                                    regions = unmatched
                                if regions:
                                    embedded_issue = _embedded_pdf_issue(
                                        page,
                                        layout,
                                        regions,
                                        default_code,
                                        "The embedded image has no unambiguous field association.",
                                        grounded_image_spans(observations, regions, ()),
                                    )
                            except (
                                InvalidDocument,
                                LayoutLimit,
                                pdfium.PdfiumError,
                                VisionInvalidImage,
                                VisionInvalidResponse,
                                VisionUnavailable,
                            ):
                                embedded_issue = _embedded_pdf_issue(
                                    page, layout, regions, default_code, "Review the unreadable embedded image fields."
                                )
                    if parsed is not None and layout is not None:
                        seen_table |= parsed.kind == "grid"
                        yield from _layout_units(parsed, layout, page, supplier_id)
                    else:
                        native_lines = [_SourceLine(line) for line in text.splitlines()]
                        yield from _page_units(
                            native_lines,
                            page=page,
                            source_format="pdf",
                            method="deterministic",
                            supplier_id=supplier_id,
                        )
                    if embedded_issue is not None:
                        yield embedded_issue
                    continue
                elif vision is None:
                    unavailable_pages += 1
                    yield _issue(locator, "pdf_scan_vision_unavailable", "This scanned page requires an OCR provider")
                    continue
                elif ocr_pages >= MAX_OCR_PAGES:
                    yield _issue(locator, "pdf_ocr_page_limit", "The PDF exceeded the limit of 10 scanned pages")
                    continue
                else:
                    ocr_pages += 1
                    image = _pdf_raster(document, index)
                    lines, method, geometry = _read_raster_lines(vision, image, "image/png", layout)
                    if geometry is not None:
                        grid = replace(geometry, spans=_ocr_spans(lines, geometry, words=True))
                        if parsed := parse_layout(grid, _label_field, True):
                            seen_table = True
                            yield from _layout_units(parsed, grid, page, supplier_id)
                            continue
            except InvalidDocument as error:
                yield _issue(locator, error.code, str(error))
                continue
            except LayoutLimit as error:
                yield _issue(locator, "document_page_layout_limit", str(error))
                continue
            except (pdfium.PdfiumError, UnicodeError):
                yield _issue(locator, "unreadable_pdf_page", "The PDF page could not be read")
                continue
            except VisionInvalidImage:
                yield _issue(locator, "vision_invalid_image", "The scanned page could not be processed as an image")
                continue
            except VisionInvalidResponse:
                yield _issue(
                    locator, "vision_invalid_response", "The OCR provider returned an invalid scanned-page result"
                )
                continue
            except VisionUnavailable:
                vision = None
                unavailable_pages += 1
                yield _issue(
                    locator, "pdf_scan_vision_unavailable", "The OCR provider could not process this scanned page"
                )
                continue
            yield from _page_units(lines, page=page, source_format="pdf", method=method, supplier_id=supplier_id)
        if unavailable_pages == page_count:
            # Discovery has one database transaction. This rolls back the provisional
            # page issues so the same saved original can be retried after OCR setup.
            raise InvalidDocument("vision_unavailable", "Configure an OCR provider and retry the saved scanned PDF")
    finally:
        with _PDFIUM_LOCK:
            document.close()


def _image_payload(path: Path, content_type: str) -> bytes:
    with path.open("rb") as stream:
        image_bytes = stream.read(MAX_DOCUMENT_BYTES + 1)
    if len(image_bytes) > MAX_DOCUMENT_BYTES:
        raise InvalidDocument("document_size_limit", "The source document exceeds 20 MiB")
    try:
        with BytesIO(image_bytes) as stream, Image.open(stream, formats=[IMAGE_FORMATS[content_type]]) as image:
            width, height = image.size
            if max(image.size) > MAX_IMAGE_SIDE or width * height > MAX_IMAGE_PIXELS:
                raise InvalidDocument("image_pixel_limit", "The image exceeds the size or pixel limit")
            if getattr(image, "n_frames", 1) != 1:
                raise InvalidDocument("invalid_image", "Provide a single-frame PNG or JPEG")
            image.verify()
    except (Image.DecompressionBombError, OSError, SyntaxError) as error:
        raise InvalidDocument("invalid_image", "The original is not a readable image of the declared type") from error
    return image_bytes


def _image_units(
    path: Path, content_type: str, supplier_id: UUID | None, vision: VisionProvider | None
) -> Iterator[dict[str, Any]]:
    payload = _image_payload(path, content_type)
    if vision is None:
        raise InvalidDocument("vision_unavailable", "Configure an OCR provider to process this image")
    try:
        lines, method, geometry = _read_raster_lines(vision, payload, content_type)
        if geometry is not None:
            try:
                grid = replace(geometry, spans=_ocr_spans(lines, geometry, words=True))
                parsed = parse_layout(grid, _label_field, False)
            except LayoutLimit:
                parsed = None
            if parsed is not None and parsed.kind == "grid":
                yield from _layout_units(parsed, grid, 1, supplier_id, source_format="image")
                return
            lines, method = _read_vision(vision, payload, content_type)
    except VisionInvalidImage as error:
        raise InvalidDocument("invalid_image", "The original is not a readable image") from error
    yield from _page_units(lines, page=1, source_format="image", method=method, supplier_id=supplier_id)


def document_units(
    path: Path,
    content_type: str,
    supplier_id: UUID | None,
    *,
    vision: VisionProvider | None = None,
) -> Iterator[dict[str, Any]]:
    """Discover ordered worker units with literal values and explicit source-line provenance."""
    file_size = path.stat().st_size
    if file_size == 0:
        raise InvalidDocument("empty_document", "The source document is empty")
    if file_size > MAX_DOCUMENT_BYTES:
        raise InvalidDocument("document_size_limit", "The source document exceeds 20 MiB")
    if content_type == PDF_CONTENT_TYPE:
        units = _pdf_units(path, supplier_id, vision)
    elif content_type in IMAGE_FORMATS:
        units = _image_units(path, content_type, supplier_id, vision)
    else:
        raise InvalidDocument("unsupported_document_type", "Use a PDF, PNG, or JPEG document")

    with closing(units):
        for sequence, unit in enumerate(units, start=1):
            if sequence > MAX_DOCUMENT_ITEMS:
                raise InvalidDocument("document_item_limit", "The document contains more than 2,000 review units")
            yield {
                "item_locator": unit["item_locator"],
                "unit_payload": {"sequence": sequence, **unit["unit_payload"]},
            }
