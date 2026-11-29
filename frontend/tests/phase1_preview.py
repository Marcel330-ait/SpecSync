"""Verify rendering and zoom for saved PDF and raster originals in the demo UI."""

import json
from pathlib import Path
from tempfile import TemporaryDirectory

from browser_flow import arguments, by_api_response, login, readable_png, screenshot
from PIL import Image
from playwright.sync_api import expect, sync_playwright


def verify_original(page, base, file, image_name, output):
    page.goto(base)
    page.get_by_label("Supplier file", exact=True).set_input_files(file)
    page.get_by_label("What would you like to do?", exact=True).fill("Review the illustrated Demo product sheet.")
    match = "/agent/tasks/from-file"
    with page.expect_response(lambda response: by_api_response(response, match, "POST", 202)) as started:
        page.get_by_role("button", name="Start with file", exact=True).click()
    expect(page).to_have_url(f"{base}/ai/{started.value.json()['task_id']}")
    preview = page.get_by_role("complementary", name="Original preview", exact=True)
    original = preview.get_by_role("img", name=image_name, exact=True)
    expect(original).to_be_visible(timeout=20000)
    before = original.evaluate("element => element.getBoundingClientRect().width")
    preview.get_by_role("button", name="Zoom in", exact=True).click()
    expect(preview.get_by_role("button", name="Zoom 125%. Reset to 100%")).to_be_visible()
    assert original.evaluate("element => element.getBoundingClientRect().width") > before
    assert page.evaluate("document.documentElement.scrollWidth <= innerWidth + 1")
    screenshot(page, output, f"preview-{file.suffix[1:]}.png")
    return preview


def main():
    args = arguments()
    seed = json.loads(args.seed_file.read_text(encoding="utf-8"))
    assert seed["company_name"].endswith("(Demo)"), "Use the isolated demo workspace"
    with TemporaryDirectory(prefix="specsync-preview-") as directory, sync_playwright() as playwright:
        png = Path(directory) / "phase1-preview-demo.png"
        readable_png(png)
        pdf = Path(directory) / "phase1-preview-demo.pdf"
        with Image.open(png) as image:
            image.save(pdf)
        browser = playwright.chromium.launch(
            executable_path=str(args.chrome_path) if args.chrome_path else None,
            downloads_path=directory,
        )
        try:
            page = browser.new_page(viewport={"width": 1440, "height": 960}, reduced_motion="reduce")
            errors = []
            page.on("pageerror", lambda error: errors.append(type(error).__name__))
            login(page, args.base_url, seed, "employee", "/")
            verify_original(page, args.base_url, png, "Original image preview", args.screenshots_dir)
            preview = verify_original(page, args.base_url, pdf, "Original PDF, page 1 of 1", args.screenshots_dir)
            expect(preview.get_by_role("button", name="Previous PDF page")).to_be_disabled()
            expect(preview.get_by_role("button", name="Next PDF page")).to_be_disabled()
            assert not errors, errors
            print("Saved image and PDF displayed through the real API. Zoom and page controls verified.")
        finally:
            browser.close()


if __name__ == "__main__":
    main()
