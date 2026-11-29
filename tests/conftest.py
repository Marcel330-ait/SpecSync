import os
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch
from uuid import uuid4

import pytest
from alembic import command
from alembic.config import Config
from fastapi.testclient import TestClient
from specsync.auth import issue_token
from specsync.config import settings
from specsync.db import create_db_engine, session_factory
from specsync.main import create_app
from specsync.models import AppUser, Category, Company, CompanyMember, MemberCategoryGrant
from specsync.storage import LocalObjectStore
from sqlalchemy import text
from sqlalchemy.engine import make_url

ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture(scope="session")
def test_engine():
    url = os.getenv("SPECSYNC_TEST_DATABASE_URL")
    if not url:
        pytest.fail("Set SPECSYNC_TEST_DATABASE_URL to a dedicated PostgreSQL test database")
    database = make_url(url).database or ""
    if not database.endswith("_test"):
        pytest.fail("The dedicated test database name must end in _test")
    with patch.dict(os.environ, {"DATABASE_URL": url}):
        command.upgrade(Config(str(ROOT / "alembic.ini")), "head")
    engine = create_db_engine(url)
    try:
        yield engine
    finally:
        engine.dispose()


@pytest.fixture
def db_factory(test_engine):
    with test_engine.begin() as connection:
        connection.execute(text("TRUNCATE companies, app_users CASCADE"))
    return session_factory(test_engine)


@pytest.fixture
def storage(tmp_path, monkeypatch):
    root = tmp_path / "originals"
    monkeypatch.setattr(settings, "storage_dir", root)
    return LocalObjectStore(root)


@pytest.fixture
def seed(db_factory, monkeypatch):
    monkeypatch.setenv("SPECSYNC_JWT_SECRET", "test-only-0123456789-0123456789-0123456789")
    subjects = {profile: f"{profile}-{uuid4()}" for profile in ("owner", "employee", "manager", "other")}
    with db_factory.begin() as db:
        company = Company(name="Test Company")
        other_company = Company(name="Second Company")
        db.add_all([company, other_company])
        db.flush()
        users = {profile: AppUser(auth_subject=subject, display_name=profile) for profile, subject in subjects.items()}
        db.add_all(users.values())
        db.flush()
        for profile, user in users.items():
            tenant = other_company if profile == "other" else company
            db.add(
                CompanyMember(
                    company_id=tenant.company_id, user_id=user.user_id, role="owner" if profile == "other" else profile
                )
            )
        category = Category(company_id=company.company_id, name="Outerwear")
        db.add(category)
        db.flush()
        db.add(
            MemberCategoryGrant(
                company_id=company.company_id,
                user_id=users["manager"].user_id,
                category_id=category.category_id,
                granted_by=users["owner"].user_id,
                can_publish=True,
            )
        )
    headers = {
        profile: {
            "Authorization": "Bearer "
            + issue_token(subject, other_company.company_id if profile == "other" else company.company_id)
        }
        for profile, subject in subjects.items()
    }
    return SimpleNamespace(
        company_id=company.company_id,
        other_company_id=other_company.company_id,
        owner_id=users["owner"].user_id,
        employee_id=users["employee"].user_id,
        manager_id=users["manager"].user_id,
        other_owner_id=users["other"].user_id,
        category_id=category.category_id,
        **headers,
    )


@pytest.fixture
def client(db_factory, seed, storage):
    with TestClient(create_app(db_factory)) as client:
        yield client
