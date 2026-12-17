#!/usr/bin/env python3
"""Offline browser regression for the page shown at a wrong address.

GitHub Pages answers any address with no file behind it with the site's
`404.html` and status 404. This check does the same from the built files, with
every script blocked, then follows each of the page's three links by keyboard
from a one-level and a three-level wrong address, at a phone and a desktop
width. Each link must land on a real page with the site's styles applied.

Built files are handed to Chromium by request interception, so no server runs
and nothing reaches the network.

Usage, after a build (the base must match the one the build used):
    python3 site/scripts/test-not-found.py [path/to/dist] [--base /preview/base/]
"""

from __future__ import annotations

import argparse
import mimetypes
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
VIEWPORTS = [(390, 844), (1280, 900)]
WRONG = ["nope", "podcast/nope/extra/"]
# label -> (path under the base, heading the destination page must show)
LINKS = {
    "Home": ("", "J.T. Worldteacher"),
    "All episodes": ("podcast/", "Podcast"),
    "All topics": ("topics/", "Topics"),
}
SITE_BACKGROUND = "rgb(14, 12, 10)"


def serve_from(dist: Path, base: str):
    root = dist.resolve()
    not_found = root / "404.html"

    def handle(route: Route) -> None:
        url = urlsplit(route.request.url)
        if f"{url.scheme}://{url.netloc}" != ORIGIN:
            route.abort()
            return
        path = unquote(url.path)
        file = None
        if path.startswith(base):
            file = (root / path[len(base):]).resolve()
            if file.is_dir():
                file /= "index.html"
            if not file.is_relative_to(root) or not file.is_file():
                file = None
        if file is None:
            # The host's rule: any missing address gets the site's 404.html.
            if not not_found.is_file():
                route.fulfill(status=404, content_type="text/html", body="host default page")
                return
            route.fulfill(status=404, content_type="text/html", body=not_found.read_bytes())
            return
        content_type = mimetypes.guess_type(file.name)[0] or "application/octet-stream"
        route.fulfill(status=200, content_type=content_type, body=file.read_bytes())

    return handle


def styled(page: Page) -> bool:
    return page.evaluate("() => getComputedStyle(document.body).backgroundColor") == SITE_BACKGROUND


def tab_to(page: Page, label: str) -> bool:
    """Press Tab from the top of the page until the named not-found link has focus."""
    for _ in range(60):
        page.keyboard.press("Tab")
        focused = page.evaluate(
            """() => {
              const el = document.activeElement;
              return el && el.closest('[data-not-found-links]') ? el.textContent.trim() : null;
            }"""
        )
        if focused and focused.startswith(label):
            return True
    return False


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("dist", nargs="?", default=Path(__file__).resolve().parents[1] / "dist", type=Path)
    parser.add_argument("--base", default="/")
    args = parser.parse_args()
    base = "/" + args.base.strip("/") + "/" if args.base.strip("/") else "/"
    if not (args.dist / "index.html").is_file():
        raise SystemExit(f"No built site in {args.dist}. Run npm run build first.")

    failures: list[str] = []
    checks = 0
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch()
        for width, height in VIEWPORTS:
            context = browser.new_context(viewport={"width": width, "height": height}, java_script_enabled=False)
            context.route("**/*", serve_from(args.dist, base))
            page = context.new_page()
            for wrong in WRONG:
                where = f"{width}px {base}{wrong}"
                for label, (target, heading) in LINKS.items():
                    checks += 1
                    response = page.goto(ORIGIN + base + wrong)
                    if response is None or response.status != 404:
                        failures.append(f"{where}: expected status 404, got {response and response.status}")
                    if page.title() != "Page not found · J.T. Worldteacher":
                        failures.append(f"{where}: not the site's own not-found page ({page.title()!r})")
                        break
                    if not styled(page):
                        failures.append(f"{where}: site styles did not load")
                    link = page.locator("[data-not-found-links] a", has_text=label)
                    if not link.is_visible():
                        failures.append(f"{where}: {label!r} is not visible")
                        continue
                    if not tab_to(page, label):
                        failures.append(f"{where}: Tab never reached {label!r}")
                        continue
                    with page.expect_navigation():
                        page.keyboard.press("Enter")
                    expected = ORIGIN + base + target
                    if page.url != expected:
                        failures.append(f"{where}: {label!r} went to {page.url}, expected {expected}")
                        continue
                    if page.title().startswith("Page not found"):
                        failures.append(f"{where}: {label!r} led to another not-found page")
                    if not styled(page):
                        failures.append(f"{where}: {label!r} landed on an unstyled page")
                    h1 = page.locator("h1").first.text_content() or ""
                    if heading.lower() not in h1.lower() and heading.lower() not in page.title().lower():
                        failures.append(f"{where}: {label!r} landed on {page.title()!r}, expected {heading!r}")
            context.close()
        browser.close()

    if failures:
        raise SystemExit("FAIL:\n" + "\n".join(failures))
    print(f"ok: {checks} keyboard trips from wrong addresses back to the site, scripts blocked (base {base})")


if __name__ == "__main__":
    main()
