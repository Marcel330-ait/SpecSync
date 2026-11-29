"""Measure apparel extraction and advisory matching through the API and real worker."""

import argparse
import json
import os
import secrets
from collections import Counter
from datetime import UTC, datetime
from pathlib import Path
from time import perf_counter, sleep
from uuid import uuid4

import reportlab
from alembic import command
from alembic.config import Config
from fastapi.testclient import TestClient
from openpyxl import Workbook
from PIL import Image, ImageDraw, ImageFont
from reportlab.lib.utils import ImageReader
from reportlab.pdfgen.canvas import Canvas
from specsync import worker
from specsync.auth import issue_token
from specsync.catalog import normalize_supplier_code
from specsync.config import configured_vision_provider, settings
from specsync.db import create_db_engine, session_factory
from specsync.main import create_app
from specsync.models import AppUser, Company, CompanyMember, Product, ProductVariant, Supplier, SupplierIdentifier
from specsync.storage import LocalObjectStore
from specsync.vision import TesseractVisionProvider
from sqlalchemy import select, text
from sqlalchemy.engine import make_url

ROOT = Path(__file__).resolve().parents[1]
FONT = Path(reportlab.__file__).resolve().parent / "fonts" / "Vera.ttf"
API = "/api/v1"
READY = {"ready_for_review", "failed", "cancelled"}
FIELDS = {"name", "description", "supplier_code", "color_label", "material_details"}


def record(sequence, *, fields, candidates=(), source_conflicts=(), review=False, item_locator=None):
    return {
        "sequence": sequence,
        "fields": fields,
        "candidates": list(candidates),
        "source_conflicts": list(source_conflicts),
        "review": review,
        "item_locator": item_locator,
    }


def fixture(case_id, filename, *records, repeat=False):
    return {"id": case_id, "file": filename, "records": list(records), "repeat": repeat}


def xlsx_fixture(path, rows):
    workbook = Workbook()
    for row in rows:
        workbook.active.append(row)
    workbook.save(path)
    workbook.close()


def image_fixture(lines):
    image = Image.new("RGB", (1350, max(335, 108 + 54 * len(lines))), "#fbfaf4")
    draw = ImageDraw.Draw(image)
    font = ImageFont.truetype(str(FONT), 39)
    for index, line in enumerate(lines):
        draw.text((90, 36 + index * 54), line, font=font, fill="#141512")
    return image


def write_handwriting_fixture(path):
    strokes = (
        (((1, 1), (0, 37)), ((19, 2), (18, 36)), ((0, 18), (20, 18))),
        (((1, 2), (20, 35)), ((20, 1), (0, 36))),
        (((1, 20), (17, 17)),),
        (((0, 4), (16, 0), (21, 7), (13, 17), (22, 25), (17, 35), (1, 36)),),
        (((7, 0), (0, 9), (1, 28), (8, 36), (18, 33), (23, 20), (20, 5), (7, 0)),),
        (((0, 4), (23, 1), (15, 16), (8, 35)),),
    )
    with image_fixture(["Name: Hand Mark Coat", "Supplier Code:", "Color: Olive"]) as image:
        draw = ImageDraw.Draw(image)
        for index, glyph in enumerate(strokes):
            for stroke in glyph:
                points = [(425 + index * 32 + x, 92 + index % 3 + y) for x, y in stroke]
                draw.line(points, fill="#1d3154", width=4, joint="curve")
        image.save(path, quality=94)


def create_fixtures(directory):
    full_header = ["name", "supplier_code", "color_label", "material"]
    xlsx_fixture(directory / "canonical.xlsx", [full_header, ["Dock Overshirt", "SH-100", "Stone", "100% Linen"]])
    workbook = Workbook()
    sheet = workbook.active
    sheet["A1"] = "Synthetic wholesale assortment"
    sheet.merge_cells("A1:D1")
    sheet["A2"] = "Product Name"
    sheet.merge_cells("A2:A3")
    sheet["B2"] = "Supplier"
    sheet.merge_cells("B2:C2")
    sheet["D2"] = "Fabric Composition"
    sheet.merge_cells("D2:D3")
    sheet["B3"] = "Code"
    sheet["C3"] = "Color"
    sheet.append(["Harbor Shell", "MG-003", "Slate", "60% Cotton / 40% Nylon"])
    sheet.append([None, "MG-004", "Cream", None])
    sheet.merge_cells("A4:A5")
    workbook.save(directory / "merged.xlsx")
    workbook.close()

    table_pdf = Canvas(str(directory / "supplier.pdf"))
    edges = [45, 222, 345, 435, 550]
    for y in (730, 696, 662):
        table_pdf.line(edges[0], y, edges[-1], y)
    for x in edges:
        table_pdf.line(x, 730, x, 662)
    for values, baseline in (
        (("Product Name", "Supplier Code", "Color", "Material"), 710),
        (("Field Jacket", "PDF-010", "Navy", "100% Cotton"), 676),
    ):
        for x, label in zip(edges, values, strict=False):
            table_pdf.drawString(x + 6, baseline, label)
    table_pdf.save()

    scan = Canvas(str(directory / "scan.pdf"), pagesize=(540, 250))
    with image_fixture(["Name: Studio Vest", "Supplier Code: SC-011", "Color: Ash", "Material: 100% Cotton"]) as image:
        scan.drawImage(ImageReader(image), 0, 12, width=540, height=image.height * 0.4)
    scan.save()

    with image_fixture(
        [
            "Name: Photo Parka",
            "Supplier Code: PX-431",
            "Color: Sage",
            "Material: 100% Cotton",
            "",
            "Name: Photo Anorak",
            "Supplier Code: PX-432",
            "Color: Red",
            "Material: 100% Nylon",
        ]
    ) as image:
        image.save(directory / "products-photo.jpg", quality=94)
    write_handwriting_fixture(directory / "simulated-handwriting.jpg")
    xlsx_fixture(directory / "missing-material.xlsx", [full_header, ["Mystery Coat", "MM-021", "Ivory", None]])
    xlsx_fixture(directory / "same-code.xlsx", [full_header, ["Canvas Shell", "CL-042", "Navy", "100% Cotton"]])
    xlsx_fixture(
        directory / "conflicting.xlsx",
        [
            ["Name", "Supplier Code", "Material", "Fabric Composition"],
            ["Canvas Shell", "CL-042", "100% Cotton", "100% Polyester"],
        ],
    )

    catalog = [
        {
            "ref": "linen",
            "name": "Dock Overshirt",
            "supplier_code": "SH-100",
            "color_label": "Stone",
            "material": "100% Linen",
        },
        {
            "ref": "cotton",
            "name": "Canvas Shell",
            "supplier_code": "CL-042",
            "color_label": "Navy",
            "material": "100% Cotton",
        },
        {
            "ref": "polyester",
            "name": "Lined Canvas Shell",
            "supplier_code": "CL-042",
            "color_label": "Black",
            "material": "100% Polyester",
        },
    ]

    def values(name, supplier_code, color_label, material_details):
        return {
            "name": name,
            "supplier_code": supplier_code,
            "color_label": color_label,
            "material_details": material_details,
        }

    return {
        "catalog": catalog,
        "cases": [
            fixture(
                "canonical_excel",
                "canonical.xlsx",
                record(1, fields=values("Dock Overshirt", "SH-100", "Stone", "100% Linen"), candidates=["linen"]),
            ),
            fixture(
                "merged_excel",
                "merged.xlsx",
                record(
                    1,
                    fields=values("Harbor Shell", "MG-003", "Slate", "60% Cotton / 40% Nylon"),
                    review=True,
                    item_locator='sheet="Sheet";row=4',
                ),
                record(
                    2, fields=values(None, "MG-004", "Cream", None), review=True, item_locator='sheet="Sheet";row=5'
                ),
            ),
            fixture(
                "supplier_pdf",
                "supplier.pdf",
                record(1, fields=values("Field Jacket", "PDF-010", "Navy", "100% Cotton")),
            ),
            fixture("scanned_pdf", "scan.pdf", record(1, fields=values("Studio Vest", "SC-011", "Ash", "100% Cotton"))),
            fixture(
                "multi_product_photo",
                "products-photo.jpg",
                record(1, fields=values("Photo Parka", "PX-431", "Sage", "100% Cotton")),
                record(2, fields=values("Photo Anorak", "PX-432", "Red", "100% Nylon")),
            ),
            fixture(
                "simulated_handwritten_article",
                "simulated-handwriting.jpg",
                record(1, fields=values("Hand Mark Coat", "HX-307", "Olive", None), review=True),
            ),
            fixture(
                "missing_composition",
                "missing-material.xlsx",
                record(1, fields=values("Mystery Coat", "MM-021", "Ivory", None)),
            ),
            fixture(
                "same_code_different_fabrics",
                "same-code.xlsx",
                record(
                    1,
                    fields=values("Canvas Shell", "CL-042", "Navy", "100% Cotton"),
                    candidates=["cotton", "polyester"],
                    review=True,
                ),
            ),
            fixture(
                "repeated_conflicting_sources",
                "conflicting.xlsx",
                record(
                    1,
                    fields={"name": "Canvas Shell", "supplier_code": "CL-042", "material_details": None},
                    candidates=["cotton", "polyester"],
                    source_conflicts=["material_details"],
                    review=True,
                ),
                repeat=True,
            ),
        ],
    }


def write_scanned_table(pdf_path, jpeg_path):
    columns = (35, 570, 960, 1200, 1600, 2120)
    boundaries = (105, 220, 345, 470)
    with Image.new("RGB", (2150, 514), "#fbfbf7") as image:
        draw = ImageDraw.Draw(image)
        font = ImageFont.truetype(str(FONT), 38)
        draw.text((42, 23), "Synthetic apparel assortment", font=font, fill="#171814")
        for y in boundaries:
            draw.line((columns[0], y, columns[-1], y), fill="#232422", width=5)
        for x in columns:
            draw.line((x, boundaries[0], x, boundaries[-1]), fill="#232422", width=5)
        cells = (
            ("Product Name", "Supplier Code", "Color", "Material", "Description"),
            ("Ridge Utility Shell", "GT-214", "Navy", "100% Cotton", "Water resistant shell"),
            ("Loft Canvas Jacket", "GT-215", "Sand", "100% Linen", "Two patch pockets"),
        )
        for top, row in zip(boundaries, cells, strict=False):
            for left, value in zip(columns, row, strict=False):
                draw.text((left + 22, top + 30), value, font=font, fill="#171814")
        image.save(jpeg_path, quality=94)
        page = Canvas(str(pdf_path), pagesize=(790, 210))
        page.drawImage(ImageReader(image), 5, 10, width=780, height=780 * image.height / image.width)
        page.save()


def create_pilot_fixtures(directory):
    write_scanned_table(directory / "complex-scanned-table.pdf", directory / "complex-scanned-table.jpg")
    mixed = Canvas(str(directory / "mixed-text-image.pdf"), pagesize=(600, 390))
    mixed.setFont("Helvetica", 16)
    mixed.drawString(74, 332, "Name: Mixed Media Jacket")
    mixed.drawString(74, 302, "Description: Cropped pocket detail")
    with image_fixture(["Supplier Code: BR-217", "Color: Navy", "Material: 100% Cotton"]) as image:
        mixed.drawImage(ImageReader(image), 35, 110, width=530, height=530 * image.height / image.width)
    mixed.save()
    write_handwriting_fixture(directory / "simulated-handwriting.jpg")

    scanned_records = (
        record(
            1,
            fields={
                "name": "Ridge Utility Shell",
                "supplier_code": "GT-214",
                "color_label": "Navy",
                "material_details": "100% Cotton",
                "description": "Water resistant shell",
            },
            review=True,
        ),
        record(
            2,
            fields={
                "name": "Loft Canvas Jacket",
                "supplier_code": "GT-215",
                "color_label": "Sand",
                "material_details": "100% Linen",
                "description": "Two patch pockets",
            },
            review=True,
        ),
    )
    return {
        "catalog": [],
        "cases": [
            fixture("complex-scanned-table", "complex-scanned-table.pdf", *scanned_records),
            fixture("complex-scanned-image", "complex-scanned-table.jpg", *scanned_records),
            fixture(
                "mixed-text-image",
                "mixed-text-image.pdf",
                record(
                    1,
                    fields={
                        "name": "Mixed Media Jacket",
                        "description": "Cropped pocket detail",
                        "supplier_code": "BR-217",
                        "color_label": "Navy",
                        "material_details": "100% Cotton",
                    },
                    review=True,
                ),
            ),
            fixture(
                "simulated-handwriting",
                "simulated-handwriting.jpg",
                record(
                    1,
                    fields={
                        "name": "Hand Mark Coat",
                        "supplier_code": "HX-307",
                        "color_label": "Olive",
                        "material_details": None,
                    },
                    review=True,
                ),
            ),
        ],
    }


def read_manifest(path, source_root):
    manifest = json.loads(path.read_text(encoding="utf-8"))
    references = {entry["ref"] for entry in manifest.get("catalog", [])}
    ids = set()
    for case in manifest["cases"]:
        if case["id"] in ids:
            raise ValueError("Case identifiers must be unique")
        ids.add(case["id"])
        relative = Path(case["file"])
        resolved = (source_root / relative).resolve(strict=True)
        if relative.is_absolute() or not resolved.is_relative_to(source_root) or not resolved.is_file():
            raise ValueError("Each case must refer to a file inside its authorized local source root")
        positions = set()
        for entry in case["records"]:
            if type(entry["sequence"]) is not int or entry["sequence"] < 1 or entry["sequence"] in positions:
                raise ValueError("Ground-truth source positions must be unique positive integers per file")
            positions.add(entry["sequence"])
            if entry["fields"].keys() - FIELDS:
                raise ValueError("Manifest contains an unsupported truth field")
            if set(entry.get("candidates", [])) - references:
                raise ValueError("Expected candidate refers to a missing reference catalog record")
    return manifest


def require(response, status):
    if response.status_code != status:
        error = response.json().get("code", "unknown")
        raise RuntimeError(f"Expected HTTP {status}, received {response.status_code} ({error})")
    return response.json()


def prepare_catalog(factory, catalog):
    subject = f"apparel-evaluation:{uuid4()}"
    references = {}
    with factory.begin() as db:
        company = Company(name=f"Isolated apparel evaluation {uuid4()}")
        employee = AppUser(auth_subject=subject, display_name="Evaluation employee")
        db.add_all([company, employee])
        db.flush()
        db.add(CompanyMember(company_id=company.company_id, user_id=employee.user_id, role="employee"))
        supplier = Supplier(company_id=company.company_id, display_name="Evaluation supplier")
        db.add(supplier)
        db.flush()
        for entry in catalog:
            product = Product(company_id=company.company_id, name=entry["name"])
            db.add(product)
            db.flush()
            variant = ProductVariant(
                company_id=company.company_id,
                product_id=product.product_id,
                color_label=entry.get("color_label"),
                material_details=[{"composition_text": entry["material"]}] if entry.get("material") else [],
            )
            db.add(variant)
            db.flush()
            db.add(
                SupplierIdentifier(
                    company_id=company.company_id,
                    supplier_id=supplier.supplier_id,
                    product_id=product.product_id,
                    variant_id=variant.variant_id,
                    raw_code=entry["supplier_code"],
                    normalized_code=normalize_supplier_code(entry["supplier_code"]),
                    verification_status="verified",
                )
            )
            references[str(variant.variant_id)] = entry["ref"]
        return company.company_id, subject, supplier.supplier_id, references


def send_original(client, auth, supplier_id, source, key):
    with source.open("rb") as file:
        return require(
            client.post(
                f"{API}/imports",
                headers={**auth, "Idempotency-Key": key},
                files={"file": (source.name, file)},
                data={"supplier_id": str(supplier_id)},
            ),
            202,
        )


def review_job(client, auth, factory, storage, job_id):
    path = f"{API}/imports/{job_id}"
    deadline = perf_counter() + 120
    while perf_counter() < deadline:
        status = require(client.get(path, headers=auth), 200)
        if status["status"] in READY:
            break
        if not worker.run_once(factory, storage):
            sleep(0.15)
    else:
        raise RuntimeError("Evaluation job did not reach a terminal state")
    if status["status"] != "ready_for_review":
        return status, {}, {}
    drafts, exceptions = {}, {}
    cursor = None
    while True:
        params = {"limit": 100}
        if cursor:
            params["cursor"] = cursor
        page = require(client.get(f"{path}/review", headers=auth, params=params), 200)
        for row in page["drafts"]:
            claim_cursor = row["next_claim_cursor"]
            while claim_cursor:
                claims = require(
                    client.get(
                        f"{path}/drafts/{row['draft_id']}",
                        headers=auth,
                        params={"claim_cursor": claim_cursor, "claim_limit": 200},
                    ),
                    200,
                )
                row["claims"].extend(claims["claims"])
                claim_cursor = claims["next_claim_cursor"]
            drafts[row["sequence"]] = row
        exceptions.update((row["sequence"], row) for row in page["exceptions"])
        cursor = page["next_cursor"]
        if not cursor:
            return status, drafts, exceptions


def actual_value(payload, field):
    if field == "supplier_code":
        return payload.get("supplier_identifier", {}).get("raw_code") or payload.get("supplier_code")
    if field == "material_details":
        details = payload.get(field)
        return details[0].get("composition_text") if details else None
    return payload.get(field)


def measure_case(case, status, drafts, exceptions, client, auth, references):
    counts = Counter(
        drafts=len(drafts),
        failed_items=len(exceptions),
        expected_records=len(case["records"]),
        mandatory_human_review=len(drafts),
        processing_failures=int(status["status"] != "ready_for_review"),
    )
    drafts_by_locator = {row["item_locator"]: row for row in drafts.values()}
    exceptions_by_locator = {row["item_locator"]: row for row in exceptions.values()}
    paired_drafts = set()
    results = []
    for expected in case["records"]:
        position = expected["sequence"]
        locator = expected.get("item_locator")
        draft = drafts_by_locator.get(locator) if locator is not None else drafts.get(position)
        exception = exceptions_by_locator.get(locator) if locator is not None else exceptions.get(position)
        if draft:
            paired_drafts.add(draft["draft_id"])
        counts["missing_drafts"] += draft is None
        observed = draft["draft_payload"] if draft else {}
        field_results = {}
        for field, truth in expected["fields"].items():
            actual = actual_value(observed, field)
            if truth is None:
                if draft is not None:
                    counts["expected_absences_checked"] += 1
                    counts["unexpected_assertions"] += actual is not None
                    if field == "material_details":
                        counts["checked_material_absences"] += 1
                        counts["unexpected_material_assertions"] += actual is not None
                    field_results[field] = "absent" if actual is None else "unexpected"
                continue
            result = "exact" if actual == truth else "missing" if actual is None else "incorrect"
            counts["known_fields"] += 1
            counts[f"{result}_fields"] += 1
            if (
                result == "missing"
                and draft
                and any(
                    claim["review_only"]
                    and actual_value({claim["attribute_path"]: claim["proposed_value"]}, field) == truth
                    for claim in draft["claims"]
                )
            ):
                counts["review_only_exact_fields"] += 1
                result = "review_only_exact"
            field_results[field] = result

        expected_refs = set(expected.get("candidates", []))
        candidate_refs = set()
        returned_candidates = unmapped_candidates = 0
        source_conflicts = set()
        flagged = bool(exception)
        conflict_count = 0
        if draft:
            matches = require(
                client.get(f"{API}/imports/{status['job_id']}/drafts/{draft['draft_id']}/candidates", headers=auth),
                200,
            )
            returned_candidates = len(matches["candidates"])
            for candidate in matches["candidates"]:
                reference = references.get(candidate["variant_id"])
                if reference is None:
                    unmapped_candidates += 1
                else:
                    candidate_refs.add(reference)
            source_conflicts = set(matches["source_conflicts"])
            conflict_count = sum(len(candidate["conflicts"]) for candidate in matches["candidates"])
            flagged = bool(draft["review_issues"] or matches["ambiguous"] or source_conflicts or conflict_count)
            for claim in draft["claims"]:
                counts["claims"] += 1
                counts["claims_with_source"] += bool(claim["evidence_id"] and claim["locator"] and claim["raw_text"])
        counts["missed_expected_candidates"] += len(expected_refs - candidate_refs)
        counts["incorrect_candidates"] += len(candidate_refs - expected_refs) + unmapped_candidates
        counts["returned_candidates"] += returned_candidates
        counts["candidate_conflicts"] += conflict_count
        counts["missed_source_conflicts"] += len(set(expected.get("source_conflicts", [])) - source_conflicts)
        counts["flagged_for_review"] += flagged
        counts["expected_review_flags"] += bool(expected.get("review"))
        counts["missed_expected_review_flags"] += bool(expected.get("review")) and not flagged
        results.append(
            {
                "sequence": position,
                "field_results": field_results,
                "review_flagged": flagged,
                "candidates": sorted(candidate_refs),
                "unmapped_candidates": unmapped_candidates,
                "source_conflicts": sorted(source_conflicts),
                "candidate_conflicts": conflict_count,
            }
        )
    counts["unexpected_drafts"] = len(drafts) - len(paired_drafts)
    return {
        "id": case["id"],
        "status": status["status"],
        "error_code": status["error_code"],
        "metrics": dict(counts),
        "records": results,
    }


def catalog_state(factory, company_id):
    with factory() as db:
        statements = (
            select(Product.product_id, Product.revision, Product.deleted_at)
            .where(Product.company_id == company_id)
            .order_by(Product.product_id),
            select(ProductVariant.variant_id, ProductVariant.revision, ProductVariant.material_details)
            .where(ProductVariant.company_id == company_id)
            .order_by(ProductVariant.variant_id),
            select(SupplierIdentifier.identifier_id, SupplierIdentifier.raw_code, SupplierIdentifier.variant_id)
            .where(SupplierIdentifier.company_id == company_id)
            .order_by(SupplierIdentifier.identifier_id),
        )
        return tuple(db.execute(statement).all() for statement in statements)


def evaluate(factory, storage, manifest, sources):
    company_id, subject, supplier_id, references = prepare_catalog(factory, manifest.get("catalog", []))
    auth = {"Authorization": f"Bearer {issue_token(subject, company_id)}"}
    before = catalog_state(factory, company_id)
    rows = []
    with TestClient(create_app(factory)) as client:
        for case in manifest["cases"]:
            source = (sources / case["file"]).resolve(strict=True)
            key = str(uuid4())
            uploaded = send_original(client, auth, supplier_id, source, key)
            status, drafts, exceptions = review_job(client, auth, factory, storage, uploaded["job_id"])
            result = measure_case(case, status, drafts, exceptions, client, auth, references)
            if case.get("repeat"):
                replay = send_original(client, auth, supplier_id, source, key)
                repeated = send_original(client, auth, supplier_id, source, str(uuid4()))
                _, repeated_drafts, _ = review_job(client, auth, factory, storage, repeated["job_id"])
                result["replay_kept_original_job"] = replay == uploaded
                result["new_key_kept_separate_job"] = repeated["job_id"] != uploaded["job_id"]
                result["duplicate_source_same_draft_values"] = {
                    seq: draft["draft_payload"] for seq, draft in repeated_drafts.items()
                } == {seq: draft["draft_payload"] for seq, draft in drafts.items()}
            receipt = require(
                client.get(f"{API}/source-files/{uploaded['file_id']}/download", headers=auth),
                200,
            )
            original = client.get(receipt["url"], headers=auth)
            result["original_matches"] = original.status_code == 200 and original.content == source.read_bytes()
            rows.append(result)

    aggregate = Counter()
    for row in rows:
        aggregate.update(row["metrics"])
    totals = dict(aggregate)
    known = aggregate["known_fields"]
    totals["field_accuracy"] = aggregate["exact_fields"] / known if known else None
    totals["field_missing_rate"] = aggregate["missing_fields"] / known if known else None
    totals["incorrect_match_rate"] = (
        aggregate["incorrect_candidates"] / aggregate["returned_candidates"]
        if aggregate["returned_candidates"]
        else None
    )
    totals["unchanged_reference_catalog"] = before == catalog_state(factory, company_id)
    totals["originals_byte_identical"] = sum(row["original_matches"] for row in rows)
    return {"metrics": totals, "cases": rows}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--corpus", choices=("standard", "pilot"), default="standard", help="Synthetic fixture set")
    parser.add_argument("--manifest", type=Path, help="Optional local JSON manifest of authorized cases")
    parser.add_argument("--source-root", type=Path, help="Directory containing authorized input files")
    arguments = parser.parse_args()
    if bool(arguments.manifest) != bool(arguments.source_root):
        parser.error("--manifest and --source-root must be supplied together")
    if arguments.manifest and arguments.corpus != "standard":
        parser.error("A real manifest already specifies its own corpus")

    database_url = os.getenv("SPECSYNC_EVAL_DATABASE_URL", "")
    if not database_url:
        parser.error("Set SPECSYNC_EVAL_DATABASE_URL for the dedicated local evaluation database")
    url = make_url(database_url)
    if (
        not url.database
        or not url.database.endswith("_eval")
        or url.host not in {"localhost", "127.0.0.1", "::1"}
        or url.username != url.database
    ):
        parser.error("Evaluation needs a dedicated loopback PostgreSQL database named *_eval with a matching role")
    if os.getenv("SPECSYNC_VISION_PROVIDER", "auto").lower() not in {"auto", "tesseract"}:
        parser.error("Evaluation supports only the local Tesseract provider")

    output = arguments.output.resolve()
    output.mkdir(parents=True, exist_ok=False)
    settings.storage_dir = output / "storage"
    os.environ.update(DATABASE_URL=database_url, SPECSYNC_JWT_SECRET=secrets.token_urlsafe(40))
    provider = configured_vision_provider()
    if not isinstance(provider, TesseractVisionProvider):
        parser.error("No local Tesseract installation or command is configured")
    engine = create_db_engine(database_url)
    try:
        with engine.connect() as connection:
            role = connection.execute(
                text(
                    "SELECT current_database(), rolname, rolsuper, rolcreatedb, rolcreaterole "
                    "FROM pg_roles WHERE rolname = current_user"
                )
            ).one()
            if role[:2] != (url.database, url.database) or any(role[2:]):
                raise RuntimeError("The evaluation role must have no cluster-level privileges")
            postgres_version = connection.exec_driver_sql("show server_version").scalar_one()
        command.upgrade(Config(str(ROOT / "alembic.ini")), "head")
        if arguments.manifest:
            sources = arguments.source_root.resolve(strict=True)
            manifest = read_manifest(arguments.manifest, sources)
        else:
            sources = output / "fixtures"
            sources.mkdir()
            manifest = create_pilot_fixtures(sources) if arguments.corpus == "pilot" else create_fixtures(sources)
            (output / "manifest.json").write_text(json.dumps(manifest, indent=2) + "\n", encoding="utf-8")

        start = perf_counter()
        report = evaluate(session_factory(engine), LocalObjectStore(settings.storage_dir), manifest, sources)
        report.update(
            generated_at=datetime.now(UTC).isoformat(),
            postgres_version=postgres_version,
            vision="local_tesseract",
            corpus="authorized_manifest"
            if arguments.manifest
            else ("synthetic_pilot" if arguments.corpus == "pilot" else "synthetic"),
            wall_seconds=round(perf_counter() - start, 2),
        )
        (output / "results.json").write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
        print(json.dumps(report["metrics"], indent=2))
    finally:
        engine.dispose()


if __name__ == "__main__":
    main()
