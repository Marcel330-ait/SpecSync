"""Lossless, bounded access to pictures stored in an authorized XLSX original."""

import os
from collections import defaultdict
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from hashlib import sha256
from io import BytesIO
from pathlib import PurePosixPath
from posixpath import normpath
from struct import unpack_from
from threading import BoundedSemaphore
from typing import Annotated, BinaryIO, Literal
from urllib.parse import unquote, urlsplit
from uuid import UUID
from xml.etree.ElementTree import Element, ParseError
from zipfile import ZIP_DEFLATED, ZIP_STORED, BadZipFile, ZipFile, ZipInfo
from zlib import error as DeflateError

from defusedxml.common import DefusedXmlException
from defusedxml.ElementTree import fromstring, iterparse
from fastapi import APIRouter, Path, Query, Response
from PIL import Image, ImageOps
from pydantic import BaseModel

from .auth import CurrentActor
from .common import ApiError, DbSession
from .config import settings
from .ingestion import _source_for_tenant
from .models import SourceFile
from .storage import MAX_XLSX_UPLOAD_BYTES, SourceIntegrityError
from .upload import SOURCE_MEDIA_TYPES
from .verified_original import verified_original
from .xlsx_structure import MAX_STRUCTURAL_BYTES, MAX_STRUCTURAL_MEMBER_BYTES

router = APIRouter(tags=["Import"])
MAX_ARCHIVE_MEMBERS = 5000
MAX_CENTRAL_DIRECTORY_BYTES = 2 * 1024 * 1024
END_OF_DIRECTORY = b"PK\x05\x06"
MAX_IMAGES_PER_PAGE = 8
MAX_IMAGE_BYTES = 16 * 1024 * 1024
MAX_IMAGE_SIDE = 6000
MAX_IMAGE_PIXELS = 25_000_000
THUMBNAIL_SIDE = 640
MAX_THUMBNAIL_BYTES = 2 * 1024 * 1024
MAX_XML_PART_BYTES = 8 * 1024 * 1024
MAX_TOTAL_XML_BYTES = 20 * 1024 * 1024
MAX_WORKSHEET_DEPTH = 64
MAX_PLACEMENTS = 16_384
MAX_PLACEMENTS_PER_IMAGE = 24
MAX_SHEETS = 256
IMAGE_SLOTS = BoundedSemaphore(value=2)
IMAGE_SLOT_WAIT_SECONDS = 3.0
WORKBOOK = "xl/workbook.xml"
MEDIA_PREFIX = "xl/media/"
PACKAGE_REL = ("http://schemas.openxmlformats.org/package/2006/relationships",)
OFFICE_REL = (
    "http://schemas.openxmlformats.org/officeDocument/2006/relationships",
    "http://purl.oclc.org/ooxml/officeDocument/relationships",
)
SPREADSHEET = (
    "http://schemas.openxmlformats.org/spreadsheetml/2006/main",
    "http://purl.oclc.org/ooxml/spreadsheetml/main",
)
DRAWING = (
    "http://schemas.openxmlformats.org/drawingml/2006/spreadsheetDrawing",
    "http://purl.oclc.org/ooxml/drawingml/spreadsheetDrawing",
)
GRAPHIC = ("http://schemas.openxmlformats.org/drawingml/2006/main", "http://purl.oclc.org/ooxml/drawingml/main")
MEDIA_TYPE = {".png": ("PNG", "image/png"), ".jpg": ("JPEG", "image/jpeg"), ".jpeg": ("JPEG", "image/jpeg")}
INVALID_PACKAGE = (BadZipFile, DeflateError, DefusedXmlException, ParseError, UnicodeError, ValueError, RuntimeError)
INLINE_IMAGE_TYPE = Literal["image/png", "image/jpeg"]
PRIVATE = {"Cache-Control": "private, no-store", "X-Content-Type-Options": "nosniff"}


class ImagePlacement(BaseModel):
    sheet: str
    row: int
    column: int


class WorkbookImage(BaseModel):
    image_id: str
    position: int
    content_type: INLINE_IMAGE_TYPE
    byte_size: int
    width: int
    height: int
    placements: list[ImagePlacement]


class WorkbookImages(BaseModel):
    file_id: UUID
    images: list[WorkbookImage]
    total_count: int
    offset: int
    next_offset: int | None
    unsupported_count: int
    placement_incomplete: bool


class PackageLimit(ValueError):
    """The package or a part exceeds the supported reader bounds."""


def _unavailable(file_id: UUID, reason: str) -> ApiError:
    return ApiError(
        422,
        "source_images_unavailable",
        "Embedded image preview is unavailable for this workbook. Download the original to inspect it.",
        {"reason": reason, "download_path": f"/api/v1/source-files/{file_id}/download"},
    )


def _verify_directory_bounds(original: BinaryIO, size: int) -> None:
    # Bound the directory before ZipFile allocates an index for every member.
    tail_size = min(size, 65_557)
    original.seek(-tail_size, os.SEEK_END)
    tail = original.read(tail_size)
    record = tail.rfind(END_OF_DIRECTORY, 0, len(tail) - 18)
    if record < 0:
        raise BadZipFile("Missing central directory record")
    disk, first_disk, disk_members, count, length, offset, comment_length = unpack_from("<4H2IH", tail, record + 4)
    if disk or first_disk or disk_members != count or record + 22 + comment_length != len(tail):
        raise BadZipFile("Unsupported central directory record")
    if count > MAX_ARCHIVE_MEMBERS or length > MAX_CENTRAL_DIRECTORY_BYTES:
        raise PackageLimit("archive_directory")
    if offset + length != size - tail_size + record:
        raise BadZipFile("Invalid central directory boundary")


@contextmanager
def _authorized_package(source: SourceFile) -> Iterator[ZipFile]:
    if source.content_type != SOURCE_MEDIA_TYPES[".xlsx"]:
        raise _unavailable(source.file_id, "unsupported_media_type")
    if source.byte_size > MAX_XLSX_UPLOAD_BYTES:
        raise _unavailable(source.file_id, "source_too_large")
    if not IMAGE_SLOTS.acquire(timeout=IMAGE_SLOT_WAIT_SECONDS):
        raise ApiError(
            429,
            "source_images_unavailable",
            "Embedded image previews are busy. Wait a moment, then retry.",
            {"reason": "preview_busy"},
        )
    try:
        with verified_original(source, settings.storage_dir.resolve()) as original:
            _verify_directory_bounds(original, source.byte_size)
            original.seek(0)
            with ZipFile(original) as archive:
                names = archive.namelist()
                if len(names) > MAX_ARCHIVE_MEMBERS:
                    raise PackageLimit("archive_member_count")
                if len(set(names)) != len(names) or WORKBOOK not in names:
                    raise ValueError("Invalid workbook package")
                yield archive
    except SourceIntegrityError as error:
        raise _unavailable(source.file_id, "integrity_mismatch") from error
    except PackageLimit as error:
        raise _unavailable(source.file_id, "layout_limits") from error
    except INVALID_PACKAGE as error:
        raise _unavailable(source.file_id, "unreadable_source") from error
    except OSError as error:
        raise _unavailable(source.file_id, "original_unavailable") from error
    finally:
        IMAGE_SLOTS.release()


def _read_part(archive: ZipFile, info: ZipInfo, limit: int) -> bytes:
    if info.file_size > limit:
        raise PackageLimit("part_size")
    if info.compress_type not in (ZIP_STORED, ZIP_DEFLATED) or info.flag_bits & 1:
        raise ValueError("Unsupported ZIP member")
    with archive.open(info) as part:
        raw = part.read(limit + 1)
    if len(raw) > limit or len(raw) != info.file_size:
        raise PackageLimit("part_size")
    return raw


def _tagged(tag: str, choices: tuple[str, ...], local_name: str) -> bool:
    return tag in tuple(f"{{{namespace}}}{local_name}" for namespace in choices)


def _child(element: Element, namespaces: tuple[str, ...], local: str) -> Element | None:
    return next((node for node in element if _tagged(node.tag, namespaces, local)), None)


def _attribute(element: Element, local: str) -> str | None:
    return next((element.attrib[name] for ns in OFFICE_REL if (name := f"{{{ns}}}{local}") in element.attrib), None)


def _internal_part(parent: str, target: str) -> str | None:
    if len(target) > 512 or "\\" in target:
        return None
    path = unquote(target, errors="strict")
    if any(character in path for character in ("\\", "%", "\x00", "?", "#")) or path.startswith("//"):
        return None
    parsed = urlsplit(path)
    if parsed.scheme or parsed.netloc:
        return None
    part = normpath(path[1:] if path.startswith("/") else f"{PurePosixPath(parent).parent}/{path}")
    return part if part.startswith("xl/") else None


@dataclass
class Markup:
    archive: ZipFile
    bytes_left: int = MAX_TOTAL_XML_BYTES
    worksheet_bytes_left: int = MAX_STRUCTURAL_BYTES

    def read(self, part: str) -> Element:
        info = self.archive.getinfo(part)
        raw = _read_part(self.archive, info, min(self.bytes_left, MAX_XML_PART_BYTES))
        self.bytes_left -= len(raw)
        return fromstring(raw, forbid_dtd=True, forbid_entities=True, forbid_external=True)

    def relationships(self, part: str, relationship_type: str) -> dict[str, str]:
        path = PurePosixPath(part)
        rels = str(path.parent / "_rels" / (path.name + ".rels"))
        if rels not in self.archive.NameToInfo:
            return {}
        root = self.read(rels)
        if not _tagged(root.tag, PACKAGE_REL, "Relationships"):
            raise ValueError("Invalid workbook relationships")
        seen: set[str] = set()
        result: dict[str, str] = {}
        for node in root:
            identifier = node.get("Id")
            if not _tagged(node.tag, PACKAGE_REL, "Relationship") or not identifier:
                continue
            if identifier in seen:
                raise ValueError("Duplicate relationship identifier")
            seen.add(identifier)
            if node.get("TargetMode", "Internal") != "Internal" or not _tagged_relationship(node, relationship_type):
                continue
            target = _internal_part(part, node.get("Target", ""))
            if target:
                result[identifier] = target
        return result

    def worksheet_drawing_ids(self, part: str) -> Iterator[str]:
        info = self.archive.getinfo(part)
        if info.file_size > min(self.worksheet_bytes_left, MAX_STRUCTURAL_MEMBER_BYTES):
            raise PackageLimit("worksheet_size")
        if info.compress_type not in (ZIP_STORED, ZIP_DEFLATED) or info.flag_bits & 1:
            raise ValueError("Unsupported worksheet ZIP member")
        self.worksheet_bytes_left -= info.file_size

        stack: list[Element] = []
        with self.archive.open(info) as worksheet:
            for event, element in iterparse(
                worksheet, events=("start", "end"), forbid_dtd=True, forbid_entities=True, forbid_external=True
            ):
                if event == "start":
                    if not stack and not _tagged(element.tag, SPREADSHEET, "worksheet"):
                        raise ValueError("Invalid worksheet")
                    if len(stack) >= MAX_WORKSHEET_DEPTH:
                        raise PackageLimit("worksheet_depth")
                    stack.append(element)
                    continue
                stack.pop()
                if (
                    len(stack) == 1
                    and _tagged(element.tag, SPREADSHEET, "drawing")
                    and (reference := _attribute(element, "id"))
                ):
                    yield reference
                if stack:
                    stack[-1].remove(element)
                element.clear()


def _tagged_relationship(node: Element, name: str) -> bool:
    return node.get("Type") in tuple(f"{namespace}/{name}" for namespace in OFFICE_REL)


def _anchor_position(anchor: Element, sheet: str) -> ImagePlacement | None:
    marker = _child(anchor, DRAWING, "from")
    if marker is None:
        return None
    fields = (_child(marker, DRAWING, "row"), _child(marker, DRAWING, "col"))
    values = [field.text if field is not None and field.text else "" for field in fields]
    if not all(value.isascii() and value.isdecimal() and len(value) <= 7 for value in values):
        return None
    row, column = (int(value) + 1 for value in values)
    if not (1 <= row <= 1_048_576 and 1 <= column <= 16_384):
        return None
    return ImagePlacement(sheet=sheet, row=row, column=column)


def _drawing_placements(markup: Markup, part: str, sheet: str) -> Iterator[tuple[str, ImagePlacement]]:
    root = markup.read(part)
    if not _tagged(root.tag, DRAWING, "wsDr"):
        raise ValueError("Invalid worksheet drawing")
    pictures = markup.relationships(part, "image")
    for anchor in root:
        if not (_tagged(anchor.tag, DRAWING, "oneCellAnchor") or _tagged(anchor.tag, DRAWING, "twoCellAnchor")):
            continue
        location = _anchor_position(anchor, sheet)
        picture = _child(anchor, DRAWING, "pic")
        if picture is None or location is None:
            continue
        fill = _child(picture, DRAWING, "blipFill")
        blip = _child(fill, GRAPHIC, "blip") if fill is not None else None
        target = pictures.get(_attribute(blip, "embed") or "") if blip is not None else None
        if target:
            yield target, location


def _sheet_placements(markup: Markup) -> Iterator[tuple[str, ImagePlacement]]:
    root = markup.read(WORKBOOK)
    sheets = _child(root, SPREADSHEET, "sheets")
    if not _tagged(root.tag, SPREADSHEET, "workbook") or sheets is None:
        raise ValueError("Invalid workbook")
    if len(sheets) > MAX_SHEETS:
        raise PackageLimit("sheet_count")
    sheet_parts = markup.relationships(WORKBOOK, "worksheet")
    for sheet in sheets:
        title = sheet.get("name", "")
        part = sheet_parts.get(_attribute(sheet, "id") or "")
        if not (_tagged(sheet.tag, SPREADSHEET, "sheet") and 0 < len(title) <= 128 and part):
            continue
        relationships = markup.relationships(part, "drawing")
        if not relationships:
            continue
        for reference in markup.worksheet_drawing_ids(part):
            if drawing := relationships.get(reference):
                yield from _drawing_placements(markup, drawing, title)


def _asset_parts(archive: ZipFile) -> list[ZipInfo]:
    return [
        part
        for part in archive.infolist()
        if part.filename.startswith(MEDIA_PREFIX)
        and not part.is_dir()
        and "/" not in part.filename.removeprefix(MEDIA_PREFIX)
        and "\\" not in part.filename
    ]


def _image_id(part: ZipInfo) -> str:
    return sha256(part.filename.encode()).hexdigest()


def _thumbnail(image: Image.Image, format_name: str) -> bytes:
    image.thumbnail((THUMBNAIL_SIDE, THUMBNAIL_SIDE), Image.Resampling.LANCZOS)
    ImageOps.exif_transpose(image, in_place=True)
    with image.convert("RGBA" if format_name == "PNG" else "RGB") as preview, BytesIO() as output:
        preview.info.clear()
        preview.save(output, format_name)
        if output.tell() > MAX_THUMBNAIL_BYTES:
            raise PackageLimit("thumbnail_size")
        return output.getvalue()


def _raster(
    archive: ZipFile, part: ZipInfo, position: int, *, read: Literal["metadata", "original", "thumbnail"] = "metadata"
) -> tuple[WorkbookImage, bytes | None] | None:
    choice = MEDIA_TYPE.get(PurePosixPath(part.filename).suffix.lower())
    if not choice:
        return None
    format_name, media_type = choice
    try:
        raw = _read_part(archive, part, MAX_IMAGE_BYTES)
        with Image.open(BytesIO(raw), formats=(format_name,)) as image:
            width, height = image.size
            if not (
                0 < width <= MAX_IMAGE_SIDE
                and 0 < height <= MAX_IMAGE_SIDE
                and width * height <= MAX_IMAGE_PIXELS
                and not getattr(image, "is_animated", False)
            ):
                return None
            payload = None
            if read == "thumbnail":
                payload = _thumbnail(image, format_name)
            elif read == "original":
                image.load()
                payload = raw
            else:
                image.verify()
    except (*INVALID_PACKAGE, OSError, Image.DecompressionBombError, SyntaxError, EOFError):
        return None
    return WorkbookImage(
        image_id=_image_id(part),
        position=position,
        content_type=media_type,
        byte_size=len(raw),
        width=width,
        height=height,
        placements=[],
    ), payload


@router.get("/source-files/{file_id}/images", response_model=WorkbookImages, operation_id="listWorkbookImages")
def list_workbook_images(
    file_id: UUID,
    response: Response,
    db: DbSession,
    actor: CurrentActor,
    offset: Annotated[int, Query(ge=0, le=MAX_ARCHIVE_MEMBERS)] = 0,
    limit: Annotated[int, Query(ge=1, le=MAX_IMAGES_PER_PAGE)] = MAX_IMAGES_PER_PAGE,
) -> WorkbookImages:
    source = _source_for_tenant(db, actor.company_id, file_id)
    with _authorized_package(source) as archive:
        parts = _asset_parts(archive)
        page = parts[offset : offset + limit]
        images: dict[str, WorkbookImage] = {}
        for position, part in enumerate(page, start=offset + 1):
            raster = _raster(archive, part, position)
            if raster is not None:
                images[part.filename] = raster[0]
        incomplete = False
        locations: dict[str, list[ImagePlacement]] = defaultdict(list)
        if images:
            try:
                for index, (part, placement) in enumerate(_sheet_placements(Markup(archive))):
                    if index >= MAX_PLACEMENTS:
                        raise PackageLimit("placement_count")
                    if part in images and placement not in locations[part]:
                        if len(locations[part]) < MAX_PLACEMENTS_PER_IMAGE:
                            locations[part].append(placement)
                        else:
                            incomplete = True
            except (*INVALID_PACKAGE, KeyError):
                incomplete = True
        for part, image in images.items():
            image.placements = locations[part]
    response.headers.update(PRIVATE)
    return WorkbookImages(
        file_id=file_id,
        images=list(images.values()),
        total_count=len(parts),
        offset=offset,
        next_offset=offset + limit if offset + limit < len(parts) else None,
        unsupported_count=len(page) - len(images),
        placement_incomplete=incomplete,
    )


@router.get("/source-files/{file_id}/images/{image_id}", operation_id="downloadWorkbookImage")
def download_workbook_image(
    file_id: UUID,
    image_id: Annotated[str, Path(pattern=r"^[a-f0-9]{64}$")],
    db: DbSession,
    actor: CurrentActor,
    thumbnail: Annotated[bool, Query(description="Return a bounded gallery preview")] = False,
) -> Response:
    source = _source_for_tenant(db, actor.company_id, file_id)
    with _authorized_package(source) as archive:
        parts = _asset_parts(archive)
        selected = next(
            ((position, part) for position, part in enumerate(parts, start=1) if _image_id(part) == image_id), None
        )
        if selected is None:
            raise ApiError(404, "source_image_not_found", "Embedded image was not found")
        position, part = selected
        raster = _raster(archive, part, position, read="thumbnail" if thumbnail else "original")
        if raster is None or raster[1] is None:
            raise _unavailable(file_id, "unsupported_image")
        image, raw = raster
    extension = "png" if image.content_type == "image/png" else "jpg"
    headers = dict(PRIVATE)
    if not thumbnail:
        headers["Content-Disposition"] = f'attachment; filename="workbook-image-{image_id[:12]}.{extension}"'
    return Response(raw, media_type=image.content_type, headers=headers)
