"""Offline coverage for filename ownership in both Space intake commands."""

import contextlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import time
import unittest

SCRIPTS = Path(__file__).resolve().parents[1]
SOURCE = Path(os.environ.get("INTAKE_SCRIPTS_SOURCE", SCRIPTS))
SINGLE = "download-space.sh"
BATCH = "process-spaces.sh"
FIRST = "1ExampleAAAAA"
SECOND = "1ExampleBBBBB"
OTHER = "1ExampleCCCCC"
DATE = "2026-12-08"
KEY = f"{DATE}-roundtable"
LONG_TITLE = "A" * 60

YTDLP = r'''
if [[ "$1" == --print ]]; then
  id="${!#}"; id="${id##*/}"
  printf 'meta %s\n' "$id" >> "$FIXTURE/calls"
  python3 - "$2" "$FIXTURE/$id" <<'PY'
import json, sys
with open(sys.argv[2]) as fixture:
    print(sys.argv[1] % json.load(fixture))
PY
else
  id="${!#}"; id="${id##*/}"
  printf 'download %s\n' "$id" >> "$FIXTURE/calls"
  if [[ "$id" == "${PAUSE_ID:-}" ]]; then
    touch "$FIXTURE/downloading"
    while [[ ! -f "$FIXTURE/release" ]]; do sleep 0.02; done
  fi
  printf 'audio %s\n' "$id" > "$3"
  [[ "$id" != "${FAIL_ID:-}" ]]
fi
'''
FFMPEG = r'''
printf 'ffmpeg\n' >> "$FIXTURE/calls"
while [[ "$1" != -i ]]; do shift; done
cat "$2" > "${!#}"
'''
WHISPER = r'''
printf 'whisper\n' >> "$FIXTURE/calls"
while [[ "$1" != -f ]]; do shift; done
wav="$2"
while [[ "$1" != -of ]]; do shift; done
cat "$wav" > "$2.txt"
{ echo WEBVTT; cat "$wav"; } > "$2.vtt"
'''


class SpaceFilenameGuardTests(unittest.TestCase):
    @contextlib.contextmanager
    def fixture(self):
        with tempfile.TemporaryDirectory() as folder:
            self.root = Path(folder)
            self.scripts = self.root / "catalog/scripts"
            self.audio = self.root / "catalog/spaces/audio"
            self.transcripts = self.root / "catalog/spaces/transcripts"
            self.posts = self.root / "catalog/posts"
            self.episodes = self.root / "site/src/content/episodes"
            fake_bin = self.root / "bin"
            model = self.root / ".whisper-models/ggml-large-v3-turbo.bin"
            for path in (self.scripts, self.audio, self.transcripts, self.posts,
                         self.episodes, fake_bin, model.parent):
                path.mkdir(parents=True, exist_ok=True)
            model.touch()
            for source in SOURCE.iterdir():
                if source.suffix in (".sh", ".py"):
                    shutil.copy(source, self.scripts)
            for name, body in (("yt-dlp", YTDLP), ("ffmpeg", FFMPEG), ("whisper-cli", WHISPER)):
                command = fake_bin / name
                command.write_text("#!/bin/bash\nset -eu\n" + body)
                command.chmod(0o755)
            self.env = dict(os.environ, HOME=str(self.root), FIXTURE=str(self.root),
                            PATH=f"{fake_bin}:{Path(sys.executable).parent}:/usr/bin:/bin",
                            WHISPER_MODEL=str(model), LC_ALL="C")
            self.metadata(FIRST, "Roundtable")
            self.metadata(SECOND, "Roundtable")
            self.metadata(OTHER, "Other show")
            yield

    def metadata(self, space_id, title, date="20261208", started="NA"):
        (self.root / space_id).write_text(json.dumps({
            "id": space_id, "title": title, "upload_date": date, "release_timestamp": started,
        }))

    def args(self, script, ids):
        return ["/bin/bash", str(self.scripts / script),
                *(f"https://example.invalid/i/spaces/{space_id}" for space_id in ids)]

    def run_intake(self, script, *ids, **env):
        return subprocess.run(self.args(script, ids), env=self.env | env,
                              capture_output=True, text=True, timeout=15)

    def assert_ok(self, result):
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    def assert_collision(self, result, key, owner_path, incoming=SECOND, owner=FIRST):
        self.assertNotEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("collision", result.stderr.lower())
        for fragment in (key, owner_path, incoming, owner):
            self.assertIn(fragment, result.stderr)

    def calls(self):
        log = self.root / "calls"
        return log.read_text().splitlines() if log.exists() else []

    def snapshot(self):
        patterns = ((self.posts, "*.md"), (self.audio, "*.m4a"),
                    (self.transcripts, "*.txt"), (self.transcripts, "*.vtt"),
                    (self.episodes, "*.md"))
        return {str(path.relative_to(self.root)): path.read_bytes()
                for folder, pattern in patterns for path in folder.glob(pattern)}

    def test_new_recordings_use_the_eastern_start_day(self):
        for case, created, started, expected in (
            ("afternoon", "20261007", 1791396000, "2026-10-07"),
            ("scheduled four days ahead", "20261003", 1791396000, "2026-10-07"),
            ("8:28 pm EDT", "20261008", 1791419280, "2026-10-07"),
            ("11:28 pm EST", "20260108", 1767846480, "2026-01-07"),
            ("12:28 am EDT", "20261007", 1791347280, "2026-10-07"),
        ):
            with self.subTest(case=case), self.fixture():
                self.metadata(FIRST, "Round | Table", created, started)
                result = self.run_intake(SINGLE, FIRST, TZ="UTC")
                self.assert_ok(result)
                self.assertEqual(result.stderr, "")
                key = f"{expected}-round-table"
                self.assertTrue((self.audio / f"{key}.m4a").is_file(), result.stdout)
                post = (self.posts / f"{key}-space.md").read_text()
                self.assertIn(f"\ndate: {expected}\n", post)
                self.assertIn('space_title: "Round | Table"', post)

    def test_missing_start_warns_and_a_later_start_does_not_rename_saved_audio(self):
        with self.fixture():
            self.metadata(FIRST, "Roundtable", "20261003")
            result = self.run_intake(SINGLE, FIRST)
            self.assert_ok(result)
            self.assertIn(FIRST, result.stderr)
            for fragment in ("warning", "creation date", "2026-10-03", "unverified"):
                self.assertIn(fragment, result.stderr.lower())
            post = self.posts / "2026-10-03-roundtable-space.md"
            self.assertIn("\ndate: 2026-10-03\n", post.read_text())
            before = self.snapshot()
            self.metadata(FIRST, "Roundtable", "20261003", 1791396000)
            self.assert_ok(self.run_intake(SINGLE, FIRST))
            self.assertEqual(self.snapshot(), before)
            self.assertEqual(self.calls(), [f"meta {FIRST}", f"download {FIRST}", f"meta {FIRST}"])

    def test_distinct_ids_cannot_share_a_filename_even_without_local_audio(self):
        for script in (SINGLE, BATCH):
            for variant in ("identical", "truncated", "missing audio"):
                with self.subTest(script=script, variant=variant), self.fixture():
                    key = KEY
                    if variant == "truncated":
                        self.metadata(FIRST, f"{LONG_TITLE} one")
                        self.metadata(SECOND, f"{LONG_TITLE} two")
                        key = f"{DATE}-{LONG_TITLE.lower()}"
                    self.assert_ok(self.run_intake(script, FIRST))
                    if variant == "missing audio":
                        (self.audio / f"{key}.m4a").unlink()
                    before, calls = self.snapshot(), self.calls()
                    result = self.run_intake(script, SECOND)
                    self.assert_collision(result, key, f"{key}-space.md")
                    self.assertEqual(self.snapshot(), before)
                    self.assertEqual(self.calls()[len(calls):], [f"meta {SECOND}"])

    def test_unowned_artifacts_and_untrustworthy_stubs_block_both_commands(self):
        for script in (SINGLE, BATCH):
            for extension in ("m4a", "txt", "vtt", "md"):
                with self.subTest(script=script, artifact=extension), self.fixture():
                    folder = {"m4a": self.audio, "txt": self.transcripts,
                              "vtt": self.transcripts, "md": self.posts}[extension]
                    name = f"{KEY}-space.md" if extension == "md" else f"{KEY}.{extension}"
                    (folder / name).write_bytes(
                        f"---\nerror: missing ID\n---\nspace_id: {SECOND}\n".encode()
                    )
                    before = self.snapshot()
                    result = self.run_intake(script, SECOND)
                    self.assert_collision(result, KEY, name, owner="no trustworthy Space ID")
                    self.assertEqual(self.snapshot(), before)
                    self.assertEqual(self.calls(), [f"meta {SECOND}"])

    def test_published_slug_and_enclosure_are_each_reserved(self):
        for script in (SINGLE, BATCH):
            for reservation in ("slug", "enclosure"):
                with self.subTest(script=script, reservation=reservation), self.fixture():
                    page = KEY if reservation == "slug" else f"{DATE}-published-title"
                    enclosure = KEY if reservation == "enclosure" else f"{DATE}-audio-title"
                    path = self.episodes / f"{page}.md"
                    path.write_text(
                        f'---\nspaceId: "{FIRST}"\n'
                        f'audioUrl: "https://example.invalid/{enclosure}.m4a"\n---\n'
                    )
                    before = self.snapshot()
                    result = self.run_intake(script, SECOND)
                    self.assert_collision(result, KEY, path.name)
                    self.assertEqual(self.snapshot(), before)
                    self.assertEqual(self.calls(), [f"meta {SECOND}"])

    def test_batch_continues_after_collision_and_exits_nonzero(self):
        with self.fixture():
            self.assert_ok(self.run_intake(BATCH, FIRST))
            before, calls = self.snapshot(), self.calls()
            queue = self.root / "urls.txt"
            queue.write_text("".join(f"https://example.invalid/i/spaces/{i}\n"
                                     for i in (SECOND, OTHER)))
            result = subprocess.run(
                ["/bin/bash", str(self.scripts / BATCH), "-f", str(queue)],
                env=self.env, capture_output=True, text=True, timeout=15,
            )
            self.assert_collision(result, KEY, f"{KEY}-space.md")
            self.assertIn("Batch finished with 1 filename collision(s)", result.stderr)
            self.assertEqual(self.calls()[len(calls):], [
                f"meta {SECOND}", f"meta {OTHER}", f"download {OTHER}", "ffmpeg", "whisper",
            ])
            after = self.snapshot()
            self.assertEqual({path: after[path] for path in before}, before)
            self.assertEqual(len(after) - len(before), 4)
            self.assertEqual(
                (self.audio / f"{DATE}-other-show.m4a").read_text(), f"audio {OTHER}\n"
            )

    def test_same_id_rerun_uses_saved_filename_and_preserves_bytes(self):
        for script in (SINGLE, BATCH):
            with self.subTest(script=script), self.fixture():
                self.assert_ok(self.run_intake(BATCH, FIRST))
                self.metadata(FIRST, "Updated title", date="20261209")
                record = self.posts / f"{KEY}-space.md"
                record.write_text(record.read_text().replace(f"space_id: {FIRST}",
                                                             f"space_id: '{FIRST}' # verified")
                                  + "\nReviewed by hand.\n")
                (self.transcripts / f"{KEY}.txt").write_bytes(b"hand-edited\x00\xfe")
                before, calls = self.snapshot(), self.calls()
                self.assert_ok(self.run_intake(script, FIRST))
                self.assertEqual(self.snapshot(), before)
                self.assertEqual(self.calls()[len(calls):], [f"meta {FIRST}"])
                (self.audio / f"{KEY}.m4a").unlink()
                calls = self.calls()
                self.assert_ok(self.run_intake(script, FIRST))
                self.assertEqual(self.snapshot(), before)
                self.assertEqual(self.calls()[len(calls):], [f"meta {FIRST}", f"download {FIRST}"])

    def test_same_id_repairs_each_missing_transcript_without_replacing_its_pair(self):
        for missing, kept in (("txt", "vtt"), ("vtt", "txt")):
            with self.subTest(missing=missing), self.fixture():
                self.assert_ok(self.run_intake(BATCH, FIRST))
                (self.transcripts / f"{KEY}.{missing}").unlink()
                (self.transcripts / f"{KEY}.{kept}").write_bytes(b"hand-edited\x00\xfe")
                before, calls = self.snapshot(), self.calls()
                self.assert_ok(self.run_intake(BATCH, FIRST))
                restored = self.transcripts / f"{KEY}.{missing}"
                prefix = b"WEBVTT\n" if missing == "vtt" else b""
                self.assertTrue(restored.is_file(), restored)
                self.assertEqual(restored.read_bytes(), prefix + f"audio {FIRST}\n".encode())
                after = self.snapshot()
                self.assertEqual({path: after[path] for path in before}, before)
                self.assertEqual(self.calls()[len(calls):], [f"meta {FIRST}", "ffmpeg", "whisper"])

    def test_concurrent_single_and_batch_cannot_share_a_key(self):
        with self.fixture():
            with subprocess.Popen(
                self.args(SINGLE, [FIRST]), env=dict(self.env, PAUSE_ID=FIRST),
                stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
            ) as first:
                try:
                    deadline = time.monotonic() + 5
                    while not (self.root / "downloading").exists() and time.monotonic() < deadline:
                        self.assertIsNone(first.poll())
                        time.sleep(0.02)
                    self.assertTrue((self.root / "downloading").exists())
                    with subprocess.Popen(
                        self.args(BATCH, [SECOND]), env=self.env,
                        stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
                    ) as second:
                        try:
                            deadline = time.monotonic() + 5
                            while f"meta {SECOND}" not in self.calls() and time.monotonic() < deadline:
                                time.sleep(0.02)
                            (self.root / "release").touch()
                            out, err = second.communicate(timeout=10)
                            self.assert_collision(
                                subprocess.CompletedProcess(second.args, second.returncode, out, err),
                                KEY, f"{KEY}-space.md"
                            )
                        finally:
                            if second.poll() is None:
                                second.kill()
                finally:
                    (self.root / "release").touch()
                out, err = first.communicate(timeout=10)
                self.assertEqual(first.returncode, 0, out + err)
            self.assertEqual(self.calls(), [f"meta {FIRST}", f"download {FIRST}", f"meta {SECOND}"])
            self.assertEqual((self.audio / f"{KEY}.m4a").read_text(), f"audio {FIRST}\n")

    def test_failed_download_has_no_final_audio_or_stub_and_retries(self):
        for script in (SINGLE, BATCH):
            with self.subTest(script=script), self.fixture():
                result = self.run_intake(script, FIRST, FAIL_ID=FIRST)
                self.assertNotEqual(result.returncode, 0)
                self.assertEqual(self.snapshot(), {})
                self.assert_ok(self.run_intake(script, FIRST))
                self.assertEqual(self.calls().count(f"download {FIRST}"), 2)

    def test_new_keys_handle_punctuation_only_titles_and_truncation_at_a_dash(self):
        with self.fixture():
            self.metadata(FIRST, "!!!")
            self.metadata(SECOND, "A" * 59 + " B")
            self.assert_ok(self.run_intake(BATCH, FIRST, SECOND))
            self.assertEqual(sorted(path.name for path in self.audio.glob("*.m4a")),
                             sorted([f"{DATE}-{FIRST}.m4a", f"{DATE}-{'a' * 59}.m4a"]))
