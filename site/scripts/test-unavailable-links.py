#!/usr/bin/env python3
"""Offline browser regression for destinations marked "soon".

A podcast app without a public show page yet, and the contribution button, are
plain text. This checks that a keyboard skips them, that Enter and a click on
them leave the page alone, and that the real links beside them still work.

Built files are handed to Chromium by request interception, so no server runs
and nothing reaches the network.

Usage:
    python3 site/scripts/test-unavailable-links.py [path/to/dist]
"""

from __future__ import annotations

import mimetypes
import sys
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
VIEWPORTS = [(390, 844), (1440, 900)]
EPISODE = "/podcast/2026-09-16-the-world-tree-and-the-eclipse-in-leo/"

SPOTIFY = "https://open.spotify.com/show/033LHLE9BxNUNTLSzmDqfC"
RSS = "/feed.xml"
FOOTER = (
    ".footer__col--elsewhere",
    ["RSS", "Spotify", "Apple*", "YouTube*", "@McCarthy_JT", "Email", "One-time contribution*"],
    [RSS, SPOTIFY, "https://x.com/McCarthy_JT", "mailto:josephtimothymccarthy@gmail.com"],
)

# page -> (group selector, labels in order with * on unavailable ones, real links in order)
PAGES = {
    "/": [
        (".latest__platforms", ["Spotify", "Apple*", "YT*"], [SPOTIFY]),
        FOOTER,
    ],
    "/podcast/": [
        (".pod__platforms", ["Spotify", "Apple Podcasts*", "YouTube*", "RSS"], [SPOTIFY, RSS]),
        (".pod__featured-foot", ["Spotify", "Apple*", "YouTube*", "RSS"], [SPOTIFY, RSS]),
        FOOTER,
    ],
    EPISODE: [
        (".ep__platforms", ["Spotify", "Apple*", "YouTube*", "RSS"], [SPOTIFY, RSS]),
        FOOTER,
    ],
}

READ_GROUP = """group => [...group.querySelectorAll("a, .is-soon")].map(el => ({
  label: el.textContent.trim().replace(/\\s+/g, " "),
  href: el.getAttribute("href"),
  soon: el.classList.contains("is-soon"),
  control: el.matches("a, button, [href], [tabindex], [role]"),
  badge: getComputedStyle(el, "::after").content,
  mark: Boolean(el.querySelector("svg, .footer__contrib-diamond")),
  visible: el.checkVisibility() && el.getBoundingClientRect().width > 0,
}))"""

READ_PLACE = "() => ({ url: location.href, scroll: Math.round(scrollY) })"


def serve_from(dist: Path):
    root = dist.resolve()

    def handle(route: Route) -> None:
        url = urlsplit(route.request.url)
        if f"{url.scheme}://{url.netloc}" != ORIGIN:
            route.abort()
            return
        path = (root / unquote(url.path).lstrip("/")).resolve()
        if path.is_dir():
            path /= "index.html"
        if not path.is_relative_to(root) or not path.is_file():
            route.fulfill(status=404, body="not found")
            return
        content_type = mimetypes.guess_type(path.name)[0] or "application/octet-stream"
        route.fulfill(status=200, content_type=content_type, body=path.read_bytes())

    return handle


def open_page(page: Page, path: str) -> None:
    page.goto(ORIGIN + path, wait_until="load")


def check_groups(page: Page, groups: list, where: str, fail) -> None:
    """The labels, icons, "soon" badges and real destinations are all still there."""
    for selector, expected, hrefs in groups:
        items = page.locator(selector).evaluate(READ_GROUP)
        labels = [item["label"] + ("*" if item["soon"] else "") for item in items]
        if labels != expected:
            fail(f"{where} {selector}: labels {labels}, expected {expected}")
        real = [item["href"] for item in items if not item["soon"]]
        if real != hrefs:
            fail(f"{where} {selector}: real links {real}, expected {hrefs}")
        for item in items:
            if not item["visible"] or not item["mark"]:
                fail(f"{where} {selector}: {item['label']!r} is hidden or lost its icon")
            if item["soon"] and item["control"]:
                fail(f"{where} {selector}: unavailable {item['label']!r} is marked up as a control")
            if item["soon"] and item["badge"] != '"soon"':
                fail(f"{where} {selector}: {item['label']!r} lost its \"soon\" badge")


def check_tab_order(page: Page, groups: list, where: str, fail) -> None:
    """Tab through the whole page: every real link in a group, no unavailable one."""
    page.evaluate("() => { window.__stops = new Set(); }")
    stops = []
    for _ in range(400):
        page.keyboard.press("Tab")
        stop = page.evaluate(
            """selectors => {
              const el = document.activeElement;
              if (!el || el === document.body || window.__stops.has(el)) return null;
              window.__stops.add(el);
              return {
                group: selectors.find(s => el.closest(s)) ?? null,
                label: el.textContent.trim().replace(/\\s+/g, " "),
                soon: Boolean(el.closest(".is-soon")),
              };
            }""",
            [selector for selector, _, _ in groups],
        )
        if stop is None:
            break
        stops.append(stop)
    else:
        fail(f"{where}: Tab never reached the end of the page")

    for stop in stops:
        if stop["soon"]:
            fail(f"{where} {stop['group']}: Tab stops on unavailable {stop['label']!r}")
    for selector, expected, _ in groups:
        reached = [s["label"] for s in stops if s["group"] == selector and not s["soon"]]
        wanted = [label for label in expected if not label.endswith("*")]
        if reached != wanted:
            fail(f"{where} {selector}: Tab reaches {reached}, expected {wanted}")


def check_activation(page: Page, path: str, where: str, fail) -> None:
    """Enter and a click on an unavailable label change neither address nor scroll."""
    for fragment in ("", "#t=60"):
        page.goto("about:blank")
        open_page(page, path + fragment)
        soon = page.locator(".is-soon")
        for index in range(soon.count()):
            item = soon.nth(index)
            label = item.text_content().strip()
            for action in ("Enter", "click"):
                item.evaluate("el => el.scrollIntoView({ block: 'center', behavior: 'instant' })")
                before = page.evaluate(READ_PLACE)
                if action == "Enter":
                    item.evaluate("el => { document.activeElement?.blur(); el.focus({ preventScroll: true }); }")
                    page.keyboard.press("Enter")
                else:
                    box = item.bounding_box()
                    page.mouse.click(box["x"] + box["width"] / 2, box["y"] + box["height"] / 2)
                # Two frames: a fragment jump and its scroll land after the event.
                page.evaluate("() => new Promise(r => requestAnimationFrame(() => requestAnimationFrame(r)))")
                after = page.evaluate(READ_PLACE)
                if after != before:
                    fail(f"{where}{fragment}: {action} on unavailable {label!r} moved {before} to {after}")
                    open_page(page, "/about/")
                    open_page(page, path + fragment)


def check_rss(page: Page, path: str, groups: list, where: str, fail) -> None:
    """Enter on every working RSS link opens the feed."""
    for selector, _, hrefs in groups:
        if RSS not in hrefs:
            continue
        open_page(page, path)
        page.locator(f'{selector} a[href="{RSS}"]').focus()
        with page.expect_response(ORIGIN + RSS) as response:
            page.keyboard.press("Enter")
        page.wait_for_url(ORIGIN + RSS)
        if response.value.status != 200:
            fail(f"{where} {selector}: RSS answered {response.value.status}")


def main() -> None:
    default = Path(__file__).resolve().parents[1] / "dist"
    dist = Path(sys.argv[1]) if len(sys.argv) > 1 else default
    if not (dist / "index.html").is_file():
        raise SystemExit(f"No built site in {dist}. Run npm run build first.")

    failures: list[str] = []
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch()
        for width, height in VIEWPORTS:
            context = browser.new_context(
                viewport={"width": width, "height": height}, reduced_motion="reduce"
            )
            context.route("**/*", serve_from(dist))
            for path, groups in PAGES.items():
                page = context.new_page()
                where = f"{width}px {path}"
                open_page(page, path)
                check_groups(page, groups, where, failures.append)
                check_tab_order(page, groups, where, failures.append)
                check_activation(page, path, where, failures.append)
                check_rss(page, path, groups, where, failures.append)
                page.close()
            context.close()
        browser.close()

    if failures:
        print("\n".join(failures), file=sys.stderr)
        raise SystemExit(f"FAIL: {len(failures)} problems with unavailable links")
    print(f"ok: unavailable links stay inert on {len(PAGES)} pages at {len(VIEWPORTS)} widths")


if __name__ == "__main__":
    main()
