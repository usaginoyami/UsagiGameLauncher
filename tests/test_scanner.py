"""Testes para a descoberta segura de instalações locais."""
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from usagi_launcher import scanner  # noqa: E402


class ScanBaseValidation(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.real = self.tmp / "games"
        self.game = self.real / "ExampleGame"
        self.game.mkdir(parents=True)
        (self.game / "game.exe").write_bytes(b"MZ")

    def test_scans_regular_base(self):
        self.assertEqual(scanner.find_game_folders([self.real]), [self.game])

    def test_rejects_symlinked_base(self):
        linked = self.tmp / "linked-games"
        try:
            linked.symlink_to(self.real, target_is_directory=True)
        except (OSError, NotImplementedError):
            self.skipTest("sem suporte a symlink")
        self.assertEqual(scanner.find_game_folders([linked]), [])

    def test_rejects_symlinked_ancestor_of_base(self):
        linked_parent = self.tmp / "linked-parent"
        try:
            linked_parent.symlink_to(self.tmp, target_is_directory=True)
        except (OSError, NotImplementedError):
            self.skipTest("sem suporte a symlink")
        self.assertEqual(scanner.find_game_folders([linked_parent / "games"]), [])

    def test_rejects_windows_reparse_point_base(self):
        real_lstat = Path.lstat

        def fake_lstat(path, *args, **kwargs):
            if Path(path) == self.real:
                return mock.Mock(st_mode=real_lstat(path).st_mode, st_file_attributes=0x400)
            return real_lstat(path, *args, **kwargs)

        with mock.patch.object(Path, "lstat", fake_lstat):
            self.assertEqual(scanner.find_game_folders([self.real]), [])


if __name__ == "__main__":
    unittest.main(verbosity=2)
