#!/usr/bin/env python3
"""Offline browser regression: episode audio stays playable without the player script.

AudioPlayer.astro ships the browser's own audio controls and swaps in the
custom Play button and slider only once its script has set the player up. This
check loads the home page, the podcast list and an episode page in four ways:

- scripts turned off in the browser,
- the player's script removed from the page, as a blocker would,
- the player's script failing part way through setup,
- normal startup.

Each player must offer exactly one visible set of controls that can be reached
with Tab, can play and can seek, and that fits a 390px-wide screen. Audio
requests are answered with a generated file, so the real audio host is never
contacted.

Usage:
    python3 site/scripts/test-audio-fallback.py [path/to/dist]

Every check runs even if an earlier one fails. Exits 1 if any failed.
"""

from __future__ import annotations

import importlib.util
import re
import sys
import tempfile
import traceback
from pathlib import Path

# The helpers live in the other player test, whose name is not importable.
_spec = importlib.util.spec_from_file_location(
    "audio_player_test", Path(__file__).with_name("test-audio-player.py")
)
player = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(player)

EPISODE = f"/podcast/{player.SHORT_EPISODE_SLUG}/"
PAGES = ["/", "/podcast/", EPISODE]
CUE = 125
VIEWPORT = {"width": 390, "height": 844}

# The player's own inline module script, found by the selector it starts from.
PLAYER_SCRIPT = re.compile(r"<script[^>]*>(?:(?!</script>).)*\[data-player\](?:(?!</script>).)*</script>", re.S)

# Makes the first player's setup throw at its last step, after the others are done.
BREAK_SETUP = """() => {
  const add = window.addEventListener;
  window.addEventListener = function (type, ...rest) {
    if (type === "hashchange") {
      window.__thrown = (window.__thrown ?? 0) + 1;
      throw new Error("setup broken on purpose");
    }
    return add.call(this, type, ...rest);
  };
}"""

READ = """() => [...document.querySelectorAll("[data-player]")].map(root => {
  const audio = root.querySelector("audio");
  const toggle = root.querySelector("[data-ap-toggle]");
  const seek = root.querySelector("[data-ap-seek]");
  const shown = toggle && toggle.checkVisibility() ? toggle.parentElement : audio;
  const box = shown.getBoundingClientRect();
  return {
    audios: root.querySelectorAll("audio").length,
    nativeShown: audio.controls && audio.checkVisibility(),
    toggleShown: !!toggle && toggle.checkVisibility(),
    seekShown: !!seek && seek.checkVisibility(),
    left: box.left, right: box.right, width: box.width, height: box.height,
    rootRight: root.getBoundingClientRect().right,
    seekValue: seek ? Number(seek.value) : null,
  };
})"""

AUDIO_STATE = """n => {
  const a = document.querySelectorAll("[data-player] audio")[n];
  return { paused: a.paused, time: a.currentTime, ready: a.readyState };
}"""


class Visit:
    """One page loaded in one of the four ways."""

    def __init__(self, browser, base_url: str, audio_map: dict, path: str, way: str, hash_: str = "") -> None:
        self.way = way
        self.label = f"{path}{hash_} ({way})"
        self.context = browser.new_context(viewport=VIEWPORT, java_script_enabled=way != "scripts off")
        self.page = self.context.new_page()
        player.attach_offline_routes(self.page, audio_map)
        if way == "script blocked":
            self.page.route(f"{base_url}{path}", self.strip_player_script)
        if way == "setup fails":
            self.page.add_init_script(f"({BREAK_SETUP})()")
        self.page.goto(f"{base_url}{path}{hash_}", wait_until="load")

    @staticmethod
    def strip_player_script(route) -> None:
        response = route.fetch()
        html, count = PLAYER_SCRIPT.subn("", response.text())
        assert count == 1, f"expected one player script on the page, found {count}"
        route.fulfill(response=response, body=html)

    @property
    def enhanced(self) -> bool:
        return self.way == "normal"

    def players(self) -> list[dict]:
        return self.page.evaluate(READ)

    def audio(self, n: int = 0) -> dict:
        return self.page.evaluate(AUDIO_STATE, n)

    def wait_for_playback(self) -> None:
        self.wait_until("""() => {
            const a = document.querySelector('[data-player] audio');
            return !a.paused && a.readyState >= 3;
        }""")

    def wait_until(self, expression: str, arg=None, timeout_ms: int = 8000) -> None:
        """Poll from Python: wait_for_function needs page scripts, which may be off."""
        for _ in range(timeout_ms // 100):
            if self.page.evaluate(expression, arg):
                return
            self.page.wait_for_timeout(100)
        raise AssertionError(f"{self.label}: timed out waiting for {expression} ({self.audio()})")

    def tab_to(self, selector: str, limit: int = 80) -> list[str]:
        """Press Tab until the first match has focus; return what took focus on the way."""
        seen: list[str] = []
        for _ in range(limit):
            self.page.keyboard.press("Tab")
            here = self.page.evaluate(
                """s => {
                  const el = document.activeElement;
                  const first = document.querySelector(s);
                  return { hit: el === first, what: el ? el.tagName + (el.dataset.apToggle !== undefined ? '[toggle]' : '') : '' };
                }""",
                selector,
            )
            seen.append(here["what"])
            if here["hit"]:
                return seen
        raise AssertionError(f"{self.label}: Tab never reached {selector}; went through {seen}")

    def close(self) -> None:
        self.context.close()


def check_one_set_of_controls(visit: Visit) -> None:
    players = visit.players()
    assert players, f"{visit.label}: no players on the page"
    for i, p in enumerate(players):
        where = f"{visit.label} player {i + 1}"
        assert p["audios"] == 1, f"{where}: {p['audios']} audio elements"
        if visit.enhanced:
            assert p["toggleShown"] and p["seekShown"], f"{where}: custom controls not shown, {p}"
            assert not p["nativeShown"], f"{where}: native controls shown beside the custom ones, {p}"
        else:
            assert p["nativeShown"], f"{where}: no usable controls, {p}"
            assert not p["toggleShown"] and not p["seekShown"], (
                f"{where}: custom controls shown although they cannot work, {p}"
            )
        # Fits a phone screen: not cut off, not squeezed to nothing.
        assert p["left"] >= 0 and p["right"] <= VIEWPORT["width"], f"{where}: runs off screen, {p}"
        assert p["right"] <= p["rootRight"] + 0.5, f"{where}: overflows its box, {p}"
        assert p["width"] >= 200 and p["height"] >= 30, f"{where}: too small to use, {p}"
    width = visit.page.evaluate("document.documentElement.scrollWidth")
    assert width <= VIEWPORT["width"], f"{visit.label}: page scrolls sideways ({width}px)"


def check_keyboard_play_and_seek(visit: Visit) -> None:
    page = visit.page
    if visit.enhanced:
        seen = visit.tab_to("[data-player] [data-ap-toggle]")
        assert "AUDIO" not in seen, f"{visit.label}: Tab stopped on a hidden audio element, {seen}"
        page.keyboard.press("Enter")
    else:
        seen = visit.tab_to("[data-player] audio")
        assert "BUTTON[toggle]" not in seen, f"{visit.label}: Tab stopped on the hidden Play button, {seen}"
        page.keyboard.press("Space")
    visit.wait_for_playback()

    before = visit.audio()["time"]
    if visit.enhanced:
        page.locator("[data-player] [data-ap-seek]").first.focus()
        page.keyboard.press("PageUp")
    else:
        page.keyboard.press("ArrowRight")
    # Playing on its own adds at most about 1.5 seconds in this window, so only
    # the seek itself can move the position this far.
    visit.wait_until("t => document.querySelector('[data-player] audio').currentTime > t + 4", before, 1500)


def check_timestamp_link(visit: Visit) -> None:
    """A late setup failure preserves the cue. Disabled or blocked scripts start at zero."""
    p = visit.players()[0]
    if visit.enhanced:
        assert p["seekValue"] == CUE, f"{visit.label}: slider at {p['seekValue']}, expected {CUE}"
        visit.page.locator("[data-player] [data-ap-toggle]").first.click()
        visit.wait_until("t => document.querySelector('[data-player] audio').currentTime >= t", CUE)
        return

    assert p["nativeShown"], f"{visit.label}: no controls, {p}"
    visit.page.focus("[data-player] audio")
    visit.page.keyboard.press("Space")
    visit.wait_for_playback()
    start = visit.audio()["time"]
    if visit.way == "setup fails":
        assert CUE <= start < CUE + 2, f"{visit.label}: native playback started at {start}, expected the cue {CUE}"
    else:
        assert start < 2, f"{visit.label}: native playback started at {start}, expected the beginning"


def check_setup_error_was_real(visit: Visit) -> None:
    if visit.way == "setup fails":
        thrown = visit.page.evaluate("window.__thrown")
        assert thrown == 1, f"{visit.label}: setup did not fail, thrown {thrown} times"


WAYS = ["scripts off", "script blocked", "setup fails", "normal"]


def main() -> int:
    default_dist = Path(__file__).resolve().parent.parent / "dist"
    dist = Path(sys.argv[1]).resolve() if len(sys.argv) > 1 else default_dist
    if not (dist / EPISODE.strip("/") / "index.html").exists():
        raise SystemExit(f"Built site not found at {dist}. Run `cd site && npm run build` first.")

    failed = total = 0
    with tempfile.TemporaryDirectory(prefix="peak-mind-audio-fallback-") as tmp:
        body = player.make_synthetic_m4a(Path(tmp) / "episode.m4a", player.SHORT_EPISODE_DURATION)
        # Every player on every page gets the same generated file.
        audio_map = {"media.jtworldteacher.com/": body}
        server, base_url = player.start_static_server(dist)
        try:
            with player.sync_playwright() as p:
                browser = p.chromium.launch(args=["--mute-audio"])
                runs = [(path, way, "") for way in WAYS for path in PAGES]
                runs += [(EPISODE, way, f"#t={CUE}") for way in WAYS]
                for path, way, hash_ in runs:
                    checks = (
                        [check_timestamp_link]
                        if hash_
                        else [check_setup_error_was_real, check_one_set_of_controls, check_keyboard_play_and_seek]
                    )
                    for check in checks:
                        total += 1
                        name = f"{check.__name__.removeprefix('check_')}: {path}{hash_} ({way})"
                        visit = None
                        try:
                            visit = Visit(browser, base_url, audio_map, path, way, hash_)
                            check(visit)
                            print(f"ok    {name}")
                        except Exception as error:
                            failed += 1
                            print(f"FAIL  {name}\n      {str(error).splitlines()[0]}")
                            if not isinstance(error, (AssertionError, player.PlaywrightError)):
                                traceback.print_exc()
                        finally:
                            if visit:
                                visit.close()
                browser.close()
        finally:
            server.shutdown()
            server.server_close()
    print(f"{total - failed} of {total} checks passed")
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
