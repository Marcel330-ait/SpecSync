"""Provision synthetic Web demo users and workbook in an isolated local database."""

import argparse
import json
from pathlib import Path
from secrets import token_urlsafe
from uuid import uuid4

from openpyxl import Workbook
from specsync.db import create_db_engine, session_factory
from specsync.models import AppUser, Category, Company, CompanyMember, Supplier
from specsync.web_auth import hash_password


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, required=True, help="New directory under the project's .local folder")
    args = parser.parse_args()
    output = args.output.resolve()
    local = Path(__file__).resolve().parents[1] / ".local"
    if not output.is_relative_to(local) or output == local:
        parser.error("Demo credentials must stay in a dedicated subdirectory of .local")
    engine = create_db_engine()
    if engine.url.host not in {"localhost", "127.0.0.1"} or not (engine.url.database or "").startswith(
        "specsync_benchmark_web_demo"
    ):
        parser.error("Use a dedicated local specsync_benchmark_web_demo database")
    output.mkdir(parents=True, exist_ok=False)
    suffix = uuid4().hex[:10]
    accounts = {
        role: {"username": f"web-demo-{role}-{suffix}", "password": token_urlsafe(24)} for role in ("employee", "owner")
    }
    factory = session_factory(engine)
    with factory.begin() as db:
        company = Company(name="Harbor Apparel Studio (Demo)")
        db.add(company)
        db.flush()
        supplier = Supplier(company_id=company.company_id, display_name="Northline Textiles (Demo)")
        category = Category(company_id=company.company_id, name="Outerwear")
        db.add_all([supplier, category])
        for role, account in accounts.items():
            user = AppUser(
                auth_subject=account["username"],
                display_name={"employee": "Casey Morgan", "owner": "Jordan Chen"}[role],
                password_hash=hash_password(account["password"]),
            )
            db.add(user)
            db.flush()
            db.add(CompanyMember(company_id=company.company_id, user_id=user.user_id, role=role))
        db.flush()
        metadata = {
            "company_id": str(company.company_id),
            "company_name": company.name,
            "supplier_id": str(supplier.supplier_id),
            "supplier_name": supplier.display_name,
            "category_id": str(category.category_id),
            **accounts,
        }
    workbook_path = output / "harbor-outerwear.xlsx"
    product_name = "Harbor Utility Jacket"
    product_code = "HBR-240"
    workbook = Workbook()
    workbook.active.title = "Outerwear"
    workbook.active.append(["name", "description", "supplier_code", "color_label", "material"])
    workbook.active.append(
        [product_name, "Relaxed field jacket with two front pockets", product_code, "Navy", "70% Cotton 30% Linen"]
    )
    workbook.save(workbook_path)
    result = {**metadata, "workbook": str(workbook_path), "product_name": product_name, "product_code": product_code}
    (output / "seed.json").write_text(json.dumps(result, indent=2), encoding="utf-8")
    print(f"Created isolated demo credentials and workbook under {output}")


if __name__ == "__main__":
    main()
