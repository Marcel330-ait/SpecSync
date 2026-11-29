from uuid import uuid4

from openpyxl import Workbook
from specsync.supplier_excel import supplier_excel_units


def test_side_by_side_style_cards_keep_merge_anchors_and_formula_text_in_review(tmp_path):
    path = tmp_path / "style-cards.xlsx"
    workbook = Workbook()
    sheet = workbook.active
    headings = {
        "A1": "STYLE",
        "C1": "CODE",
        "E1": 'SIZE "S"',
        "G1": "TOTAL X STYLE",
        "I1": "STYLE",
        "K1": "CODE",
        "M1": 'SIZE "M"',
        "O1": "TOTAL X STYLE",
    }
    for address, value in headings.items():
        sheet[address] = value
    sheet["C3"] = "00123"
    sheet.merge_cells("C3:D5")
    sheet["E3"] = 0
    sheet["G3"] = "=SUM(E3)"
    sheet["K3"] = "00123"
    sheet.merge_cells("K3:L5")
    sheet["M3"] = 48
    sheet["O3"] = "=SUM(M3)"
    sheet["G4"] = "=SUM(G3)"
    sheet["K7"] = 321
    sheet["M7"] = 12
    workbook.save(path)
    workbook.close()

    supplier_id = uuid4()
    left, right, summary, numeric = list(supplier_excel_units(path, supplier_id))
    assert [item["item_locator"].rsplit(";", 2)[-2:] for item in (left, right, summary, numeric)] == [
        ["row=3", "group=A"],
        ["row=3", "group=I"],
        ["row=4", "group=A"],
        ["row=7", "group=I"],
    ]
    for payload, code_cell, merge_range, quantity, formula in (
        (left["unit_payload"], "C3", "C3:D5", "0", "=SUM(E3)"),
        (right["unit_payload"], "K3", "K3:L5", "48", "=SUM(M3)"),
    ):
        [claim] = payload["fields"]
        assert claim["field"] == "supplier_identifier"
        assert claim["value"] == {"supplier_id": str(supplier_id), "raw_code": "00123"}
        assert claim["review_only"] and claim["locator"]["cell"] == code_cell
        assert claim["locator"]["merge_range"] == merge_range
        issues = {issue["code"]: issue for issue in payload["review_issues"]}
        assert issues["supplier_identity_missing"]["field_path"] == "name"
        quantity_observation, formula_observation = issues["style_card_source_values"]["observations"]
        assert quantity_observation["raw_text"] == quantity
        assert quantity_observation["locator"]["column_name"].startswith('SIZE "')
        assert formula_observation["raw_text"] == formula and formula_observation["locator"]["cell_type"] == "f"
    for item in (summary, numeric):
        assert item["unit_payload"]["error_code"] == "unresolved_style_card"
        assert "fields" not in item["unit_payload"]


def test_single_style_card_preserves_exact_code_and_labeled_source_values(tmp_path):
    path = tmp_path / "single-style-group.xlsx"
    workbook = Workbook()
    sheet = workbook.active
    for address, label in {
        "A1": "STYLE",
        "C1": "CODE",
        "E1": 'SIZE "S"',
        "M1": "PRICE",
        "O1": "TOTAL X STYLE",
        "Q1": "TOTAL $ X STYLE",
        "S1": "LINK",
        "U1": "TOTAL UNITS",
    }.items():
        sheet[address] = label
    sheet["C3"] = "00091"
    sheet.merge_cells("C3:D4")
    sheet["E3"] = 0
    sheet["M3"] = 24.5
    sheet["O3"] = "=SUM(E3:L3)"
    sheet["Q3"] = "=M3*O3"
    sheet["S3"] = "https://example.invalid/source"
    sheet["U5"] = "=SUM(O3:O4)"
    workbook.save(path)
    workbook.close()

    style, summary = list(supplier_excel_units(path, None))
    assert style["item_locator"] == 'sheet="Sheet";row=3;group=A'
    [claim] = style["unit_payload"]["fields"]
    assert (claim["field"], claim["value"], claim["review_only"]) == ("supplier_code", "00091", True)
    assert claim["locator"]["merge_range"] == "C3:D4"
    issues = {issue["code"]: issue for issue in style["unit_payload"]["review_issues"]}
    assert issues["supplier_identity_missing"]["field_path"] == "name"
    observations = issues["style_card_source_values"]["observations"]
    assert [
        (entry["locator"]["column_name"], entry["locator"]["cell_type"], entry["raw_text"]) for entry in observations
    ] == [
        ('SIZE "S"', "n", "0"),
        ("PRICE", "n", "24.5"),
        ("TOTAL X STYLE", "f", "=SUM(E3:L3)"),
        ("TOTAL $ X STYLE", "f", "=M3*O3"),
        ("LINK", "s", "https://example.invalid/source"),
    ]
    assert summary["item_locator"] == 'sheet="Sheet";row=5;group=A'
    assert summary["unit_payload"]["error_code"] == "unresolved_style_card"
    assert "fields" not in summary["unit_payload"]


def test_ordinary_headers_without_style_totals_keep_product_claims(tmp_path):
    path = tmp_path / "ordinary-product-table.xlsx"
    workbook = Workbook()
    sheet = workbook.active
    sheet.append(["STYLE", "CODE", 'SIZE "S"', "Product Name", "Color"])
    sheet.append(["Style notes", "FIELD-001", 4, "Field jacket", "Green"])
    workbook.save(path)
    workbook.close()

    (product,) = list(supplier_excel_units(path, None))
    assert product["item_locator"] == 'sheet="Sheet";row=2'
    assert {claim["field"]: claim["value"] for claim in product["unit_payload"]["fields"]} == {
        "name": "Field jacket",
        "color_label": "Green",
    }
