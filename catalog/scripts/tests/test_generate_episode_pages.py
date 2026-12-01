"""Run the episode page generator with local stubs and a fake ffprobe."""
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest


SCRIPTS = Path(__file__).resolve().parents[1]
SOURCE = Path(os.environ.get('EPISODE_GENERATOR_SOURCE',
                             SCRIPTS / 'generate-episode-pages.sh'))


class GenerateEpisodePagesTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        self.audio = root / 'catalog/spaces/audio'
        self.posts = root / 'catalog/posts'
        self.episodes = root / 'site/src/content/episodes'
        self.script = root / 'catalog/scripts/generate-episode-pages.sh'
        self.bin_dir = root / 'bin'
        for folder in (self.audio, self.posts, self.episodes,
                       self.script.parent, self.bin_dir):
            folder.mkdir(parents=True)
        shutil.copyfile(SOURCE, self.script)
        self.install_tool('ffprobe',
            'case "$2" in\n'
            '  *-probe-failure.m4a) echo 3723.456; exit 3 ;;\n'
            '  *-empty-duration.m4a) exit 0 ;;\n'
            '  *-invalid-duration.m4a) echo N/A ;;\n'
            '  *) echo 3723.456 ;;\n'
            'esac\n'
        )
        self.env = dict(os.environ, PATH=f'{self.bin_dir}:{os.environ["PATH"]}',
                        LC_ALL='C')

    def install_tool(self, name, script):
        tool = self.bin_dir / name
        tool.write_text('#!/usr/bin/env bash\n' + script)
        tool.chmod(0o755)

    def episode_input(self, slug, *, title='An episode', space_id='example',
                      space_url='https://x.com/i/spaces/example'):
        (self.audio / f'{slug}.m4a').write_bytes(b'fake audio')
        fields = ['---']
        if space_url is not None:
            fields.append(f'space_url: {space_url}')
        if title is not None:
            # Match download-space.sh, which escapes double quotes only.
            escaped_title = title.replace('"', r'\"')
            fields.append(f'space_title: "{escaped_title}"')
        if space_id is not None:
            fields.append(f'space_id: {space_id}')
        (self.posts / f'{slug}-space.md').write_text('\n'.join([*fields, '---', '']))
        return self.episodes / f'{slug}.md'

    def generate(self):
        return subprocess.run(['bash', str(self.script)], env=self.env,
                              capture_output=True, text=True, timeout=10)

    def assert_success(self, result):
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    def test_quotes_and_backslashes_in_title_round_trip(self):
        titles = (
            ('2026-01-01-quotes', 'The "Psychic Gene": A reader\'s guide'),
            ('2026-01-02-backslashes', r'Paths: C:\new\notes and \"quotes"\end'),
        )
        for slug, title in titles:
            self.episode_input(slug, title=title)
        self.assert_success(self.generate())
        for slug, title in titles:
            page = (self.episodes / f'{slug}.md').read_text()
            title_field = page.splitlines()[1].removeprefix('title: ')
            # JSON and YAML double-quoted scalars share these escape sequences.
            self.assertEqual(json.loads(title_field), title)
            self.assertIn('\naudioLength: 10\n', page)
            self.assertIn('\nduration: "1:02:03"\ndurationSeconds: 3723\n', page)

    def test_ffprobe_failure_reports_episode_and_continues(self):
        broken = self.episode_input('2026-01-01-probe-failure')
        valid = self.episode_input('2026-01-02-valid')
        result = self.generate()
        self.assertNotEqual(result.returncode, 0)
        self.assertIn(f'[{broken.stem}] duration: ffprobe failed', result.stderr)
        self.assertFalse(broken.exists())
        self.assertTrue(valid.is_file())

    @unittest.skipUnless(sys.platform == 'darwin', 'Requires the macOS BSD date')
    def test_uses_system_date_even_with_gnu_date_first_on_path(self):
        self.install_tool('date', "echo 'date: invalid option -- j' >&2\nexit 1\n")
        page = self.episode_input('2026-01-01-example')

        self.assert_success(self.generate())

        self.assertIn(
            'description: "Originally aired as an X Space on January 1, 2026.',
            page.read_text(),
        )

    def test_stat_failure_reports_episode_and_continues(self):
        self.install_tool('stat',
            'case "$3" in\n'
            '  *-size-failure.m4a) exit 1 ;;\n'
            '  *) exec /usr/bin/stat "$@" ;;\n'
            'esac\n'
        )
        broken = self.episode_input('2026-01-01-size-failure')
        valid = self.episode_input('2026-01-02-valid')

        result = self.generate()

        self.assertEqual(result.returncode, 1)
        self.assertIn(f'[{broken.stem}] audio size: stat failed', result.stderr)
        self.assertFalse(broken.exists())
        self.assertIn('\naudioLength: 10\n', valid.read_text())
        self.assertIn('created: 1  skipped (already exists): 0  skipped (no stub): 0  failed: 1',
                      result.stdout)

    def test_empty_and_invalid_metadata_are_reported_without_partial_pages(self):
        invalid = {
            self.episode_input('2026-01-01-empty-duration'): 'duration',
            self.episode_input('2026-01-02-invalid-duration'): 'duration',
            self.episode_input('2026-01-03-empty-title', title=''): 'space_title',
            self.episode_input('2026-01-04-missing-title', title=None): 'space_title',
            self.episode_input('2026-01-05-empty-id', space_id=''): 'space_id',
            self.episode_input('2026-01-06-missing-id', space_id=None): 'space_id',
            self.episode_input('2026-01-07-missing-url', space_url=None): 'space_url',
        }
        valid = self.episode_input('2026-01-08-valid')
        result = self.generate()
        self.assertNotEqual(result.returncode, 0)
        for page, field in invalid.items():
            with self.subTest(episode=page.stem):
                self.assertIn(f'[{page.stem}] {field}:', result.stderr)
                self.assertFalse(page.exists())
        self.assertTrue(valid.is_file())

    def test_missing_stub_is_skipped(self):
        slug = '2026-01-01-no-stub'
        (self.audio / f'{slug}.m4a').write_bytes(b'fake audio')
        result = self.generate()
        self.assert_success(result)
        self.assertIn(f'[{slug}] stub catalog post missing', result.stdout)
        self.assertIn('skipped (no stub): 1', result.stdout)
        self.assertFalse(list(self.episodes.iterdir()))

    def test_existing_page_is_preserved(self):
        page = self.episode_input('2026-01-01-existing')
        original = b'Hand-written notes\n'
        page.write_bytes(original)
        result = self.generate()
        self.assert_success(result)
        self.assertIn('skipped (already exists): 1', result.stdout)
        self.assertEqual(page.read_bytes(), original)

    def test_alternate_slug_on_same_date_is_still_skipped(self):
        page = self.episode_input('2026-01-01-incoming')
        existing = self.episodes / '2026-01-01-other-slug.md'
        existing.write_text('A different episode with a different Space ID.')
        result = self.generate()
        self.assert_success(result)
        self.assertIn('skipped (already exists): 1', result.stdout)
        self.assertFalse(page.exists())
        self.assertEqual(list(self.episodes.iterdir()), [existing])
