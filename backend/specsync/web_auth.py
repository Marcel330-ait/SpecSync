import hashlib
import hmac
import re
from collections import OrderedDict, deque
from secrets import token_bytes
from threading import Lock
from time import monotonic
from typing import Annotated, Literal
from uuid import UUID

from fastapi import APIRouter, Depends, Request, Response
from pydantic import BaseModel, Field, SecretStr, ValidationError
from sqlalchemy import select
from starlette.requests import ClientDisconnect

from .auth import CurrentActor, active_member, issue_token, require_local_pilot
from .common import ApiError, DbSession
from .models import AppUser, Company, CompanyMember
from .schemas import ApiErrorBody, Input

router = APIRouter(tags=["Session"])
_SALT_BYTES = 16
_HASH_BYTES = 32
_NO_CREDENTIAL = f"scrypt${'00' * _SALT_BYTES}${'00' * _HASH_BYTES}"
_CREDENTIAL_PATTERN = re.compile(rf"scrypt\$[0-9a-f]{{{2 * _SALT_BYTES}}}\$[0-9a-f]{{{2 * _HASH_BYTES}}}")
_ATTEMPT_WINDOW = 60
_ATTEMPT_KEYS = 4096
_MAX_LOGIN_BODY = 20 * 1024
_attempts: OrderedDict[tuple[str, ...], deque[float]] = OrderedDict()
_attempt_lock = Lock()


class Login(Input):
    company_id: UUID
    username: Annotated[str, Field(min_length=1, max_length=300)]
    password: Annotated[SecretStr, Field(min_length=1, max_length=1024)]


class LoginResult(BaseModel):
    access_token: str
    token_type: Literal["bearer"] = "bearer"
    expires_in: int = 1800


class Profile(BaseModel):
    company_id: UUID
    company_name: str
    user_id: UUID
    display_name: str
    role: Literal["owner", "manager", "employee"]


async def read_credential_json[Credential: BaseModel](
    request: Request, schema: type[Credential], *, operation: str, label: str
) -> Credential:
    media_type = request.headers.get("content-type", "application/json").partition(";")[0].strip().lower()
    if media_type != "application/json" and not (
        media_type.startswith("application/") and media_type.endswith("+json")
    ):
        raise ApiError(415, f"{operation}_media_type", f"Send {label} as JSON")
    oversized = ApiError(
        413,
        f"{operation}_body_too_large",
        f"The {label.removesuffix(' credentials')} request exceeds the size limit",
        {"max_bytes": _MAX_LOGIN_BODY},
    )
    length = request.headers.get("content-length")
    if length is not None:
        if not length.isascii() or not length.isdecimal() or len(length) > 20:
            raise ApiError(422, "invalid_request", "The request has an invalid content length")
        if int(length) > _MAX_LOGIN_BODY:
            raise oversized
    body = bytearray()
    try:
        async for chunk in request.stream():
            if len(body) + len(chunk) > _MAX_LOGIN_BODY:
                raise oversized
            body.extend(chunk)
    except ClientDisconnect:
        raise ApiError(
            422, "invalid_request", f"The {label.removesuffix(' credentials')} request was interrupted"
        ) from None
    try:
        return schema.model_validate_json(body)
    except ValidationError as exc:
        details = {
            "issues": [
                {"location": ["body", *error["loc"]], "type": error["type"]}
                for error in exc.errors(include_input=False, include_context=False, include_url=False)
            ]
        }
        raise ApiError(422, "invalid_request", "The request is invalid", details) from None


async def read_login(request: Request) -> Login:
    return await read_credential_json(request, Login, operation="login", label="sign-in credentials")


def _derive(password: str, salt: bytes) -> bytes:
    return hashlib.scrypt(password.encode(), salt=salt, n=2**15, r=8, p=1, maxmem=64 << 20, dklen=_HASH_BYTES)


def hash_password(password: str) -> str:
    if not 12 <= len(password) <= 1024:
        raise ValueError("Use a password of 12 to 1024 characters")
    salt = token_bytes(_SALT_BYTES)
    return f"scrypt${salt.hex()}${_derive(password, salt).hex()}"


def verify_password(password: str, encoded: str | None) -> bool:
    stored = encoded if encoded and _CREDENTIAL_PATTERN.fullmatch(encoded) else None
    _, salt, checksum = (stored or _NO_CREDENTIAL).split("$")
    valid = hmac.compare_digest(_derive(password, bytes.fromhex(salt)), bytes.fromhex(checksum))
    return valid and stored is not None


def limit_login_attempts(request: Request, body: Login) -> None:
    host = request.client.host if request.client else "unknown"
    now = monotonic()
    keys = ((host,), (host, str(body.company_id), body.username))
    with _attempt_lock:
        for key, limit in zip(keys, (60, 10), strict=True):
            attempts = _attempts.setdefault(key, deque())
            _attempts.move_to_end(key)
            while attempts and now - attempts[0] >= _ATTEMPT_WINDOW:
                attempts.popleft()
            if len(attempts) >= limit:
                raise ApiError(429, "login_throttled", "Too many sign-in attempts. Try again in one minute.")
            attempts.append(now)
        while len(_attempts) > _ATTEMPT_KEYS:
            _attempts.popitem(last=False)


@router.post(
    "/auth/login",
    response_model=LoginResult,
    operation_id="signIn",
    responses={413: {"model": ApiErrorBody}, 415: {"model": ApiErrorBody}},
    openapi_extra={
        "requestBody": {"required": True, "content": {"application/json": {"schema": Login.model_json_schema()}}}
    },
)
def login(body: Annotated[Login, Depends(read_login)], request: Request, response: Response, db: DbSession) -> dict:
    limit_login_attempts(request, body)
    user = db.scalar(
        select(AppUser)
        .join(CompanyMember, CompanyMember.user_id == AppUser.user_id)
        .where(
            AppUser.auth_subject == body.username,
            CompanyMember.company_id == body.company_id,
            CompanyMember.status == "active",
        )
    )
    if not verify_password(body.password.get_secret_value(), user.password_hash if user else None):
        raise ApiError(401, "invalid_credentials", "Company, username or password is incorrect")
    response.headers["Cache-Control"] = "no-store"
    return {"access_token": issue_token(body.username, body.company_id)}


@router.post("/auth/local-session", response_model=LoginResult, operation_id="createLocalPilotSession")
def local_session(request: Request, response: Response, db: DbSession) -> dict:
    pilot = require_local_pilot(request, minting=True)
    if (
        request.query_params
        or request.headers.get("content-length") not in (None, "0")
        or request.headers.get("transfer-encoding") is not None
    ):
        raise ApiError(422, "invalid_request", "The configured local pilot session takes no input")
    user = db.get(AppUser, pilot.user_id)
    if user is None or active_member(db, pilot.company_id, pilot.user_id) is None:
        raise ApiError(503, "local_pilot_unavailable", "The configured local operator must have an active membership")
    response.headers["Cache-Control"] = "no-store"
    return {"access_token": issue_token(user.auth_subject, pilot.company_id, local_pilot=True)}


@router.get("/me", response_model=Profile, operation_id="getProfile")
def profile(db: DbSession, actor: CurrentActor, response: Response) -> dict:
    company = db.get(Company, actor.company_id)
    user = db.get(AppUser, actor.user_id)
    response.headers["Cache-Control"] = "no-store"
    return {
        "company_id": actor.company_id,
        "company_name": company.name,
        "user_id": actor.user_id,
        "display_name": user.display_name,
        "role": actor.role,
    }
