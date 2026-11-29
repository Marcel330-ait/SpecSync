"""The gallery reads a saved original and preserves the embedded image bytes."""

import os
from concurrent.futures import ThreadPoolExecutor
from io import BytesIO
from random import Random
from threading import BoundedSemaphore, Event
from uuid import UUID, uuid4
from xml.etree import ElementTree
from zipfile import ZIP_DEFLATED, ZipFile

from openpyxl import Workbook
from openpyxl.drawing.image import Image as WorksheetImage
from openpyxl.drawing.spreadsheet_drawing import AnchorMarker, TwoCellAnchor
from PIL import Image
from specsync import verified_original, xlsx_images
from specsync.storage import object_key

API = "/api/v1"
XLSX = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"


def fixture(*, external_reference=False, spoofed_member=False, extra_rows=0):
    workbook = Workbook()
    sheet = workbook.active
    sheet.title = "Catalog"
    sheet.append(["name", "supplier_code"])
    sheet.append(["Synthetic coat", "F-001"])
    for number in range(extra_rows):
        sheet.append([f"Synthetic jacket {number}", f"S-{number:06}"])
    for position, media, size in (("A2", "JPEG", (20, 30)), ("Y5", "PNG", (40, 22))):
        raster = BytesIO()
        with Image.new("RGB", size, (35, 92, 180)) as picture:
            picture.save(raster, media)
        raster.seek(0)
        embedded = WorksheetImage(raster)
        if position == "Y5":
            embedded.anchor = TwoCellAnchor(
                _from=AnchorMarker(col=24, row=4),
                to=AnchorMarker(col=27, row=9),
            )
            sheet.add_image(embedded)
        else:
            sheet.add_image(embedded, position)
    original = BytesIO()
    workbook.save(original)
    workbook.close()
    if not external_reference and not spoofed_member:
        return original.getvalue()

    changed = BytesIO()
    with ZipFile(original) as source, ZipFile(changed, "w", ZIP_DEFLATED) as revised:
        for entry in source.namelist():
            part = source.read(entry)
            if external_reference and entry == "xl/drawings/_rels/drawing1.xml.rels":
                root = ElementTree.fromstring(part)
                root[0].set("TargetMode", "External")
                root[0].set("Target", "https://example.invalid/image.jpg")
                part = ElementTree.tostring(root)
            revised.writestr(entry, part)
        if spoofed_member:
            revised.writestr("xl/media/image3.png", "<html>not an image</html>")
    return changed.getvalue()


def upload(client, seed, raw, *, name="fixture.xlsx", mime=XLSX):
    response = client.post(
        f"{API}/imports",
        headers={**seed.employee, "Idempotency-Key": str(uuid4())},
        files={"file": (name, raw, mime)},
    )
    assert response.status_code == 202
    return response.json()["file_id"]


def images(client, file_id, headers):
    return client.get(f"{API}/source-files/{file_id}/images", headers=headers)


def test_anchored_images_are_tenant_scoped_and_returned_losslessly(client, seed, storage):
    raw = fixture()
    file_id = upload(client, seed, raw)
    result = images(client, file_id, seed.employee)
    assert result.status_code == 200, result.text
    assert result.headers["cache-control"] == "private, no-store"
    listing = result.json()
    assert listing["total_count"] == 2
    assert not listing["unsupported_count"] and not listing["placement_incomplete"]
    assert images(client, file_id, seed.other).status_code == 404
    assert images(client, file_id, {}).status_code == 401
    expected = (
        ("xl/media/image1.jpeg", 2, 1, "image/jpeg", 20, 30),
        ("xl/media/image2.png", 5, 25, "image/png", 40, 22),
    )
    with ZipFile(BytesIO(raw)) as source:
        for entry, (name, row, column, media, width, height) in zip(listing["images"], expected, strict=True):
            assert entry["placements"] == [{"sheet": "Catalog", "row": row, "column": column}]
            assert (entry["width"], entry["height"]) == (width, height)
            route = f"{API}/source-files/{file_id}/images/{entry['image_id']}"
            asset = client.get(route, headers=seed.employee)
            assert asset.status_code == 200, asset.text
            assert asset.headers["content-type"] == media
            assert asset.headers["x-content-type-options"] == "nosniff"
            assert asset.headers["content-disposition"].startswith("attachment")
            assert asset.content == source.read(name)
            assert entry["byte_size"] == len(asset.content)
            assert client.get(route, headers=seed.other).status_code == 404
            preview = client.get(route, params={"thumbnail": True}, headers=seed.employee)
            assert preview.status_code == 200, preview.text
            assert preview.headers["content-type"] == media
            assert preview.headers["cache-control"] == "private, no-store"
            assert "content-disposition" not in preview.headers
            with Image.open(BytesIO(preview.content)) as picture:
                assert picture.size == (width, height)
                assert picture.mode == ("RGB" if media == "image/jpeg" else "RGBA")
            assert client.get(route, params={"thumbnail": True}, headers=seed.other).status_code == 404
    saved = storage.original_path(object_key(seed.company_id, UUID(file_id)))
    assert saved.read_bytes() == raw


def test_external_relationship_and_forged_raster_are_not_exposed_as_anchors(client, seed):
    file_id = upload(client, seed, fixture(external_reference=True, spoofed_member=True))
    result = images(client, file_id, seed.employee)
    assert result.status_code == 200, result.text
    listing = result.json()
    assert listing["total_count"] == 3 and listing["unsupported_count"] == 1
    jpeg, png = listing["images"]
    assert jpeg["placements"] == []
    assert png["placements"] == [{"sheet": "Catalog", "row": 5, "column": 25}]


def test_gallery_pages_keep_stable_positions_and_exact_anchor(client, seed):
    file_id = upload(client, seed, fixture())
    path = f"{API}/source-files/{file_id}/images"
    first = client.get(path, headers=seed.employee, params={"limit": 1}).json()
    assert first["offset"] == 0 and first["next_offset"] == 1
    assert first["images"][0]["position"] == 1
    second = client.get(path, headers=seed.employee, params={"limit": 1, "offset": first["next_offset"]}).json()
    assert second["offset"] == 1 and second["next_offset"] is None
    assert second["total_count"] == 2 and second["unsupported_count"] == 0
    assert second["images"][0]["position"] == 2
    assert second["images"][0]["placements"] == [{"sheet": "Catalog", "row": 5, "column": 25}]


def test_large_worksheet_anchors_use_streamed_markup(client, seed, monkeypatch):
    raw = fixture(extra_rows=600)
    with ZipFile(BytesIO(raw)) as archive:
        assert archive.getinfo("xl/worksheets/sheet1.xml").file_size > 4096
    # Relationship, drawing and workbook metadata stay bounded independently.
    monkeypatch.setattr(xlsx_images, "MAX_XML_PART_BYTES", 4096)
    file_id = upload(client, seed, raw)
    response = images(client, file_id, seed.employee)
    assert response.status_code == 200, response.text
    payload = response.json()
    assert not payload["placement_incomplete"]
    assert payload["images"][0]["placements"] == [{"sheet": "Catalog", "row": 2, "column": 1}]


def test_gallery_rejects_wrong_media_and_tampered_original(client, seed, storage, monkeypatch):
    csv_id = upload(client, seed, b"name,supplier_code\nCoat,QA-1\n", name="fixture.csv", mime="text/csv")
    result = images(client, csv_id, seed.employee)
    assert result.status_code == 422 and result.json()["details"]["reason"] == "unsupported_media_type"

    file_id = upload(client, seed, fixture())
    saved = storage.original_path(object_key(seed.company_id, UUID(file_id)))
    verify = verified_original.verify_original_stream
    verified_sizes = []

    def track_verification(source, original, size):
        verified_sizes.append(size)
        verify(source, original, size)

    monkeypatch.setattr(verified_original, "verify_original_stream", track_verification)
    listing = images(client, file_id, seed.employee)
    assert listing.status_code == 200, listing.text
    image_id = listing.json()["images"][0]["image_id"]
    assert client.get(f"{API}/source-files/{file_id}/images/{image_id}", headers=seed.employee).status_code == 200
    excerpt = client.get(
        f"{API}/source-files/{file_id}/tabular-excerpt",
        headers=seed.employee,
        params={"sheet": "Catalog", "row": 2, "column": 1},
    )
    assert excerpt.status_code == 200, excerpt.text
    assert verified_sizes == [saved.stat().st_size]

    original = saved.read_bytes()
    before = saved.stat()
    saved.write_bytes(bytes([original[0] ^ 1]) + original[1:])
    os.utime(saved, ns=(before.st_atime_ns, before.st_mtime_ns))
    assert saved.stat().st_mtime_ns == before.st_mtime_ns
    result = images(client, file_id, seed.employee)
    assert result.status_code == 422 and result.json()["details"]["reason"] == "integrity_mismatch"
    assert verified_sizes == [len(original), len(original)]


def test_gallery_caps_apply_before_expanding_a_picture(client, seed, monkeypatch):
    original = fixture()
    file_id = upload(client, seed, original)
    for cap in ("MAX_IMAGE_BYTES", "MAX_IMAGE_PIXELS"):
        with monkeypatch.context() as limits:
            limits.setattr(xlsx_images, cap, 1)
            result = images(client, file_id, seed.employee)
            assert result.status_code == 200, result.text
            assert result.json()["unsupported_count"] == 2 and result.json()["images"] == []

    monkeypatch.setattr(xlsx_images, "MAX_XLSX_UPLOAD_BYTES", len(original) - 1)
    result = images(client, file_id, seed.employee)
    assert result.status_code == 422 and result.json()["details"]["reason"] == "source_too_large"


def test_gallery_waits_for_a_reader_slot_and_reports_saturation(client, seed, monkeypatch):
    file_id = upload(client, seed, fixture())
    waiting = Event()

    class ObservedSlots(BoundedSemaphore):
        def acquire(self, blocking=True, timeout=None):
            if timeout is not None:
                waiting.set()
            return super().acquire(blocking, timeout)

    slots = ObservedSlots(value=2)
    monkeypatch.setattr(xlsx_images, "IMAGE_SLOTS", slots)
    with ThreadPoolExecutor(max_workers=1) as executor:
        with slots, slots:
            queued = executor.submit(images, client, file_id, seed.employee)
            assert waiting.wait(timeout=3)
            assert not queued.done()
        assert queued.result(timeout=5).status_code == 200

    monkeypatch.setattr(xlsx_images, "IMAGE_SLOT_WAIT_SECONDS", 0)
    with slots, slots:
        result = images(client, file_id, seed.employee)
    assert result.status_code == 429
    assert result.json()["details"]["reason"] == "preview_busy"
    assert "retry" in result.json()["message"]


def test_phone_sized_jpeg_has_small_oriented_thumbnail_and_lossless_original(client, seed):
    photo = BytesIO()
    with (
        Image.frombytes("RGB", (128, 128), Random(18).randbytes(128 * 128 * 3)) as tile,
        Image.new("RGB", (4000, 3400)) as picture,
    ):
        for top in range(0, picture.height, tile.height):
            for left in range(0, picture.width, tile.width):
                picture.paste(tile, (left, top))
        exif = Image.Exif()
        exif[274] = 6  # Rotate 90 degrees clockwise for display.
        picture.save(photo, "JPEG", quality=88, exif=exif)
    assert 8 * 1024 * 1024 < photo.tell() <= xlsx_images.MAX_IMAGE_BYTES
    saved_image = photo.getvalue()

    workbook = Workbook()
    workbook.active.add_image(WorksheetImage(photo), "E7")
    output = BytesIO()
    workbook.save(output)
    workbook.close()
    file_id = upload(client, seed, output.getvalue())

    listing = images(client, file_id, seed.employee)
    assert listing.status_code == 200, listing.text
    assert listing.json()["unsupported_count"] == 0
    image = listing.json()["images"][0]
    assert (image["width"], image["height"], image["byte_size"]) == (4000, 3400, len(saved_image))
    assert image["placements"] == [{"sheet": "Sheet", "row": 7, "column": 5}]

    route = f"{API}/source-files/{file_id}/images/{image['image_id']}"
    thumbnail = client.get(route, params={"thumbnail": True}, headers=seed.employee)
    assert thumbnail.status_code == 200, thumbnail.text
    assert len(thumbnail.content) <= xlsx_images.MAX_THUMBNAIL_BYTES
    with Image.open(BytesIO(thumbnail.content)) as preview:
        assert preview.size == (544, 640)
        assert not preview.getexif()

    original = client.get(route, headers=seed.employee)
    assert original.status_code == 200 and original.content == saved_image
