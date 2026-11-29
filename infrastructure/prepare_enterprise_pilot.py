"""Provision the first Owner of the isolated signed-in SpecSync pilot."""

import json
import os
from pathlib import Path

from specsync.db import create_db_engine, session_factory
from specsync.models import AppUser, Company, CompanyMember
from specsync.web_auth import hash_password
from sqlalchemy import select, text

DATABASE = "specsync_benchmark_enterprise_pilot"
OWNER = "specsync-local-owner"


def main():
    engine = create_db_engine()
    if (engine.url.host, engine.url.database, engine.url.username) != ("127.0.0.1", DATABASE, DATABASE):
        raise SystemExit("Use the dedicated non-admin SpecSync pilot database on loopback")
    root = Path(__file__).resolve().parents[1] / ".local" / "enterprise-pilot"
    try:
        with session_factory(engine).begin() as db:
            db.execute(text("SELECT pg_advisory_xact_lock(1545297587, 3)"))
            user = db.scalar(select(AppUser).where(AppUser.auth_subject == OWNER))
            if user is None:
                company = Company(name="SpecSync Enterprise Pilot")
                user = AppUser(
                    auth_subject=OWNER,
                    display_name="SpecSync Pilot Owner",
                    password_hash=hash_password(os.environ["SPECSYNC_PILOT_INITIAL_OWNER_PASSWORD"]),
                )
                db.add_all([company, user])
                db.flush()
                member = CompanyMember(company_id=company.company_id, user_id=user.user_id, role="owner")
                db.add(member)
            else:
                member = db.scalars(select(CompanyMember).where(CompanyMember.user_id == user.user_id)).one()
                if member.status != "active" or member.role != "owner":
                    raise SystemExit("The existing pilot operator needs an active Owner membership")
            state = {"company_id": str(member.company_id), "user_id": str(member.user_id), "username": OWNER}
        root.mkdir(parents=True, exist_ok=True)
        (root / "workspace.json").write_text(json.dumps(state, indent=2) + "\n", encoding="utf-8")
    finally:
        engine.dispose()


if __name__ == "__main__":
    main()
