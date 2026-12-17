#!/usr/bin/env python3
"""Offline browser regression for AudioPlayer.astro when audio fails.

A failed episode has to say so, and the next press of play has to work without
a page refresh, from the place the listener chose. Audio requests are answered
here with a generated file, an error, or nothing until released, so the
real audio host is never contacted.

Usage:
    python3 site/scripts/test-audio-recovery.py [path/to/dist]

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
DURATION = player.SHORT_EPISODE_DURATION
CUE = 125
CUT_AFTER_BYTES = 100_000
MESSAGE = "Couldn’t play the audio. Press play to try again."

# Runs before the page's own scripts.
SPIES = """() => {
  window.__rejections = [];
  window.__loads = 0;
  window.__announced = [];
  addEventListener("unhandledrejection", e => window.__rejections.push(String(e.reason)));
  const load = HTMLMediaElement.prototype.load;
  HTMLMediaElement.prototype.load = function () { window.__loads += 1; return load.call(this); };
  document.addEventListener("DOMContentLoaded", () => {
    for (const s of document.querySelectorAll("[data-ap-status]")) {
      new MutationObserver(() => { if (s.textContent) window.__announced.push(s.textContent); })
        .observe(s, { childList: true });
    }
  });
}"""

READ = """n => {
  const root = document.querySelectorAll("[data-player]")[n];
  const audio = root.querySelector("[data-ap-audio]");
  const toggle = root.querySelector("[data-ap-toggle]");
  const status = root.querySelector("[role=status]");
  return {
    label: toggle.getAttribute("aria-label"),
    playIcon: root.querySelector(".ap__icon--play").checkVisibility(),
    pauseIcon: root.querySelector(".ap__icon--pause").checkVisibility(),
    described: document.getElementById(toggle.getAttribute("aria-describedby"))?.textContent ?? "",
    message: status?.textContent ?? "",
    messageVisible: !!status && status.getBoundingClientRect().height > 0,
    seek: Number(root.querySelector("[data-ap-seek]").value),
    clock: root.querySelector("[data-ap-current]").textContent,
    paused: audio.paused,
    time: audio.currentTime,
    ready: audio.readyState,
  };
}"""


class AudioHost:
    """Answers audio requests according to `mode`."""

    def __init__(self, body: bytes) -> None:
        self.body = body
        self.mode = "ok"
        self.requests = 0
        self.held: list = []

    def handle(self, route) -> None:
        self.requests += 1
        if self.mode == "hold":
            self.held.append(route)
        else:
            self.answer(route, self.mode)

    def release(self, mode: str) -> None:
        self.mode = mode
        held, self.held = self.held, []
        for route in held:
            self.answer(route, mode)

    def answer(self, route, mode: str) -> None:
        if mode == "404":
            route.fulfill(status=404, content_type="text/plain", body="missing")
        elif mode == "drop":
            route.abort("connectionreset")
        elif mode == "garbage":
            route.fulfill(status=200, content_type="audio/mp4", body=b"not audio" * 500)
        elif mode == "cut":
            self.answer_start_only(route)
        else:
            route.fulfill(
                status=200,
                content_type="audio/mp4",
                body=self.body,
                headers={"Accept-Ranges": "bytes", "Content-Length": str(len(self.body))},
            )


    def answer_start_only(self, route) -> None:
        """Send the index and a few seconds of audio, and hold the next range."""
        if not route.request.headers["range"].startswith("bytes=0-"):
            self.held.append(route)
            return
        end = self.body.index(b"mdat") + CUT_AFTER_BYTES
        route.fulfill(
            status=206,
            content_type="audio/mp4",
            body=self.body[:end],
            headers={
                "Accept-Ranges": "bytes",
                "Content-Range": f"bytes 0-{end - 1}/{len(self.body)}",
                "Content-Length": str(end),
            },
        )


class Listener:
    """One page with the player, and what a listener can do to it."""

    def __init__(self, browser, base_url: str, body: bytes, *, hash_: str = "", mode: str = "ok",
                 players: int = 1, init: str = "") -> None:
        self.host = AudioHost(body)
        self.host.mode = mode
        self.context = browser.new_context(viewport={"width": 390, "height": 844})
        self.page = self.context.new_page()
        self.page.route("**/*", lambda route: route.continue_()
                        if route.request.url.startswith(base_url) else route.abort())
        self.page.route("https://media.jtworldteacher.com/**", self.host.handle)
        if players == 2:
            self.page.route(f"{base_url}{EPISODE}", self.serve_two_players)
        self.page.add_init_script(f"({SPIES})()")
        if init:
            self.page.add_init_script(init)
        self.page.goto(f"{base_url}{EPISODE}{hash_}", wait_until="domcontentloaded")

    @staticmethod
    def serve_two_players(route) -> None:
        response = route.fetch()
        html = response.text()
        start = html.index('<div class="ep__player"')
        end = html.index('<div class="ep__platforms"')
        # The component's script sets up every player on the page, so copy only markup.
        copy = re.sub(r"<script.*?</script>", "", html[start:end], flags=re.S)
        route.fulfill(response=response, body=html[:end] + copy + html[end:])

    def press(self, n: int = 0) -> None:
        self.page.locator("[data-ap-toggle]").nth(n).click()

    def state(self, n: int = 0) -> dict:
        return self.page.evaluate(READ, n)

    def settle(self, ms: int = 400) -> None:
        self.page.wait_for_timeout(ms)

    def wait_playing(self, n: int = 0, after: float = 0) -> dict:
        self.page.wait_for_function(
            """([n, after]) => {
              const a = document.querySelectorAll("[data-ap-audio]")[n];
              return !a.paused && a.readyState >= 3 && a.currentTime > after;
            }""", arg=[n, after], timeout=5000)
        return self.state(n)

    def expect_failed(self, label: str, n: int = 0) -> dict:
        self.settle()
        s = self.state(n)
        assert s["message"] == MESSAGE and s["messageVisible"], f"{label}: no failure message, {s}"
        assert s["described"] == MESSAGE, f"{label}: button not described by the message, {s}"
        assert s["label"] == "Play" and s["playIcon"] and not s["pauseIcon"], f"{label}: button stuck, {s}"
        assert s["paused"], f"{label}: audio element still thinks it is playing, {s}"
        return s

    def expect_quiet(self, label: str, n: int = 0, *, playing: bool) -> dict:
        s = self.state(n)
        assert s["message"] == "" and s["described"] == "", f"{label}: unexpected message, {s}"
        assert s["paused"] is not playing, f"{label}: expected playing={playing}, {s}"
        assert s["label"] == ("Pause" if playing else "Play"), f"{label}: wrong button, {s}"
        assert s["pauseIcon"] is playing and s["playIcon"] is not playing, f"{label}: wrong icon, {s}"
        return s

    def loads(self) -> int:
        return self.page.evaluate("window.__loads")

    def close(self) -> None:
        self.settle(100)
        rejections = self.page.evaluate("window.__rejections")
        self.context.close()
        assert rejections == [], f"unhandled rejections: {rejections}"


def near(actual: float, expected: float) -> bool:
    return expected - 1 <= actual <= expected + 3


def check_fail_then_retry(open_page) -> None:
    """A failed load says so; a later press plays from the timestamp link."""
    for mode in ("404", "drop", "garbage"):
        it = open_page(hash_=f"#t={CUE}", mode=mode)
        it.press()
        s = it.expect_failed(mode)
        assert s["seek"] == CUE and s["clock"] == "2:05", f"{mode}: lost the cue, {s}"

        # Failing again is announced again.
        it.press()
        it.expect_failed(f"{mode} twice")
        assert len(it.page.evaluate("window.__announced")) == 2, f"{mode}: second failure not announced"

        # The file coming back must not start playback by itself.
        it.host.mode = "ok"
        requests = it.host.requests
        it.settle()
        assert it.host.requests == requests and it.state()["paused"], f"{mode}: retried unasked"

        it.page.locator("[data-ap-toggle]").focus()
        it.page.keyboard.press("Enter")
        s = it.wait_playing(after=CUE)
        assert near(s["time"], CUE), f"{mode}: resumed at {s['time']}, expected about {CUE}"
        it.expect_quiet(f"{mode} recovered", playing=True)
        it.close()


def check_seek_while_failed(open_page) -> None:
    """A position chosen after the failure replaces the cue."""
    it = open_page(hash_=f"#t={CUE}", mode="404")
    it.press()
    it.expect_failed("before seeking")
    it.page.locator("[data-ap-seek]").focus()
    it.page.keyboard.press("PageUp")
    chosen = it.state()["seek"]
    # Further than playback could drift on its own while this check waits.
    assert chosen > CUE + 20, f"slider only moved to {chosen}"
    it.host.mode = "ok"
    it.press()
    s = it.wait_playing(after=chosen)
    assert near(s["time"], chosen), f"resumed at {s['time']}, expected about {chosen}"
    it.close()


def check_break_while_playing(open_page) -> None:
    """Audio that breaks part way says so and resumes from there."""
    it = open_page(mode="cut")
    it.press()
    it.wait_playing(after=1.2)
    it.host.release("404")
    it.page.wait_for_function("document.querySelector('[data-ap-audio]').error", timeout=15000)
    s = it.expect_failed("broken stream")
    broke_at = s["seek"]
    assert broke_at >= 1, f"lost the place, {s}"
    it.host.mode = "ok"
    it.press()
    s = it.wait_playing(after=broke_at)
    assert near(s["time"], broke_at), f"resumed at {s['time']}, expected about {broke_at}"
    it.expect_quiet("broken stream recovered", playing=True)
    it.close()


def check_break_while_paused(open_page) -> None:
    """A connection lost while paused is reported only once the listener is waiting."""
    it = open_page(mode="cut")
    it.press()
    it.wait_playing(after=1.2)
    it.press()
    it.settle(100)
    it.host.release("404")
    it.settle(1000)
    it.expect_quiet("lost while paused", playing=False)
    # Chromium plays what it has buffered, then reports the break.
    it.press()
    it.page.wait_for_function("document.querySelector('[data-ap-audio]').error", timeout=15000)
    broke_at = it.expect_failed("buffer ran out")["seek"]
    it.host.mode = "ok"
    it.press()
    s = it.wait_playing(after=broke_at)
    assert near(s["time"], broke_at), f"resumed at {s['time']}, expected about {broke_at}"
    it.close()


def check_delayed_metadata(open_page) -> None:
    """A slow first load, and a slow retry, keep the cue and are not failures."""
    it = open_page(hash_=f"#t={CUE}", mode="hold")
    it.press()
    it.settle()
    s = it.expect_quiet("slow load", playing=True)
    assert s["ready"] == 0 and s["seek"] == CUE, f"slow load: {s}"
    it.host.release("404")
    it.expect_failed("slow failure")

    it.host.mode = "hold"
    it.press()
    it.settle()
    s = it.expect_quiet("slow retry", playing=True)
    assert s["ready"] == 0 and s["seek"] == CUE, f"slow retry: {s}"
    it.host.release("ok")
    s = it.wait_playing(after=CUE)
    assert near(s["time"], CUE), f"started at {s['time']}, expected about {CUE}"
    it.close()


def check_rapid_pause(open_page) -> None:
    """Pausing during a slow load stays paused and silent whatever arrives."""
    for outcome in ("ok", "404"):
        it = open_page(hash_=f"#t={CUE}", mode="hold")
        it.press()
        it.settle(100)
        it.press()
        it.settle(100)
        it.expect_quiet(f"paused before {outcome}", playing=False)
        it.host.release(outcome)
        it.settle()
        s = it.expect_quiet(f"paused, then {outcome}", playing=False)
        assert s["seek"] == CUE, f"paused, then {outcome}: lost the cue, {s}"
        it.host.mode = "ok"
        it.press()
        s = it.wait_playing(after=CUE)
        assert near(s["time"], CUE), f"started at {s['time']}, expected about {CUE}"
        it.close()

    # Play, pause, play in quick succession ends up playing.
    it = open_page(mode="hold")
    for _ in range(3):
        it.press()
    it.host.release("ok")
    it.wait_playing()
    it.expect_quiet("play, pause, play", playing=True)
    it.close()


def check_two_players(open_page) -> None:
    """One player's failure or interruption leaves the other alone."""
    it = open_page(players=2, mode="404")
    it.press(0)
    it.expect_failed("first player", 0)
    it.expect_quiet("second player untouched", 1, playing=False)
    it.host.mode = "ok"
    it.press(1)
    it.wait_playing(1)
    it.expect_failed("first player while second plays", 0)
    it.expect_quiet("second player", 1, playing=True)
    it.press(0)
    it.wait_playing(0)
    it.settle(100)
    it.expect_quiet("first player recovered", 0, playing=True)
    it.expect_quiet("second player paused by first", 1, playing=False)
    it.close()

    # Starting the second while the first still loads is a pause, not a failure.
    it = open_page(players=2, mode="hold")
    it.press(0)
    it.settle(100)
    it.press(1)
    it.settle(100)
    it.expect_quiet("first player interrupted", 0, playing=False)
    it.host.release("ok")
    it.wait_playing(1)
    it.expect_quiet("first player stays paused", 0, playing=False)
    it.close()


def check_rejected_play(open_page) -> None:
    """A refused play() is reported, and the retry does not download again."""
    it = open_page(init="""
      const play = HTMLMediaElement.prototype.play;
      let refuse = true;
      HTMLMediaElement.prototype.play = function () {
        if (!refuse) return play.call(this);
        refuse = false;
        return Promise.reject(new DOMException("refused", "NotAllowedError"));
      };""")
    it.press()
    it.expect_failed("refused play")
    it.press()
    it.wait_playing()
    it.expect_quiet("after refused play", playing=True)
    assert it.loads() == 0, "reloaded although the media was fine"
    it.close()


def check_unexplained_abort(open_page) -> None:
    """An AbortError that no pause explains is still reported."""
    it = open_page(init="""
      HTMLMediaElement.prototype.play = () =>
        Promise.reject(new DOMException("aborted", "AbortError"));""")
    it.press()
    it.expect_failed("unexplained abort")
    it.close()


def check_pause_before_error(open_page) -> None:
    """A browser that fires pause before error still reports the break."""
    it = open_page()
    it.press()
    it.wait_playing()
    it.page.evaluate("""async () => {
      const audio = document.querySelector("[data-ap-audio]");
      Object.defineProperty(audio, "error", { value: { code: 2 }, configurable: true });
      const paused = new Promise(done => audio.addEventListener("pause", done, { once: true }));
      audio.pause();
      await paused;
      audio.dispatchEvent(new Event("error"));
    }""")
    it.expect_failed("pause before error")
    it.close()


LATE_REFUSAL = """
      const play = HTMLMediaElement.prototype.play;
      let first = true;
      HTMLMediaElement.prototype.play = function () {
        const real = play.call(this);
        if (!first) return real;
        first = false;
        real.catch(() => {});
        return new Promise((_, reject) => {
          window.__refuseFirst = () => reject(new DOMException("late", "NotSupportedError"));
        });
      };"""


def check_late_rejection(open_page) -> None:
    """A refusal that arrives after a newer press or another player is ignored."""
    it = open_page(init=LATE_REFUSAL, players=2)
    it.press(0)
    it.wait_playing(0)
    it.press(1)
    it.wait_playing(1)
    it.page.evaluate("window.__refuseFirst()")
    it.settle()
    it.expect_quiet("refused after another player started", 0, playing=False)
    it.expect_quiet("the other player", 1, playing=True)
    it.close()

    it = open_page(init=LATE_REFUSAL)
    it.press()
    it.wait_playing()
    it.press()
    it.press()
    it.wait_playing()
    it.page.evaluate("window.__refuseFirst()")
    it.settle()
    it.expect_quiet("late refusal", playing=True)
    it.close()


CHECKS = [
    check_fail_then_retry,
    check_seek_while_failed,
    check_break_while_playing,
    check_break_while_paused,
    check_delayed_metadata,
    check_rapid_pause,
    check_two_players,
    check_rejected_play,
    check_unexplained_abort,
    check_pause_before_error,
    check_late_rejection,
]


def main() -> int:
    default_dist = Path(__file__).resolve().parent.parent / "dist"
    dist = Path(sys.argv[1]).resolve() if len(sys.argv) > 1 else default_dist
    if not (dist / EPISODE.strip("/") / "index.html").exists():
        raise SystemExit(f"Built site not found at {dist}. Run `cd site && npm run build` first.")

    failed = 0
    with tempfile.TemporaryDirectory(prefix="peak-mind-audio-recovery-") as tmp:
        body = player.make_synthetic_m4a(
            # Noise, because silence compresses too small to break part way.
            Path(tmp) / "noise.m4a", DURATION, "anoisesrc=r=44100:a=0.01", "128k"
        )
        server, base_url = player.start_static_server(dist)
        try:
            with player.sync_playwright() as p:
                browser = p.chromium.launch(args=["--mute-audio"])
                for check in CHECKS:
                    try:
                        check(lambda **options: Listener(browser, base_url, body, **options))
                        print(f"ok    {check.__doc__}")
                    except Exception as error:
                        failed += 1
                        print(f"FAIL  {check.__doc__}\n      {error}")
                        if not isinstance(error, (AssertionError, player.PlaywrightError)):
                            traceback.print_exc()
                browser.close()
        finally:
            server.shutdown()
            server.server_close()
    print(f"{len(CHECKS) - failed} of {len(CHECKS)} checks passed")
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
