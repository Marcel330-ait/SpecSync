"""Authenticated keyset positions scoped to the repository query that issued them."""

import json
from base64 import b64decode, urlsafe_b64encode
from hmac import compare_digest, digest
from typing import Any

from .common import ApiError
from .config import settings


def encode_cursor(scope: tuple[str | None, ...], position: tuple[int | str, ...]) -> str:
    payload = json.dumps([scope, position], separators=(",", ":")).encode()
    signature = digest(settings.jwt_secret.encode(), payload, "sha256")
    return urlsafe_b64encode(payload + signature).decode().rstrip("=")


def decode_cursor(cursor: str | None, scope: tuple[str | None, ...]) -> list[Any] | None:
    if cursor is None:
        return None
    try:
        combined = b64decode(cursor + "=" * (-len(cursor) % 4), altchars=b"-_", validate=True)
        payload, signature = combined[:-32], combined[-32:]
        expected = digest(settings.jwt_secret.encode(), payload, "sha256")
        if not compare_digest(signature, expected):
            raise ValueError
        actual_scope, position = json.loads(payload)
        if actual_scope != list(scope) or not isinstance(position, list):
            raise ValueError
        return position
    except (TypeError, ValueError) as exc:
        raise invalid_cursor() from exc


def invalid_cursor() -> ApiError:
    return ApiError(422, "invalid_cursor", "Supply a valid cursor from the same results and filters")
