from dataclasses import dataclass, field
from io import BytesIO
from pathlib import Path
from typing import Literal
from uuid import uuid4

import pytest
from PIL import Image, ImageDraw
from reportlab.lib.utils import ImageReader
from reportlab.pdfgen.canvas import Canvas
from specsync import documents
from specsync.documents import InvalidDocument, document_units
from specsync.vision import VisionLine, VisionTimeout, VisionUnavailable

PDF = "application/pdf"
PNG = "image/png"


@dataclass
class StubVision:
    lines: tuple[VisionLine, ...]
    extraction_method: Literal["ocr", "vision_ai"] = "ocr"
    requests: list[tuple[str, tuple[int, int]]] = field(default_factory=list)

    def read_lines(self, image: bytes, content_type: str) -> tuple[VisionLine, ...]:
        with Image.open(BytesIO(image)) as decoded:
            self.requests.append((content_type, decoded.size))
        return self.lines


def write_text_pdf(path: Path, pages: list[list[str]]) -> None:
    pdf = Canvas(str(path), pagesize=(390, 240))
    for lines in pages:
        for index, line in enumerate(lines):
            pdf.drawString(20, 215 - index * 19, line)
        pdf.showPage()
    pdf.save()


def write_mixed_pdf(path: Path, *, include_text_page: bool = True) -> None:
    pdf = Canvas(str(path), pagesize=(420, 330))
    if include_text_page:
        pdf.drawString(20, 270, "Name: Text Jacket")
        pdf.showPage()
    with Image.new("L", (350, 200), color=255) as image:
        draw = ImageDraw.Draw(image)
        draw.text((20, 30), "Name: Scanned Coat", fill=0)
        pdf.drawImage(ImageReader(image), 0, 0, width=350, height=200)
    pdf.showPage()
    pdf.save()


def fields(unit: dict) -> dict:
    return {field["field"]: field for field in unit["unit_payload"]["fields"]}


def test_multi_product_pdf_links_literal_fields_to_pages_and_lines(tmp_path):
    source = tmp_path / "extensionless-original"
    write_text_pdf(
        source,
        [
            ["Name: Utility Jacket", "Supplier Code: 0017", "Material: 70% cotton", "Product: Work Vest"],
            ["Product Name: Raincoat", "Color: Navy", "Material: unknown"],
        ],
    )
    supplier_id = uuid4()

    jacket, vest, raincoat = list(document_units(source, PDF, supplier_id))
    assert [unit["unit_payload"]["sequence"] for unit in [jacket, vest, raincoat]] == [1, 2, 3]
    assert jacket["item_locator"] == "page=1;block=1;line=1"
    assert vest["item_locator"] == "page=1;block=2;line=4"
    assert raincoat["item_locator"] == "page=2;block=1;line=1"
    jacket_fields = fields(jacket)
    assert jacket_fields["supplier_identifier"]["value"] == {"supplier_id": str(supplier_id), "raw_code": "0017"}
    assert jacket_fields["material_details"] == {
        "field": "material_details",
        "value": [{"composition_text": "70% cotton"}],
        "raw_text": "Material: 70% cotton",
        "locator": {"format": "pdf", "page": 1, "block": 1, "line": 3, "label": "Material"},
        "extraction_method": "deterministic",
    }
    assert set(fields(vest)) == {"name"}
    assert set(fields(raincoat)) == {"name", "color_label"}
    assert fields(raincoat)["color_label"]["locator"]["page"] == 2


def test_bad_block_and_unassigned_material_do_not_affect_other_products(tmp_path):
    source = tmp_path / "catalog.pdf"
    write_text_pdf(
        source,
        [
            [
                "Name: Jacket",
                "Material: Cotton",
                "Material: Nylon",
                "Name: Vest",
                "Line from a separate specification",
                "Material: Linen",
                "Name: Two labels Color: Blue",
            ]
        ],
    )
    jacket, vest, orphan, packed = list(document_units(source, PDF, None))
    assert jacket["unit_payload"]["error_code"] == "conflicting_document_fields"
    assert set(fields(vest)) == {"name"}
    assert orphan["unit_payload"]["error_code"] == "unassigned_document_text"
    assert packed["unit_payload"]["error_code"] == "ambiguous_document_line"


def test_scanned_pdf_pages_use_actual_raster_and_keep_visual_evidence(tmp_path):
    source = tmp_path / "mixed.pdf"
    write_mixed_pdf(source)
    vision = StubVision(
        (
            VisionLine(text="Name: Scanned Coat", bbox_xyxy=(0.08, 0.11, 0.42, 0.18), confidence=0.93),
            VisionLine(text="Material: 100% cotton", bbox_xyxy=(0.08, 0.22, 0.51, 0.29)),
        )
    )
    text, scan = list(document_units(source, PDF, None, vision=vision))
    assert vision.requests == [(PNG, (1050, 825))]
    assert fields(text)["name"]["value"] == "Text Jacket"
    assert fields(scan)["name"]["value"] == "Scanned Coat"
    assert fields(scan)["name"]["confidence"] == 0.93
    assert fields(scan)["name"]["extraction_method"] == "ocr"
    assert fields(scan)["name"]["locator"] == {
        "format": "pdf",
        "page": 2,
        "block": 1,
        "line": 1,
        "label": "Name",
        "bbox_xyxy": [0.08, 0.11, 0.42, 0.18],
        "coordinate_unit": "normalized",
    }
    assert fields(scan)["material_details"]["value"] == [{"composition_text": "100% cotton"}]

    text_without_ocr, scan_without_ocr = list(document_units(source, PDF, None))
    assert fields(text_without_ocr) == fields(text)
    assert scan_without_ocr["unit_payload"]["error_code"] == "pdf_scan_vision_unavailable"


def test_standalone_image_vision_ai_omits_material_and_supports_literal_chinese_label(tmp_path):
    source = tmp_path / "object"
    with Image.new("RGB", (600, 300), color="white") as image:
        image.save(source, format="PNG")
    vision = StubVision(
        (
            VisionLine(text="商品 名称：外套"),
            VisionLine(text="面 料：70% 棉"),
            VisionLine(text="颜色：蓝色"),
        ),
        extraction_method="vision_ai",
    )
    (unit,) = list(document_units(source, PNG, None, vision=vision))
    assert vision.requests == [(PNG, (600, 300))]
    assert set(fields(unit)) == {"name", "color_label"}
    assert fields(unit)["name"]["value"] == "外套"
    assert fields(unit)["name"]["extraction_method"] == "vision_ai"

    with pytest.raises(InvalidDocument) as error:
        list(document_units(source, PNG, None))
    assert error.value.code == "vision_unavailable"


def test_ocr_review_scores_the_observed_value_and_keeps_exact_evidence(tmp_path):
    source = tmp_path / "fixture.png"
    with Image.new("RGB", (600, 300), color="white") as image:
        image.save(source)
    vision = StubVision(
        (
            VisionLine(text="Name: Rain Shell", confidence=0.89),
            VisionLine(
                text="Supplier Code: RS-024",
                confidence=0.93,
                bbox_xyxy=(0.1, 0.2, 0.7, 0.3),
                word_confidences=(0.99, 0.99, 0.81),
            ),
            VisionLine(
                text="Material: 100% Cotton",
                confidence=0.77,
                word_confidences=(0.45, 0.96, 0.90),
            ),
        )
    )
    supplier_id = uuid4()
    (unit,) = list(document_units(source, PNG, supplier_id, vision=vision))
    claims = fields(unit)
    issues = {issue["field_path"]: issue for issue in unit["unit_payload"]["review_issues"]}
    assert set(issues) == {"name", "supplier_identifier"}
    assert claims["name"]["locator"]["ocr_confidence_basis"] == "line"
    code = claims["supplier_identifier"]
    issue = issues["supplier_identifier"]
    assert code["value"] == {"supplier_id": str(supplier_id), "raw_code": "RS-024"}
    assert code["confidence"] == 0.93
    assert code["review_only"] is True and code["review_issue_ids"] == [issue["issue_id"]]
    assert issue["code"] == "low_ocr_value_confidence"
    (observed,) = issue["observations"]
    assert observed["raw_text"] == "Supplier Code: RS-024"
    assert observed["locator"]["bbox_xyxy"] == [0.1, 0.2, 0.7, 0.3]
    assert observed["locator"]["ocr_value_confidence"] == 0.81
    assert observed["locator"]["ocr_confidence_basis"] == "minimum_value_word"
    assert not claims["material_details"].get("review_only")


def test_scanned_only_pdf_missing_ocr_can_retry_the_saved_original(tmp_path, monkeypatch):
    source = tmp_path / "scan.pdf"
    write_mixed_pdf(source, include_text_page=False)
    with pytest.raises(InvalidDocument) as error:
        list(document_units(source, PDF, None))
    assert error.value.code == "vision_unavailable"

    vision = StubVision(())

    def unavailable(*_args):
        raise VisionUnavailable("synthetic provider unavailable")

    monkeypatch.setattr(vision, "read_lines", unavailable)
    with pytest.raises(InvalidDocument) as error:
        list(document_units(source, PDF, None, vision=vision))
    assert error.value.code == "vision_unavailable"


def test_ocr_page_budget_and_transient_provider_failure(tmp_path, monkeypatch):
    source = tmp_path / "mixed.pdf"
    write_mixed_pdf(source)
    vision = StubVision(())
    monkeypatch.setattr(documents, "MAX_OCR_PAGES", 0)
    text, scan = list(document_units(source, PDF, None, vision=vision))
    assert fields(text)["name"]["value"] == "Text Jacket"
    assert scan["unit_payload"]["error_code"] == "pdf_ocr_page_limit"
    assert not vision.requests

    monkeypatch.setattr(documents, "MAX_OCR_PAGES", 1)

    def timeout(*_args):
        raise VisionTimeout("synthetic timeout")

    monkeypatch.setattr(vision, "read_lines", timeout)
    with pytest.raises(VisionTimeout, match="synthetic timeout"):
        list(document_units(source, PDF, None, vision=vision))


@pytest.mark.parametrize(
    ("content_type", "code"),
    [(PDF, "invalid_pdf"), (PNG, "invalid_image"), ("image/jpeg", "invalid_image")],
)
def test_malformed_document_is_terminal(tmp_path, content_type, code):
    source = tmp_path / "mislabeled-original"
    source.write_bytes(b"Not a readable PDF or image")
    with pytest.raises(InvalidDocument) as error:
        list(document_units(source, content_type, None))
    assert error.value.code == code


def test_document_byte_page_and_pixel_limits(tmp_path, monkeypatch):
    source = tmp_path / "valid.pdf"
    write_text_pdf(source, [["Name: One"], ["Name: Two"]])
    with monkeypatch.context() as limits:
        limits.setattr(documents, "MAX_DOCUMENT_BYTES", 32)
        with pytest.raises(InvalidDocument) as error:
            list(document_units(source, PDF, None))
        assert error.value.code == "document_size_limit"
    with monkeypatch.context() as limits:
        limits.setattr(documents, "MAX_PDF_PAGES", 1)
        with pytest.raises(InvalidDocument) as error:
            list(document_units(source, PDF, None))
        assert error.value.code == "document_page_limit"

    image_path = tmp_path / "valid.png"
    with Image.new("RGB", (20, 20), color="white") as image:
        image.save(image_path)
    monkeypatch.setattr(documents, "MAX_IMAGE_PIXELS", 399)
    with pytest.raises(InvalidDocument) as error:
        list(document_units(image_path, PNG, None, vision=StubVision(())))
    assert error.value.code == "image_pixel_limit"
