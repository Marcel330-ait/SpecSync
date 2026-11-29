import re
from pathlib import Path
from uuid import uuid4
from zipfile import ZipFile

import pytest
from defusedxml.ElementTree import fromstring
from openpyxl import Workbook
from openpyxl.styles import Font
from specsync.supplier_excel import (
    LIMIT_CODE,
    MAX_SHEET_ROWS,
    InvalidSupplierWorkbook,
    inspect_workbook_archive,
    supplier_excel_units,
)


def save(workbook: Workbook, path: Path) -> Path:
    workbook.save(path)
    workbook.close()
    return path


def claims(unit: dict, field: str) -> list[dict]:
    return [item for item in unit["unit_payload"]["fields"] if item["field"] == field]


def issues(unit: dict) -> dict[str, dict]:
    return {item["code"]: item for item in unit["unit_payload"]["review_issues"]}


def test_heading_groups_and_repeated_tables_preserve_exact_source_positions(tmp_path):
    workbook = Workbook()
    sheet = workbook.active
    sheet.title = "Catalog"
    sheet["A1"] = "Product"
    sheet["A2"] = "Winter line catalog"
    sheet.merge_cells("A4:A5")
    sheet["A4"] = "Product Name"
    sheet.merge_cells("B4:C4")
    sheet["B4"] = "Supplier"
    sheet["B5"] = "Code"
    sheet["C5"] = "Color"
    sheet["A6"], sheet["B6"], sheet["C6"] = "Field Jacket", "00019", "Black"
    sheet["A9"], sheet["B9"], sheet["C9"] = "Colour", "Product Name", "Style No."
    sheet["A11"], sheet["B11"], sheet["C11"] = "Cream", "Wool Coat", "0042"
    another = workbook.create_sheet("上装")
    another.append(["商品 名称", "货号", "颜色"])
    another.append(["Round Neck", "00911", "Red"])
    source = save(workbook, tmp_path / "vendor-example")
    supplier_id = uuid4()

    units = list(supplier_excel_units(source, supplier_id))
    assert [unit["item_locator"] for unit in units] == [
        'sheet="Catalog";row=6',
        'sheet="Catalog";row=11',
        'sheet="\\u4e0a\\u88c5";row=2',
    ]
    assert [unit["unit_payload"]["sequence"] for unit in units] == [1, 2, 3]
    assert all(not issues(unit) for unit in units)
    code = claims(units[0], "supplier_identifier")[0]
    assert code["value"] == {"supplier_id": str(supplier_id), "raw_code": "00019"}
    assert code["raw_text"] == "00019"
    assert code["locator"] == {
        "format": "xlsx",
        "sheet": "Catalog",
        "row": 6,
        "column": 2,
        "cell": "B6",
        "column_name": "Supplier Code",
        "header_cells": ["B4", "B5"],
        "cell_type": "s",
    }
    assert claims(units[1], "name")[0]["locator"]["header_cells"] == ["B9"]
    assert claims(units[2], "supplier_identifier")[0]["value"]["raw_code"] == "00911"


def test_merged_data_sparse_rows_and_numeric_formula_code_require_review(tmp_path):
    workbook = Workbook()
    sheet = workbook.active
    sheet.title = "Styles"
    sheet.append(["Product Name", "Supplier Code", "Color", "Fabric Composition"])
    sheet.append(["Storm Coat", 12, "Navy", "100% cotton"])
    sheet["B2"].number_format = "0000"
    sheet.append([None, '=CONCAT("A-", 2)', "Rust", None])
    sheet.merge_cells("A2:A3")
    sheet.append([None, None, "White", "unknown"])
    sheet.append([None, '=CONCAT("A-", 3)', None, None])
    source = save(workbook, tmp_path / "capsule.xlsx")

    anchor, continuation, sparse, formulas_only = list(supplier_excel_units(source, uuid4()))
    name_claim = claims(anchor, "name")[0]
    assert name_claim["review_only"] is True
    assert name_claim["review_issue_ids"] == [issues(anchor)["merged_supplier_data"]["issue_id"]]
    assert name_claim["locator"]["merge_range"] == "A2:A3"
    assert not claims(anchor, "supplier_identifier")
    num = issues(anchor)["numeric_supplier_code"]["observations"][0]
    assert num["raw_text"] == "12" and num["locator"]["cell"] == "B2"
    assert num["locator"]["number_format"] == "0000"

    assert not claims(continuation, "name")
    assert not claims(continuation, "supplier_identifier")
    assert claims(continuation, "color_label")[0]["value"] == "Rust"
    assert [entry["locator"]["cell"] for entry in issues(continuation)["merged_supplier_data"]["observations"]] == [
        "A3",
        "A2",
    ]
    formula = issues(continuation)["supplier_formula"]["observations"][0]
    assert formula["raw_text"] == '=CONCAT("A-", 2)' and formula["locator"]["cell"] == "B3"

    assert not claims(sparse, "name") and not claims(sparse, "material_details")
    assert issues(sparse)["supplier_identity_missing"]["observations"][0]["locator"]["cell"] == "A4"
    assert formulas_only["unit_payload"]["error_code"] == "unresolved_supplier_row"
    assert "supplier_formula" in issues(formulas_only)


def test_full_width_title_does_not_consume_first_row_of_real_two_level_header(tmp_path):
    workbook = Workbook()
    sheet = workbook.active
    sheet["A1"] = "Supplier assortment"
    sheet.merge_cells("A1:D1")
    sheet["A2"] = "Product Name"
    sheet.merge_cells("A2:A3")
    sheet["B2"] = "Supplier"
    sheet.merge_cells("B2:C2")
    sheet["D2"] = "Fabric Composition"
    sheet.merge_cells("D2:D3")
    sheet["B3"] = "Code"
    sheet["C3"] = "Color"
    sheet.append(["Harbor Shell", "MG-003", "Slate", "60% Cotton / 40% Nylon"])
    source = save(workbook, tmp_path / "title.xlsx")

    (unit,) = list(supplier_excel_units(source, None))
    assert unit["item_locator"] == 'sheet="Sheet";row=4'
    assert {item["field"] for item in unit["unit_payload"]["fields"]} == {
        "name",
        "supplier_code",
        "color_label",
        "material_details",
    }
    assert claims(unit, "supplier_code")[0]["locator"]["header_cells"] == ["B2", "B3"]
    assert not issues(unit)


def test_conflicting_material_alternatives_and_unmapped_source_columns(tmp_path):
    workbook = Workbook()
    sheet = workbook.active
    sheet.append(["Item Name", "Material", "Fabric Composition", "Packaging Remark"])
    sheet.append(["Trail Coat", "100% cotton", "100% nylon", "Bag separately"])
    source = save(workbook, tmp_path / "conflicting.xlsx")

    (unit,) = list(supplier_excel_units(source, None))
    material = claims(unit, "material_details")
    assert {candidate["value"][0]["composition_text"] for candidate in material} == {"100% cotton", "100% nylon"}
    issue = issues(unit)["conflicting_supplier_values"]
    assert all(
        candidate["review_only"] and candidate["review_issue_ids"] == [issue["issue_id"]] for candidate in material
    )
    assert [candidate["locator"]["cell"] for candidate in issue["observations"]] == ["B2", "C2"]
    assert issues(unit)["unmapped_supplier_columns"]["observations"][0]["raw_text"] == "Bag separately"
    assert not claims(unit, "name")[0].get("review_only")
    assert list(supplier_excel_units(source, None)) == [unit]


def test_unrecognized_and_hidden_sheets_do_not_hide_later_valid_sheet(tmp_path):
    workbook = Workbook()
    workbook.active.title = "Supplier Notes"
    workbook.active.append(["Price list applies to samples only"])
    hidden = workbook.create_sheet("Archive")
    hidden.sheet_state = "hidden"
    hidden.append(["Product Name", "Colour"])
    hidden.append(["Do not consume this sheet", "Black"])
    valid = workbook.create_sheet("Samples")
    valid.append(["Style Code", "Colour"])
    valid.append(["00044", "Burgundy"])
    source = save(workbook, tmp_path / "multiple.xlsx")

    notes, archive, item = list(supplier_excel_units(source, None))
    assert notes["unit_payload"]["error_code"] == "supplier_header_unrecognized"
    assert issues(notes)["supplier_header_unrecognized"]["observations"][0]["locator"]["cell"] == "A1"
    assert archive["unit_payload"]["error_code"] == "hidden_supplier_sheet"
    assert not claims(item, "name")
    assert claims(item, "supplier_code")[0]["value"] == "00044"
    assert issues(item)["supplier_identity_missing"]


def test_headerless_product_cards_keep_each_cell_and_uncertainty_separate(tmp_path):
    workbook = Workbook()
    sheet = workbook.active
    sheet["B1"] = "Supplier's latest assortment, see each card for details"
    named = "A120\nPrinted Crew Neck\n\nIndigo\nMaterial：95%COTTON 5%SPANDEX(180GSM)\nSize：S\nSKU：AB00123456"
    layered = (
        "A120\nPrinted Crew Neck\n\nGrey\nMaterial: 100% Cotton\nMesh: 100% Polyester\nSize: S/M/L/XL\nSKU: AB00123456"
    )
    continued = "B44\nBrushed Trail Shirt\n\nBlue\nMaterial: Slub Jersey\n100% Polyester\nSize: L\nSKU: 00012"
    ambiguous = "B44\nBrushed Trail Shirt\n\nClay\nMaterial: 55% Cotton, 35% Nylon\nSize: UK 8\nSKU: BB00001234"
    range_size = "B44\nBrushed Trail Shirt\n\nBlue\nMaterial: Cotton Blend\nSize: 2-4/M\nSKU: BB00001234"
    split = "B45\nBrushed Trail Shirt\n\nBlue\nMaterial: 82.5% Polyester\n17.5% Spandex (220GSM)\nSize: M/L/2XL\nSKU: BB00001235"
    reversed_order = "B45\nBrushed Trail Shirt\n\nBlue\nMaterial: modal 92%, spandex 8%\nSize: M/L/2XL\nSKU: BB00001235"
    sheet["C3"], sheet["F3"], sheet["I3"], sheet["C7"] = named, layered, continued, ambiguous
    sheet["F7"] = range_size
    sheet["C9"], sheet["F9"] = split, reversed_order
    source = save(workbook, tmp_path / "multiline-cards.xlsx")

    units = list(supplier_excel_units(source, uuid4()))
    assert [unit["item_locator"] for unit in units] == [
        'sheet="Sheet";row=3;group=C',
        'sheet="Sheet";row=3;group=F',
        'sheet="Sheet";row=3;group=I',
        'sheet="Sheet";row=7;group=C',
        'sheet="Sheet";row=7;group=F',
        'sheet="Sheet";row=9;group=C',
        'sheet="Sheet";row=9;group=F',
    ]
    for unit, raw, cell, size in zip(
        units[:4],
        [named, layered, continued, ambiguous],
        ["C3", "F3", "I3", "C7"],
        [["S"], ["S", "M", "L", "XL"], ["L"], ["UK 8"]],
        strict=True,
    ):
        assert not claims(unit, "name")
        assert not claims(unit, "supplier_identifier")
        assert not claims(unit, "color_label")
        size_claim = claims(unit, "skus")[0]
        assert size_claim["value"] == [{"size_label": label} for label in size]
        assert size_claim["review_only"]
        assert size_claim["raw_text"] == raw
        assert size_claim["locator"]["cell"] == cell
        assert raw.splitlines()[size_claim["locator"]["cell_line"] - 1].startswith("Size")
        assert size_claim["review_issue_ids"] == [issues(unit)["product_card_skus"]["issue_id"]]
        source_observation, sku_observation = issues(unit)["product_card_source_values"]["observations"]
        assert source_observation["raw_text"] == raw and source_observation["locator"]["cell"] == cell
        assert sku_observation["raw_text"] == raw.splitlines()[-1][4:].strip()
        assert sku_observation["locator"]["cell"] == cell
        assert sku_observation["locator"]["cell_line"] == len(raw.splitlines())
        assert sku_observation["locator"]["column_name"] == "SKU"
    for unit, expected, line in [(units[0], "95%COTTON 5%SPANDEX", 5), (units[2], "100% Polyester", 6)]:
        composition = claims(unit, "material_details")[0]
        assert composition["value"] == [{"composition_text": expected}]
        assert composition["review_only"] and composition["locator"]["cell_line"] == line
        assert composition["review_issue_ids"] == [issues(unit)["product_card_material_details"]["issue_id"]]
    for unit in [units[1], units[3]]:
        assert not claims(unit, "material_details")
        assert issues(unit)["product_card_material_details"]["field_path"] == "material_details"
    assert units[4]["unit_payload"]["fields"] == []
    assert issues(units[4])["product_card_skus"]["observations"][0]["raw_text"] == range_size
    split_composition = claims(units[5], "material_details")[0]
    assert split_composition["value"] == [{"composition_text": "82.5% Polyester\n17.5% Spandex"}]
    assert (split_composition["locator"]["cell_line"], split_composition["locator"]["cell_line_end"]) == (5, 6)
    assert claims(units[6], "material_details")[0]["value"] == [{"composition_text": "modal 92%, spandex 8%"}]


def test_product_card_signature_does_not_replace_tables_or_classify_a_single_card(tmp_path):
    workbook = Workbook()
    original = workbook.active
    original.title = "Notes"
    card = "Supplier handbook example\nMaterial: 100% Cotton\nSize: S\nSKU: EXAMPLE"
    original["C3"] = card
    table = workbook.create_sheet("Products")
    table.append(["Product Name", "Supplier Code", "Notes", "Instructions"])
    table.append(["Standard Product", "P0001", card, card])
    source = save(workbook, tmp_path / "normal-table-with-notes.xlsx")

    note, product = list(supplier_excel_units(source, None))
    assert note["unit_payload"]["error_code"] == "supplier_header_unrecognized"
    assert product["item_locator"] == 'sheet="Products";row=2'
    assert claims(product, "name")[0]["value"] == "Standard Product"
    assert claims(product, "supplier_code")[0]["value"] == "P0001"
    assert not claims(product, "skus")


def test_style_only_columns_and_rows_do_not_expand_the_data_geometry(tmp_path):
    workbook = Workbook()
    sheet = workbook.active
    sheet["A1"], sheet["B1"], sheet["AQ1"] = "Product Name", "Supplier Code", "Fabric Composition"
    sheet["A2"], sheet["AQ2"] = "Harbor Coat", "100% Cotton"
    sheet["AQ2"].font = Font(bold=True)
    sheet.merge_cells("A2:A3")
    sheet["B3"] = '=CONCAT("ITEM-", 4)'
    raw = save(workbook, tmp_path / "raw.xlsx")
    updated = tmp_path / "styled-supplier.xlsx"
    with ZipFile(raw) as original, ZipFile(updated, "w") as transformed:
        for entry in original.infolist():
            content = original.read(entry)
            if entry.filename == "xl/worksheets/sheet1.xml":
                content = content.replace(b'ref="A1:AQ3"', b'ref="A1:XFD1048576"')
                # A blank cell still advances the physical position of the next implicit cell.
                before = b'<c r="AQ2"'
                assert before in content
                content = content.replace(before, b'<c r="AP2" s="1"/><c')
                before = b'</is></c></row><row r="3"'
                assert before in content
                content = content.replace(before, b'</is></c><c r="BT2" s="1" t="n"><v/></c></row><row r="3"')
                content, substitutions = re.subn(rb"</f><v\s*/>|</f><v></v>", b"</f>", content)
                assert substitutions == 1
                content = content.replace(
                    b"</sheetData>",
                    b'<row r="1048576" s="1" customFormat="1">'
                    b'<c r="XFD1048576" t="inlineStr"><is><t/></is></c></row></sheetData>',
                )
            transformed.writestr(entry, content)

    with ZipFile(updated) as archive:
        (geometry,) = inspect_workbook_archive(archive).values()
    assert (geometry.last_row, geometry.last_column, geometry.cell_count) == (3, 43, 6)
    anchor, formula = list(supplier_excel_units(updated, None))
    material = claims(anchor, "material_details")[0]
    assert material["value"] == [{"composition_text": "100% Cotton"}]
    assert material["locator"]["cell"] == "AQ2"
    assert claims(anchor, "name")[0]["locator"]["merge_range"] == "A2:A3"
    observation = issues(formula)["supplier_formula"]["observations"][0]
    assert observation["raw_text"] == '=CONCAT("ITEM-", 4)'
    assert observation["locator"]["cell"] == "B3"


@pytest.mark.parametrize("coordinate", ["BT2", f"B{MAX_SHEET_ROWS + 1}"])
def test_cacheless_formula_still_contributes_to_layout_limits(tmp_path, coordinate):
    workbook = Workbook()
    sheet = workbook.active
    sheet.append(["Product Name", "Supplier Code"])
    sheet["A2"] = "Harbor Coat"
    sheet[coordinate] = "=42"
    path = save(workbook, tmp_path / "out-of-profile.xlsx")
    with ZipFile(path) as archive:
        xml = fromstring(archive.read("xl/worksheets/sheet1.xml"))
        formula = xml.find(f".//{{*}}c[@r='{coordinate}']")
        assert formula is not None and formula.findtext("{*}f") == "42" and not formula.findtext("{*}v")
    with pytest.raises(InvalidSupplierWorkbook) as error:
        next(supplier_excel_units(path, None))
    assert error.value.code == LIMIT_CODE


@pytest.mark.parametrize(
    ("replacement", "pattern"),
    [
        (b"A1:XFD1048576", b"A4:B4"),
        (b"AZZ2", b"B2"),
    ],
)
def test_preflight_checks_late_sheet_geometry_before_yielding_first_record(tmp_path, replacement, pattern):
    workbook = Workbook()
    workbook.active.append(["Product Name", "Color"])
    workbook.active.append(["First record", "Green"])
    later = workbook.create_sheet("Later")
    later.append(["Product Name", "Color"])
    later.append(["Next record", "Blue"])
    later.merge_cells("A4:B4")
    raw = save(workbook, tmp_path / "raw.xlsx")
    updated = tmp_path / "changes.xlsx"
    with ZipFile(raw) as original, ZipFile(updated, "w") as transformed:
        for entry in original.infolist():
            content = original.read(entry)
            if entry.filename == "xl/worksheets/sheet2.xml":
                marker = b'ref="' if b":" in pattern else b'r="'
                assert marker + pattern + b'"' in content
                content = content.replace(marker + pattern + b'"', marker + replacement + b'"')
            transformed.writestr(entry, content)

    with pytest.raises(InvalidSupplierWorkbook) as error:
        next(supplier_excel_units(updated, None))
    assert error.value.code == LIMIT_CODE


def test_missing_package_has_malformed_error_code(tmp_path):
    original = tmp_path / "invalid.xlsx"
    original.write_text("This is not a workbook", encoding="utf-8")
    with pytest.raises(InvalidSupplierWorkbook) as error:
        list(supplier_excel_units(original, None))
    assert error.value.code == "invalid_supplier_workbook"
