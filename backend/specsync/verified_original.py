"""Provide verified, seekable reads of committed local originals."""

import os
from collections import OrderedDict
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from stat import S_ISREG
from tempfile import TemporaryFile
from threading import Lock
from typing import BinaryIO

from .models import SourceFile
from .storage import (
    COPY_BLOCK_BYTES,
    LocalObjectStore,
    SourceIntegrityError,
    object_key,
    require_free_space,
    verify_original_stream,
)

if os.name == "nt":
    import ctypes
    import msvcrt
    from ctypes import wintypes

    class _FileBasicInfo(ctypes.Structure):
        _fields_ = [
            ("creation_time", ctypes.c_longlong),
            ("access_time", ctypes.c_longlong),
            ("write_time", ctypes.c_longlong),
            ("change_time", ctypes.c_longlong),
            ("attributes", wintypes.DWORD),
        ]

    _kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    _open_file = _kernel.CreateFileW
    _open_file.argtypes = [
        wintypes.LPCWSTR,
        wintypes.DWORD,
        wintypes.DWORD,
        wintypes.LPVOID,
        wintypes.DWORD,
        wintypes.DWORD,
        wintypes.HANDLE,
    ]
    _open_file.restype = wintypes.HANDLE
    _get_basic_info = _kernel.GetFileInformationByHandleEx
    _get_basic_info.argtypes = [wintypes.HANDLE, ctypes.c_int, ctypes.POINTER(_FileBasicInfo), wintypes.DWORD]
    _get_basic_info.restype = wintypes.BOOL
    _close_handle = _kernel.CloseHandle
    _close_handle.argtypes = [wintypes.HANDLE]
    _close_handle.restype = wintypes.BOOL
    _INVALID_HANDLE = wintypes.HANDLE(-1).value
    _GENERIC_READ = 0x80000000
    _SHARE_READ = 1
    _OPEN_EXISTING = 3
    _FILE_BASIC_INFO = 0
    _OPEN_REPARSE_POINT = 0x00200000


_FileVersion = tuple[int, int, int, int, int]
_VerifiedFile = tuple[Path, str, _FileVersion]
_MAX_VERIFIED_FILES = 64
_verified: OrderedDict[_VerifiedFile, None] = OrderedDict()
_lock = Lock()


def _open_read_only(path: Path) -> int:
    if os.name != "nt":
        return os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    # Allow concurrent readers, and keep the opened bytes stable while verifying and serving them.
    handle = _open_file(str(path), _GENERIC_READ, _SHARE_READ, None, _OPEN_EXISTING, _OPEN_REPARSE_POINT, None)
    if handle == _INVALID_HANDLE:
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        return msvcrt.open_osfhandle(handle, os.O_RDONLY | os.O_BINARY | os.O_NOINHERIT)
    except OSError:
        _close_handle(handle)
        raise


def _version(descriptor: int, status: os.stat_result) -> _FileVersion | None:
    change_time = status.st_ctime_ns
    if os.name == "nt":
        # Windows stat's ctime represents creation time. Use the file's NTFS change time.
        basic_info = _FileBasicInfo()
        if not _get_basic_info(
            msvcrt.get_osfhandle(descriptor), _FILE_BASIC_INFO, ctypes.byref(basic_info), ctypes.sizeof(basic_info)
        ):
            return None
        if basic_info.attributes & 0x400:  # FILE_ATTRIBUTE_REPARSE_POINT
            raise OSError("The original is a reparse point")
        change_time = basic_info.change_time
    if not status.st_ino or not change_time:
        return None
    return status.st_dev, status.st_ino, status.st_size, status.st_mtime_ns, change_time


def _cached(key: _VerifiedFile) -> bool:
    with _lock:
        if key in _verified:
            _verified.move_to_end(key)
            return True
    return False


def _remember(key: _VerifiedFile) -> None:
    with _lock:
        _verified[key] = None
        _verified.move_to_end(key)
        if len(_verified) > _MAX_VERIFIED_FILES:
            _verified.popitem(last=False)


@contextmanager
def verified_original(source: SourceFile, storage_root: Path) -> Iterator[BinaryIO]:
    """Verify committed SHA-256 once per immutable file version and check the opened version on every read."""
    key = object_key(source.company_id, source.file_id)
    path = LocalObjectStore(storage_root).original_path(key)
    if source.object_key != key or path.resolve(strict=True) != path or not path.is_file():
        raise OSError("The original path is unavailable")
    descriptor = _open_read_only(path)
    with os.fdopen(descriptor, "rb") as original:
        status = os.fstat(descriptor)
        if not S_ISREG(status.st_mode):
            raise OSError("The original is not a regular file")
        if status.st_size != source.byte_size:
            raise SourceIntegrityError("The original length has changed")
        version = _version(descriptor, status)
        if version is None:
            # A filesystem without stable change metadata requires a private verified snapshot.
            require_free_space(storage_root, source.byte_size)
            with TemporaryFile(dir=storage_root, mode="w+b") as snapshot:
                remaining = source.byte_size
                while remaining and (block := original.read(min(COPY_BLOCK_BYTES, remaining))):
                    snapshot.write(block)
                    remaining -= len(block)
                if original.read(1):
                    raise SourceIntegrityError("The original exceeds the committed size")
                snapshot.seek(0)
                verify_original_stream(source, snapshot, source.byte_size - remaining)
                snapshot.seek(0)
                yield snapshot
            return

        cache_key = (path, source.sha256, version)
        was_verified = _cached(cache_key)
        if not was_verified:
            verify_original_stream(source, original, status.st_size)
            if _version(descriptor, os.fstat(descriptor)) != version:
                raise SourceIntegrityError("The original changed during verification")
            original.seek(0)
        yield original
        if _version(descriptor, os.fstat(descriptor)) != version:
            raise SourceIntegrityError("The original changed during reading")
        if not was_verified:
            _remember(cache_key)
