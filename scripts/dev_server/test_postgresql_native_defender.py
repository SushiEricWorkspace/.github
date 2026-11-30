"""実WindowsのDefender限定FILE境界。共有ProgramDataには書き込まない。"""
import os
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch
from . import postgresql_native as native
from .mod_control_transport import _WindowsNative


@unittest.skipUnless(os.name == "nt", "Windows実FILE検査")
class DefenderFileTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="pg-defender-fixture-")
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.folder = self.root / "Microsoft/Windows Defender/Platform/fixture-version"
        self.folder.mkdir(parents=True)
        self.file = self.folder / "any-image.bin"
        self.file.write_bytes(b"independent fixture")
        mock = patch.object(native, "_program_data_directory", return_value=self.root)
        mock.start()
        self.addCleanup(mock.stop)

    def test_regular_direct_file_is_accepted(self):
        record = native._defender_image(native._key(self.file))
        self.assertEqual("windows-defender", record["source"])
        self.assertEqual(record["sha256"], record["identity"]["sha256"])

    def test_hardlinked_file_is_rejected(self):
        link = self.folder / "second.bin"
        os.link(self.file, link)
        try:
            with self.assertRaises((ValueError, OSError)):
                native._defender_image(native._key(self.file))
        finally:
            link.unlink()

    def test_reparse_parent_is_rejected(self):
        real = self.root / "real-version"
        self.folder.rename(real)
        result = subprocess.run(["cmd.exe", "/d", "/c", "mklink", "/J", str(self.folder), str(real)],
            capture_output=True, creationflags=subprocess.CREATE_NO_WINDOW)
        self.assertEqual(0, result.returncode)
        try:
            with self.assertRaises((ValueError, OSError)):
                native._defender_image(native._key(self.file))
        finally:
            self.folder.rmdir()

    def test_file_on_other_volume_is_rejected(self):
        original = _WindowsNative.metadata
        def changed(instance, handle, *, directory=False, image=False):
            value = original(instance, handle, directory=directory, image=image)
            if not directory:
                identity, *rest = value
                value = ((identity[0] + 1, identity[1]), *rest)
            return value
        with patch.object(_WindowsNative, "metadata", changed):
            with self.assertRaisesRegex(ValueError, "volume"):
                native._defender_image(native._key(self.file))
