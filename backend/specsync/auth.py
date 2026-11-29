import os
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from ipaddress import ip_address
from typing import Annotated
from urllib.parse import urlsplit
from uuid import UUID

import jwt
from fastapi import Depends, Request
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from sqlalchemy import select
from sqlalchemy.orm import Session

from .common import ApiError, DbSession
from .config import settings
from .models import AppUser, CompanyMember, MemberCategoryGrant

ISSUER = "specsync"
AUDIENCE = "specsync-api"
bearer = HTTPBearer(auto_error=False)


@dataclass(frozen=True)
class Actor:
    company_id: UUID
    user_id: UUID
    role: str


@dataclass(frozen=True)
class LocalPilot:
    company_id: UUID
    user_id: UUID
    origin: str
    authority: str
    scheme: str


def local_pilot_configuration() -> LocalPilot | None:
    if os.getenv("SPECSYNC_LOCAL_PILOT") != "1":
        return None
    try:
        company_id = UUID(os.environ["SPECSYNC_LOCAL_PILOT_COMPANY_ID"])
        user_id = UUID(os.environ["SPECSYNC_LOCAL_PILOT_USER_ID"])
        origin = os.environ["SPECSYNC_LOCAL_PILOT_ORIGIN"].strip()
        parsed = urlsplit(origin)
        port = parsed.port
        if (
            parsed.scheme not in ("http", "https")
            or parsed.hostname not in ("127.0.0.1", "::1", "localhost")
            or port == 0
        ):
            raise ValueError
        host = "[::1]" if parsed.hostname == "::1" else parsed.hostname
        authority = f"{host}:{port}" if port is not None else host
        if origin != f"{parsed.scheme}://{authority}":
            raise ValueError
    except (KeyError, TypeError, ValueError):
        raise ApiError(
            503, "local_pilot_unavailable", "Configure a local pilot origin and a fixed operator identity"
        ) from None
    return LocalPilot(company_id, user_id, origin, authority, parsed.scheme)


def _loopback(host: str | None) -> bool:
    try:
        return ip_address(host).is_loopback
    except ValueError:
        return False


def require_local_pilot(request: Request, *, minting: bool) -> LocalPilot:
    pilot = local_pilot_configuration()
    if pilot is None:
        if minting:
            raise ApiError(404, "local_pilot_disabled", "The local pilot session is disabled")
        raise ApiError(401, "invalid_token", "The local pilot session is no longer enabled")

    client = request.client
    server = request.scope.get("server")
    origins = request.headers.getlist("origin")
    valid_origin = origins == [pilot.origin] or (not minting and not origins)
    has_forwarding = any(
        header in {"forwarded", "x-real-ip"} or header.startswith("x-forwarded-") for header in request.headers
    )
    if (
        client is None
        or not _loopback(client.host)
        or not server
        or not _loopback(server[0])
        or request.scope.get("scheme") != pilot.scheme
        or request.headers.getlist("host") != [pilot.authority]
        or not valid_origin
        or request.headers.get("sec-fetch-site") not in (None, "same-origin")
        or has_forwarding
        or (minting and request.headers.getlist("x-specsync-local-pilot") != ["1"])
    ):
        raise ApiError(
            403, "local_pilot_forbidden", "Local pilot sessions require the configured loopback browser origin"
        )
    return pilot


def issue_token(subject: str, company_id: UUID, *, ttl_minutes: int = 30, local_pilot: bool = False) -> str:
    now = datetime.now(UTC)
    claims = {
        "sub": subject,
        "company_id": str(company_id),
        "iss": ISSUER,
        "aud": AUDIENCE,
        "iat": now,
        "exp": now + timedelta(minutes=ttl_minutes),
    }
    if local_pilot:
        claims["local_pilot"] = True
    return jwt.encode(claims, settings.jwt_secret, algorithm="HS256")


def active_member(db: Session, company_id: UUID, user_id: UUID) -> CompanyMember | None:
    return db.scalar(
        select(CompanyMember)
        .where(
            CompanyMember.company_id == company_id,
            CompanyMember.user_id == user_id,
            CompanyMember.status == "active",
        )
        .with_for_update(read=True)
    )


def authenticated_actor(
    request: Request,
    db: DbSession,
    credentials: Annotated[HTTPAuthorizationCredentials | None, Depends(bearer)],
) -> Actor:
    if not credentials:
        raise ApiError(401, "authentication_required", "A bearer token is required")
    try:
        claims = jwt.decode(
            credentials.credentials,
            settings.jwt_secret,
            algorithms=["HS256"],
            issuer=ISSUER,
            audience=AUDIENCE,
            options={"require": ["sub", "company_id", "iat", "exp"]},
        )
        company_id = UUID(claims["company_id"])
    except (jwt.InvalidTokenError, ValueError, TypeError, AttributeError) as exc:
        raise ApiError(401, "invalid_token", "The bearer token is invalid or expired") from exc
    pilot = require_local_pilot(request, minting=False) if claims.get("local_pilot") is True else None
    user_id = db.scalar(select(AppUser.user_id).where(AppUser.auth_subject == claims["sub"]))
    if pilot is not None and (company_id != pilot.company_id or user_id != pilot.user_id):
        raise ApiError(401, "invalid_token", "The local pilot is configured for a different operator")
    member = active_member(db, company_id, user_id) if user_id else None
    if not member:
        raise ApiError(403, "membership_required", "Active company membership is required")
    request.state.company_for_log = f'"{company_id}"'
    return Actor(company_id, member.user_id, member.role)


CurrentActor = Annotated[Actor, Depends(authenticated_actor)]


def require_publish(db: Session, company_id: UUID, user_id: UUID, categories: set[UUID | None]) -> None:
    member = active_member(db, company_id, user_id)
    if member and member.role == "owner":
        return
    if member and member.role == "manager" and None not in categories:
        grants = db.scalars(
            select(MemberCategoryGrant)
            .where(
                MemberCategoryGrant.company_id == company_id,
                MemberCategoryGrant.user_id == user_id,
                MemberCategoryGrant.can_publish.is_(True),
                MemberCategoryGrant.category_id.in_(categories),
            )
            .with_for_update(read=True)
        ).all()
        if {grant.category_id for grant in grants} == categories:
            return
    raise ApiError(403, "publish_forbidden", "Current role and category permissions are required")
