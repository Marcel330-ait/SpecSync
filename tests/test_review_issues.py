"""Explicit resolutions for ambiguous supplier documents."""

from uuid import UUID, uuid4

from specsync.models import AuditLog, ChangeSet, ExtractedClaim, ImportItem, Product, ProductDraft, SourceEvidence
from specsync.worker import run_once
from sqlalchemy import func, select

API = "/api/v1"


def post(client, actor, path, status, *, key=None, **kwargs):
    response = client.post(API + path, headers={**actor, "Idempotency-Key": key or str(uuid4())}, **kwargs)
    assert response.status_code == status, response.text
    return response.json()


def operation(field, value, *claim_ids):
    return {"field_path": field, "new_value": value, "source_claim_ids": list(claim_ids)}


def review_issue(issue_id, field, raw="Unclear label"):
    return {
        "issue_id": issue_id,
        "code": "ambiguous_source",
        "field_path": field,
        "message": "Review unclear source content",
        "observations": [{"raw_text": raw, "locator": {"format": "csv", "row": 2}}],
    }


def review_body(*decisions):
    return {"review_decisions": list(decisions)}


def decision(issue_id, disposition, note=None):
    return {"issue_id": issue_id, "disposition": disposition, "note": note}


def provision_draft(client, db_factory, storage, seed, issues):
    accepted = post(
        client,
        seed.employee,
        "/imports",
        202,
        files={"file": ("catalog.csv", b"name,color_label\nWorkshop Parka,Navy\n", "text/csv")},
    )
    assert run_once(db_factory, storage)
    assert run_once(db_factory, storage)
    with db_factory.begin() as db:
        draft, item = db.execute(
            select(ProductDraft, ImportItem)
            .join(ImportItem, ImportItem.item_id == ProductDraft.import_item_id)
            .where(ImportItem.job_id == UUID(accepted["job_id"]))
        ).one()
        item.unit_payload = {**item.unit_payload, "review_issues": issues}
        name_claim = db.scalar(
            select(ExtractedClaim).where(
                ExtractedClaim.draft_id == draft.draft_id, ExtractedClaim.attribute_path == "name"
            )
        )
        return draft.draft_id, item.item_id, UUID(accepted["file_id"]), name_claim.claim_id


def add_review_value(db_factory, seed, draft_id, file_id, field, value, issue_ids, *, method="deterministic"):
    with db_factory.begin() as db:
        evidence = SourceEvidence(
            company_id=seed.company_id,
            file_id=file_id,
            locator={"format": "csv", "row": 2, "review_only": True, "review_issue_ids": issue_ids},
            raw_text=str(value),
            extraction_method=method,
        )
        db.add(evidence)
        db.flush()
        claim = ExtractedClaim(
            company_id=seed.company_id,
            draft_id=draft_id,
            evidence_id=evidence.evidence_id,
            attribute_path=field,
            proposed_value=value,
        )
        db.add(claim)
        db.flush()
        return str(claim.claim_id)


def proposal(client, actor, draft_id, operations, *, status=201, kind="create_product", **targets):
    return post(
        client,
        actor,
        "/changesets",
        status,
        json={
            "change_kind": kind,
            "draft_id": str(draft_id) if draft_id else None,
            "operations": operations,
            **targets,
        },
    )


def test_flagged_approval_requires_every_decision_and_audits_the_exact_chosen_claim(client, db_factory, seed, storage):
    issues = [review_issue("color-choice", "color_label", "Charcoal"), review_issue("layout", None)]
    draft_id, _, file_id, name_claim = provision_draft(client, db_factory, storage, seed, issues)
    color_claim = add_review_value(db_factory, seed, draft_id, file_id, "color_label", "Charcoal", ["color-choice"])
    submitted = proposal(
        client,
        seed.employee,
        draft_id,
        [operation("name", "Workshop Parka", str(name_claim)), operation("color_label", "Charcoal", color_claim)],
    )
    path = f"/changesets/{submitted['change_set_id']}"
    missing = post(client, seed.owner, path + "/approve", 409)
    assert missing["code"] == "review_decisions_required"
    assert missing["details"]["issue_ids"] == ["color-choice", "layout"]

    chosen = decision("color-choice", "confirm_proposed_value")
    layout = decision("layout", "acknowledge", "I reviewed the source layout.")
    valid = review_body(chosen, layout)
    assert post(client, seed.employee, path + "/approve", 403, json=valid)["code"] == "publish_forbidden"
    assert (
        post(client, seed.owner, path + "/approve", 409, json=review_body(chosen))["code"]
        == "review_decisions_required"
    )
    malformed = review_body(chosen, layout, decision("not-in-this-draft", "acknowledge"))
    assert post(client, seed.owner, path + "/approve", 422, json=malformed)["code"] == "invalid_review_decisions"
    assert (
        post(client, seed.owner, path + "/approve", 422, json=review_body(chosen, chosen))["code"]
        == "invalid_review_decisions"
    )
    assert (
        post(
            client,
            seed.owner,
            path + "/approve",
            422,
            json=review_body(decision("color-choice", "leave_unknown"), layout),
        )["code"]
        == "invalid_review_disposition"
    )
    assert (
        post(client, seed.owner, path + "/approve", 422, json=review_body(chosen, decision("layout", "leave_unknown")))[
            "code"
        ]
        == "invalid_review_disposition"
    )

    copied_without_citation = proposal(
        client,
        seed.employee,
        draft_id,
        [operation("name", "Workshop Parka", str(name_claim)), operation("color_label", "Charcoal")],
    )
    copied_path = f"/changesets/{copied_without_citation['change_set_id']}/approve"
    named_without_citation = review_body(decision("color-choice", "confirm_proposed_value", "A note"), layout)
    assert (
        post(client, seed.owner, copied_path, 422, json=named_without_citation)["code"]
        == "review_source_claim_required"
    )

    key = str(uuid4())
    approved = post(client, seed.owner, path + "/approve", 200, json=valid, key=key)
    assert approved["review_decisions"] == [chosen, layout]
    assert post(client, seed.owner, path + "/approve", 200, json=review_body(layout, chosen), key=key) == approved
    changed_note = review_body(chosen, decision("layout", "acknowledge", "Changed note"))
    assert (
        post(client, seed.owner, path + "/approve", 409, json=changed_note, key=key)["code"] == "idempotency_conflict"
    )

    published = post(client, seed.owner, path + "/publish", 200)
    product = client.get(API + f"/products/{published['product_id']}", headers=seed.owner).json()
    assert product["variants"][0]["color_label"] == "Charcoal"
    with db_factory() as db:
        approval = db.scalar(
            select(AuditLog).where(
                AuditLog.entity_id == UUID(submitted["change_set_id"]), AuditLog.action == "changeset.approved"
            )
        )
        assert approval.actor_user_id == seed.owner_id
        assert approval.after_data["review_decisions"] == approved["review_decisions"]
        change = db.get(ChangeSet, UUID(submitted["change_set_id"]))
        assert len(change.review_issues_sha256) == 64
        assert change.review_decisions == approved["review_decisions"]
        assert db.get(ExtractedClaim, UUID(color_claim)).verification_status == "verified"


def test_leave_unknown_omits_the_operation_and_preserves_an_existing_composition(client, db_factory, seed, storage):
    existing_material = [{"composition_text": "100% Cotton"}]
    initial = proposal(
        client,
        seed.employee,
        None,
        [operation("name", "Workshop Parka"), operation("material_details", existing_material)],
    )
    path = f"/changesets/{initial['change_set_id']}"
    assert post(client, seed.owner, path + "/approve", 200)["review_decisions"] == []
    product = post(client, seed.owner, path + "/publish", 200)
    draft_id, _, _, _ = provision_draft(
        client, db_factory, storage, seed, [review_issue("material-choice", "material_details")]
    )
    args = {
        "kind": "update_variant",
        "product_id": product["product_id"],
        "expected_product_revision": 1,
        "variant_id": product["variant_id"],
        "expected_variant_revision": 1,
    }
    bad = proposal(
        client, seed.employee, draft_id, [operation("color_label", "Navy"), operation("material_details", [])], **args
    )
    leave = review_body(decision("material-choice", "leave_unknown"))
    bad_path = f"/changesets/{bad['change_set_id']}/approve"
    assert post(client, seed.owner, bad_path, 422, json=leave)["code"] == "invalid_review_disposition"
    assert (
        post(
            client,
            seed.owner,
            bad_path,
            422,
            json=review_body(decision("material-choice", "confirm_proposed_value", "Clear")),
        )["code"]
        == "material_evidence_required"
    )

    good = proposal(client, seed.employee, draft_id, [operation("color_label", "Navy")], **args)
    good_path = f"/changesets/{good['change_set_id']}"
    post(client, seed.owner, good_path + "/approve", 200, json=leave)
    post(client, seed.owner, good_path + "/publish", 200)
    response = client.get(API + f"/products/{product['product_id']}", headers=seed.owner)
    assert response.status_code == 200, response.text
    assert response.json()["variants"][0]["material_details"] == existing_material


def test_manual_nonmaterial_correction_requires_an_approver_note(client, db_factory, seed, storage):
    issues = [review_issue("name-missing", "name")]
    draft_id, _, _, name_claim = provision_draft(client, db_factory, storage, seed, issues)
    with db_factory.begin() as db:
        db.get(ExtractedClaim, name_claim).verification_status = "rejected"
        db.get(ProductDraft, draft_id).draft_payload = {"color_label": "Navy"}
    submitted = proposal(client, seed.employee, draft_id, [operation("name", "Approved Name")])
    path = f"/changesets/{submitted['change_set_id']}"
    without_note = review_body(decision("name-missing", "confirm_proposed_value"))
    assert post(client, seed.owner, path + "/approve", 422, json=without_note)["code"] == "review_note_required"
    noted = review_body(decision("name-missing", "confirm_proposed_value", "Confirmed with the supplier reviewer."))
    post(client, seed.owner, path + "/approve", 200, json=noted)
    published = post(client, seed.owner, path + "/publish", 200)
    assert (
        client.get(API + f"/products/{published['product_id']}", headers=seed.owner).json()["name"] == "Approved Name"
    )


def test_publish_detects_changed_observations_even_when_issue_id_is_unchanged(client, db_factory, seed, storage):
    old = review_issue("layout", None, "Old observation")
    draft_id, item_id, _, name_claim = provision_draft(client, db_factory, storage, seed, [old])
    submitted = proposal(client, seed.employee, draft_id, [operation("name", "Workshop Parka", str(name_claim))])
    path = f"/changesets/{submitted['change_set_id']}"
    post(client, seed.owner, path + "/approve", 200, json=review_body(decision("layout", "acknowledge")))
    with db_factory.begin() as db:
        item = db.get(ImportItem, item_id)
        item.unit_payload = {
            **item.unit_payload,
            "review_issues": [review_issue("layout", None, "Changed observation")],
        }
    assert post(client, seed.owner, path + "/publish", 409)["code"] == "review_issues_changed"
    with db_factory() as db:
        assert db.scalar(select(func.count()).select_from(Product)) == 0
        assert db.get(ChangeSet, UUID(submitted["change_set_id"])).status == "approved"


def test_review_only_link_must_be_confirmed_and_vision_composition_stays_blocked(client, db_factory, seed, storage):
    issues = [review_issue("color-choice", "color_label"), review_issue("material-choice", "material_details")]
    draft_id, _, file_id, name_claim = provision_draft(client, db_factory, storage, seed, issues)
    name = operation("name", "Workshop Parka", str(name_claim))
    composition = [{"composition_text": "100% Wool"}]
    vision = add_review_value(
        db_factory, seed, draft_id, file_id, "material_details", composition, ["material-choice"], method="vision_ai"
    )
    assert (
        proposal(
            client, seed.employee, draft_id, [name, operation("material_details", composition, vision)], status=422
        )["code"]
        == "material_evidence_required"
    )
    assert (
        proposal(client, seed.employee, draft_id, [name, operation("material_details", composition)], status=422)[
            "code"
        ]
        == "material_evidence_required"
    )

    color = add_review_value(db_factory, seed, draft_id, file_id, "color_label", "Charcoal", ["misbound"])
    bad = proposal(client, seed.employee, draft_id, [name, operation("color_label", "Charcoal", color)])
    votes = review_body(
        decision("color-choice", "confirm_proposed_value"), decision("material-choice", "leave_unknown")
    )
    result = post(client, seed.owner, f"/changesets/{bad['change_set_id']}/approve", 422, json=votes)
    assert result["code"] == "review_only_confirmation_required"
