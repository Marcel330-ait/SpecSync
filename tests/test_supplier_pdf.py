from pathlib import Path
from uuid import uuid4

from reportlab.pdfgen.canvas import Canvas
from specsync.documents import document_units

PDF = "application/pdf"


def draw_grid(pdf: Canvas, rows: list[tuple[str, ...]], *, columns: tuple[int, ...] = (35, 174, 275, 425, 550)) -> None:
    top = 700
    height = 45
    bottom = top - height * len(rows)
    ruling = pdf.beginPath()
    for row in range(len(rows) + 1):
        y = top - row * height
        ruling.moveTo(columns[0], y)
        ruling.lineTo(columns[-1], y)
    for x in columns:
        ruling.moveTo(x, top)
        ruling.lineTo(x, bottom)
    pdf.drawPath(ruling, stroke=1)
    pdf.setFont("Helvetica", 11)
    for row_index, cells in enumerate(rows):
        for column_index, text in enumerate(cells):
            x = columns[column_index] + 6
            for line, value in enumerate(text.split("\n")):
                pdf.drawString(x, top - row_index * height - 15 - line * 13, value)


def write_grid_pdf(path: Path, pages: list[list[tuple[str, ...]]]) -> None:
    pdf = Canvas(str(path), pagesize=(600, 760))
    for rows in pages:
        draw_grid(pdf, rows)
        pdf.showPage()
    pdf.save()


def _fields(unit: dict) -> dict:
    return {field["field"]: field for field in unit["unit_payload"]["fields"]}


def test_pdf_multipage_ruled_table_reads_wrapped_headings_and_preserves_cell_provenance(tmp_path):
    path = tmp_path / "supplier-grid.pdf"
    header = ("Product Name", "Supplier\nCode", "Description", "Material")
    write_grid_pdf(
        path,
        [
            [header, ("Harbor Jacket", "001-7", "Raglan sleeve\nTwo front pockets", "70% cotton\n30% linen")],
            [header, ("Harbor Vest", "001-7", "Water-resistant", "unknown")],
        ],
    )
    supplier = uuid4()

    first, second = list(document_units(path, PDF, supplier))
    assert [item["item_locator"] for item in (first, second)] == ["page=1;table=1;row=2", "page=2;table=1;row=2"]
    assert [item["unit_payload"]["sequence"] for item in (first, second)] == [1, 2]
    claims = _fields(first)
    assert claims["name"]["value"] == "Harbor Jacket"
    identifier = claims["supplier_identifier"]
    assert identifier["value"] == {"supplier_id": str(supplier), "raw_code": "001-7"}
    assert identifier["locator"]["label"] == "Supplier\nCode"
    assert identifier["locator"]["page"] == 1 and identifier["locator"]["column"] == 2
    assert identifier["locator"]["coordinate_unit"] == "normalized"
    x1, y1, x2, y2 = identifier["locator"]["bbox_xyxy"]
    assert 174 / 600 < x1 < x2 < 275 / 600 and 0 < y1 < y2 < 1
    assert claims["description"]["raw_text"] == "Raglan sleeve\nTwo front pockets"
    assert claims["description"]["value"] == "Raglan sleeve Two front pockets"
    assert claims["material_details"]["value"] == [{"composition_text": "70% cotton 30% linen"}]
    assert "material_details" not in _fields(second)
    assert _fields(second)["supplier_identifier"]["value"] == identifier["value"]


def test_pdf_unanchored_continuation_never_inherits_preceding_page_headers(tmp_path):
    path = tmp_path / "missing-header.pdf"
    write_grid_pdf(
        path,
        [
            [("Name", "Supplier Code", "Description", "Material"), ("Harbor Jacket", "001", "Jacket", "cotton")],
            [("Harbor Vest", "007", "Unanchored row", "linen"), ("Harbor Coat", "017", "No labels", "nylon")],
        ],
    )

    first, orphan = list(document_units(path, PDF, None))
    assert _fields(first)["name"]["value"] == "Harbor Jacket"
    assert orphan["unit_payload"]["error_code"] == "unanchored_pdf_layout"
    issue = orphan["unit_payload"]["review_issues"][0]
    assert issue["code"] == "unanchored_pdf_table"
    assert any(entry["raw_text"] == "Harbor Vest" for entry in issue["observations"])
    assert all(entry["locator"]["page"] == 2 for entry in issue["observations"])


def test_pdf_duplicate_material_and_unmapped_columns_preserve_only_safe_product_fields(tmp_path):
    path = tmp_path / "unsafe-columns.pdf"
    write_grid_pdf(
        path,
        [
            [
                ("Product Name", "Material", "Fabric Composition", "Factory Remarks"),
                ("Review Coat", "Cotton", "Nylon", "Confirm packaging"),
            ]
        ],
    )

    [unit] = list(document_units(path, PDF, None))
    fields = unit["unit_payload"]["fields"]
    assert {field["field"] for field in fields if not field.get("review_only")} == {"name"}
    assert {reading["value"][0]["composition_text"] for reading in fields if reading.get("review_only")} == {
        "Cotton",
        "Nylon",
    }
    issues = {issue["code"]: issue for issue in unit["unit_payload"]["review_issues"]}
    assert set(issues) == {"pdf_duplicate_header", "pdf_unmapped_column"}
    duplicate = issues["pdf_duplicate_header"]
    assert duplicate["field_path"] == "material_details"
    assert all(field["review_issue_ids"] == [duplicate["issue_id"]] for field in fields if field.get("review_only"))
    assert {item["raw_text"] for item in duplicate["observations"]} == {"Cotton", "Nylon"}
    assert {issue["issue_id"] for issue in issues.values()} == {"layout-1", "layout-2"}


def test_pdf_spanning_text_is_never_assigned_to_either_neighbor_cell(tmp_path):
    path = tmp_path / "unsafe-span.pdf"
    pdf = Canvas(str(path), pagesize=(600, 760))
    draw_grid(
        pdf,
        [
            ("Product Name", "Supplier Code", "Color", "Material"),
            ("Review Coat", "007", "Black", "100% cotton"),
        ],
    )
    pdf.drawString(411, 628, "spans both cells")
    pdf.save()

    [unit] = list(document_units(path, PDF, None))
    assert set(_fields(unit)) == {"name", "supplier_code"}
    assert unit["unit_payload"]["review_issues"][0]["code"] == "pdf_crossing_cell"
    assert unit["unit_payload"]["review_issues"][0]["observations"][0]["raw_text"] == "spans both cells"


def test_parallel_pdf_blocks_use_coordinates_not_pdf_stream_order(tmp_path):
    path = tmp_path / "parallel.pdf"
    pdf = Canvas(str(path), pagesize=(650, 760))
    pdf.setFont("Helvetica", 11)
    for x, y, text in [
        (340, 688, "Product Name: Rain Shell"),
        (35, 688, "Product Name: Field Jacket"),
        (340, 665, "Supplier Code: DUP-101"),
        (35, 665, "Supplier Code:"),
        (110, 665, "DUP-101"),
        (35, 640, "Material: 100% linen"),
        (340, 640, "Material: 100% cotton"),
        (330, 618, "Shared uncertainty"),
    ]:
        pdf.drawString(x, y, text)
    pdf.save()

    jacket, shell = list(document_units(path, PDF, None))
    assert jacket["item_locator"] == "page=1;column_block=1"
    assert shell["item_locator"] == "page=1;column_block=2"
    assert _fields(jacket)["name"]["value"] == "Field Jacket"
    assert _fields(shell)["name"]["value"] == "Rain Shell"
    assert _fields(jacket)["supplier_code"]["value"] == _fields(shell)["supplier_code"]["value"] == "DUP-101"
    assert _fields(jacket)["material_details"]["value"] == [{"composition_text": "100% linen"}]
    assert _fields(shell)["material_details"]["value"] == [{"composition_text": "100% cotton"}]
    for unit in jacket, shell:
        [issue] = unit["unit_payload"]["review_issues"]
        assert issue["code"] == "pdf_shared_column_text"
        assert issue["observations"][0]["raw_text"] == "Shared uncertainty"


def test_repeat_headers_are_skipped_but_changed_headers_stop_cell_association(tmp_path):
    path = tmp_path / "reprinted-header.pdf"
    header = ("Product Name", "Supplier Code", "Color", "Material")
    write_grid_pdf(
        path,
        [
            [
                header,
                ("Jacket One", "J1", "Navy", "Cotton"),
                header,
                ("Jacket Two", "J2", "Black", "Linen"),
                ("Product Name", "Supplier Code", "Material", "Color"),
                ("Unattached coat", "C1", "Nylon", "Red"),
            ]
        ],
    )

    first, second, unresolved = list(document_units(path, PDF, None))
    assert first["item_locator"] == "page=1;table=1;row=2"
    assert second["item_locator"] == "page=1;table=1;row=4"
    assert _fields(second)["material_details"]["value"] == [{"composition_text": "Linen"}]
    assert unresolved["unit_payload"]["error_code"] == "unanchored_pdf_layout"
    [issue] = unresolved["unit_payload"]["review_issues"]
    assert issue["code"] == "pdf_changed_table_header"
    assert "Unattached coat" in {item["raw_text"] for item in issue["observations"]}


def test_pdf_crossing_row_never_provides_review_only_alternatives(tmp_path):
    path = tmp_path / "uncertain-association.pdf"
    pdf = Canvas(str(path), pagesize=(600, 760))
    draw_grid(
        pdf,
        [
            ("Product Name", "Material", "Fabric Composition", "Color"),
            ("Uncertain Coat", "Cotton", "Linen", "Navy"),
        ],
    )
    pdf.drawString(533, 628, "spans outer cell")
    pdf.save()

    [unit] = list(document_units(path, PDF, None))
    assert set(_fields(unit)) == {"name"}
    issues = {issue["code"] for issue in unit["unit_payload"]["review_issues"]}
    assert issues == {"pdf_crossing_cell", "pdf_duplicate_header"}
