"""Create the isolated M2 pilot workspace and its fixed local operator."""

import json
from pathlib import Path

from specsync.db import create_db_engine, session_factory
from specsync.models import AppUser, Category, Company, CompanyMember, Supplier
from sqlalchemy import select, text

PILOT_DATABASE = "specsync_benchmark_m2_pilot"
OPERATOR_SUBJECT = "specsync-m2-local-operator"


def main() -> None:
    engine = create_db_engine()
    if engine.url.host != "127.0.0.1" or engine.url.database != PILOT_DATABASE or engine.url.username != PILOT_DATABASE:
        raise SystemExit("Use the dedicated, non-admin M2 pilot database on this machine")

    with session_factory(engine).begin() as db:
        db.execute(text("SELECT pg_advisory_xact_lock(1545297587, 2)"))
        user = db.scalar(select(AppUser).where(AppUser.auth_subject == OPERATOR_SUBJECT))
        if user is None:
            company = Company(name="SpecSync M2 Pilot")
            user = AppUser(auth_subject=OPERATOR_SUBJECT, display_name="Local operator")
            db.add_all([company, user])
            db.flush()
            member = CompanyMember(company_id=company.company_id, user_id=user.user_id, role="owner")
            supplier = Supplier(company_id=company.company_id, display_name="Synthetic pilot supplier")
            db.add_all([member, supplier, Category(company_id=company.company_id, name="Outerwear")])
        else:
            member = db.scalars(select(CompanyMember).where(CompanyMember.user_id == user.user_id)).one_or_none()
            if member is None or member.status != "active" or member.role != "owner":
                raise SystemExit("The existing pilot operator needs an active owner membership")
        state = {"company_id": str(member.company_id), "user_id": str(member.user_id)}

    directory = Path(__file__).resolve().parents[1] / ".local" / "m2-pilot"
    directory.mkdir(parents=True, exist_ok=True)
    state_file = directory / "workspace.json"
    state_file.write_text(json.dumps(state, indent=2) + "\n", encoding="utf-8")
    print(f"M2 pilot workspace is ready. Local workspace IDs are in {state_file}")


if __name__ == "__main__":
    main()
