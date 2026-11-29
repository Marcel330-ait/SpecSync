"""Authentic, bounded excerpts from persisted original bytes on PostgreSQL."""

from datetime import datetime
from io import BytesIO
from random import Random
from struct import unpack_from
from uuid import UUID, uuid4
from xml.etree import ElementTree
from zipfile import ZIP_DEFLATED, ZIP_LZMA, ZipFile

from openpyxl import Workbook
from openpyxl.drawing.image import Image as WorkbookImage
from PIL import Image
from specsync import source_preview
from specsync.storage import object_key
from specsync.upload import SOURCE_MEDIA_TYPES

API = "/api/v1"


def upload(client, identity, name, content):
    suffix = "." + name.rsplit(".", 1)[-1]
    response = client.post(
        f"{API}/imports",
        headers={**identity, "Idempotency-Key": str(uuid4())},
        files={"file": (name, content, SOURCE_MEDIA_TYPES[suffix])},
    )
    assert response.status_code == 202, response.text
    return response.json()["file_id"]


def preview(client, identity, file_id, *, row=2, column=1, sheet=None):
    params = {"row": row, "column": column}
    if sheet is not None:
        params["sheet"] = sheet
    return client.get(f"{API}/source-files/{file_id}/tabular-excerpt", params=params, headers=identity)


def reason(response, file_id, expected_reason, status=422):
    assert response.status_code == status, response.text
    payload = response.json()
    assert payload["code"] == "source_preview_unavailable"
    assert payload["details"] == {
        "reason": expected_reason,
        "download_path": f"{API}/source-files/{file_id}/download",
    }


def cells(result, row_number):
    row = next(item for item in result["rows"] if item["row"] == row_number)
    return {cell["column"]: cell for cell in row["cells"]}


def workbook_bytes():
    workbook = Workbook()
    catalog = workbook.active
    catalog.title = "Catalog"
    catalog.append(["Name", "Text code", "Expression", "Numeric code", "Date"])
    catalog.append(["Jacket", "00042", "=SUM(D2,5)", 42, datetime(2026, 1, 5)])
    catalog["D2"].number_format = "00000"
    other = workbook.create_sheet("Other")
    other.append(["Separate sheet"])
    buffer = BytesIO()
    workbook.save(buffer)
    workbook.close()

    result = BytesIO()
    with ZipFile(buffer) as source, ZipFile(result, "w", ZIP_DEFLATED) as archive:
        for member in source.namelist():
            data = source.read(member)
            if member == "xl/worksheets/sheet1.xml":
                root = ElementTree.fromstring(data)
                xml = "{http://schemas.openxmlformats.org/spreadsheetml/2006/main}"
                root.find(f"{xml}dimension").set("ref", "A1:A1")
                cell = root.find(f".//{xml}c[@r='C2']")
                assert cell.find(f"{xml}f").text == "SUM(D2,5)"
                value = cell.find(f"{xml}v")
                if value is None:
                    value = ElementTree.SubElement(cell, f"{xml}v")
                value.text = "9999"
                data = ElementTree.tostring(root)
            archive.writestr(member, data)
    return result.getvalue()


def test_csv_preview_uses_physical_record_lines_and_preserves_inert_original_text(client, seed):
    detail = "X" * (source_preview.MAX_PREVIEW_CELL_TEXT + 11)
    original = (
        "\ufeffname,color,notes\r\n"
        'Jacket,Navy,"line one\r\nline two"\r\n'
        "Coat,Red,=2+2\r\n"
        f"Blazer,Black,{detail}\r\n"
        "Parka,Gray,literal\r\n"
    ).encode()
    file_id = upload(client, seed.employee, "source.csv", original)
    response = preview(client, seed.employee, file_id, row=4, column=3)
    assert response.status_code == 200, response.text
    assert response.headers["Cache-Control"] == "private, no-store"
    result = response.json()
    assert result["file_id"] == file_id
    assert result["format"] == "csv" and result["sheet"] is None
    assert result["selected"] == {"row": 4, "column": 3}
    assert [item["row"] for item in result["rows"]] == [2, 4, 5, 6]
    assert all(len(item["cells"]) <= 7 for item in result["rows"])
    assert cells(result, 2)[3]["text"] == "line one\r\nline two"
    assert cells(result, 4)[3]["text"] == "=2+2"
    assert cells(result, 4)[3]["kind"] == "text"
    assert cells(result, 5)[3]["text"] == detail[: source_preview.MAX_PREVIEW_CELL_TEXT]
    assert cells(result, 5)[3]["truncated"] is True
    reason(preview(client, seed.employee, file_id, row=3), file_id, "location_not_found")
    reason(preview(client, seed.employee, file_id, sheet="Catalog"), file_id, "sheet_not_available")

    download = client.get(f"{API}/source-files/{file_id}/download", headers=seed.employee)
    assert download.status_code == 200, download.text
    signed = download.json()
    assert (signed["original_filename"], signed["content_type"], signed["byte_size"]) == (
        "source.csv",
        "text/csv",
        len(original),
    )
    assert client.get(signed["url"], headers=seed.employee).content == original


def test_xlsx_preview_reads_exact_sheet_and_formula_expression_without_cached_result(client, seed):
    file_id = upload(client, seed.employee, "catalog.xlsx", workbook_bytes())
    response = preview(client, seed.employee, file_id, row=2, column=3, sheet="Catalog")
    assert response.status_code == 200, response.text
    result = response.json()
    assert result["sheet"] == "Catalog" and result["format"] == "xlsx"
    assert result["selected"] == {"row": 2, "column": 3}
    source_cells = cells(result, 2)
    assert source_cells[1]["text"] == "Jacket"
    assert source_cells[2]["text"] == "00042"
    assert source_cells[3]["kind"] == "formula" and source_cells[3]["text"] == "=SUM(D2,5)"
    assert source_cells[4]["text"] == "42" and source_cells[4]["number_format"] == "00000"
    assert source_cells[5]["kind"] == "date" and source_cells[5]["text"].startswith("2026-01-05")
    assert all(cell["text"] != "9999" for cell in source_cells.values())
    reason(preview(client, seed.employee, file_id, sheet="Other", row=20), file_id, "location_not_found")
    reason(preview(client, seed.employee, file_id, sheet="catalog"), file_id, "sheet_not_available")
    assert preview(client, seed.other, file_id, sheet="Catalog").status_code == 404
    assert preview(client, None, file_id, sheet="Catalog").status_code == 401


def test_xlsx_without_a_requested_sheet_opens_the_first_visible_worksheet(client, seed):
    with BytesIO() as output:
        workbook = Workbook()
        workbook.active.title = "Hidden"
        workbook.active.sheet_state = "hidden"
        visible = workbook.create_sheet("Opening worksheet")
        visible.append(["Product name"])
        workbook.save(output)
        workbook.close()
        file_id = upload(client, seed.employee, "opening-cells.xlsx", output.getvalue())

    response = preview(client, seed.employee, file_id, row=1, column=1)
    assert response.status_code == 200, response.text
    assert response.json()["sheet"] == "Opening worksheet"
    assert cells(response.json(), 1)[1]["text"] == "Product name"
    reason(preview(client, seed.employee, file_id, row=1, sheet="Hidden"), file_id, "sheet_not_available")
    assert preview(client, seed.other, file_id, row=1).status_code == 404


def test_image_heavy_xlsx_preview_uses_verified_saved_cells(client, seed, storage):
    side = 1280
    photo = BytesIO()
    with Image.frombytes("RGB", (side, side), Random(88).randbytes(side * side * 3)) as image:
        image.save(photo, format="JPEG", quality=96)

    workbook = Workbook()
    catalog = workbook.active
    catalog.title = "供应商目录"
    catalog.append(["款号", "成分"])
    catalog.append(["00037", "60% 棉 / 40% 涤纶"])
    for cell in ("E2", "E3", "E4"):
        catalog.add_image(WorkbookImage(BytesIO(photo.getvalue())), cell)
    output = BytesIO()
    workbook.save(output)
    workbook.close()
    original = output.getvalue()
    assert source_preview.MAX_PREVIEW_CSV_BYTES < len(original) < source_preview.MAX_PREVIEW_EXPANDED_BYTES

    file_id = upload(client, seed.employee, "with-photos.xlsx", original)
    response = preview(client, seed.employee, file_id, sheet=catalog.title, row=2, column=2)
    assert response.status_code == 200, response.text
    excerpt = response.json()
    assert excerpt["selected"] == {"row": 2, "column": 2}
    assert [cells(excerpt, 2)[column]["text"] for column in (1, 2)] == ["00037", "60% 棉 / 40% 涤纶"]
    assert preview(client, seed.other, file_id, sheet=catalog.title).status_code == 404

    stored = storage.original_path(object_key(seed.company_id, UUID(file_id)))
    with stored.open("r+b") as stream:
        start = stream.read(1)
        stream.seek(0)
        stream.write(bytes([start[0] ^ 1]))
    reason(preview(client, seed.employee, file_id, sheet=catalog.title), file_id, "integrity_mismatch")


def test_xlsx_excerpt_keeps_deep_source_coordinates(client, seed):
    workbook = Workbook()
    catalog = workbook.active
    catalog.title = "Long catalog"
    catalog["A1"] = "Code"
    catalog["A20011"] = "00021"
    catalog["B20011"] = "=A20011+1"
    output = BytesIO()
    workbook.save(output)
    workbook.close()

    file_id = upload(client, seed.employee, "long-catalog.xlsx", output.getvalue())
    response = preview(client, seed.employee, file_id, sheet=catalog.title, row=20011, column=2)
    assert response.status_code == 200, response.text
    assert response.json()["selected"] == {"row": 20011, "column": 2}
    row = cells(response.json(), 20011)
    assert row[1]["text"] == "00021"
    assert row[2]["kind"] == "formula" and row[2]["text"] == "=A20011+1"


def test_selection_size_and_format_limits_reject_before_original_access(client, seed, monkeypatch):
    csv_file = upload(client, seed.employee, "small.csv", b"name\nParka\n")
    pdf_file = upload(client, seed.employee, "source.pdf", b"%PDF-1.7 sample")
    large_file = upload(client, seed.employee, "large.csv", b"name\n" + b"x" * source_preview.MAX_PREVIEW_CSV_BYTES)

    def unexpected_access(_source, _storage_root):
        raise AssertionError("A disallowed preview reached original storage")

    monkeypatch.setattr(source_preview, "verified_original", unexpected_access)
    reason(preview(client, seed.employee, csv_file, row=4097), csv_file, "position_outside_preview")
    reason(preview(client, seed.employee, csv_file, column=65), csv_file, "position_outside_preview")
    reason(preview(client, seed.employee, pdf_file), pdf_file, "unsupported_media_type")
    reason(preview(client, seed.employee, large_file), large_file, "source_too_large")
    with source_preview.PREVIEW_SLOTS, source_preview.PREVIEW_SLOTS:
        reason(preview(client, seed.employee, csv_file), csv_file, "preview_busy", status=429)


def test_xlsx_expansion_budget_counts_all_media_named_members(client, seed, monkeypatch):
    budget = 12 * 1024 * 1024
    monkeypatch.setattr(source_preview, "MAX_PREVIEW_EXPANDED_BYTES", budget)
    output = BytesIO(workbook_bytes())
    with ZipFile(output, "a", ZIP_DEFLATED) as archive:
        archive.writestr("xl/media/cover.jpg", b"x" * (budget // 2))
        archive.writestr("xl/media/other.jpg", b"y" * (budget // 2))
    bomb = upload(client, seed.employee, "media-shaped-expansion.xlsx", output.getvalue())

    def unsafe_workbook_open(*_args, **_kwargs):
        raise AssertionError("A media filename must not exempt an entry from the archive budget")

    monkeypatch.setattr(source_preview, "read_structural_workbook", unsafe_workbook_open)
    reason(preview(client, seed.employee, bomb, sheet="Catalog"), bomb, "layout_limits")


def test_corrupt_bytes_and_excessively_expanded_zip_return_explicit_fallback(client, seed, storage, monkeypatch):
    malformed = upload(client, seed.employee, "malformed.xlsx", b"This is not a ZIP.")
    tampered = upload(client, seed.employee, "source.csv", b"name\nCoat\n")
    storage.original_path(object_key(seed.company_id, UUID(tampered))).write_bytes(b"name\nSuit\n")
    reason(preview(client, seed.employee, tampered), tampered, "integrity_mismatch")
    reason(preview(client, seed.employee, malformed, sheet="Catalog"), malformed, "unreadable_source")

    invalid_deflate = bytearray(workbook_bytes())
    with ZipFile(BytesIO(invalid_deflate)) as archive:
        sheet_offset = archive.getinfo("xl/worksheets/sheet1.xml").header_offset
    filename_size, extra_size = unpack_from("<HH", invalid_deflate, sheet_offset + 26)
    invalid_deflate[sheet_offset + 30 + filename_size + extra_size] = 0xFF
    invalid_member = upload(client, seed.employee, "damaged_xlsx.xlsx", bytes(invalid_deflate))
    reason(preview(client, seed.employee, invalid_member, sheet="Catalog"), invalid_member, "unreadable_source")

    budget = 12 * 1024 * 1024
    monkeypatch.setattr(source_preview, "MAX_PREVIEW_EXPANDED_BYTES", budget)
    buffer = BytesIO(workbook_bytes())
    with ZipFile(buffer, "a", ZIP_DEFLATED) as archive:
        archive.writestr("oversized.xml", b"x" * (budget + 1))
    bomb = upload(client, seed.employee, "expansion.xlsx", buffer.getvalue())

    def unsafe_workbook_open(*_args, **_kwargs):
        raise AssertionError("The workbook parser ran before the archive budget check")

    monkeypatch.setattr(source_preview, "read_structural_workbook", unsafe_workbook_open)
    reason(preview(client, seed.employee, bomb, sheet="Catalog"), bomb, "layout_limits")

    lzma = BytesIO()
    with ZipFile(lzma, "w", ZIP_LZMA) as archive:
        archive.writestr("xl/workbook.xml", b"<synthetic />")
    wrong_codec = upload(client, seed.employee, "compression.xlsx", lzma.getvalue())
    reason(preview(client, seed.employee, wrong_codec, sheet="Catalog"), wrong_codec, "unsupported_zip_compression")
