import json
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from usagi_launcher.jsonio import load_json, save_json


class JsonFileSafety(unittest.TestCase):
    def setUp(self):
        self.root = Path(tempfile.mkdtemp())
        self.path = self.root / "settings.json"

    def symlink(self, link, target):
        try:
            link.symlink_to(target)
        except (OSError, NotImplementedError):
            self.skipTest("symlink indisponível neste ambiente")

    def test_atomic_save_and_backup_roundtrip(self):
        save_json(self.path, {"value": 1})
        save_json(self.path, {"value": 2})
        self.assertEqual(load_json(self.path, {}), {"value": 2})
        self.assertEqual(load_json(self.path.with_suffix(".json.bak"), {}), {"value": 1})

    def test_save_rejects_symlink_destination_without_touching_target(self):
        outside = self.root / "outside.json"
        outside.write_text('{"owned": true}', encoding="utf-8")
        self.symlink(self.path, outside)
        with self.assertRaises(OSError):
            save_json(self.path, {"owned": False})
        self.assertEqual(json.loads(outside.read_text(encoding="utf-8")), {"owned": True})

    def test_save_rejects_symlink_temp_without_touching_target(self):
        outside = self.root / "outside.tmp"
        outside.write_text("do not overwrite", encoding="utf-8")
        self.symlink(self.path.with_suffix(".json.tmp"), outside)
        with self.assertRaises(OSError):
            save_json(self.path, {"value": 1})
        self.assertEqual(outside.read_text(encoding="utf-8"), "do not overwrite")
        self.assertFalse(self.path.exists())

    def test_save_rejects_symlink_backup_without_touching_target(self):
        self.path.write_text('{"value": 1}', encoding="utf-8")
        outside = self.root / "outside.bak"
        outside.write_text("do not overwrite", encoding="utf-8")
        self.symlink(self.path.with_suffix(".json.bak"), outside)
        with self.assertRaises(OSError):
            save_json(self.path, {"value": 2})
        self.assertEqual(json.loads(self.path.read_text(encoding="utf-8")), {"value": 1})
        self.assertEqual(outside.read_text(encoding="utf-8"), "do not overwrite")

    def test_load_json_does_not_follow_symlink(self):
        outside = self.root / "outside.json"
        outside.write_text('{"secret": true}', encoding="utf-8")
        self.symlink(self.path, outside)
        self.assertEqual(load_json(self.path, {"safe": True}), {"safe": True})
        self.assertEqual(outside.read_text(encoding="utf-8"), '{"secret": true}')

    def test_save_refuses_preexisting_temp_file(self):
        temp = self.path.with_suffix(".json.tmp")
        temp.write_text("unrelated", encoding="utf-8")
        with self.assertRaises(FileExistsError):
            save_json(self.path, {"value": 1})
        self.assertEqual(temp.read_text(encoding="utf-8"), "unrelated")
        self.assertFalse(self.path.exists())

    def test_save_preserves_preexisting_backup_temp_file(self):
        self.path.write_text('{"value": 1}', encoding="utf-8")
        backup_temp = self.path.with_suffix(".json.bak.tmp")
        backup_temp.write_text("unrelated backup data", encoding="utf-8")
        with self.assertRaises(FileExistsError):
            save_json(self.path, {"value": 2})
        self.assertEqual(self.path.read_text(encoding="utf-8"), '{"value": 1}')
        self.assertEqual(backup_temp.read_text(encoding="utf-8"), "unrelated backup data")
        self.assertFalse(self.path.with_suffix(".json.tmp").exists())


    def test_save_rejects_symlinked_parent_before_creating_child(self):
        outside = self.root / "outside"
        outside.mkdir()
        linked = self.root / "linked"
        self.symlink(linked, outside)
        target = linked / "nested" / "settings.json"
        with self.assertRaises(OSError):
            save_json(target, {"owned": False})
        self.assertFalse((outside / "nested").exists())


if __name__ == "__main__":
    unittest.main()
