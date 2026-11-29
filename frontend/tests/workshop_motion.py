"""Check motion against running workshop pages without creating or mutating tasks."""

import argparse
from base64 import b64decode
from io import BytesIO
from itertools import pairwise
from pathlib import Path
from time import monotonic

from PIL import Image
from playwright.sync_api import expect, sync_playwright

FLOOR = "Agent workshop floor"
PRIMARY = '[data-motion-part="primary"]'
ROLES = {"orchestrator", "document", "catalog", "change", "sourcing", "communication", "doctor"}


def styles(primary):
    return primary.evaluate_all(
        """parts => Object.fromEntries(parts.map(part => {
            const {animationName, animationDuration, transform} = getComputedStyle(part);
            return [part.closest('[data-role]').dataset.role, {animationName, animationDuration, transform}];
        }))"""
    )


def see_motion(page, primary):
    baseline = styles(primary)
    changed = set()
    deadline = monotonic() + 4
    while monotonic() < deadline:
        page.wait_for_timeout(120)
        for role, state in styles(primary).items():
            if baseline[role]["transform"] != state["transform"]:
                changed.add(role)
        if changed == set(baseline):
            return baseline
    raise AssertionError(f"No visible transform change for {set(baseline) - changed}")


def capture_gif(floor, path):
    path.parent.mkdir(parents=True, exist_ok=True)
    floor.scroll_into_view_if_needed()
    page = floor.page
    bounds = floor.bounding_box()
    viewport = page.viewport_size
    assert bounds and viewport
    stream = page.context.new_cdp_session(page)
    recorded = []

    def collect(frame):
        recorded.append((frame["metadata"]["timestamp"], frame["data"]))
        stream.send("Page.screencastFrameAck", {"sessionId": frame["sessionId"]})

    stream.send("Page.enable")
    stream.on("Page.screencastFrame", collect)
    stream.send("Page.startScreencast", {"format": "png", "maxWidth": 1220, "maxHeight": 1160, "everyNthFrame": 3})
    try:
        page.wait_for_timeout(5000)
    finally:
        stream.send("Page.stopScreencast")
        stream.detach()
    assert len(recorded) >= 30, f"Expected a moving browser recording, got {len(recorded)} frames"

    frames = []
    for _, png in recorded:
        with Image.open(BytesIO(b64decode(png))) as source:
            sx, sy = source.width / viewport["width"], source.height / viewport["height"]
            crop = source.crop(
                (
                    round(bounds["x"] * sx),
                    round(bounds["y"] * sy),
                    round((bounds["x"] + bounds["width"]) * sx),
                    round((bounds["y"] + bounds["height"]) * sy),
                )
            ).convert("RGB")
            crop.thumbnail((950, 780), Image.Resampling.LANCZOS)
            frames.append(crop)
    palette = frames[0].quantize(colors=144)
    frames = [image.quantize(palette=palette, dither=Image.Dither.NONE) for image in frames]
    durations = [max(10, round((second[0] - first[0]) * 100) * 10) for first, second in pairwise(recorded)]
    durations.append(durations[-1])
    frames[0].save(path, save_all=True, append_images=frames[1:], duration=durations, loop=0, optimize=True)
    with Image.open(path) as gif:
        assert gif.n_frames >= 30, f"Expected visible changes over time in the capture, got {gif.n_frames} frames"
        print(f"Captured {gif.n_frames} animated frames at {gif.width}x{gif.height}.")


def check_standby(page, base_url, gif_path):
    page.goto(f"{base_url.rstrip('/')}/workshop")
    floor = page.get_by_role("region", name=FLOOR)
    expect(floor.locator("button[data-state=idle]")).to_have_count(7)
    primary = floor.locator(PRIMARY)
    expect(primary).to_have_count(7)
    standby = see_motion(page, primary)
    assert set(standby) == ROLES
    loops = {(state["animationName"], state["animationDuration"]) for state in standby.values()}
    assert len(loops) == 7, f"Station standby motion must be distinct, got {loops}"
    assert all(state["animationName"] != "none" for state in standby.values())
    if gif_path:
        capture_gif(floor, gif_path)

    low_power = page.get_by_role("button", name="Low-power mode", exact=True)
    low_power.click()
    expect(floor).to_have_attribute("data-motion", "off")
    assert all(state["animationName"] == "none" for state in styles(primary).values())
    low_power.click()
    page.emulate_media(reduced_motion="reduce")
    assert all(state["animationName"] == "none" for state in styles(primary).values())
    page.emulate_media(reduced_motion="no-preference")
    page.set_viewport_size({"width": 390, "height": 844})
    expect(floor.locator("button[data-state=idle]")).to_have_count(7)
    assert page.evaluate("document.documentElement.scrollWidth <= innerWidth + 1")
    return standby


def check_recorded_work(page, url, standby):
    origin = url.rstrip("/")
    with page.expect_response(lambda response: response.url.endswith("/api/v1/auth/local-session")) as sign_in:
        page.goto(f"{origin}/workshop")
    headers = {"Authorization": "Bearer " + sign_in.value.json()["access_token"]}
    base_api = f"{origin}/api/v1/agent/workshop/tasks"
    tasks = page.request.get(base_api, headers=headers)
    assert tasks.ok
    task = next(
        item for item in tasks.json()["items"] if item["kind"] == "catalog_edit" and item["status"] == "succeeded"
    )
    page.get_by_role("combobox", name="Inspect a task").select_option(task["task_id"])
    response = page.request.get(f"{base_api}/{task['task_id']}/events", headers=headers)
    assert response.ok
    events = response.json()["items"]
    working = next(
        event
        for event in events
        if event["event_type"] == "tool.started" and event["role"] == "catalog" and event["origin"] == "langgraph"
    )

    page.get_by_role("button", name="Replay execution", exact=True).click()
    slider = page.get_by_role("slider", name="Replay position", exact=True)
    for _ in range(working["sequence"]):
        slider.press("ArrowRight")
    floor = page.get_by_role("region", name=FLOOR)
    catalog = floor.locator('[data-role="catalog"]')
    expect(catalog.locator("button")).to_have_attribute("data-state", "working")
    actual = see_motion(page, catalog.locator(PRIMARY))["catalog"]
    assert (actual["animationName"], actual["animationDuration"]) != (
        standby["catalog"]["animationName"],
        standby["catalog"]["animationDuration"],
    )
    slider.press("Home")
    expect(floor.locator("button[data-state=idle]")).to_have_count(7)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--base-url", default="http://127.0.0.1:5181", help="Local workspace with no current tasks")
    parser.add_argument("--demo-url", help="Local demo with a recorded catalog lookup")
    parser.add_argument("--chrome-path", type=Path)
    parser.add_argument("--gif", type=Path)
    args = parser.parse_args()
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(executable_path=str(args.chrome_path) if args.chrome_path else None)
        try:
            page = browser.new_page(viewport={"width": 1440, "height": 1360}, reduced_motion="no-preference")
            standby = check_standby(page, args.base_url, args.gif)
            page.close()
            if args.demo_url:
                demo = browser.new_page(viewport={"width": 1440, "height": 1360}, reduced_motion="no-preference")
                check_recorded_work(demo, args.demo_url, standby)
                demo.close()
        finally:
            browser.close()
    print(
        f"Verified seven distinct moving station builds, low power, reduced motion and phone layout"
        f"{', and recorded LangGraph working motion' if args.demo_url else ''}."
    )


if __name__ == "__main__":
    main()
