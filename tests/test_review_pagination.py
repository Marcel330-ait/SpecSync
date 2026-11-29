"""Review keysets over a real PostgreSQL catalog, including a 100,000-item batch."""

from datetime import UTC, datetime
from hashlib import sha256
from uuid import uuid4

import sqlalchemy as sa
from specsync.models import ExtractedClaim, ImportItem, ImportJob, ProductDraft, SourceEvidence, SourceFile
from specsync.pagination import encode_cursor

API = "/api/v1"


def create_job(db, company_id, user_id, count, *, status="ready_for_review"):
    file_id = uuid4()
    source = SourceFile(
        file_id=file_id,
        company_id=company_id,
        original_filename="synthetic.csv",
        content_type="text/csv",
        byte_size=0,
        sha256=sha256(b"").hexdigest(),
        object_key=f"{company_id}/{file_id}",
        state="available",
        uploaded_by=user_id,
        available_at=datetime.now(UTC),
    )
    db.add(source)
    db.flush()
    job = ImportJob(
        company_id=company_id,
        file_id=file_id,
        created_by=user_id,
        status=status,
        discovery_complete=True,
        expected_items=count,
    )
    db.add(job)
    db.flush()
    return job


def small_batch(db_factory, seed, records, *, status="ready_for_review", other=False):
    company_id = seed.other_company_id if other else seed.company_id
    user_id = seed.other_owner_id if other else seed.owner_id
    with db_factory.begin() as db:
        job = create_job(db, company_id, user_id, len(records), status=status)
        for number, (draft_status, error_code) in enumerate(records, start=1):
            item = ImportItem(
                company_id=company_id,
                job_id=job.job_id,
                item_locator=f"row={number + 1}",
                unit_payload={"sequence": number},
                status="failed_final" if draft_status is None else "succeeded",
                error_code=error_code,
                error_detail="Source row needs attention" if draft_status is None else None,
            )
            db.add(item)
            db.flush()
            if draft_status is not None:
                db.add(
                    ProductDraft(
                        company_id=company_id,
                        import_item_id=item.item_id,
                        status=draft_status,
                        draft_payload={"name": f"Synthetic row {number}"},
                    )
                )
            db.flush()
        return job.job_id


def get(client, identity, path, expected_status=200, **query):
    response = client.get(API + path, headers=identity, params=query or None)
    assert response.status_code == expected_status, response.text
    return response.json()


def positions(page):
    return sorted(
        [item["sequence"] for item in page["drafts"] + page["exceptions"]],
        key=lambda sequence: (sequence is None, sequence),
    )


def test_review_cursor_combines_streams_without_gaps_and_binds_every_filter(client, db_factory, seed):
    job_id = small_batch(
        db_factory,
        seed,
        [
            ("pending_review", None),
            (None, "invalid_row"),
            ("approved", None),
            (None, "unsupported_field"),
            ("rejected", None),
            ("superseded", None),
            (None, "invalid_row"),
        ],
    )
    url = f"/imports/{job_id}/review"
    first = get(client, seed.employee, url, limit=2, include_evidence=False)
    assert positions(first) == [1, 2]
    assert first["drafts"][0]["evidence_included"] is False
    assert first["drafts"][0]["source_claim_ids"] == []
    assert first["next_cursor"]
    second = get(client, seed.employee, url, limit=2, cursor=first["next_cursor"])
    third = get(client, seed.employee, url, limit=2, cursor=second["next_cursor"])
    last = get(client, seed.employee, url, limit=2, cursor=third["next_cursor"])
    assert [positions(page) for page in (second, third, last)] == [[3, 4], [5, 6], [7]]
    assert last["next_cursor"] is None

    filtered = get(client, seed.employee, url, status="approved")
    assert positions(filtered) == [3]
    assert filtered["exceptions"] == []
    errors = get(client, seed.employee, url, error_code="invalid_row", status="failed_final")
    assert positions(errors) == [2, 7]
    assert errors["drafts"] == []
    assert get(client, seed.employee, url, 422, status="approved", error_code="invalid_row")["code"] == (
        "invalid_review_filter"
    )
    assert get(client, seed.employee, url, 422, cursor=first["next_cursor"], kind="drafts")["code"] == "invalid_cursor"
    corrupted = ("B" if first["next_cursor"][0] == "A" else "A") + first["next_cursor"][1:]
    assert get(client, seed.employee, url, 422, cursor=corrupted)["code"] == "invalid_cursor"
    assert get(client, seed.employee, url, 422, limit=101)["code"] == "invalid_request"

    summary = get(client, seed.employee, url + "/summary")
    assert summary["draft_count"] == 4
    assert summary["exception_count"] == 3
    assert summary["draft_status_counts"] == {"pending_review": 1, "approved": 1, "rejected": 1, "superseded": 1}
    assert summary["exception_code_counts"] == [
        {"error_code": "invalid_row", "count": 2},
        {"error_code": "unsupported_field", "count": 1},
    ]
    assert summary["exception_code_counts_truncated"] is False


def test_review_keyset_preserves_equal_sequence_and_legacy_rows(client, db_factory, seed):
    job_id = small_batch(db_factory, seed, [("pending_review", None)] * 5)
    with db_factory.begin() as db:
        items = db.scalars(sa.select(ImportItem).where(ImportItem.job_id == job_id).order_by(ImportItem.item_locator))
        items = list(items)
        items[1].unit_payload = {"sequence": 1}
        items[3].unit_payload = {}
        items[4].unit_payload = {"sequence": "unknown legacy sequence"}
        expected = [str(item.item_id) for item in sorted(items[:2], key=lambda item: item.item_id)]
        expected.append(str(items[2].item_id))
        expected.extend(str(item.item_id) for item in sorted(items[3:], key=lambda item: item.item_id))

    actual = []
    sequence = []
    cursor = None
    for _ in range(5):
        query = {"cursor": cursor} if cursor else {}
        page = get(client, seed.employee, f"/imports/{job_id}/review", limit=1, **query)
        actual.append(page["drafts"][0]["item_id"])
        sequence.append(page["drafts"][0]["sequence"])
        cursor = page["next_cursor"]
    assert actual == expected
    assert sequence == [1, 1, 3, None, None]
    assert cursor is None


def test_single_draft_claims_are_bounded_scoped_and_retrievable(client, db_factory, seed):
    job_id = small_batch(db_factory, seed, [("pending_review", None), ("pending_review", None)])
    wrong_job = small_batch(db_factory, seed, [("pending_review", None)])
    other_job = small_batch(db_factory, seed, [("pending_review", None)], other=True)
    running_job = small_batch(db_factory, seed, [("pending_review", None)], status="running")
    with db_factory.begin() as db:
        draft_id = db.scalar(
            sa.select(ProductDraft.draft_id)
            .join(ImportItem, ImportItem.item_id == ProductDraft.import_item_id)
            .where(ImportItem.job_id == job_id, ImportItem.review_position == 1)
        )
        file_id = db.get(ImportJob, job_id).file_id
        evidence = SourceEvidence(
            company_id=seed.company_id,
            file_id=file_id,
            locator={"format": "csv", "row": 2},
            raw_text="Synthetic row",
            extraction_method="deterministic",
        )
        db.add(evidence)
        db.flush()
        for number in range(36):
            db.add(
                ExtractedClaim(
                    company_id=seed.company_id,
                    draft_id=draft_id,
                    evidence_id=evidence.evidence_id,
                    attribute_path=f"field_{number:02d}",
                    proposed_value=f"synthetic:{number}",
                )
            )
    url = f"/imports/{job_id}/drafts/{draft_id}"
    review = get(client, seed.employee, f"/imports/{job_id}/review")
    listed = review["drafts"][0]
    assert len(listed["claims"]) == len(listed["source_claim_ids"]) == 25
    assert listed["next_claim_cursor"]
    rest = get(client, seed.employee, url, claim_cursor=listed["next_claim_cursor"])
    assert len(rest["claims"]) == 11
    assert rest["next_claim_cursor"] is None
    complete = get(client, seed.employee, url)
    assert complete["source_claim_ids"] == listed["source_claim_ids"] + rest["source_claim_ids"]
    assert complete["claims"][0]["raw_text"] == "Synthetic row"
    assert complete["claims"][0]["locator"] == {"format": "csv", "row": 2}
    get(client, seed.other, url, 404)
    get(client, seed.employee, f"/imports/{wrong_job}/drafts/{draft_id}", 404)
    get(client, seed.employee, f"/imports/{other_job}/review/summary", 404)
    get(client, seed.employee, f"/imports/{running_job}/drafts/{draft_id}", 409)
    get(client, seed.employee, f"/imports/{running_job}/review/summary", 409)
    other_draft = review["drafts"][1]["draft_id"]
    assert (
        get(
            client,
            seed.employee,
            f"/imports/{job_id}/drafts/{other_draft}",
            422,
            claim_cursor=listed["next_claim_cursor"],
        )["code"]
        == "invalid_cursor"
    )


def test_review_reads_bounded_pages_and_exact_counts_from_one_hundred_thousand_items(client, db_factory, seed):
    with db_factory.begin() as db:
        job = create_job(db, seed.company_id, seed.owner_id, 100_000)
        job_id = job.job_id
        params = {"company": seed.company_id, "job": job_id}
        db.execute(
            sa.text(
                """
                INSERT INTO import_items (company_id, job_id, item_locator, status, error_code, unit_payload)
                SELECT :company, :job, 'row=' || seq,
                       CASE WHEN seq % 10 = 0 THEN 'failed_final' ELSE 'succeeded' END,
                       CASE WHEN seq % 10 = 0 THEN 'invalid_row' END,
                       jsonb_build_object('sequence', seq)
                FROM generate_series(1, 100000) AS seq
                """
            ),
            params,
        )
        db.execute(sa.text("ANALYZE import_items"))
        db.execute(
            sa.text(
                """
                INSERT INTO product_drafts (company_id, import_item_id, draft_payload)
                SELECT company_id, item_id, jsonb_build_object('name', 'Synthetic item ' || review_position)
                FROM import_items
                WHERE company_id = :company AND job_id = :job AND status = 'succeeded'
                """
            ),
            params,
        )
        db.execute(sa.text("ANALYZE product_drafts"))
        source = SourceEvidence(
            company_id=seed.company_id,
            file_id=job.file_id,
            locator={"format": "csv"},
            raw_text="Synthetic evidence fixture",
            extraction_method="deterministic",
        )
        db.add(source)
        db.flush()
        db.execute(
            sa.text(
                """
                INSERT INTO extracted_claims (company_id, draft_id, evidence_id, attribute_path, proposed_value)
                SELECT d.company_id, d.draft_id, :evidence, 'name', d.draft_payload -> 'name'
                FROM product_drafts d JOIN import_items i
                  ON i.company_id = d.company_id AND i.item_id = d.import_item_id
                WHERE i.company_id = :company AND i.job_id = :job
                """
            ),
            {**params, "evidence": source.evidence_id},
        )
        for table in ("import_items", "product_drafts", "extracted_claims"):
            db.execute(sa.text(f"ANALYZE {table}"))
        before_tail = db.scalar(
            sa.select(ImportItem.item_id).where(ImportItem.job_id == job_id, ImportItem.review_position == 99_993)
        )

    statements = []

    def capture(_conn, cursor, statement, _parameters, _context, _executemany):
        if statement.lstrip().upper().startswith("SELECT"):
            statements.append((statement.upper(), cursor.rowcount))

    engine = db_factory.kw["bind"]
    sa.event.listen(engine, "after_cursor_execute", capture)
    try:
        url = f"/imports/{job_id}/review"
        first = get(client, seed.employee, url, limit=4, include_evidence=False)
        assert positions(first) == [1, 2, 3, 4]
        assert len(statements) <= 5
        assert not any("EXTRACTED_CLAIMS" in query for query, _ in statements)
        rows = [count for query, count in statements if "REVIEW_POSITION" in query and "LIMIT" in query]
        assert rows == [5]
        statements.clear()

        second = get(client, seed.employee, url, limit=4, cursor=first["next_cursor"])
        assert positions(second) == [5, 6, 7, 8]
        assert len(statements) <= 6
        claim_queries = [(sql, count) for sql, count in statements if "EXTRACTED_CLAIMS" in sql]
        assert len(claim_queries) == 1 and "JOIN LATERAL" in claim_queries[0][0]
        assert claim_queries[0][1] == 4
        assert [len(draft["claims"]) for draft in second["drafts"]] == [1, 1, 1, 1]
        statements.clear()

        scope = ("import-review", str(seed.company_id), str(job_id), "all", None, None)
        deep_cursor = encode_cursor(scope, (99_993, str(before_tail)))
        tail = get(client, seed.employee, url, limit=10, cursor=deep_cursor, include_evidence=False)
        assert positions(tail) == list(range(99_994, 100_001))
        assert tail["next_cursor"] is None
        pages = [(query, count) for query, count in statements if "REVIEW_POSITION" in query and "LIMIT" in query]
        assert len(pages) == 1 and pages[0][1] == 7
        assert "OFFSET" not in pages[0][0]
    finally:
        sa.event.remove(engine, "after_cursor_execute", capture)

    summary = get(client, seed.employee, f"/imports/{job_id}/review/summary")
    assert summary["draft_count"] == summary["draft_status_counts"]["pending_review"] == 90_000
    assert summary["exception_count"] == 10_000
    assert summary["exception_code_counts"] == [{"error_code": "invalid_row", "count": 10_000}]
