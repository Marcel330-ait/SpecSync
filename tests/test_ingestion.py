"""Import reliability and tenant authorization against the migrated database."""

from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from hashlib import sha256
from io import BytesIO
from threading import Barrier
from time import time
from uuid import UUID

import pytest
import sqlalchemy as sa
from openpyxl import Workbook
from specsync import worker
from specsync.models import (
    ExtractedClaim,
    IdempotencyRecord,
    ImportChunk,
    ImportJob,
    OutboxEvent,
    Product,
    ProductDraft,
    SourceEvidence,
    SourceFile,
)
from specsync.storage import collect_orphans
from sqlalchemy.exc import SQLAlchemyError

API = "/api/v1"
CSV = b"name,supplier_code\nJacket,S-100\n"
CHANGED_CSV = b"name,supplier_code\nCoat,S-100\n"


def upload(client, headers, *, key="import-upload-001", content=CSV, filename="catalog.csv", supplier_id=None):
    media_type = (
        "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
        if filename.endswith(".xlsx")
        else "text/csv"
    )
    data = {"supplier_id": str(supplier_id)} if supplier_id is not None else None
    return client.post(
        f"{API}/imports",
        headers={**headers, "Idempotency-Key": key},
        data=data,
        files={"file": (filename, content, media_type)},
    )


def table_counts(db_factory, *models):
    with db_factory() as db:
        return tuple(db.scalar(sa.select(sa.func.count()).select_from(model)) for model in models)


def test_upload_hash_and_idempotency_across_retries(client, db_factory, seed, storage):
    initial = upload(client, seed.employee)
    assert initial.status_code == 202, initial.text
    accepted = initial.json()
    assert accepted["status"] == "pending"
    same = upload(client, seed.employee)
    assert same.status_code == 202
    assert same.json() == accepted
    changed = upload(client, seed.employee, content=CHANGED_CSV)
    assert changed.status_code == 409
    assert changed.json()["code"] == "idempotency_conflict"

    assert table_counts(db_factory, SourceFile, ImportJob, OutboxEvent, IdempotencyRecord) == (1, 1, 1, 1)
    with db_factory() as db:
        source = db.get(SourceFile, UUID(accepted["file_id"]))
        assert source.company_id == seed.company_id
        assert source.byte_size == len(CSV)
        assert source.sha256 == sha256(CSV).hexdigest()
        assert source.state == "available"
        source_key = source.object_key
    assert storage.original_path(source_key).read_bytes() == CSV
    assert {key for key, _ in storage.candidates()} == {source_key}


def test_failed_commit_does_not_acknowledge_upload_and_garbage_collection_preserves_live_original(
    client, db_factory, monkeypatch, seed, storage
):
    def fail_commit(_session):
        raise SQLAlchemyError("synthetic pre-commit failure")

    with monkeypatch.context() as patch:
        patch.setattr(db_factory.class_, "commit", fail_commit)
        failed = upload(client, seed.employee)
    assert failed.status_code == 503, failed.text
    assert failed.json()["code"] == "import_persistence_unavailable"
    assert table_counts(db_factory, SourceFile, ImportJob, OutboxEvent, IdempotencyRecord) == (0, 0, 0, 0)

    candidates = list(storage.candidates())
    assert len(candidates) == 1
    failed_key, failed_path = candidates[0]
    assert failed_path.read_bytes() == CSV
    assert collect_orphans(db_factory, storage, cutoff_timestamp=time() + 1) == [
        {"object_key": failed_key, "bucket": "originals"}
    ]
    assert failed_path.is_file()

    retry = upload(client, seed.employee)
    assert retry.status_code == 202, retry.text
    assert table_counts(db_factory, SourceFile, ImportJob, OutboxEvent, IdempotencyRecord) == (1, 1, 1, 1)
    with db_factory() as db:
        live_key = db.get(SourceFile, UUID(retry.json()["file_id"])).object_key
    assert live_key != failed_key

    assert collect_orphans(db_factory, storage, cutoff_timestamp=time() + 1, prune=True) == [
        {"object_key": failed_key, "bucket": "originals"}
    ]
    assert not failed_path.exists()
    assert storage.original_path(live_key).read_bytes() == CSV


def test_unsupported_original_is_rejected_before_job_creation(client, db_factory, seed, storage):
    rejected = upload(client, seed.employee, content=b"unsupported", filename="specification.docx")
    assert rejected.status_code == 422, rejected.text
    assert rejected.json()["code"] == "unsupported_file_type"
    assert table_counts(db_factory, SourceFile, ImportJob, OutboxEvent) == (0, 0, 0)
    assert list(storage.candidates()) == []


def test_job_review_and_original_are_scoped_to_own_company(client, seed):
    accepted = upload(client, seed.employee)
    assert accepted.status_code == 202, accepted.text
    job_id, file_id = accepted.json()["job_id"], accepted.json()["file_id"]
    for path in (
        f"{API}/imports/{job_id}",
        f"{API}/imports/{job_id}/review",
        f"{API}/source-files/{file_id}/download",
    ):
        assert client.get(path, headers=seed.other).status_code == 404
    assert client.get(f"{API}/imports/{job_id}", headers=seed.employee).status_code == 200
    assert client.get(f"{API}/imports/{job_id}/review", headers=seed.employee).status_code == 409

    download = client.get(f"{API}/source-files/{file_id}/download", headers=seed.employee)
    assert download.status_code == 200, download.text
    url = download.json()["url"]
    same_user = client.get(url, headers=seed.employee)
    assert same_user.status_code == 200
    assert same_user.content == CSV
    assert same_user.headers["etag"] == f'"{sha256(CSV).hexdigest()}"'
    assert client.get(url, headers=seed.other).status_code == 403
    assert client.get(url).status_code == 401


def import_status(client, headers, job_id):
    response = client.get(f"{API}/imports/{job_id}", headers=headers)
    assert response.status_code == 200, response.text
    return response.json()


def test_batch_review_waits_for_all_rows_and_preserves_unknown_material(client, db_factory, seed, storage):
    content = (
        b"name,description,material\n"
        b"Jacket,No composition was supplied,\n"
        b",Missing name,\n"
        b"Coat,Composition supplied,70% cotton / 30% nylon\n"
    )
    accepted = upload(client, seed.employee, content=content)
    assert accepted.status_code == 202, accepted.text
    job_id = accepted.json()["job_id"]
    review_path = f"{API}/imports/{job_id}/review"
    assert client.get(review_path, headers=seed.employee).status_code == 409

    assert worker.run_once(db_factory, storage)
    discovered = import_status(client, seed.employee, job_id)
    assert discovered["status"] == "running"
    assert discovered["discovery_complete"] is True
    assert discovered["expected_items"] == discovered["registered_items"] == discovered["active_items"] == 3
    assert client.get(review_path, headers=seed.employee).status_code == 409

    assert worker.run_once(db_factory, storage)
    finished = import_status(client, seed.employee, job_id)
    assert finished["status"] == "ready_for_review"
    assert (finished["succeeded_items"], finished["failed_final_items"], finished["active_items"]) == (2, 1, 0)
    reviewed = client.get(review_path, headers=seed.employee)
    assert reviewed.status_code == 200
    assert client.get(review_path, headers=seed.other).status_code == 404
    batch = reviewed.json()
    assert len(batch["exceptions"]) == 1
    assert batch["exceptions"][0]["error_code"] == "invalid_row"
    assert batch["exceptions"][0]["item_locator"] == "row=3"
    jacket, coat = batch["drafts"]
    assert jacket["draft_payload"]["name"] == "Jacket"
    assert "material_details" not in jacket["draft_payload"]
    assert not any(claim["attribute_path"] == "material_details" for claim in jacket["claims"])
    assert coat["draft_payload"]["material_details"] == [{"composition_text": "70% cotton / 30% nylon"}]
    material = next(claim for claim in coat["claims"] if claim["attribute_path"] == "material_details")
    assert material["evidence_id"] in coat["source_evidence_ids"]
    assert material["raw_text"] == "70% cotton / 30% nylon"
    assert material["locator"] == {"format": "csv", "row": 4, "column": 3, "column_name": "material"}
    assert table_counts(db_factory, Product) == (0,)


def expire_lease(db_factory, job_id):
    with db_factory.begin() as db:
        chunk = db.scalar(sa.select(ImportChunk).where(ImportChunk.job_id == job_id))
        assert chunk.state == "leased"
        chunk.lease_expires_at = datetime.now(UTC) - timedelta(seconds=5)


def test_worker_crash_preserves_committed_checkpoint_and_retry_does_not_duplicate(
    client, db_factory, monkeypatch, seed, storage
):
    monkeypatch.setattr(worker, "CHECKPOINT_SIZE", 2)
    content = b"name\nJacket\nCoat\nParka\nPants\nVest\n"
    accepted = upload(client, seed.employee, content=content)
    assert accepted.status_code == 202, accepted.text
    job_id = UUID(accepted.json()["job_id"])
    assert worker.run_once(db_factory, storage)

    persist_checkpoint = worker._persist_checkpoint

    def crash_after_writing_uncommitted_checkpoint(db, lease, file_id, items, now):
        results = persist_checkpoint(db, lease, file_id, items, now)
        if items[0][1]["sequence"] == 3:
            raise SystemExit("synthetic worker shutdown before commit")
        return results

    with monkeypatch.context() as patch:
        patch.setattr(worker, "_persist_checkpoint", crash_after_writing_uncommitted_checkpoint)
        with pytest.raises(SystemExit, match="before commit"):
            worker.run_once(db_factory, storage)

    assert table_counts(db_factory, ProductDraft, SourceEvidence, ExtractedClaim) == (2, 2, 2)
    with db_factory() as db:
        first_checkpoint = {row.draft_id: row.draft_payload for row in db.scalars(sa.select(ProductDraft))}
        assert {payload["name"] for payload in first_checkpoint.values()} == {"Jacket", "Coat"}
        source = db.get(SourceFile, UUID(accepted.json()["file_id"]))
        source_key = source.object_key
    pending = import_status(client, seed.employee, job_id)
    assert (pending["status"], pending["succeeded_items"], pending["active_items"]) == ("running", 2, 3)

    expire_lease(db_factory, job_id)
    assert worker.run_once(db_factory, storage)
    assert not worker.run_once(db_factory, storage)
    completed = import_status(client, seed.employee, job_id)
    assert (completed["status"], completed["succeeded_items"], completed["active_items"]) == ("ready_for_review", 5, 0)
    assert table_counts(db_factory, ProductDraft, SourceEvidence, ExtractedClaim) == (5, 5, 5)
    with db_factory() as db:
        for draft_id, payload in first_checkpoint.items():
            assert db.get(ProductDraft, draft_id).draft_payload == payload
        chunk = db.scalar(sa.select(ImportChunk).where(ImportChunk.job_id == job_id))
        assert chunk.lease_generation == chunk.attempts == 2
    assert storage.original_path(source_key).read_bytes() == content


def test_two_workers_race_for_one_chunk_and_expired_fence_cannot_write(client, db_factory, seed, storage):
    accepted = upload(client, seed.employee, content=b"name\nJacket\n")
    assert accepted.status_code == 202, accepted.text
    job_id = UUID(accepted.json()["job_id"])
    assert worker.run_once(db_factory, storage)
    start = Barrier(2)

    def claim():
        start.wait(timeout=10)
        return worker._claim_chunk(db_factory)

    with ThreadPoolExecutor(max_workers=2) as pool:
        claim_results = list(pool.map(lambda _: claim(), range(2)))
    assert sum(worked for worked, _ in claim_results) == 1
    stale = next(lease for _, lease in claim_results if lease is not None)

    expire_lease(db_factory, job_id)
    worked, current = worker._claim_chunk(db_factory)
    assert worked and current is not None
    assert current.chunk_id == stale.chunk_id
    assert current.generation > stale.generation
    assert not worker._process_checkpoint(db_factory, stale, limit=1)
    assert table_counts(db_factory, ProductDraft) == (0,)
    assert not worker._process_checkpoint(db_factory, current, limit=1)
    assert not worker._process_checkpoint(db_factory, current, limit=1)
    assert not worker._process_checkpoint(db_factory, stale, limit=1)
    assert table_counts(db_factory, ProductDraft) == (1,)
    assert import_status(client, seed.employee, job_id)["status"] == "ready_for_review"


def test_parallel_chunk_finishes_make_batch_reviewable(client, db_factory, monkeypatch, seed, storage):
    monkeypatch.setattr(worker, "CHUNK_SIZE", 2)
    accepted = upload(client, seed.employee, content=b"name\nJacket\nCoat\nParka\nVest\n")
    assert accepted.status_code == 202, accepted.text
    job_id = accepted.json()["job_id"]
    assert worker.run_once(db_factory, storage)
    leases = [worker._claim_chunk(db_factory)[1] for _ in range(2)]
    assert all(leases)
    assert worker._process_checkpoint(db_factory, leases[0], limit=1)
    assert worker._process_checkpoint(db_factory, leases[1], limit=1)
    assert import_status(client, seed.employee, job_id)["status"] == "running"

    start = Barrier(2)

    def finish(lease):
        start.wait(timeout=10)
        return worker._process_checkpoint(db_factory, lease, limit=1)

    with ThreadPoolExecutor(max_workers=2) as pool:
        assert list(pool.map(finish, leases)) == [False, False]
    finished = import_status(client, seed.employee, job_id)
    assert (finished["status"], finished["succeeded_items"], finished["active_items"]) == ("ready_for_review", 4, 0)


def test_discovery_retries_a_temporary_fault_using_already_saved_original(
    client, db_factory, monkeypatch, seed, storage
):
    accepted = upload(client, seed.employee)
    assert accepted.status_code == 202, accepted.text
    job_id = UUID(accepted.json()["job_id"])

    def temporarily_unavailable(_source, _path):
        raise OSError("synthetic temporary filesystem failure")

    with monkeypatch.context() as patch:
        patch.setattr(worker, "_verify_original", temporarily_unavailable)
        assert worker.run_once(db_factory, storage)

    waiting = import_status(client, seed.employee, job_id)
    assert waiting["status"] == "pending"
    assert waiting["error_code"] == "source_unavailable"
    assert waiting["registered_items"] == 0
    with db_factory.begin() as db:
        event = db.scalar(sa.select(OutboxEvent).where(OutboxEvent.aggregate_id == job_id))
        assert event.delivery_attempts == 1
        assert event.published_at is None
        assert event.available_at > event.created_at
        event.available_at = datetime.now(UTC) - timedelta(seconds=1)

    assert worker.run_once(db_factory, storage)
    assert worker.run_once(db_factory, storage)
    assert import_status(client, seed.employee, job_id)["status"] == "ready_for_review"
    assert table_counts(db_factory, SourceFile, ImportJob, ProductDraft) == (1, 1, 1)
    assert next(storage.candidates())[1].read_bytes() == CSV


def test_xlsx_literal_source_locations_are_preserved_and_formulas_are_flagged(client, db_factory, seed, storage):
    workbook = Workbook()
    sheet = workbook.active
    sheet.title = "Outerwear"
    sheet.append(["name", "supplier_code", "material"])
    sheet.append(["Jacket", "001", "100% cotton"])
    sheet.append(["=1+1", "002", None])
    data = BytesIO()
    workbook.save(data)
    workbook.close()

    accepted = upload(client, seed.employee, content=data.getvalue(), filename="catalog.xlsx")
    assert accepted.status_code == 202, accepted.text
    job_id = accepted.json()["job_id"]
    assert worker.run_once(db_factory, storage)
    assert worker.run_once(db_factory, storage)

    reviewed = client.get(f"{API}/imports/{job_id}/review", headers=seed.employee)
    assert reviewed.status_code == 200, reviewed.text
    batch = reviewed.json()
    assert not batch["exceptions"]
    draft, flagged = batch["drafts"]
    assert draft["draft_payload"]["name"] == "Jacket"
    assert draft["draft_payload"]["supplier_code"] == "001"
    code = next(claim for claim in draft["claims"] if claim["attribute_path"] == "supplier_code")
    assert code["raw_text"] == "001"
    assert (
        code["locator"]
        | {
            "format": "xlsx",
            "sheet": "Outerwear",
            "row": 2,
            "column": 2,
            "column_name": "supplier_code",
        }
        == code["locator"]
    )
    assert code["locator"]["cell"] == "B2"
    assert flagged["draft_payload"] == {"supplier_code": "002"}
    formula_issue = next(issue for issue in flagged["review_issues"] if issue["field_path"] == "name")
    assert any(
        observation["raw_text"] == "=1+1" and observation["locator"].get("cell") == "A3"
        for observation in formula_issue["observations"]
    )
