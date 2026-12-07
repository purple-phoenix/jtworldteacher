"""Audit podcast enclosure headers and byte-range support without reading audio."""

import argparse
from http.client import HTTPException
import sys
from urllib.error import HTTPError, URLError
from urllib.parse import urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener
import xml.etree.ElementTree as ET


class NoRedirects(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        # urllib can turn a redirected HEAD into a GET without a Range header.
        return None


HTTP = build_opener(NoRedirects())
LIVE_FEED = "https://jtworldteacher.com/feed.xml"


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


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("feed", nargs="?", default=LIVE_FEED,
                        help="path to a built RSS file or a feed URL (default: %(default)s)")
    args = parser.parse_args(argv)
    try:
        enclosures = read_feed(args.feed).findall("channel/item/enclosure")
    except HTTPError as error:
        with error:
            print(f"Cannot read feed {args.feed}: HTTP {error.code}", file=sys.stderr)
        return 1
    except (OSError, HTTPException, ValueError, ET.ParseError) as error:
        print(f"Cannot read feed {args.feed}: {error}", file=sys.stderr)
        return 1

    if not enclosures:
        print(f"Feed {args.feed} has no episode enclosures.", file=sys.stderr)
        return 1

    failures = sum(not check_enclosure(enclosure) for enclosure in enclosures)
    print(f"{len(enclosures)} enclosures checked, {failures} failed.")
    return int(failures > 0)


if __name__ == "__main__":
    sys.exit(main())
