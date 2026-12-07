"""Check the feed audit against an in-memory HTTPS transport."""

from contextlib import nullcontext, redirect_stderr, redirect_stdout
from email.message import Message
from io import BytesIO, StringIO
from pathlib import Path
import runpy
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


def run_slow_probe():
    script = sys.argv.pop(1)
    transport = CheckFeedAudioTests()
    transport.setUp()

    def open_https(request):
        if request.full_url == AUDIO_URL:
            time.sleep(2)
        return transport.open_https(request)

    with patch.object(HTTPSHandler, "https_open", side_effect=open_https):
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
            status, values = self.range_responses.get(url, (206, {}))
        if status is None:
            raise URLError("host unavailable")
        for name, value in values.items():
            headers[name] = value
        response = self.response(url, headers, status)
        response.read = Mock(side_effect=AssertionError("audio body must not be read"))
        return response

    @staticmethod
    def response(url, headers, status, body=b""):
        response = addinfourl(BytesIO(body), headers, url, status)
        response.msg = "fake HTTPS response"
        return response

    def run_audit(self, *urls, remote=False, selection=None, inline=True):
        stdout, stderr = StringIO(), StringIO()
        launcher = (patch.object(audit, "check_enclosure_with_deadline",
                                 audit.check_enclosure, create=True) if inline else nullcontext())
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "feed.xml"
            path.write_bytes(feed_xml(*urls))
            args = [FEED_URL if remote else str(path)]
            if selection is not None:
                args.extend(["--episode", selection])
            with launcher, redirect_stdout(stdout), redirect_stderr(stderr):
                try:
                    status = audit.main(args)
                except SystemExit as error:
                    status = error.code
        return status, stdout.getvalue() + stderr.getvalue()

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
        status, output = self.run_audit(remote=True)
        self.assertEqual(status, 1, output)
        self.assertIn(f"FAIL {AUDIO_URL}", output)
        self.assertIn("type: audio/mp4 -> audio/mp4a-latm", output)
        self.assertEqual(self.requests[0], (FEED_URL, "GET", None))

    def test_reports_wrong_content_length(self):
        self.head_responses[AUDIO_URL] = (
            200, {"Content-Type": "audio/mp4", "Content-Length": "2345"}
        )
        status, output = self.run_audit(AUDIO_URL)
        self.assertEqual(status, 1, output)
        self.assertIn("length: 1234 -> 2345", output)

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
        run = subprocess.run

        def launch_fake_transport(command, **kwargs):
            bootstrap = (
                "import runpy, sys; "
                "runpy.run_path(sys.argv.pop(1))['run_slow_probe']()"
            )
            return run([command[0], "-c", bootstrap, __file__, *command[1:]], **kwargs)

        with (patch.object(audit, "ENCLOSURE_TIMEOUT", 3, create=True),
              patch.object(subprocess, "run", side_effect=launch_fake_transport)):
            status, output = self.run_audit(AUDIO_URL, OTHER_URL, inline=False)

        self.assertEqual(status, 1, output)
        self.assertIn(f"FAIL {AUDIO_URL}\n  audio check exceeded 3 seconds", output)
        self.assertIn(f"OK {OTHER_URL}", output)
        self.assertIn("2 enclosures checked, 1 failed.", output)

    def test_names_failed_enclosure_when_worker_cannot_report_result(self):
        cases = (
            (OSError("process unavailable"), "cannot start audio check: process unavailable"),
            (subprocess.CompletedProcess([], -9, "", ""), "audio check exited with status -9"),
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
