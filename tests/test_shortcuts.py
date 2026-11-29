import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from usagi_launcher.shortcuts import ShortcutError, add_to_steam, dump_vdf


class SteamShortcutFileSafety(unittest.TestCase):
    def setUp(self):
        self.root = Path(tempfile.mkdtemp())
        self.steam = self.root / "Steam"
        self.userdata = self.steam / "userdata"
        self.userdata.mkdir(parents=True)
        self.user = self.userdata / "123456"
        self.config = self.user / "config"
        self.config.mkdir(parents=True)
        self.exe = self.root / "game.exe"
        self.exe.write_bytes(b"fake executable")

    def symlink(self, link: Path, target: Path, directory: bool = False):
        try:
            link.symlink_to(target, target_is_directory=directory)
        except (OSError, NotImplementedError):
            self.skipTest("symlink indisponível neste ambiente")

    def add(self):
        return add_to_steam("Game", self.exe, base=self.steam, running=False)

    def test_add_creates_vdf_and_backup_for_existing_file(self):
        target = self.config / "shortcuts.vdf"
        target.write_bytes(dump_vdf({"shortcuts": {}}))
        changed = self.add()
        self.assertEqual(changed, [target])
        self.assertTrue(list(self.config.glob("shortcuts.vdf.usagi-*.bak")))
        self.assertEqual(len(__import__("usagi_launcher.shortcuts", fromlist=["parse_vdf"]).parse_vdf(
            target.read_bytes())["shortcuts"]), 1)

    def test_userdata_symlink_is_rejected(self):
        outside = self.root / "outside"
        outside.mkdir()
        link = self.steam / "userdata"
        link.unlink()
        self.symlink(link, outside, directory=True)
        with self.assertRaises(ShortcutError):
            self.add()
        self.assertEqual(list(outside.iterdir()), [])

    def test_symlinked_user_account_is_not_followed(self):
        outside = self.root / "outside-user"
        (outside / "config").mkdir(parents=True)
        link = self.userdata / "987654"
        self.symlink(link, outside, directory=True)
        self.user.rmdir()
        self.userdata.joinpath("123456").rmdir()
        with self.assertRaises(ShortcutError):
            self.add()
        self.assertFalse((outside / "config" / "shortcuts.vdf").exists())

    def test_config_symlink_is_rejected(self):
        outside = self.root / "outside-config"
        outside.mkdir()
        self.config.rmdir()
        self.symlink(self.config, outside, directory=True)
        with self.assertRaises(ShortcutError):
            self.add()
        self.assertFalse((outside / "shortcuts.vdf").exists())

    def test_shortcuts_symlink_is_rejected_without_touching_target(self):
        outside = self.root / "outside.vdf"
        outside.write_bytes(b"untouched")
        target = self.config / "shortcuts.vdf"
        self.symlink(target, outside)
        with self.assertRaises(ShortcutError):
            self.add()
        self.assertEqual(outside.read_bytes(), b"untouched")

    def test_preexisting_temp_file_is_not_overwritten(self):
        temp = self.config / "shortcuts.tmp"
        temp.write_bytes(b"unrelated")
        with self.assertRaises(FileExistsError):
            self.add()
        self.assertEqual(temp.read_bytes(), b"unrelated")
        self.assertFalse((self.config / "shortcuts.vdf").exists())

    def test_temp_symlink_is_rejected_without_touching_target(self):
        outside = self.root / "outside.tmp"
        outside.write_bytes(b"untouched")
        self.symlink(self.config / "shortcuts.tmp", outside)
        with self.assertRaises(ShortcutError):
            self.add()
        self.assertEqual(outside.read_bytes(), b"untouched")


if __name__ == "__main__":
    unittest.main()
