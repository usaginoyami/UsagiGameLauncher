import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from usagi_launcher.shortcuts import (ShortcutError, add_to_steam, dump_vdf, parse_vdf,
                                      _backup_shortcuts, _read_shortcuts, _write_shortcuts_atomic)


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
        self.assertEqual(len(parse_vdf(target.read_bytes())["shortcuts"]), 1)

    def test_parser_rejects_oversized_vdf(self):
        from usagi_launcher.shortcuts import MAX_SHORTCUTS_BYTES
        with self.assertRaises(ShortcutError):
            parse_vdf(b"x" * (MAX_SHORTCUTS_BYTES + 1))

    def test_parser_rejects_excessive_nesting(self):
        from usagi_launcher.shortcuts import MAX_VDF_DEPTH
        nested = (b"\x00k\x00" * (MAX_VDF_DEPTH + 2)) + (b"\x08" * (MAX_VDF_DEPTH + 3))
        with self.assertRaises(ShortcutError):
            parse_vdf(nested)

    def test_parser_rejects_excessive_entries(self):
        from usagi_launcher.shortcuts import MAX_VDF_ENTRIES
        entries = b"".join(b"\x01k" + str(i).encode("ascii") + b"\x00v\x00"
                           for i in range(MAX_VDF_ENTRIES + 1)) + b"\x08"
        with self.assertRaises(ShortcutError):
            parse_vdf(entries)

    def test_parser_rejects_unterminated_root_block(self):
        with self.assertRaises(ShortcutError):
            parse_vdf(b"\x01key\x00value\x00")

    def test_parser_rejects_unterminated_nested_block(self):
        with self.assertRaises(ShortcutError):
            parse_vdf(b"\x00shortcuts\x00\x01key\x00value\x00\x08")

    def test_parser_rejects_trailing_bytes_after_root_block(self):
        with self.assertRaises(ShortcutError):
            parse_vdf(b"\x08\x01key\x00value\x00")

    def test_dump_rejects_nul_in_keys_and_values(self):
        with self.assertRaises(ShortcutError):
            dump_vdf({"shortcuts": {"bad\x00key": "value"}})
        with self.assertRaises(ShortcutError):
            dump_vdf({"shortcuts": {"0": {"AppName": "bad\x00value"}}})

    def test_dump_rejects_oversized_output(self):
        from usagi_launcher.shortcuts import MAX_SHORTCUTS_BYTES
        with self.assertRaises(ShortcutError):
            dump_vdf({"value": "x" * MAX_SHORTCUTS_BYTES})

    def test_dump_rejects_excessive_nesting(self):
        from usagi_launcher.shortcuts import MAX_VDF_DEPTH
        nested = {}
        for _ in range(MAX_VDF_DEPTH + 1):
            nested = {"nested": nested}
        with self.assertRaises(ShortcutError):
            dump_vdf(nested)

    def test_add_to_vdf_rejects_non_object_shortcuts_section(self):
        from usagi_launcher.shortcuts import add_to_vdf
        malformed = dump_vdf({"shortcuts": "unexpected"})
        with self.assertRaises(ShortcutError):
            add_to_vdf(malformed, "Game", str(self.exe), str(self.root))

    def test_userdata_symlink_is_rejected(self):
        outside = self.root / "outside"
        outside.mkdir()
        self.config.rmdir()
        self.user.rmdir()
        link = self.steam / "userdata"
        link.rmdir()
        self.symlink(link, outside, directory=True)
        with self.assertRaises(ShortcutError):
            self.add()
        self.assertEqual(list(outside.iterdir()), [])

    def test_symlinked_user_account_is_not_followed(self):
        outside = self.root / "outside-user"
        (outside / "config").mkdir(parents=True)
        self.config.rmdir()
        self.user.rmdir()
        self.symlink(self.user, outside, directory=True)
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


    def test_read_rejects_replaced_config_parent(self):
        outside = self.root / "outside-config"
        outside.mkdir()
        (outside / "shortcuts.vdf").write_bytes(b"outside")
        self.config.rmdir()
        self.symlink(self.config, outside, directory=True)
        with self.assertRaises(ShortcutError):
            _read_shortcuts(self.config / "shortcuts.vdf")
        self.assertEqual((outside / "shortcuts.vdf").read_bytes(), b"outside")

    def test_backup_rejects_replaced_config_parent(self):
        outside = self.root / "outside-config"
        outside.mkdir()
        (outside / "shortcuts.vdf").write_bytes(b"outside")
        self.config.rmdir()
        self.symlink(self.config, outside, directory=True)
        with self.assertRaises(ShortcutError):
            _backup_shortcuts(self.config / "shortcuts.vdf")
        self.assertEqual(sorted(p.name for p in outside.iterdir()), ["shortcuts.vdf"])

    def test_write_rejects_replaced_config_parent(self):
        outside = self.root / "outside-config"
        outside.mkdir()
        self.config.rmdir()
        self.symlink(self.config, outside, directory=True)
        with self.assertRaises(ShortcutError):
            _write_shortcuts_atomic(self.config / "shortcuts.vdf", b"new data")
        self.assertEqual(list(outside.iterdir()), [])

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
