# SPDX-License-Identifier: LicenseRef-AGPL-3.0-with-Commons-Clause
import os
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch

import relay_skills as skills


def link(target, path):
    if os.name == 'nt':
        subprocess.run(['cmd.exe', '/d', '/c', 'mklink', '/J', str(path), str(target)],
                       check=True, stdout=subprocess.PIPE)
    else:
        path.symlink_to(target, target_is_directory=True)


class SkillTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name)
        self.claude = self.home / '.claude/skills/demo'
        self.codex = self.home / '.codex/skills/demo'
        self.codex.parent.mkdir(parents=True)
        self.claude.mkdir(parents=True)
        (self.claude / 'SKILL.md').write_text('demo')
        (self.claude / 'scripts').mkdir()
        (self.claude / 'scripts/helper').write_text('sample')
        self.addCleanup(skills.REPORTS.clear)

    def catalog(self):
        return skills.Catalog(self.home)

    def change(self, action, agent='', source='Claude Code'):
        catalog = self.catalog()
        catalog.change(dict(name='demo', action=action, agent=agent, source=source,
                            revision=catalog.revision(catalog.items['demo'])))

    def test_the_skill_that_comes_with_relay_can_be_added_but_not_removed(self):
        name = 'kinestrand-relay'
        item = self.catalog().items[name]
        self.assertEqual(list(item), [skills.BUNDLED])
        data = dict(name=name, source=skills.BUNDLED, revision=self.catalog().revision(item))
        for action in ('remove', 'removeAll'):
            with self.assertRaises(ValueError):
                self.catalog().change(dict(data, action=action, agent=skills.BUNDLED))
        self.catalog().change(dict(data, action='add', agent='Codex'))
        self.assertIn('name: ' + name, (self.home / '.codex/skills' / name / 'SKILL.md').read_text(encoding='utf-8'))

    def test_the_shared_folder_comes_from_the_settings(self):
        shared = self.home / 'shared'
        (shared / 'mine').mkdir(parents=True)
        (shared / 'mine/SKILL.md').write_text('mine')
        with patch.object(Path, 'home', return_value=self.home), patch.dict(os.environ, KINESTRAND_RELAY_SKILL_LIBRARY=''):
            names = lambda **settings: {s['name'] for s in skills.handle(**settings)['skills']}
            self.assertNotIn('mine', names())
            self.assertIn('mine', names(library=str(shared)))

    def test_add_remove_restore(self):
        self.change('add', 'Codex')
        self.assertEqual((self.codex / 'scripts/helper').read_text(), 'sample')
        self.change('remove', 'Claude Code')
        self.assertFalse(self.claude.exists())
        self.assertTrue(self.codex.exists())
        self.change('removeAll')
        self.assertFalse(self.codex.exists())
        self.change('add', 'Claude Code', 'Archived · Claude Code')
        self.assertTrue(self.claude.exists())

    def test_add_all_keeps_what_is_there_and_names_what_failed(self):
        gemini, shared = self.home / '.gemini/skills/demo', self.home / '.agents/skills/demo'
        gemini.parent.mkdir(parents=True)
        shared.parent.mkdir(parents=True)
        self.codex.mkdir()  # not a skill, so not listed, and never overwritten
        with patch.object(skills.shutil, 'which', return_value=None):
            with self.assertRaisesRegex(ValueError, r'not to Codex \(Destination exists'):
                self.change('addAll')
        self.assertEqual((gemini / 'SKILL.md').read_text(), 'demo')
        self.assertEqual(list(self.codex.iterdir()), [])
        self.assertFalse(shared.exists())

    def test_link_preserved(self):
        link(self.claude, self.codex)
        self.change('remove', 'Claude Code')
        self.assertFalse(self.claude.exists())
        self.assertEqual((self.codex / 'SKILL.md').read_text(), 'demo')

    def test_link_all(self):
        link(self.claude, self.codex)
        self.change('removeAll')
        self.assertFalse(os.path.lexists(self.codex))
        self.change('add', 'Codex', 'Archived · Codex')
        self.assertTrue(self.codex.exists())

    def test_link_only(self):
        link(self.claude, self.codex)
        self.change('remove', 'Codex')
        self.assertTrue(self.claude.exists())
        self.assertFalse(os.path.lexists(self.codex))

    def test_refuse_overwrite_and_untrusted_paths(self):
        self.codex.mkdir()
        for target in ('Codex', '../other'):
            with self.assertRaises(ValueError):
                self.change('add', target)
        self.assertEqual(list(self.codex.iterdir()), [])
        with self.assertRaises(ValueError):
            self.catalog().change(dict(name='../demo', action='removeAll'))

    def test_nested_link(self):
        link(self.home, self.claude / 'nested')
        with self.assertRaises(ValueError):
            self.change('add', 'Codex')
        self.assertFalse(self.codex.exists())

    def test_rollback(self):
        self.change('add', 'Codex')
        rename = Path.rename
        def fail_second(path, to):
            if path == self.codex:
                raise OSError('busy')
            return rename(path, to)
        with patch.object(Path, 'rename', fail_second), self.assertRaises(OSError):
            self.change('removeAll')
        self.assertTrue(self.claude.exists() and self.codex.exists())

    def test_stale(self):
        old = self.catalog().view()['skills'][0]
        self.change('add', 'Codex')
        with self.assertRaises(ValueError):
            self.catalog().change(dict(old, action='removeAll'))

    def test_report_lifetime(self):
        with patch('time.time',return_value=1):
            skills.report('Claude', 'test', ['sample'])
            self.assertEqual(self.catalog().view()['reports'][0]['loaded'], ['sample'])
        self.assertEqual(self.catalog().view()['reports'], [])
