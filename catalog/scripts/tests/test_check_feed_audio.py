"""Check the feed audit against an in-memory HTTPS transport."""

from contextlib import nullcontext, redirect_stderr, redirect_stdout
from email.message import Message
from http.client import parse_headers
from io import BytesIO, StringIO
from pathlib import Path
import runpy
import signal
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import Mock, patch
from urllib.error import URLError
from urllib.request import HTTPSHandler
from urllib.response import addinfourl

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import check_feed_audio as audit


FEED_URL = "https://example.test/feed.xml"
AUDIO_URL = "https://example.test/one.m4a"
OTHER_URL = "https://example.test/two.m4a"
EPISODE_SLUG = "first-episode"


def feed_xml(*urls):
    items = []
    for url in urls:
        slug = EPISODE_SLUG if url == AUDIO_URL else "second-episode"
        items.append(
            f'<item><link>https://example.test/podcast/{slug}/</link>'
            f'<enclosure url="{url}" type="audio/mp4" length="1234"/></item>'
        )
    return f"<rss><channel>{''.join(items)}</channel></rss>".encode()


def custom_feed_xml(*items):
    return f"<rss><channel>{''.join(items)}</channel></rss>".encode()


def episode_item(slug=None, enclosures=(), title=None):
    parts = []
    if title is not None:
        parts.append(f"<title>{title}</title>")
    if slug is not None:
        parts.append(f"<link>https://example.test/podcast/{slug}/</link>")
    for url in enclosures:
        parts.append(f'<enclosure url="{url}" type="audio/mp4" length="1234"/>')
    return f"<item>{''.join(parts)}</item>"


def typed_feed_xml(media_type):
    return custom_feed_xml(
        f'<item><link>https://example.test/podcast/{EPISODE_SLUG}/</link>'
        f'<enclosure url="{AUDIO_URL}" type="{media_type}" length="1234"/></item>'
    )


def stubbed_worker_command(command, scenario):
    bootstrap = "import runpy, sys; runpy.run_path(sys.argv.pop(1))['run_stubbed_worker']()"
    return [command[0], "-c", bootstrap, __file__, scenario, *command[1:]]


def run_stubbed_worker():
    scenario, script = sys.argv[1:3]
    del sys.argv[1:3]
    transport = CheckFeedAudioTests()
    transport.setUp()

    def open_https(request):
        if scenario == "range" and request.full_url == AUDIO_URL:
            time.sleep(1 if request.get_method() == "HEAD" else 2.5)
        if scenario == "head" and request.get_method() == "HEAD":
            time.sleep(5)
        if scenario.startswith("type=") and request.full_url == AUDIO_URL:
            transport.serve_type(scenario.removeprefix("type="))
        if scenario == "head-lengths" and request.full_url == AUDIO_URL:
            transport.head_responses[AUDIO_URL] = (
                200, {"Content-Type": "audio/mp4", "Content-Length": ("1234", "9999")}
            )
        if scenario == "html-range" and request.full_url == AUDIO_URL:
            transport.range_responses[AUDIO_URL] = (206, {
                "Content-Type": "text/html", "Content-Range": "bytes 0-0/1234",
                "Content-Length": "1",
            })
        if scenario == "bad-range" and request.full_url == AUDIO_URL:
            transport.range_responses[AUDIO_URL] = (206, {"Content-Range": "bytes 1-1/1234"})
        if request.full_url == FEED_URL:
            assert request.get_method() == "GET" and request.get_header("Range") is None
            if scenario == "feed-404":
                return transport.response(FEED_URL, Message(), 404)
        response = transport.open_https(request)
        if scenario in {"feed-body", "feed-alarm"} and request.full_url == FEED_URL:
            read = response.read

            def slow_read(*args):
                time.sleep(5)
                return read(*args)

            response.read = slow_read
        return response

    alarm = nullcontext()
    if scenario in {"head", "feed-alarm"}:
        real_alarm = signal.alarm
        signal.pthread_sigmask(signal.SIG_BLOCK, {signal.SIGALRM})

        def shorten_alarm(seconds):
            assert seconds == 15, seconds
            return real_alarm(1)

        alarm = patch.object(signal, "alarm", side_effect=shorten_alarm)
    # A full command starts its own probe worker, which needs the same fake transport.
    with (patch.object(HTTPSHandler, "https_open", side_effect=open_https), alarm,
          transport.stub_worker(scenario)):
        runpy.run_path(script, run_name="__main__")


class CheckFeedAudioTests(unittest.TestCase):
    def setUp(self):
        self.requests = []
        self.head_responses = {}
        self.range_responses = {}
        handler = next(handler for handler in audit.HTTP.handlers
                       if isinstance(handler, HTTPSHandler))
        fake_https = patch.object(handler, "https_open", side_effect=self.open_https)
        fake_https.start()
        self.addCleanup(fake_https.stop)

    def open_https(self, request):
        url = request.full_url
        method = request.get_method()
        self.requests.append((url, method, request.get_header("Range")))
        headers = Message()
        if url == FEED_URL:
            return self.response(url, headers, 200, feed_xml(AUDIO_URL))
        if method == "HEAD":
            status, values = self.head_responses.get(
                url, (200, {"Content-Type": "audio/mp4", "Content-Length": "1234"})
            )
        else:
            status, values = self.range_responses.get(
                url, (206, {"Content-Range": "bytes 0-0/1234", "Content-Length": "1"})
            )
        if status is None:
            raise URLError("host unavailable")
        for name, value in values.items():
            if isinstance(value, (list, tuple)):
                for item in value:
                    headers[name] = item
            else:
                headers[name] = value
        response = self.response(url, headers, status)
        response.read = Mock(side_effect=AssertionError("audio body must not be read"))
        return response

    @staticmethod
    def response(url, headers, status, body=b""):
        response = addinfourl(BytesIO(body), headers, url, status)
        response.msg = "fake HTTPS response"
        return response

    def serve_type(self, served_type, url=AUDIO_URL):
        headers = {"Content-Length": "1234"}
        if served_type is not None:
            headers["Content-Type"] = served_type
        self.head_responses[url] = (200, headers)

    def run_audit(self, *urls, feed_bytes=None, remote=False, selection=None, inline=True):
        stdout, stderr = StringIO(), StringIO()
        launcher = (patch.object(audit, "check_enclosure_with_deadline",
                                 audit.check_enclosure, create=True) if inline else nullcontext())
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "feed.xml"
            path.write_bytes(feed_xml(*urls) if feed_bytes is None else feed_bytes)
            args = [FEED_URL if remote else str(path)]
            if selection is not None:
                args.extend(["--episode", selection])
            with launcher, redirect_stdout(stdout), redirect_stderr(stderr):
                try:
                    status = audit.main(args)
                except SystemExit as error:
                    status = error.code
        return status, stdout.getvalue() + stderr.getvalue()

    def stub_worker(self, scenario):
        run = subprocess.run

        def launch_fake_transport(command, **kwargs):
            return run(stubbed_worker_command(command, scenario), **kwargs)

        return patch.object(subprocess, "run", side_effect=launch_fake_transport)

    def test_checks_all_local_feed_enclosures_with_one_head_and_one_byte_range(self):
        status, output = self.run_audit(AUDIO_URL, OTHER_URL)
        self.assertEqual(status, 0, output)
        self.assertIn(f"OK {AUDIO_URL}", output)
        self.assertIn(f"OK {OTHER_URL}", output)
        self.assertIn("length: 1234 -> 1234", output)
        self.assertIn("range: HTTP 206", output)
        self.assertEqual(self.requests, [
            (AUDIO_URL, "HEAD", None),
            (AUDIO_URL, "GET", "bytes=0-0"),
            (OTHER_URL, "HEAD", None),
            (OTHER_URL, "GET", "bytes=0-0"),
        ])

    def test_reports_wrong_content_type_in_a_remote_feed(self):
        self.head_responses[AUDIO_URL] = (
            200, {"Content-Type": "audio/mp4a-latm", "Content-Length": "1234"}
        )
        with self.stub_worker("healthy"):
            status, output = self.run_audit(remote=True)
        self.assertEqual(status, 1, output)
        self.assertIn(f"FAIL {AUDIO_URL}", output)
        self.assertIn("type: audio/mp4 -> audio/mp4a-latm", output)
        self.assertEqual(self.requests, [
            (AUDIO_URL, "HEAD", None),
            (AUDIO_URL, "GET", "bytes=0-0"),
        ])

    def test_rejects_declared_types_that_are_not_concrete_audio_without_probing(self):
        cases = (
            # (declared type, matching served type)
            ("text/html", "text/html"),
            ("text/html; charset=utf-8", "TEXT/HTML"),
            ("text/plain", "text/plain"),
            ("image/jpeg", "image/jpeg"),
            ("application/octet-stream", "application/octet-stream"),
            ("video/mp4", "video/mp4"),
            ("audio/*", "audio/*"),
            ("*/*", "*/*"),
            ("audio/", "audio/"),
            ("audio/; codecs=mp4a.40.2", "audio/"),
            ("audio", "audio"),
            ("/mp4", "/mp4"),
            ("audio/mp4/extra", "audio/mp4/extra"),
            ("audio / mp4", "audio / mp4"),
            ("audio/mp4, text/html", "audio/mp4, text/html"),
            ("xaudio/mp4", "xaudio/mp4"),
            # str.lower() folds the Kelvin sign to an ASCII k.
            ("audio/\u212a", "audio/k"),
            ("; charset=utf-8", "; charset=utf-8"),
        )
        for declared, served in cases:
            with self.subTest(declared=declared):
                self.requests.clear()
                self.serve_type(served)
                status, output = self.run_audit(feed_bytes=typed_feed_xml(declared))
                self.assertEqual(status, 1, output)
                self.assertEqual(self.requests, [])
                self.assertEqual(
                    output,
                    f"FAIL {AUDIO_URL}\n"
                    "  enclosure type must name one audio format, such as audio/mp4,"
                    f" not {ascii(declared)}\n"
                    "1 enclosures checked, 1 failed.\n",
                )

    def test_missing_declared_type_still_fails_without_probing(self):
        for declared in ("", "   "):
            with self.subTest(declared=declared):
                status, output = self.run_audit(feed_bytes=typed_feed_xml(declared))
                self.assertEqual(status, 1, output)
                self.assertIn("enclosure needs an HTTP(S) URL, a type and a byte length", output)
                self.assertEqual(self.requests, [])

    def test_accepts_matching_audio_types_ignoring_case_and_parameters(self):
        cases = (
            ("audio/mp4", "audio/mp4"),
            ("audio/mpeg", "audio/mpeg"),
            ("audio/vnd.wave", "audio/vnd.wave"),
            ("AUDIO/MP4", "audio/mp4"),
            ("audio/mp4", "Audio/Mp4"),
            ("  audio/mp4  ", "audio/mp4"),
            ("audio/mp4; codecs=mp4a.40.2", "audio/mp4"),
            ("audio/mp4", "audio/mp4 ; charset=binary"),
        )
        for declared, served in cases:
            with self.subTest(declared=declared, served=served):
                self.requests.clear()
                self.serve_type(served)
                status, output = self.run_audit(feed_bytes=typed_feed_xml(declared))
                self.assertEqual(status, 0, output)
                self.assertIn(f"OK {AUDIO_URL}", output)
                self.assertEqual(self.requests, [
                    (AUDIO_URL, "HEAD", None),
                    (AUDIO_URL, "GET", "bytes=0-0"),
                ])

    def test_rejects_served_types_that_do_not_match_the_declared_audio_type(self):
        cases = (
            ("audio/mp4", "text/html"),
            ("audio/mp4", "audio/mpeg"),
            ("audio/mp4", "audio/*"),
            ("audio/mp4", "audio/"),
            ("audio/mp4", None),
            ("audio/k", "audio/\u212a"),
            ("audio/mp4", ("audio/mp4", "text/html")),
            ("audio/mp4", ("text/html", "audio/mp4")),
            ("audio/mp4", ("audio/mp4", "audio/*")),
        )
        for declared, served in cases:
            with self.subTest(declared=declared, served=served):
                self.requests.clear()
                self.serve_type(served)
                status, output = self.run_audit(feed_bytes=typed_feed_xml(declared))
                self.assertEqual(status, 1, output)
                self.assertIn(f"FAIL {AUDIO_URL}", output)
                shown = " and ".join(served) if isinstance(served, tuple) else served
                self.assertIn(f"type: {declared} -> {shown or '(missing)'} |", output)
                self.assertEqual(len(self.requests), 2)

    def test_command_exit_status_follows_the_enclosure_type(self):
        cases = (
            ("text/html", "text/html", 1),
            ("audio/*", "audio/*", 1),
            ("audio/mp4", "text/html", 1),
            ("audio/mp4", "audio/mp4", 0),
        )
        for declared, served, expected_status in cases:
            with (self.subTest(declared=declared, served=served),
                  tempfile.TemporaryDirectory() as directory):
                path = Path(directory) / "feed.xml"
                path.write_bytes(typed_feed_xml(declared))
                command = [sys.executable, audit.__file__, str(path)]
                result = subprocess.run(stubbed_worker_command(command, f"type={served}"),
                                        capture_output=True, text=True, timeout=30)
                self.assertEqual(result.returncode, expected_status,
                                 result.stdout + result.stderr)
                self.assertEqual(result.stderr, "")
                self.assertIn(f"1 enclosures checked, {expected_status} failed.", result.stdout)

    def test_reports_wrong_content_length(self):
        self.head_responses[AUDIO_URL] = (
            200, {"Content-Type": "audio/mp4", "Content-Length": "2345"}
        )
        status, output = self.run_audit(AUDIO_URL)
        self.assertEqual(status, 1, output)
        self.assertIn("length: 1234 -> 2345", output)

    def serve_head_lengths(self, *fields):
        headers = Message()
        headers["Content-Type"] = "audio/mp4"
        for name, value in fields:
            headers[name] = value
        self.head_responses[AUDIO_URL] = (200, headers)

    def test_rejects_conflicting_head_content_lengths_in_either_order(self):
        cases = (
            ("matching-first", (("Content-Length", "1234"), ("Content-Length", "9999")),
             "1234 and 9999"),
            ("matching-second", (("Content-Length", "9999"), ("Content-Length", "1234")),
             "9999 and 1234"),
            ("mixed-case", (("content-length", "1234"), ("CONTENT-LENGTH", "9999")),
             "1234 and 9999"),
        )
        for name, fields, shown in cases:
            with self.subTest(case=name):
                self.requests.clear()
                self.serve_head_lengths(*fields)
                status, output = self.run_audit(AUDIO_URL)
                self.assertEqual(status, 1, output)
                self.assertIn(f"FAIL {AUDIO_URL}", output)
                self.assertIn(f"length: 1234 -> {shown} |", output)
                self.assertIn(
                    f"  conflicting HEAD Content-Length: {shown}, expected one header of 1234",
                    output,
                )
                self.assertIn("range: HTTP 206 (bytes 0-0/1234)", output)
                self.assertEqual(len(self.requests), 2)

    def test_rejects_repeated_head_content_length_even_when_the_values_agree(self):
        cases = (
            ("identical", "1234", "1234 and 1234"),
            ("same-number-spelled-differently", "01234", "1234 and 01234"),
        )
        for name, second, shown in cases:
            with self.subTest(case=name):
                self.serve_head_lengths(("Content-Length", "1234"), ("content-length", second))
                status, output = self.run_audit(AUDIO_URL)
                self.assertEqual(status, 1, output)
                self.assertIn(f"FAIL {AUDIO_URL}", output)
                self.assertIn(f"length: 1234 -> {shown} |", output)
                self.assertIn(
                    f"  repeated HEAD Content-Length: {shown}, expected one header of 1234",
                    output,
                )

    def test_names_repeated_and_conflicting_head_lengths_when_some_are_invalid(self):
        cases = (
            ("two-negative", "-1", "-2", "conflicting"),
            ("two-words", "abc", "xyz", "conflicting"),
            ("negative-and-word", "-1", "abc", "conflicting"),
            ("same-negative", "-1", "-1", "repeated"),
            ("same-word", "abc", "abc", "repeated"),
            ("valid-then-invalid", "1234", "-1", "conflicting"),
            ("invalid-then-valid", "-1", "1234", "conflicting"),
            ("valid-then-word", "1234", "abc", "conflicting"),
            ("word-then-valid", "abc", "1234", "conflicting"),
            ("two-valid-numbers", "1234", "9999", "conflicting"),
            ("two-wrong-numbers", "5", "9999", "conflicting"),
            ("same-wrong-number", "5", "5", "repeated"),
        )
        for name, first, second, kind in cases:
            with self.subTest(case=name):
                self.serve_head_lengths(("Content-Length", first), ("Content-Length", second))
                status, output = self.run_audit(AUDIO_URL)
                shown = f"{first} and {second}"
                self.assertEqual(status, 1, output)
                self.assertIn(f"FAIL {AUDIO_URL}", output)
                self.assertIn(f"length: 1234 -> {shown} |", output)
                self.assertIn(
                    f"  {kind} HEAD Content-Length: {shown}, expected one header of 1234",
                    output,
                )
                other = "conflicting" if kind == "repeated" else "repeated"
                self.assertNotIn(f"{other} HEAD Content-Length:", output)

    def test_head_content_length_needs_exactly_one_matching_value(self):
        cases = (
            ("exact", (("Content-Length", "1234"),), 0, "1234"),
            ("lowercase-name", (("content-length", "1234"),), 0, "1234"),
            ("padded", (("Content-Length", " 1234 "),), 0, " 1234 "),
            ("leading-zeros", (("Content-Length", "001234"),), 0, "001234"),
            ("wrong", (("Content-Length", "2345"),), 1, "2345"),
            ("missing", (), 1, "(missing)"),
        )
        for name, fields, expected_status, shown in cases:
            with self.subTest(case=name):
                self.serve_head_lengths(*fields)
                status, output = self.run_audit(AUDIO_URL)
                self.assertEqual(status, expected_status, output)
                self.assertIn(f"{'OK' if expected_status == 0 else 'FAIL'} {AUDIO_URL}", output)
                self.assertIn(f"length: 1234 -> {shown} |", output)
                self.assertNotIn("HEAD Content-Length:", output)

    def test_reads_every_content_length_from_a_parsed_http_head(self):
        def parsed(raw):
            return parse_headers(BytesIO(raw.encode("iso-8859-1")))

        good_range = parsed("Content-Range: bytes 0-0/1234\r\nContent-Length: 1\r\n\r\n")
        cases = (
            ("one", "Content-Length: 1234\r\n", True),
            ("matching-first", "Content-Length: 1234\r\ncontent-length: 9999\r\n", False),
            ("matching-second", "content-length: 9999\r\nContent-Length: 1234\r\n", False),
        )
        for name, length_lines, expected in cases:
            with self.subTest(case=name):
                head = parsed(f"Content-Type: audio/mp4\r\n{length_lines}\r\n")
                probes = [(200, head, "HTTP 200"), (206, good_range, "HTTP 206")]
                stdout = StringIO()
                with (patch.object(audit, "probe", side_effect=probes),
                      redirect_stdout(stdout)):
                    passed = audit.check_enclosure(
                        {"url": AUDIO_URL, "type": "audio/mp4", "length": "1234"}
                    )
                self.assertIs(passed, expected, stdout.getvalue())
                reason = "conflicting HEAD Content-Length:"
                if expected:
                    self.assertNotIn(reason, stdout.getvalue())
                else:
                    self.assertIn(reason, stdout.getvalue())

    def test_command_fails_on_conflicting_head_lengths_and_checks_the_next_enclosure(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "feed.xml"
            path.write_bytes(feed_xml(AUDIO_URL, OTHER_URL))
            command = [sys.executable, audit.__file__, str(path)]
            result = subprocess.run(stubbed_worker_command(command, "head-lengths"),
                                    capture_output=True, text=True, timeout=30)
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertEqual(result.stderr, "")
        self.assertIn(f"FAIL {AUDIO_URL}", result.stdout)
        self.assertIn("conflicting HEAD Content-Length: 1234 and 9999", result.stdout)
        self.assertIn(f"OK {OTHER_URL}", result.stdout)
        self.assertIn("2 enclosures checked, 1 failed.", result.stdout)

    def test_fails_when_server_ignores_range(self):
        self.range_responses[AUDIO_URL] = (200, {})
        status, output = self.run_audit(AUDIO_URL)
        self.assertEqual(status, 1, output)
        self.assertIn("range: HTTP 200", output)

    def test_fails_for_non_200_head_even_with_matching_headers(self):
        self.head_responses[AUDIO_URL] = (
            204, {"Content-Type": "audio/mp4", "Content-Length": "1234"}
        )
        status, output = self.run_audit(AUDIO_URL)
        self.assertEqual(status, 1, output)
        self.assertIn("HEAD: HTTP 204", output)
        self.assertIn("range: HTTP 206", output)

    def test_selects_one_episode_by_slug_or_url(self):
        self.head_responses[OTHER_URL] = (None, {})
        for selection in (EPISODE_SLUG, AUDIO_URL):
            with self.subTest(selection=selection):
                self.requests.clear()
                status, output = self.run_audit(AUDIO_URL, OTHER_URL, selection=selection)
                self.assertEqual(status, 0, output)
                self.assertIn("1 enclosures checked, 0 failed.", output)
                self.assertEqual(self.requests, [
                    (AUDIO_URL, "HEAD", None),
                    (AUDIO_URL, "GET", "bytes=0-0"),
                ])

    def test_reports_unknown_episode_without_requesting_audio(self):
        for selection in ("missing-episode", OTHER_URL):
            with self.subTest(selection=selection):
                status, output = self.run_audit(AUDIO_URL, selection=selection)
                self.assertEqual(status, 1, output)
                self.assertIn(f"No episode enclosure matches {selection!r}", output)
                self.assertEqual(self.requests, [])

    def test_reports_ambiguous_episode_without_requesting_audio(self):
        status, output = self.run_audit(AUDIO_URL, AUDIO_URL, selection=EPISODE_SLUG)
        self.assertEqual(status, 1, output)
        self.assertIn(f"Multiple episode enclosures match {EPISODE_SLUG!r}", output)
        self.assertEqual(self.requests, [])

    def test_shares_deadline_between_requests_and_continues_to_next_enclosure(self):
        with (patch.object(audit, "ENCLOSURE_TIMEOUT", 3, create=True),
              self.stub_worker("range")):
            status, output = self.run_audit(AUDIO_URL, OTHER_URL, inline=False)

        self.assertEqual(status, 1, output)
        self.assertIn(f"FAIL {AUDIO_URL}\n  audio check exceeded 3 seconds during range GET", output)
        self.assertIn(f"OK {OTHER_URL}", output)
        self.assertNotIn("request: ", output)
        self.assertIn("2 enclosures checked, 1 failed.", output)

    @unittest.skipUnless(hasattr(signal, "SIGALRM"), "requires a POSIX alarm")
    def test_names_head_when_the_probe_alarm_fires(self):
        with (patch.object(audit, "ENCLOSURE_TIMEOUT", 3), self.stub_worker("head")):
            status, output = self.run_audit(AUDIO_URL, inline=False)

        self.assertEqual(status, 1, output)
        self.assertIn(f"FAIL {AUDIO_URL}\n  audio check exceeded 3 seconds during HEAD", output)
        self.assertIn("1 enclosures checked, 1 failed.", output)

    @unittest.skipUnless(hasattr(signal, "SIGALRM"), "requires a POSIX alarm")
    def test_stalled_workers_exit_without_a_supervising_audit(self):
        cases = [
            ("head", ["--probe-enclosure", AUDIO_URL, "audio/mp4", "1234"]),
            ("feed-alarm", ["--download-feed", FEED_URL]),
        ]
        for scenario, args in cases:
            with self.subTest(scenario=scenario):
                command = [sys.executable, audit.__file__, *args]
                result = subprocess.run(stubbed_worker_command(command, scenario),
                                        capture_output=True, timeout=3)
                self.assertEqual(result.returncode, -signal.SIGALRM)

    def test_total_remote_feed_deadline_covers_the_response_body(self):
        with (patch.object(audit, "FEED_TIMEOUT", 0.5, create=True),
              self.stub_worker("feed-body")):
            status, output = self.run_audit(remote=True)

        self.assertEqual(status, 1, output)
        self.assertIn(f"Cannot read feed {FEED_URL}: feed download exceeded 0.5 seconds", output)
        self.assertEqual(self.requests, [])

    def test_reports_remote_feed_http_error_before_requesting_audio(self):
        with self.stub_worker("feed-404"):
            status, output = self.run_audit(remote=True)

        self.assertEqual(status, 1, output)
        self.assertEqual(output, f"Cannot read feed {FEED_URL}: HTTP 404\n")
        self.assertEqual(self.requests, [])

    def test_names_failed_enclosure_when_worker_cannot_report_result(self):
        cases = (
            (OSError("process unavailable"), "cannot start audio check: process unavailable"),
            (subprocess.CompletedProcess([], -9, "", ""), "audio check exited with status -9"),
            (subprocess.TimeoutExpired([], 15, stderr="request: HEAD\n"),
             "audio check exceeded 15 seconds during HEAD"),
        )
        for result, diagnostic in cases:
            with self.subTest(diagnostic=diagnostic), patch.object(
                subprocess, "run", side_effect=[result]
            ):
                status, output = self.run_audit(AUDIO_URL, inline=False)
                self.assertEqual(status, 1, output)
                self.assertIn(f"FAIL {AUDIO_URL}\n  {diagnostic}", output)

    def test_reports_request_failures_and_continues(self):
        self.head_responses[AUDIO_URL] = (None, {})
        self.range_responses[AUDIO_URL] = (404, {})
        status, output = self.run_audit(AUDIO_URL, OTHER_URL)
        self.assertEqual(status, 1, output)
        self.assertIn("HEAD: host unavailable", output)
        self.assertIn("range: HTTP 404", output)
        self.assertIn(f"OK {OTHER_URL}", output)

    def test_does_not_follow_audio_redirects(self):
        redirect = (302, {"Location": OTHER_URL})
        self.head_responses[AUDIO_URL] = redirect
        self.range_responses[AUDIO_URL] = redirect
        status, output = self.run_audit(AUDIO_URL)
        self.assertEqual(status, 1, output)
        self.assertIn("HEAD: HTTP 302", output)
        self.assertIn("range: HTTP 302", output)
        self.assertEqual(self.requests, [
            (AUDIO_URL, "HEAD", None),
            (AUDIO_URL, "GET", "bytes=0-0"),
        ])

    def test_empty_feed_fails(self):
        status, output = self.run_audit()
        self.assertEqual(status, 1, output)
        self.assertIn("no episode enclosures", output)
        self.assertEqual(self.requests, [])

    def test_reports_missing_enclosure_and_checks_other_valid_items(self):
        cases = (
            ("missing-audio", episode_item(slug="missing-audio"), "FAIL item 1 (missing-audio)", True),
            ("title-only", episode_item(title="Bonus Talk"), "FAIL item 1 (Bonus Talk)", True),
            ("unlabeled", episode_item(), "FAIL item 2", False),
        )
        for name, invalid_item, expected_header, invalid_first in cases:
            with self.subTest(case=name):
                self.requests.clear()
                valid_item = episode_item(slug=EPISODE_SLUG, enclosures=(AUDIO_URL,))
                items = (invalid_item, valid_item) if invalid_first else (valid_item, invalid_item)
                status, output = self.run_audit(feed_bytes=custom_feed_xml(*items))
                self.assertEqual(status, 1, output)
                self.assertIn(expected_header, output)
                self.assertIn("episode item has no enclosure (expected 1)", output)
                self.assertIn(f"OK {AUDIO_URL}", output)
                self.assertIn(
                    "1 enclosures checked, 0 failed; 1 episode item failed enclosure count check.",
                    output,
                )
                self.assertEqual(self.requests, [
                    (AUDIO_URL, "HEAD", None),
                    (AUDIO_URL, "GET", "bytes=0-0"),
                ])

    def test_reports_duplicate_enclosures_and_checks_other_valid_items(self):
        third_url = "https://example.test/three.m4a"
        cases = (
            ("identical", "duplicate-same", (OTHER_URL, OTHER_URL)),
            ("distinct", "duplicate-distinct", (OTHER_URL, third_url)),
        )
        for name, slug, dup_urls in cases:
            with self.subTest(case=name):
                self.requests.clear()
                feed = custom_feed_xml(
                    episode_item(slug=EPISODE_SLUG, enclosures=(AUDIO_URL,)),
                    episode_item(slug=slug, enclosures=dup_urls),
                )
                status, output = self.run_audit(feed_bytes=feed)
                self.assertEqual(status, 1, output)
                self.assertIn(f"FAIL item 2 ({slug})", output)
                self.assertIn("episode item has 2 enclosures (expected 1)", output)
                self.assertIn(f"OK {AUDIO_URL}", output)
                self.assertIn(
                    "1 enclosures checked, 0 failed; 1 episode item failed enclosure count check.",
                    output,
                )
                self.assertEqual(self.requests, [
                    (AUDIO_URL, "HEAD", None),
                    (AUDIO_URL, "GET", "bytes=0-0"),
                ])

    def test_canceling_missing_and_duplicate_enclosures_both_fail_without_probing(self):
        feed = custom_feed_xml(
            episode_item(slug="same-slug"),
            episode_item(slug="same-slug", enclosures=(AUDIO_URL, OTHER_URL)),
        )
        status, output = self.run_audit(feed_bytes=feed)
        self.assertEqual(status, 1, output)
        self.assertIn("FAIL item 1 (same-slug)", output)
        self.assertIn("episode item has no enclosure (expected 1)", output)
        self.assertIn("FAIL item 2 (same-slug)", output)
        self.assertIn("episode item has 2 enclosures (expected 1)", output)
        self.assertIn(
            "0 enclosures checked, 0 failed; 2 episode items failed enclosure count check.",
            output,
        )
        self.assertEqual(self.requests, [])

    def test_single_episode_selection_ignores_invalid_siblings_and_rejects_invalid_target(self):
        third_url = "https://example.test/three.m4a"
        feed = custom_feed_xml(
            episode_item(slug=EPISODE_SLUG, enclosures=(AUDIO_URL,)),
            episode_item(slug="missing-audio"),
            episode_item(slug="duplicate-audio", enclosures=(OTHER_URL, third_url)),
        )
        for selection in (EPISODE_SLUG, AUDIO_URL):
            with self.subTest(valid_selection=selection):
                self.requests.clear()
                status, output = self.run_audit(feed_bytes=feed, selection=selection)
                self.assertEqual(status, 0, output)
                self.assertIn("1 enclosures checked, 0 failed.", output)
                self.assertEqual(self.requests, [
                    (AUDIO_URL, "HEAD", None),
                    (AUDIO_URL, "GET", "bytes=0-0"),
                ])

        invalid_cases = (
            ("missing-audio", "Episode 'missing-audio'", "has no enclosure (expected 1)"),
            ("duplicate-audio", "Episode 'duplicate-audio'", "has 2 enclosures (expected 1)"),
            (OTHER_URL, f"Episode 'duplicate-audio' matching {OTHER_URL!r}",
             "has 2 enclosures (expected 1)"),
        )
        for selection, expected_item, expected_reason in invalid_cases:
            with self.subTest(invalid_selection=selection):
                self.requests.clear()
                status, output = self.run_audit(feed_bytes=feed, selection=selection)
                self.assertEqual(status, 1, output)
                self.assertIn(expected_item, output)
                self.assertIn(expected_reason, output)
                self.assertEqual(self.requests, [])

    def test_mixed_feed_runs_subprocess_probe_for_valid_items_only(self):
        feed = custom_feed_xml(
            episode_item(slug="missing-audio"),
            episode_item(slug=EPISODE_SLUG, enclosures=(AUDIO_URL,)),
            episode_item(slug="duplicate-audio", enclosures=(OTHER_URL, OTHER_URL)),
        )
        with self.stub_worker("healthy"):
            status, output = self.run_audit(feed_bytes=feed, inline=False)
        self.assertEqual(status, 1, output)
        self.assertIn("FAIL item 1 (missing-audio)", output)
        self.assertIn(f"OK {AUDIO_URL}", output)
        self.assertIn("FAIL item 3 (duplicate-audio)", output)
        self.assertIn(
            "1 enclosures checked, 0 failed; 2 episode items failed enclosure count check.",
            output,
        )
        self.assertNotIn("request: ", output)

    def test_duplicate_slug_with_missing_enclosure_is_rejected_as_ambiguous(self):
        feed = custom_feed_xml(
            episode_item(slug=EPISODE_SLUG, enclosures=(AUDIO_URL,)),
            episode_item(slug=EPISODE_SLUG),
        )
        status, output = self.run_audit(feed_bytes=feed, selection=EPISODE_SLUG)
        self.assertEqual(status, 1, output)
        self.assertIn(f"Multiple episode items match {EPISODE_SLUG!r}", output)
        self.assertEqual(self.requests, [])

    def test_full_feed_names_both_episodes_that_share_one_audio_url_in_either_order(self):
        first = episode_item(slug="first-episode", enclosures=(AUDIO_URL,))
        unrelated = episode_item(slug="unrelated-episode", enclosures=(OTHER_URL,))
        second = episode_item(slug="second-episode", enclosures=(AUDIO_URL,))
        cases = (
            ((first, unrelated, second),
             "used by item 1 (first-episode) and item 3 (second-episode)"),
            ((second, unrelated, first),
             "used by item 1 (second-episode) and item 3 (first-episode)"),
        )
        for order, expected_users in cases:
            with self.subTest(users=expected_users):
                self.requests.clear()
                status, output = self.run_audit(feed_bytes=custom_feed_xml(*order))
                self.assertEqual(status, 1, output)
                self.assertIn(f"FAIL shared audio {AUDIO_URL}\n  {expected_users};"
                              " each episode needs its own audio file", output)
                self.assertNotIn(f"FAIL shared audio {OTHER_URL}", output)
                self.assertIn(
                    "3 enclosures checked, 0 failed;"
                    " 1 audio URL is shared by more than one episode item.",
                    output,
                )

    def test_full_feed_names_every_episode_and_url_that_is_shared(self):
        feed = custom_feed_xml(
            episode_item(slug="a", enclosures=(AUDIO_URL,)),
            episode_item(slug="b", enclosures=(AUDIO_URL,)),
            episode_item(title="Bonus Talk", enclosures=(AUDIO_URL,)),
            episode_item(slug="c", enclosures=(OTHER_URL,)),
            episode_item(enclosures=(OTHER_URL,)),
        )
        status, output = self.run_audit(feed_bytes=feed)
        self.assertEqual(status, 1, output)
        self.assertIn("used by item 1 (a), item 2 (b) and item 3 (Bonus Talk);", output)
        self.assertIn(f"FAIL shared audio {OTHER_URL}\n  used by item 4 (c) and item 5;",
                      output)
        self.assertIn("2 audio URLs are shared by more than one episode item.", output)

    def test_selecting_either_episode_or_the_shared_url_fails_without_probing(self):
        feed = custom_feed_xml(
            episode_item(slug="first-episode", enclosures=(AUDIO_URL,)),
            episode_item(slug="unrelated-episode", enclosures=(OTHER_URL,)),
            episode_item(slug="second-episode", enclosures=(AUDIO_URL,)),
        )
        expected = (f"FAIL shared audio {AUDIO_URL}\n"
                    "  used by item 1 (first-episode) and item 3 (second-episode);")
        for selection in ("first-episode", "second-episode", AUDIO_URL):
            with self.subTest(selection=selection):
                self.requests.clear()
                status, output = self.run_audit(feed_bytes=feed, selection=selection)
                self.assertEqual(status, 1, output)
                self.assertIn(expected, output)
                self.assertNotIn("Multiple episode", output)
                self.assertEqual(self.requests, [])

        for selection in ("unrelated-episode", OTHER_URL):
            with self.subTest(unrelated=selection):
                self.requests.clear()
                status, output = self.run_audit(feed_bytes=feed, selection=selection)
                self.assertEqual(status, 0, output)
                self.assertNotIn("shared audio", output)
                self.assertIn("1 enclosures checked, 0 failed.", output)
                self.assertEqual(self.requests, [
                    (OTHER_URL, "HEAD", None),
                    (OTHER_URL, "GET", "bytes=0-0"),
                ])

    def test_shared_url_counts_items_with_extra_enclosures_but_not_missing_ones(self):
        feed = custom_feed_xml(
            episode_item(slug="first-episode", enclosures=(AUDIO_URL,)),
            episode_item(slug="missing-audio"),
            episode_item(slug="two-files", enclosures=(OTHER_URL, AUDIO_URL)),
        )
        status, output = self.run_audit(feed_bytes=feed)
        self.assertEqual(status, 1, output)
        self.assertIn("used by item 1 (first-episode) and item 3 (two-files);", output)
        self.assertNotIn(f"FAIL shared audio {OTHER_URL}", output)
        self.assertIn("FAIL item 2 (missing-audio)", output)
        self.assertIn(
            "1 enclosures checked, 0 failed; 2 episode items failed enclosure count check;"
            " 1 audio URL is shared by more than one episode item.",
            output,
        )

        for selection in ("first-episode", "two-files"):
            with self.subTest(selection=selection):
                self.requests.clear()
                status, output = self.run_audit(feed_bytes=feed, selection=selection)
                self.assertEqual(status, 1, output)
                self.assertIn("used by item 1 (first-episode) and item 3 (two-files);", output)
                self.assertEqual(self.requests, [])
        self.assertIn("Episode 'two-files'", output)
        self.assertIn("has 2 enclosures (expected 1)", output)

    def test_distinct_query_strings_and_slugs_unlike_file_names_are_not_shared(self):
        query_url = f"{AUDIO_URL}?v=2"
        feed = custom_feed_xml(
            episode_item(slug="2026-01-07-first", enclosures=(AUDIO_URL,)),
            episode_item(slug="2026-01-14-renamed", enclosures=(query_url,)),
        )
        status, output = self.run_audit(feed_bytes=feed)
        self.assertEqual(status, 0, output)
        self.assertNotIn("shared audio", output)
        self.assertIn(f"OK {AUDIO_URL}", output)
        self.assertIn(f"OK {query_url}", output)
        self.assertIn("2 enclosures checked, 0 failed.", output)
        for selection in ("2026-01-07-first", "2026-01-14-renamed", AUDIO_URL, query_url):
            with self.subTest(selection=selection):
                status, output = self.run_audit(feed_bytes=feed, selection=selection)
                self.assertEqual(status, 0, output)
                self.assertIn("1 enclosures checked, 0 failed.", output)

    def test_shared_audio_fails_through_the_command_and_subprocess_probes(self):
        feed = custom_feed_xml(
            episode_item(slug="first-episode", enclosures=(AUDIO_URL,)),
            episode_item(slug="second-episode", enclosures=(AUDIO_URL,)),
        )
        with self.stub_worker("healthy"):
            status, output = self.run_audit(feed_bytes=feed, inline=False)
        self.assertEqual(status, 1, output)
        self.assertIn("used by item 1 (first-episode) and item 2 (second-episode);", output)
        self.assertIn(f"OK {AUDIO_URL}", output)
        self.assertIn("2 enclosures checked, 0 failed;"
                      " 1 audio URL is shared by more than one episode item.", output)

    def test_fails_when_206_response_omits_content_range(self):
        cases = (
            ("empty-headers", {}),
            ("content-length-only", {"Content-Length": "1"}),
        )
        for name, headers in cases:
            with self.subTest(case=name):
                self.range_responses[AUDIO_URL] = (206, headers)
                status, output = self.run_audit(AUDIO_URL)
                self.assertEqual(status, 1, output)
                self.assertIn(f"FAIL {AUDIO_URL}", output)
                self.assertIn("range: HTTP 206 (missing Content-Range)", output)

    def test_fails_when_206_content_range_is_malformed(self):
        cases = (
            ("empty", {"Content-Range": ""}),
            ("equals-separator", {"Content-Range": "bytes=0-0/1234"}),
            ("wrong-unit", {"Content-Range": "items 0-0/1234"}),
            ("unsatisfied-range", {"Content-Range": "bytes */1234"}),
            ("inverted-bounds", {"Content-Range": "bytes 2-1/1234"}),
            ("zero-total", {"Content-Range": "bytes 0-0/0"}),
            ("end-at-total", {"Content-Range": "bytes 0-1234/1234"}),
            ("trailing-text", {"Content-Range": "bytes 0-0/1234 extra"}),
            ("multiple-headers", {"Content-Range": ("bytes 0-0/1234", "bytes 1-1/1234")}),
        )
        for name, headers in cases:
            with self.subTest(case=name):
                self.range_responses[AUDIO_URL] = (206, headers)
                status, output = self.run_audit(AUDIO_URL)
                self.assertEqual(status, 1, output)
                self.assertIn(f"FAIL {AUDIO_URL}", output)
                self.assertIn("malformed Content-Range", output)

    def test_fails_when_206_content_range_has_wrong_offsets_or_total(self):
        cases = (
            ("wrong-offset", "bytes 1-1/1234"),
            ("wider-range", "bytes 0-1/1234"),
            ("full-range", "bytes 0-1233/1234"),
            ("wrong-total", "bytes 0-0/2345"),
            ("wrong-offset-and-total", "bytes 1-2/2345"),
        )
        for name, header in cases:
            with self.subTest(case=name):
                self.range_responses[AUDIO_URL] = (206, {"Content-Range": header})
                status, output = self.run_audit(AUDIO_URL)
                self.assertEqual(status, 1, output)
                self.assertIn(f"FAIL {AUDIO_URL}", output)
                self.assertIn(
                    f"mismatched Content-Range: {header}, expected bytes 0-0/1234",
                    output,
                )

    def test_fails_when_206_content_range_has_unknown_total(self):
        self.range_responses[AUDIO_URL] = (206, {"Content-Range": "bytes 0-0/*"})
        status, output = self.run_audit(AUDIO_URL)
        self.assertEqual(status, 1, output)
        self.assertIn(f"FAIL {AUDIO_URL}", output)
        self.assertIn(
            "mismatched Content-Range: bytes 0-0/*, unknown total, expected bytes 0-0/1234",
            output,
        )

    def test_fails_when_206_content_length_conflicts_or_is_malformed(self):
        cases = (
            ("zero", "0", "conflicting Content-Length: 0, expected 1"),
            ("two-bytes", "2", "conflicting Content-Length: 2, expected 1"),
            ("full-size", "1234", "conflicting Content-Length: 1234, expected 1"),
            ("empty", "", "malformed Content-Length: (empty), expected 1"),
            ("non-numeric", "abc", "malformed Content-Length: abc, expected 1"),
            ("multiple", ("1", "2"), "conflicting Content-Length: multiple headers, expected 1"),
        )
        for name, length_value, expected_text in cases:
            with self.subTest(case=name):
                self.range_responses[AUDIO_URL] = (
                    206, {"Content-Range": "bytes 0-0/1234", "Content-Length": length_value}
                )
                status, output = self.run_audit(AUDIO_URL)
                self.assertEqual(status, 1, output)
                self.assertIn(f"FAIL {AUDIO_URL}", output)
                self.assertIn(expected_text, output)

    def test_accepts_good_206_response_with_or_without_optional_content_length(self):
        cases = (
            ("without-length", {"Content-Range": "bytes 0-0/1234"}, "bytes 0-0/1234"),
            ("uppercase-unit", {"Content-Range": "BYTES 0-0/1234"}, "BYTES 0-0/1234"),
            ("matching-length", {"Content-Range": "bytes 0-0/1234", "Content-Length": "1"},
             "bytes 0-0/1234"),
        )
        for name, headers, expected_range in cases:
            with self.subTest(case=name):
                self.range_responses[AUDIO_URL] = (206, headers)
                status, output = self.run_audit(AUDIO_URL)
                self.assertEqual(status, 0, output)
                self.assertIn(f"OK {AUDIO_URL}", output)
                self.assertIn(f"range: HTTP 206 ({expected_range})", output)

    def test_subprocess_probe_rejects_mismatched_content_range_and_continues(self):
        with self.stub_worker("bad-range"):
            status, output = self.run_audit(AUDIO_URL, OTHER_URL, inline=False)
        self.assertEqual(status, 1, output)
        self.assertIn(f"FAIL {AUDIO_URL}", output)
        self.assertIn("mismatched Content-Range: bytes 1-1/1234, expected bytes 0-0/1234", output)
        self.assertIn(f"OK {OTHER_URL}", output)
        self.assertIn("range: HTTP 206 (bytes 0-0/1234)", output)
        self.assertIn("2 enclosures checked, 1 failed.", output)

    def test_range_content_type_must_not_contradict_the_declared_audio_type(self):
        def parsed(raw):
            return parse_headers(BytesIO(raw.encode("iso-8859-1")))

        head = parsed("Content-Type: audio/mp4\r\nContent-Length: 1234\r\n\r\n")
        good_range = "Content-Range: bytes 0-0/1234\r\nContent-Length: 1\r\n"
        expected = "expected audio/mp4"
        cases = (
            ("absent", "", None),
            ("matching", "Content-Type: audio/mp4\r\n", None),
            ("matching-case-and-parameters",
             "content-type: AUDIO/MP4 ; codecs=mp4a.40.2\r\n", None),
            ("other-audio-subtype", "Content-Type: audio/mpeg\r\n",
             f"conflicting Content-Type: 'audio/mpeg', {expected}"),
            ("html", "Content-Type: text/html\r\n",
             f"conflicting Content-Type: 'text/html', {expected}"),
            ("html-with-charset", "Content-Type: text/html; charset=utf-8\r\n",
             f"conflicting Content-Type: 'text/html; charset=utf-8', {expected}"),
            ("octet-stream", "Content-Type: application/octet-stream\r\n",
             f"conflicting Content-Type: 'application/octet-stream', {expected}"),
            ("audio-wildcard", "Content-Type: audio/*\r\n",
             f"conflicting Content-Type: 'audio/*', {expected}"),
            ("empty", "Content-Type: \r\n", f"conflicting Content-Type: '', {expected}"),
            ("duplicate-audio-first", "Content-Type: audio/mp4\r\ncontent-type: text/html\r\n",
             "conflicting Content-Type: multiple headers ('audio/mp4' and 'text/html'), "
             + expected),
            ("duplicate-html-first", "Content-Type: text/html\r\nContent-Type: audio/mp4\r\n",
             "conflicting Content-Type: multiple headers ('text/html' and 'audio/mp4'), "
             + expected),
            ("duplicate-agreeing", "Content-Type: audio/mp4\r\nContent-Type: audio/mp4\r\n",
             "conflicting Content-Type: multiple headers ('audio/mp4' and 'audio/mp4'), "
             + expected),
        )
        for name, type_lines, reason in cases:
            with self.subTest(case=name):
                range_headers = parsed(f"{type_lines}{good_range}\r\n")
                probes = [(200, head, "HTTP 200"), (206, range_headers, "HTTP 206")]
                stdout = StringIO()
                with (patch.object(audit, "probe", side_effect=probes),
                      redirect_stdout(stdout)):
                    passed = audit.check_enclosure(
                        {"url": AUDIO_URL, "type": "audio/mp4", "length": "1234"}
                    )
                output = stdout.getvalue()
                self.assertIs(passed, reason is None, output)
                self.assertIn(f"{'OK' if reason is None else 'FAIL'} {AUDIO_URL}", output)
                self.assertIn("type: audio/mp4 -> audio/mp4 | length: 1234 -> 1234", output)
                if reason is None:
                    self.assertIn("range: HTTP 206 (bytes 0-0/1234)\n", output)
                else:
                    self.assertIn(f"range: HTTP 206 (bytes 0-0/1234; {reason})\n", output)

    def test_range_content_type_note_follows_other_range_faults(self):
        self.range_responses[AUDIO_URL] = (
            206, {"Content-Type": "text/html", "Content-Range": "bytes 1-1/1234",
                  "Content-Length": "2"},
        )
        status, output = self.run_audit(AUDIO_URL)
        self.assertEqual(status, 1, output)
        self.assertIn(
            "range: HTTP 206 (mismatched Content-Range: bytes 1-1/1234, expected bytes 0-0/1234; "
            "conflicting Content-Length: 2, expected 1; "
            "conflicting Content-Type: 'text/html', expected audio/mp4)",
            output,
        )

    def test_command_fails_on_html_range_response_and_checks_the_next_enclosure(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "feed.xml"
            path.write_bytes(feed_xml(AUDIO_URL, OTHER_URL))
            command = [sys.executable, audit.__file__, str(path)]
            result = subprocess.run(stubbed_worker_command(command, "html-range"),
                                    capture_output=True, text=True, timeout=30)
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertEqual(result.stderr, "")
        self.assertIn(f"FAIL {AUDIO_URL}\n", result.stdout)
        self.assertIn("range: HTTP 206 (bytes 0-0/1234; "
                      "conflicting Content-Type: 'text/html', expected audio/mp4)", result.stdout)
        self.assertIn(f"OK {OTHER_URL}\n", result.stdout)
        self.assertIn("2 enclosures checked, 1 failed.", result.stdout)

    def test_handles_overlong_decimal_strings_without_int_conversion_errors(self):
        zeros = "0" * 5000
        huge = "9" * 5000
        with self.subTest(case="leading-zeros-match"):
            self.range_responses[AUDIO_URL] = (
                206,
                {
                    "Content-Range": f"bytes {zeros}-{zeros}/{zeros}1234",
                    "Content-Length": f"{zeros}1",
                },
            )
            status, output = self.run_audit(AUDIO_URL)
            self.assertEqual(status, 0, output)
            self.assertIn(f"OK {AUDIO_URL}", output)

        with self.subTest(case="huge-mismatch"):
            self.range_responses[AUDIO_URL] = (
                206,
                {"Content-Range": f"bytes 0-0/{huge}", "Content-Length": huge},
            )
            status, output = self.run_audit(AUDIO_URL)
            self.assertEqual(status, 1, output)
            self.assertIn(f"FAIL {AUDIO_URL}", output)
            self.assertIn("mismatched Content-Range:", output)
            self.assertIn("conflicting Content-Length:", output)

        with self.subTest(case="huge-declared-length"):
            feed = custom_feed_xml(
                f'<item><link>https://example.test/podcast/{EPISODE_SLUG}/</link>'
                f'<enclosure url="{AUDIO_URL}" type="audio/mp4" length="{huge}"/></item>'
            )
            self.head_responses[AUDIO_URL] = (
                200, {"Content-Type": "audio/mp4", "Content-Length": huge}
            )
            self.range_responses[AUDIO_URL] = (
                206, {"Content-Range": f"bytes 0-0/{huge}", "Content-Length": "1"}
            )
            status, output = self.run_audit(feed_bytes=feed)
            self.assertEqual(status, 0, output)
            self.assertIn(f"OK {AUDIO_URL}", output)
