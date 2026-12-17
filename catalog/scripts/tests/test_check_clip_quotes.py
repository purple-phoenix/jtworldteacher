"""Exercise the clip quote checker against a small, isolated catalog."""

import io
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from check_clip_quotes import check_catalog


class ClipQuoteTests(unittest.TestCase):
    def setUp(self):
        scratch = TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        self.catalog = Path(scratch.name) / "catalog"
        for folder in ("scripts", "social/clips", "spaces/transcripts"):
            (self.catalog / folder).mkdir(parents=True)
        self.exceptions()

    def note(self, quote, source=None, name="clip"):
        header = "# Example\n"
        if source:
            header += f"- **Timestamps:** from `catalog/spaces/transcripts/{source}.vtt`\n"
        self.write(f"social/clips/{name}.md", f'{header}- **Quote card:** "{quote}"\n')

    def transcript(self, text, name="clip"):
        self.write(f"spaces/transcripts/{name}.txt", text)

    def write(self, relative, text):
        (self.catalog / relative).write_text(text, encoding="utf-8")

    def exceptions(self, *entries):
        self.write("scripts/clip_quote_exceptions.json", json.dumps(entries))

    def check(self):
        output = io.StringIO()
        return check_catalog(self.catalog, output), output.getvalue()

    def test_exact_matches_across_lines_ignoring_case_and_punctuation(self):
        self.note("CAFÉ’s now open!")
        self.transcript("The café's now\nopen, so let's go.")
        code, report = self.check()
        self.assertEqual(code, 0, report)
        self.assertIn("catalog/social/clips/clip.md:2: exact (", report)

    def test_source_named_in_note_overrides_the_filename(self):
        self.transcript("Welcome to the show.", name="recording")
        self.transcript("A different conversation.")
        for extension in ("vtt", "txt"):
            with self.subTest(extension=extension):
                self.write(
                    "social/clips/clip.md",
                    f"# Example\n- **Timestamps:** from `catalog/spaces/transcripts/recording.{extension}`"
                    '\n- **Quote card:** "Welcome to the show."\n',
                )
                code, report = self.check()
                self.assertEqual(code, 0, report)
                self.assertIn("clip.md:3: exact (spaces/transcripts/recording.txt)", report)

    def test_ignores_index_headings_and_checks_every_card_line(self):
        self.note("First card.")
        with (self.catalog / "social/clips/clip.md").open("a", encoding="utf-8") as note:
            note.write('> Supporting evidence.\n- **Quote card:** "Second card."\n')
        self.transcript("First card. Second card.")
        self.write("social/clips/INDEX.md", "| Episode | Quote card |\n")
        code, report = self.check()
        self.assertEqual(code, 0, report)
        self.assertIn("clip.md:2: exact (", report)
        self.assertIn("clip.md:4: exact (", report)
        self.assertIn("2 quote cards: 2 exact", report)

    def test_standalone_fillers_can_be_dropped_from_the_transcript(self):
        self.note("Today we leave.")
        self.transcript("Um, today, uh, we, er, ah, hmm, leave.")
        code, report = self.check()
        self.assertEqual(code, 0, report)
        self.assertIn("clip.md:2: exact after clean-ups (", report)

    def test_each_filler_and_punctuated_restart_can_be_omitted(self):
        self.note("We can go home now.")
        for text in (
            "We can, um, go home now.",
            "We can, uh, go home now.",
            "We can, you know, go home now.",
            "We can, I mean, go home now.",
            "We can, like, go home now.",
            "We can go. Right. Home now.",
            "We can go, right? Home now.",
            "We can go, go home now.",
            "We can go home, go home now.",
            "We can go home, can go home now.",
            "We can go.\nGo home now.",
        ):
            with self.subTest(text=text):
                self.transcript(text)
                code, report = self.check()
                self.assertEqual(code, 0, report)
                self.assertIn("clip.md:2: exact after clean-ups (", report)

    def test_card_can_keep_one_filler_and_omit_another(self):
        self.note("You know, we can go home now.")
        self.transcript("You know, we can, like, go home now.")
        code, report = self.check()
        self.assertEqual(code, 0, report)
        self.assertIn("clip.md:2: exact after clean-ups (", report)

    def test_cleanups_still_reject_changes_to_spoken_words(self):
        for transcript, quote in (
            ("We, you know, go straight home.", "We go home."),
            ("We, I mean, go straight home.", "We go directly home."),
            ("We, like, go straight home.", "We go home straight."),
            ("We, you know, go home.", "We know go home."),
            ("We go home.", "We go straight home."),
            ("We like walking home.", "We walking home."),
            ("We turn right at the corner.", "We turn at the corner."),
            ("If you know the way, go home.", "If the way, go home."),
            ("You thought I mean every word.", "You thought every word."),
            ("We knew she had had lunch.", "We knew she had lunch."),
        ):
            with self.subTest(transcript=transcript, quote=quote):
                self.transcript(transcript)
                self.note(quote)
                code, report = self.check()
                self.assertEqual(code, 1, report)
                self.assertIn("clip.md:2: not found (", report)

    def test_words_connected_to_fillers_cannot_be_dropped(self):
        self.note("We read the example footnote.")
        for joiner in ("-", "’", "‑"):
            with self.subTest(joiner=joiner):
                self.transcript(f"We read the example{joiner}um footnote.")
                code, report = self.check()
                self.assertEqual(code, 1, report)
                self.assertIn("clip.md:2: not found (", report)

    def test_quote_with_spoken_filler_fails(self):
        self.note("Uh, huh, we leave.")
        self.transcript("Uh-huh, we leave.")
        code, report = self.check()
        self.assertEqual(code, 1, report)
        self.assertIn("clip.md:2: not found (", report)

    def test_quote_punctuation_cannot_restore_removed_transcript_filler(self):
        self.note("Uh-huh, that's right.")
        self.transcript("Uh, huh, that's right.")
        code, report = self.check()
        self.assertEqual(code, 1, report)
        self.assertIn("clip.md:2: not found (", report)

    def test_both_ellipsis_styles_bridge_25_words(self):
        for omission in ("…", "..."):
            with self.subTest(omission=omission):
                self.note(f"Start here{omission}finish there.")
                self.transcript("Start here " + "word " * 25 + "finish there.")
                code, report = self.check()
                self.assertEqual(code, 0, report)
                self.assertIn("clip.md:2: exact after clean-ups (", report)

    def test_omission_cannot_bridge_26_words(self):
        self.note("Start here…finish there.")
        self.transcript("Start here " + "word " * 26 + "finish there.")
        code, report = self.check()
        self.assertEqual(code, 1, report)
        self.assertIn("clip.md:2: not found (", report)

    def test_omission_requires_a_marker(self):
        self.note("We go home.")
        self.transcript("We go directly home.")
        code, report = self.check()
        self.assertEqual(code, 1, report)
        self.assertIn("clip.md:2: not found (", report)

    def test_matching_requires_whole_words(self):
        self.note("We camp.")
        self.transcript("We campaign.")
        code, report = self.check()
        self.assertEqual(code, 1, report)
        self.assertIn("clip.md:2: not found (", report)

    def test_missing_source_fails_even_with_an_exception_and_same_slug_file(self):
        self.note("We go home.", source="missing")
        self.transcript("We go home.")
        self.exceptions({"clip": "clip.md", "quote": "We go home.", "reason": "Review needed."})
        code, report = self.check()
        self.assertEqual(code, 1, report)
        self.assertIn("clip.md:3: no matching transcript (spaces/transcripts/missing.txt)", report)

    def test_empty_transcript_counts_as_missing(self):
        self.note("We go home.")
        self.transcript("")
        code, report = self.check()
        self.assertEqual(code, 1, report)
        self.assertIn("clip.md:2: no matching transcript (spaces/transcripts/clip.txt)", report)

    def test_no_cards_fails_the_check(self):
        code, report = self.check()
        self.assertEqual(code, 1, report)
        self.assertIn("0 quote cards:", report)

    def test_curly_wrappers_are_removed_from_the_report(self):
        self.write("social/clips/clip.md", "# Example\n- **Quote card:** “We go home.”\n")
        self.transcript("We go home.")
        code, report = self.check()
        self.assertEqual(code, 0, report)
        self.assertIn("exact (spaces/transcripts/clip.txt) We go home.\n", report)

    def test_exception_reports_reason_and_applies_to_one_note_and_quote(self):
        self.note("We go home.")
        self.transcript("We go to the park.")
        self.exceptions({"clip": "clip.md", "quote": "We go home.", "reason": "Possible transcription error."})
        code, report = self.check()
        self.assertEqual(code, 0, report)
        self.assertIn("not found (spaces/transcripts/clip.txt; allowed: Possible transcription error.)", report)

        self.note("We go home.", name="other")
        self.transcript("We go to the park.", name="other")
        code, report = self.check()
        self.assertEqual(code, 1, report)
        self.assertIn("other.md:2: not found (spaces/transcripts/other.txt)", report)

        self.note("We go back.")
        code, report = self.check()
        self.assertEqual(code, 1, report)
        self.assertIn("clip.md:2: not found (spaces/transcripts/clip.txt)", report)
        self.assertIn("Unused exception in clip.md: We go home.", report)

    def test_one_exception_covers_every_identical_card_in_its_file(self):
        self.write(
            "social/clips/clip.md",
            "# Example\n\n\n"
            '- **Quote card:** "We go home."\n'
            "\n"
            "- **Quote card:** “We go home.”\n"
            "\n"
            '  - **Quote card:**   "We go home."  \n',
        )
        self.transcript("We go to the park.")
        self.exceptions({"clip": "clip.md", "quote": "We go home.", "reason": "Check the recording."})
        code, report = self.check()
        self.assertEqual(code, 0, report)
        for line_number in (4, 6, 8):
            self.assertIn(
                f"catalog/social/clips/clip.md:{line_number}: not found "
                "(spaces/transcripts/clip.txt; allowed: Check the recording.) We go home.\n",
                report,
            )
        self.assertIn(
            "3 quote cards: 0 exact, 0 exact after clean-ups, 3 not found, 0 no matching transcript; "
            "3 allowed (1 listed); 0 malformed",
            report,
        )
        self.assertNotIn("Unused exception", report)

    def test_listed_count_is_entries_used_even_when_repeated_cards_match(self):
        for transcript, status in (
            ("We go home.", "exact"),
            ("We go, um, home.", "exact after clean-ups"),
        ):
            with self.subTest(status=status):
                self.write(
                    "social/clips/clip.md",
                    '# Example\n- **Quote card:** "We go home."\n- **Quote card:** “We go home.”\n',
                )
                self.transcript(transcript)
                self.exceptions({"clip": "clip.md", "quote": "We go home.", "reason": "Check the recording."})
                code, report = self.check()
                self.assertEqual(code, 0, report)
                for line_number in (2, 3):
                    self.assertIn(
                        f"clip.md:{line_number}: {status} "
                        "(spaces/transcripts/clip.txt; listed exception: Check the recording.) We go home.\n",
                        report,
                    )
                self.assertIn("; 0 allowed (1 listed); 0 malformed", report)
                self.assertIn("2 quote cards: ", report)

    def test_exception_does_not_follow_a_card_to_another_file(self):
        self.note("We go home.", name="renamed")
        self.transcript("We go to the park.", name="renamed")
        self.exceptions({"clip": "clip.md", "quote": "We go home.", "reason": "Check the recording."})
        code, report = self.check()
        self.assertEqual(code, 1, report)
        self.assertIn("renamed.md:2: not found (spaces/transcripts/renamed.txt) We go home.\n", report)
        self.assertIn("Unused exception in clip.md: We go home.", report)
        self.assertIn("1 not found, 0 no matching transcript; 0 allowed (0 listed)", report)

    def test_exception_text_must_match_the_card_punctuation_exactly(self):
        self.transcript("We go to the park.")
        self.exceptions({"clip": "clip.md", "quote": "We go home.", "reason": "Check the recording."})
        for variant in ("We go home!", "We go home", "We go, home.", "We go home.."):
            with self.subTest(variant=variant):
                self.write(
                    "social/clips/clip.md",
                    f'# Example\n- **Quote card:** "We go home."\n- **Quote card:** "{variant}"\n',
                )
                code, report = self.check()
                self.assertEqual(code, 1, report)
                self.assertIn("clip.md:2: not found (spaces/transcripts/clip.txt; allowed: Check the recording.)", report)
                self.assertIn(f"clip.md:3: not found (spaces/transcripts/clip.txt) {variant}\n", report)
                self.assertIn("2 not found, 0 no matching transcript; 1 allowed (1 listed)", report)

    def test_exception_requires_a_nonempty_reason(self):
        self.note("We go home.")
        self.transcript("We go to the park.")
        self.exceptions({"clip": "clip.md", "quote": "We go home.", "reason": "  "})
        with self.assertRaisesRegex(ValueError, "missing reason for clip.md"):
            self.check()

    def test_existing_exception_can_now_match_after_cleanups(self):
        self.note("We go home.")
        self.transcript("We go, go home.")
        self.exceptions({"clip": "clip.md", "quote": "We go home.", "reason": "Drops the repeated verb."})
        code, report = self.check()
        self.assertEqual(code, 0, report)
        self.assertIn("exact after clean-ups (spaces/transcripts/clip.txt; listed exception: Drops the repeated verb.)", report)
        self.assertIn("0 allowed (1 listed)", report)

    def test_duplicate_exception_fails_instead_of_overwriting_its_reason(self):
        self.note("We go home.")
        self.transcript("We go to the park.")
        entry = {"clip": "clip.md", "quote": "We go home.", "reason": "Check the recording."}
        self.exceptions(entry, {**entry, "reason": "Check the speaker."})
        with self.assertRaisesRegex(ValueError, "duplicate exception .* for clip.md"):
            self.check()

    def test_malformed_card_bullets_fail_alongside_valid_card(self):
        self.transcript("Blue sky.", name="demo")
        variants = (
            '-  **Quote card:** "Absent."',
            '-\t**Quote card:** "Absent."',
            '- *Quote card:* "Absent."',
            '- Quote card: "Absent."',
            '* **Quote card:** "Absent."',
            '+ **Quote card:** "Absent."',
            '- **Quote card**: "Absent."',
            '- **quote card:** "Absent."',
            '- __Quote card:__ "Absent."',
            '-**Quote card:** "Absent."',
            '- **Quote card** "Absent."',
            '- **Quote card** “Absent.”',
            '- Quote card "Absent."',
        )
        for marker in variants:
            with self.subTest(marker=marker):
                self.write(
                    "social/clips/demo.md",
                    '## Quote card: "Absent."\n'
                    '- **Quote card:** "Blue sky."\n'
                    f"{marker}\n",
                )
                code, report = self.check()
                self.assertEqual(code, 1, report)
                self.assertNotIn("demo.md:1:", report)
                self.assertIn("catalog/social/clips/demo.md:2: exact (spaces/transcripts/demo.txt) Blue sky.", report)
                self.assertIn("catalog/social/clips/demo.md:3: malformed quote card (expected '- **Quote card:**')", report)
                self.assertIn("1 quote cards: 1 exact", report)
                self.assertIn("1 malformed", report)

        self.write(
            "social/clips/demo.md",
            '## Quote card: "Absent."\n'
            '- **Quote card:** "Blue sky."\n'
            + "\n".join(variants[:6])
            + "\n",
        )
        code, report = self.check()
        self.assertEqual(code, 1, report)
        self.assertNotIn("demo.md:1:", report)
        self.assertIn("demo.md:2: exact (spaces/transcripts/demo.txt) Blue sky.", report)
        for line_number in range(3, 9):
            self.assertIn(f"demo.md:{line_number}: malformed quote card (", report)
        self.assertIn("1 quote cards: 1 exact", report)
        self.assertIn("6 malformed", report)

    def test_malformed_card_bullets_fail_in_separate_file_without_valid_cards(self):
        self.transcript("Blue sky.", name="demo")
        self.write(
            "social/clips/demo.md",
            '## Quote card: "Absent."\n- **Quote card:** "Blue sky."\n',
        )
        self.write(
            "social/clips/other.md",
            '## Quote card: "Absent."\n'
            '-  **Quote card:** "Absent."\n'
            '-\t**Quote card:** "Absent."\n'
            '- *Quote card:* "Absent."\n'
            '- Quote card: "Absent."\n'
            '* **Quote card:** "Absent."\n'
            '+ **Quote card:** "Absent."\n',
        )
        code, report = self.check()
        self.assertEqual(code, 1, report)
        self.assertIn("catalog/social/clips/demo.md:2: exact (spaces/transcripts/demo.txt) Blue sky.", report)
        self.assertNotIn("other.md:1:", report)
        for line_number in range(2, 8):
            self.assertIn(f"catalog/social/clips/other.md:{line_number}: malformed quote card (", report)
        self.assertIn("1 quote cards: 1 exact", report)
        self.assertIn("6 malformed", report)

    def test_malformed_card_bullet_alone_reports_malformed_and_zero_cards(self):
        self.write(
            "social/clips/demo.md",
            '## Quote card: "Absent."\n+ **Quote card:** "Absent."\n',
        )
        code, report = self.check()
        self.assertEqual(code, 1, report)
        self.assertNotIn("demo.md:1:", report)
        self.assertIn("catalog/social/clips/demo.md:2: malformed quote card (", report)
        self.assertIn("0 quote cards:", report)
        self.assertIn("1 malformed", report)

    def test_indented_valid_cards_pass_and_indented_malformed_bullets_fail(self):
        self.transcript("Blue sky.", name="demo")
        self.write(
            "social/clips/demo.md",
            '## Quote card: "Absent."\n'
            '  - **Quote card:** "Blue sky."\n'
            '\t- **Quote card:** "Blue sky."\n',
        )
        code, report = self.check()
        self.assertEqual(code, 0, report)
        self.assertIn("demo.md:2: exact (", report)
        self.assertIn("demo.md:3: exact (", report)
        self.assertIn("2 quote cards: 2 exact", report)
        self.assertIn("0 malformed", report)

        self.write(
            "social/clips/demo.md",
            '  - **Quote card:** "Blue sky."\n'
            '  * **Quote card:** "Absent."\n',
        )
        code, report = self.check()
        self.assertEqual(code, 1, report)
        self.assertIn("demo.md:1: exact (", report)
        self.assertIn("demo.md:2: malformed quote card (", report)
        self.assertIn("1 quote cards: 1 exact", report)
        self.assertIn("1 malformed", report)

    def test_unrelated_mentions_are_ignored_and_exceptions_still_apply(self):
        self.transcript("We go to the park.", name="demo")
        self.exceptions({"clip": "demo.md", "quote": "We go home.", "reason": "Possible transcription error."})
        self.write(
            "social/clips/INDEX.md",
            '| # | Moment | Quote card |\n'
            '10. **"Line"** built for a quote card.\n',
        )
        prose_and_valid = (
            '## Quote card: "Absent."\n'
            '- Excerpts and quote cards preserve the transcript wording.\n'
            '- Check the audio before the quote card goes out.\n'
            '- Quote card wording stays verbatim.\n'
            '- **Quote card** wording stays verbatim.\n'
            '- **Quote cards:** keep them verbatim.\n'
            '**Quote card:** "Absent."\n'
            '- **Quote card:** "We go home."\n'
        )
        self.write("social/clips/demo.md", prose_and_valid)
        code, report = self.check()
        self.assertEqual(code, 0, report)
        self.assertIn("demo.md:8: not found (spaces/transcripts/demo.txt; allowed: Possible transcription error.) We go home.", report)
        self.assertIn("1 quote cards: 0 exact, 0 exact after clean-ups, 1 not found, 0 no matching transcript; 1 allowed (1 listed); 0 malformed", report)
        self.assertNotIn("malformed quote card", report)

        self.write("social/clips/demo.md", prose_and_valid + '- Quote card: "Absent."\n')
        code, report = self.check()
        self.assertEqual(code, 1, report)
        self.assertIn("demo.md:8: not found (spaces/transcripts/demo.txt; allowed: Possible transcription error.) We go home.", report)
        self.assertIn("demo.md:9: malformed quote card (", report)
        self.assertIn("1 allowed (1 listed); 1 malformed", report)

    def card_note(self, *lines):
        self.write("social/clips/demo.md", "# Example\n" + "".join(f"{line}\n" for line in lines))

    def test_wrong_words_on_a_wrapped_line_fail(self):
        self.transcript("Blue sky and red grass.", name="demo")
        for continuation in ("and green grass.\"", "  and green grass.\"", "#green grass.\""):
            with self.subTest(continuation=continuation):
                self.card_note('- **Quote card:** "Blue sky', continuation, "- **Hashtags:** #Sky")
                code, report = self.check()
                self.assertEqual(code, 1, report)
                self.assertIn("demo.md:2: not found (spaces/transcripts/demo.txt) Blue sky ", report)
                self.assertIn("green grass.\n", report)
                self.assertIn("1 quote cards: 0 exact, 0 exact after clean-ups, 1 not found", report)

    def test_correct_wrapped_card_is_checked_as_one_quote(self):
        self.transcript("Blue sky and red grass. Calm water.", name="demo")
        self.card_note(
            '- **Quote card:** "Blue sky',
            "   and red",
            'grass."',
            "- **Hashtags:** #Sky",
            "- **Quote card:**",
            '  "Calm water."',
        )
        code, report = self.check()
        self.assertEqual(code, 0, report)
        self.assertIn("demo.md:2: exact (spaces/transcripts/demo.txt) Blue sky and red grass.\n", report)
        self.assertIn("demo.md:6: exact (spaces/transcripts/demo.txt) Calm water.\n", report)
        self.assertNotIn("Hashtags", report)
        self.assertIn("2 quote cards: 2 exact", report)

    def test_unclosed_single_and_unquoted_cards_are_malformed(self):
        self.transcript("Blue sky. It's blue.", name="demo")
        cases = {
            '"Blue sky.': 'unclosed "',
            "“Blue sky.": "unclosed “",
            '“Blue sky."': "unclosed “",
            '"Blue sky.”': 'unclosed "',
            '"': 'unclosed "',
            "'Blue sky.'": "single quotes",
            "‘Blue sky.’": "single quotes",
            "'It's blue.'": "single quotes",
            "Blue sky.": "no opening double quote",
            "": "no opening double quote",
        }
        for value, problem in cases.items():
            with self.subTest(value=value):
                self.card_note(f"- **Quote card:** {value}".rstrip())
                code, report = self.check()
                self.assertEqual(code, 1, report)
                self.assertIn(
                    f"demo.md:2: malformed quote card (expected one pair of double quotes: {problem})", report
                )
                self.assertNotIn("demo.md:2: exact", report)
                self.assertIn("0 quote cards:", report)
                self.assertIn("1 malformed", report)

    def test_text_after_the_closing_quote_is_malformed(self):
        self.transcript("Blue sky.", name="demo")
        for lines, problem in (
            (('- **Quote card:** "Blue sky." extra',), 'text after the closing "'),
            (('- **Quote card:** “Blue sky.”', "Wrapped note."), "text after the closing ”"),
        ):
            with self.subTest(lines=lines):
                self.card_note(*lines)
                code, report = self.check()
                self.assertEqual(code, 1, report)
                self.assertIn(
                    f"demo.md:2: malformed quote card (expected one pair of double quotes: {problem}) {lines[0]}\n",
                    report,
                )
                self.assertIn("0 quote cards:", report)

    def test_apostrophes_and_inner_single_quotes_are_accepted(self):
        self.transcript("It's a blue sky, isn't it? They said 'go home.'", name="demo")
        self.card_note(
            "- **Quote card:** \"It's a blue sky, isn't it?\"",
            "- **Quote card:** “They said ‘go home.’”",
            "- **Quote card:** \"They said 'go home.'\"",
            "- **Quote card:** \"It's a blue",
            "  sky, isn't it?\"",
        )
        code, report = self.check()
        self.assertEqual(code, 0, report)
        self.assertIn("demo.md:2: exact (spaces/transcripts/demo.txt) It's a blue sky, isn't it?\n", report)
        self.assertIn("demo.md:3: exact (spaces/transcripts/demo.txt) They said ‘go home.’\n", report)
        self.assertIn("demo.md:4: exact (spaces/transcripts/demo.txt) They said 'go home.'\n", report)
        self.assertIn("demo.md:5: exact (spaces/transcripts/demo.txt) It's a blue sky, isn't it?\n", report)
        self.assertIn("4 quote cards: 4 exact", report)

    def test_unclosed_card_does_not_swallow_adjacent_bullets_or_blocks(self):
        self.transcript("Blue sky. Calm water.", name="demo")
        followers = (
            "- **Hashtags:** #Sky",
            "* note",
            "+ note",
            "1. note",
            "2) note",
            "  - nested note",
            "## Next",
            "> Supporting evidence.",
            "| table |",
            "```",
            "---",
            "",
        )
        for follower in followers:
            with self.subTest(follower=follower):
                self.card_note(
                    '- **Quote card:** "Blue sky.',
                    follower,
                    'sky."',
                    '- **Quote card:** "Calm water."',
                )
                code, report = self.check()
                self.assertEqual(code, 1, report)
                self.assertIn(
                    'demo.md:2: malformed quote card (expected one pair of double quotes: unclosed ") '
                    '- **Quote card:** "Blue sky.\n',
                    report,
                )
                self.assertIn("demo.md:5: exact (spaces/transcripts/demo.txt) Calm water.\n", report)
                self.assertIn("1 quote cards: 1 exact", report)
                self.assertIn("1 malformed", report)

    def test_wrapped_card_stops_before_a_malformed_card_bullet(self):
        self.transcript("Blue sky and red grass.", name="demo")
        self.card_note('- **Quote card:** "Blue sky', 'and red grass."', '- Quote card: "Absent."')
        code, report = self.check()
        self.assertEqual(code, 1, report)
        self.assertIn("demo.md:2: exact (spaces/transcripts/demo.txt) Blue sky and red grass.\n", report)
        self.assertIn("demo.md:4: malformed quote card (expected '- **Quote card:**')", report)
        self.assertIn("1 quote cards: 1 exact", report)
        self.assertIn("1 malformed", report)

    def test_mixed_valid_and_bad_cards_report_each_line_and_counts(self):
        self.transcript("Blue sky and red grass. Calm water.", name="demo")
        self.card_note(
            '- **Quote card:** "Calm water."',
            '- **Quote card:** "Blue sky',
            'and green grass."',
            "- **Quote card:** 'Calm water.'",
            '- **Quote card:** "Blue sky',
            "and red grass.\"",
            '- **Quote card:** "Calm',
            "",
            'water."',
        )
        code, report = self.check()
        self.assertEqual(code, 1, report)
        self.assertIn("demo.md:2: exact (spaces/transcripts/demo.txt) Calm water.\n", report)
        self.assertIn("demo.md:3: not found (spaces/transcripts/demo.txt) Blue sky and green grass.\n", report)
        self.assertIn("demo.md:5: malformed quote card (expected one pair of double quotes: single quotes)", report)
        self.assertIn("demo.md:6: exact (spaces/transcripts/demo.txt) Blue sky and red grass.\n", report)
        self.assertIn('demo.md:8: malformed quote card (expected one pair of double quotes: unclosed ")', report)
        self.assertNotIn("demo.md:10:", report)
        self.assertIn(
            "3 quote cards: 2 exact, 0 exact after clean-ups, 1 not found, 0 no matching transcript; "
            "0 allowed (0 listed); 2 malformed",
            report,
        )

    def test_exception_for_a_wrapped_card_uses_the_joined_text(self):
        self.transcript("Blue sky and red grass.", name="demo")
        self.exceptions({"clip": "demo.md", "quote": "Blue sky and green grass.", "reason": "Check the recording."})
        self.card_note('- **Quote card:** "Blue sky', 'and green grass."')
        code, report = self.check()
        self.assertEqual(code, 0, report)
        self.assertIn(
            "demo.md:2: not found (spaces/transcripts/demo.txt; allowed: Check the recording.) "
            "Blue sky and green grass.\n",
            report,
        )
