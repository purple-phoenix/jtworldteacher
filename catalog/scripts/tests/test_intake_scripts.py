"""Hermetic shell regressions. No downloads, models, or media tools are used."""
import os
from pathlib import Path
import subprocess
import tempfile
import time
import unittest

SCRIPTS = Path(__file__).resolve().parents[1]
# Allows the same tests to be run against a pristine base checkout.
SOURCE = Path(os.environ.get('INTAKE_SCRIPTS_SOURCE', SCRIPTS))

# Fake ffmpeg: writes the path of the audio it read into its WAV, so the fake
# whisper (which only sees a work-folder WAV) can tell episodes apart.
FFMPEG = '''echo ffmpeg >> "$FIXTURE_ROOT/attempts"
while (( $# )); do
  if [[ "$1" == -i ]]; then shift; input="$1"; fi
  output="$1"
  shift
done
[[ "$MODE" != ffmpeg-fail ]] || exit 3
[[ "$MODE" != ffmpeg-empty ]] || exit 0
printf '%s' "$input" > "$output"
[[ "${KILL_AT:-}" != ffmpeg ]] || kill -"$SIG" "$PPID"'''

WHISPER_ARGS = '''echo whisper >> "$FIXTURE_ROOT/attempts"
while (( $# )); do
  if [[ "$1" == -of ]]; then shift; output="$1"; fi
  if [[ "$1" == -f ]]; then shift; src="$(cat "$1")"; fi
  shift
done
'''

WHISPER = WHISPER_ARGS + '''if [[ -e "$FIXTURE_ROOT/pause" ]]; then
  rm "$FIXTURE_ROOT/pause"; : > "$FIXTURE_ROOT/paused"
  while [[ ! -e "$FIXTURE_ROOT/go" ]]; do /bin/sleep 0.02; done
fi
# A person editing a saved file while whisper runs.
[[ -z "${EDIT_FILE:-}" ]] || printf '%s' "$EDIT_TEXT" > "$EDIT_FILE"
[[ "$MODE" != whisper-fail ]] || { echo partial > "$output.txt"; exit 4; }
[[ "$MODE" != whisper-empty ]] || exit 0
[[ "$MODE" == whisper-vtt-only ]] || echo "transcript${RUN:+ $RUN}" > "$output.txt"
[[ "${KILL_AT:-}" != whisper ]] || kill -"$SIG" "$PPID"
[[ "$MODE" != whisper-txt-only ]] || exit 0
echo "WEBVTT${RUN:+ $RUN}" > "$output.vtt"
[[ "$MODE" != whisper-empty-vtt ]] || : > "$output.vtt"'''


class IntakeTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.catalog = self.root / 'catalog'
        self.scripts = self.catalog / 'scripts'
        self.audio = self.catalog / 'spaces/audio'
        self.transcripts = self.catalog / 'spaces/transcripts'
        self.posts = self.catalog / 'posts'
        self.episodes = self.root / 'site/src/content/episodes'
        self.bin = self.root / 'bin'
        for folder in (self.scripts, self.audio, self.transcripts, self.posts,
                       self.episodes, self.bin):
            folder.mkdir(parents=True)
        for name in ('transcribe-pending.sh', 'generate-episode-pages.sh', 'parallel-pipeline.sh'):
            text = (SOURCE / name).read_text()
            # Base script has no tool-path hook. Only adapt that hard-coded PATH
            # in scratch copies so base regressions exercise identity, not tools.
            text = text.replace('PATH=/usr/bin:/bin:/usr/local/bin:/opt/homebrew/bin',
                                'PATH="$EPISODE_TOOL_PATH"')
            (self.scripts / name).write_text(text)
        self.env = dict(os.environ, HOME=str(self.root),
                        PATH=f'{self.bin}:' + os.environ['PATH'],
                        EPISODE_TOOL_PATH=f'{self.bin}:' + os.environ['PATH'],
                        FIXTURE_ROOT=str(self.root), MODE='good', SIG='TERM')
        model = self.root / '.whisper-models/ggml-large-v3-turbo.bin'
        model.parent.mkdir()
        model.write_text('fake model')
        self.env['WHISPER_MODEL'] = str(model)
        self.command('ffprobe', 'echo 120.0')
        self.command('ffmpeg', FFMPEG)
        self.command('whisper-cli', WHISPER)
        self.command('sleep', '''count=0
[[ ! -f "$FIXTURE_ROOT/passes" ]] || read -r count < "$FIXTURE_ROOT/passes"
count=$((count+1))
echo "$count" > "$FIXTURE_ROOT/passes"
if (( count >= 3 )); then touch "$FIXTURE_ROOT/catalog/spaces/audio/.stop-transcriber"; fi''')
        self.command('download-space.sh', 'exit 0', directory=self.scripts)

    def command(self, name, body, directory=None):
        target = (directory or self.bin) / name
        target.write_text('#!/usr/bin/env bash\nset -eu\n' + body + '\n')
        target.chmod(0o755)

    def episode(self, slug, identity):
        (self.episodes / f'{slug}.md').write_text(f'---\nspaceId: "{identity}"\n---\nHandwritten\n')

    def input(self, slug='2026-01-01-first', identity='first'):
        audio = self.audio / f'{slug}.m4a'
        audio.write_text('fake audio')
        os.utime(audio, (1000000000, 1000000000))
        (self.posts / f'{slug}-space.md').write_text(
            f'---\nspace_title: "Test"\nspace_id: "{identity}"\nspace_url: "https://x.com/i/spaces/{identity}"\n---\n')
        return slug

    def run_script(self, name, *args):
        return subprocess.run(['bash', str(self.scripts / name), *map(str, args)],
                              env=self.env, capture_output=True, text=True, timeout=10)

    def start_script(self, name, *args):
        proc = subprocess.Popen(['bash', str(self.scripts / name), *map(str, args)],
                                env=dict(self.env), stdout=subprocess.PIPE,
                                stderr=subprocess.PIPE, text=True)
        self.addCleanup(lambda: proc.poll() is None and proc.kill())
        return proc

    def wait_for(self, path, seconds=10):
        deadline = time.monotonic() + seconds
        while not path.exists():
            self.assertLess(time.monotonic(), deadline, f'timed out waiting for {path}')
            time.sleep(0.02)

    def attempts(self, name):
        log = self.root / 'attempts'
        return log.read_text().splitlines().count(name) if log.exists() else 0

    # --- Episode pages ------------------------------------------------------

    def test_two_spaces_same_day(self):
        self.input()
        self.input('2026-01-01-second', 'second')
        result = self.run_script('generate-episode-pages.sh')
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(len(list(self.episodes.glob('*.md'))), 2)

    def test_renamed_page_matched_by_space_id(self):
        self.input()
        self.episode('2025-12-31-cleaner-name', 'first')
        result = self.run_script('generate-episode-pages.sh')
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(len(list(self.episodes.glob('*.md'))), 1)

    def test_exact_filename_preserved(self):
        slug = self.input()
        self.episode(slug, 'legacy')
        before = (self.episodes / f'{slug}.md').read_bytes()
        result = self.run_script('generate-episode-pages.sh')
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual((self.episodes / f'{slug}.md').read_bytes(), before)

    def test_empty_audio_directory(self):
        result = self.run_script('generate-episode-pages.sh')
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn('created: 0', result.stdout)

    # The Space ID is read from the YAML frontmatter at the top of a page or
    # catalog post (bare, 'single' or "double" quoted; the subset listed
    # under Limits in catalog/WORKFLOW.md), not from the body. Each test says
    # what main (which matches by date prefix only) and 0e36835 (which read
    # double-quoted IDs from anywhere in the file) did.

    def fresh(self):
        """Empty every fixture folder, so each subtest starts alone."""
        for folder in (self.audio, self.posts, self.episodes, self.transcripts):
            for path in folder.iterdir():
                if path.is_dir() and not path.is_symlink():
                    subprocess.run(['rm', '-rf', str(path)], check=True)
                else:
                    path.unlink()
        for name in ('moved', 'target'):
            subprocess.run(['rm', '-rf', str(self.root / name)], check=True)

    def page(self, slug, text):
        (self.episodes / f'{slug}.md').write_text(text)

    def pages(self):
        return sorted(p.stem for p in self.episodes.glob('*.md'))

    def generate(self):
        result = self.run_script('generate-episode-pages.sh')
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        return result

    def test_renamed_same_day_page_with_single_quoted_id_is_kept(self):
        # Recheck fixture 1. Main: keeps the one page (same date). 0e36835:
        # read 'first' with its quotes and made a duplicate. Now: one page.
        self.input()
        self.page('2026-01-01-cleaner-name', "---\nspaceId: 'first'\n---\nHandwritten\n")
        self.generate()
        self.assertEqual(self.pages(), ['2026-01-01-cleaner-name'])

    def test_id_in_page_body_is_not_read(self):
        # Recheck fixture 2. Main: creates the page. 0e36835: matched the
        # fenced example in the body and skipped the episode. Now: created.
        slug = self.input()
        self.page('2025-06-01-how-to', '---\ntitle: "How to"\n---\nExample:\n\n'
                  '```yaml\nspaceId: "first"\n```\n\nspaceId: first\n')
        result = self.generate()
        self.assertIn('created: 1', result.stdout)
        self.assertEqual(self.pages(), ['2025-06-01-how-to', slug])

    def test_id_quoting_spaces_and_comment(self):
        # Main: a different-date page is never matched, so it made a
        # duplicate every time. 0e36835: matched only "first" and bare first
        # with nothing after them. Now: each spelling listed is this Space.
        for line in ('spaceId: first', 'spaceId: first   ', 'spaceId:first # note',
                     "spaceId: 'first'", "spaceId:   'first'   # note",
                     'spaceId: "first"', 'spaceId: "first"   ', 'spaceId: "first" # note',
                     'spaceId : "first"'):
            with self.subTest(line=line):
                self.fresh()
                self.input()
                self.page('2025-12-31-renamed', f'---\ntitle: "T"\n{line}\n---\nBody\n')
                self.generate()
                self.assertEqual(self.pages(), ['2025-12-31-renamed'])

    def test_quoted_stub_id_matches_and_is_written_clean(self):
        # The catalog post's space_id is read the same way. Main and
        # 0e36835 kept the quotes ("'first'"), so no page matched and the
        # new page said spaceId: "'first'". Now: matched; a new page gets
        # the bare ID.
        slug = self.input()
        stub = self.posts / f'{slug}-space.md'
        stub.write_text(stub.read_text().replace('space_id: "first"', "space_id: 'first'  # x"))
        self.episode('2025-12-31-renamed', 'first')
        self.generate()
        self.assertEqual(self.pages(), ['2025-12-31-renamed'])
        (self.episodes / '2025-12-31-renamed.md').unlink()
        self.generate()
        self.assertIn('spaceId: "first"\n', (self.episodes / f'{slug}.md').read_text())

    def test_page_without_frontmatter_has_no_id(self):
        # A different-date page with an ID-like first line but no ---
        # block. Main: creates the page. 0e36835: matched it and skipped.
        # Now: created.
        slug = self.input()
        self.page('2025-06-01-notes', 'spaceId: "first"\nNotes\n')
        self.generate()
        self.assertEqual(self.pages(), ['2025-06-01-notes', slug])

    def test_same_day_page_without_readable_id_is_kept(self):
        # A same-date page whose ID cannot be read (no frontmatter, or not
        # at the top, or no ID) might be this Space. Main: keeps it, makes
        # nothing. 0e36835: made a duplicate. Now: as main.
        for text in ('Notes only\n', 'spaceId: "first"\n',
                     '\n---\nspaceId: "first"\n---\n', '---\ntitle: "T"\n---\n',
                     '---\nspaceId: "first"\n'):
            with self.subTest(text=text):
                self.fresh()
                self.input()
                self.page('2026-01-01-handwritten', text)
                self.generate()
                self.assertEqual(self.pages(), ['2026-01-01-handwritten'])

    def test_frontmatter_not_at_top_is_not_read(self):
        # Frontmatter after a blank line or text is not frontmatter, so
        # the page has no ID. Main: creates the page (different date).
        # 0e36835: matched and skipped. Now: created.
        for text in ('\n---\nspaceId: "first"\n---\n',
                     'Intro\n---\nspaceId: "first"\n---\n'):
            with self.subTest(text=text):
                self.fresh()
                slug = self.input()
                self.page('2025-06-01-other', text)
                self.generate()
                self.assertEqual(self.pages(), ['2025-06-01-other', slug])

    def test_same_day_page_for_another_space_gets_a_sibling(self):
        # A same-day page with a different spaceId and no spaceUrl or
        # audioUrl. Main: any same-date page blocks, so the second Space
        # gets no page. Now (as 0e36835 and b47ea70): the readable ID is
        # the only evidence and it names another Space, so a sibling is
        # made. Real pages carry audioUrl (the site schema requires it), so
        # this case does not arise on a page the site can build.
        slug = self.input()
        self.page('2026-01-01-other-space', "---\nspaceId: 'other' # hand\n---\n")
        self.generate()
        self.assertEqual(self.pages(), sorted(['2026-01-01-other-space', slug]))

    def test_mistyped_id_with_this_recordings_url_is_kept(self):
        # Recheck fixture: a renamed same-day page whose spaceId is
        # mistyped (firts) while its spaceUrl, or its audioUrl, still points
        # at this recording. Main: keeps the one page (same date). b47ea70:
        # made a second page for the same recording. Now: kept, with a
        # notice naming the page.
        audio = 'https://media.jtworldteacher.com/episodes/2026-01-01-first.m4a'
        for urls in ('spaceUrl: "https://x.com/i/spaces/first"',
                     "spaceUrl: https://x.com/i/spaces/first/?s=20",
                     f'audioUrl: "{audio}"',
                     f'audioUrl: "{audio}"\nspaceUrl: "https://x.com/i/spaces/other"'):
            with self.subTest(urls=urls):
                self.fresh()
                self.input()
                text = f'---\ntitle: "Mine"\nspaceId: "firts"\n{urls}\n---\nMy notes\n'
                self.page('2026-01-01-cleaner-name', text)
                result = self.generate()
                self.assertEqual(self.pages(), ['2026-01-01-cleaner-name'])
                self.assertEqual((self.episodes / '2026-01-01-cleaner-name.md').read_text(), text)
                self.assertIn('2026-01-01-cleaner-name.md is this recording', result.stderr)
                self.assertIn('"firts"', result.stderr)

    def test_same_day_space_with_other_urls_gets_a_sibling(self):
        # A genuinely different Space on the same day: different spaceId,
        # spaceUrl and audioUrl. Main: no page for the second Space. Now
        # (as b47ea70): two pages, no notice.
        slug = self.input()
        self.page('2026-01-01-other-space',
                  '---\nspaceId: "other"\nspaceUrl: "https://x.com/i/spaces/other"\n'
                  'audioUrl: "https://media.jtworldteacher.com/episodes/2026-01-01-other-space.m4a"\n---\n')
        result = self.generate()
        self.assertEqual(self.pages(), sorted(['2026-01-01-other-space', slug]))
        self.assertNotIn('NOTICE', result.stderr)

    def test_unusable_entry_at_page_name_fails_that_episode_only(self):
        # Something that is not a regular file sits at the exact page name
        # of the first episode; two later episodes must still get pages.
        # Main: treats the name as taken (date glob), skips it, exit 0.
        # b47ea70: a directory stopped the run at "Is a directory" (exit 1,
        # later pages missing); a dangling symlink was written through,
        # creating its target; a FIFO blocked the run. Now: that episode is
        # reported, nothing is written there or through it, later episodes
        # are made, exit 1.
        def directory(path):
            path.mkdir()
            (path / 'inside').write_text('kept')
        def dangling(path):
            path.symlink_to(self.root / 'target')
        def to_file(path):
            (self.root / 'moved').write_text('real page')
            path.symlink_to(self.root / 'moved')
        for name, make in (('directory', directory), ('dangling symlink', dangling),
                           ('symlink to a file', to_file), ('fifo', os.mkfifo)):
            with self.subTest(entry=name):
                self.fresh()
                first = self.input()
                later = [self.input('2026-01-02-second', 'second'),
                         self.input('2026-01-03-third', 'third')]
                make(self.episodes / f'{first}.md')
                result = self.run_script('generate-episode-pages.sh')
                self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
                self.assertIn(f'{first}: {first}.md exists but is not a regular file', result.stderr)
                self.assertIn('created: 2', result.stdout)
                for slug in later:
                    self.assertTrue((self.episodes / f'{slug}.md').is_file())
                self.assertFalse((self.root / 'target').exists())
                if name == 'directory':
                    self.assertEqual(os.listdir(self.episodes / f'{first}.md'), ['inside'])
                if name == 'symlink to a file':
                    self.assertEqual((self.root / 'moved').read_text(), 'real page')

    # --- Failure reporting --------------------------------------------------

    def assert_failure(self, mode, step, watch=False):
        slug = self.input()
        self.env['MODE'] = mode
        result = self.run_script('transcribe-pending.sh', *(['--watch'] if watch else []))
        output = result.stdout + result.stderr
        self.assertNotEqual(result.returncode, 0, output)
        self.assertIn('Transcription failures (1):', output)
        self.assertIn(f'{slug}: {step}', output)
        self.assertNotIn(f'[{slug}] done', output)
        self.assertEqual(self.attempts('ffmpeg'), 1)
        self.assertEqual(self.attempts('whisper'), 0 if mode.startswith('ffmpeg') else 1)
        self.assertFalse(list(self.audio.glob('*.wav')))
        self.assert_saved(slug)
        if watch:
            self.assertEqual((self.root / 'passes').read_text().strip(), '3')
            self.assertFalse((self.audio / '.stop-transcriber').exists())

    def test_conversion_failure(self):
        self.assert_failure('ffmpeg-fail', 'ffmpeg conversion')

    def test_conversion_empty_output(self):
        self.assert_failure('ffmpeg-empty', 'ffmpeg output')

    def test_whisper_failure(self):
        self.assert_failure('whisper-fail', 'whisper-cli transcription')

    def test_whisper_success_without_output(self):
        self.assert_failure('whisper-empty', 'whisper-cli output')

    def test_whisper_txt_only(self):
        self.assert_failure('whisper-txt-only', 'whisper-cli output')

    def test_whisper_vtt_only(self):
        self.assert_failure('whisper-vtt-only', 'whisper-cli output')

    def test_whisper_empty_vtt(self):
        self.assert_failure('whisper-empty-vtt', 'whisper-cli output')

    def test_watch_remembers_failure_including_final_pass(self):
        self.assert_failure('whisper-empty', 'whisper-cli output', watch=True)

    def test_watch_keeps_processing_other_files(self):
        bad = self.input()
        good = self.input('2026-01-01-second', 'second')
        self.command('whisper-cli', WHISPER_ARGS + '''[[ "$src" != *first* ]] || exit 1
echo transcript > "$output.txt"
echo WEBVTT > "$output.vtt"''')
        result = self.run_script('transcribe-pending.sh', '--watch')
        self.assertNotEqual(result.returncode, 0)
        self.assertIn(f'{bad}: whisper-cli transcription', result.stderr)
        self.assertIn(f'[{good}] done', result.stdout)
        self.assertEqual(self.attempts('whisper'), 2)

    def test_final_pass_transcribes_fresh_audio(self):
        slug = self.input()
        os.utime(self.audio / f'{slug}.m4a', None)
        # Deterministic readiness: regular passes always see a recent file.
        self.command('find', 'echo "$1"')
        result = self.run_script('transcribe-pending.sh', '--watch')
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn('still being written', result.stdout)
        self.assertEqual(self.attempts('whisper'), 1)
        self.assertTrue((self.transcripts / f'{slug}.vtt').stat().st_size)

    def test_single_pass_reports_fresh_audio_as_unfinished(self):
        slug = self.input()
        os.utime(self.audio / f'{slug}.m4a', None)
        self.command('find', 'echo "$1"')
        result = self.run_script('transcribe-pending.sh')
        self.assertNotEqual(result.returncode, 0)
        self.assertIn(f'{slug}: file readiness', result.stderr)
        self.assertEqual(self.attempts('ffmpeg'), 0)

    def test_all_good_and_repeat_is_noop(self):
        slug = self.input()
        for _ in range(2):
            result = self.run_script('transcribe-pending.sh')
            self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.attempts('whisper'), 1)
        self.assert_saved(slug, txt=self.TXT, vtt=self.VTT)

    # --- Saved transcripts are left in place --------------------------------
    # The rule under test: a TXT or VTT that is already a regular file under
    # its final name, empty or not, is left in place; these tests check that
    # it is not replaced, truncated, moved or deleted in the cases below. A
    # missing name is created with a plain ln (no -f). An empty one is
    # reported as a notice, which does not fail the run. Each test
    # notes what main does in the same case; run with
    # INTAKE_SCRIPTS_SOURCE=<checkout>/catalog/scripts to see main or e76a495.

    EMPTY_NOTICE = '{}.{} is empty, not replaced: remove it to have it transcribed'

    TXT = 'transcript\n'
    VTT = 'WEBVTT\n'
    HAND = b'HAND txt \xe9\x00 7f3c\n'  # not valid UTF-8 on purpose
    HAND_VTT = b'WEBVTT\n\n00:00.000 --> 00:01.000\nHAND vtt \xff\n'

    def path(self, slug, ext):
        return self.transcripts / f'{slug}.{ext}'

    def saved(self, slug, txt=None, vtt=None):
        for ext, data in (('txt', txt), ('vtt', vtt)):
            if data is not None:
                self.path(slug, ext).write_bytes(data.encode() if isinstance(data, str) else data)

    def work_left(self):
        work = self.transcripts / '.work'
        return sorted(p.name for p in work.iterdir()) if work.exists() else []

    def assert_no_work_left(self):
        self.assertEqual(self.work_left(), [])

    def assert_saved(self, slug, txt=None, vtt=None):
        """Exactly these final files, with these bytes, and no leftovers."""
        for ext, data in (('txt', txt), ('vtt', vtt)):
            path = self.path(slug, ext)
            if data is None:
                self.assertFalse(path.exists(), path)
            else:
                data = data.encode() if isinstance(data, str) else data
                self.assertEqual(path.read_bytes(), data, path)
        expected = [f'{slug}.{e}' for e, d in (('txt', txt), ('vtt', vtt)) if d is not None]
        names = sorted(p.name for p in self.transcripts.iterdir() if p.name != '.work')
        self.assertEqual(names, sorted(expected))
        self.assert_no_work_left()
        self.assertEqual([p.name for p in self.audio.iterdir() if p.name.startswith('.')], [])

    def test_hand_txt_survives_two_passes_and_vtt_is_added(self):
        # Recheck case 1. Main: skips both passes (HAND kept, no VTT made).
        slug = self.input()
        self.saved(slug, txt=self.HAND)
        for _ in range(2):
            result = self.run_script('transcribe-pending.sh')
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            self.assert_saved(slug, txt=self.HAND, vtt=self.VTT)
            self.path(slug, 'vtt').unlink()  # remove only the generated VTT
        self.assertEqual(self.attempts('whisper'), 2)

    def test_lone_hand_vtt_survives_and_txt_is_added(self):
        # Issue #28. Main: transcribes onto both final names; HAND_VTT is lost.
        slug = self.input()
        self.saved(slug, vtt=self.HAND_VTT)
        result = self.run_script('transcribe-pending.sh')
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assert_saved(slug, txt=self.TXT, vtt=self.HAND_VTT)

    def test_both_empty_are_left_and_reported(self):
        # Main: an empty TXT counts as done; nothing is made, nothing said.
        # Now: same files, nothing transcribed, both reported once, exit 0.
        # (e76a495 replaced both empty files.)
        slug = self.input()
        self.saved(slug, txt='', vtt='')
        result = self.run_script('transcribe-pending.sh')
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(self.attempts('ffmpeg'), 0)
        for ext in ('txt', 'vtt'):
            self.assertEqual(result.stderr.count(self.EMPTY_NOTICE.format(slug, ext)), 2)
        self.assert_saved(slug, txt='', vtt='')

    def test_txt_with_empty_vtt_is_left_and_reported(self):
        # Main: skips (TXT exists); the empty VTT stays empty, nothing said.
        # Now: the same, plus a notice. (e76a495 replaced the empty VTT.)
        slug = self.input()
        self.saved(slug, txt='partial', vtt='')
        result = self.run_script('transcribe-pending.sh')
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.attempts('whisper'), 0)
        self.assertIn(self.EMPTY_NOTICE.format(slug, 'vtt'), result.stderr)
        self.assert_saved(slug, txt='partial', vtt='')

    def test_empty_txt_without_vtt_gets_only_vtt(self):
        # Main: skips (TXT exists): the TXT stays empty and no VTT is made.
        # Now: the empty TXT is kept as it is and reported, the missing VTT
        # is created, exit 0. (e76a495 also replaced the empty TXT.)
        slug = self.input()
        self.saved(slug, txt='')
        for _ in range(2):  # the second run has nothing left to do
            result = self.run_script('transcribe-pending.sh')
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            self.assertIn(self.EMPTY_NOTICE.format(slug, 'txt'), result.stderr)
            self.assert_saved(slug, txt='', vtt=self.VTT)
        self.assertEqual(self.attempts('whisper'), 1)

    def pause_at_link(self):
        # The next external ln waits at entry until the file 'lngo' exists.
        self.command('ln', '''echo "$*" >> "$FIXTURE_ROOT/links.log"
if [[ -e "$FIXTURE_ROOT/lnpause" ]]; then
  rm "$FIXTURE_ROOT/lnpause"; : > "$FIXTURE_ROOT/lnpaused"
  while [[ ! -e "$FIXTURE_ROOT/lngo" ]]; do /bin/sleep 0.02; done
fi
exec /bin/ln "$@"''')
        (self.root / 'lnpause').touch()

    def no_forced_links(self):
        log = (self.root / 'links.log').read_text().splitlines()
        self.assertTrue(log)
        self.assertEqual([line for line in log if line.startswith('-')], [])

    def test_hand_save_into_empty_txt_while_paused_at_link_survives(self):
        # Recheck finding 1 exactly. Run A starts with an empty TXT and no
        # VTT, is paused at entry to its first ln, HAND is saved into the TXT,
        # then ln runs. Main: skips the episode, HAND survives. e76a495: its
        # ln -f puts transcript A over HAND. Now: the TXT is not linked
        # (it exists), only the VTT is added, HAND survives.
        slug = self.input()
        self.saved(slug, txt='')
        self.pause_at_link()
        self.env['RUN'] = 'A'
        run_a = self.start_script('transcribe-pending.sh')
        self.wait_for(self.root / 'lnpaused')
        self.path(slug, 'txt').write_bytes(self.HAND)
        (self.root / 'lngo').touch()
        out_a, err_a = run_a.communicate(timeout=10)
        self.assertEqual(run_a.returncode, 0, out_a + err_a)
        self.assert_saved(slug, txt=self.HAND, vtt='WEBVTT A\n')
        self.no_forced_links()

    def test_second_run_finishing_while_first_is_paused_at_link_is_kept(self):
        # Recheck finding 1, second part. Run B starts and finishes while A
        # is paused at its first ln. Main: both skip (TXT exists). e76a495:
        # B fills the empty TXT, then A's ln -f replaces B's TXT. Now: the
        # empty TXT is left by both, B adds the VTT, A's ln finds it and
        # keeps B's.
        slug = self.input()
        self.saved(slug, txt='')
        self.pause_at_link()
        self.env['RUN'] = 'A'
        run_a = self.start_script('transcribe-pending.sh')
        self.wait_for(self.root / 'lnpaused')
        self.env['RUN'] = 'B'
        result_b = self.run_script('transcribe-pending.sh')
        self.assertEqual(result_b.returncode, 0, result_b.stdout + result_b.stderr)
        (self.root / 'lngo').touch()
        out_a, err_a = run_a.communicate(timeout=10)
        self.assertEqual(run_a.returncode, 0, out_a + err_a)
        self.assertIn('kept the file saved meanwhile for vtt', out_a)
        self.assertEqual(self.attempts('whisper'), 2)
        self.assert_saved(slug, txt='', vtt='WEBVTT B\n')
        self.no_forced_links()

    def kill_after_link(self, n, sig):
        """Stop the script with signal sig right after its n-th ln."""
        self.command('ln', f'''/bin/ln "$@" && status=0 || status=$?
count=0
[[ ! -f "$FIXTURE_ROOT/links" ]] || read -r count < "$FIXTURE_ROOT/links"
echo $((count+1)) > "$FIXTURE_ROOT/links"
(( count+1 != {n} )) || kill -{sig} "$PPID"
exit $status''')
        (self.root / 'links').unlink(missing_ok=True)

    def test_hand_edit_between_interrupted_run_and_rerun_survives(self):
        # Recheck case 2, adapted: the run is stopped right after it added
        # the TXT, the TXT is then edited by hand, the next run is normal.
        # Main has no such step; its TXT survives a rerun, but no VTT is made.
        for sig in ('TERM', 'KILL'):
            with self.subTest(sig=sig):
                slug = self.input(f'2026-01-01-{sig.lower()}', sig)
                self.kill_after_link(1, sig)
                result = self.run_script('transcribe-pending.sh')
                self.assertNotEqual(result.returncode, 0)
                self.assertEqual(self.path(slug, 'txt').read_text(), self.TXT)
                self.assertFalse(self.path(slug, 'vtt').exists())
                self.path(slug, 'txt').write_bytes(self.HAND)
                (self.bin / 'ln').unlink()
                result = self.run_script('transcribe-pending.sh')
                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                self.assertEqual(self.path(slug, 'txt').read_bytes(), self.HAND)
                self.assertEqual(self.path(slug, 'vtt').read_text(), self.VTT)
                # TERM runs the exit trap; KILL leaves its folder, which the
                # rerun does not remove.
                self.assertEqual(len(self.work_left()), 0 if sig == 'TERM' else 1)

    def test_hand_edit_while_whisper_runs_survives(self):
        # A file a person creates after the run found it missing.
        # Main: whisper writes onto the final names and replaces the edit.
        for ext in ('txt', 'vtt'):
            with self.subTest(ext=ext):
                slug = self.input(f'2026-01-01-{ext}', ext)
                self.env.update(EDIT_FILE=str(self.path(slug, ext)), EDIT_TEXT='HAND2\n')
                result = self.run_script('transcribe-pending.sh')
                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                self.assertEqual(self.path(slug, ext).read_text(), 'HAND2\n')
                other = 'vtt' if ext == 'txt' else 'txt'
                self.assertEqual(self.path(slug, other).read_text(), getattr(self, other.upper()))
        self.assert_no_work_left()

    def test_failed_retry_keeps_saved_txt_without_vtt(self):
        # Main: skips the episode (TXT exists) and reports nothing.
        slug = self.input()
        self.saved(slug, txt='saved transcript\n')
        for mode, step in (('whisper-fail', 'whisper-cli transcription'),
                           ('whisper-empty', 'whisper-cli output'),
                           ('whisper-txt-only', 'whisper-cli output'),
                           ('whisper-vtt-only', 'whisper-cli output'),
                           ('whisper-empty-vtt', 'whisper-cli output')):
            with self.subTest(mode=mode):
                self.env['MODE'] = mode
                result = self.run_script('transcribe-pending.sh')
                self.assertNotEqual(result.returncode, 0)
                self.assertIn(f'{slug}: {step}', result.stderr)
                self.assert_saved(slug, txt='saved transcript\n')

    STARTS = ('missing', 'empty', 'marker')
    OUTCOMES = ('good', 'ffmpeg-fail', 'ffmpeg-empty', 'whisper-fail', 'whisper-empty',
                'whisper-txt-only', 'whisper-vtt-only', 'whisper-empty-vtt')
    KILLS = tuple((sig, at) for sig in ('TERM', 'KILL')
                  for at in ('ffmpeg', 'whisper', 'ln1', 'ln2'))

    def reset_transcripts(self):
        for path in self.transcripts.iterdir():
            subprocess.run(['rm', '-rf', str(path)], check=True)

    def test_every_saved_file_survives_every_outcome(self):
        """For each start in STARTS (TXT and VTT each missing, empty or
        holding marker bytes) and each case in OUTCOMES and KILLS (success,
        each ffmpeg or whisper failure, TERM or KILL at each step), checks:
        a file present at the start is byte-identical afterwards, and an
        empty one is reported; after an ffmpeg or whisper failure no missing
        name has been created; any final name created holds whole output
        (a kill between the two links can leave just one of the pair); the
        work folder is gone unless KILL stopped the run; and a clean rerun
        adds what is missing. Main fails this for a lone hand-made VTT
        (issue #28); e76a495 fails it for any empty start."""
        marks = {'txt': self.HAND, 'vtt': self.HAND_VTT}
        whole = {'txt': self.TXT.encode(), 'vtt': self.VTT.encode()}
        slug = self.input("Sam's \"odd\"  ep")
        cases = [(mode, None) for mode in self.OUTCOMES] + [('good', k) for k in self.KILLS]
        checked = 0
        for txt_start in self.STARTS:
            for vtt_start in self.STARTS:
                start = {}
                for ext, state in (('txt', txt_start), ('vtt', vtt_start)):
                    start[ext] = {'missing': None, 'empty': b'', 'marker': marks[ext]}[state]
                for mode, kill in cases:
                    with self.subTest(txt=txt_start, vtt=vtt_start, mode=mode, kill=kill):
                        self.reset_transcripts()
                        self.saved(slug, txt=start['txt'], vtt=start['vtt'])
                        self.env.update(MODE=mode, SIG='TERM')
                        self.env.pop('KILL_AT', None)
                        if kill:
                            sig, at = kill
                            self.env.update(SIG=sig, KILL_AT=at)
                            if at.startswith('ln'):
                                self.kill_after_link(int(at[2:]), sig)
                        result = self.run_script('transcribe-pending.sh')
                        self.env.pop('KILL_AT', None)
                        (self.bin / 'ln').unlink(missing_ok=True)
                        output = result.stdout + result.stderr
                        to_add = [e for e in ('txt', 'vtt') if start[e] is None]
                        # A kill at ln2 needs two files to add; otherwise the
                        # run never gets there and simply finishes.
                        killed = bool(kill and to_add and (kill[1] != 'ln2' or len(to_add) == 2))
                        for ext in ('txt', 'vtt'):
                            path = self.path(slug, ext)
                            now = path.read_bytes() if path.exists() else None
                            if start[ext] is not None:
                                self.assertEqual(now, start[ext], f'{ext} changed. {output}')
                                if not start[ext]:
                                    self.assertIn(self.EMPTY_NOTICE.format(slug, ext), output)
                            elif mode != 'good':
                                self.assertEqual(now, None, f'failed run changed {ext}')
                            else:
                                self.assertIn(now, (None, whole[ext]), f'partial {ext}')
                        if not to_add or (mode == 'good' and not killed):
                            self.assertEqual(result.returncode, 0, output)
                        else:
                            self.assertNotEqual(result.returncode, 0, output)
                        left = self.work_left()
                        self.assertEqual(len(left), 1 if killed and kill[0] == 'KILL' else 0)
                        # A clean rerun adds what is missing, keeps the files
                        # that existed, and leaves the killed run's folder.
                        self.env.update(MODE='good', SIG='TERM')
                        result = self.run_script('transcribe-pending.sh')
                        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                        for ext in ('txt', 'vtt'):
                            self.assertEqual(self.path(slug, ext).read_bytes(),
                                             whole[ext] if start[ext] is None else start[ext], ext)
                        self.assertEqual(self.work_left(), left)
                        checked += 1
        self.assertEqual(checked, 9 * len(cases))

    # --- Clean-up removes this attempt's folder and leaves the rest ---------
    # Main has no .work folder at all, so it never removes anything there.

    def test_attempt_folder_removed_after_success_failure_and_term(self):
        # The attempt's own folder goes on success, on failure and on TERM
        # (the exit trap). KILL skips the trap and leaves it; the next run
        # leaves it too. e76a495: the next run deleted the killed folder.
        slug = self.input()
        (self.transcripts / '.work').mkdir()
        (self.transcripts / '.work' / 'keep').write_text('hand-made\n')
        for mode, kill in (('good', None), ('whisper-fail', None),
                           ('good', ('TERM', 'whisper')), ('good', ('KILL', 'whisper'))):
            with self.subTest(mode=mode, kill=kill):
                for ext in ('txt', 'vtt'):
                    self.path(slug, ext).unlink(missing_ok=True)
                self.env['MODE'] = mode
                self.env.pop('KILL_AT', None)
                if kill:
                    self.env.update(SIG=kill[0], KILL_AT=kill[1])
                result = self.run_script('transcribe-pending.sh')
                self.assertEqual(result.returncode != 0, mode != 'good' or bool(kill))
                left = self.work_left()
                if kill and kill[0] == 'KILL':
                    self.assertEqual(len(left), 2)
                    self.assertIn('keep', left)
                    self.env.pop('KILL_AT')
                    self.env['MODE'] = 'good'
                    for ext in ('txt', 'vtt'):
                        self.path(slug, ext).unlink(missing_ok=True)
                    result = self.run_script('transcribe-pending.sh')
                    self.assertEqual(result.returncode, 0, result.stderr)
                    self.assertEqual(self.work_left(), left)
                else:
                    self.assertEqual(left, ['keep'])
        self.assertEqual((self.transcripts / '.work' / 'keep').read_text(), 'hand-made\n')

    def test_hand_made_entries_in_work_folder_survive(self):
        # Recheck finding 2. e76a495 deleted 999999.notes (no such process)
        # before any audio was processed. Now both entries are left.
        work = self.transcripts / '.work'
        (work / '999999.notes').mkdir(parents=True)
        (work / '999999.notes' / 'draft.txt').write_bytes(self.HAND)
        (work / '424242.ABCDEF').write_bytes(self.HAND_VTT)
        slug = self.input()
        result = self.run_script('transcribe-pending.sh')
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual((work / '999999.notes' / 'draft.txt').read_bytes(), self.HAND)
        self.assertEqual((work / '424242.ABCDEF').read_bytes(), self.HAND_VTT)
        self.assertEqual(self.work_left(), ['424242.ABCDEF', '999999.notes'])
        self.assertEqual(self.path(slug, 'vtt').read_text(), self.VTT)

    def test_work_folder_named_for_another_users_process_survives(self):
        # Recheck finding 2. Process 1 is alive but owned by root, so a
        # signal probe answers "Operation not permitted"; e76a495 took that
        # as stopped and deleted 1.ABCDEF. Now other folders' names are not
        # looked at, and it is left.
        probe = subprocess.run(['bash', '-c', 'kill -0 1'], capture_output=True, text=True)
        self.assertNotEqual(probe.returncode, 0)
        folder = self.transcripts / '.work' / '1.ABCDEF'
        folder.mkdir(parents=True)
        (folder / 'out.txt').write_bytes(self.HAND)
        self.input()
        result = self.run_script('transcribe-pending.sh')
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual((folder / 'out.txt').read_bytes(), self.HAND)
        self.assertEqual(self.work_left(), ['1.ABCDEF'])

    def test_sigkill_leaves_work_folder_that_next_run_keeps(self):
        # e76a495: the next run removed it. Now it stays until a person
        # empties .work (catalog/WORKFLOW.md).
        slug = self.input()
        self.saved(slug, txt=self.HAND)
        self.env.update(KILL_AT='whisper', SIG='KILL')
        result = self.run_script('transcribe-pending.sh')
        self.assertNotEqual(result.returncode, 0)
        left = self.work_left()
        self.assertEqual(len(left), 1)  # SIGKILL skips the EXIT trap
        self.assertEqual(self.path(slug, 'txt').read_bytes(), self.HAND)
        self.env.pop('KILL_AT')
        result = self.run_script('transcribe-pending.sh')
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.work_left(), left)
        self.assertEqual(self.path(slug, 'txt').read_bytes(), self.HAND)
        self.assertEqual(self.path(slug, 'vtt').read_text(), self.VTT)

    def test_symlinked_work_folder_is_not_used(self):
        # A .work that is a symlink is refused: nothing is written or removed
        # through it, the failure is reported and saved files are unchanged.
        # e76a495 worked through it.
        elsewhere = self.root / 'elsewhere'
        (elsewhere / '1.keepme').mkdir(parents=True)
        (self.transcripts / '.work').symlink_to(elsewhere)
        slug = self.input()
        self.saved(slug, txt=self.HAND)
        result = self.run_script('transcribe-pending.sh')
        self.assertNotEqual(result.returncode, 0)
        self.assertIn(f'{slug}: transcripts/.work is a symlink', result.stderr)
        self.assertEqual(self.attempts('ffmpeg'), 0)
        self.assertEqual(sorted(p.name for p in elsewhere.iterdir()), ['1.keepme'])
        self.assertEqual(self.path(slug, 'txt').read_bytes(), self.HAND)
        self.assertFalse(self.path(slug, 'vtt').exists())

    # --- Final names that are not regular files -----------------------------
    # Main skipped any episode whose TXT existed (-f follows symlinks), so a
    # directory or symlink VTT beside a saved TXT went unnoticed, exit 0.
    # 0e36835 accepted anything with a size before checking its type.

    def test_final_name_that_is_not_a_regular_file_fails(self):
        cases = ('vtt-dir', 'vtt-symlink-to-txt', 'vtt-fifo', 'txt-symlink', 'vtt-dangling')
        for case in cases:
            with self.subTest(case=case):
                self.fresh()
                slug = self.input(f'2026-01-01-{case}', case)
                txt, vtt = self.path(slug, 'txt'), self.path(slug, 'vtt')
                other = self.root / f'{case}.real'
                other.write_bytes(self.HAND)
                if case == 'txt-symlink':
                    txt.symlink_to(other)
                else:
                    txt.write_bytes(self.HAND)
                if case == 'vtt-dir':
                    vtt.mkdir()
                elif case == 'vtt-symlink-to-txt':
                    vtt.symlink_to(txt)
                elif case == 'vtt-fifo':
                    os.mkfifo(vtt)
                elif case == 'vtt-dangling':
                    vtt.symlink_to(self.root / 'nowhere')
                before = self.attempts('ffmpeg')
                result = self.run_script('transcribe-pending.sh')
                self.assertNotEqual(result.returncode, 0, result.stdout + result.stderr)
                bad = 'txt' if case == 'txt-symlink' else 'vtt'
                self.assertIn(f'{slug}: {slug}.{bad} is not a regular file', result.stderr)
                self.assertEqual(self.attempts('ffmpeg'), before)  # nothing made or linked
                self.assertEqual(other.read_bytes(), self.HAND)
                if case == 'txt-symlink':
                    self.assertTrue(txt.is_symlink())
                    self.assertFalse(vtt.exists() or vtt.is_symlink())
                else:
                    self.assertEqual(txt.read_bytes(), self.HAND)
                self.assertEqual(vtt.is_dir(), case == 'vtt-dir')
                self.assertEqual(vtt.is_symlink(), case in ('vtt-symlink-to-txt', 'vtt-dangling'))
                if case == 'vtt-dir':
                    self.assertEqual(list(vtt.iterdir()), [])

    def test_link_step_rechecks_what_appeared(self):
        # Finding 4. The VTT's ln makes something at the final name, then
        # either fails with an unrelated error or links. Main has no link
        # step (whisper wrote the final names). 0e36835: called all of these
        # "kept", exit 0, and gave no empty-file notice. Now: an empty
        # regular file is kept with the notice; anything else is a failure.
        for make, linked in (('empty', False), ('full', False), ('dir', False),
                             ('dangling', False), ('dir', True)):
            with self.subTest(make=make, linked=linked):
                self.fresh()
                slug = self.input(f'2026-01-01-{make}-{linked}', f'{make}{linked}')
                vtt = self.path(slug, 'vtt')
                last = ('exec /bin/ln "$@"' if linked
                        else "echo 'ln: unrelated error' >&2; exit 1")
                self.command('ln', f'''dest="${{@: -1}}"
if [[ "$dest" == *.vtt ]]; then
  case {make} in
    empty) : > "$dest" ;;
    full) printf hand > "$dest" ;;
    dir) mkdir "$dest" ;;
    dangling) /bin/ln -s "$FIXTURE_ROOT/nowhere" "$dest" ;;
  esac
  {last}
fi
exec /bin/ln "$@"''')
                result = self.run_script('transcribe-pending.sh')
                output = result.stdout + result.stderr
                self.assertEqual(self.path(slug, 'txt').read_text(), self.TXT)
                if make in ('empty', 'full'):
                    self.assertEqual(result.returncode, 0, output)
                    self.assertIn('kept the file saved meanwhile for vtt', output)
                    self.assertEqual(self.EMPTY_NOTICE.format(slug, 'vtt') in output,
                                     make == 'empty')
                    self.assertEqual(vtt.read_bytes(), b'' if make == 'empty' else b'hand')
                else:
                    self.assertNotEqual(result.returncode, 0, output)
                    self.assertIn(f'{slug}: saving TXT/VTT (could not add: vtt', output)
                    self.assertNotIn('kept the file', output)
                    if make == 'dir':
                        self.assertTrue(vtt.is_dir())
                        # A plain ln into a directory puts the link inside it.
                        self.assertEqual([p.name for p in vtt.iterdir()],
                                         ['out.vtt'] if linked else [])
                    else:
                        self.assertTrue(vtt.is_symlink())
                self.assert_no_work_left()

    def test_work_folder_swapped_mid_run_is_left_alone(self):
        # Finding 5. While whisper runs, .work is moved aside and replaced
        # by a symlink (to a folder holding a same-named folder, or not), or
        # the attempt's folder itself is replaced. Main never removes
        # anything under .work. 0e36835: rm -rf followed the new path, so
        # the same-named folder behind the symlink was deleted, and nothing
        # was reported. Now: nothing is removed, the run says so and fails.
        for how in ('symlink', 'symlink-same-name', 'folder-replaced'):
            with self.subTest(how=how):
                self.fresh()
                (self.root / 'target').mkdir()
                (self.root / 'target' / 'hand.txt').write_bytes(self.HAND)
                slug = self.input(f'2026-01-01-{how}', how)
                self.saved(slug, txt=self.HAND)
                self.command('whisper-cli', WHISPER_ARGS + f'''echo "WEBVTT" > "$output.vtt"
echo "transcript" > "$output.txt"
folder="$(dirname "$output")"; name="$(basename "$folder")"
work="$(dirname "$folder")"
case {how} in
  symlink) /bin/mv "$work" "$FIXTURE_ROOT/moved"; /bin/ln -s "$FIXTURE_ROOT/target" "$work" ;;
  symlink-same-name)
    mkdir "$FIXTURE_ROOT/target/$name"; echo keep > "$FIXTURE_ROOT/target/$name/keep"
    /bin/mv "$work" "$FIXTURE_ROOT/moved"; /bin/ln -s "$FIXTURE_ROOT/target" "$work" ;;
  folder-replaced)
    /bin/mv "$folder" "$work/moved.$name"; mkdir "$folder"; echo keep > "$folder/keep" ;;
esac''')
                result = self.run_script('transcribe-pending.sh')
                output = result.stdout + result.stderr
                self.assertNotEqual(result.returncode, 0, output)
                self.assertIn('is no longer the work folder this run made', output)
                self.assertIn(f'{slug}: work folder clean-up', output)
                self.assertEqual(self.path(slug, 'txt').read_bytes(), self.HAND)
                self.assertEqual((self.root / 'target' / 'hand.txt').read_bytes(), self.HAND)
                if how == 'folder-replaced':
                    work = self.transcripts / '.work'
                    names = sorted(p.name for p in work.iterdir())
                    self.assertEqual(len(names), 2)
                    real = work / names[1]  # moved.<name>
                    self.assertTrue(names[1].startswith('moved.'))
                    self.assertEqual((work / names[0] / 'keep').read_text(), 'keep\n')
                else:
                    self.assertTrue((self.transcripts / '.work').is_symlink())
                    [real] = list((self.root / 'moved').iterdir())
                    if how == 'symlink-same-name':
                        self.assertEqual((self.root / 'target' / real.name / 'keep').read_text(),
                                         'keep\n')
                # The attempt's real folder is intact, with what it wrote.
                self.assertEqual(sorted(p.name for p in real.iterdir()),
                                 ['audio.wav', 'out.txt', 'out.vtt'])

    def test_move_tool_is_never_used(self):
        # An earlier recheck's case: a copy-style mv that leaves a partial
        # file and fails. The script does not call mv, so this broken mv
        # changes nothing.
        slug = self.input()
        self.saved(slug, txt=self.HAND)
        self.command('mv', 'for target; do :; done\nprintf partial > "$target"\nexit 1')
        result = self.run_script('transcribe-pending.sh')
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assert_saved(slug, txt=self.HAND, vtt=self.VTT)

    def test_two_runs_on_one_episode(self):
        # Run A is paused inside whisper while run B transcribes and saves.
        # A then finds both files present and keeps B's.
        # Main: A writes its output onto the final names, replacing B's.
        slug = self.input()
        (self.root / 'pause').touch()
        self.env['RUN'] = 'A'
        run_a = self.start_script('transcribe-pending.sh')
        self.wait_for(self.root / 'paused')
        self.env['RUN'] = 'B'
        result_b = self.run_script('transcribe-pending.sh')
        self.assertEqual(result_b.returncode, 0, result_b.stderr)
        self.assertEqual(self.path(slug, 'txt').read_text(), 'transcript B\n')
        (self.root / 'go').touch()
        out_a, err_a = run_a.communicate(timeout=10)
        self.assertEqual(run_a.returncode, 0, out_a + err_a)
        self.assertEqual(self.attempts('whisper'), 2)
        self.assert_saved(slug, txt='transcript B\n', vtt='WEBVTT B\n')

    def test_names_with_spaces_and_quotes(self):
        good, bad = 'Ep "one" it\'s here', "Sam's  two"
        self.input(good, 'one')
        self.input(bad, 'two')
        self.saved(bad, txt=self.HAND)
        self.command('whisper-cli', WHISPER_ARGS + '''[[ "$src" != *two* ]] || { echo partial > "$output.txt"; exit 4; }
echo transcript > "$output.txt"
echo WEBVTT > "$output.vtt"''')
        result = self.run_script('transcribe-pending.sh')
        self.assertNotEqual(result.returncode, 0)
        self.assertIn(f'{bad}: whisper-cli transcription', result.stderr)
        self.assertEqual(self.path(good, 'vtt').read_text(), self.VTT)
        self.assertEqual(self.path(bad, 'txt').read_bytes(), self.HAND)
        self.assertEqual(sorted(p.name for p in self.transcripts.iterdir() if p.name != '.work'),
                         sorted([f'{good}.txt', f'{good}.vtt', f'{bad}.txt']))
        self.assert_no_work_left()

    def test_read_only_transcripts_folder_changes_nothing(self):
        # Main: skips the episode because its TXT exists.
        slug = self.input()
        self.saved(slug, txt=self.HAND)
        self.transcripts.chmod(0o555)
        self.addCleanup(self.transcripts.chmod, 0o755)
        result = self.run_script('transcribe-pending.sh')
        self.assertNotEqual(result.returncode, 0)
        self.assertIn(f'{slug}: could not create a work folder', result.stderr)
        self.assertEqual(self.attempts('whisper'), 0)
        self.transcripts.chmod(0o755)
        self.assert_saved(slug, txt=self.HAND)

    def test_read_only_folder_with_complete_pair_is_fine(self):
        slug = self.input()
        self.saved(slug, txt=self.HAND, vtt=self.HAND_VTT)
        self.transcripts.chmod(0o555)
        self.addCleanup(self.transcripts.chmod, 0o755)
        result = self.run_script('transcribe-pending.sh')
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.attempts('ffmpeg'), 0)

    def test_existing_wav_next_to_audio_is_kept(self):
        slug = self.input()
        (self.audio / f'{slug}.wav').write_text('hand-made wav')
        result = self.run_script('transcribe-pending.sh')
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual((self.audio / f'{slug}.wav').read_text(), 'hand-made wav')

    # --- Pipeline -----------------------------------------------------------

    def pipeline(self):
        self.input()
        queue = self.root / 'queue.txt'
        queue.write_text('fake-url\n')
        return self.run_script('parallel-pipeline.sh', queue)

    def test_pipeline_reports_transcription_failure(self):
        self.env['MODE'] = 'whisper-empty'
        result = self.pipeline()
        self.assertNotEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertNotIn('=== pipeline complete', result.stdout)
        self.assertEqual(self.attempts('whisper'), 1)

    def test_pipeline_all_good(self):
        result = self.pipeline()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn('=== pipeline complete', result.stdout)

    def test_pipeline_download_failure_stops_watcher(self):
        self.command('download-space.sh', 'exit 2', directory=self.scripts)
        result = self.pipeline()
        self.assertNotEqual(result.returncode, 0)
        self.assertNotIn('=== pipeline complete', result.stdout)
        self.assertFalse((self.audio / '.stop-transcriber').exists())


if __name__ == '__main__':
    unittest.main()
