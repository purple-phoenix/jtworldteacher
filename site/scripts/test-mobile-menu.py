#!/usr/bin/env python3
"""Offline browser regression for keyboard use of the mobile menu in Nav.astro.

Checks that focus moves into the open menu and Tab never reaches the page behind
it in either direction, that Escape and Close put focus and scrolling back, and
that widening the window past 768px closes the menu and lands focus on a visible
link.

Built files are handed to Chromium by request interception, so no server runs
and nothing reaches the network.

Usage:
    python3 site/scripts/test-mobile-menu.py [path/to/dist] [base path of that build]
"""

from __future__ import annotations

import mimetypes
import sys
from pathlib import Path
from urllib.parse import unquote, urlsplit

try:
    from playwright.sync_api import Browser, Page, Route, sync_playwright
except ImportError as exc:
    raise SystemExit(
        "Playwright is required to run this local browser regression. "
        "Run it with a Python environment that has playwright installed."
    ) from exc


ORIGIN = "http://site.test"
PHONE = {"width": 390, "height": 844}
LAST_MOBILE = {"width": 767, "height": 844}
FIRST_DESKTOP = {"width": 768, "height": 844}
LABELS = ["Home", "About", "Writing", "Podcast", "Consultations"]
CONTROLS = ["Close", *LABELS]
SCROLL = 300

READ = """() => {
  const el = document.activeElement;
  const menu = document.querySelector("[data-menu-overlay]");
  const button = document.querySelector("[data-menu-open]");
  const name = el.getAttribute("aria-label") || el.textContent.trim().replace(/\\s+/g, " ");
  return {
    focus: el === document.body ? "body"
      : (menu.contains(el) ? "menu: " : el.closest("header.nav") ? "header: " : "page: ") + name,
    focusVisible: el !== document.body && el.checkVisibility(),
    open: menu.checkVisibility(),
    expanded: button.getAttribute("aria-expanded"),
    overflow: getComputedStyle(document.body).overflowY,
    scroll: Math.round(scrollY),
  };
}"""

# Two frames: media query changes and the dialog's close event land after the action.
SETTLE = "() => new Promise(r => requestAnimationFrame(() => requestAnimationFrame(() => setTimeout(r))))"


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


class Checks:
    def __init__(self, browser: Browser, dist: Path, base: str) -> None:
        self.browser = browser
        self.handler = serve_from(dist, base)
        self.url = f"{ORIGIN}{base}about/"
        self.failures: list[str] = []

    def page(self) -> Page:
        page = self.browser.new_page(viewport=PHONE)
        page.set_default_timeout(5000)
        page.route("**/*", self.handler)
        page.goto(self.url, wait_until="load")
        page.evaluate(f"() => scrollTo({{ top: {SCROLL}, behavior: 'instant' }})")
        return page

    def expect(self, page: Page, where: str, **wanted) -> None:
        page.evaluate(SETTLE)
        state = page.evaluate(READ)
        for key, value in wanted.items():
            if state[key] != value:
                self.failures.append(f"{where}: {key} is {state[key]!r}, expected {value!r}")

    def expect_open(self, page: Page, where: str, focus: str = "menu: Close") -> None:
        self.expect(page, where, open=True, expanded="true", overflow="hidden", focus=focus, scroll=SCROLL)

    def expect_closed(self, page: Page, where: str, focus: str = "header: Menu") -> None:
        self.expect(page, where, open=False, expanded="false", overflow="visible",
                    focus=focus, focusVisible=True, scroll=SCROLL)

    def open_menu(self, page: Page) -> None:
        page.locator("[data-menu-open]").focus()
        page.keyboard.press("Enter")
        page.evaluate(SETTLE)

    def tab_order(self, key: str, order: list[str]) -> None:
        """Two trips round: only menu controls, in order. The browser's own
        controls may take a turn between trips, which reads as body."""
        page = self.page()
        self.open_menu(page)
        page.locator("[data-menu-close]").focus()
        reached = []
        for _ in range(2 * (len(CONTROLS) + 1)):
            page.keyboard.press(key)
            focus = page.evaluate(READ)["focus"]
            if focus != "body":
                reached.append(focus)
        wanted = [f"menu: {name}" for name in order * 3][: len(reached)]
        if len(reached) < 2 * len(order) or reached != wanted:
            self.failures.append(f"{key} in the open menu reaches {reached}, expected {wanted}")
        page.close()

    def repeated_opens(self) -> None:
        page = self.page()
        self.expect_closed_at_start(page)
        for round_number in (1, 2, 3):
            for how in ("Escape", "Close by keyboard", "Close by click"):
                where = f"round {round_number}, {how}"
                self.open_menu(page)
                self.expect_open(page, f"{where}, opened")
                if how == "Escape":
                    page.keyboard.press("Tab")
                    page.keyboard.press("Escape")
                elif how == "Close by keyboard":
                    page.locator("[data-menu-close]").focus()
                    page.keyboard.press("Enter")
                else:
                    page.locator("[data-menu-close]").click()
                self.expect_closed(page, f"{where}, closed")
        page.close()

    def quick_reopen(self) -> None:
        """Enter straight after Escape, before the first close event arrives."""
        page = self.page()
        self.open_menu(page)
        page.keyboard.press("Escape")
        page.keyboard.press("Enter")
        self.expect_open(page, "reopened straight after Escape")
        page.keyboard.press("Escape")
        self.expect_closed(page, "closed after a quick reopen")
        page.close()

    def expect_closed_at_start(self, page: Page) -> None:
        self.expect(page, "before opening", open=False, expanded="false", overflow="visible")

    def resize(self) -> None:
        """Each menu control hands focus to its desktop twin, Close to the logo."""
        for name in CONTROLS:
            page = self.page()
            self.open_menu(page)
            page.locator("[data-menu-overlay]").locator("a, button").nth(CONTROLS.index(name)).focus()
            page.set_viewport_size(LAST_MOBILE)
            self.expect_open(page, f"767px with {name} focused", f"menu: {name}")
            page.set_viewport_size(FIRST_DESKTOP)
            target = "J.T. Worldteacher" if name == "Close" else name
            self.expect_closed(page, f"768px with {name} focused", f"header: {target}")
            # A resize must not change where the next ordinary close puts focus.
            page.set_viewport_size(PHONE)
            self.open_menu(page)
            page.keyboard.press("Escape")
            self.expect_closed(page, f"back on mobile after {name}")
            page.close()

        page = self.page()
        page.locator("[data-menu-open]").focus()
        page.set_viewport_size(FIRST_DESKTOP)
        self.expect_closed(page, "768px with the menu closed and Menu focused", "header: J.T. Worldteacher")

        # Later resizes leave focus alone once it has moved elsewhere on the page.
        page.set_viewport_size(PHONE)
        page.locator("footer a").first.evaluate("el => el.focus({ preventScroll: true })")
        before = page.evaluate(READ)["focus"]
        page.set_viewport_size(FIRST_DESKTOP)
        self.expect(page, "768px with a page link focused", focus=before)
        page.close()

    def links_work(self) -> None:
        page = self.page()
        self.open_menu(page)
        page.locator(".nav__overlay-link", has_text="Writing").focus()
        wanted = self.url.replace("/about/", "/writing/")
        with page.expect_response(wanted) as response:
            page.keyboard.press("Enter")
        page.wait_for_url(wanted)
        if response.value.status != 200:
            self.failures.append(f"Writing in the menu answered {response.value.status}")
        page.close()

    def run(self) -> list[str]:
        self.tab_order("Tab", [*LABELS, "Close"])
        self.tab_order("Shift+Tab", [*reversed(LABELS), "Close"])
        self.repeated_opens()
        self.quick_reopen()
        self.resize()
        self.links_work()
        return self.failures


def main() -> None:
    default = Path(__file__).resolve().parents[1] / "dist"
    dist = Path(sys.argv[1]) if len(sys.argv) > 1 else default
    base = "/" + sys.argv[2].strip("/") + "/" if len(sys.argv) > 2 and sys.argv[2].strip("/") else "/"
    if not (dist / "index.html").is_file():
        raise SystemExit(f"No built site in {dist}. Run npm run build first.")

    with sync_playwright() as playwright:
        browser = playwright.chromium.launch()
        try:
            failures = Checks(browser, dist, base).run()
        finally:
            browser.close()

    if failures:
        raise SystemExit("\n".join(failures))
    print("OK: mobile menu keeps keyboard focus, closes on Escape, Close and resize, and restores the page")


if __name__ == "__main__":
    main()
