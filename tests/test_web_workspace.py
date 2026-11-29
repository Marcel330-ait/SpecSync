from uuid import uuid4

import httpx
from anyio import run
from specsync import web_auth
from specsync.models import AppUser, AuditLog, CompanyMember, Product, ProductVersion
from specsync.web_auth import hash_password
from sqlalchemy import func, select, text
from test_workflow import API, action, drain, op, propose, read, write


def test_web_login_requires_current_tenant_membership_and_a_provisioned_password(client, seed, db_factory):
    password = "test password for the employee"
    with db_factory.begin() as db:
        user = db.get(AppUser, seed.employee_id)
        user.password_hash = hash_password(password)
        username = user.auth_subject
        assert password not in user.password_hash
        assert user.password_hash != hash_password(password)
    body = {"company_id": str(seed.company_id), "username": username, "password": password}
    invalid_credentials = [
        {**body, "password": "wrong password"},
        {**body, "username": f"absent-{uuid4()}"},
        {**body, "company_id": str(seed.other_company_id)},
    ]
    for attempt in invalid_credentials:
        failure = client.post(f"{API}/auth/login", json=attempt)
        assert (failure.status_code, failure.json()["code"]) == (401, "invalid_credentials")
    response = client.post(f"{API}/auth/login", json=body)
    assert response.status_code == 200, response.text
    assert response.headers["cache-control"] == "no-store"
    token = {"Authorization": f"Bearer {response.json()['access_token']}"}
    assert read(client, "/me", token) == {
        "company_id": str(seed.company_id),
        "company_name": "Test Company",
        "user_id": str(seed.employee_id),
        "display_name": "employee",
        "role": "employee",
    }
    with db_factory.begin() as db:
        db.get(AppUser, seed.employee_id).password_hash = "unsupported-legacy-value"
    assert client.post(f"{API}/auth/login", json=body).status_code == 401
    with db_factory.begin() as db:
        db.get(CompanyMember, (seed.company_id, seed.employee_id)).status = "suspended"
    read(client, "/me", token, status=403)
    assert client.post(f"{API}/auth/login", json=body).status_code == 401
    assert client.post(f"{API}/auth/login", json={**body, "password": "x" * 1025}).status_code == 422


def test_login_transport_limits_length_and_stream_before_authentication(client, monkeypatch):
    def unexpected_password_check(*_args):
        raise AssertionError("Rejected requests must not reach the password verifier")

    monkeypatch.setattr(web_auth, "verify_password", unexpected_password_check)
    path = f"{API}/auth/login"
    media = {"Content-Type": "application/json"}
    boundary = web_auth._MAX_LOGIN_BODY
    announced = client.post(path, headers={**media, "Content-Length": str(boundary + 1)}, content=b"")

    async def submit_stream():
        async def parts():
            yield b" " * boundary
            yield b" "

        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=client.app), base_url="http://testserver"
        ) as http:
            request = http.build_request("POST", path, headers=media, content=parts())
            assert "content-length" not in request.headers
            return await http.send(request)

    streamed = run(submit_stream)
    for response in (announced, streamed):
        assert response.status_code == 413
        assert response.json()["code"] == "login_body_too_large"
        assert response.json()["details"] == {"max_bytes": boundary}
    assert client.post(path, headers={"Content-Type": "text/plain"}, content=b"{}").status_code == 415
    marker = "must-never-echo-this-invalid-secret"
    invalid = client.post(path, json={"password": {"arbitrary": marker}})
    assert invalid.status_code == 422
    assert marker not in invalid.text
    schema = client.get("/openapi.json").json()["paths"][path]["post"]
    body_schema = schema["requestBody"]["content"]["application/json"]["schema"]
    assert set(body_schema["required"]) == {"company_id", "username", "password"}
    assert {"413", "415"} <= schema["responses"].keys()


def test_dashboard_catalog_and_published_sources_follow_real_tenant_activity(client, seed, db_factory, storage):
    dashboard = read(client, "/dashboard", seed.employee)
    assert dashboard == {
        "product_count": 0,
        "supplier_count": 0,
        "pending_draft_count": 0,
        "exception_job_count": 0,
        "recent_imports": [],
        "recent_activity": [],
    }
    supplier = write(client, "POST", "/suppliers", seed.employee, status=201, json={"display_name": "Mill"})
    supplier_id = supplier["supplier_id"]
    assert read(client, f"/suppliers/{supplier_id}", seed.employee) == supplier
    read(client, f"/suppliers/{supplier_id}", seed.other, status=404)
    assert read(client, "/categories", seed.employee) == [{"category_id": str(seed.category_id), "name": "Outerwear"}]
    assert read(client, "/categories", seed.other) == []
    job = write(
        client,
        "POST",
        "/imports",
        seed.employee,
        status=202,
        data={"supplier_id": supplier_id},
        files={"file": ("mill.csv", b"name,supplier_code,color_label,material\nCoat,R-1,Red,Cotton\n", "text/csv")},
    )
    drain(db_factory, storage)
    dashboard = read(client, "/dashboard", seed.employee)
    assert dashboard["product_count"] == 0
    assert dashboard["pending_draft_count"] == dashboard["supplier_count"] == 1
    assert dashboard["recent_imports"][0]["job_id"] == job["job_id"]
    assert read(client, "/dashboard", seed.other)["recent_activity"] == []

    draft = read(client, f"/imports/{job['job_id']}/review", seed.employee)["drafts"][0]
    operations = [
        op(claim["attribute_path"], claim["proposed_value"], [claim["claim_id"]]) for claim in draft["claims"]
    ]
    operations.append(op("category_id", str(seed.category_id)))
    create = propose(client, seed.employee, operations, draft_id=draft["draft_id"])
    action(client, seed.owner, create, "approve")
    result = action(client, seed.owner, create, "publish")
    product_id = result["product_id"]
    path = f"/products/{product_id}"
    second = propose(
        client,
        seed.employee,
        [op("color_label", "Blue"), op("supplier_identifier", {"raw_code": "R-1", "supplier_id": supplier_id})],
        change_kind="create_variant",
        product_id=product_id,
        expected_product_revision=1,
    )
    action(client, seed.owner, second, "approve")
    action(client, seed.owner, second, "publish")
    product = read(client, path, seed.employee)
    assert {row["color_label"] for row in product["variants"]} == {"Red", "Blue"}
    assert {(record["raw_code"], record["variant_id"]) for record in product["supplier_identifiers"]} == {
        ("R-1", variant["variant_id"]) for variant in product["variants"]
    }
    assert [
        entry["product_id"]
        for entry in read(
            client, f"/products?category_id={seed.category_id}&supplier_id={supplier_id}&q=r-1", seed.employee
        )["items"]
    ] == [product_id]
    assert read(client, f"/products?category_id={uuid4()}", seed.employee)["items"] == []

    versions = read(client, f"{path}/versions", seed.employee)
    assert [(row["revision"], row["change_set_id"]) for row in versions] == [(2, second), (1, create)]
    sources = read(client, f"{path}/sources?revision=1", seed.employee)["items"]
    assert [(source["file_id"], source["original_filename"]) for source in sources] == [(job["file_id"], "mill.csv")]
    assert read(client, f"{path}/sources?revision=2", seed.employee)["items"] == []
    assert read(client, f"{path}/sources", seed.employee)["items"] == sources
    read(client, f"{path}/sources", seed.other, status=404)
    dashboard = read(client, "/dashboard", seed.employee)
    assert dashboard["product_count"] == 1 and dashboard["pending_draft_count"] == 0
    assert "changeset.published" in {event["action"] for event in dashboard["recent_activity"]}
    assert read(client, "/dashboard", seed.other)["product_count"] == 0


def test_postgresql_publish_trigger_failure_rolls_back_product_version_audit_and_idempotency(client, seed, test_engine):
    change = propose(client, seed.employee, [op("name", "Rollback coat")])
    action(client, seed.owner, change, "approve")
    key = str(uuid4())
    with test_engine.begin() as connection:
        connection.execute(
            text("""
                CREATE FUNCTION reject_test_publish() RETURNS trigger LANGUAGE plpgsql AS $$
                BEGIN
                    IF NEW.action = 'changeset.published' THEN
                        RAISE EXCEPTION 'Synthetic test constraint' USING ERRCODE = '23514';
                    END IF;
                    RETURN NEW;
                END $$
                """)
        )
        connection.execute(
            text(
                "CREATE TRIGGER reject_test_publish BEFORE INSERT ON audit_logs FOR EACH ROW EXECUTE FUNCTION reject_test_publish()"
            )
        )
    try:
        failure = action(client, seed.owner, change, "publish", status=422, key=key)
        assert failure["code"] == "constraint_violation"
        assert read(client, f"/changesets/{change}", seed.owner)["status"] == "approved"
        with test_engine.connect() as connection:
            assert connection.scalar(select(func.count()).select_from(Product)) == 0
            assert connection.scalar(select(func.count()).select_from(ProductVersion)) == 0
            assert connection.scalar(select(func.count()).where(AuditLog.action == "changeset.published")) == 0
    finally:
        with test_engine.begin() as connection:
            connection.execute(text("DROP TRIGGER reject_test_publish ON audit_logs"))
            connection.execute(text("DROP FUNCTION reject_test_publish()"))
    successful = action(client, seed.owner, change, "publish", key=key)
    assert successful["new_product_revision"] == 1
    assert action(client, seed.owner, change, "publish", key=key) == successful
