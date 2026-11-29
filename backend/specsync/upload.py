"""Stream multipart import originals within the storage and media budgets."""

from collections.abc import AsyncIterator
from contextlib import ExitStack, asynccontextmanager
from dataclasses import dataclass
from pathlib import Path
from tempfile import SpooledTemporaryFile
from typing import BinaryIO
from uuid import UUID

from fastapi import Request
from python_multipart import MultipartParser
from python_multipart.exceptions import MultipartParseError
from python_multipart.multipart import parse_options_header
from starlette.concurrency import run_in_threadpool
from starlette.requests import ClientDisconnect

from .auth import CurrentActor
from .common import ApiError, DbSession, IdempotencyKey
from .config import settings
from .storage import (
    COPY_BLOCK_BYTES,
    MAX_DOCUMENT_UPLOAD_BYTES,
    MAX_UPLOAD_BYTES,
    MAX_XLSX_UPLOAD_BYTES,
    is_storage_full,
    require_free_space,
)

SOURCE_MEDIA_TYPES = {
    ".csv": "text/csv",
    ".xlsx": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    ".pdf": "application/pdf",
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
}
MULTIPART_OVERHEAD_BYTES = 64 * 1024
UPLOAD_SPOOL_BYTES = 1024 * 1024
MAX_PART_HEADER_BYTES = 8 * 1024
MAX_SUPPLIER_FIELD_BYTES = 128
MAX_GOAL_LENGTH = 4000
MAX_GOAL_FIELD_BYTES = 4 * MAX_GOAL_LENGTH

IMPORT_UPLOAD_OPENAPI = {
    "requestBody": {
        "required": True,
        "content": {
            "multipart/form-data": {
                "schema": {
                    "type": "object",
                    "required": ["file"],
                    "properties": {
                        "file": {"type": "string", "format": "binary"},
                        "supplier_id": {"type": "string", "format": "uuid"},
                    },
                }
            }
        },
    }
}
TASK_UPLOAD_OPENAPI = {
    "requestBody": {
        "required": True,
        "content": {
            "multipart/form-data": {
                "schema": {
                    "type": "object",
                    "required": ["file", "goal"],
                    "properties": {
                        "file": {"type": "string", "format": "binary"},
                        "goal": {"type": "string", "minLength": 1, "maxLength": MAX_GOAL_LENGTH},
                    },
                }
            }
        },
    }
}


def upload_limit(content_type: str) -> int:
    if content_type == SOURCE_MEDIA_TYPES[".xlsx"]:
        return MAX_XLSX_UPLOAD_BYTES
    return MAX_UPLOAD_BYTES if content_type == SOURCE_MEDIA_TYPES[".csv"] else MAX_DOCUMENT_UPLOAD_BYTES


def too_large(max_bytes: int) -> ApiError:
    return ApiError(413, "upload_too_large", "The upload exceeds its size limit", {"max_bytes": max_bytes})


def insufficient_storage() -> ApiError:
    return ApiError(507, "insufficient_storage", "Free storage for the original and retry with the same key")


def _invalid_multipart(with_goal: bool) -> ApiError:
    message = (
        "Upload one original file and a request"
        if with_goal
        else "Upload one original file and an optional supplier ID"
    )
    return ApiError(422, "invalid_multipart", message)


def _invalid_goal() -> ApiError:
    return ApiError(422, "invalid_agent_input", f"Enter a request between 1 and {MAX_GOAL_LENGTH:,} characters")


def _filename_type(raw: bytes) -> tuple[str, str]:
    try:
        name = raw.decode("utf-8")
    except UnicodeDecodeError:
        name = raw.decode("latin-1")
    filename = name.replace("\\", "/").rsplit("/", 1)[-1]
    if not filename or len(filename) > 255 or any(ord(char) < 32 or ord(char) == 127 for char in filename):
        raise ApiError(422, "invalid_filename", "Provide a valid file name")
    extension = f".{filename.rsplit('.', 1)[-1].lower()}" if "." in filename else ""
    if extension not in SOURCE_MEDIA_TYPES:
        raise ApiError(422, "unsupported_file_type", "Use a .csv, .xlsx, .pdf, .png, or .jpeg original file")
    return filename, SOURCE_MEDIA_TYPES[extension]


@dataclass(frozen=True)
class ImportUpload:
    original: BinaryIO
    filename: str
    content_type: str
    supplier_id: UUID | None
    max_bytes: int
    byte_size: int
    goal: str | None = None


class _UploadReceiver:
    def __init__(self, stack: ExitStack, spool_dir: Path, *, with_goal: bool) -> None:
        self.stack = stack
        self.spool_dir = spool_dir
        self.with_goal = with_goal
        self.file: BinaryIO | None = None
        self.filename = ""
        self.content_type = ""
        self.file_limit = 0
        self.file_size = 0
        self.supplier_id: UUID | None = None
        self.goal: str | None = None
        self.metadata_seen = False
        self.finished = False
        self.on_part_begin()

    def parser(self, boundary: bytes) -> MultipartParser:
        return MultipartParser(
            boundary,
            {
                "on_part_begin": self.on_part_begin,
                "on_header_field": self.on_header_field,
                "on_header_value": self.on_header_value,
                "on_header_end": self.on_header_end,
                "on_headers_finished": self.on_headers_finished,
                "on_part_data": self.on_part_data,
                "on_part_end": self.on_part_end,
                "on_end": self.on_end,
            },
        )

    def on_part_begin(self) -> None:
        self.part_name = b""
        self.content_disposition: bytes | None = None
        self.header_name = bytearray()
        self.header_value = bytearray()
        self.header_bytes = 0
        self.metadata = bytearray()

    def _receive_header(self, target: bytearray, data: bytes, start: int, end: int) -> None:
        self.header_bytes += end - start
        if self.header_bytes > MAX_PART_HEADER_BYTES:
            raise _invalid_multipart(self.with_goal)
        target.extend(data[start:end])

    def on_header_field(self, data: bytes, start: int, end: int) -> None:
        self._receive_header(self.header_name, data, start, end)

    def on_header_value(self, data: bytes, start: int, end: int) -> None:
        self._receive_header(self.header_value, data, start, end)

    def on_header_end(self) -> None:
        if self.header_name.lower() == b"content-disposition":
            if self.content_disposition is not None:
                raise _invalid_multipart(self.with_goal)
            self.content_disposition = bytes(self.header_value)
        self.header_name.clear()
        self.header_value.clear()

    def on_headers_finished(self) -> None:
        disposition, options = parse_options_header(self.content_disposition)
        name = options.get(b"name")
        filename = options.get(b"filename")
        if disposition != b"form-data":
            raise _invalid_multipart(self.with_goal)
        if name == b"file" and filename is not None and self.file is None:
            self.filename, self.content_type = _filename_type(filename)
            self.file_limit = upload_limit(self.content_type)
            self.spool_dir.mkdir(parents=True, exist_ok=True)
            self.file = self.stack.enter_context(
                SpooledTemporaryFile(max_size=UPLOAD_SPOOL_BYTES, mode="w+b", dir=self.spool_dir)  # noqa: SIM115
            )
        elif name == (b"goal" if self.with_goal else b"supplier_id") and filename is None and not self.metadata_seen:
            self.metadata_seen = True
        else:
            raise _invalid_multipart(self.with_goal)
        self.part_name = name

    def on_part_data(self, data: bytes, start: int, end: int) -> None:
        size = end - start
        if self.part_name == b"file" and self.file is not None:
            new_size = self.file_size + size
            if new_size > self.file_limit:
                raise too_large(self.file_limit)
            if new_size > UPLOAD_SPOOL_BYTES:
                # Rollover must have room for earlier bytes held in memory as well.
                require_free_space(self.spool_dir, new_size if self.file_size <= UPLOAD_SPOOL_BYTES else size)
            self.file.write(memoryview(data)[start:end])
            self.file_size = new_size
        elif self.part_name == b"supplier_id":
            if len(self.metadata) + size > MAX_SUPPLIER_FIELD_BYTES:
                raise _invalid_multipart(self.with_goal)
            self.metadata.extend(data[start:end])
        elif self.part_name == b"goal":
            if len(self.metadata) + size > MAX_GOAL_FIELD_BYTES:
                raise _invalid_goal()
            self.metadata.extend(data[start:end])
        else:
            raise _invalid_multipart(self.with_goal)

    def on_part_end(self) -> None:
        if self.part_name == b"supplier_id":
            try:
                raw_id = self.metadata.decode("ascii").strip()
                self.supplier_id = UUID(raw_id) if raw_id else None
            except ValueError:
                raise ApiError(422, "invalid_request", "Provide a valid supplier ID") from None
        elif self.part_name == b"goal":
            try:
                goal = self.metadata.decode("utf-8").strip()
            except UnicodeDecodeError:
                raise _invalid_goal() from None
            if not 1 <= len(goal) <= MAX_GOAL_LENGTH or "\x00" in goal:
                raise _invalid_goal()
            self.goal = goal

    def on_end(self) -> None:
        self.finished = True

    def upload(self) -> ImportUpload:
        if not self.finished or self.file is None:
            raise _invalid_multipart(self.with_goal)
        if self.with_goal and self.goal is None:
            raise _invalid_goal()
        if self.file_size == 0:
            raise ApiError(422, "invalid_upload_size", "The original file is empty")
        self.file.seek(0)
        return ImportUpload(
            self.file, self.filename, self.content_type, self.supplier_id, self.file_limit, self.file_size, self.goal
        )


@asynccontextmanager
async def _receive_upload(request: Request, db: DbSession, *, with_goal: bool) -> AsyncIterator[ImportUpload]:
    max_file = max(MAX_XLSX_UPLOAD_BYTES, MAX_UPLOAD_BYTES, MAX_DOCUMENT_UPLOAD_BYTES)
    max_body = max_file + MULTIPART_OVERHEAD_BYTES
    raw_length = request.headers.get("content-length")
    if raw_length is not None:
        if not raw_length.isascii() or not raw_length.isdecimal() or len(raw_length) > 20:
            raise _invalid_multipart(with_goal)
        if int(raw_length) > max_body:
            raise too_large(max_file)
    media_type, options = parse_options_header(request.headers.get("content-type"))
    boundary = options.get(b"boundary")
    if media_type != b"multipart/form-data" or not boundary or len(boundary) > 128:
        raise _invalid_multipart(with_goal)

    # Authentication ran before reading the upload. Release its read lock and
    # database connection while receiving the body; creation rechecks membership.
    await run_in_threadpool(db.rollback)
    with ExitStack() as stack:
        receiver = _UploadReceiver(stack, settings.storage_dir / "upload-spool", with_goal=with_goal)
        parser = receiver.parser(boundary)
        total = 0
        try:
            async for chunk in request.stream():
                total += len(chunk)
                if total > max_body:
                    raise too_large(max_file)
                for start in range(0, len(chunk), COPY_BLOCK_BYTES):
                    await run_in_threadpool(parser.write, chunk[start : start + COPY_BLOCK_BYTES])
            parser.finalize()
            upload = await run_in_threadpool(receiver.upload)
        except (MultipartParseError, ClientDisconnect):
            raise _invalid_multipart(with_goal) from None
        except OSError as error:
            if is_storage_full(error):
                raise insufficient_storage() from None
            raise ApiError(503, "import_persistence_unavailable", "The upload could not be received") from None
        yield upload


async def read_import_upload(
    request: Request, db: DbSession, _actor: CurrentActor, _key: IdempotencyKey
) -> AsyncIterator[ImportUpload]:
    async with _receive_upload(request, db, with_goal=False) as upload:
        yield upload


async def read_task_upload(
    request: Request, db: DbSession, _actor: CurrentActor, _key: IdempotencyKey
) -> AsyncIterator[ImportUpload]:
    async with _receive_upload(request, db, with_goal=True) as upload:
        yield upload
