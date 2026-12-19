"""Audit podcast enclosure headers and byte-range support without reading audio."""

import argparse
from http.client import HTTPException
from io import BytesIO
import re
import shutil
import signal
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
FEED_TIMEOUT = 15
REQUEST_MARKER = "request: "
ALARM_SIGNAL = getattr(signal, "SIGALRM", None)
CONTENT_RANGE_RE = re.compile(
    r"^bytes ([0-9]+)-([0-9]+)/([0-9]+|\*)\Z",
    re.ASCII | re.IGNORECASE,
)
# RFC 6838 section 4.2 names, which leave out wildcards such as audio/*.
AUDIO_TYPE_RE = re.compile(r"^audio/[a-z0-9][a-z0-9!#$&^_.+-]{0,126}\Z", re.ASCII | re.IGNORECASE)


def arm_worker_deadline(seconds):
    if ALARM_SIGNAL is not None:
        # The kernel enforces this even if the audit process dies while a request blocks.
        signal.signal(ALARM_SIGNAL, signal.SIG_DFL)
        signal.pthread_sigmask(signal.SIG_UNBLOCK, {ALARM_SIGNAL})
        signal.alarm(seconds)


def worker_timed_out(result):
    return result is None or (ALARM_SIGNAL is not None and result.returncode == -ALARM_SIGNAL)


def open_request(url, method="GET", byte_range=None):
    headers = {"User-Agent": "PeakMindFeedAudioCheck/1.0"}
    if byte_range is not None:
        headers["Range"] = byte_range
    return HTTP.open(Request(url, headers=headers, method=method), timeout=15)


def read_feed(source):
    if not source.startswith(("https://", "http://")):
        return ET.parse(source)

    # A socket read timeout alone still allows a feed to arrive one byte at a time.
    try:
        result = subprocess.run([sys.executable, __file__, "--download-feed", source],
                                capture_output=True, timeout=FEED_TIMEOUT)
    except subprocess.TimeoutExpired:
        result = None
    if worker_timed_out(result):
        raise TimeoutError(f"feed download exceeded {FEED_TIMEOUT:g} seconds")
    if result.returncode:
        detail = result.stderr.decode(errors="replace").strip()
        raise ValueError(detail or f"feed download exited with status {result.returncode}")
    return ET.parse(BytesIO(result.stdout))


def download_feed(source):
    try:
        with open_request(source) as response:
            shutil.copyfileobj(response, sys.stdout.buffer)
    except HTTPError as error:
        with error:
            print(f"HTTP {error.code}", file=sys.stderr)
        return 1
    except (OSError, HTTPException, ValueError) as error:
        print(error, file=sys.stderr)
        return 1
    return 0


def probe(url, method, byte_range=None, *, report_progress=False):
    if report_progress:
        request = "range GET" if byte_range else method
        print(f"{REQUEST_MARKER}{request}", file=sys.stderr, flush=True)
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


def audio_type(value):
    media_type = value.split(";", 1)[0].strip(" \t")
    # Match before lowercasing: str.lower() turns some non-ASCII letters into ASCII ones.
    return media_type.lower() if AUDIO_TYPE_RE.match(media_type) else None


def normalized_digits(value):
    return value.lstrip("0") or "0"


def decimal_key(value):
    return len(value), value


def byte_count(value):
    value = value.strip()
    if value.isascii() and value.isdecimal():
        return normalized_digits(value)
    return None


def length_key(value):
    """Compare repeated lengths by number when valid, else by their exact trimmed text.

    Unparseable values all have a byte_count of None, so comparing only numbers would
    call two different bad values (such as -1 and -2) a repeat of one value.
    """
    count = byte_count(value)
    return ("bytes", count) if count is not None else ("text", value.strip())


def header_values(headers, name):
    if hasattr(headers, "get_all"):
        return headers.get_all(name) or []
    target = name.lower()
    return [value for key, value in headers.items() if key.lower() == target]


def parse_content_range(value):
    match = CONTENT_RANGE_RE.match(value.strip(" \t"))
    if not match:
        return None
    # Compare normalized decimal strings so overlong headers never hit Python's int digit limit.
    start = normalized_digits(match.group(1))
    end = normalized_digits(match.group(2))
    total_text = match.group(3)
    total = None if total_text == "*" else normalized_digits(total_text)
    # RFC 9110 section 14.4 requires first-pos <= last-pos < complete-length.
    if decimal_key(start) > decimal_key(end) or (
        total is not None and decimal_key(end) >= decimal_key(total)
    ):
        return None
    return start, end, total


def range_type_note(headers, expected_type):
    """Return why the range response's Content-Type contradicts the enclosure, or None.

    A missing Content-Type is allowed, as before: only a stated, different format fails.
    """
    type_values = header_values(headers, "Content-Type")
    if not type_values or expected_type is None:
        return None
    # Quote each value: a parameter's ";" would otherwise read as the detail separator.
    shown = " and ".join(ascii(value.strip(" \t")) for value in type_values)
    if len(type_values) > 1:
        # Even agreeing repeats fail, as for the HEAD Content-Type and range Content-Length.
        return f"conflicting Content-Type: multiple headers ({shown}), expected {expected_type}"
    if audio_type(type_values[0]) != expected_type:
        return f"conflicting Content-Type: {shown}, expected {expected_type}"
    return None


def check_range_response(status, headers, result, expected_total, expected_start=0, expected_end=0,
                         expected_type=None):
    if status != 206:
        return False, result

    expected_start_text = str(expected_start)
    expected_end_text = str(expected_end)
    expected_total_text = normalized_digits(str(expected_total))
    expected_bytes = str(expected_end - expected_start + 1)
    expected_range = f"bytes {expected_start_text}-{expected_end_text}/{expected_total_text}"

    range_values = header_values(headers, "Content-Range")
    if not range_values:
        range_ok = False
        range_note = "missing Content-Range"
    elif len(range_values) > 1:
        range_ok = False
        range_note = "malformed Content-Range: multiple headers"
    else:
        raw_range = range_values[0].strip(" \t")
        parsed = parse_content_range(range_values[0])
        if parsed is None:
            range_ok = False
            range_note = f"malformed Content-Range: {raw_range or '(empty)'}"
        else:
            start, end, total = parsed
            if total is None:
                range_ok = False
                if (start, end) == (expected_start_text, expected_end_text):
                    range_note = (f"mismatched Content-Range: {raw_range}, "
                                  f"unknown total, expected {expected_range}")
                else:
                    range_note = (f"mismatched Content-Range: {raw_range}, "
                                  f"expected {expected_range}")
            elif (
                (start, end) != (expected_start_text, expected_end_text)
                or total != expected_total_text
            ):
                range_ok = False
                range_note = (f"mismatched Content-Range: {raw_range}, "
                              f"expected {expected_range}")
            else:
                range_ok = True
                range_note = raw_range

    length_values = header_values(headers, "Content-Length")
    length_ok = True
    length_note = None
    if len(length_values) > 1:
        length_ok = False
        length_note = f"conflicting Content-Length: multiple headers, expected {expected_bytes}"
    elif length_values:
        cleaned_length = length_values[0].strip(" \t")
        if not (cleaned_length.isascii() and cleaned_length.isdecimal()):
            length_ok = False
            length_note = (f"malformed Content-Length: {cleaned_length or '(empty)'}, "
                           f"expected {expected_bytes}")
        elif normalized_digits(cleaned_length) != expected_bytes:
            length_ok = False
            length_note = (f"conflicting Content-Length: {cleaned_length}, "
                           f"expected {expected_bytes}")

    type_note = range_type_note(headers, expected_type)
    detail = "; ".join(note for note in (range_note, length_note, type_note) if note)
    return range_ok and length_ok and type_note is None, f"{result} ({detail})"


def check_enclosure(enclosure, *, report_progress=False):
    url = enclosure.get("url", "")
    declared_type = enclosure.get("type", "")
    declared_length = enclosure.get("length", "")

    try:
        address = urlsplit(url)
        valid_url = address.scheme in {"http", "https"} and address.hostname
    except ValueError:
        valid_url = False
    expected_length = byte_count(declared_length)
    if not valid_url or not declared_type.strip() or expected_length is None:
        print(f"FAIL {url or '(missing URL)'}")
        print("  enclosure needs an HTTP(S) URL, a type and a byte length")
        return False
    expected_type = audio_type(declared_type)
    if expected_type is None:
        print(f"FAIL {url}")
        print("  enclosure type must name one audio format, such as audio/mp4,"
              f" not {ascii(declared_type)}")
        return False

    head_status, headers, head_result = probe(url, "HEAD", report_progress=report_progress)
    range_status, range_headers, range_result = probe(url, "GET", byte_range="bytes=0-0",
                                                      report_progress=report_progress)
    served_types = header_values(headers, "Content-Type")
    served_lengths = header_values(headers, "Content-Length")
    range_ok, range_detail = check_range_response(
        range_status, range_headers, range_result, expected_length,
        expected_type=expected_type,
    )
    passed = (
        head_status == 200
        and [audio_type(value) for value in served_types] == [expected_type]
        and [byte_count(value) for value in served_lengths] == [expected_length]
        and range_ok
    )
    shown_lengths = " and ".join(served_lengths)
    print(f"{'OK' if passed else 'FAIL'} {url}")
    print(f"  type: {declared_type} -> {' and '.join(served_types) or '(missing)'}"
          f" | length: {declared_length} -> {shown_lengths or '(missing)'}"
          f" | HEAD: {head_result} | range: {range_detail}")
    if len(served_lengths) > 1:
        # Even a repeat of one value fails, as in the range check and for Content-Type.
        kind = "repeated" if len({length_key(v) for v in served_lengths}) == 1 else "conflicting"
        print(f"  {kind} HEAD Content-Length: {shown_lengths},"
              f" expected one header of {declared_length}")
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
        stderr = result.stderr
    except subprocess.TimeoutExpired as error:
        result = None
        stderr = error.stderr or ""
        if isinstance(stderr, bytes):
            stderr = stderr.decode(errors="replace")
    except OSError as error:
        print(f"FAIL {label}\n  cannot start audio check: {error}")
        return False

    phase = None
    for line in stderr.splitlines(keepends=True):
        if line.startswith(REQUEST_MARKER):
            phase = line.removeprefix(REQUEST_MARKER).strip()
        else:
            print(line, end="", file=sys.stderr)

    if worker_timed_out(result):
        timing = f"during {phase}" if phase else "before a request started"
        print(f"FAIL {label}\n  audio check exceeded {ENCLOSURE_TIMEOUT:g} seconds {timing}")
        return False
    if result.stdout:
        print(result.stdout, end="")
    elif result.returncode:
        print(f"FAIL {label}\n  audio check exited with status {result.returncode}")
    return result.returncode == 0


def episode_slug(item):
    try:
        path = urlsplit(item.findtext("link", "").strip()).path.rstrip("/")
    except ValueError:
        return None
    if not path:
        return None
    return unquote(path.rsplit("/", 1)[-1]) or None


def item_label(item, index):
    slug = episode_slug(item)
    if slug:
        return slug
    for tag in ("title", "link", "guid"):
        text = (item.findtext(tag) or "").strip()
        if text:
            return text
    return f"item {index}"


def matches_episode(item, selector):
    if not selector:
        return False
    if episode_slug(item) == selector:
        return True
    return any(enclosure.get("url") == selector for enclosure in item.findall("enclosure"))


def enclosure_count_reason(count):
    if count == 0:
        return "episode item has no enclosure (expected 1)"
    return f"episode item has {count} enclosures (expected 1)"


def numbered_label(item, index):
    label = item_label(item, index)
    return label if label == f"item {index}" else f"item {index} ({label})"


def shared_audio_urls(items):
    """Map each enclosure URL used by more than one item to those (index, item) pairs.

    URLs compare as exact strings, so two files that differ only by query string stay
    separate. A URL repeated inside one item is left to the enclosure count check.
    """
    users = {}
    for index, item in enumerate(items, 1):
        for url in dict.fromkeys(e.get("url", "") for e in item.findall("enclosure")):
            if url:
                users.setdefault(url, []).append((index, item))
    return {url: pairs for url, pairs in users.items() if len(pairs) > 1}


def report_shared_audio(url, pairs, file=None):
    labels = [numbered_label(item, index) for index, item in pairs]
    names = f"{', '.join(labels[:-1])} and {labels[-1]}"
    print(f"FAIL shared audio {url}", file=file)
    print(f"  used by {names}; each episode needs its own audio file", file=file)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("feed", nargs="?", default=LIVE_FEED,
                        help="path to a built RSS file or a feed URL (default: %(default)s)")
    parser.add_argument("--episode", metavar="SLUG_OR_URL",
                        help="check only the episode with this page slug or enclosure URL")
    args = parser.parse_args(argv)
    try:
        items = read_feed(args.feed).findall("channel/item")
    except (OSError, HTTPException, ValueError, ET.ParseError) as error:
        print(f"Cannot read feed {args.feed}: {error}", file=sys.stderr)
        return 1

    shared_urls = shared_audio_urls(items)

    if args.episode is not None:
        matched_items = [
            (index, item) for index, item in enumerate(items, 1)
            if matches_episode(item, args.episode)
        ]
        if not matched_items:
            print(f"No episode enclosure matches {args.episode!r} in {args.feed}.", file=sys.stderr)
            return 1
        if len(matched_items) > 1 and matched_items == shared_urls.get(args.episode):
            report_shared_audio(args.episode, matched_items, file=sys.stderr)
            return 1
        if len(matched_items) > 1:
            total_enclosures = sum(len(item.findall("enclosure")) for _, item in matched_items)
            subject = "episode enclosures" if total_enclosures > 1 else "episode items"
            print(f"Multiple {subject} match {args.episode!r} in {args.feed}.",
                  file=sys.stderr)
            return 1
        index, item = matched_items[0]
        enclosures = item.findall("enclosure")
        # Only a duplicate involving the selected episode fails a narrow check.
        selected_shared = [url for url in dict.fromkeys(e.get("url", "") for e in enclosures)
                           if url in shared_urls]
        for url in selected_shared:
            report_shared_audio(url, shared_urls[url], file=sys.stderr)
        if len(enclosures) != 1:
            label = item_label(item, index)
            target = (f"Episode {label!r}" if label == args.episode
                      else f"Episode {label!r} matching {args.episode!r}")
            detail = ("has no enclosure (expected 1)" if not enclosures
                      else f"has {len(enclosures)} enclosures (expected 1)")
            print(f"{target} in {args.feed} {detail}.", file=sys.stderr)
            return 1
        if selected_shared:
            return 1
        failed = int(not check_enclosure_with_deadline(enclosures[0]))
        print(f"1 enclosures checked, {failed} failed.")
        return failed

    if not items:
        print(f"Feed {args.feed} has no episode enclosures.", file=sys.stderr)
        return 1

    for url, pairs in shared_urls.items():
        report_shared_audio(url, pairs)

    checked = 0
    enclosure_failures = 0
    item_failures = 0
    for index, item in enumerate(items, 1):
        enclosures = item.findall("enclosure")
        if len(enclosures) != 1:
            print(f"FAIL {numbered_label(item, index)}")
            print(f"  {enclosure_count_reason(len(enclosures))}")
            item_failures += 1
            continue
        checked += 1
        if not check_enclosure_with_deadline(enclosures[0]):
            enclosure_failures += 1

    summary = f"{checked} enclosures checked, {enclosure_failures} failed"
    if item_failures:
        noun = "item" if item_failures == 1 else "items"
        summary += f"; {item_failures} episode {noun} failed enclosure count check"
    if shared_urls:
        noun = "URL is" if len(shared_urls) == 1 else "URLs are"
        summary += f"; {len(shared_urls)} audio {noun} shared by more than one episode item"
    print(f"{summary}.")
    return int(enclosure_failures > 0 or item_failures > 0 or bool(shared_urls))


if __name__ == "__main__":
    if len(sys.argv) == 3 and sys.argv[1] == "--download-feed":
        arm_worker_deadline(FEED_TIMEOUT)
        sys.exit(download_feed(sys.argv[2]))
    if len(sys.argv) == 5 and sys.argv[1] == "--probe-enclosure":
        arm_worker_deadline(ENCLOSURE_TIMEOUT)
        url, media_type, length = sys.argv[2:]
        enclosure = {"url": url, "type": media_type, "length": length}
        sys.exit(int(not check_enclosure(enclosure, report_progress=True)))
    sys.exit(main())
