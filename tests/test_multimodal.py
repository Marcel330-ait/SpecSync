from io import BytesIO
from uuid import UUID, uuid4
from zipfile import ZipFile

from openpyxl import Workbook
from PIL import Image
from reportlab.pdfgen.canvas import Canvas
from specsync import worker
from specsync.models import ExtractedClaim, SourceEvidence
from specsync.supplier_excel import InvalidSupplierWorkbook
from specsync.vision import VisionLine

API = "/api/v1"


def post(client, actor, path, status, **kwargs):
    response = client.post(
        API + path,
        headers={**actor, "Idempotency-Key": f"m2-test-{uuid4()}"},
        **kwargs,
    )
    assert response.status_code == status, response.text
    return response.json()


def get(client, actor, path, status=200):
    response = client.get(API + path, headers=actor)
    assert response.status_code == status, response.text
    return response.json()


def pdf_bytes(*pages):
    content = BytesIO()
    document = Canvas(content)
    for lines in pages:
        text = document.beginText(60, 770)
        for line in lines:
            text.textLine(line)
        document.drawText(text)
        document.showPage()
    document.save()
    return content.getvalue()


def image_bytes():
    content = BytesIO()
    Image.new("RGB", (640, 240), "white").save(content, format="PNG")
    return content.getvalue()


def drain(db_factory, storage):
    for _ in range(10):
        if not worker.run_once(db_factory, storage):
            return
    raise AssertionError("Document worker did not finish")


def upload_file(client, seed, filename, content_type, data, supplier_id=None):
    form = {"supplier_id": supplier_id} if supplier_id else {}
    return post(client, seed.employee, "/imports", 202, files={"file": (filename, data, content_type)}, data=form)


def operations(draft):
    return [
        {
            "field_path": claim["attribute_path"],
            "new_value": claim["proposed_value"],
            "source_claim_ids": [claim["claim_id"]],
        }
        for claim in draft["claims"]
        if not claim["review_only"]
    ]


class FixtureVision:
    def __init__(self, method):
        self.extraction_method = method

    def read_lines(self, image, content_type):
        assert content_type == "image/png" and image.startswith(b"\x89PNG\r\n\x1a\n")
        return (
            VisionLine(text="Name: Workshop Parka", bbox_xyxy=(0.1, 0.1, 0.8, 0.2), confidence=0.93),
            VisionLine(text="Material: 100% Wool", bbox_xyxy=(0.1, 0.25, 0.8, 0.35), confidence=0.92),
        )


def test_low_ocr_identity_and_material_need_confirmed_exact_evidence(client, seed, db_factory, storage, monkeypatch):
    supplier_id = post(client, seed.owner, "/suppliers", 201, json={"display_name": "OCR Evidence Test"})["supplier_id"]
    identifier = {"supplier_id": supplier_id, "raw_code": "RS-024"}
    existing = post(
        client,
        seed.employee,
        "/changesets",
        201,
        json={
            "change_kind": "create_product",
            "operations": [
                {"field_path": "name", "new_value": "Rain Shell"},
                {"field_path": "supplier_identifier", "new_value": identifier},
            ],
        },
    )
    existing_path = f"/changesets/{existing['change_set_id']}"
    post(client, seed.owner, existing_path + "/approve", 200)
    post(client, seed.owner, existing_path + "/publish", 200)

    class UncertainVision(FixtureVision):
        def read_lines(self, image, content_type):
            return (
                VisionLine(text="Name: Rain Shell", confidence=0.89, word_confidences=(0.98, 0.75, 0.94)),
                VisionLine(
                    text="Supplier Code: RS-024",
                    confidence=0.93,
                    bbox_xyxy=(0.1, 0.2, 0.8, 0.3),
                    word_confidences=(0.99, 0.99, 0.81),
                ),
                VisionLine(text="Color: Slate", confidence=0.97),
                VisionLine(
                    text="Material: 100% Wool",
                    confidence=0.91,
                    bbox_xyxy=(0.1, 0.5, 0.8, 0.6),
                    word_confidences=(0.98, 0.99, 0.76),
                ),
            )

    monkeypatch.setattr(worker, "configured_vision_provider", lambda: UncertainVision("ocr"))
    imported = upload_file(client, seed, "ocr-review.png", "image/png", image_bytes(), supplier_id)
    drain(db_factory, storage)
    path = f"/imports/{imported['job_id']}"
    (draft,) = get(client, seed.employee, path + "/review")["drafts"]
    assert draft["draft_payload"] == {"color_label": "Slate"}
    issues = {issue["field_path"]: issue for issue in draft["review_issues"]}
    caught = {"name", "supplier_identifier", "material_details"}
    assert set(issues) == caught
    candidates = get(client, seed.employee, f"{path}/drafts/{draft['draft_id']}/candidates")
    assert candidates["candidates"] == []
    assert set(candidates["source_conflicts"]) == caught
    claims = {claim["attribute_path"]: claim for claim in draft["claims"]}
    for field in caught:
        claim = claims[field]
        issue = issues[field]
        assert claim["review_only"] and claim["evidence_id"]
        assert claim["review_issue_ids"] == [issue["issue_id"]]
        assert issue["observations"][0]["raw_text"] == claim["raw_text"]
    assert claims["material_details"]["locator"]["ocr_value_confidence"] == 0.76

    proposed = post(
        client,
        seed.employee,
        "/changesets",
        201,
        json={
            "change_kind": "create_product",
            "draft_id": draft["draft_id"],
            "operations": [
                {
                    "field_path": claim["attribute_path"],
                    "new_value": claim["proposed_value"],
                    "source_claim_ids": [claim["claim_id"]],
                }
                for claim in claims.values()
            ],
        },
    )
    change_path = f"/changesets/{proposed['change_set_id']}"
    assert post(client, seed.owner, change_path + "/approve", 409)["code"] == "review_decisions_required"
    post(
        client,
        seed.owner,
        change_path + "/approve",
        200,
        json={
            "review_decisions": [
                {"issue_id": issue["issue_id"], "disposition": "confirm_proposed_value"} for issue in issues.values()
            ]
        },
    )
    published = post(client, seed.owner, change_path + "/publish", 200)
    result = get(client, seed.owner, f"/products/{published['product_id']}")
    assert result["name"] == "Rain Shell"
    assert result["variants"][0]["material_details"] == [{"composition_text": "100% Wool"}]
    assert result["supplier_identifiers"][0]["raw_code"] == "RS-024"


def test_pdf_generates_multiple_reviewable_drafts_and_publishes_explicit_product(client, seed, db_factory, storage):
    supplier = post(client, seed.owner, "/suppliers", 201, json={"display_name": "Document Test Mill"})
    document = pdf_bytes(
        (
            "Name: Harbor Field Jacket",
            "Supplier code: MM-410",
            "Color: Navy",
            "Material: 70% Cotton 30% Linen",
            "",
            "Name: Harbor Rain Shell",
            "Supplier code: MM-410",
            "Color: Charcoal",
        ),
        ("Name: Dock Coat", "Supplier code: MM-411"),
    )
    imported = upload_file(client, seed, "catalog.pdf", "application/pdf", document, supplier["supplier_id"])
    path = f"/imports/{imported['job_id']}"
    get(client, seed.employee, path + "/review", status=409)
    drain(db_factory, storage)
    job = get(client, seed.employee, path)
    assert job["status"] == "ready_for_review" and job["succeeded_items"] == 3
    batch = get(client, seed.employee, path + "/review")
    by_name = {draft["draft_payload"]["name"]: draft for draft in batch["drafts"]}
    assert list(by_name) == ["Harbor Field Jacket", "Harbor Rain Shell", "Dock Coat"]
    assert not batch["exceptions"]
    assert "material_details" not in by_name["Harbor Rain Shell"]["draft_payload"]
    coat_name = next(claim for claim in by_name["Dock Coat"]["claims"] if claim["attribute_path"] == "name")
    assert coat_name["locator"]["page"] == 2 and coat_name["extraction_method"] == "deterministic"
    first = by_name["Harbor Field Jacket"]
    proposal = {
        "draft_id": first["draft_id"],
        "change_kind": "create_product",
        "operations": operations(first),
    }
    change = post(client, seed.employee, "/changesets", 201, json=proposal)
    action = f"/changesets/{change['change_set_id']}"
    post(client, seed.employee, action + "/approve", 403)
    post(client, seed.owner, action + "/approve", 200)
    published = post(client, seed.owner, action + "/publish", 200)
    product = get(client, seed.owner, f"/products/{published['product_id']}")
    assert product["variants"][0]["material_details"] == [{"composition_text": "70% Cotton 30% Linen"}]
    assert product["supplier_identifiers"][0]["raw_code"] == "MM-410"
    assert len(get(client, seed.owner, "/products")["items"]) == 1
    signed = get(client, seed.employee, f"/source-files/{imported['file_id']}/download")
    original = client.get(signed["url"], headers=seed.employee)
    assert original.status_code == 200 and original.content == document


def test_image_original_survives_missing_provider_then_reprocesses(client, seed, db_factory, storage, monkeypatch):
    monkeypatch.setenv("SPECSYNC_VISION_PROVIDER", "disabled")
    imported = upload_file(client, seed, "spec.png", "image/png", image_bytes())
    job_id = UUID(imported["job_id"])
    path = f"/imports/{job_id}"
    drain(db_factory, storage)
    failed = get(client, seed.employee, path)
    assert failed["status"] == "failed" and failed["error_code"] == "vision_unavailable"

    monkeypatch.setattr(worker, "configured_vision_provider", lambda: FixtureVision("ocr"))
    assert worker.requeue_discovery(db_factory, seed.company_id, job_id)
    drain(db_factory, storage)
    batch = get(client, seed.employee, path + "/review")
    assert len(batch["drafts"]) == 1 and not batch["exceptions"]
    material = next(claim for claim in batch["drafts"][0]["claims"] if claim["attribute_path"] == "material_details")
    assert material["extraction_method"] == "ocr" and material["confidence"] == 0.92
    assert material["locator"]["bbox_xyxy"] == [0.1, 0.25, 0.8, 0.35]
    assert material["proposed_value"] == [{"composition_text": "100% Wool"}]
    assert get(client, seed.employee, path)["file_id"] == imported["file_id"]
    assert not worker.requeue_discovery(db_factory, seed.company_id, job_id)


def test_model_only_material_cannot_become_a_formal_composition(client, seed, db_factory, storage, monkeypatch):
    monkeypatch.setattr(worker, "configured_vision_provider", lambda: FixtureVision("vision_ai"))
    imported = upload_file(client, seed, "spec.png", "image/png", image_bytes())
    drain(db_factory, storage)
    batch = get(client, seed.employee, f"/imports/{imported['job_id']}/review")
    draft = batch["drafts"][0]
    assert draft["draft_payload"] == {"name": "Workshop Parka"}
    assert draft["claims"][0]["extraction_method"] == "vision_ai"

    # Simulate a preexisting model-only claim to verify the review boundary too.
    with db_factory.begin() as db:
        evidence = SourceEvidence(
            company_id=seed.company_id,
            file_id=UUID(imported["file_id"]),
            locator={"page": 1, "line": 2},
            raw_text="Material: 100% Wool",
            extraction_method="vision_ai",
        )
        db.add(evidence)
        db.flush()
        claim = ExtractedClaim(
            company_id=seed.company_id,
            draft_id=UUID(draft["draft_id"]),
            evidence_id=evidence.evidence_id,
            attribute_path="material_details",
            proposed_value=[{"composition_text": "100% Wool"}],
        )
        db.add(claim)
        db.flush()
        claim_id = str(claim.claim_id)

    proposal = {
        "change_kind": "create_product",
        "draft_id": draft["draft_id"],
        "operations": [
            *operations(draft),
            {
                "field_path": "material_details",
                "new_value": [{"composition_text": "100% Wool"}],
                "source_claim_ids": [claim_id],
            },
        ],
    }
    result = post(client, seed.employee, "/changesets", 422, json=proposal)
    assert result["code"] == "material_evidence_required"
    assert get(client, seed.owner, "/products")["items"] == []


def test_malformed_pdf_stays_downloadable_with_terminal_error(client, seed, db_factory, storage):
    document = b"This is not a readable PDF"
    imported = upload_file(client, seed, "broken.pdf", "application/pdf", document)
    drain(db_factory, storage)
    path = f"/imports/{imported['job_id']}"
    result = get(client, seed.employee, path)
    assert result["status"] == "failed" and result["error_code"] == "invalid_pdf"
    signed = get(client, seed.employee, f"/source-files/{imported['file_id']}/download")
    original = client.get(signed["url"], headers=seed.employee)
    assert original.status_code == 200 and original.content == document


def workbook_bytes(workbook):
    data = BytesIO()
    workbook.save(data)
    workbook.close()
    return data.getvalue()


def test_supplier_excel_keeps_conflicting_composition_for_explicit_approval(client, seed, db_factory, storage):
    workbook = Workbook()
    outerwear = workbook.active
    outerwear.title = "Outerwear"
    outerwear.merge_cells("A1:E1")
    outerwear["A1"] = "Supplier winter catalog"
    outerwear["A2"] = "Catalog version 2026-11"
    outerwear.merge_cells("A3:B3")
    outerwear["A3"] = "Product"
    outerwear.merge_cells("C3:E3")
    outerwear["C3"] = "Specifications"
    outerwear.append(["Product Name", "Supplier Code", "Color", "Material", "Fabric Composition"])
    outerwear.append(["Dock Coat", "00042", "Navy", "100% Cotton", "60% Cotton 40% Polyester"])
    outerwear.append(["Product Name", "Supplier Code", "Color", "Material", "Fabric Composition"])
    outerwear.append(["Rain Shell", '=CONCAT("RS-",12)', "Black", None, None])
    tops = workbook.create_sheet("上装")
    tops.append(["客户样品清单"])
    tops.append(["商品名称", "供应商货号", "颜色"])
    tops.append(["Crew Top", "00077", "White"])
    supplier = post(client, seed.owner, "/suppliers", 201, json={"display_name": "Workbook Test Mill"})
    imported = upload_file(
        client,
        seed,
        "vendor-catalog.xlsx",
        "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        workbook_bytes(workbook),
        supplier["supplier_id"],
    )
    drain(db_factory, storage)
    path = f"/imports/{imported['job_id']}"
    batch = get(client, seed.employee, path + "/review")
    drafts = {draft["draft_payload"].get("name"): draft for draft in batch["drafts"]}
    assert set(drafts) == {"Dock Coat", "Rain Shell", "Crew Top"}, batch
    coat = drafts["Dock Coat"]
    assert coat["draft_payload"]["supplier_identifier"]["raw_code"] == "00042"
    assert "material_details" not in coat["draft_payload"]
    issue = next(item for item in coat["review_issues"] if item["field_path"] == "material_details")
    options = [claim for claim in coat["claims"] if claim["review_only"]]
    assert {item["proposed_value"][0]["composition_text"] for item in options} == {
        "100% Cotton",
        "60% Cotton 40% Polyester",
    }
    assert all(issue["issue_id"] in item["review_issue_ids"] for item in options)
    assert "supplier_identifier" not in drafts["Rain Shell"]["draft_payload"]
    assert drafts["Rain Shell"]["review_issues"]
    assert get(client, seed.employee, "/products")["items"] == []

    choice = next(option for option in options if option["proposed_value"] == [{"composition_text": "100% Cotton"}])
    proposal = {
        "draft_id": coat["draft_id"],
        "change_kind": "create_product",
        "operations": [
            *operations(coat),
            {
                "field_path": "material_details",
                "new_value": choice["proposed_value"],
                "source_claim_ids": [choice["claim_id"]],
            },
        ],
    }
    change = post(client, seed.employee, "/changesets", 201, json=proposal)
    action = f"/changesets/{change['change_set_id']}"
    post(client, seed.owner, action + "/approve", 409)
    assert len(coat["review_issues"]) == 1, coat
    approval = post(
        client,
        seed.owner,
        action + "/approve",
        200,
        json={"review_decisions": [{"issue_id": issue["issue_id"], "disposition": "confirm_proposed_value"}]},
    )
    assert approval["review_decisions"][0]["issue_id"] == issue["issue_id"]
    result = post(client, seed.owner, action + "/publish", 200)
    product = get(client, seed.owner, f"/products/{result['product_id']}")
    assert product["variants"][0]["material_details"] == [{"composition_text": "100% Cotton"}]


def ruled_catalog_pdf(*, ambiguous_material=False):
    content = BytesIO()
    document = Canvas(content)
    headers = ("Product Name", "Supplier Code", "Color", "Material")
    edges = [45, 201, 320, 405, 550]
    if ambiguous_material:
        edges.insert(-1, 500)
        edges[-1] = 595
        headers += ("Material",)
    for record in (
        ("Field Jacket", "CAT-022", "Navy", "100% Cotton"),
        ("Rain Shell", "CAT-023", "Charcoal", ""),
    ):
        if ambiguous_material:
            record += ("100% Wool",)
        document.drawString(45, 760, "Supplier product catalog")
        for y in (730, 696, 662):
            document.line(edges[0], y, edges[-1], y)
        for x in edges:
            document.line(x, 730, x, 662)
        for values, baseline in ((headers, 710), (record, 676)):
            for x, text in zip(edges, values, strict=False):
                document.drawString(x + 6, baseline, text)
        document.showPage()
    document.save()
    return content.getvalue()


def test_supplier_pdf_imports_anchored_tables_on_each_page(client, seed, db_factory, storage):
    original = ruled_catalog_pdf()
    imported = upload_file(client, seed, "table-catalog.pdf", "application/pdf", original)
    drain(db_factory, storage)
    path = f"/imports/{imported['job_id']}"
    batch = get(client, seed.employee, path + "/review")
    assert not batch["exceptions"], batch
    assert [draft["draft_payload"]["name"] for draft in batch["drafts"]] == ["Field Jacket", "Rain Shell"]
    rain_shell = batch["drafts"][1]
    name = next(claim for claim in rain_shell["claims"] if claim["attribute_path"] == "name")
    assert name["locator"]["page"] == 2 and name["locator"]["bbox_xyxy"]
    assert "material_details" not in rain_shell["draft_payload"]
    source_link = get(client, seed.employee, f"/source-files/{imported['file_id']}/download")
    assert client.get(source_link["url"], headers=seed.employee).content == original


def test_pdf_uncertain_material_requires_an_explicit_leave_unknown_decision(client, seed, db_factory, storage):
    imported = upload_file(
        client, seed, "ambiguous-table.pdf", "application/pdf", ruled_catalog_pdf(ambiguous_material=True)
    )
    drain(db_factory, storage)
    batch = get(client, seed.employee, f"/imports/{imported['job_id']}/review")
    assert not batch["exceptions"], batch
    draft = batch["drafts"][0]
    assert draft["draft_payload"]["name"] == "Field Jacket"
    assert "material_details" not in draft["draft_payload"]
    issue = next(issue for issue in draft["review_issues"] if issue["field_path"] == "material_details")
    assert {observation["raw_text"] for observation in issue["observations"]} == {"100% Cotton", "100% Wool"}
    assert all(observation["locator"]["page"] == 1 for observation in issue["observations"])
    proposal = {
        "draft_id": draft["draft_id"],
        "change_kind": "create_product",
        "operations": [op for op in operations(draft) if op["field_path"] != "supplier_code"],
    }
    change = post(client, seed.employee, "/changesets", 201, json=proposal)
    action = f"/changesets/{change['change_set_id']}"
    post(client, seed.owner, action + "/approve", 409)
    post(
        client,
        seed.owner,
        action + "/approve",
        200,
        json={"review_decisions": [{"issue_id": issue["issue_id"], "disposition": "leave_unknown"}]},
    )
    result = post(client, seed.owner, action + "/publish", 200)
    assert get(client, seed.owner, f"/products/{result['product_id']}")["variants"][0]["material_details"] == []


def test_large_excel_fallback_accepts_canonical_unmerged_workbook_only(client, seed, db_factory, storage, monkeypatch):
    def complex_limit(*_args):
        raise InvalidSupplierWorkbook("supplier_workbook_limits", "Simulated complex layout budget")
        yield

    monkeypatch.setattr(worker, "supplier_excel_units", complex_limit)
    for filename, merged in (("canonical.xlsx", False), ("merged.xlsx", True), ("relocated-merge.xlsx", True)):
        workbook = Workbook()
        sheet = workbook.active
        sheet.append(["name", "supplier_code", "color_label"])
        sheet.append(["Dock Coat", "0052", "Green"])
        if merged:
            sheet.merge_cells("A2:A3")
        else:
            sheet.append(["name", "supplier_code", "color_label"])
            sheet.append(["Rain Shell", "0053", "Gray"])
        content = workbook_bytes(workbook)
        if filename == "relocated-merge.xlsx":
            relocated = BytesIO()
            with ZipFile(BytesIO(content)) as source, ZipFile(relocated, mode="w") as target:
                for part in source.namelist():
                    replacement = part.replace("xl/worksheets/sheet1.xml", "xl/worksheets/sheet1.part")
                    data = source.read(part)
                    if part in {"xl/_rels/workbook.xml.rels", "[Content_Types].xml"}:
                        data = data.replace(b"worksheets/sheet1.xml", b"worksheets/sheet1.part")
                    target.writestr(replacement, data)
            content = relocated.getvalue()
        imported = upload_file(
            client,
            seed,
            filename,
            "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
            content,
        )
        drain(db_factory, storage)
        path = f"/imports/{imported['job_id']}"
        job = get(client, seed.employee, path)
        if merged:
            assert job["status"] == "failed" and job["error_code"] == "supplier_workbook_limits"
        else:
            batch = get(client, seed.employee, path + "/review")
            assert [draft["draft_payload"]["name"] for draft in batch["drafts"]] == ["Dock Coat", "Rain Shell"]
