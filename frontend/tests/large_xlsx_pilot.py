"""Exercise one actual media-heavy XLSX through the local pilot browser and API."""

import argparse
import hashlib
import json
from pathlib import Path
from time import perf_counter
from urllib.parse import urlsplit

import httpx
from playwright.sync_api import expect, sync_playwright

MIB = 1024 * 1024
API = "/api/v1"
CHROME = Path(r"C:\Program Files\Google\Chrome\Application\chrome.exe")


def response_for(response, path: str, method: str = "GET") -> bool:
    return urlsplit(response.url).path == API + path and response.request.method == method


def body(response):
    response.raise_for_status()
    return response.json()


def signed_original_sha256(client: httpx.Client, file_id: str) -> tuple[int, str]:
    link = body(client.get(f"{API}/source-files/{file_id}/download"))
    signed = urlsplit(link["url"])
    assert signed.path == f"{API}/source-files/{file_id}/content"
    digest = hashlib.sha256()
    size = 0
    with client.stream("GET", f"{signed.path}?{signed.query}") as original:
        original.raise_for_status()
        for chunk in original.iter_bytes(MIB):
            size += len(chunk)
            digest.update(chunk)
    return size, digest.hexdigest()


def upload(page, client, args, manifest):
    page.get_by_label("Supplier for newly added files").select_option(label=args.supplier)
    original = args.manifest.parent / manifest["file"]
    assert original.is_file() and original.stat().st_size == manifest["bytes"] > 50 * MIB
    page.get_by_role("button", name="Choose files", exact=True).wait_for()
    page.locator("input[type='file']").set_input_files(original)
    start = perf_counter()
    with page.expect_response(lambda response: response_for(response, "/imports", "POST"), timeout=120_000) as upload:
        page.get_by_role("button", name="Upload 1 file", exact=True).click()
    response = upload.value
    assert response.status == 202, response.text()
    receipt = response.json()
    receipt["upload_seconds"] = round(perf_counter() - start, 3)
    status = body(client.get(f"{API}/imports/{receipt['job_id']}"))
    assert status["status"] == "pending", "Run this verification while the isolated worker is stopped"
    assert signed_original_sha256(client, receipt["file_id"]) == (manifest["bytes"], manifest["sha256"])
    with args.upload.open("x", encoding="utf-8") as out:
        json.dump(receipt, out, indent=2)
    print(json.dumps({**receipt, "pending_original_bytes_verified": manifest["bytes"]}))


def verify_images(client: httpx.Client, file_id: str, manifest: dict) -> int:
    path = f"{API}/source-files/{file_id}/images"
    expected = {entry["anchor"]: entry["sha256"] for entry in manifest["embedded_images"]}
    verified = []
    offset = 0
    while offset is not None:
        listing = body(client.get(path, params={"offset": offset, "limit": 8}))
        assert listing["total_count"] == len(expected) and listing["unsupported_count"] == 0
        for image in listing["images"]:
            [placement] = image["placements"]
            assert placement["sheet"] == "Catalog" and placement["column"] == 7
            cell = f"G{placement['row']}"
            assert cell in expected
            verified.append((cell, image["image_id"]))
        offset = listing["next_offset"]
    assert len(verified) == len(expected) == len({anchor for anchor, _ in verified})
    for cell, asset_id in verified:
        download = client.get(f"{path}/{asset_id}")
        download.raise_for_status()
        assert download.headers["Content-Type"] == "image/jpeg"
        assert hashlib.sha256(download.content).hexdigest() == expected[cell]
    return len(verified)


def verify(page, client, args, manifest):
    receipt = json.loads(args.verify.read_text(encoding="utf-8"))
    job_id, file_id = receipt["job_id"], receipt["file_id"]
    count = manifest["catalog_records"] + manifest["manual_review_records"]
    job = body(client.get(f"{API}/imports/{job_id}"))
    assert job["status"] == "ready_for_review" and job["file_id"] == file_id
    summary = body(client.get(f"{API}/imports/{job_id}/review/summary"))
    assert summary["draft_count"] == count and summary["exception_count"] == 0
    reviewed = body(client.get(f"{API}/imports/{job_id}/review", params={"limit": 25}))
    assert len(reviewed["drafts"]) == 25 and reviewed["next_cursor"]
    saved = body(
        client.get(
            f"{API}/source-files/{file_id}/tabular-excerpt",
            params={
                "sheet": "Catalog",
                "row": manifest["catalog_records"] + 1,
                "column": 3,
            },
        )
    )
    source_row = next(row for row in saved["rows"] if row["row"] == saved["selected"]["row"])
    selected = next(cell for cell in source_row["cells"] if cell["column"] == 3)
    assert selected["text"] == f"LARGE-{manifest['catalog_records']:06}"
    images = verify_images(client, file_id, manifest)
    assert signed_original_sha256(client, file_id) == (manifest["bytes"], manifest["sha256"])

    page.goto(f"{args.base_url}/imports/{job_id}/review")
    expect(page.get_by_role("heading", name="Batch review", exact=True)).to_be_visible()
    gallery = page.get_by_role("region", name="Embedded images")
    gallery.get_by_role("button", name="Show embedded images", exact=True).click()
    first = gallery.get_by_role("img", name="Embedded image 1", exact=True)
    expect(first).to_have_js_property("complete", True)
    assert first.evaluate("element => element.naturalWidth > 0")
    print(
        json.dumps(
            {
                "ready_drafts": count,
                "image_anchors": images,
                "deep_excerpt_row": saved["selected"]["row"],
                "original_sha256_matches": True,
                "gallery_raster_rendered_in_chrome": True,
            }
        )
    )


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--base-url", default="http://127.0.0.1:5175")
    parser.add_argument("--manifest", type=Path, required=True)
    parser.add_argument("--supplier", default="Northline Textiles (Demo)")
    parser.add_argument("--chrome-path", type=Path, default=CHROME)
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--upload", type=Path, help="New receipt path after upload while the isolated worker is stopped")
    mode.add_argument("--verify", type=Path, help="Receipt from the isolated upload")
    args = parser.parse_args()
    args.base_url = args.base_url.rstrip("/")
    address = urlsplit(args.base_url)
    if address.scheme != "http" or address.hostname != "127.0.0.1" or address.path or address.query:
        parser.error("Use the isolated loopback pilot URL")
    if args.upload and args.upload.exists():
        parser.error("Choose a new receipt path")

    manifest = json.loads(args.manifest.read_text(encoding="utf-8"))
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(executable_path=args.chrome_path)
        page = browser.new_page(viewport={"width": 1440, "height": 1000})
        errors = []
        page.on("pageerror", lambda error: errors.append(str(error)))
        with page.expect_response(lambda response: response_for(response, "/auth/local-session", "POST")) as session:
            page.goto(f"{args.base_url}/imports")
        assert session.value.status == 200
        token = session.value.json()["access_token"]
        expect(page.get_by_role("heading", name="Import workspace", exact=True)).to_be_visible()
        with httpx.Client(
            base_url=args.base_url, timeout=60, trust_env=False, headers={"Authorization": f"Bearer {token}"}
        ) as client:
            if args.upload:
                upload(page, client, args, manifest)
            else:
                verify(page, client, args, manifest)
        assert not errors, errors
        browser.close()


if __name__ == "__main__":
    main()
