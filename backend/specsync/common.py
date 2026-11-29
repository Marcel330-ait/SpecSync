import hashlib
import json
from collections.abc import Callable, Iterator
from contextvars import ContextVar
from typing import TYPE_CHECKING, Annotated
from uuid import UUID

from fastapi import Depends, Header, Request
from fastapi.encoders import jsonable_encoder
from sqlalchemy import func, select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.orm import Session

from .models import AuditLog, IdempotencyRecord

if TYPE_CHECKING:
    from .auth import Actor


trace_id = ContextVar("trace_id", default=None)


class ApiError(Exception):
    def __init__(self, status: int, code: str, message: str, details: dict | None = None) -> None:
        super().__init__(message)
        self.status = status
        self.code = code
        self.message = message
        self.details = details


def get_session(request: Request) -> Iterator[Session]:
    with request.app.state.session_factory() as session:
        yield session


DbSession = Annotated[Session, Depends(get_session)]
IdempotencyKey = Annotated[str, Header(alias="Idempotency-Key", min_length=8, max_length=200)]


def idempotent(
    db: Session,
    actor: "Actor",
    operation_scope: str,
    key: str,
    payload: object,
    execute: Callable[[], dict],
) -> dict:
    document = jsonable_encoder({"actor": actor.user_id, "payload": payload})
    try:
        canonical = json.dumps(document, sort_keys=True, separators=(",", ":"), allow_nan=False)
    except ValueError as exc:
        raise ApiError(422, "invalid_payload", "Request values must be valid JSON") from exc
    request_hash = hashlib.sha256(canonical.encode()).hexdigest()
    db.execute(
        insert(IdempotencyRecord)
        .values(
            company_id=actor.company_id,
            operation_scope=operation_scope,
            idempotency_key=key,
            request_sha256=request_hash,
        )
        .on_conflict_do_nothing(index_elements=["company_id", "operation_scope", "idempotency_key"])
    )
    record = db.execute(
        select(IdempotencyRecord)
        .where(
            IdempotencyRecord.company_id == actor.company_id,
            IdempotencyRecord.operation_scope == operation_scope,
            IdempotencyRecord.idempotency_key == key,
        )
        .with_for_update()
    ).scalar_one()
    if record.request_sha256 != request_hash:
        raise ApiError(409, "idempotency_conflict", "This key belongs to a different request")
    if record.status == "succeeded":
        return record.response_payload
    result = jsonable_encoder(execute())
    record.status = "succeeded"
    record.response_payload = result
    record.updated_at = func.now()
    return result


def audit(
    db: Session,
    actor: "Actor",
    action: str,
    entity_type: str,
    entity_id: UUID,
    *,
    before: dict | None = None,
    after: dict | None = None,
    request_id: str | None = None,
) -> None:
    db.add(
        AuditLog(
            company_id=actor.company_id,
            actor_user_id=actor.user_id,
            action=action,
            entity_type=entity_type,
            entity_id=entity_id,
            before_data=jsonable_encoder(before),
            after_data=jsonable_encoder(after),
            request_id=request_id or trace_id.get(),
        )
    )
