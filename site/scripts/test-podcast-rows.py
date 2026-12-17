#!/usr/bin/env python3
"""Offline browser regression for the episode rows on the podcast page.

Each row has one keyboard stop and one link for screen readers: the episode
title. The cover and, on wide screens, the play icon open the same page for
pointers only. Checks every row at a narrow and a wide width, against the
titles, order and destinations in the feed from the same build.

Built files are handed to Chromium by request interception, so no server runs
and nothing reaches the network.

Usage:
    python3 site/scripts/test-podcast-rows.py [path/to/dist] [base path of that build]
"""

from __future__ import annotations

import mimetypes
import sys
import xml.etree.ElementTree as ET
from pathlib import Path
from urllib.parse import unquote, urlsplit

try:
    from playwright.sync_api import Page, Route, sync_playwright
except ImportError as exc:
    raise SystemExit(
        "Playwright is required to run this local browser regression. "
        "Run it with a Python environment that has playwright installed."
    ) from exc


ORIGIN = "http://site.test"
# width, height, whether the play icon shows
VIEWPORTS = [(390, 844, False), (1280, 900, True)]
COVER, TITLE, PLAY = ".pod__row-cover", ".pod__row-title-link", ".pod__row-play"

READ_ROWS = """rows => rows.map(row => ({
  title: row.querySelector("h3").textContent.trim(),
  links: [...row.querySelectorAll("a")].map(a => ({
    part: "." + [...a.classList].find(c => c.startsWith("pod__row-")),
    href: a.getAttribute("href"),
    // The cover art and the icon itself, not just the link around them.
    visible: [a, a.querySelector(".cover, svg") ?? a].every(
      el => el.checkVisibility() && el.getBoundingClientRect().width > 0),
    art: Boolean(a.querySelector(".cover, svg")),
  })),
}))"""

# The row a focused link belongs to, with whether its focus ring is drawn.
READ_FOCUS = """() => {
  const el = document.activeElement;
  if (!el || el === document.body) return null;
  const style = getComputedStyle(el);
  return {
    row: [...document.querySelectorAll(".pod__row")].indexOf(el.closest(".pod__row")),
    title: el.matches(".pod__row-title-link"),
    ring: el.matches(":focus-visible") && style.outlineStyle !== "none" && parseFloat(style.outlineWidth) > 0,
  };
}"""


def serve_from(dist: Path, base: str):
    root = dist.resolve()

    def handle(route: Route) -> None:
        url = urlsplit(route.request.url)
        if f"{url.scheme}://{url.netloc}" != ORIGIN:
            route.abort()
            return
        if not url.path.startswith(base):
            route.fulfill(status=404, body="outside the base path")
            return
        path = (root / unquote(url.path[len(base):])).resolve()
        if path.is_dir():
            path /= "index.html"
        if not path.is_relative_to(root) or not path.is_file():
            route.fulfill(status=404, body="not found")
            return
        content_type = mimetypes.guess_type(path.name)[0] or "application/octet-stream"
        route.fulfill(status=200, content_type=content_type, body=path.read_bytes())

    return handle


def feed_episodes(dist: Path, base: str) -> list[tuple[str, str]]:
    """Title and page address of each episode, newest first, as the feed lists them."""
    items = ET.parse(dist / "feed.xml").getroot().iter("item")
    return [
        (item.findtext("title").strip(), f"{base}podcast/{item.findtext('link').rstrip('/').split('/')[-1]}/")
        for item in items
    ]


def check_links(page: Page, rows: list, episodes: list, wide: bool, where: str, fail) -> None:
    """Every row keeps its three links to its own episode, and names only the title."""
    titles = [row["title"] for row in rows]
    if titles != [title for title, _ in episodes]:
        fail(f"{where}: rows are {titles}, expected the feed's episodes in order")
        return
    for index, (row, (_, href)) in enumerate(zip(rows, episodes)):
        label = f"{where} row {index + 1}"
        wanted = [
            {"part": part, "href": href, "visible": part != PLAY or wide, "art": part != TITLE}
            for part in (COVER, TITLE, PLAY)
        ]
        if row["links"] != wanted:
            fail(f"{label}: links are {row['links']}, expected {wanted}")
        # Role queries leave out anything hidden from assistive technology.
        links = page.locator(".pod__row").nth(index).get_by_role("link")
        if links.count() != 1 or links.and_(page.get_by_role("link", name=row["title"], exact=True)).count() != 1:
            fail(f"{label}: screen readers get {links.count()} links, expected only {row['title']!r}")


def check_tab_order(page: Page, rows: list, key: str, where: str, fail) -> None:
    """One trip through the page: each title once, in order, with a focus ring."""
    page.evaluate("() => document.activeElement?.blur()")
    reached = []
    started = False
    for _ in range(400):
        page.keyboard.press(key)
        focus = page.evaluate(READ_FOCUS)
        if focus is None:
            if started:
                break
            continue
        started = True
        if focus["row"] >= 0:
            reached.append(focus)
    else:
        fail(f"{where}: {key} never reached the end of the page")
    order = list(range(len(rows)))
    if key == "Shift+Tab":
        order.reverse()
    stops = [stop["row"] for stop in reached]
    if stops != order:
        fail(f"{where}: {key} stops on rows {stops}, expected {order}")
    for stop in reached:
        if not stop["title"] or not stop["ring"]:
            fail(f"{where} row {stop['row'] + 1}: {key} stop is not a title with a visible focus ring")


def check_opens(page: Page, url: str, rows: list, wide: bool, where: str, fail) -> None:
    """Enter on the title, and a click on each visible part, open the episode."""
    actions = [("Enter", TITLE), ("click", COVER), ("click", TITLE)] + ([("click", PLAY)] if wide else [])
    for index, row in enumerate(rows):
        wanted = ORIGIN + row["links"][0]["href"]
        for action, part in actions:
            page.goto(url, wait_until="load")
            link = page.locator(".pod__row").nth(index).locator(part)
            try:
                with page.expect_response(wanted) as response:
                    if action == "Enter":
                        link.focus()
                        page.keyboard.press("Enter")
                    else:
                        link.scroll_into_view_if_needed()
                        box = link.bounding_box()
                        page.mouse.click(box["x"] + box["width"] / 2, box["y"] + min(box["height"] / 2, 12))
                page.wait_for_url(wanted)
                status = response.value.status
            except Exception as error:
                status = str(error).splitlines()[0]
            if status != 200:
                fail(f"{where} row {index + 1}: {action} on {part} gave {status}")


def main() -> None:
    default = Path(__file__).resolve().parents[1] / "dist"
    dist = Path(sys.argv[1]) if len(sys.argv) > 1 else default
    base = "/" + sys.argv[2].strip("/") + "/" if len(sys.argv) > 2 and sys.argv[2].strip("/") else "/"
    if not (dist / "index.html").is_file():
        raise SystemExit(f"No built site in {dist}. Run npm run build first.")

    failures: list[str] = []
    url = f"{ORIGIN}{base}podcast/"
    episodes = feed_episodes(dist, base)
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch()
        for width, height, wide in VIEWPORTS:
            context = browser.new_context(viewport={"width": width, "height": height}, reduced_motion="reduce")
            context.set_default_timeout(5000)
            context.route("**/*", serve_from(dist, base))
            page = context.new_page()
            where = f"{width}px"
            page.goto(url, wait_until="load")
            rows = page.locator(".pod__row").evaluate_all(READ_ROWS)
            if not rows:
                failures.append(f"{where}: no episode rows found")
            else:
                check_links(page, rows, episodes, wide, where, failures.append)
                for key in ("Tab", "Shift+Tab"):
                    page.goto(url, wait_until="load")
                    check_tab_order(page, rows, key, where, failures.append)
                check_opens(page, url, rows, wide, where, failures.append)
            context.close()
        browser.close()

    if failures:
        print("\n".join(failures), file=sys.stderr)
        raise SystemExit(f"FAIL: {len(failures)} problems with podcast rows")
    print(f"ok: each of {len(rows)} podcast rows has one title stop and working pointer links at {len(VIEWPORTS)} widths")


if __name__ == "__main__":
    main()
