"""Validate large-workbook structural isolation and durable review batching."""

import hashlib
from pathlib import Path
from random import Random
from uuid import UUID
from zipfile import ZipFile

import pytest
from openpyxl import Workbook
from openpyxl.drawing.image import Image as WorkbookImage
from openpyxl.styles import Font
from PIL import Image
from specsync import worker
from specsync.models import ImportChunk, ImportItem, ProductDraft, SourceFile
from specsync.supplier_excel import InvalidSupplierWorkbook, supplier_excel_units
from specsync.xlsx_structure import XlsxStructureError, open_structural_archive, read_structural_workbook
from sqlalchemy import select

_MEDIA = "xl/media/image1.png"
_RELATIONSHIPS = "xl/_rels/workbook.xml.rels"
_EXPANSION = 32 * 1024


def _workbook(path: Path, row_count: int = 1) -> Path:
    picture = path.with_suffix(".png")
    with Image.frombytes("RGB", (128, 128), Random(128).randbytes(128 * 128 * 3)) as image:
        image.save(picture)
    workbook = Workbook()
    catalog = workbook.active
    catalog.title = "Catalog"
    catalog.append(["name", "supplier_code", "color_label", "material"])
    for index in range(row_count):
        catalog.append([f"Field jacket {index}", f"FIELD-{index}", "Navy", "100% cotton"])
    catalog.add_image(WorkbookImage(str(picture)), "F3")
    pending = workbook.create_sheet("Manual")
    pending.append(["Product Name", "Supplier Code", "Material"])
    pending.append(["Hooded coat", "VARIANTS-01", "Linen"])
    pending.append(["Trim coat", "VARIANTS-01", None])
    pending.merge_cells("C2:C3")
    workbook.save(path)
    workbook.close()
    return path


def _rewrite(original: Path, destination: Path, part: str, replace) -> None:
    with ZipFile(original) as source, ZipFile(destination, "w") as target:
        for entry in source.infolist():
            bytes_ = source.read(entry)
            target.writestr(entry, replace(bytes_) if entry.filename == part else bytes_)


def test_structural_budget_excludes_media_and_refuses_to_open_it(tmp_path):
    original = _workbook(tmp_path / "original.xlsx")
    with ZipFile(original) as archive:
        assert archive.getinfo(_MEDIA).file_size > _EXPANSION
    with open_structural_archive(original, max_expanded_bytes=_EXPANSION) as archive:
        with pytest.raises(XlsxStructureError, match="points to an embedded image"):
            archive.open(_MEDIA)
        workbook = read_structural_workbook(archive)
        try:
            assert workbook["Catalog"]["A2"].value == "Field jacket 0"
        finally:
            workbook.close()


def test_declared_embedded_images_have_an_independent_expansion_limit(tmp_path, monkeypatch):
    original = _workbook(tmp_path / "original.xlsx")
    with ZipFile(original) as archive:
        image_size = archive.getinfo(_MEDIA).file_size
    monkeypatch.setattr("specsync.xlsx_structure.MAX_MEDIA_EXPANDED_BYTES", image_size - 1)
    with (
        pytest.raises(XlsxStructureError, match="archive exceeds its expansion budget"),
        open_structural_archive(original, max_expanded_bytes=_EXPANSION),
    ):
        pass


def test_media_relationship_cannot_bypass_the_structural_budget(tmp_path):
    original = _workbook(tmp_path / "original.xlsx")
    spoofed = tmp_path / "spoofed.xlsx"
    _rewrite(
        original,
        spoofed,
        _RELATIONSHIPS,
        lambda xml: xml.replace(b'/xl/worksheets/sheet1.xml"', b'/xl/media/image1.png"'),
    )
    with pytest.raises(InvalidSupplierWorkbook, match="points to an embedded image"):
        next(supplier_excel_units(spoofed, None))

    spoofed_type = tmp_path / "spoofed_type.xlsx"
    _rewrite(
        original,
        spoofed_type,
        "[Content_Types].xml",
        lambda xml: xml.replace(
            b"</Types>",
            b'<Override PartName="/xl/media/image1.png" ContentType="application/xml"/></Types>',
        ),
    )
    with (
        pytest.raises(XlsxStructureError, match="archive exceeds its expansion budget"),
        open_structural_archive(spoofed_type, max_expanded_bytes=_EXPANSION),
    ):
        pass


def test_canonical_fallback_bounds_style_cells_and_keeps_real_extra_values(tmp_path, monkeypatch):
    workbook = Workbook()
    workbook.active.append(["name", "supplier_code"])
    workbook.active.append(["Field jacket", "A-1"])
    workbook.active.append(["Next jacket", "A-2", "Unmapped third field"])
    workbook.active["XFD2"].font = Font(bold=True)
    workbook.active["XFD1048576"].font = Font(bold=True)
    path = tmp_path / "canonical-styled.xlsx"
    workbook.save(path)
    workbook.close()

    monkeypatch.setattr("specsync.supplier_excel.MAX_WORKBOOK_CELLS", 3)
    content_type = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
    with worker._worksheets(path, content_type) as sheets:
        _, rows = next(sheets)
        assert [len(row.values) for row in rows] == [3, 3, 3]

    source = SourceFile(content_type=content_type)
    good, bad = worker._rows(source, path)
    assert good["item_locator"] == 'sheet="Sheet";row=2'
    assert good["unit_payload"]["fields"][1]["value"] == "A-1"
    assert bad["unit_payload"]["error"] == "The row has data beyond the declared headers"


def test_canonical_fallback_preflights_later_sheet_width_before_emitting_any_row(tmp_path, monkeypatch):
    workbook = Workbook()
    workbook.active.append(["name", "supplier_code"])
    workbook.active.append(["Field jacket", "A-1"])
    overwide = workbook.create_sheet("Later")
    overwide.append(["name", "supplier_code"])
    overwide.append(["Next jacket", "A-2"])
    overwide["XFD2"] = "Real extra value"
    path = tmp_path / "canonical-overwide.xlsx"
    workbook.save(path)
    workbook.close()

    monkeypatch.setattr("specsync.supplier_excel.MAX_WORKBOOK_CELLS", 3)
    source = SourceFile(content_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")
    with pytest.raises(InvalidSupplierWorkbook, match="data or merge row or column limit"):
        next(worker._rows(source, path))


def test_mixed_workbook_advances_checkpoints_and_defers_merged_values(client, seed, db_factory, storage, tmp_path):
    catalog_rows = 2 * worker.CHUNK_SIZE + 2
    original = _workbook(tmp_path / "supplier.xlsx", row_count=catalog_rows)
    with original.open("rb") as stream:
        digest = hashlib.file_digest(stream, "sha256").hexdigest()
        stream.seek(0)
        uploaded = client.post(
            "/api/v1/imports",
            headers={**seed.employee, "Idempotency-Key": "media-catalog-checkpoints"},
            files={
                "file": (original.name, stream, "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")
            },
        )
    assert uploaded.status_code == 202, uploaded.text
    job_id = UUID(uploaded.json()["job_id"])
    source_file_id = UUID(uploaded.json()["file_id"])
    path = f"/api/v1/imports/{job_id}"

    assert worker.run_once(db_factory, storage)
    status = client.get(path, headers=seed.employee).json()
    assert status["status"] == "running" and status["expected_items"] == catalog_rows + 2
    assert worker.run_once(db_factory, storage)
    status = client.get(path, headers=seed.employee).json()
    assert status["status"] == "running"
    # Chunks with the same ready time can be claimed in either order.
    assert status["succeeded_items"] in {worker.CHUNK_SIZE, (catalog_rows + 2) % worker.CHUNK_SIZE}
    with db_factory() as db:
        successful = db.scalars(
            select(ImportChunk).where(ImportChunk.job_id == job_id, ImportChunk.state == "succeeded")
        ).all()
        assert len(successful) == 1
    assert worker.run_once(db_factory, storage)
    assert worker.run_once(db_factory, storage)
    status = client.get(path, headers=seed.employee).json()
    assert status["status"] == "ready_for_review" and status["succeeded_items"] == catalog_rows + 2

    with db_factory() as db:
        source = db.get(SourceFile, source_file_id)
        with storage.original_path(source.object_key).open("rb") as stream:
            assert hashlib.file_digest(stream, "sha256").hexdigest() == digest == source.sha256
        assert len(db.scalars(select(ImportChunk).where(ImportChunk.job_id == job_id)).all()) == 3
        manual_rows = db.execute(
            select(ImportItem, ProductDraft)
            .join(ProductDraft, ProductDraft.import_item_id == ImportItem.item_id)
            .where(ImportItem.job_id == job_id, ImportItem.item_locator.startswith('sheet="Manual"'))
            .order_by(ImportItem.item_locator)
        ).all()
        assert len(manual_rows) == 2
        for item, draft in manual_rows:
            assert "material_details" not in draft.draft_payload
            assert {issue["code"] for issue in item.unit_payload["review_issues"]} == {"merged_supplier_data"}
