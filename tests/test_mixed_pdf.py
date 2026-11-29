from pathlib import Path

import pytest
import reportlab
from PIL import Image, ImageDraw, ImageFont
from reportlab.lib.utils import ImageReader
from reportlab.pdfgen.canvas import Canvas
from specsync import worker
from specsync.documents import document_units
from specsync.vision import VisionLine
from test_multimodal import drain, get, post, upload_file
from test_supplier_pdf import draw_grid

PDF = "application/pdf"


class LocalVision:
    extraction_method = "ocr"

    def __init__(self, lines):
        self.lines = lines
        self.calls = 0

    def read_lines(self, image, content_type):
        assert content_type == "image/png" and image.startswith(b"\x89PNG\r\n\x1a\n")
        self.calls += 1
        return self.lines


def write_mixed_pdf(path, *, extra_image=False, watermarked_heading=False):
    pdf = Canvas(str(path), pagesize=(600, 340))
    with Image.new("RGB", (600, 80), "white") as first, Image.new("RGB", (480, 80), "white") as second:
        ImageDraw.Draw(first).text((5, 10), "Material: 100% Cotton", fill="black")
        ImageDraw.Draw(second).text((5, 10), "Supplier notes", fill="black")
        if watermarked_heading:
            # Put native values below a transcribed heading in the same ruled column.
            pdf.setPageSize((600, 760))
            draw_grid(
                pdf, [("Product Name", "Supplier Code", "Color", ""), ("Harbor Coat", "HR-50", "Moss", "100% Cotton")]
            )
            pdf.drawImage(ImageReader(first), 430, 668, width=95, height=24)
        else:
            pdf.drawString(30, 290, "Name: Harbor Coat")
            pdf.drawString(30, 257, "Color: Moss")
            pdf.drawImage(ImageReader(first), 30, 160, width=300, height=40)
            if extra_image:
                pdf.drawImage(ImageReader(second), 30, 70, width=240, height=40)
    pdf.save()


def write_scanned_grid(path):
    xs, ys = (90, 460, 740, 960, 1260), (110, 280, 450, 620)
    rows = (
        ("Name", "Supplier Code", "Color", "Material"),
        ("Harbor Coat", "AB-120", "Moss", "100% Cotton"),
        ("Harbor Vest", "AB-120", "Navy", "100% Nylon"),
    )
    font_path = Path(reportlab.__file__).parent / "fonts" / "Vera.ttf"
    font = ImageFont.truetype(str(font_path), 33)
    lines = []
    with Image.new("RGB", (1350, 800), "white") as image:
        draw = ImageDraw.Draw(image)
        for x in xs:
            draw.line((x, ys[0], x, ys[-1]), fill="black", width=5)
        for y in ys:
            draw.line((xs[0], y, xs[-1], y), fill="black", width=5)
        for y, row in zip(ys, rows, strict=False):
            # One OCR line spans several columns, so table assignment must use word boxes.
            words = []
            for x, value in zip(xs, row, strict=False):
                draw.text((x + 22, y + 65), value, fill="black", font=font)
                for word in value.split():
                    left, top, right, bottom = draw.textbbox((x + 22, y + 65), word, font=font)
                    words.append((left / 1350, top / 800, right / 1350, bottom / 800))
                    x += int(draw.textlength(f"{word} ", font=font))
            lines.append(
                VisionLine(
                    text=" ".join(row),
                    bbox_xyxy=(words[0][0], min(box[1] for box in words), words[-1][2], max(box[3] for box in words)),
                    confidence=0.98,
                    word_boxes=tuple(words),
                )
            )
        if path.suffix == ".pdf":
            pdf = Canvas(str(path), pagesize=(540, 320))
            pdf.drawImage(ImageReader(image), 0, 0, width=540, height=320)
            pdf.save()
        else:
            image.save(path)
    return tuple(lines)


def fields(unit):
    return {field["field"]: field for field in unit["unit_payload"]["fields"]}


def test_mixed_pdf_holds_image_literal_and_surfaces_unmatched_region(tmp_path):
    path = tmp_path / "mixed.pdf"
    write_mixed_pdf(path, extra_image=True)
    provider = LocalVision(
        (
            VisionLine(text="Name: Harbor Coat", bbox_xyxy=(0.05, 0.12, 0.3, 0.16)),
            VisionLine(text="Material: 100% Cotton", bbox_xyxy=(0.055, 0.44, 0.27, 0.48), confidence=0.94),
            VisionLine(text="Supplier Code: OUTSIDE", bbox_xyxy=(0.62, 0.44, 0.9, 0.48)),
        )
    )
    product, exception = document_units(path, PDF, None, vision=provider)
    assert provider.calls == 1
    claims = fields(product)
    assert set(claims) == {"name", "color_label", "material_details"}
    assert claims["name"]["value"] == "Harbor Coat" and not claims["name"].get("review_only")
    material = claims["material_details"]
    assert material["value"] == [{"composition_text": "100% Cotton"}]
    assert material["review_only"] and material["raw_text"] == "Material: 100% Cotton"
    assert material["locator"]["bbox_xyxy"] == [0.055, 0.44, 0.27, 0.48]
    assert exception["unit_payload"]["error_code"] == "pdf_image_field_review"
    [unmatched] = exception["unit_payload"]["review_issues"][0]["observations"]
    assert unmatched["raw_text"] is None and unmatched["locator"]["bbox_xyxy"][1] > 0.65


def test_mixed_pdf_retains_native_fields_without_sending_new_images_to_remote_provider(tmp_path):
    path = tmp_path / "mixed.pdf"
    write_mixed_pdf(path)
    remote = LocalVision(())
    remote.extraction_method = "vision_ai"

    product, exception = document_units(path, PDF, None, vision=remote)
    assert remote.calls == 0
    assert set(fields(product)) == {"name", "color_label"}
    assert exception["unit_payload"]["error_code"] == "pdf_image_field_review"


def test_native_value_under_ocr_heading_requires_review_with_both_locations(tmp_path):
    path = tmp_path / "mixed-heading.pdf"
    write_mixed_pdf(path, watermarked_heading=True)
    provider = LocalVision((VisionLine(text="Material", bbox_xyxy=(0.72, 0.095, 0.81, 0.108), confidence=0.62),))

    [row] = document_units(path, PDF, None, vision=provider)
    claims = fields(row)
    assert claims["name"]["value"] == "Harbor Coat"
    material = claims["material_details"]
    assert material["extraction_method"] == "deterministic"
    assert material["review_only"] and material["value"] == [{"composition_text": "100% Cotton"}]
    [issue] = row["unit_payload"]["review_issues"]
    assert issue["code"] == "pdf_ocr_table_header" and material["review_issue_ids"] == [issue["issue_id"]]
    assert [observation["raw_text"] for observation in issue["observations"]] == ["Material", "100% Cotton"]
    assert issue["observations"][0]["locator"]["bbox_xyxy"][1] < issue["observations"][1]["locator"]["bbox_xyxy"][1]


def test_scanned_grid_discards_ocr_tokens_crossing_a_rule(tmp_path):
    path = tmp_path / "scan.pdf"
    lines = write_scanned_grid(path)
    crossing = VisionLine(text="unassigned", bbox_xyxy=(0.53, 0.44, 0.57, 0.47))
    first, second = document_units(path, PDF, None, vision=LocalVision((*lines, crossing)))

    assert set(fields(first)) == {"name", "material_details"}
    assert any(issue["code"] == "pdf_crossing_cell" for issue in first["unit_payload"]["review_issues"])
    assert fields(second)["color_label"]["value"] == "Navy"
    assert fields(second)["material_details"]["value"] == [{"composition_text": "100% Nylon"}]


@pytest.mark.parametrize(
    "extension,content_type,source_format",
    [("pdf", PDF, "pdf"), ("png", "image/png", "image"), ("jpg", "image/jpeg", "image")],
)
def test_scanned_grid_persists_separate_evidence_and_only_publishes_confirmed_literals(
    client, seed, db_factory, storage, monkeypatch, tmp_path, extension, content_type, source_format
):
    path = tmp_path / f"scan.{extension}"
    lines = write_scanned_grid(path)
    provider = LocalVision(lines)
    monkeypatch.setattr(worker, "configured_vision_provider", lambda: provider)
    supplier_id = post(client, seed.owner, "/suppliers", 201, json={"display_name": "Synthetic scanned supplier"})[
        "supplier_id"
    ]
    uploaded = upload_file(client, seed, path.name, content_type, path.read_bytes(), supplier_id)
    drain(db_factory, storage)
    import_path = f"/imports/{uploaded['job_id']}"
    rows = get(client, seed.employee, import_path + "/review")["drafts"]
    assert provider.calls == 1 and len(rows) == 2
    by_name = {
        next(claim["proposed_value"] for claim in row["claims"] if claim["attribute_path"] == "name"): row
        for row in rows
    }
    assert set(by_name) == {"Harbor Coat", "Harbor Vest"}
    for row_number, (name, composition) in enumerate(
        (("Harbor Coat", "100% Cotton"), ("Harbor Vest", "100% Nylon")), start=2
    ):
        row = by_name[name]
        assert row["draft_payload"] == {}
        claims = {claim["attribute_path"]: claim for claim in row["claims"]}
        assert claims["supplier_identifier"]["proposed_value"] == {"supplier_id": supplier_id, "raw_code": "AB-120"}
        assert claims["material_details"]["proposed_value"] == [{"composition_text": composition}]
        assert all(claim["review_only"] and claim["locator"]["row"] == row_number for claim in claims.values())
        assert all(claim["locator"]["format"] == source_format for claim in claims.values())
        assert all(
            0 <= min(claim["locator"]["bbox_xyxy"]) < max(claim["locator"]["bbox_xyxy"]) <= 1
            for claim in claims.values()
        )
        candidates = get(client, seed.employee, f"{import_path}/drafts/{row['draft_id']}/candidates")
        assert candidates["candidates"] == []

    first = by_name["Harbor Coat"]
    proposed = post(
        client,
        seed.employee,
        "/changesets",
        201,
        json={
            "change_kind": "create_product",
            "draft_id": first["draft_id"],
            "operations": [
                {
                    "field_path": claim["attribute_path"],
                    "new_value": claim["proposed_value"],
                    "source_claim_ids": [claim["claim_id"]],
                }
                for claim in first["claims"]
            ],
        },
    )
    change_path = f"/changesets/{proposed['change_set_id']}"
    assert post(client, seed.owner, change_path + "/approve", 409)["code"] == "review_decisions_required"
    post(
        client,
        seed.owner,
        change_path + "/approve",
        200,
        json={
            "review_decisions": [
                {"issue_id": issue["issue_id"], "disposition": "confirm_proposed_value"}
                for issue in first["review_issues"]
            ]
        },
    )
    published = post(client, seed.owner, change_path + "/publish", 200)
    product = get(client, seed.owner, f"/products/{published['product_id']}")
    assert product["name"] == "Harbor Coat"
    assert product["variants"][0]["material_details"] == [{"composition_text": "100% Cotton"}]
