#!/usr/bin/env python3
"""Check the spoken words in clip quote cards against the catalog transcripts."""

import json
from collections import Counter
from pathlib import Path
import re
import sys


CATALOG = Path(__file__).resolve().parents[1]
CARD = re.compile(r"^\s*- \*\*Quote card:\*\*\s*(.*?)\s*$")
# Require whitespace after '*' so bold or italic paragraphs like **Quote card:** are not read as list bullets.
# Missing-colon labels only count when followed directly by a quoted line so ordinary prose stays ignored.
MALFORMED_CARD = re.compile(
    r'^\s*(?:[-+]\s*|\*\s+)[*_]*\s*quote\s+card\s*(?::\s*[*_]*|[*_]*\s*:|[*_]*\s*["“])',
    re.IGNORECASE,
)
# A card's text continues on following lines until a blank line or the start of another block,
# so a wrapped card is checked as one quote and the next bullet is never read as part of it.
NEW_BLOCK = re.compile(
    r"\s*(?:$|[-+*](?:\s|$)|\d{1,9}[.)](?:\s|$)|#{1,6}(?:\s|$)|>|\||```|~~~|(?:[-*_=]\s*){3,}$)"
)
QUOTE_PAIRS = {'"': '"', "“": "”"}
TRANSCRIPT = re.compile(
    r"^- \*\*Timestamps:\*\*.*?`catalog/spaces/transcripts/([^/`]+)\.(?:vtt|txt)`",
    re.MULTILINE,
)
LETTER_OR_NUMBER = r"[^\W_]"
WORD = re.compile(rf"{LETTER_OR_NUMBER}+(?:'{LETTER_OR_NUMBER}+)*")
# Match the episode quote check's standalone sounds, including its word boundaries.
JOINER = r"['’\-\u2010\u2011]"
FILLER = re.compile(
    rf"(?<!{LETTER_OR_NUMBER})(?<!{LETTER_OR_NUMBER}{JOINER})"
    rf"(?:uh|um|er|ah|hmm)(?!{JOINER}?{LETTER_OR_NUMBER})",
    re.IGNORECASE,
)
OMISSION = re.compile(r"…|\.{3,}")
MAX_OMITTED_WORDS = 25
DISCOURSE_FILLER = re.compile(
    r"(?:^\s*|[,.;!?]\s+)(?P<filler>you\s+know|i\s+mean|like|right)(?=[,.!?](?:\s|$))"
)
RESTART = re.compile(r"\s*(?:,\s*|\.[ \t]*\n\s*)")
MAX_REPEAT_WORDS = 3

EXACT = "exact"
CLEANED = "exact after clean-ups"
NOT_FOUND = "not found"
MISSING = "no matching transcript"
MALFORMED = "malformed quote card"


def words(text):
    return " ".join(WORD.findall(text.lower().replace("’", "'")))


def cleaned_transcript(text):
    text = FILLER.sub(" ", text).lower().replace("’", "'")
    matches = list(WORD.finditer(text))
    tokens = [match[0] for match in matches]
    positions = {match.start(): index for index, match in enumerate(matches)}
    skips = {}
    for match in DISCOURSE_FILLER.finditer(text):
        start = positions[match.start("filler")]
        skips[start] = start + len(match["filler"].split())

    for start in range(len(tokens)):
        if start in skips:
            continue
        for size in range(MAX_REPEAT_WORDS, 0, -1):
            middle = start + size
            end = middle + size
            if end > len(tokens) or tokens[start:middle] != tokens[middle:end]:
                continue
            separators = [
                text[a.end():b.start()]
                for a, b in zip(matches[start:end - 1], matches[start + 1:end])
            ]
            if RESTART.fullmatch(separators[size - 1]) and all(
                gap.isspace() for index, gap in enumerate(separators) if index != size - 1
            ):
                skips[start] = middle
                break
    return tokens, skips


def possible_starts(positions, skips, max_gap, size):
    # A marked omission can skip spoken words. Fillers and repeats can be skipped as a unit.
    candidates = set()
    for _ in range(max_gap + 1):
        for position in positions:
            while position not in candidates:
                candidates.add(position)
                if position not in skips:
                    break
                position = skips[position]
        positions = {position + 1 for position in candidates if position < size}
    return candidates


def match_quote(quote, transcript_words, tokens, skips):
    if FILLER.search(quote):
        return NOT_FOUND

    verbatim = words(quote)
    if not verbatim:
        return NOT_FOUND

    parts = [part.split() for part in map(words, OMISSION.split(quote)) if part]
    first = parts[0][0]
    positions = {index + 1 for index, word in enumerate(tokens) if word == first}
    for part_number, part in enumerate(parts):
        for word_number, word in enumerate(part):
            if part_number == word_number == 0:
                continue
            gap = MAX_OMITTED_WORDS if word_number == 0 else 0
            candidates = possible_starts(positions, skips, gap, len(tokens))
            positions = {
                position + 1 for position in candidates
                if position < len(tokens) and tokens[position] == word
            }
            if not positions:
                return NOT_FOUND
    if not positions:
        return NOT_FOUND
    if f" {verbatim} " in transcript_words:
        return EXACT
    return CLEANED


def unquote(text):
    """Return the card's words inside one pair of double quotes, or why they are not."""
    close = QUOTE_PAIRS.get(text[:1])
    if close and len(text) > 1 and text.endswith(close):
        return text[1:-1], None
    if close and close in text[1:]:
        return None, f"text after the closing {close}"
    if close:
        return None, f"unclosed {text[0]}"
    if text.startswith(("'", "‘")):
        return None, "single quotes"
    return None, "no opening double quote"


def read_exceptions(path):
    exceptions = {}
    for entry in json.loads(path.read_text(encoding="utf-8")):
        key = (entry["clip"], entry["quote"])
        reason = entry["reason"].strip()
        if key in exceptions or not reason:
            raise ValueError(f"duplicate exception or missing reason for {key[0]}: {key[1]}")
        exceptions[key] = reason
    return exceptions


def check_catalog(catalog, output):
    exceptions = read_exceptions(catalog / "scripts/clip_quote_exceptions.json")
    used_exceptions = set()
    reported = Counter()
    malformed = 0
    failed = False
    allowed = 0

    for clip in sorted((catalog / "social/clips").glob("*.md")):
        note = clip.read_text(encoding="utf-8")
        entries = []
        has_cards = False
        lines = note.splitlines()
        index = 0
        while index < len(lines):
            line = lines[index]
            number = index + 1
            index += 1
            if card := CARD.fullmatch(line):
                parts = [card[1]] if card[1] else []
                while (
                    index < len(lines)
                    and not NEW_BLOCK.match(lines[index])
                    and not MALFORMED_CARD.match(lines[index])
                ):
                    parts.append(lines[index].strip())
                    index += 1
                quote, problem = unquote(" ".join(parts))
                if problem:
                    entries.append((number, False, f"expected one pair of double quotes: {problem}", line.strip()))
                else:
                    entries.append((number, True, None, quote))
                    has_cards = True
            elif MALFORMED_CARD.match(line):
                entries.append((number, False, "expected '- **Quote card:**'", line.strip()))
        if not entries:
            continue

        if has_cards:
            source = TRANSCRIPT.search(note)
            slug = source[1] if source else clip.stem
            transcript = catalog / "spaces/transcripts" / f"{slug}.txt"
            try:
                text = transcript.read_text(encoding="utf-8")
            except FileNotFoundError:
                text = ""
            transcript_words = f" {words(text)} "
            tokens, skips = cleaned_transcript(text)

        location = Path(catalog.name) / clip.relative_to(catalog)
        for number, is_card, expected, value in entries:
            if not is_card:
                malformed += 1
                failed = True
                print(f"{location}:{number}: {MALFORMED} ({expected}) {value}", file=output)
                continue

            quote = value
            key = (clip.name, quote)
            status = (
                match_quote(quote, transcript_words, tokens, skips)
                if transcript_words.strip()
                else MISSING
            )
            detail = f"{transcript.relative_to(catalog)}"
            if status != MISSING and key in exceptions:
                label = "allowed" if status == NOT_FOUND else "listed exception"
                detail += f"; {label}: {exceptions[key]}"
                used_exceptions.add(key)
                allowed += status == NOT_FOUND
            elif status in (NOT_FOUND, MISSING):
                failed = True
            reported[status] += 1
            print(f"{location}:{number}: {status} ({detail}) {quote}", file=output)

    for clip, quote in sorted(exceptions.keys() - used_exceptions):
        print(f"Unused exception in {clip}: {quote}", file=output)
        failed = True

    counts = ", ".join(f"{reported[status]} {status}" for status in (EXACT, CLEANED, NOT_FOUND, MISSING))
    total = reported.total()
    print(
        f"{total} quote cards: {counts}; {allowed} allowed ({len(used_exceptions)} listed); {malformed} malformed",
        file=output,
    )
    return int(failed or not total)


if __name__ == "__main__":
    sys.exit(check_catalog(CATALOG, sys.stdout))
