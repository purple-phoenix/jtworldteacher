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
                        FIXTURE_ROOT=str(self.root), MODE='good')
        model = self.root / '.whisper-models/ggml-large-v3-turbo.bin'
        model.parent.mkdir()
        model.write_text('fake model')
        self.env['WHISPER_MODEL'] = str(model)
        self.command('ffprobe', 'echo 120.0')
        self.command('ffmpeg', '''echo ffmpeg >> "$FIXTURE_ROOT/attempts"
[[ "$MODE" != ffmpeg-fail ]] || exit 3
[[ "$MODE" != ffmpeg-empty ]] || exit 0
for output; do :; done
printf wav > "$output"''')
        self.command('whisper-cli', '''echo whisper >> "$FIXTURE_ROOT/attempts"
while (( $# )); do
  if [[ "$1" == -of ]]; then shift; output="$1"; fi
  shift
done
[[ "$MODE" != whisper-fail ]] || { echo partial > "$output.txt"; exit 4; }
[[ "$MODE" != whisper-empty ]] || exit 0
echo "transcript${RUN:+ $RUN}" > "$output.txt"
[[ "$MODE" != whisper-txt-only ]] || exit 0
echo WEBVTT > "$output.vtt"
[[ "$MODE" != whisper-empty-vtt ]] || : > "$output.vtt"''')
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

    def test_whisper_empty_vtt(self):
        self.assert_failure('whisper-empty-vtt', 'whisper-cli output')

    def test_watch_remembers_failure_including_final_pass(self):
        self.assert_failure('whisper-empty', 'whisper-cli output', watch=True)

    def test_watch_keeps_processing_other_files(self):
        bad = self.input()
        good = self.input('2026-01-01-second', 'second')
        self.command('whisper-cli', '''echo whisper >> "$FIXTURE_ROOT/attempts"
while (( $# )); do
  if [[ "$1" == -of ]]; then shift; output="$1"; fi
  shift
done
[[ "$output" != *first* ]] || exit 1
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
        self.input()
        for _ in range(2):
            result = self.run_script('transcribe-pending.sh')
            self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.attempts('whisper'), 1)

    def test_incomplete_existing_transcript_retried(self):
        slug = self.input()
        (self.transcripts / f'{slug}.txt').write_text('partial')
        result = self.run_script('transcribe-pending.sh')
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.attempts('whisper'), 1)
        self.assertTrue((self.transcripts / f'{slug}.vtt').stat().st_size)

    def saved(self, slug, txt=None, vtt=None):
        for ext, text in (('txt', txt), ('vtt', vtt)):
            if text is not None:
                (self.transcripts / f'{slug}.{ext}').write_text(text)

    def assert_saved(self, slug, txt=None, vtt=None, old_txt=None, old_vtt=None):
        files = {f'{slug}.txt': txt, f'{slug}.vtt': vtt,
                 f'.{slug}.old.txt': old_txt, f'.{slug}.old.vtt': old_vtt}
        for name, text in files.items():
            path = self.transcripts / name
            if text is None:
                self.assertFalse(path.exists(), path)
            else:
                self.assertEqual(path.read_text(), text, path)
        # Nothing else (staged output, markers, locks) is left beside them.
        expected = [name for name, text in files.items() if text is not None]
        self.assertEqual(sorted(p.name for p in self.transcripts.iterdir()), sorted(expected))
        self.assertEqual([p.name for p in self.audio.iterdir() if p.name.startswith('.')], [])

    def test_failed_retry_keeps_saved_txt_without_vtt(self):
        slug = self.input()
        self.saved(slug, txt='saved transcript\n')
        for mode, step in (('whisper-fail', 'whisper-cli transcription'),
                           ('whisper-empty', 'whisper-cli output'),
                           ('whisper-txt-only', 'whisper-cli output'),
                           ('whisper-empty-vtt', 'whisper-cli output')):
            with self.subTest(mode=mode):
                self.env['MODE'] = mode
                result = self.run_script('transcribe-pending.sh')
                self.assertNotEqual(result.returncode, 0)
                self.assertIn(f'{slug}: {step}', result.stderr)
                self.assert_saved(slug, txt='saved transcript\n')

    def test_failed_retry_keeps_both_saved_files(self):
        slug = self.input()
        # An empty VTT makes the pair incomplete, so the transcriber retries.
        self.saved(slug, txt='saved transcript\n', vtt='')
        self.env['MODE'] = 'whisper-txt-only'
        result = self.run_script('transcribe-pending.sh')
        self.assertNotEqual(result.returncode, 0)
        self.assertIn(f'{slug}: whisper-cli output', result.stderr)
        self.assert_saved(slug, txt='saved transcript\n', vtt='')

    def test_failed_second_rename_finished_by_next_run(self):
        slug = self.input()
        self.saved(slug, txt='saved transcript\n', vtt='')
        # Both new files are complete, but renaming the new VTT into place fails.
        self.command('mv', 'for target; do :; done\n'
                           '[[ "$target" != */"$SLUG.vtt" ]] || exit 1\n'
                           'exec /bin/mv "$@"')
        self.env['SLUG'] = slug
        result = self.run_script('transcribe-pending.sh')
        self.assertNotEqual(result.returncode, 0)
        self.assertIn(f'{slug}: saving TXT/VTT (rename failed; the next run finishes', result.stderr)
        # Still an empty VTT, so the saved names never look like a complete pair.
        self.assertEqual((self.transcripts / f'{slug}.vtt').read_text(), '')
        self.assertTrue((self.transcripts / f'.{slug}.commit').exists())
        (self.bin / 'mv').unlink()
        result = self.run_script('transcribe-pending.sh')
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn('finished saving', result.stdout)
        self.assertEqual(self.attempts('whisper'), 1)
        self.assert_saved(slug, txt='transcript\n', vtt='WEBVTT\n', old_txt='saved transcript\n')

    def test_successful_retry_replaces_both(self):
        slug = self.input()
        self.saved(slug, txt='saved transcript\n', vtt='')
        result = self.run_script('transcribe-pending.sh')
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn(f'[{slug}] done', result.stdout)
        # The replaced hand-made TXT is kept as the previous copy.
        self.assert_saved(slug, txt='transcript\n', vtt='WEBVTT\n', old_txt='saved transcript\n')

    # --- Interrupted, failed and concurrent saves ------------------------

    ORIGINAL = 'hand-edited é transcript 7f3c\n'

    def hand_made(self, slug="Sam's test"):
        self.input(slug)
        self.saved(slug, txt=self.ORIGINAL)
        wav = self.audio / f'{slug}.wav'
        wav.write_bytes(b'hand-made wav')
        return slug, wav

    def assert_recovered(self, slug, wav):
        """A clean follow-up run leaves a complete new pair and the original copy."""
        (self.bin / 'mv').unlink(missing_ok=True)
        result = self.run_script('transcribe-pending.sh')
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(wav.read_bytes(), b'hand-made wav')
        wav.unlink()  # assert_saved checks the audio folder for leftovers
        self.assert_saved(slug, txt='transcript\n', vtt='WEBVTT\n', old_txt=self.ORIGINAL)
        return result

    def original_still_on_disk(self):
        return any(p.read_text() == self.ORIGINAL
                   for p in self.transcripts.iterdir() if p.is_file())

    def test_sigterm_after_first_txt_move_keeps_original(self):
        # Recheck reproduction 1: the run is stopped right after its first
        # move onto a .txt name, with no saved VTT and a hand-made WAV.
        slug, wav = self.hand_made()
        self.command('mv', '/bin/mv "$@"\n[[ "${3:-}" != *.txt ]] || kill -TERM "$PPID"')
        result = self.run_script('transcribe-pending.sh')
        self.assertNotEqual(result.returncode, 0)
        self.assertTrue(self.original_still_on_disk(), 'original TXT bytes were lost')
        self.assertEqual(wav.read_bytes(), b'hand-made wav')
        self.assert_recovered(slug, wav)

    def interrupted_between_renames(self, sig):
        slug, wav = self.hand_made()
        # Stop the run right after the new TXT takes the saved name.
        self.command('mv', '/bin/mv "$@"\nname="${3##*/}"\n'
                           f'[[ "$name" == .* || "$name" != *.txt ]] || kill -{sig} "$PPID"')
        result = self.run_script('transcribe-pending.sh')
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual((self.transcripts / f'{slug}.txt').read_text(), 'transcript\n')
        # The VTT slot is still empty, so the pair cannot pass as complete.
        self.assertFalse((self.transcripts / f'{slug}.vtt').exists())
        self.assertTrue((self.transcripts / f'.{slug}.commit').exists())
        self.assertEqual((self.transcripts / f'.{slug}.old.txt').read_text(), self.ORIGINAL)
        result = self.assert_recovered(slug, wav)
        self.assertIn('finished saving', result.stdout)
        self.assertEqual(self.attempts('whisper'), 1)
        return result

    def test_sigterm_between_renames_next_run_finishes(self):
        self.interrupted_between_renames('TERM')

    def test_sigkill_between_renames_next_run_finishes(self):
        result = self.interrupted_between_renames('KILL')
        # SIGKILL skips every trap, so the next run had to reclaim the lock.
        self.assertIn('took over', result.stdout)

    def test_partial_destination_vtt_is_not_complete(self):
        # Recheck reproduction 2: a copy-style move leaves a partial VTT under
        # the saved name, keeps the source and fails.
        slug = self.input()
        self.saved(slug, txt=self.ORIGINAL)
        self.command('mv', 'if [[ "${3:-}" == *.vtt ]]; then printf partial > "$3"; exit 1; fi\n'
                           'exec /bin/mv "$@"')
        result = self.run_script('transcribe-pending.sh')
        self.assertNotEqual(result.returncode, 0)
        self.assertIn(f'{slug}: saving TXT/VTT', result.stderr)
        self.assertTrue(self.original_still_on_disk())
        (self.bin / 'mv').unlink()
        result = self.run_script('transcribe-pending.sh')
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assert_saved(slug, txt='transcript\n', vtt='WEBVTT\n', old_txt=self.ORIGINAL)

    def test_second_run_cannot_interleave(self):
        # Recheck reproduction 3: run A is paused after its backup and before
        # its first move onto a saved name; run B starts; A's move then fails.
        slug = self.input()
        self.saved(slug, txt=self.ORIGINAL)
        pause, go = self.root / 'paused', self.root / 'go'
        self.command('mv', f'''name="${{3##*/}}"
if [[ -e "$FIXTURE_ROOT/armed" && "$name" != .* && "$name" == *.txt ]]; then
  /bin/rm "$FIXTURE_ROOT/armed"; : > "{pause}"
  while [[ ! -e "{go}" ]]; do /bin/sleep 0.02; done
  exit 1
fi
exec /bin/mv "$@"''')
        (self.root / 'armed').touch()
        self.env['RUN'] = 'A'
        run_a = self.start_script('transcribe-pending.sh')
        self.wait_for(pause)
        self.env['RUN'] = 'B'
        result_b = self.run_script('transcribe-pending.sh')
        self.assertNotEqual(result_b.returncode, 0)
        self.assertIn(f'{slug}: in use by another run (pid={run_a.pid})', result_b.stderr)
        self.assertEqual(self.attempts('whisper'), 1)
        go.touch()
        _, err_a = run_a.communicate(timeout=10)
        self.assertNotEqual(run_a.returncode, 0)
        self.assertIn(f'{slug}: saving TXT/VTT (rename failed', err_a)
        # A's first rename failed, so the saved names still hold the old file.
        self.assertEqual((self.transcripts / f'{slug}.txt').read_text(), self.ORIGINAL)
        self.assertFalse((self.transcripts / f'{slug}.vtt').exists())
        (self.bin / 'mv').unlink()
        self.env['RUN'] = 'C'
        result = self.run_script('transcribe-pending.sh')
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.attempts('whisper'), 1)
        self.assert_saved(slug, txt='transcript A\n', vtt='WEBVTT\n', old_txt=self.ORIGINAL)

    def lock(self, slug, owner):
        (self.transcripts / f'.{slug}.lock').symlink_to(owner)

    def test_stale_lock_from_dead_process_is_reclaimed(self):
        slug = self.input()
        dead = subprocess.Popen(['/usr/bin/true'])
        dead.wait()
        self.lock(slug, f'pid={dead.pid} start=Thu Jan 1 00:00:00 1970')
        result = self.run_script('transcribe-pending.sh')
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn('took over', result.stdout)
        self.assert_saved(slug, txt='transcript\n', vtt='WEBVTT\n')

    def test_reclaim_guard_fresh_waits_and_stale_is_cleared(self):
        slug = self.input()
        dead = subprocess.Popen(['/usr/bin/true'])
        dead.wait()
        self.lock(slug, f'pid={dead.pid} start=Thu Jan 1 00:00:00 1970')
        guard = self.transcripts / f'.{slug}.lock.reclaim'
        guard.mkdir()
        # A fresh guard means another run is taking over right now.
        result = self.run_script('transcribe-pending.sh')
        self.assertNotEqual(result.returncode, 0)
        self.assertIn(f'{slug}: in use by another run (it is taking over', result.stderr)
        self.assertEqual(self.attempts('ffmpeg'), 0)
        # A guard older than a minute was left by a killed run.
        os.utime(guard, (time.time() - 120, time.time() - 120))
        result = self.run_script('transcribe-pending.sh')
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assert_saved(slug, txt='transcript\n', vtt='WEBVTT\n')

    def live_lock(self, slug):
        holder = subprocess.Popen(['/bin/sleep', '30'])
        self.addCleanup(lambda: (holder.kill(), holder.wait()))
        start = subprocess.run(['ps', '-o', 'lstart=', '-p', str(holder.pid)],
                               capture_output=True, text=True, check=True,
                               env=dict(os.environ, LC_ALL='C', TZ='UTC0')).stdout
        self.lock(slug, f'pid={holder.pid} start={" ".join(start.split())}')
        return holder

    def test_live_lock_skips_episode_and_reports(self):
        slug = self.input()
        other = self.input('2026-01-02-other', 'other')
        self.saved(slug, txt=self.ORIGINAL)
        holder = self.live_lock(slug)
        result = self.run_script('transcribe-pending.sh')
        self.assertNotEqual(result.returncode, 0)
        self.assertIn(f'{slug}: in use by another run (pid={holder.pid})', result.stderr)
        self.assertIn(f'[{other}] done', result.stdout)
        self.assertEqual(self.attempts('whisper'), 1)
        self.assertEqual((self.transcripts / f'{slug}.txt').read_text(), self.ORIGINAL)
        self.assertTrue((self.transcripts / f'.{slug}.lock').is_symlink())
        # Once the holder has gone, the next run takes the lock over.
        holder.kill()
        holder.wait()
        result = self.run_script('transcribe-pending.sh')
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual((self.transcripts / f'{slug}.vtt').read_text(), 'WEBVTT\n')
        self.assertFalse((self.transcripts / f'.{slug}.lock').is_symlink())

    def test_watch_defers_locked_episode_then_reports_it(self):
        slug = self.input()
        self.live_lock(slug)
        result = self.run_script('transcribe-pending.sh', '--watch')
        self.assertNotEqual(result.returncode, 0)
        self.assertIn('skipping this pass', result.stdout)
        self.assertIn(f'{slug}: in use by another run', result.stderr)
        self.assertEqual(self.attempts('ffmpeg'), 0)

    def test_mismatched_commit_record_is_left_for_a_person(self):
        slug = self.input()
        self.saved(slug, txt=self.ORIGINAL)
        (self.transcripts / f'.{slug}.commit').write_text('0 0\n0 0\n')
        result = self.run_script('transcribe-pending.sh')
        self.assertNotEqual(result.returncode, 0)
        self.assertIn(f'{slug}: saving TXT/VTT (files do not match', result.stderr)
        self.assertEqual(self.attempts('ffmpeg'), 0)
        self.assertEqual((self.transcripts / f'{slug}.txt').read_text(), self.ORIGINAL)
        self.assertTrue((self.transcripts / f'.{slug}.commit').exists())

    def test_names_with_spaces_and_quotes(self):
        good, bad = 'Ep "one" it\'s here', "Sam's  two"
        self.input(good, 'one')
        self.input(bad, 'two')
        self.saved(bad, txt=self.ORIGINAL)
        self.command('whisper-cli', '''echo whisper >> "$FIXTURE_ROOT/attempts"
while (( $# )); do
  if [[ "$1" == -of ]]; then shift; output="$1"; fi
  shift
done
[[ "$output" != *two* ]] || { echo partial > "$output.txt"; exit 4; }
echo transcript > "$output.txt"
echo WEBVTT > "$output.vtt"''')
        result = self.run_script('transcribe-pending.sh')
        self.assertNotEqual(result.returncode, 0)
        self.assertIn(f'{bad}: whisper-cli transcription', result.stderr)
        self.assertEqual((self.transcripts / f'{good}.vtt').read_text(), 'WEBVTT\n')
        self.assertEqual((self.transcripts / f'{bad}.txt').read_text(), self.ORIGINAL)
        self.assertEqual(sorted(p.name for p in self.transcripts.iterdir()),
                         sorted([f'{good}.txt', f'{good}.vtt', f'{bad}.txt']))

    def test_read_only_transcripts_folder_changes_nothing(self):
        slug = self.input()
        self.saved(slug, txt=self.ORIGINAL)
        self.transcripts.chmod(0o555)
        self.addCleanup(self.transcripts.chmod, 0o755)
        result = self.run_script('transcribe-pending.sh')
        self.assertNotEqual(result.returncode, 0)
        self.assertIn(f'{slug}: could not create', result.stderr)
        self.assertEqual(self.attempts('whisper'), 0)
        self.transcripts.chmod(0o755)
        self.assert_saved(slug, txt=self.ORIGINAL)

    def test_existing_wav_next_to_audio_is_kept(self):
        slug = self.input()
        (self.audio / f'{slug}.wav').write_text('hand-made wav')
        result = self.run_script('transcribe-pending.sh')
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual((self.audio / f'{slug}.wav').read_text(), 'hand-made wav')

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
