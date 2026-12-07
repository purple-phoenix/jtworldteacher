"""Audit podcast enclosure headers and byte-range support without reading audio."""

import argparse
from http.client import HTTPException
import subprocess
import sys
from urllib.error import HTTPError, URLError
from urllib.parse import unquote, urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener
import xml.etree.ElementTree as ET


class NoRedirects(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        # urllib can turn a redirected HEAD into a GET without a Range header.
        return None


HTTP = build_opener(NoRedirects())
LIVE_FEED = "https://jtworldteacher.com/feed.xml"
ENCLOSURE_TIMEOUT = 15


def open_request(url, method="GET", byte_range=None):
    headers = {"User-Agent": "PeakMindFeedAudioCheck/1.0"}
    if byte_range is not None:
        headers["Range"] = byte_range
    return HTTP.open(Request(url, headers=headers, method=method), timeout=15)


def read_feed(source):
    if source.startswith(("https://", "http://")):
        with open_request(source) as response:
            return ET.parse(response)
    return ET.parse(source)


def probe(url, method, byte_range=None):
    try:
        with open_request(url, method, byte_range) as response:
            return response.status, response.headers, f"HTTP {response.status}"
    except HTTPError as error:
        with error:
            return error.code, {}, f"HTTP {error.code}"
    except URLError as error:
        return None, {}, str(error.reason)
    except (OSError, HTTPException, ValueError) as error:
        return None, {}, str(error)


def mime_type(value):
    return value.split(";", 1)[0].strip().lower()


def byte_count(value):
    value = value.strip()
    if value.isascii() and value.isdecimal():
        return value.lstrip("0") or "0"
    return None


def check_enclosure(enclosure):
    url = enclosure.get("url", "")
    declared_type = enclosure.get("type", "")
    declared_length = enclosure.get("length", "")

    try:
        address = urlsplit(url)
        valid_url = address.scheme in {"http", "https"} and address.hostname
    except ValueError:
        valid_url = False
    if not valid_url or not mime_type(declared_type) or byte_count(declared_length) is None:
        print(f"FAIL {url or '(missing URL)'}")
        print("  enclosure needs an HTTP(S) URL, a type and a byte length")
        return False

    head_status, headers, head_result = probe(url, "HEAD")
    range_status, _, range_result = probe(url, "GET", byte_range="bytes=0-0")
    served_type = headers.get("Content-Type", "")
    served_length = headers.get("Content-Length", "")
    passed = (
        head_status == 200
        and mime_type(declared_type) == mime_type(served_type)
        and byte_count(declared_length) == byte_count(served_length)
        and range_status == 206
    )
    print(f"{'OK' if passed else 'FAIL'} {url}")
    print(f"  type: {declared_type} -> {served_type or '(missing)'}"
          f" | length: {declared_length} -> {served_length or '(missing)'}"
          f" | HEAD: {head_result} | range: {range_result}")
    return passed


def check_enclosure_with_deadline(enclosure):
    url = enclosure.get("url", "")
    label = url or "(missing URL)"
    command = [sys.executable, __file__, "--probe-enclosure", url,
               enclosure.get("type", ""), enclosure.get("length", "")]
    # Bound both requests with one deadline, even if DNS or response headers stall.
    try:
        result = subprocess.run(command, capture_output=True, text=True,
                                timeout=ENCLOSURE_TIMEOUT)
    except subprocess.TimeoutExpired:
        print(f"FAIL {label}\n  audio check exceeded {ENCLOSURE_TIMEOUT} seconds")
        return False
    except OSError as error:
        print(f"FAIL {label}\n  cannot start audio check: {error}")
        return False

    if result.stdout:
        print(result.stdout, end="")
    elif result.returncode:
        print(f"FAIL {label}\n  audio check exited with status {result.returncode}")
    print(result.stderr, end="", file=sys.stderr)
    return result.returncode == 0


def matches_episode(item, enclosure, selector):
    if selector == enclosure.get("url"):
        return True
    try:
        path = urlsplit(item.findtext("link", "")).path.rstrip("/")
    except ValueError:
        return False
    return bool(path) and unquote(path.rsplit("/", 1)[-1]) == selector


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("feed", nargs="?", default=LIVE_FEED,
                        help="path to a built RSS file or a feed URL (default: %(default)s)")
    parser.add_argument("--episode", metavar="SLUG_OR_URL",
                        help="check only the episode with this page slug or enclosure URL")
    args = parser.parse_args(argv)
    try:
        items = read_feed(args.feed).findall("channel/item")
    except HTTPError as error:
        with error:
            print(f"Cannot read feed {args.feed}: HTTP {error.code}", file=sys.stderr)
        return 1
    except (OSError, HTTPException, ValueError, ET.ParseError) as error:
        print(f"Cannot read feed {args.feed}: {error}", file=sys.stderr)
        return 1

    enclosures = [
        enclosure for item in items for enclosure in item.findall("enclosure")
        if args.episode is None or matches_episode(item, enclosure, args.episode)
    ]
    if args.episode is not None:
        if not enclosures:
            print(f"No episode enclosure matches {args.episode!r} in {args.feed}.", file=sys.stderr)
            return 1
        if len(enclosures) > 1:
            print(f"Multiple episode enclosures match {args.episode!r} in {args.feed}.",
                  file=sys.stderr)
            return 1
    elif not enclosures:
        print(f"Feed {args.feed} has no episode enclosures.", file=sys.stderr)
        return 1

    failures = sum(not check_enclosure_with_deadline(enclosure) for enclosure in enclosures)
    print(f"{len(enclosures)} enclosures checked, {failures} failed.")
    return int(failures > 0)


if __name__ == "__main__":
    if len(sys.argv) == 5 and sys.argv[1] == "--probe-enclosure":
        url, media_type, length = sys.argv[2:]
        sys.exit(int(not check_enclosure({"url": url, "type": media_type, "length": length})))
    sys.exit(main())
