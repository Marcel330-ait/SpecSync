"""Expose only bounded structural OOXML parts to workbook readers."""

import posixpath
from collections.abc import Iterator
from contextlib import contextmanager, nullcontext
from pathlib import Path
from struct import Struct
from typing import BinaryIO
from zipfile import ZIP_DEFLATED, ZIP_STORED, BadZipFile, ZipFile, ZipInfo

from defusedxml.ElementTree import fromstring
from openpyxl.reader.excel import ExcelReader
from openpyxl.workbook.workbook import Workbook

from .storage import MAX_XLSX_UPLOAD_BYTES

MAX_STRUCTURAL_MEMBERS = 5_000
MAX_STRUCTURAL_BYTES = 192 * 1024 * 1024
MAX_STRUCTURAL_MEMBER_BYTES = 128 * 1024 * 1024
MAX_EAGER_PART_BYTES = 16 * 1024 * 1024
# Image declarations have a separate expansion budget. This reader never opens them.
MAX_MEDIA_EXPANDED_BYTES = 2 * 1024 * 1024 * 1024
MAX_CENTRAL_DIRECTORY_BYTES = 4 * 1024 * 1024
_MANIFEST = "[Content_Types].xml"
_MANIFEST_BYTES = 1024 * 1024
_CONTENT_TYPES = "{http://schemas.openxmlformats.org/package/2006/content-types}"
_WORKSHEET_TYPE = "application/vnd.openxmlformats-officedocument.spreadsheetml.worksheet+xml"
_ZIP_END = b"PK\x05\x06"
_ZIP64_LOCATOR = b"PK\x06\x07"
_ZIP_DIRECTORY_FIELDS = Struct("<4s4H2IH")
_IMAGE_TYPES = {
    ".bmp": "image/bmp",
    ".gif": "image/gif",
    ".jpeg": "image/jpeg",
    ".jpg": "image/jpeg",
    ".png": "image/png",
    ".svg": "image/svg+xml",
    ".tif": "image/tiff",
    ".tiff": "image/tiff",
    ".webp": "image/webp",
}


class XlsxStructureError(RuntimeError):
    def __init__(self, reason: str, message: str):
        super().__init__(message)
        self.reason = reason


def _check_directory(stream: BinaryIO, max_members: int) -> None:
    stream.seek(0, 2)
    size = stream.tell()
    if size > MAX_XLSX_UPLOAD_BYTES:
        raise XlsxStructureError("layout_limits", "The workbook exceeds its compressed size limit")
    tail_start = max(0, size - 65_557)
    stream.seek(tail_start)
    tail = stream.read(size - tail_start)
    offset = tail.rfind(_ZIP_END)
    if offset < 0 or len(tail) - offset < _ZIP_DIRECTORY_FIELDS.size:
        raise BadZipFile("The workbook has no ZIP directory")
    _, disk, first_disk, entries_on_disk, entries, directory_size, directory_start, comment_size = (
        _ZIP_DIRECTORY_FIELDS.unpack_from(tail, offset)
    )
    if (
        disk
        or first_disk
        or entries_on_disk != entries
        or len(tail) - offset != _ZIP_DIRECTORY_FIELDS.size + comment_size
        or directory_start + directory_size > tail_start + offset
    ):
        raise BadZipFile("The workbook ZIP directory is invalid")
    if tail_start + offset >= 20:
        stream.seek(tail_start + offset - 20)
        if stream.read(4) == _ZIP64_LOCATOR:
            raise BadZipFile("ZIP64 central directories are outside this XLSX profile")
    if entries > max_members or directory_size > MAX_CENTRAL_DIRECTORY_BYTES:
        raise XlsxStructureError("layout_limits", "The workbook ZIP directory exceeds its entry or size budget")


def _validate_part_name(name: str) -> None:
    if not name or "\\" in name or "\x00" in name or any(part in {"", ".", ".."} for part in name.split("/")):
        raise BadZipFile("An XLSX package part has an invalid name")


def _content_types(xml: bytes) -> tuple[dict[str, str], dict[str, str]]:
    root = fromstring(xml)
    if root.tag != f"{_CONTENT_TYPES}Types":
        raise BadZipFile("The workbook has an invalid content types manifest")
    defaults = {}
    overrides = {}
    for declaration in root:
        content_type = declaration.get("ContentType", "").strip().lower()
        if not content_type or len(content_type) > 200:
            raise BadZipFile("A workbook content type has an invalid value")
        if declaration.tag == f"{_CONTENT_TYPES}Default":
            extension = declaration.get("Extension", "").lower()
            if not extension.isascii() or not extension.isalnum() or extension in defaults:
                raise BadZipFile("A workbook default content type is invalid or repeated")
            defaults[extension] = content_type
        elif declaration.tag == f"{_CONTENT_TYPES}Override":
            name = declaration.get("PartName", "")
            if not name.startswith("/"):
                raise BadZipFile("A workbook content type override has an invalid position")
            part = name[1:]
            _validate_part_name(part)
            if part in overrides:
                raise BadZipFile("A workbook content type override is repeated")
            overrides[part] = content_type
    return defaults, overrides


class StructuralArchive(ZipFile):
    """Reject image reads even if a workbook relationship points to an image part."""

    def __init__(self, stream: BinaryIO, *, max_members: int, max_expanded_bytes: int, max_member_bytes: int):
        self._media: set[str] = set()
        _check_directory(stream, max_members)
        super().__init__(stream)
        try:
            self._validate(max_members, max_expanded_bytes, max_member_bytes)
        except BaseException:
            self.close()
            raise

    def _validate(self, max_members: int, max_expanded_bytes: int, max_member_bytes: int) -> None:
        entries = self.infolist()
        if len(entries) > max_members:
            raise XlsxStructureError("layout_limits", "The workbook contains too many archive entries")
        if len(self.NameToInfo) != len(entries) or any(entry.flag_bits & 1 for entry in entries):
            raise BadZipFile("Provide an unencrypted workbook with unique internal parts")
        if any(entry.compress_type not in (ZIP_STORED, ZIP_DEFLATED) for entry in entries):
            raise XlsxStructureError("unsupported_zip_compression", "The workbook uses unsupported ZIP compression")
        manifest = self.getinfo(_MANIFEST)
        if manifest.file_size > _MANIFEST_BYTES:
            raise XlsxStructureError("layout_limits", "The workbook content types manifest exceeds its byte budget")
        defaults, overrides = _content_types(self.read(manifest))
        structural_size = media_size = 0
        for entry in entries:
            name = entry.orig_filename.removesuffix("/") if entry.is_dir() else entry.orig_filename
            _validate_part_name(name)
            suffix = posixpath.splitext(entry.filename)[1].lower()
            content_type = overrides.get(entry.filename, defaults.get(suffix[1:]))
            if (
                entry.filename.startswith("xl/media/")
                and suffix in _IMAGE_TYPES
                and content_type == _IMAGE_TYPES[suffix]
            ):
                self._media.add(entry.filename)
                media_size += entry.file_size
                continue
            structural_size += entry.file_size
            limit = max_member_bytes if content_type == _WORKSHEET_TYPE else min(max_member_bytes, MAX_EAGER_PART_BYTES)
            if entry.file_size > limit:
                raise XlsxStructureError("layout_limits", "A structural workbook part exceeds its expansion budget")
        if structural_size > max_expanded_bytes or media_size > MAX_MEDIA_EXPANDED_BYTES:
            raise XlsxStructureError("layout_limits", "The workbook archive exceeds its expansion budget")

    def read(self, name, pwd=None):
        member = name if isinstance(name, ZipInfo) else self.getinfo(name)
        if member.file_size > MAX_EAGER_PART_BYTES:
            raise XlsxStructureError("layout_limits", "The workbook requested a large part without streaming")
        return super().read(name, pwd)

    def open(self, name, mode="r", pwd=None, *, force_zip64=False):
        filename = name.filename if isinstance(name, ZipInfo) else name
        if filename in self._media:
            raise XlsxStructureError("unreadable_source", "A structural workbook reference points to an embedded image")
        return super().open(name, mode, pwd, force_zip64=force_zip64)


@contextmanager
def open_structural_archive(
    source: Path | BinaryIO,
    *,
    max_members: int = MAX_STRUCTURAL_MEMBERS,
    max_expanded_bytes: int = MAX_STRUCTURAL_BYTES,
    max_member_bytes: int = MAX_STRUCTURAL_MEMBER_BYTES,
) -> Iterator[StructuralArchive]:
    """Read a local XLSX with independent structural and embedded-image budgets."""
    with (
        source.open("rb") if isinstance(source, Path) else nullcontext(source) as stream,
        StructuralArchive(
            stream, max_members=max_members, max_expanded_bytes=max_expanded_bytes, max_member_bytes=max_member_bytes
        ) as archive,
    ):
        yield archive


class _StructuralExcelReader(ExcelReader):
    def __init__(self, archive: StructuralArchive):
        # openpyxl's constructor would open a second ZipFile without the structural guard.
        self.archive = archive
        self.valid_files = archive.namelist()
        self.read_only = True
        self.keep_vba = self.data_only = self.keep_links = self.rich_text = False
        self.shared_strings = []

    def read_chartsheet(self, sheet, rel):
        # openpyxl reads drawing assets for chartsheets even in read-only mode.
        return None


def read_structural_workbook(archive: StructuralArchive) -> Workbook:
    """Initialize a read-only workbook on the same guarded archive and retain literal formulas."""
    reader = _StructuralExcelReader(archive)
    reader.read()
    return reader.wb
