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
echo WEBVTT > "$output.vtt"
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

    # --- Saved transcripts are never replaced -------------------------------
    # The rule under test: a TXT or VTT with content under its final name is
    # never replaced, truncated, moved or deleted. Only a missing or empty
    # one is created. Each test notes what main does in the same case; run
    # with INTAKE_SCRIPTS_SOURCE=<main checkout>/catalog/scripts to see it.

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

    def test_both_empty_are_created(self):
        # Main: an empty TXT counts as done, so nothing is made.
        slug = self.input()
        self.saved(slug, txt='', vtt='')
        result = self.run_script('transcribe-pending.sh')
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assert_saved(slug, txt=self.TXT, vtt=self.VTT)

    def test_lone_txt_with_empty_vtt_keeps_txt(self):
        # Main: skips (TXT exists); the empty VTT stays empty.
        slug = self.input()
        self.saved(slug, txt='partial', vtt='')
        result = self.run_script('transcribe-pending.sh')
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.attempts('whisper'), 1)
        self.assert_saved(slug, txt='partial', vtt=self.VTT)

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
                self.assert_no_work_left()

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
        """Property: for every start (TXT and VTT each missing, empty or
        holding marker bytes) and every outcome (success, each failure, killed
        by TERM or KILL at each step), each file that began non-empty is
        byte-identical afterwards, a failed run changes no final file, no
        final file is ever partial, and a clean rerun completes the pair.
        Main fails this for a lone hand-made VTT (issue #28)."""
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
                        for ext in ('txt', 'vtt'):
                            path = self.path(slug, ext)
                            now = path.read_bytes() if path.exists() else None
                            if start[ext]:
                                self.assertEqual(now, start[ext], f'{ext} changed. {output}')
                            elif mode != 'good':
                                self.assertEqual(now, start[ext], f'failed run changed {ext}')
                            else:
                                self.assertIn(now, (start[ext], whole[ext]), f'partial {ext}')
                        complete_at_start = bool(start['txt'] and start['vtt'])
                        if complete_at_start or (mode == 'good' and not kill):
                            self.assertEqual(result.returncode, 0, output)
                            self.assert_no_work_left()
                        elif kill is None or kill[1] != 'ln2':
                            # (Only one file to add means no second ln to stop at.)
                            self.assertNotEqual(result.returncode, 0, output)
                        # A clean rerun finishes the pair and still keeps the marks.
                        self.env.update(MODE='good', SIG='TERM')
                        result = self.run_script('transcribe-pending.sh')
                        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                        for ext in ('txt', 'vtt'):
                            self.assertEqual(self.path(slug, ext).read_bytes(),
                                             start[ext] or whole[ext], ext)
                        self.assert_no_work_left()
                        checked += 1
        self.assertEqual(checked, 9 * len(cases))

    def test_sigkill_leaves_work_folder_that_next_run_removes(self):
        slug = self.input()
        self.saved(slug, txt=self.HAND)
        self.env.update(KILL_AT='whisper', SIG='KILL')
        result = self.run_script('transcribe-pending.sh')
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(len(self.work_left()), 1)  # SIGKILL skips the EXIT trap
        self.assertEqual(self.path(slug, 'txt').read_bytes(), self.HAND)
        self.env.pop('KILL_AT')
        result = self.run_script('transcribe-pending.sh')
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assert_saved(slug, txt=self.HAND, vtt=self.VTT)

    def test_symlinked_work_folder_is_not_cleaned(self):
        # Clean-up only removes stopped runs' folders inside a real .work.
        elsewhere = self.root / 'elsewhere'
        (elsewhere / '1.keepme').mkdir(parents=True)
        (self.transcripts / '.work').symlink_to(elsewhere)
        self.input()
        self.run_script('transcribe-pending.sh')
        self.assertTrue((elsewhere / '1.keepme').is_dir())

    def test_move_tool_is_never_used(self):
        # An earlier recheck's case: a copy-style mv that leaves a partial
        # file and fails. Nothing here uses mv, so it cannot leave one.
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
        self.assert_saved(slug, txt='transcript B\n', vtt=self.VTT)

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
