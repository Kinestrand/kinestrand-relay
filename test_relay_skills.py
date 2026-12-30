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
