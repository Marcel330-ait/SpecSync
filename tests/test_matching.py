"""Advisory import matching against the real PostgreSQL catalog."""

from datetime import UTC, datetime
from uuid import UUID, uuid4

from specsync import worker
from specsync.catalog import normalize_supplier_code
from specsync.models import (
    ChangeSet,
    ExtractedClaim,
    Product,
    ProductDraft,
    ProductVariant,
    Supplier,
    SupplierIdentifier,
)
from sqlalchemy import func, select

API = "/api/v1"


def create_supplier(db_factory, company_id, name="Example Mill"):
    with db_factory.begin() as db:
        supplier = Supplier(company_id=company_id, display_name=name)
        db.add(supplier)
        db.flush()
        return supplier.supplier_id


def catalog_variant(
    db,
    company_id,
    supplier_id,
    code,
    *,
    name="Trail Jacket",
    color="Navy",
    material="70% Cotton",
    status="verified",
    deleted_variant=False,
):
    product = Product(company_id=company_id, name=name, revision=3)
    db.add(product)
    db.flush()
    variant = ProductVariant(
        company_id=company_id,
        product_id=product.product_id,
        color_label=color,
        material_details=[{"composition_text": material}],
        revision=2,
        deleted_at=datetime.now(UTC) if deleted_variant else None,
    )
    db.add(variant)
    db.flush()
    identifier = add_identifier(db, company_id, supplier_id, code, variant, status=status)
    db.flush()
    return variant, identifier.identifier_id


def add_identifier(db, company_id, supplier_id, code, variant, *, status="verified"):
    identifier = SupplierIdentifier(
        company_id=company_id,
        supplier_id=supplier_id,
        raw_code=code,
        normalized_code=normalize_supplier_code(code),
        product_id=variant.product_id,
        variant_id=variant.variant_id,
        verification_status=status,
    )
    db.add(identifier)
    return identifier


def upload(client, headers, content, supplier_id=None):
    args = {"data": {"supplier_id": str(supplier_id)}} if supplier_id else {}
    response = client.post(
        f"{API}/imports",
        headers={**headers, "Idempotency-Key": f"matching-{uuid4()}"},
        files={"file": ("catalog.csv", content, "text/csv")},
        **args,
    )
    assert response.status_code == 202, response.text
    return response.json()["job_id"]


def ready_draft(client, db_factory, storage, headers, job_id):
    assert worker.run_once(db_factory, storage)
    assert worker.run_once(db_factory, storage)
    response = client.get(f"{API}/imports/{job_id}/review", headers=headers)
    assert response.status_code == 200, response.text
    return response.json()["drafts"][0]


def candidates_url(job_id, draft_id):
    return f"{API}/imports/{job_id}/drafts/{draft_id}/candidates"


def test_verified_code_returns_each_target_and_reports_comparable_conflicts(client, db_factory, seed, storage):
    supplier = create_supplier(db_factory, seed.company_id)
    another_supplier = create_supplier(db_factory, seed.company_id, "Unrelated mill")
    other_tenant = create_supplier(db_factory, seed.other_company_id)
    with db_factory.begin() as db:
        exact, _ = catalog_variant(db, seed.company_id, supplier, "BL-100")
        add_identifier(db, seed.company_id, supplier, "bl-100", exact)
        different, different_identifier = catalog_variant(
            db,
            seed.company_id,
            supplier,
            "BL-100",
            name="Wool Jacket",
            color="Stone",
            material="100% Wool",
        )
        catalog_variant(db, seed.company_id, supplier, "BL-100", deleted_variant=True)
        catalog_variant(db, seed.company_id, supplier, "BL-100", status="unverified")
        catalog_variant(db, seed.company_id, another_supplier, "BL-100")
        catalog_variant(db, seed.other_company_id, other_tenant, "BL-100")
    job_id = upload(
        client,
        seed.employee,
        b"name,supplier_code,color_label,material\nTrail Jacket,bl-100,Navy,70% Cotton\n",
        supplier,
    )
    draft = ready_draft(client, db_factory, storage, seed.employee, job_id)
    url = candidates_url(job_id, draft["draft_id"])
    response = client.get(url, headers=seed.employee, params={"include_exact_name": "false"})
    assert response.status_code == 200, response.text
    result = response.json()
    assert result["ambiguous"] is True
    assert result["truncated"] is False
    assert result["source_conflicts"] == []
    assert result["supplier_id"] == str(supplier)
    matches = {match["variant_id"]: match for match in result["candidates"]}
    assert set(matches) == {str(exact.variant_id), str(different.variant_id)}
    code_claim = next(claim for claim in draft["claims"] if claim["attribute_path"] == "supplier_identifier")
    for match in matches.values():
        assert (match["product_revision"], match["variant_revision"]) == (3, 2)
        assert [reason["kind"] for reason in match["reasons"]] == ["verified_supplier_code"]
        assert match["reasons"][0]["claim_id"] == code_claim["claim_id"]
        assert match["reasons"][0]["evidence_id"] == code_claim["evidence_id"]
    assert matches[str(different.variant_id)]["reasons"][0]["identifier_id"] == str(different_identifier)
    assert matches[str(exact.variant_id)]["conflicts"] == []
    assert {item["field"] for item in matches[str(different.variant_id)]["conflicts"]} == {
        "name",
        "color_label",
        "material_details",
    }

    limited = client.get(url, headers=seed.employee, params={"limit": 1, "include_exact_name": "false"}).json()
    assert len(limited["candidates"]) == 1
    assert limited["ambiguous"] is True
    assert limited["truncated"] is True
    with db_factory() as db:
        assert db.get(ProductDraft, UUID(draft["draft_id"])).status == "pending_review"
        assert db.scalar(select(func.count()).select_from(ChangeSet)) == 0


def test_exact_name_is_optional_and_scoped_and_matches_require_a_ready_batch(client, db_factory, seed, storage):
    with db_factory.begin() as db:
        literal = Product(company_id=seed.company_id, name="Trail Jacket")
        db.add_all(
            [
                literal,
                Product(company_id=seed.company_id, name="trail jacket"),
                Product(company_id=seed.company_id, name="Midnight Trail Jacket"),
                Product(company_id=seed.company_id, name="Trail Jacket", deleted_at=datetime.now(UTC)),
                Product(company_id=seed.other_company_id, name="Trail Jacket"),
            ]
        )
    job_id = upload(client, seed.employee, b"name\nTrail Jacket\n")
    premature = client.get(candidates_url(job_id, uuid4()), headers=seed.employee)
    assert premature.status_code == 409
    assert premature.json()["code"] == "import_not_ready"
    draft = ready_draft(client, db_factory, storage, seed.employee, job_id)
    url = candidates_url(job_id, draft["draft_id"])
    assert client.get(url).status_code == 401
    assert client.get(url, headers=seed.other).status_code == 404
    assert client.get(candidates_url(job_id, uuid4()), headers=seed.employee).status_code == 404
    response = client.get(url, headers=seed.employee)
    assert response.status_code == 200, response.text
    matches = response.json()["candidates"]
    assert [item["product_id"] for item in matches] == [str(literal.product_id)]
    assert matches[0]["reasons"][0]["kind"] == "exact_name"
    assert matches[0]["variant_id"] is None
    assert matches[0]["conflicts"] == []
    no_name = client.get(url, headers=seed.employee, params={"include_exact_name": "false"}).json()
    assert no_name["candidates"] == []


def test_code_shape_requires_distinct_verified_same_supplier_examples_and_stays_advisory(
    client, db_factory, seed, storage
):
    supplier = create_supplier(db_factory, seed.company_id)
    unrelated_supplier = create_supplier(db_factory, seed.company_id)
    other_tenant_supplier = create_supplier(db_factory, seed.other_company_id)
    with db_factory.begin() as db:
        variant, _ = catalog_variant(db, seed.company_id, supplier, "AX-001")
        for code in ("AX-002", "AX-003", "AX-004", "ax-001"):
            add_identifier(db, seed.company_id, supplier, code, variant)
        add_identifier(db, seed.company_id, supplier, "AX-005", variant, status="unverified")
        add_identifier(db, seed.company_id, unrelated_supplier, "UNRELATED-100", variant)
        catalog_variant(db, seed.other_company_id, other_tenant_supplier, "OTHER-1")
    job_id = upload(client, seed.employee, b"name,supplier_code\nUnknown,AX-999\n", supplier)
    draft = ready_draft(client, db_factory, storage, seed.employee, job_id)
    url = candidates_url(job_id, draft["draft_id"])
    initial = client.get(url, headers=seed.employee).json()
    assert initial["supplier_code_pattern"] is None
    assert initial["supplier_code_patterns"] == []
    assert initial["candidates"] == []

    with db_factory.begin() as db:
        add_identifier(db, seed.company_id, supplier, "AX-005", variant)
    response = client.get(url, headers=seed.employee).json()
    pattern = response["supplier_code_pattern"]
    assert pattern["prefix"] == "ax-"
    assert pattern["digit_width"] == 3
    assert pattern["sample_count"] == 5
    assert pattern["sample_truncated"] is False
    assert pattern["matches_input"] is True
    assert {example["normalized_code"] for example in pattern["examples"]} == {
        f"ax-{index:03d}" for index in range(1, 6)
    }
    assert response["supplier_code_patterns"] == [pattern]
    assert response["candidates"] == []

    with db_factory.begin() as db:
        add_identifier(db, seed.company_id, supplier, "BX-012", variant)
    mixed = client.get(url, headers=seed.employee).json()
    assert mixed["supplier_code_pattern"] is None
    assert mixed["supplier_code_patterns"] == [pattern]


def test_multiple_verified_code_patterns_have_bounded_examples_without_affecting_matching(
    client, db_factory, seed, storage
):
    supplier = create_supplier(db_factory, seed.company_id)
    with db_factory.begin() as db:
        variant, _ = catalog_variant(db, seed.company_id, supplier, "AX-01")
        for number in range(2, 6):
            add_identifier(db, seed.company_id, supplier, f"AX-{number:02d}", variant)
        for number in range(1, 6):
            add_identifier(db, seed.company_id, supplier, f"AX-{number:03d}", variant)
        for number in range(1, 51):
            add_identifier(db, seed.company_id, supplier, f"BX-{number:04d}", variant)

    job_id = upload(client, seed.employee, b"name,supplier_code\nUnknown,BX-9999\n", supplier)
    draft = ready_draft(client, db_factory, storage, seed.employee, job_id)
    url = candidates_url(job_id, draft["draft_id"])
    result = client.get(url, headers=seed.employee).json()
    assert result["supplier_code_pattern"] is None
    assert result["candidates"] == []
    assert result["ambiguous"] is False
    patterns = result["supplier_code_patterns"]
    assert [(pattern["prefix"], pattern["digit_width"], pattern["sample_count"]) for pattern in patterns] == [
        ("bx-", 4, 40),
        ("ax-", 2, 5),
        ("ax-", 3, 5),
    ]
    assert [pattern["matches_input"] for pattern in patterns] == [True, False, False]
    for pattern in patterns:
        assert pattern["sample_truncated"] is True
        examples = [item["normalized_code"] for item in pattern["examples"]]
        assert examples == [f"{pattern['prefix']}{number:0{pattern['digit_width']}d}" for number in range(1, 6)]
    assert client.get(url, headers=seed.employee).json() == result


def test_conflicting_source_code_is_suppressed_and_unknown_material_stays_unknown(client, db_factory, seed, storage):
    supplier = create_supplier(db_factory, seed.company_id)
    with db_factory.begin() as db:
        variant, _ = catalog_variant(db, seed.company_id, supplier, "BL-100")
    job_id = upload(client, seed.employee, b"name,supplier_code,color_label\nTrail Jacket,BL-100,Navy\n", supplier)
    draft = ready_draft(client, db_factory, storage, seed.employee, job_id)
    url = candidates_url(job_id, draft["draft_id"])
    before = client.get(url, headers=seed.employee).json()
    assert before["candidates"][0]["variant_id"] == str(variant.variant_id)
    assert before["candidates"][0]["conflicts"] == []
    code_claim = next(claim for claim in draft["claims"] if claim["attribute_path"] == "supplier_identifier")
    with db_factory.begin() as db:
        db.add(
            ExtractedClaim(
                company_id=seed.company_id,
                draft_id=UUID(draft["draft_id"]),
                evidence_id=UUID(code_claim["evidence_id"]),
                attribute_path="supplier_identifier",
                proposed_value={"supplier_id": str(supplier), "raw_code": "BL-200"},
                verification_status="conflicting",
            )
        )
    after = client.get(url, headers=seed.employee).json()
    assert after["source_conflicts"] == ["supplier_identifier"]
    assert [candidate["product_id"] for candidate in after["candidates"]] == [str(variant.product_id)]
    assert after["candidates"][0]["variant_id"] is None
    assert [reason["kind"] for reason in after["candidates"][0]["reasons"]] == ["exact_name"]
    assert "material_details" not in draft["draft_payload"]


def test_source_file_supplier_controls_code_lookup_even_when_claim_points_to_another_supplier(
    client, db_factory, seed, storage
):
    supplier = create_supplier(db_factory, seed.company_id)
    other_supplier = create_supplier(db_factory, seed.company_id)
    with db_factory.begin() as db:
        catalog_variant(db, seed.company_id, other_supplier, "BL-100")
    job_id = upload(client, seed.employee, b"name,supplier_code\nTrail Jacket,BL-100\n", supplier)
    draft = ready_draft(client, db_factory, storage, seed.employee, job_id)
    code_claim = next(claim for claim in draft["claims"] if claim["attribute_path"] == "supplier_identifier")
    with db_factory.begin() as db:
        edited_draft = db.get(ProductDraft, UUID(draft["draft_id"]))
        edited_claim = db.get(ExtractedClaim, UUID(code_claim["claim_id"]))
        invalid_identifier = {"supplier_id": str(other_supplier), "raw_code": "BL-100"}
        edited_draft.draft_payload = {**edited_draft.draft_payload, "supplier_identifier": invalid_identifier}
        edited_claim.proposed_value = invalid_identifier

    response = client.get(
        candidates_url(job_id, draft["draft_id"]),
        headers=seed.employee,
        params={"include_exact_name": "false"},
    )
    assert response.status_code == 200, response.text
    result = response.json()
    assert result["supplier_id"] == str(supplier)
    assert result["source_conflicts"] == ["supplier_identifier"]
    assert result["candidates"] == []
