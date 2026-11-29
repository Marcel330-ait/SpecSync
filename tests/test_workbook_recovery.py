"""Exercise the operator-only reopening of one failed saved workbook."""

import sys
from concurrent.futures import ThreadPoolExecutor
from io import BytesIO
from json import loads
from threading import Barrier
from uuid import UUID

import pytest
from openpyxl import Workbook
from specsync import worker
from specsync.ingestion import (
    IMPORT_EVENT,
    UNSUPPORTED_XLSX_HEADER_ERROR,
    UNSUPPORTED_XLSX_REPLAY_ACTION,
    WORKBOOK_LIMIT_RECOVERY_KEY,
    replay_unsupported_xlsx,
)
from specsync.models import AuditLog, ImportChunk, ImportItem, ImportJob, OutboxEvent, ProductDraft, SourceFile
from specsync.supplier_excel import LIMIT_CODE, InvalidSupplierWorkbook
from sqlalchemy import func, select

IMPORTS = "/api/v1/imports"
XLSX_MIME = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"


def _limit_failure(*_args):
    raise InvalidSupplierWorkbook(LIMIT_CODE, "Simulated saved-workbook parser limit")


def _failed_workbook(client, seed, db_factory, storage, monkeypatch, *, number_rows=2):
    workbook = Workbook()
    sheet = workbook.active
    sheet.append(["name", "supplier_code"])
    for row in range(number_rows):
        sheet.append([f"Jacket {row}", f"J-{row:04}"])
    original = BytesIO()
    workbook.save(original)
    workbook.close()
    payload = original.getvalue()
    submitted = client.post(
        IMPORTS,
        headers={**seed.employee, "Idempotency-Key": "upload-workbook"},
        files={"file": ("supplier.xlsx", payload, XLSX_MIME)},
    )
    assert submitted.status_code == 202, submitted.text
    imported = submitted.json()

    def exhausted_after_partial_discovery(*args):
        yield from original_rows(*args)
        _limit_failure()

    original_rows = worker._rows
    with monkeypatch.context() as patch:
        patch.setattr(worker, "_rows", exhausted_after_partial_discovery)
        assert worker.run_once(db_factory, storage)

    path = f"{IMPORTS}/{imported['job_id']}"
    failed = client.get(path, headers=seed.employee).json()
    assert failed["status"] == "failed" and failed["error_code"] == LIMIT_CODE
    assert not failed["can_retry"]
    with db_factory() as db:
        assert db.scalar(select(func.count()).select_from(ImportChunk)) == 0
        assert db.scalar(select(func.count()).select_from(ImportItem)) == 0
    return UUID(imported["job_id"]), UUID(imported["file_id"]), path, payload


def _outbox(db, job_id):
    return db.scalars(
        select(OutboxEvent).where(OutboxEvent.aggregate_id == job_id, OutboxEvent.event_type == IMPORT_EVENT)
    ).one()


def test_operator_requeues_same_original_without_public_retry_or_duplicate_work(
    client, seed, db_factory, storage, monkeypatch, test_engine
):
    rows = worker.CHUNK_SIZE + 1
    job_id, file_id, path, original = _failed_workbook(client, seed, db_factory, storage, monkeypatch, number_rows=rows)
    rejected = client.post(
        path + "/retry",
        headers={**seed.owner, "Idempotency-Key": "regular-retry"},
        json={"workbook_limit_recovery": True},
    )
    assert rejected.status_code == 409
    assert not worker.requeue_discovery(db_factory, seed.company_id, job_id)
    assert not worker.requeue_discovery(db_factory, seed.other_company_id, job_id, workbook_limit_recovery=True)
    with db_factory() as db:
        event_id = _outbox(db, job_id).event_id

    start = Barrier(2, timeout=10)

    def attempt():
        start.wait()
        return worker.requeue_discovery(db_factory, seed.company_id, job_id, workbook_limit_recovery=True)

    with ThreadPoolExecutor(max_workers=2) as executor:
        assert sorted(executor.map(lambda _: attempt(), range(2))) == [False, True]

    for _ in range(5):
        if not worker.run_once(db_factory, storage):
            break
    done = client.get(path, headers=seed.employee).json()
    assert done["status"] == "ready_for_review"
    assert done["file_id"] == str(file_id) and done["expected_items"] == rows

    with db_factory() as db:
        source = db.get(SourceFile, file_id)
        assert storage.original_path(source.object_key).read_bytes() == original
        assert db.scalar(select(func.count()).select_from(SourceFile)) == 1
        event = _outbox(db, job_id)
        assert event.event_id == event_id and event.delivery_attempts == 1 and event.published_at is not None
        assert event.payload[WORKBOOK_LIMIT_RECOVERY_KEY] == "consumed"
        audit = db.scalars(select(AuditLog).where(AuditLog.action == "import.discovery_requeued")).one()
        assert audit.company_id == seed.company_id and audit.entity_id == job_id
        assert audit.before_data == {"status": "failed", "error_code": LIMIT_CODE}
        assert audit.after_data == {"status": "pending", "recovery": "supplier_workbook_limit"}

    monkeypatch.setattr(worker, "create_db_engine", lambda: test_engine)
    monkeypatch.setattr(
        sys,
        "argv",
        ["worker", "--retry-job", str(job_id), "--company-id", str(seed.company_id), "--retry-supplier-workbook-limit"],
    )
    assert worker.main() == 1


@pytest.mark.parametrize("transient", [False, True])
def test_operator_replay_failure_is_terminal_without_automatic_or_repeated_attempts(
    client, seed, db_factory, storage, monkeypatch, transient
):
    job_id, _, path, _ = _failed_workbook(client, seed, db_factory, storage, monkeypatch)
    assert worker.requeue_discovery(db_factory, seed.company_id, job_id, workbook_limit_recovery=True)

    def unavailable(*_args):
        raise OSError("Simulated transient disk read failure")

    monkeypatch.setattr(worker, "_rows", unavailable if transient else _limit_failure)
    assert worker.run_once(db_factory, storage)
    assert not worker.run_once(db_factory, storage)
    result = client.get(path, headers=seed.employee).json()
    assert result["status"] == "failed" and result["error_code"] == ("source_unavailable" if transient else LIMIT_CODE)
    assert not worker.requeue_discovery(db_factory, seed.company_id, job_id, workbook_limit_recovery=True)
    with db_factory() as db:
        event = _outbox(db, job_id)
        assert event.delivery_attempts == 1 and event.published_at is not None
        assert event.payload[WORKBOOK_LIMIT_RECOVERY_KEY] == "consumed"


@pytest.mark.parametrize("initial_status", ["ready_for_review", "completed"])
def test_operator_replays_one_unsupported_workbook_without_changing_original(
    client, seed, db_factory, storage, monkeypatch, test_engine, capsys, initial_status
):
    workbook = Workbook()
    workbook.active.append(["name", "supplier_code"])
    workbook.active.append(["Synthetic Coat", "REPLAY-001"])
    with BytesIO() as original:
        workbook.save(original)
        payload = original.getvalue()
    workbook.close()
    uploaded = client.post(
        IMPORTS,
        headers={**seed.employee, "Idempotency-Key": "old-workbook"},
        files={"file": ("synthetic-supplier.xlsx", payload, XLSX_MIME)},
    )
    assert uploaded.status_code == 202, uploaded.text
    previous_id, file_id = (UUID(uploaded.json()[field]) for field in ("job_id", "file_id"))
    original_path = f"{IMPORTS}/{previous_id}"

    def old_parser(*_args):
        yield {
            "item_locator": "sheet:1:error",
            "unit_payload": {
                "sequence": 1,
                "error": "No supported table header was found",
                "error_code": UNSUPPORTED_XLSX_HEADER_ERROR,
            },
        }

    with monkeypatch.context() as patch:
        patch.setattr(worker, "_rows", old_parser)
        assert worker.run_once(db_factory, storage)
        assert worker.run_once(db_factory, storage)

    def replay(company_id):
        with db_factory.begin() as db:
            return replay_unsupported_xlsx(db, company_id, previous_id)

    if initial_status == "completed":
        closed = client.post(original_path + "/complete", headers={**seed.owner, "Idempotency-Key": "old-batch-closed"})
        assert closed.status_code == 200 and closed.json()["failed_final_items"] == 1
    else:
        with db_factory.begin() as db:
            item = db.scalars(select(ImportItem).where(ImportItem.job_id == previous_id)).one()
            db.add(ProductDraft(company_id=seed.company_id, import_item_id=item.item_id, draft_payload={}))
        assert replay(seed.company_id) is None
        with db_factory.begin() as db:
            db.delete(db.scalars(select(ProductDraft)).one())
    assert replay(seed.other_company_id) is None

    with db_factory.begin() as db:
        item = db.scalars(select(ImportItem).where(ImportItem.job_id == previous_id)).one()
        previous_item = (item.item_id, item.unit_payload, item.updated_at)
        db.add(ImportJob(company_id=seed.company_id, file_id=file_id, created_by=seed.employee_id, status="running"))
    assert replay(seed.company_id) is None
    assert client.get(original_path, headers=seed.employee).json()["status"] == initial_status
    with db_factory.begin() as db:
        other = db.scalars(select(ImportJob).where(ImportJob.file_id == file_id, ImportJob.job_id != previous_id)).one()
        other.status = "cancelled"

    start = Barrier(2, timeout=10)

    def attempt(_index):
        start.wait()
        return replay(seed.company_id)

    with ThreadPoolExecutor(max_workers=2) as executor:
        results = sorted(executor.map(attempt, range(2)), key=lambda result: result["created"])
    assert [result["created"] for result in results] == [False, True]
    assert results[0]["job_id"] == results[1]["job_id"]
    job_id = UUID(results[0]["job_id"])

    monkeypatch.setattr(worker, "create_db_engine", lambda: test_engine)
    monkeypatch.setattr(
        sys,
        "argv",
        ["worker", "--replay-unsupported-xlsx", str(previous_id), "--company-id", str(seed.company_id)],
    )
    assert worker.main() == 0
    assert loads(capsys.readouterr().out) == results[0]

    assert worker.run_once(db_factory, storage)
    assert worker.run_once(db_factory, storage)
    assert not worker.run_once(db_factory, storage)
    assert client.get(original_path, headers=seed.employee).json()["status"] == "completed"
    recovered = client.get(f"{IMPORTS}/{job_id}", headers=seed.employee).json()
    assert recovered["status"] == "ready_for_review" and recovered["succeeded_items"] == 1

    with db_factory() as db:
        assert db.scalar(select(func.count()).select_from(SourceFile)) == 1
        assert storage.original_path(db.get(SourceFile, file_id).object_key).read_bytes() == payload
        assert db.get(ImportJob, job_id).file_id == db.get(ImportJob, previous_id).file_id == file_id
        assert _outbox(db, job_id).payload == {"replayed_from_job_id": str(previous_id)}
        assert _outbox(db, previous_id).published_at is not None
        old_item = db.scalars(select(ImportItem).where(ImportItem.job_id == previous_id)).one()
        assert old_item.status == "failed_final" and old_item.error_code == UNSUPPORTED_XLSX_HEADER_ERROR
        assert (old_item.item_id, old_item.unit_payload, old_item.updated_at) == previous_item
        new_draft = db.scalars(select(ProductDraft)).one()
        assert new_draft.status == "pending_review"
        assert new_draft.draft_payload["name"] == "Synthetic Coat"
        audit = db.scalars(select(AuditLog).where(AuditLog.action == UNSUPPORTED_XLSX_REPLAY_ACTION)).one()
        assert audit.before_data == {"status": initial_status, "error_code": UNSUPPORTED_XLSX_HEADER_ERROR}
        assert audit.entity_id == previous_id and audit.after_data == {
            "previous_job_id": str(previous_id),
            "job_id": str(job_id),
            "file_id": str(file_id),
            "previous_job_status": "completed",
        }
