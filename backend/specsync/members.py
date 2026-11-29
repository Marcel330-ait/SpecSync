"""Owner-scoped company member invitations and one-time account setup."""

import re
from datetime import UTC, datetime, timedelta
from hashlib import sha256
from secrets import token_urlsafe
from typing import Annotated, Literal
from uuid import UUID

import sqlalchemy as sa
from fastapi import APIRouter, Depends, Query, Request, Response
from pydantic import BaseModel, Field, SecretStr, StringConstraints
from sqlalchemy.dialects.postgresql import insert

from .auth import Actor, CurrentActor, active_member
from .common import ApiError, DbSession, audit
from .models import AppUser, CompanyMember, MemberInvitation
from .schemas import Input
from .web_auth import hash_password, read_credential_json

router = APIRouter(tags=["Company members"])
INVITATION_TTL = timedelta(hours=24)
TOKEN_PATTERN = re.compile(r"[A-Za-z0-9_-]{43}")
InvitationRole = Literal["employee", "manager"]
InvitationStatus = Literal["pending", "accepted", "revoked", "expired"]
PageLimit = Annotated[int, Query(ge=1, le=100)]


class InviteMember(Input):
    username: Annotated[str, StringConstraints(strip_whitespace=True, pattern=r"^[A-Za-z0-9_.@-]{1,120}$")]
    display_name: Annotated[
        str, StringConstraints(strip_whitespace=True, min_length=1, max_length=160, pattern=r"^[^\x00-\x1f\x7f]+$")
    ]
    role: InvitationRole


class AcceptInvitation(Input):
    token: Annotated[SecretStr, Field(min_length=1, max_length=128)]
    password: Annotated[SecretStr, Field(min_length=12, max_length=1024)]


class MemberView(BaseModel):
    user_id: UUID
    username: str
    display_name: str
    role: Literal["owner", "employee", "manager"]
    status: Literal["active", "suspended"]


class MembersPage(BaseModel):
    items: list[MemberView]
    next_cursor: UUID | None


class InvitationView(InviteMember):
    invitation_id: UUID
    company_id: UUID
    status: InvitationStatus
    created_at: datetime
    expires_at: datetime


class InvitationCreated(InvitationView):
    token: str


class InvitationsPage(BaseModel):
    items: list[InvitationView]
    next_cursor: UUID | None


def require_owner(actor: CurrentActor) -> Actor:
    if actor.role != "owner":
        raise ApiError(403, "member_admin_forbidden", "Company owner permission is required")
    return actor


Owner = Annotated[Actor, Depends(require_owner)]


def _invitation_view(invite: MemberInvitation, now: datetime) -> InvitationView:
    status = "expired" if invite.status == "pending" and invite.expires_at <= now else invite.status
    return InvitationView(
        invitation_id=invite.invitation_id,
        company_id=invite.company_id,
        username=invite.username,
        display_name=invite.display_name,
        role=invite.role,
        status=status,
        created_at=invite.created_at,
        expires_at=invite.expires_at,
    )


def _token_digest(raw: str) -> bytes:
    return sha256(raw.encode("ascii")).digest()


def _invalid_invitation() -> ApiError:
    return ApiError(404, "invitation_invalid", "This invitation is invalid or no longer available")


@router.get("/members", response_model=MembersPage, operation_id="listCompanyMembers")
def list_members(db: DbSession, actor: Owner, response: Response, limit: PageLimit = 50, after: UUID | None = None):
    statement = (
        sa.select(CompanyMember, AppUser)
        .join(AppUser, AppUser.user_id == CompanyMember.user_id)
        .where(CompanyMember.company_id == actor.company_id)
        .order_by(CompanyMember.user_id)
        .limit(limit + 1)
    )
    if after is not None:
        statement = statement.where(CompanyMember.user_id > after)
    rows = db.execute(statement).all()
    response.headers["Cache-Control"] = "no-store"
    return MembersPage(
        items=[
            MemberView(
                user_id=member.user_id,
                username=user.auth_subject,
                display_name=user.display_name,
                role=member.role,
                status=member.status,
            )
            for member, user in rows[:limit]
        ],
        next_cursor=rows[limit - 1][0].user_id if len(rows) > limit else None,
    )


@router.get("/member-invitations", response_model=InvitationsPage, operation_id="listCompanyMemberInvitations")
def list_invitations(db: DbSession, actor: Owner, response: Response, limit: PageLimit = 50, after: UUID | None = None):
    statement = (
        sa.select(MemberInvitation)
        .where(MemberInvitation.company_id == actor.company_id)
        .order_by(MemberInvitation.created_at.desc(), MemberInvitation.invitation_id.desc())
        .limit(limit + 1)
    )
    if after is not None:
        cursor = db.scalar(
            sa.select(MemberInvitation).where(
                MemberInvitation.company_id == actor.company_id, MemberInvitation.invitation_id == after
            )
        )
        if cursor is None:
            raise ApiError(404, "invitation_not_found", "This company has no matching invitation")
        statement = statement.where(
            sa.tuple_(MemberInvitation.created_at, MemberInvitation.invitation_id)
            < sa.tuple_(cursor.created_at, cursor.invitation_id)
        )
    rows = db.scalars(statement).all()
    now = datetime.now(UTC)
    response.headers["Cache-Control"] = "no-store"
    return InvitationsPage(
        items=[_invitation_view(invite, now) for invite in rows[:limit]],
        next_cursor=rows[limit - 1].invitation_id if len(rows) > limit else None,
    )


@router.post(
    "/member-invitations", response_model=InvitationCreated, status_code=201, operation_id="inviteCompanyMember"
)
def invite_member(body: InviteMember, db: DbSession, actor: Owner, response: Response) -> InvitationCreated:
    if db.scalar(sa.select(AppUser.user_id).where(AppUser.auth_subject == body.username)) is not None:
        raise ApiError(409, "member_username_unavailable", "This username is unavailable")
    now = datetime.now(UTC)
    db.execute(
        sa.update(MemberInvitation)
        .where(
            MemberInvitation.company_id == actor.company_id,
            MemberInvitation.username == body.username,
            MemberInvitation.status == "pending",
            MemberInvitation.expires_at <= now,
        )
        .values(status="expired")
    )
    token = token_urlsafe(32)
    invite = db.scalar(
        insert(MemberInvitation)
        .values(
            company_id=actor.company_id,
            created_by=actor.user_id,
            token_hash=_token_digest(token),
            created_at=now,
            expires_at=now + INVITATION_TTL,
            **body.model_dump(),
        )
        .on_conflict_do_nothing(
            index_elements=[MemberInvitation.company_id, MemberInvitation.username],
            index_where=sa.text("status = 'pending'"),
        )
        .returning(MemberInvitation)
    )
    if invite is None:
        raise ApiError(409, "invitation_already_pending", "A pending invitation already exists for this username")
    audit(db, actor, "members.invited", "member_invitation", invite.invitation_id, after={"role": invite.role})
    response.headers["Cache-Control"] = "no-store"
    result = InvitationCreated(token=token, **_invitation_view(invite, now).model_dump())
    db.commit()
    return result


@router.post(
    "/member-invitations/{invitation_id}/revoke", response_model=InvitationView, operation_id="revokeMemberInvitation"
)
def revoke_invitation(invitation_id: UUID, db: DbSession, actor: Owner, response: Response) -> InvitationView:
    invite = db.scalar(
        sa.select(MemberInvitation)
        .where(MemberInvitation.company_id == actor.company_id, MemberInvitation.invitation_id == invitation_id)
        .with_for_update()
    )
    if invite is None:
        raise ApiError(404, "invitation_not_found", "This company has no matching invitation")
    now = datetime.now(UTC)
    if invite.status != "revoked":
        if invite.status != "pending" or invite.expires_at <= now:
            raise ApiError(409, "invitation_not_pending", "This invitation is no longer pending")
        invite.status = "revoked"
        audit(db, actor, "members.invitation_revoked", "member_invitation", invite.invitation_id)
    result = _invitation_view(invite, now)
    db.commit()
    response.headers["Cache-Control"] = "no-store"
    return result


async def read_invitation(request: Request) -> AcceptInvitation:
    return await read_credential_json(request, AcceptInvitation, operation="invitation", label="invitation credentials")


@router.post(
    "/auth/accept-invitation",
    status_code=204,
    operation_id="acceptCompanyMemberInvitation",
    openapi_extra={
        "requestBody": {
            "required": True,
            "content": {"application/json": {"schema": AcceptInvitation.model_json_schema()}},
        }
    },
)
def accept_invitation(body: Annotated[AcceptInvitation, Depends(read_invitation)], db: DbSession) -> Response:
    token = body.token.get_secret_value()
    if TOKEN_PATTERN.fullmatch(token) is None:
        raise _invalid_invitation()
    invite = db.scalar(
        sa.select(MemberInvitation)
        .where(
            MemberInvitation.token_hash == _token_digest(token),
            MemberInvitation.status == "pending",
            MemberInvitation.expires_at > sa.func.clock_timestamp(),
        )
        .with_for_update()
    )
    if invite is None or invite.expires_at <= datetime.now(UTC):
        raise _invalid_invitation()

    inviter = active_member(db, invite.company_id, invite.created_by)
    if inviter is None or inviter.role != "owner":
        raise _invalid_invitation()
    if db.scalar(sa.select(AppUser.user_id).where(AppUser.auth_subject == invite.username)) is not None:
        raise _invalid_invitation()
    user_id = db.scalar(
        insert(AppUser)
        .values(
            auth_subject=invite.username,
            display_name=invite.display_name,
            password_hash=hash_password(body.password.get_secret_value()),
        )
        .on_conflict_do_nothing(index_elements=[AppUser.auth_subject])
        .returning(AppUser.user_id)
    )
    if user_id is None:
        raise _invalid_invitation()
    db.add(CompanyMember(company_id=invite.company_id, user_id=user_id, role=invite.role))
    db.flush()
    invite.status = "accepted"
    audit(
        db,
        Actor(invite.company_id, user_id, invite.role),
        "members.invitation_accepted",
        "member_invitation",
        invite.invitation_id,
        after={"role": invite.role},
    )
    db.commit()
    return Response(status_code=204, headers={"Cache-Control": "no-store"})
