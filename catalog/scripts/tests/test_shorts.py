"""Offline shorts regressions using in-memory word timings and temporary kits."""
import gc
import http.client
import importlib
import io
import json
from pathlib import Path
import re
import sys
import tempfile
from types import ModuleType
import unittest
from unittest.mock import Mock, patch
import warnings

SHORTS = Path(__file__).resolve().parents[2] / "social" / "shorts"
PIL = ModuleType("PIL")
for name in ("Image", "ImageDraw", "ImageFilter", "ImageFont"):
    setattr(PIL, name, object())

with patch.object(sys, "path", [str(SHORTS), *sys.path]), patch.dict(
    sys.modules, {"numpy": ModuleType("numpy"), "PIL": PIL}
):
    render_short = importlib.import_module("render_short")
    week = importlib.import_module("week")
    align_words = importlib.import_module("align_words")
    review_server = importlib.import_module("review_server")


class ShortsTests(unittest.TestCase):
    def test_matches_listed_words_and_variations_as_whole_tokens(self):
        profane = (
            "shit", "shitty", "bullshit", "fuck", "fucking", "fucked",
            "fucker", "motherfucker", "goddamn", "bitch", "asshole",
            "shits", "bullshittin’", "bitches", "bitch’s", "assholes", "“FUCKIN'!”",
            "motherfuckers", "goddamned", "shithead", "cluster-fucks",
        )
        clean = ("assess", "classic", "shiitake", "shitake", "Shittim", "embassy", "scunthorpe")
        for word in profane:
            with self.subTest(word=word):
                self.assertTrue(render_short.is_profane(word))
        for word in clean:
            with self.subTest(word=word):
                self.assertFalse(render_short.is_profane(word))

    def test_caption_masking_uses_same_word_check(self):
        with patch.object(render_short, "BLEEP", True):
            self.assertEqual(render_short.display("Motherfuckers!"), "M************!")
            self.assertEqual(render_short.display("“Fuckin’!”"), "“F*****’!”")
            self.assertEqual(render_short.display("shitake,"), "SHITAKE")
        with patch.object(render_short, "BLEEP", False):
            self.assertEqual(render_short.display("Motherfuckers!"), "MOTHERFUCKERS!")

    def test_week_renders_bleeped_copy_only_for_clip_with_swear(self):
        clips = [
            {"n": 1, "audio": "unused.m4a", "title": "Marked",
             "headline": "First", "recorded": "November 1"},
            {"n": 2, "audio": "unused.m4a", "title": "Clean",
             "headline": "Second", "recorded": "November 1"},
        ]
        word_lists = [
            [(0.0, 0.4, "assholes")],
            [(0.0, 0.4, "classic"), (0.4, 0.8, "shitake")],
        ]
        with patch.object(week, "read_words", side_effect=word_lists), patch.object(
            week.os.path, "exists", return_value=True
        ), patch.object(week.os, "makedirs"), patch.object(week.subprocess, "run") as run:
            week.render(clips)

        outputs = [
            (Path(call.args[0][-1]).name, "--bleep" in call.args[0])
            for call in run.call_args_list
        ]
        self.assertEqual(outputs, [
            ("01 - Marked (X).mp4", False),
            ("01 - Marked (YouTube, bleeped).mp4", True),
            ("02 - Clean.mp4", False),
        ])

    def test_bleep_span_stays_inside_the_samples_and_caps_the_tone(self):
        cases = [
            (0.75, 1.35, 48_000, (36_000, 48_000)),
            (0.25, 1.25, 48_000, (12_000, 40_800)),
            (-0.25, 0.25, 48_000, (0, 12_000)),
            (1.25, 1.75, 48_000, (48_000, 48_000)),
            (0.5, 0.25, 48_000, (24_000, 24_000)),
            (0.0, 0.5, 0, (0, 0)),
        ]
        for start, end, sample_count, expected in cases:
            with self.subTest(start=start, end=end, sample_count=sample_count):
                self.assertEqual(render_short.bleep_span(start, end, sample_count), expected)

    def test_x_len_counts_each_url_as_23_characters(self):
        self.assertEqual(week.x_len("See http://x.test and https://example.test/a/long/path"), 55)


class ClipMomentTests(unittest.TestCase):
    def test_reads_caption_and_hashtags_after_markdown_markers(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        note = root / "catalog/social/clips/example.md"
        note.parent.mkdir(parents=True)
        with patch.object(week, "REPO", str(root)):
            for marker in ("", "- ", "* ", "> ", "1. ", "2) "):
                with self.subTest(marker=marker):
                    note.write_text(
                        "# Example episode: social clips\n\n"
                        "### 1. A moment\n"
                        f"{marker}**Caption:** Example caption.\n"
                        f"{marker}**Hashtags:** #one #two\n",
                        encoding="utf-8",
                    )
                    self.assertEqual(
                        week.moment({"episode": "example", "moment": 1}),
                        ("Example episode", "Example caption.", ["#one", "#two"]),
                    )

    def test_reads_numbered_moments_in_the_four_notes_starting_at_two(self):
        cases = [
            ("2026-10-07-proof-of-work-and-the-simulations-challenge-rating", 2,
             "JT talks about obsessive gamers", "#Gaming"),
            ("2026-10-07-proof-of-work-and-the-simulations-challenge-rating", 3,
             "JT explores a speculative idea", "#SimulationTheory"),
            ("2026-10-21-the-big-51-and-the-naming-taboo", 2,
             "JT describes how people can read opposing political biases", "#MediaLiteracy"),
            ("2026-10-28-head-in-a-jar-and-the-dead-on-the-throne", 2,
             "JT argues that a person's religious and political outlook", "#Paranormal"),
            ("2026-10-28-head-in-a-jar-and-the-dead-on-the-throne", 3,
             "JT recounts an unsettling urban myth", "#BodyHorror"),
            ("2026-11-04-black-october-and-the-age-of-blackouts", 2,
             "JT explains what he hopes", "#Podcast"),
            ("2026-11-04-black-october-and-the-age-of-blackouts", 3,
             "JT adds pets to the blackout conversation", "#Pets"),
        ]
        for episode, number, caption_start, tag in cases:
            with self.subTest(episode=episode, moment=number):
                _, caption, tags = week.moment({"episode": episode, "moment": number})
                self.assertTrue(caption.startswith(caption_start), caption)
                self.assertEqual(tags, [tag, "#PeakMind"])

    def test_missing_moment_or_field_names_the_note_and_requested_number(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        note = root / "catalog/social/clips/example.md"
        note.parent.mkdir(parents=True)
        note.write_text(
            "# Example episode: social clips\n\n"
            "### 1. Missing caption\n- **Caption:**  \n- **Hashtags:** #one\n\n"
            "### 2. Missing hashtags\n- **Caption:** Example caption\n\n"
            "## Outside the moments\n- **Hashtags:** #outside\n",
            encoding="utf-8",
        )
        with patch.object(week, "REPO", str(root)):
            for number, error in ((1, "Caption"), (2, "Hashtags"), (8, "not found")):
                with self.subTest(moment=number):
                    message = rf"{re.escape(str(note))}.*moment {number}.*{error}"
                    with self.assertRaisesRegex(ValueError, message):
                        week.moment({"episode": "example", "moment": number})


class WordTimingTests(unittest.TestCase):
    def test_vtt_rounds_to_milliseconds_before_splitting_time_fields(self):
        cases = [
            (-0.025, "00:00:00.000"),
            (1.2346, "00:00:01.235"),
            (59.9994, "00:00:59.999"),
            (59.9996, "00:01:00.000"),
            (3599.9996, "01:00:00.000"),
        ]
        for seconds, expected in cases:
            with self.subTest(seconds=seconds):
                self.assertEqual(align_words.fmt(seconds), expected)


class ReviewRangeTests(unittest.TestCase):
    def test_serves_byte_ranges_without_a_socket(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        (root / "clip.mp4").write_bytes(b"0123456789")
        cases = [
            (None, 200, None, b"0123456789"),
            ("bytes=2-4", 206, "bytes 2-4/10", b"234"),
            ("bytes=-3", 206, "bytes 7-9/10", b"789"),
            ("bytes=10-20", 416, "bytes */10", b""),
            ("bytes=bad", 416, None, None),
            ("", 416, None, None),
        ]
        for header, status, content_range, body in cases:
            with self.subTest(header=header):
                handler = review_server.ReviewHandler.__new__(review_server.ReviewHandler)
                handler.directory = str(root)
                handler.path = "/clip.mp4"
                handler.command = "GET"
                handler.request_version = "HTTP/1.1"
                handler.headers = http.client.HTTPMessage()
                handler.wfile = io.BytesIO()
                if header is not None:
                    handler.headers["Range"] = header
                with patch.object(handler, "log_request"), patch.object(handler, "log_error"):
                    source = handler.send_head()
                    if source is not None:
                        with source:
                            handler.copyfile(source, handler.wfile)
                handler.wfile.seek(0)
                connection = Mock()
                connection.makefile.return_value = handler.wfile
                with http.client.HTTPResponse(connection) as response:
                    response.begin()
                    self.assertEqual(response.status, status)
                    self.assertEqual(response.getheader("Content-Range"), content_range)
                    if body is not None:
                        self.assertEqual(response.read(), body)
                    if status in (200, 206):
                        self.assertEqual(response.getheader("Accept-Ranges"), "bytes")
                        self.assertEqual(response.getheader("Content-Length"), str(len(body)))


class PostingKitTests(unittest.TestCase):
    def setUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.repo = root / "repo"
        self.out = root / "shorts"
        self.week_path = self.repo / "week.json"
        self.kit_path = self.repo / "week-kit.md"
        self.repo.mkdir()
        self.enterContext(patch.multiple(week, REPO=str(self.repo), OUT=str(self.out)))

    def clip(self, n, **fields):
        return {
            "n": n,
            "title": f"Clip {n}",
            "headline": f"Headline {n}",
            "episode_title": "Example episode",
            "caption": f"Caption {n}.",
            "hashtags": ["#one", "#two"],
            "post_on": "2026-11-16",
            "recorded": "November 1",
            **fields,
        }

    def make_kit(self, clips):
        week.kit(clips, self.week_path)
        return self.kit_path.read_text(encoding="utf-8")

    def x_posts(self, kit_text):
        return re.findall(r"\*\*X post\*\* \((\d+)/280\):\n\n```text\n(.*?)\n```",
                          kit_text, re.S)

    def fake_video(self, n):
        (self.out / f"{n:02d} - Clip {n}.mp4").write_bytes(f"fake video {n}".encode())

    def test_kit_uses_first_x_variant_that_fits(self):
        full_lead = f"\n\nPeak Mind on Spotify: {week.SPOTIFY}"
        short_lead = f"\n\nSpotify: {week.SPOTIFY}"
        cases = [
            (222, "2026-11-16", full_lead + "\n\n#one #two", "280"),
            (227, "2026-11-16", full_lead + "\n\n#one", "280"),
            (228, "2026-11-16", full_lead, "275"),
            (234, "2026-11-16", short_lead + "\n\n#one #two", "279"),
            (247, "2026-11-16", f"\n\n{week.SPOTIFY}\n\n#one", "278"),
            (194, "2026-11-18", "\n\nPeak Mind is live tonight at 7 PM ET." + full_lead, "280"),
            (195, "2026-11-18", "\n\nLive tonight, 7 PM ET." + full_lead + "\n\n#one #two", "277"),
        ]
        clips = [self.clip(n, caption="a" * length, post_on=post_on)
                 for n, (length, post_on, _, _) in enumerate(cases, start=1)]

        kit_text = self.make_kit(clips)

        self.assertEqual(self.x_posts(kit_text), [
            (count, "a" * length + suffix) for length, _, suffix, count in cases
        ])
        self.assertNotIn("\u2014", kit_text)

    def test_kit_adds_tonights_live_line_only_to_promoted_wednesday(self):
        clips = [
            self.clip(1, post_on="2026-11-18", promote_live=True),
            self.clip(2, post_on="2026-11-18", promote_live=False),
            self.clip(3, post_on="2026-11-19", promote_live=True),
            self.clip(4, post_on=None, spare=True, promote_live=True),
        ]

        kit_text = self.make_kit(clips)

        spotify_and_tags = f"\n\nPeak Mind on Spotify: {week.SPOTIFY}\n\n#one #two"
        self.assertEqual([post for _, post in self.x_posts(kit_text)], [
            "Caption 1.\n\nPeak Mind is live tonight at 7 PM ET." + spotify_and_tags,
            "Caption 2." + spotify_and_tags,
            "Caption 3." + spotify_and_tags,
            "Caption 4." + spotify_and_tags,
        ])
        self.assertIn("## SPARE (no posting date): #4 Headline 4", kit_text)

    def test_kit_rejects_em_dashes_before_writing(self):
        with self.assertRaisesRegex(AssertionError, "kit must not contain em dashes"):
            self.make_kit([self.clip(1, caption="A caption\u2014with a dash.")])
        self.assertFalse(self.kit_path.exists())

    def test_kit_marks_an_undated_non_spare_as_undated(self):
        clip = self.clip(53, post_on=None, spare=False)
        kit_text = self.make_kit([clip])

        self.assertIn("## UNDATED (no posting date): #53 Headline 53", kit_text)
        self.assertNotIn("Live tonight", kit_text)
        self.assertEqual((self.out / self.kit_path.name).read_text(encoding="utf-8"), kit_text)

    def test_stage_treats_undated_non_spares_as_unapproved(self):
        clips = [self.clip(1), self.clip(53, post_on=None, spare=False)]
        kit_text = self.make_kit(clips)
        self.assertIn("## UNDATED (no posting date): #53", kit_text)
        self.fake_video(1)

        with self.assertRaisesRegex(ValueError, "pass --dated-only"):
            week.stage(clips, self.week_path)
        staging = self.repo / ".upload-tmp"
        self.assertFalse(staging.exists())

        week.stage(clips, self.week_path, dated_only=True)
        posts = json.loads((staging / "posts.json").read_text(encoding="utf-8"))
        self.assertEqual([post["n"] for post in posts], [1])

    def test_stage_dated_only_preserves_existing_posts_when_every_clip_is_undated(self):
        staging = self.repo / ".upload-tmp"
        staging.mkdir()
        posts_path = staging / "posts.json"
        posts_path.write_text('[{"n": 1}]', encoding="utf-8")

        for spare in (True, False):
            with self.subTest(spare=spare):
                clips = [self.clip(53, post_on=None, spare=spare)]
                self.make_kit(clips)
                with self.assertRaisesRegex(ValueError, "No dated clips to stage"):
                    week.stage(clips, self.week_path, dated_only=True)

        self.assertEqual(posts_path.read_text(encoding="utf-8"), '[{"n": 1}]')

    def test_kit_and_stage_leave_no_files_open(self):
        clips = [self.clip(1)]
        with warnings.catch_warnings(record=True) as caught:
            warnings.simplefilter("always", ResourceWarning)
            self.make_kit(clips)
            self.fake_video(1)
            week.stage(clips, self.week_path)
            gc.collect()

        self.assertEqual(
            [str(warning.message) for warning in caught
             if issubclass(warning.category, ResourceWarning)],
            [],
        )

    def test_stage_refuses_spares_before_writing_anything(self):
        clips = [self.clip(1), self.clip(2, post_on=None, spare=True)]
        self.make_kit(clips)
        self.fake_video(1)

        with self.assertRaisesRegex(ValueError, "pass --dated-only"):
            week.stage(clips, self.week_path)
        self.assertFalse((self.repo / ".upload-tmp").exists())

    def test_stage_dated_only_reads_approved_kit_text_in_section_order(self):
        clips = [
            self.clip(2, post_on="2026-11-17"),
            self.clip(3, post_on=None, spare=True),
            self.clip(1),
        ]
        kit_text = self.make_kit(clips)
        # Make the approved copy differ from the original clip metadata.
        approved_text = (
            kit_text.replace("Caption 2.", "Approved caption.\nSecond line.", 1)
            .replace("\nHeadline 2\n", "\nApproved title\n", 1)
            .replace("Caption 2.", "Approved description.", 1)
        )
        self.kit_path.write_text(
            approved_text + "\n## Review notes\n```text\nThis is a review note.\n```\n",
            encoding="utf-8",
        )
        for n in (1, 2):
            self.fake_video(n)

        week.stage(list(reversed(clips)), self.week_path, dated_only=True)

        staging = self.repo / ".upload-tmp"
        x_suffix = f"\n\nPeak Mind on Spotify: {week.SPOTIFY}\n\n#one #two"
        desc_suffix = (
            f"\n\nListen to Peak Mind on Spotify: {week.SPOTIFY}\n"
            "JT and Matt McCarthy, live on X every Wednesday at 7 PM ET.\n\n#one #two"
        )
        self.assertEqual(json.loads((staging / "posts.json").read_text(encoding="utf-8")), [
            {"n": 2, "post_on": "2026-11-17", "title": "Approved title",
             "x": "Approved caption.\nSecond line." + x_suffix,
             "desc": "Approved description." + desc_suffix},
            {"n": 1, "post_on": "2026-11-16", "title": "Headline 1",
             "x": "Caption 1." + x_suffix, "desc": "Caption 1." + desc_suffix},
        ])
        self.assertEqual(sorted(path.name for path in staging.iterdir()), [
            "posts.json", "x-01.mp4", "x-02.mp4", "yt-01.mp4", "yt-02.mp4",
        ])
