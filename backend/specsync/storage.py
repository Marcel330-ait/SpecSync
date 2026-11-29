"""Immutable original-file storage for a single-node M1 deployment."""

import errno
import hashlib
import os
import shutil
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import BinaryIO
from uuid import UUID

from sqlalchemy import func, select
from sqlalchemy.orm import Session, sessionmaker

from .models import SourceFile

COPY_BLOCK_BYTES = 1024 * 1024
MAX_UPLOAD_BYTES = 50 * 1024 * 1024
MAX_XLSX_UPLOAD_BYTES = 1024 * 1024 * 1024
MAX_DOCUMENT_UPLOAD_BYTES = 20 * 1024 * 1024


class SourceIntegrityError(OSError):
    """The stored bytes do not match the committed source metadata."""


def verify_original_stream(source: SourceFile, original: BinaryIO, size: int) -> None:
    if size != source.byte_size or hashlib.file_digest(original, "sha256").hexdigest() != source.sha256:
        raise SourceIntegrityError("The source bytes no longer match the committed SHA-256 and size")


class UploadSizeError(ValueError):
    """The original file is empty or exceeds the configured import limit."""


class UploadTooLarge(UploadSizeError):
    """The original exceeds its media limit."""


class InsufficientStorage(OSError):
    """The volume cannot hold the next copy of the original."""


def is_storage_full(error: OSError) -> bool:
    return (
        isinstance(error, InsufficientStorage)
        or error.errno in (errno.ENOSPC, getattr(errno, "EDQUOT", -1))
        or getattr(error, "winerror", None) in (39, 112)
    )


def require_free_space(directory: Path, size: int) -> None:
    if shutil.disk_usage(directory).free < size:
        raise InsufficientStorage(errno.ENOSPC, "Insufficient space for the import original")


@dataclass(frozen=True)
class StagedUpload:
    object_key: str
    path: Path
    size: int
    sha256: str


def _sync_directory(path: Path) -> None:
    # Windows exposes file flushes through fsync but does not allow this directory open.
    if os.name == "nt":
        return
    descriptor = os.open(path, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(descriptor)
    finally:
        os.close(descriptor)


def object_key(company_id: UUID, file_id: UUID) -> str:
    return f"{company_id}/{file_id}"


def _object_parts(key: str) -> tuple[str, str]:
    tenant, delimiter, identifier = key.partition("/")
    if not delimiter or object_key(UUID(tenant), UUID(identifier)) != key:
        raise ValueError("Invalid original object key")
    return tenant, identifier


def _lock_number(key: str) -> int:
    digest = hashlib.sha256(f"specsync-source:{key}".encode()).digest()
    return int.from_bytes(digest[:8], "big", signed=True)


def lock_upload(db: Session, key: str) -> None:
    """Serialize creation and orphan maintenance for this exact object."""
    db.execute(select(func.pg_advisory_xact_lock(_lock_number(key))))


class LocalObjectStore:
    def __init__(self, root: Path):
        self.root = Path(root)

    def _path(self, bucket: str, key: str) -> Path:
        return self.root.joinpath(bucket, *_object_parts(key))

    def original_path(self, key: str) -> Path:
        return self._path("originals", key)

    def _prepare_parent(self, path: Path) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)

    @contextmanager
    def stage(
        self, key: str, incoming: BinaryIO, *, max_bytes: int = MAX_UPLOAD_BYTES, byte_size: int | None = None
    ) -> Iterator[StagedUpload]:
        path = self._path("staging", key)
        self._prepare_parent(path)
        if byte_size is not None:
            require_free_space(path.parent, byte_size)
        created = False
        digest = hashlib.sha256()
        total = 0
        try:
            with path.open("xb") as staged:
                created = True
                while block := incoming.read(min(COPY_BLOCK_BYTES, max_bytes - total + 1)):
                    total += len(block)
                    if total > max_bytes:
                        raise UploadTooLarge("The original file exceeds its upload limit")
                    staged.write(block)
                    digest.update(block)
                if total == 0:
                    raise UploadSizeError("The original file is empty")
                if byte_size is not None and total != byte_size:
                    raise OSError("Staged original length does not match the multipart stream")
            yield StagedUpload(key, path, total, digest.hexdigest())
        finally:
            if created:
                path.unlink(missing_ok=True)

    def publish(self, staged: StagedUpload) -> None:
        """Finalize the bytes before making the object discoverable in PostgreSQL."""
        target = self.original_path(staged.object_key)
        self._prepare_parent(target)
        require_free_space(target.parent, staged.size)
        # Exclusive creation is portable across NTFS and Docker's shared filesystems.
        # Partial writes are invisible to the API because metadata is committed later.
        created = False
        try:
            with staged.path.open("rb") as source, target.open("xb") as destination:
                created = True
                shutil.copyfileobj(source, destination, COPY_BLOCK_BYTES)
                destination.flush()
                os.fsync(destination.fileno())
                if os.fstat(destination.fileno()).st_size != staged.size:
                    raise OSError("Published original length does not match the staged upload")
            for directory in (target.parent, target.parent.parent, self.root):
                _sync_directory(directory)
        except OSError:
            if created:
                target.unlink(missing_ok=True)
            raise

    def candidates(self) -> Iterator[tuple[str, Path]]:
        for bucket in ("staging", "originals"):
            directory = self.root / bucket
            if not directory.is_dir() or directory.is_symlink():
                continue
            for tenant in directory.iterdir():
                if not tenant.is_dir() or tenant.is_symlink():
                    continue
                for entry in tenant.iterdir():
                    if not entry.is_file() or entry.is_symlink():
                        continue
                    key = f"{tenant.name}/{entry.name}"
                    try:
                        _object_parts(key)
                    except ValueError:
                        continue
                    yield key, entry


def collect_orphans(
    factory: sessionmaker[Session],
    storage: LocalObjectStore,
    *,
    cutoff_timestamp: float,
    prune: bool = False,
) -> list[dict[str, str]]:
    """Report/reclaim aged, unreferenced objects while excluding active uploads."""
    found = []
    for key, path in storage.candidates():
        with factory.begin() as db:
            if not db.scalar(select(func.pg_try_advisory_xact_lock(_lock_number(key)))):
                continue
            if db.scalar(select(SourceFile.file_id).where(SourceFile.object_key == key)) is not None:
                continue
            try:
                if path.stat().st_mtime >= cutoff_timestamp:
                    continue
                if prune:
                    path.unlink()
            except FileNotFoundError:
                continue
            found.append({"object_key": key, "bucket": path.parent.parent.name})
    return found
