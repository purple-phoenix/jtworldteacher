#!/usr/bin/env python3
"""Check the spoken words in clip quote cards against the catalog transcripts."""

import json
from collections import Counter
from pathlib import Path
import re
import sys


CATALOG = Path(__file__).resolve().parents[1]
CARD = re.compile(r"^\s*- \*\*Quote card:\*\*\s*(.*?)\s*$")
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

EXACT = "exact"
CLEANED = "exact after clean-ups"
NOT_FOUND = "not found"
MISSING = "no matching transcript"


def words(text):
    return " ".join(WORD.findall(text.lower().replace("’", "'")))


def match_quote(quote, transcript_words, cleaned_words):
    if FILLER.search(quote):
        return NOT_FOUND

    verbatim = words(quote)
    if not verbatim:
        return NOT_FOUND

    parts = [part for part in map(words, OMISSION.split(quote)) if part]
    gap = rf" (?:[^ ]+ ){{0,{MAX_OMITTED_WORDS}}}"
    passage = gap.join(map(re.escape, parts))
    if not re.search(f" {passage} ", cleaned_words):
        return NOT_FOUND
    if f" {verbatim} " in transcript_words:
        return EXACT
    return CLEANED


def unquote(text):
    if text.startswith('"') and text.endswith('"'):
        return text[1:-1]
    if text.startswith("“") and text.endswith("”"):
        return text[1:-1]
    return text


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
    failed = False

    for clip in sorted((catalog / "social/clips").glob("*.md")):
        note = clip.read_text(encoding="utf-8")
        cards = [
            (number, unquote(card[1]))
            for number, line in enumerate(note.splitlines(), 1)
            if (card := CARD.fullmatch(line))
        ]
        if not cards:
            continue

        source = TRANSCRIPT.search(note)
        slug = source[1] if source else clip.stem
        transcript = catalog / "spaces/transcripts" / f"{slug}.txt"
        try:
            text = transcript.read_text(encoding="utf-8")
        except FileNotFoundError:
            text = ""
        transcript_words = f" {words(text)} "
        cleaned_words = f" {words(FILLER.sub(' ', text))} "

        for number, quote in cards:
            key = (clip.name, quote)
            status = (
                match_quote(quote, transcript_words, cleaned_words)
                if transcript_words.strip()
                else MISSING
            )
            detail = f"{transcript.relative_to(catalog)}"
            if status == NOT_FOUND and key in exceptions:
                detail += f"; allowed: {exceptions[key]}"
                used_exceptions.add(key)
            elif status in (NOT_FOUND, MISSING):
                failed = True
            reported[status] += 1
            location = Path(catalog.name) / clip.relative_to(catalog)
            print(f"{location}:{number}: {status} ({detail}) {quote}", file=output)

    for clip, quote in sorted(exceptions.keys() - used_exceptions):
        print(f"Unused exception in {clip}: {quote}", file=output)
        failed = True

    counts = ", ".join(f"{reported[status]} {status}" for status in (EXACT, CLEANED, NOT_FOUND, MISSING))
    total = reported.total()
    print(f"{total} quote cards: {counts}; {len(used_exceptions)} allowed", file=output)
    return int(failed or not total)


if __name__ == "__main__":
    sys.exit(check_catalog(CATALOG, sys.stdout))
