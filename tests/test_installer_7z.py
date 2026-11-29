"""Testes de segurança da extração 7z."""
import tempfile
import threading
import types
import unittest
import sys
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import py7zr

from usagi_launcher import installer
from usagi_launcher.errors import Cancelled, InstallError


class SevenZipExtraction(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.archive = self.tmp / "game.7z"
        self.source = self.tmp / "game.bin"
        self.source.write_bytes(b"game-data" * 128)

    def _archive_with(self, arcname="game.bin"):
        with py7zr.SevenZipFile(self.archive, "w") as z:
            z.write(self.source, arcname=arcname)
        return self.archive

    def test_detects_windows_reparse_points(self):
        fake_stat = types.SimpleNamespace(
            st_mode=installer.stat.S_IFDIR | 0o755,
            st_file_attributes=0x400,
        )
        with patch.object(Path, "lstat", return_value=fake_stat):
            self.assertTrue(installer._is_link_or_junction(self.tmp / "reparse-dir"))

    def test_rejects_reparse_point_before_creating_child_directory(self):
        parent = self.tmp / "reparse-parent"
        child = parent / "child"
        original = installer._is_link_or_junction

        def report_reparse(path):
            if Path(path) == parent:
                return True
            return original(Path(path))

        with patch.object(installer, "_is_link_or_junction", side_effect=report_reparse):
            with self.assertRaises(InstallError):
                installer._ensure_real_directory(child)
        self.assertFalse(child.exists())

    def test_extracts_regular_files_and_reports_completion(self):
        self._archive_with("data/game.bin")
        dest = self.tmp / "out"
        seen = []
        installer.safe_extract_7z(self.archive, dest, lambda done, total: seen.append((done, total)))
        self.assertEqual((dest / "data" / "game.bin").read_bytes(), self.source.read_bytes())
        self.assertEqual(seen[-1], (self.source.stat().st_size, self.source.stat().st_size))

    def test_rejects_declared_size_over_limit(self):
        self._archive_with()
        dest = self.tmp / "limited"
        with patch.object(installer, "MAX_UNPACKED_BYTES", 10):
            with self.assertRaises(InstallError):
                installer.safe_extract_7z(self.archive, dest)
        self.assertFalse((dest / "game.bin").exists())

    def test_maps_py7zr_runtime_bomb_error_to_install_error(self):
        bomb_error = type("DecompressionBombError", (Exception,), {})

        class FakeArchive:
            def __init__(self, *args, **kwargs):
                self.limit = kwargs.get("max_extract_size")
            def __enter__(self):
                self.assert_limit = self.limit
                return self
            def __exit__(self, *args):
                return False
            def list(self):
                return [types.SimpleNamespace(filename="game.bin", is_directory=False,
                                               is_file=True, is_symlink=False,
                                               is_junction=False, uncompressed=1)]
            def extractall(self, **kwargs):
                if self.limit != 10:
                    raise AssertionError("max_extract_size não foi aplicado")
                raise bomb_error("runtime size exceeded")

        fake = types.SimpleNamespace(SevenZipFile=FakeArchive, DecompressionBombError=bomb_error)
        with patch.dict("sys.modules", {"py7zr": fake}):
            with patch.object(installer, "MAX_UNPACKED_BYTES", 10):
                with self.assertRaises(InstallError):
                    installer.safe_extract_7z(self.archive, self.tmp / "runtime-limit")

    def test_cancelled_before_extraction(self):
        self._archive_with()
        event = threading.Event()
        event.set()
        with self.assertRaises(Cancelled):
            installer.safe_extract_7z(self.archive, self.tmp / "cancelled", cancel=event)
        self.assertFalse((self.tmp / "cancelled" / "game.bin").exists())

    def test_extracts_through_staging_before_copying_to_destination(self):
        self._archive_with("data/game.bin")
        dest = self.tmp / "staged-out"
        original_extractall = py7zr.SevenZipFile.extractall
        seen_paths = []

        def record_staging(instance, path=None):
            seen_paths.append(Path(path))
            return original_extractall(instance, path=path)

        with patch.object(py7zr.SevenZipFile, "extractall", record_staging):
            installer.safe_extract_7z(self.archive, dest)
        self.assertEqual((dest / "data" / "game.bin").read_bytes(), self.source.read_bytes())
        self.assertEqual(len(seen_paths), 1)
        self.assertNotEqual(seen_paths[0], dest)

    def test_rejects_symlink_created_in_staging_before_copy(self):
        outside = self.tmp / "outside.bin"
        outside.write_bytes(b"keep")
        dest = self.tmp / "staging-link-out"

        class FakeArchive:
            def __init__(self, *args, **kwargs):
                pass
            def __enter__(self):
                return self
            def __exit__(self, *args):
                return False
            def list(self):
                return [types.SimpleNamespace(filename="game.bin", is_directory=False,
                                               is_file=True, is_symlink=False,
                                               is_junction=False, uncompressed=4)]
            def extractall(self, path):
                (Path(path) / "game.bin").symlink_to(outside)

        fake = types.SimpleNamespace(SevenZipFile=FakeArchive)
        with patch.dict("sys.modules", {"py7zr": fake}):
            with self.assertRaises(InstallError):
                installer.safe_extract_7z(self.archive, dest)
        self.assertEqual(outside.read_bytes(), b"keep")
        self.assertFalse((dest / "game.bin").exists())

    def test_revalidates_destination_parent_before_copy(self):
        self._archive_with("nested/game.bin")
        dest = self.tmp / "race-out"
        dest.mkdir()
        outside = self.tmp / "race-outside"
        outside.mkdir()
        original = installer._ensure_real_directory
        swapped = False

        def swap_before_validation(path):
            nonlocal swapped
            path = Path(path)
            if path == dest / "nested" and not swapped:
                swapped = True
                path.symlink_to(outside, target_is_directory=True)
            return original(path)

        with patch.object(installer, "_ensure_real_directory", side_effect=swap_before_validation):
            with self.assertRaises(InstallError):
                installer.safe_extract_7z(self.archive, dest)
        self.assertFalse((outside / "game.bin").exists())

    def test_rejects_special_members(self):
        class FakeArchive:
            def __init__(self, *args, **kwargs):
                pass
            def __enter__(self):
                return self
            def __exit__(self, *args):
                return False
            def list(self):
                return [types.SimpleNamespace(filename="device", is_directory=False,
                                               is_file=False, is_symlink=False,
                                               is_junction=False, uncompressed=0)]
            def extractall(self, **kwargs):
                raise AssertionError("extractall não deveria ser chamado")

        fake = types.SimpleNamespace(SevenZipFile=FakeArchive)
        with patch.dict("sys.modules", {"py7zr": fake}):
            with self.assertRaises(InstallError):
                installer.safe_extract_7z(self.archive, self.tmp / "special")

    def test_rejects_file_directory_collisions(self):
        class FakeArchive:
            def __init__(self, *args, **kwargs):
                pass
            def __enter__(self):
                return self
            def __exit__(self, *args):
                return False
            def list(self):
                return [
                    types.SimpleNamespace(filename="data", is_directory=False,
                                           is_file=True, is_symlink=False,
                                           is_junction=False, uncompressed=1),
                    types.SimpleNamespace(filename="data/child.bin", is_directory=False,
                                           is_file=True, is_symlink=False,
                                           is_junction=False, uncompressed=1),
                ]
            def extractall(self, **kwargs):
                raise AssertionError("extractall não deveria ser chamado")

        fake = types.SimpleNamespace(SevenZipFile=FakeArchive)
        with patch.dict("sys.modules", {"py7zr": fake}):
            with self.assertRaises(InstallError):
                installer.safe_extract_7z(self.archive, self.tmp / "collision")


if __name__ == "__main__":
    unittest.main(verbosity=2)
