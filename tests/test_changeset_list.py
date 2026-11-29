"""Tenant-scoped change history and stable published product links."""

from datetime import UTC, datetime
from uuid import UUID, uuid4

from specsync.models import ChangeSet, ProductVersion
from specsync.worker import run_once
from sqlalchemy import select, update

API = "/api/v1"


def post(client, actor, suffix, expected_status, **kwargs):
    response = client.post(API + suffix, headers={**actor, "Idempotency-Key": str(uuid4())}, **kwargs)
    assert response.status_code == expected_status, response.text
    return response.json()


def read(client, actor, suffix, expected_status=200, **params):
    response = client.get(API + suffix, headers=actor, params=params or None)
    assert response.status_code == expected_status, response.text
    return response.json()


def draft_from_upload(client, db_factory, storage, actor):
    imported = post(
        client,
        actor,
        "/imports",
        202,
        files={"file": ("synthetic.csv", b"name\nSynthetic jacket\n", "text/csv")},
    )
    assert run_once(db_factory, storage)
    assert run_once(db_factory, storage)
    batch = read(client, actor, f"/imports/{imported['job_id']}/review")
    return imported["job_id"], batch["drafts"][0]


def create_change(client, actor, *, draft=None, name="Synthetic proposal"):
    operations = [
        {
            "field_path": "name",
            "new_value": draft["draft_payload"]["name"] if draft else name,
            "source_claim_ids": [],
        }
    ]
    if draft:
        operations[0]["source_claim_ids"] = draft["source_claim_ids"]
    return post(
        client,
        actor,
        "/changesets",
        201,
        json={
            "change_kind": "create_product",
            "draft_id": draft["draft_id"] if draft else None,
            "operations": operations,
        },
    )


def test_changeset_history_paginates_and_filters_tenant_records_and_job_origins(client, db_factory, seed, storage):
    job_id, approved_draft = draft_from_upload(client, db_factory, storage, seed.employee)
    other_job, other_draft = draft_from_upload(client, db_factory, storage, seed.other)
    from_import = create_change(client, seed.employee, draft=approved_draft)
    assert from_import["job_id"] == job_id
    approve = post(client, seed.owner, f"/changesets/{from_import['change_set_id']}/approve", 200)
    assert approve["job_id"] == job_id
    manual = create_change(client, seed.employee)
    outsider = create_change(client, seed.other, draft=other_draft)

    owned = {from_import["change_set_id"], manual["change_set_id"]}
    ordered = sorted(owned, reverse=True)
    with db_factory.begin() as db:
        db.execute(
            update(ChangeSet)
            .where(ChangeSet.company_id == seed.company_id, ChangeSet.change_set_id.in_([UUID(key) for key in owned]))
            .values(created_at=datetime(2026, 1, 5, tzinfo=UTC))
        )
    first = read(client, seed.employee, "/changesets", limit=1)
    assert [row["change_set_id"] for row in first["items"]] == ordered[:1]
    assert first["next_cursor"]
    second = read(client, seed.employee, "/changesets", limit=1, cursor=first["next_cursor"])
    assert [row["change_set_id"] for row in second["items"]] == ordered[1:]
    assert second["next_cursor"] is None

    by_job = read(client, seed.employee, "/changesets", job_id=job_id)
    assert len(by_job["items"]) == 1 and by_job["items"][0]["job_id"] == job_id
    assert by_job["items"][0]["status"] == "approved"
    filtered = read(client, seed.employee, "/changesets", status="proposed")
    assert [row["change_set_id"] for row in filtered["items"]] == [manual["change_set_id"]]
    assert filtered["items"][0]["job_id"] is None
    assert read(client, seed.employee, "/changesets", 422, status="proposed", cursor=first["next_cursor"])["code"] == (
        "invalid_cursor"
    )
    read(client, seed.employee, "/changesets", 404, job_id=other_job)
    read(client, seed.employee, f"/changesets/{outsider['change_set_id']}", 404)
    read(client, seed.other, f"/changesets/{from_import['change_set_id']}", 404)
    assert {item["change_set_id"] for item in read(client, seed.other, "/changesets")["items"]} == {
        outsider["change_set_id"]
    }


def test_published_create_history_preserves_proposal_identity_and_returns_persisted_product_link(
    client, db_factory, seed, storage
):
    job_id, draft = draft_from_upload(client, db_factory, storage, seed.employee)
    change_id = create_change(client, seed.employee, draft=draft)["change_set_id"]
    path = f"/changesets/{change_id}"
    before = read(client, seed.employee, path)
    assert before["product_id"] is None
    assert before["published_product_id"] is None
    assert before["created_at"]
    assert before["published_at"] is None
    post(client, seed.owner, path + "/approve", 200)
    published = post(client, seed.owner, path + "/publish", 200)
    with db_factory() as db:
        version_product = db.scalar(
            select(ProductVersion.product_id).where(
                ProductVersion.company_id == seed.company_id, ProductVersion.change_set_id == UUID(change_id)
            )
        )
    result = read(client, seed.employee, path)
    assert result["product_id"] is None
    assert result["published_product_id"] == published["product_id"] == str(version_product)
    assert result["status"] == "published"
    assert result["job_id"] == job_id
    assert result["published_at"]
    listed = read(client, seed.employee, "/changesets", job_id=job_id, status="published")
    assert listed["items"] == [result]
