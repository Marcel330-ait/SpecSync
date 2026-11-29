"""Local-only pilot sessions and their normal authorization boundaries."""

from uuid import uuid4

import pytest
from fastapi.testclient import TestClient
from specsync.main import create_app
from specsync.models import AppUser, CompanyMember, Product
from sqlalchemy import func, select

ORIGIN = "http://127.0.0.1:4173"
PATH = "/api/v1/auth/local-session"
MINT_HEADERS = {"Origin": ORIGIN, "X-SpecSync-Local-Pilot": "1", "Sec-Fetch-Site": "same-origin"}


@pytest.fixture
def local_client(db_factory, seed, storage, monkeypatch):
    monkeypatch.delenv("SPECSYNC_LOCAL_PILOT", raising=False)
    with TestClient(create_app(db_factory), base_url=ORIGIN, client=("127.0.0.1", 55331)) as client:
        yield client


def configure(monkeypatch, seed):
    monkeypatch.setenv("SPECSYNC_LOCAL_PILOT", "1")
    monkeypatch.setenv("SPECSYNC_LOCAL_PILOT_COMPANY_ID", str(seed.company_id))
    monkeypatch.setenv("SPECSYNC_LOCAL_PILOT_USER_ID", str(seed.employee_id))
    monkeypatch.setenv("SPECSYNC_LOCAL_PILOT_ORIGIN", ORIGIN)


def error(response, status, code):
    assert response.status_code == status, response.text
    assert response.json()["code"] == code


def test_opt_in_leaves_standard_auth_and_active_roles_unchanged(local_client, db_factory, seed, monkeypatch):
    error(local_client.post(PATH, headers=MINT_HEADERS), 404, "local_pilot_disabled")
    error(local_client.get("/api/v1/me"), 401, "authentication_required")
    assert local_client.get("/api/v1/me", headers=seed.owner).json()["role"] == "owner"

    configure(monkeypatch, seed)
    response = local_client.post(PATH, headers=MINT_HEADERS)
    assert response.status_code == 200, response.text
    assert response.headers["Cache-Control"] == "no-store"
    session = response.json()
    assert session["token_type"] == "bearer" and session["expires_in"] == 1800
    token = {"Authorization": f"Bearer {session['access_token']}"}
    assert local_client.get("/api/v1/me", headers=token).json() == {
        "company_id": str(seed.company_id),
        "company_name": "Test Company",
        "user_id": str(seed.employee_id),
        "display_name": "employee",
        "role": "employee",
    }
    change = local_client.post(
        "/api/v1/changesets",
        headers={**token, "Idempotency-Key": str(uuid4())},
        json={
            "change_kind": "create_product",
            "operations": [{"field_path": "name", "new_value": "Synthetic pilot proposal"}],
        },
    )
    assert change.status_code == 201, change.text
    approval = local_client.post(
        f"/api/v1/changesets/{change.json()['change_set_id']}/approve",
        headers={**token, "Idempotency-Key": str(uuid4())},
    )
    error(approval, 403, "publish_forbidden")
    with db_factory() as db:
        assert db.scalar(select(func.count()).select_from(Product)) == 0
        assert db.get(AppUser, seed.employee_id).password_hash is None

    monkeypatch.delenv("SPECSYNC_LOCAL_PILOT")
    error(local_client.get("/api/v1/me", headers=token), 401, "invalid_token")
    assert local_client.get("/api/v1/me", headers=seed.owner).status_code == 200


def test_origin_host_socket_and_proxy_headers_are_enforced_on_issuance_and_use(
    local_client, db_factory, seed, monkeypatch
):
    configure(monkeypatch, seed)
    response = local_client.post(PATH, headers=MINT_HEADERS)
    assert response.status_code == 200, response.text
    token = {"Authorization": f"Bearer {response.json()['access_token']}"}

    for headers in (
        {"X-SpecSync-Local-Pilot": "1"},
        {"Origin": ORIGIN},
        {**MINT_HEADERS, "Origin": "http://127.0.0.1:4174"},
        {**MINT_HEADERS, "Origin": "null"},
        {**MINT_HEADERS, "Host": "attacker.example"},
        {**MINT_HEADERS, "Sec-Fetch-Site": "cross-site"},
        {**MINT_HEADERS, "Forwarded": "for=127.0.0.1"},
        {**MINT_HEADERS, "X-Forwarded-For": "127.0.0.1"},
        {**MINT_HEADERS, "X-Real-IP": "127.0.0.1"},
    ):
        error(local_client.post(PATH, headers=headers), 403, "local_pilot_forbidden")

    duplicate_origin = [*MINT_HEADERS.items(), ("Origin", ORIGIN)]
    error(local_client.post(PATH, headers=duplicate_origin), 403, "local_pilot_forbidden")
    error(
        local_client.get("/api/v1/me", headers={**token, "Origin": "https://attacker.example"}),
        403,
        "local_pilot_forbidden",
    )
    error(
        local_client.get("/api/v1/me", headers={**token, "X-Forwarded-Host": "127.0.0.1:4173"}),
        403,
        "local_pilot_forbidden",
    )
    foreign = ("192.0.2.14", 55331)
    with TestClient(create_app(db_factory), base_url=ORIGIN, client=foreign) as another_client:
        error(another_client.post(PATH, headers=MINT_HEADERS), 403, "local_pilot_forbidden")
        error(
            another_client.post(PATH, headers={**MINT_HEADERS, "X-Forwarded-For": "127.0.0.1"}),
            403,
            "local_pilot_forbidden",
        )
        error(another_client.get("/api/v1/me", headers=token), 403, "local_pilot_forbidden")
        assert another_client.get("/api/v1/me", headers=seed.owner).status_code == 200

    with TestClient(
        create_app(db_factory), base_url="http://192.0.2.14:4173", client=("127.0.0.1", 55331)
    ) as nonlocal_destination:
        blocked = nonlocal_destination.post(PATH, headers={**MINT_HEADERS, "Host": "127.0.0.1:4173"})
        error(blocked, 403, "local_pilot_forbidden")

    preflight = local_client.options(
        PATH,
        headers={
            "Origin": "https://attacker.example",
            "Access-Control-Request-Method": "POST",
            "Access-Control-Request-Headers": "x-specsync-local-pilot",
        },
    )
    assert "Access-Control-Allow-Origin" not in preflight.headers


def test_request_cannot_choose_operator_and_live_membership_remains_required(
    local_client, db_factory, seed, monkeypatch
):
    configure(monkeypatch, seed)
    error(
        local_client.post(PATH, headers=MINT_HEADERS, json={"company_id": str(seed.other_company_id)}),
        422,
        "invalid_request",
    )
    error(
        local_client.post(PATH, headers=MINT_HEADERS, params={"user_id": str(seed.owner_id)}),
        422,
        "invalid_request",
    )
    setup = local_client.post(PATH, headers=MINT_HEADERS)
    assert setup.status_code == 200, setup.text
    token = {"Authorization": f"Bearer {setup.json()['access_token']}"}
    with db_factory.begin() as db:
        db.get(CompanyMember, (seed.company_id, seed.employee_id)).role = "manager"
    assert local_client.get("/api/v1/me", headers=token).json()["role"] == "manager"
    with db_factory.begin() as db:
        db.get(CompanyMember, (seed.company_id, seed.employee_id)).status = "suspended"
    error(local_client.get("/api/v1/me", headers=token), 403, "membership_required")
    error(local_client.post(PATH, headers=MINT_HEADERS), 503, "local_pilot_unavailable")

    monkeypatch.setenv("SPECSYNC_LOCAL_PILOT_USER_ID", str(seed.owner_id))
    error(local_client.get("/api/v1/me", headers=token), 401, "invalid_token")
    monkeypatch.setenv("SPECSYNC_LOCAL_PILOT_COMPANY_ID", str(seed.other_company_id))
    error(local_client.post(PATH, headers=MINT_HEADERS), 503, "local_pilot_unavailable")
    monkeypatch.setenv("SPECSYNC_LOCAL_PILOT_ORIGIN", "http://192.0.2.14:4173")
    error(local_client.post(PATH, headers=MINT_HEADERS), 503, "local_pilot_unavailable")
