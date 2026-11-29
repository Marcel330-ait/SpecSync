import hashlib
import json
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from uuid import UUID

import pytest
import sqlalchemy as sa
from specsync.models import AppUser, AuditLog, CompanyMember, MemberInvitation
from specsync.web_auth import verify_password

MEMBERS = "/api/v1/members"
INVITES = "/api/v1/member-invitations"
ACCEPT = "/api/v1/auth/accept-invitation"
LOGIN = "/api/v1/auth/login"
PASSWORD = "meet-sample-12-separated"
INVITATION = {"username": "new.employee", "display_name": "New Employee", "role": "employee"}


def create_invitation(client, headers, **values):
    response = client.post(INVITES, headers=headers, json={**INVITATION, **values})
    assert response.status_code == 201, response.text
    assert response.headers["Cache-Control"] == "no-store"
    return response.json()


def accept(client, token, password=PASSWORD):
    return client.post(ACCEPT, json={"token": token, "password": password})


def assert_invalid(response):
    assert (response.status_code, response.json()["code"]) == (404, "invitation_invalid")
    assert response.json()["message"] == "This invitation is invalid or no longer available"


def test_owner_manages_scoped_members_and_invites(client, seed):
    created = create_invitation(client, seed.owner, username="manager.follow-up", role="manager")
    second = create_invitation(client, seed.owner)
    assert created["company_id"] == str(seed.company_id)
    assert created["role"] == "manager"
    assert datetime.fromisoformat(created["expires_at"]) - datetime.fromisoformat(created["created_at"]) == timedelta(
        hours=24
    )
    for path in (MEMBERS, INVITES):
        assert client.get(path).status_code == 401
        assert client.get(path, headers=seed.employee).status_code == 403
        assert client.get(path, headers=seed.manager).status_code == 403
    assert client.get(MEMBERS, headers=seed.other).json()["items"][0]["user_id"] == str(seed.other_owner_id)
    assert client.get(INVITES, headers=seed.other).json()["items"] == []
    assert client.get(INVITES, headers=seed.other, params={"after": second["invitation_id"]}).status_code == 404
    assert client.post(f"{INVITES}/{second['invitation_id']}/revoke", headers=seed.other).status_code == 404
    assert client.post(INVITES, json=INVITATION, headers=seed.employee).status_code == 403
    assert client.post(INVITES, json={**INVITATION, "role": "owner"}, headers=seed.owner).status_code == 422

    first_page = client.get(MEMBERS, headers=seed.owner, params={"limit": 2}).json()
    last_page = client.get(MEMBERS, headers=seed.owner, params={"limit": 2, "after": first_page["next_cursor"]}).json()
    assert {row["user_id"] for row in first_page["items"] + last_page["items"]} == {
        str(seed.owner_id),
        str(seed.manager_id),
        str(seed.employee_id),
    }
    assert last_page["next_cursor"] is None

    first_invite = client.get(INVITES, headers=seed.owner, params={"limit": 1}).json()
    next_invite = client.get(
        INVITES, headers=seed.owner, params={"limit": 1, "after": first_invite["next_cursor"]}
    ).json()
    assert first_invite["items"][0]["invitation_id"] == second["invitation_id"]
    assert next_invite["items"][0]["invitation_id"] == created["invitation_id"]
    assert second["token"] not in json.dumps(first_invite) and created["token"] not in json.dumps(next_invite)


def test_invitation_is_one_time_and_uses_existing_login(client, seed, db_factory, caplog):
    with caplog.at_level("INFO", logger="uvicorn.error"):
        invited = create_invitation(client, seed.owner, role="manager")
        token = invited["token"]
        failed = accept(client, token, "too-short")
        assert failed.status_code == 422 and token not in failed.text and "too-short" not in failed.text
        accepted = accept(client, token)
    assert accepted.status_code == 204 and accepted.content == b""
    assert caplog.text.count(token) == 0 and PASSWORD not in caplog.text
    assert_invalid(accept(client, token))
    assert client.post(f"{INVITES}/{invited['invitation_id']}/revoke", headers=seed.owner).status_code == 409

    with db_factory() as db:
        user = db.scalar(sa.select(AppUser).where(AppUser.auth_subject == invited["username"]))
        invitation = db.get(MemberInvitation, UUID(invited["invitation_id"]))
        assert invitation.token_hash == hashlib.sha256(token.encode()).digest()
        assert invitation.status == "accepted"
        member = db.get(CompanyMember, (seed.company_id, user.user_id))
        assert member.role == "manager" and member.status == "active"
        assert verify_password(PASSWORD, user.password_hash) and user.password_hash != PASSWORD
        audits = db.scalars(sa.select(AuditLog).where(AuditLog.entity_id == invitation.invitation_id)).all()
        assert {record.action for record in audits} == {"members.invited", "members.invitation_accepted"}
        assert token not in json.dumps([record.after_data for record in audits])
        assert PASSWORD not in json.dumps([record.after_data for record in audits])

    credentials = {"username": invited["username"], "password": PASSWORD}
    signed_in = client.post(LOGIN, json={**credentials, "company_id": str(seed.company_id)})
    assert signed_in.status_code == 200
    me = client.get("/api/v1/me", headers={"Authorization": f"Bearer {signed_in.json()['access_token']}"})
    assert me.json()["role"] == "manager" and me.json()["display_name"] == INVITATION["display_name"]
    assert client.post(LOGIN, json={**credentials, "company_id": str(seed.other_company_id)}).status_code == 401


def test_revoked_expired_and_demoted_owner_tokens_are_unusable(client, seed, db_factory):
    expired = create_invitation(client, seed.owner, username="expiring.employee")
    expired_id = UUID(expired["invitation_id"])
    now = datetime.now(UTC)
    with db_factory.begin() as db:
        invite = db.get(MemberInvitation, expired_id)
        invite.created_at = now - timedelta(hours=48)
        invite.expires_at = now - timedelta(hours=24)
    assert_invalid(accept(client, expired["token"]))
    assert client.post(f"{INVITES}/{expired_id}/revoke", headers=seed.owner).status_code == 409
    renewed = create_invitation(client, seed.owner, username=expired["username"])
    assert renewed["invitation_id"] != expired["invitation_id"] and renewed["token"] != expired["token"]
    statuses = {
        invite["invitation_id"]: invite["status"] for invite in client.get(INVITES, headers=seed.owner).json()["items"]
    }
    assert statuses == {expired["invitation_id"]: "expired", renewed["invitation_id"]: "pending"}

    revoke_path = f"{INVITES}/{renewed['invitation_id']}/revoke"
    for _ in range(2):
        revoked = client.post(revoke_path, headers=seed.owner)
        assert revoked.status_code == 200 and revoked.json()["status"] == "revoked"
    assert_invalid(accept(client, renewed["token"]))
    assert client.post(INVITES, headers=seed.owner, json=INVITATION).status_code == 201
    role_change_invite = create_invitation(client, seed.owner, username="former.owner.employee")
    with db_factory.begin() as db:
        db.get(CompanyMember, (seed.company_id, seed.owner_id)).role = "employee"
    assert client.get(INVITES, headers=seed.owner).status_code == 403
    assert_invalid(accept(client, role_change_invite["token"]))
    assert_invalid(accept(client, "unrecognized-code"))


def test_existing_username_and_competing_invites_cannot_take_over_account(client, seed, db_factory):
    first = create_invitation(client, seed.owner)
    competitor = create_invitation(client, seed.other)
    assert client.post(INVITES, headers=seed.owner, json=INVITATION).status_code == 409
    assert accept(client, first["token"]).status_code == 204
    assert_invalid(accept(client, competitor["token"], "unexpected-other-password"))
    assert client.post(INVITES, headers=seed.other, json=INVITATION).status_code == 409
    with db_factory() as db:
        user = db.scalar(sa.select(AppUser).where(AppUser.auth_subject == INVITATION["username"]))
        assert verify_password(PASSWORD, user.password_hash)
        assert not verify_password("unexpected-other-password", user.password_hash)
        assert db.get(CompanyMember, (seed.other_company_id, user.user_id)) is None


def test_concurrent_calls_can_create_and_redeem_only_once(client, seed, db_factory):
    with ThreadPoolExecutor(max_workers=2) as pool:
        created = [
            work.result(timeout=30)
            for work in [pool.submit(client.post, INVITES, headers=seed.owner, json=INVITATION) for _ in range(2)]
        ]
    assert sorted(response.status_code for response in created) == [201, 409]
    token = next(response.json()["token"] for response in created if response.status_code == 201)
    with ThreadPoolExecutor(max_workers=2) as pool:
        accepted = [work.result(timeout=30) for work in [pool.submit(accept, client, token) for _ in range(2)]]
    assert sorted(response.status_code for response in accepted) == [204, 404]
    with db_factory() as db:
        [invite] = db.scalars(sa.select(MemberInvitation)).all()
        assert invite.status == "accepted"
        [accepted_audit] = db.scalars(sa.select(AuditLog).where(AuditLog.action == "members.invitation_accepted")).all()
        assert accepted_audit.entity_id == invite.invitation_id


@pytest.mark.parametrize(
    ("kwargs", "status", "code"),
    [
        (
            {"content": b"x" * (20 * 1024 + 1), "headers": {"Content-Type": "application/json"}},
            413,
            "invitation_body_too_large",
        ),
        ({"data": {"token": "unused", "password": "unexposed-password"}}, 415, "invitation_media_type"),
    ],
)
def test_redeem_reuses_bounded_secret_safe_json_parser(client, kwargs, status, code):
    response = client.post(ACCEPT, **kwargs)
    assert (response.status_code, response.json()["code"]) == (status, code)
    assert "unexposed-password" not in response.text
