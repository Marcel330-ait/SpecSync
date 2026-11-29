"""Generate a real media-heavy XLSX with deterministic, synthetic supplier records."""

import argparse
import hashlib
import json
import random
from pathlib import Path
from tempfile import TemporaryDirectory
from zipfile import ZIP_STORED, ZipFile

from openpyxl import Workbook
from openpyxl.drawing.image import Image as WorkbookImage
from PIL import Image, ImageDraw

MIB = 1024 * 1024
DEFAULT_ROWS = 20_010


def sha256(path: Path) -> str:
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def create_picture(path: Path, number: int, randomizer: random.Random, *, side: int = 1450, quality: int = 87) -> None:
    width = height = side
    pixels = randomizer.randbytes(width * height * 3)
    with Image.frombytes("RGB", (width, height), pixels) as image:
        draw = ImageDraw.Draw(image)
        draw.rectangle((45, 45, 440, 150), fill="#17232e")
        draw.text((65, 75), f"Synthetic catalogue photo {number}", fill="white", font_size=22)
        image.save(path, "JPEG", quality=quality)


def save_stored_media_workbook(workbook, catalog, original: Path, target_mib: int, randomizer) -> list[dict]:
    """Store valid, high-entropy JPEG parts directly so archive creation needs one large file."""
    pictures = []
    image_parts = {}
    with TemporaryDirectory(dir=original.parent) as scratch:
        directory = Path(scratch)
        templates = []
        for number in range(1, 4):
            template = directory / f"photo-{number}.jpg"
            create_picture(template, number, randomizer, side=3000, quality=80)
            templates.append(template.read_bytes())
        placeholder = directory / "placeholder.jpg"
        with Image.new("RGB", (64, 64)) as image:
            image.save(placeholder, "JPEG")

        media_bytes = 0
        while media_bytes < target_mib * MIB:
            number = len(image_parts) + 1
            photo = templates[(number - 1) % len(templates)]
            comment = f"Synthetic catalog image {number}".encode("ascii")
            marker = b"\xff\xfe" + (len(comment) + 2).to_bytes(2, "big") + comment
            image_parts[f"xl/media/image{number}.jpeg"] = (photo, marker)
            media_bytes += len(photo) + len(marker)
            anchor = f"G{number + 1}"
            picture = WorkbookImage(placeholder)
            picture.width = picture.height = 288
            catalog.add_image(picture, anchor)
            pictures.append({"anchor": anchor})

        package = directory / "layout.xlsx"
        workbook.save(package)
        with ZipFile(package) as layout, ZipFile(original, "x") as archive:
            assert image_parts.keys() == {name for name in layout.namelist() if name.startswith("xl/media/")}
            for member in layout.infolist():
                if member.filename not in image_parts:
                    archive.writestr(member, layout.read(member))
                    continue
                photo, marker = image_parts[member.filename]
                payload = photo[:2] + marker + photo[2:]
                archive.writestr(member.filename, payload, compress_type=ZIP_STORED)
                number = int(Path(member.filename).stem.removeprefix("image"))
                pictures[number - 1]["sha256"] = hashlib.sha256(payload).hexdigest()
    return pictures


def build(output: Path, row_count: int, target_mib: int, *, stored_media: bool = False) -> dict:
    output.mkdir(parents=True, exist_ok=False)
    randomizer = random.Random(118704)

    workbook = Workbook()
    catalog = workbook.active
    catalog.title = "Catalog"
    catalog.append(["name", "description", "supplier_code", "color_label", "material"])
    for number in range(1, row_count + 1):
        catalog.append(
            [
                f"Synthetic Field Jacket {number:06}",
                "Synthetic supplier catalog record",
                f"LARGE-{number:06}",
                "Navy",
                "100% Cotton",
            ]
        )

    review = workbook.create_sheet("Manual checks")
    review.append(["Product Name", "Supplier Code", "Color", "Material"])
    review.append(["Synthetic Trim Coat", "HOLD-001", "Grey", "100% Linen"])
    review.append(["Synthetic Hooded Coat", "HOLD-001", "Blue", None])
    review.merge_cells("D2:D3")

    original = output / "synthetic-large-catalog.xlsx"
    if stored_media:
        pictures = save_stored_media_workbook(workbook, catalog, original, target_mib, randomizer)
    else:
        picture_directory = output / "pictures"
        picture_directory.mkdir()
        pictures = []
        picture_bytes = 0
        while picture_bytes < (target_mib + 2) * MIB:
            number = len(pictures) + 1
            picture = picture_directory / f"sample-{number:04}.jpg"
            create_picture(picture, number, randomizer)
            anchor = f"G{number + 1}"
            catalog.add_image(WorkbookImage(picture), anchor)
            pictures.append({"anchor": anchor, "sha256": sha256(picture)})
            picture_bytes += picture.stat().st_size
        workbook.save(original)
    workbook.close()
    size = original.stat().st_size
    if size <= target_mib * MIB:
        raise RuntimeError(f"The generated workbook did not exceed {target_mib} MiB")

    manifest = {
        "file": original.name,
        "bytes": size,
        "sha256": sha256(original),
        "catalog_records": row_count,
        "manual_review_records": 2,
        "embedded_images": pictures,
    }
    (output / "expected.json").write_text(json.dumps(manifest, indent=2) + "\n", encoding="utf-8")
    return manifest


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, required=True, help="New output directory")
    parser.add_argument("--rows", type=int, default=DEFAULT_ROWS)
    parser.add_argument("--target-mib", type=int, default=60)
    parser.add_argument("--stored-media", action="store_true", help="Use uncompressed ZIP entries for JPEGs")
    arguments = parser.parse_args()
    max_target = 1000 if arguments.stored_media else 450
    if arguments.rows < 1 or not 51 <= arguments.target_mib <= max_target:
        parser.error(f"Specify at least one row and a target between 51 and {max_target} MiB")
    manifest = build(arguments.output, arguments.rows, arguments.target_mib, stored_media=arguments.stored_media)
    print(
        f"Created {manifest['bytes']} bytes, {manifest['catalog_records']} catalog rows, "
        f"and {len(manifest['embedded_images'])} embedded images under {arguments.output}"
    )


if __name__ == "__main__":
    main()
