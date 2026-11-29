"""Exercise bounded multipart reception and import recovery across the real API and database."""

import errno
import hashlib
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from io import BytesIO
from threading import Barrier
from uuid import UUID

import httpx
import pytest
from anyio import run
from openpyxl import Workbook
from specsync import storage as original_storage
from specsync import upload, worker
from specsync.models import AuditLog, CompanyMember, ImportJob, OutboxEvent, ProductDraft, SourceFile
from sqlalchemy import func, select

IMPORTS = "/api/v1/imports"
BOUNDARY = "specsync-upload-test"
MULTIPART = f"multipart/form-data; boundary={BOUNDARY}"
CONTENT = b"name\nField Jacket\n"


def _prefix(filename: str) -> bytes:
    return (
        f'--{BOUNDARY}\r\nContent-Disposition: form-data; name="file"; filename="{filename}"\r\n'
        "Content-Type: application/octet-stream\r\n\r\n"
    ).encode()


def _suffix() -> bytes:
    return f"\r\n--{BOUNDARY}--\r\n".encode()


def _upload(client, headers, key, filename="catalog.csv", content=CONTENT):
    return client.post(IMPORTS, headers={**headers, "Idempotency-Key": key}, files={"file": (filename, content)})


def _assert_no_originals(factory, storage):
    with factory() as db:
        for entity in (SourceFile, ImportJob, OutboxEvent):
            assert db.scalar(select(func.count()).select_from(entity)) == 0
    assert not list(storage.candidates())


def _async_upload(app, headers, content):
    async def send():
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://testserver") as client:
            request = client.build_request("POST", IMPORTS, headers=headers, content=content)
            assert "content-length" not in request.headers
            return await client.send(request)

    return run(send)


@pytest.mark.parametrize("announced", [True, False])
def test_body_limit_rejects_before_spooling(client, db_factory, seed, storage, monkeypatch, announced):
    monkeypatch.setattr(upload, "MAX_UPLOAD_BYTES", 32)
    monkeypatch.setattr(upload, "MAX_XLSX_UPLOAD_BYTES", 32)
    monkeypatch.setattr(upload, "MAX_DOCUMENT_UPLOAD_BYTES", 32)
    monkeypatch.setattr(upload, "MULTIPART_OVERHEAD_BYTES", 256)

    def forbidden_spool(**_kwargs):
        raise AssertionError("A body above the declared budget must never allocate a spool")

    monkeypatch.setattr(upload, "SpooledTemporaryFile", forbidden_spool)
    headers = {**seed.employee, "Idempotency-Key": "body-size-premise", "Content-Type": MULTIPART}
    if announced:
        overflow = client.post(IMPORTS, headers={**headers, "Content-Length": "289"}, content=b"")
    else:

        async def content():
            yield _prefix("catalog.csv") + b"x" * 300 + _suffix()

        overflow = _async_upload(client.app, headers, content())
    assert overflow.status_code == 413, overflow.text
    assert overflow.json()["code"] == "upload_too_large"
    _assert_no_originals(db_factory, storage)


def test_workbook_limit_accepts_larger_original_and_replays_one_job(client, db_factory, seed, storage, monkeypatch):
    stream = BytesIO()
    workbook = Workbook()
    workbook.active.append(["name", "supplier_code"])
    workbook.active.append(["Jacket", "A-032"])
    workbook.save(stream)
    workbook.close()
    data = stream.getvalue()
    monkeypatch.setattr(upload, "MAX_UPLOAD_BYTES", len(data) - 1)
    monkeypatch.setattr(upload, "MAX_XLSX_UPLOAD_BYTES", len(data))
    monkeypatch.setattr(upload, "UPLOAD_SPOOL_BYTES", 32)

    open_spool = upload.SpooledTemporaryFile
    original_publish = original_storage.LocalObjectStore.publish
    spools = []

    def track_spool(**kwargs):
        item = open_spool(**kwargs)
        spools.append(item)
        return item

    def publish_without_spool(store, staged):
        assert spools[-1].closed
        return original_publish(store, staged)

    monkeypatch.setattr(upload, "SpooledTemporaryFile", track_spool)
    monkeypatch.setattr(original_storage.LocalObjectStore, "publish", publish_without_spool)

    assert _upload(client, seed.employee, "csv-at-excel-size", "catalog.csv", data).status_code == 413
    key = "larger-workbook-replay"
    accepted = _upload(client, seed.employee, key, "catalog.xlsx", data)
    replay = _upload(client, seed.employee, key, "catalog.xlsx", data)
    assert accepted.status_code == replay.status_code == 202, accepted.text
    assert accepted.json() == replay.json()
    with db_factory() as db:
        source = db.get(SourceFile, UUID(accepted.json()["file_id"]))
        assert source.sha256 == hashlib.sha256(data).hexdigest()
        assert source.byte_size == len(data)
        assert db.scalar(select(func.count()).select_from(ImportJob)) == 1
        assert db.scalar(select(func.count()).select_from(OutboxEvent)) == 1
        assert storage.original_path(source.object_key).read_bytes() == data
    assert all(spool.closed for spool in spools)
    assert not list((storage.root / "upload-spool").iterdir())


def test_workbook_transport_accepts_one_gib_and_retains_other_media_limits(client, seed):
    assert upload.upload_limit(upload.SOURCE_MEDIA_TYPES[".xlsx"]) == 1024**3
    assert upload.upload_limit(upload.SOURCE_MEDIA_TYPES[".csv"]) == 50 * 1024**2
    for extension in (".pdf", ".png", ".jpg", ".jpeg"):
        assert upload.upload_limit(upload.SOURCE_MEDIA_TYPES[extension]) == 20 * 1024**2
    response = client.post(
        IMPORTS,
        headers={
            **seed.employee,
            "Idempotency-Key": "actual-workbook-cap",
            "Content-Type": MULTIPART,
            "Content-Length": str(1024**3 + upload.MULTIPART_OVERHEAD_BYTES + 1),
        },
        content=b"",
    )
    assert response.status_code == 413
    assert response.json()["details"] == {"max_bytes": 1024**3}


def test_disk_budget_returns_507_before_workbook_spool_rolls_over(client, db_factory, seed, storage, monkeypatch):
    monkeypatch.setattr(upload, "UPLOAD_SPOOL_BYTES", 4)
    checked = []

    def no_space(directory, size):
        checked.append((directory, size))
        raise original_storage.InsufficientStorage(errno.ENOSPC, "Synthetic full upload volume")

    monkeypatch.setattr(upload, "require_free_space", no_space)
    response = _upload(client, seed.employee, "media-spool-no-space", "catalog.xlsx")
    assert response.status_code == 507
    assert response.json()["code"] == "insufficient_storage"
    assert checked == [(storage.root / "upload-spool", len(CONTENT))]
    assert not list((storage.root / "upload-spool").iterdir())
    _assert_no_originals(db_factory, storage)


def test_partial_original_is_removed_on_disk_full_and_same_key_retries(client, db_factory, seed, storage, monkeypatch):
    def run_out_of_space(source, destination, _copy_block_size):
        destination.write(source.read(4))
        raise OSError(errno.ENOSPC, "Synthetic disk exhaustion during publish")

    key = "media-publish-no-space"
    with monkeypatch.context() as context:
        context.setattr(original_storage.shutil, "copyfileobj", run_out_of_space)
        failed = _upload(client, seed.employee, key, "catalog.xlsx")
    assert failed.status_code == 507
    assert failed.json()["code"] == "insufficient_storage"
    _assert_no_originals(db_factory, storage)
    assert _upload(client, seed.employee, key, "catalog.xlsx").status_code == 202


def test_media_limit_enforced_on_fragmented_file_and_spool_removed(client, db_factory, seed, storage, monkeypatch):
    monkeypatch.setattr(upload, "MAX_DOCUMENT_UPLOAD_BYTES", 16)
    monkeypatch.setattr(upload, "UPLOAD_SPOOL_BYTES", 4)
    open_spool = upload.SpooledTemporaryFile
    spools, writes, directories = [], [], []

    def tracked_spool(**kwargs):
        file = open_spool(**kwargs)
        original_write = file.write

        def track(data):
            writes.append(len(data))
            return original_write(data)

        file.write = track
        spools.append(file)
        directories.append(kwargs["dir"])
        return file

    monkeypatch.setattr(upload, "SpooledTemporaryFile", tracked_spool)

    async def content():
        yield _prefix("supplier.PDF") + b"a" * 12
        yield b"b" * 8 + _suffix()

    response = _async_upload(
        client.app, {**seed.employee, "Idempotency-Key": "multipart-media-limit", "Content-Type": MULTIPART}, content()
    )
    assert response.status_code == 413, response.text
    assert response.json()["details"] == {"max_bytes": 16}
    assert directories == [storage.root / "upload-spool"]
    assert 0 < sum(writes) <= 16
    assert all(file.closed for file in spools)
    assert not list(directories[0].iterdir())
    _assert_no_originals(db_factory, storage)


def test_truncated_body_and_exact_limit(client, db_factory, seed, storage, monkeypatch):
    monkeypatch.setattr(upload, "MAX_DOCUMENT_UPLOAD_BYTES", 24)
    invalid = client.post(
        IMPORTS,
        headers={**seed.employee, "Idempotency-Key": "truncated-upload", "Content-Type": MULTIPART},
        content=_prefix("catalog.pdf") + b"literal",
    )
    assert invalid.status_code == 422 and invalid.json()["code"] == "invalid_multipart"
    _assert_no_originals(db_factory, storage)

    bytes_at_limit = b"x" * 24
    response = _upload(client, seed.employee, "exact-media-size", "exact.PDF", bytes_at_limit)
    assert response.status_code == 202, response.text
    with db_factory() as db:
        row = db.get(SourceFile, UUID(response.json()["file_id"]))
        assert (row.byte_size, row.content_type) == (24, "application/pdf")
        assert storage.original_path(row.object_key).read_bytes() == bytes_at_limit


def test_upload_rechecks_membership_after_body_stream(client, db_factory, seed, storage):
    async def content():
        yield _prefix("catalog.csv")
        with db_factory.begin() as db:
            db.get(CompanyMember, (seed.company_id, seed.employee_id)).status = "suspended"
        yield CONTENT + _suffix()

    response = _async_upload(
        client.app,
        {**seed.employee, "Idempotency-Key": "revoked-while-uploading", "Content-Type": MULTIPART},
        content(),
    )
    assert response.status_code == 403, response.text
    _assert_no_originals(db_factory, storage)


def test_import_history_cursor_order_and_tenant_scope(client, db_factory, seed):
    first = _upload(client, seed.employee, "list-import-first", "first.csv")
    second = _upload(client, seed.employee, "list-import-next", "second.csv")
    foreign = _upload(client, seed.other, "list-import-other", "other.csv")
    assert (first.status_code, second.status_code, foreign.status_code) == (202, 202, 202)
    ids = [UUID(record.json()["job_id"]) for record in (first, second)]
    same_timestamp = datetime.now(UTC)
    with db_factory.begin() as db:
        for job_id in ids:
            db.get(ImportJob, job_id).created_at = same_timestamp

    first_page = client.get(IMPORTS, headers=seed.employee, params={"limit": 1, "status": "pending"}).json()
    assert len(first_page["items"]) == 1
    assert first_page["next_cursor"] == str(max(ids))
    item = first_page["items"][0]
    assert item["job_id"] == first_page["next_cursor"]
    assert item["original_filename"] in {"first.csv", "second.csv"}
    assert item["content_type"] == "text/csv" and item["can_retry"] is False
    second_page = client.get(IMPORTS, headers=seed.employee, params={"limit": 1, "cursor": first_page["next_cursor"]})
    assert second_page.status_code == 200, second_page.text
    assert [entry["job_id"] for entry in second_page.json()["items"]] == [str(min(ids))]
    assert second_page.json()["next_cursor"] is None
    failed_only = client.get(IMPORTS, headers=seed.employee, params={"status": "failed"}).json()
    assert failed_only == {"items": [], "next_cursor": None}
    unauthorized_cursor = client.get(IMPORTS, headers=seed.employee, params={"cursor": foreign.json()["job_id"]})
    assert unauthorized_cursor.status_code == 422


def test_bounded_discovery_and_concurrent_employee_retry_reuse_original(client, db_factory, seed, storage, monkeypatch):
    accepted = _upload(client, seed.employee, "recovery-initial-original").json()
    job = UUID(accepted["job_id"])
    original = UUID(accepted["file_id"])
    url = f"{IMPORTS}/{job}"

    def storage_gap(*_args):
        raise OSError("temporary synthetic original-store fault")

    with monkeypatch.context() as patch:
        patch.setattr(worker, "DISCOVERY_ATTEMPTS", 2)
        patch.setattr(worker, "_verify_original", storage_gap)
        assert worker.run_once(db_factory, storage)
        assert client.get(url, headers=seed.employee).json()["can_retry"] is False
        event_id = None
        with db_factory.begin() as db:
            event = db.scalar(select(OutboxEvent).where(OutboxEvent.aggregate_id == job))
            assert event.delivery_attempts == 1 and event.published_at is None
            event.available_at = datetime.now(UTC) - timedelta(seconds=1)
            event_id = event.event_id
        assert worker.run_once(db_factory, storage)
        assert not worker.run_once(db_factory, storage)

    failed = client.get(url, headers=seed.employee).json()
    assert failed["status"] == "failed" and failed["can_retry"] is True
    assert failed["error_code"] == "source_unavailable"
    cross_tenant = client.post(url + "/retry", headers={**seed.other, "Idempotency-Key": "unauthorized-recovery"})
    assert cross_tenant.status_code == 404

    barrier = Barrier(2)

    def attempt(key):
        barrier.wait(timeout=10)
        response = client.post(url + "/retry", headers={**seed.employee, "Idempotency-Key": key})
        return key, response

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(attempt, ["employee-recovery-one", "employee-recovery-two"]))
    assert sorted(response.status_code for _, response in results) == [202, 409]
    accepted_key, success = next((key, response) for key, response in results if response.status_code == 202)
    assert success.json() == {"job_id": str(job), "file_id": str(original), "status": "pending"}
    replay = client.post(url + "/retry", headers={**seed.employee, "Idempotency-Key": accepted_key})
    assert replay.status_code == 202 and replay.json() == success.json()
    with db_factory() as db:
        event = db.get(OutboxEvent, event_id)
        source = db.get(SourceFile, original)
        audits = db.scalars(select(AuditLog).where(AuditLog.action == "import.discovery_requeued")).all()
        assert len(audits) == 1 and audits[0].actor_user_id == seed.employee_id
        assert event.published_at is None and event.delivery_attempts == 0
        assert db.scalar(select(func.count()).select_from(OutboxEvent)) == 1
        assert storage.original_path(source.object_key).read_bytes() == CONTENT

    assert worker.run_once(db_factory, storage)
    assert worker.run_once(db_factory, storage)
    assert not worker.run_once(db_factory, storage)
    ready = client.get(url, headers=seed.employee).json()
    assert ready["status"] == "ready_for_review" and ready["can_retry"] is False
    with db_factory() as db:
        assert db.scalar(select(func.count()).select_from(ProductDraft)) == 1
