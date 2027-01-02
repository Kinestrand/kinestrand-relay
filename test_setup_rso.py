"""Managed RSO upgrades must preserve the ledger and never enable an absent add-on."""

import os
from pathlib import Path
import shutil
import tempfile
import unittest
from unittest.mock import patch
import setup_rso


class ManagedInstall(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.base = Path(tmp.name).resolve()
        self.folder = (
            self.base
            / "optional"
            / ("RSOContextAlpha" if os.name == "nt" else "share/RSOContextAlpha")
        )
        self.version = self.folder / "src/rso_context/__init__.py"
        self.archive = self.base / "RSOContextAlpha-0.12.0.zip"
        shutil.copyfile(setup_rso.ROOT / self.archive.name, self.archive)
        for ctx in (
            patch.object(setup_rso, "ROOT", self.base),
            patch.dict(os.environ, KINESTRAND_RELAY_RSO="on"),
        ):
            ctx.start()
            self.addCleanup(ctx.stop)

    def old(self):
        self.version.parent.mkdir(parents=True)
        self.version.write_text('__version__ = "0.11.0"\n')
        (self.folder / "RELEASE-FILES.txt").write_text("src/rso_context/__init__.py\n")

    def test_install_and_repeat(self):
        self.assertFalse(setup_rso.upgrade_existing())
        self.old()
        extra = self.folder / "local.txt"
        extra.write_text("preserve")
        self.assertTrue(setup_rso.upgrade_existing())
        self.assertIn("0.12.0", self.version.read_text())
        self.assertEqual("preserve", extra.read_text())
        self.assertTrue((self.version.parent / "maintenance.py").is_file())
        self.assertFalse(setup_rso.upgrade_existing())
        (one,) = self.version.parent.glob("__init__.py.rso-backup-*")
        self.assertIn("0.11.0", one.read_text())

    def test_disabled_or_newer(self):
        self.old()
        with patch.dict(os.environ, KINESTRAND_RELAY_RSO="off"):
            self.assertFalse(setup_rso.upgrade_existing())
        self.version.write_text('__version__ = "0.14.0"')
        self.assertFalse(setup_rso.upgrade_existing())

    def test_bad_package(self):
        self.old()
        self.archive.write_bytes(b"changed")
        with self.assertRaises(SystemExit):
            setup_rso.upgrade_existing()
        self.assertIn("0.11.0", self.version.read_text())
