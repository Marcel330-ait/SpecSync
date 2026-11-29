from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from uuid import UUID, uuid4

from specsync.models import AuditLog, CompanyMember, MemberCategoryGrant, Product, PublishedClaimLink, SourceFile
from specsync.worker import run_once
from sqlalchemy import select, update

API = "/api/v1"


def write(client, method, path, actor, *, status, key=None, **kwargs):
    response = client.request(method, API + path, headers={**actor, "Idempotency-Key": key or str(uuid4())}, **kwargs)
    assert response.status_code == status, response.text
    return response.json() if response.content else None


def read(client, path, actor, *, status=200):
    response = client.get(API + path, headers=actor)
    assert response.status_code == status, response.text
    return response.json()


def op(path, value, claims=()):
    return {"field_path": path, "new_value": value, "source_claim_ids": list(claims)}


def propose(client, actor, operations, *, change_kind="create_product", **target):
    response = write(
        client,
        "POST",
        "/changesets",
        actor,
        status=201,
        json={"change_kind": change_kind, "operations": operations, **target},
    )
    return response["change_set_id"]


def action(client, actor, change_id, verb, status=200, key=None):
    return write(client, "POST", f"/changesets/{change_id}/{verb}", actor, status=status, key=key)


def publish_new(client, seed, operations):
    change = propose(client, seed.employee, operations)
    action(client, seed.owner, change, "approve")
    return action(client, seed.owner, change, "publish")


def drain(db_factory, storage):
    for _ in range(20):
        if not run_once(db_factory, storage):
            return
    raise AssertionError("The test worker did not finish")


def test_upload_to_product_with_evidence_and_supplier_code_collisions(client, seed, db_factory, storage):
    supplier = write(client, "POST", "/suppliers", seed.employee, status=201, json={"display_name": "Mill"})
    files = {
        "file": (
            "catalog.csv",
            (
                b"name,description,supplier_code,color_label,material\n"
                b"Jacket,Field jacket,F-102,Blue,70% Cotton 30% Linen\n"
                b"Rain Shell,Unspecified composition,F-102,Black,\n"
            ),
            "text/csv",
        )
    }
    job = write(
        client,
        "POST",
        "/imports",
        seed.employee,
        status=202,
        files=files,
        data={"supplier_id": supplier["supplier_id"]},
    )
    job_path = f"/imports/{job['job_id']}"
    read(client, job_path + "/review", seed.owner, status=409)
    assert read(client, "/products", seed.owner)["items"] == []
    drain(db_factory, storage)
    ready = read(client, job_path, seed.owner)
    assert ready["status"] == "ready_for_review"
    assert ready["registered_items"] == ready["succeeded_items"] == 2
    report = read(client, job_path + "/review", seed.owner)
    assert len(report["drafts"]) == 2
    assert not report["exceptions"]
    for draft in report["drafts"]:
        claims = draft["claims"]
        operations = [op(claim["attribute_path"], claim["proposed_value"], [claim["claim_id"]]) for claim in claims]
        operations.append(op("category_id", str(seed.category_id)))
        change = propose(client, seed.employee, operations, draft_id=draft["draft_id"])
        assert action(client, seed.employee, change, "approve", status=403)["code"] == "publish_forbidden"
        action(client, seed.manager, change, "approve")
        action(client, seed.employee, change, "publish", status=403)
        key = str(uuid4())
        result = action(client, seed.manager, change, "publish", key=key)
        assert result["new_product_revision"] == 1
        assert action(client, seed.manager, change, "publish", key=key) == result
    assert read(client, job_path, seed.owner)["status"] == "completed"
    matches = read(client, f"/products?supplier_id={supplier['supplier_id']}&supplier_code=f-102", seed.owner)["items"]
    assert {item["name"] for item in matches} == {"Jacket", "Rain Shell"}
    for item in matches:
        path = f"/products/{item['product_id']}"
        product = read(client, path, seed.owner)
        composition = product["variants"][0]["material_details"]
        assert composition == ([{"composition_text": "70% Cotton 30% Linen"}] if item["name"] == "Jacket" else [])
        assert read(client, path + "/versions", seed.owner)[0]["revision"] == 1
        read(client, path, seed.other, status=404)
    with db_factory() as db:
        original = db.get(SourceFile, UUID(job["file_id"]))
        assert original.byte_size == len(files["file"][1])
        assert db.scalars(select(PublishedClaimLink).where(PublishedClaimLink.company_id == seed.company_id)).all()


def test_lost_update_and_variant_sku_versions(client, seed):
    initial = publish_new(
        client,
        seed,
        [
            op("name", "Jacket"),
            op("category_id", str(seed.category_id)),
            op("color_label", "Navy"),
            op("skus", [{"internal_sku_code": "NAV-M", "size_label": "M"}]),
        ],
    )
    product_id = initial["product_id"]
    path = f"/products/{product_id}"
    detail = read(client, path, seed.owner)
    assert detail["variants"][0]["skus"][0]["internal_sku_code"] == "NAV-M"
    target = {"product_id": product_id, "expected_product_revision": 1}
    edits = [
        propose(client, seed.employee, [op("name", name)], change_kind="update_product", **target)
        for name in ("Jacket Rev A", "Jacket Rev B")
    ]
    for change in edits:
        action(client, seed.manager, change, "approve")

    def attempt(change):
        return client.post(
            API + f"/changesets/{change}/publish",
            headers={**seed.manager, "Idempotency-Key": str(uuid4())},
        )

    with ThreadPoolExecutor(max_workers=2) as workers:
        results = list(workers.map(attempt, edits))
    assert sorted(response.status_code for response in results) == [200, 409]
    error = next(response.json() for response in results if response.status_code == 409)
    assert error["code"] == "revision_conflict"
    detail = read(client, path, seed.owner)
    assert detail["revision"] == 2
    variant = detail["variants"][0]
    change = propose(
        client,
        seed.employee,
        [op("color_label", "Forest")],
        change_kind="update_variant",
        product_id=product_id,
        expected_product_revision=2,
        variant_id=variant["variant_id"],
        expected_variant_revision=1,
    )
    action(client, seed.manager, change, "approve")
    assert action(client, seed.manager, change, "publish")["new_variant_revision"] == 2
    versions = read(client, path + "/versions", seed.owner)
    assert [version["revision"] for version in versions] == [3, 2, 1]
    assert versions[0]["snapshot"]["variants"][0]["color_label"] == "Forest"
    assert versions[2]["snapshot"]["variants"][0]["color_label"] == "Navy"


def test_reviewed_import_can_update_an_explicit_existing_product(client, seed, db_factory, storage):
    initial = publish_new(client, seed, [op("name", "Parka"), op("category_id", str(seed.category_id))])
    product_id = initial["product_id"]
    job = write(
        client,
        "POST",
        "/imports",
        seed.employee,
        status=202,
        files={"file": ("amendment.csv", b"name,description\nParka,Updated care instructions\n", "text/csv")},
    )
    drain(db_factory, storage)
    draft = read(client, f"/imports/{job['job_id']}/review", seed.owner)["drafts"][0]
    claim = next(claim for claim in draft["claims"] if claim["attribute_path"] == "description")
    target = {
        "change_kind": "update_product",
        "draft_id": draft["draft_id"],
        "product_id": product_id,
        "expected_product_revision": 1,
    }
    write(
        client,
        "POST",
        "/changesets",
        seed.employee,
        status=422,
        json={**target, "operations": [op("description", "Unrelated value", [claim["claim_id"]])]},
    )
    change = propose(client, seed.employee, [op("description", claim["proposed_value"], [claim["claim_id"]])], **target)
    action(client, seed.manager, change, "approve")
    updated = action(client, seed.manager, change, "publish")
    assert updated["product_id"] == product_id
    assert updated["new_product_revision"] == 2
    detail = read(client, f"/products/{product_id}", seed.owner)
    assert detail["description"] == "Updated care instructions"
    assert len(read(client, "/products", seed.owner)["items"]) == 1
    assert read(client, f"/imports/{job['job_id']}", seed.owner)["status"] == "completed"


def test_publish_rechecks_and_authentication(client, seed, db_factory):
    change = propose(client, seed.employee, [op("name", "Coat"), op("category_id", str(seed.category_id))])
    action(client, seed.manager, change, "publish", status=409)
    action(client, seed.manager, change, "approve")
    with db_factory.begin() as db:
        grant = db.get(MemberCategoryGrant, (seed.company_id, seed.manager_id, seed.category_id))
        grant.can_publish = False
    action(client, seed.manager, change, "publish", status=403)
    action(client, seed.owner, change, "publish", status=403)
    assert read(client, "/products", seed.owner)["items"] == []
    read(client, f"/changesets/{change}", seed.other, status=404)
    assert client.get(API + "/products").status_code == 401
    assert client.get(API + "/products", headers={"Authorization": "Bearer invalid"}).status_code == 401
    with db_factory.begin() as db:
        db.get(CompanyMember, (seed.company_id, seed.employee_id)).status = "suspended"
    read(client, "/products", seed.employee, status=403)


def test_soft_delete_restore_and_deadline(client, seed, db_factory):
    job = write(
        client,
        "POST",
        "/imports",
        seed.employee,
        status=202,
        files={"file": ("original.csv", b"name\nOriginal\n", "text/csv")},
    )
    published = publish_new(client, seed, [op("name", "Coat")])
    product_id = published["product_id"]
    path = f"/products/{product_id}"
    write(client, "DELETE", path, seed.employee, status=403)
    delete_key = str(uuid4())
    write(client, "DELETE", path, seed.owner, status=204, key=delete_key)
    write(client, "DELETE", path, seed.owner, status=204, key=delete_key)
    read(client, path, seed.owner, status=404)
    assert read(client, "/products", seed.owner)["items"] == []
    assert write(client, "POST", path + "/restore", seed.owner, status=200)["revision"] == 3
    write(client, "DELETE", path, seed.owner, status=204)
    with db_factory.begin() as db:
        db.execute(
            update(Product)
            .where(Product.product_id == UUID(product_id))
            .values(deleted_at=datetime.now(UTC) - timedelta(days=91))
        )
    result = write(client, "POST", path + "/restore", seed.owner, status=409)
    assert result["code"] == "restore_window_expired"
    read(client, "/source-files/" + job["file_id"] + "/download", seed.owner)
    versions = read(client, path + "/versions", seed.owner)
    assert [version["revision"] for version in versions] == [4, 3, 2, 1]


def test_reject_import_draft_closes_mixed_batch_and_preserves_evidence(client, seed, db_factory, storage):
    job = write(
        client,
        "POST",
        "/imports",
        seed.employee,
        status=202,
        files={
            "file": ("batch.csv", b"name,description\nJacket,Valid\nParka,Duplicate input\n,Missing name\n", "text/csv")
        },
    )
    drain(db_factory, storage)
    job_path = f"/imports/{job['job_id']}"
    drafts = read(client, job_path + "/review", seed.owner)["drafts"]
    _approved_draft, rejected_draft = drafts
    reject_path = f"{job_path}/drafts/{rejected_draft['draft_id']}/reject"
    assert write(client, "POST", job_path + "/complete", seed.owner, status=409)["code"] == "drafts_pending"
    write(client, "POST", reject_path, seed.other, status=404, json={"reason": "Duplicate entry"})
    write(client, "POST", reject_path, seed.manager, status=403, json={"reason": "Duplicate entry"})
    write(client, "POST", reject_path, seed.owner, status=422, json={"reason": "  "})

    changes = [
        propose(
            client,
            seed.employee,
            [op("name", draft["draft_payload"]["name"]), op("category_id", str(seed.category_id))],
            draft_id=draft["draft_id"],
        )
        for draft in drafts
    ]
    for change in changes:
        action(client, seed.manager, change, "approve")
    reject_key = str(uuid4())
    reason = {"reason": "Duplicate entry"}

    def reject():
        return write(client, "POST", reject_path, seed.owner, status=200, key=reject_key, json=reason)

    with ThreadPoolExecutor(max_workers=2) as workers:
        pending_rejection = workers.submit(reject)
        pending_publication = workers.submit(action, client, seed.manager, changes[0], "publish")
        rejected = pending_rejection.result()
        published = pending_publication.result()
    assert rejected["status"] == "rejected"
    assert reject() == rejected
    write(client, "POST", reject_path, seed.owner, status=409, key=reject_key, json={"reason": "Different reason"})
    action(client, seed.manager, changes[1], "publish", status=409)
    assert read(client, job_path, seed.owner)["status"] == "completed"
    batch = read(client, job_path + "/review", seed.owner)
    assert len(batch["exceptions"]) == 1
    assert batch["drafts"][0]["status"] == "approved"
    assert batch["drafts"][1]["rejection_reason"] == reason["reason"]
    assert batch["drafts"][1]["source_evidence_ids"] == rejected_draft["source_evidence_ids"]
    assert read(client, "/products", seed.owner)["items"][0]["product_id"] == published["product_id"]
    read(client, f"/source-files/{job['file_id']}/download", seed.owner)
    with db_factory() as db:
        logs = db.scalars(select(AuditLog).where(AuditLog.action.in_(["draft.rejected", "import.completed"]))).all()
        assert sorted(log.action for log in logs) == ["draft.rejected", "import.completed"]


def test_owner_closes_all_failed_batch_after_review(client, seed, db_factory, storage):
    job = write(
        client,
        "POST",
        "/imports",
        seed.employee,
        status=202,
        files={"file": ("failed.csv", b"name,description\n,Missing name\n", "text/csv")},
    )
    job_path = f"/imports/{job['job_id']}"
    close = job_path + "/complete"
    write(client, "POST", close, seed.owner, status=409)
    drain(db_factory, storage)
    assert read(client, job_path, seed.owner)["status"] == "ready_for_review"
    report = read(client, job_path + "/review", seed.owner)
    assert report["drafts"] == []
    assert len(report["exceptions"]) == 1
    write(client, "POST", close, seed.employee, status=403)
    write(client, "POST", close, seed.other, status=404)
    result = write(client, "POST", close, seed.owner, status=200)
    assert result == {
        "job_id": job["job_id"],
        "status": "completed",
        "approved_drafts": 0,
        "rejected_drafts": 0,
        "superseded_drafts": 0,
        "failed_final_items": 1,
    }
    assert write(client, "POST", close, seed.owner, status=200) == result
    assert read(client, job_path + "/review", seed.owner)["exceptions"] == report["exceptions"]
    with db_factory() as db:
        assert len(db.scalars(select(AuditLog).where(AuditLog.action == "import.completed")).all()) == 1


def test_reject_approved_proposal_requires_current_permissions(client, seed, db_factory, storage):
    job = write(
        client,
        "POST",
        "/imports",
        seed.employee,
        status=202,
        files={"file": ("new.csv", b"name\nCoat\n", "text/csv")},
    )
    drain(db_factory, storage)
    job_path = f"/imports/{job['job_id']}"
    draft = read(client, job_path + "/review", seed.owner)["drafts"][0]
    operations = [op("name", "Coat"), op("category_id", str(seed.category_id))]
    change = propose(client, seed.employee, operations, draft_id=draft["draft_id"])
    action(client, seed.manager, change, "approve")
    path = f"/changesets/{change}/reject"
    reason = {"reason": "The product record requires a correction"}
    write(client, "POST", path, seed.other, status=404, json=reason)
    write(client, "POST", path, seed.employee, status=403, json=reason)
    with db_factory.begin() as db:
        db.get(MemberCategoryGrant, (seed.company_id, seed.manager_id, seed.category_id)).can_publish = False
    write(client, "POST", path, seed.manager, status=403, json=reason)
    result = write(client, "POST", path, seed.owner, status=200, json=reason)
    assert result["status"] == "rejected"
    assert result["approved_at"]
    assert result["rejection_reason"] == reason["reason"]
    assert read(client, f"/changesets/{change}", seed.owner) == result
    action(client, seed.owner, change, "publish", status=409)
    write(client, "POST", path, seed.owner, status=409, json=reason)
    assert read(client, "/products", seed.owner)["items"] == []
    assert read(client, job_path + "/review", seed.owner)["drafts"][0]["status"] == "pending_review"
    corrected = propose(client, seed.employee, operations, draft_id=draft["draft_id"])
    action(client, seed.owner, corrected, "approve")
    action(client, seed.owner, corrected, "publish")
    assert read(client, job_path, seed.owner)["status"] == "completed"
