"""Check the feed audit against an in-memory HTTPS transport."""

from contextlib import redirect_stderr, redirect_stdout
from email.message import Message
from io import BytesIO, StringIO
from pathlib import Path
import sys
import tempfile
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


def feed_xml(*urls):
    items = "".join(
        f'<item><enclosure url="{url}" type="audio/mp4" length="1234"/></item>'
        for url in urls
    )
    return f"<rss><channel>{items}</channel></rss>".encode()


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

    def run_audit(self, *urls, remote=False):
        stdout, stderr = StringIO(), StringIO()
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "feed.xml"
            path.write_bytes(feed_xml(*urls))
            with redirect_stdout(stdout), redirect_stderr(stderr):
                status = audit.main([FEED_URL if remote else str(path)])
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
