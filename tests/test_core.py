import struct
import hashlib
import json
import io
import os
import stat
import sys
import tempfile
import threading
import unittest
import zipfile
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from usagi_launcher import backup, catalog, installer, paths, published  # noqa: E402
from usagi_launcher.errors import Cancelled, GitHubError, InstallError, RateLimitError  # noqa: E402
from usagi_launcher.github_api import Asset, GitHubClient, Release, pick_release  # noqa: E402
from usagi_launcher.library import Library  # noqa: E402
from usagi_launcher.settings import Settings  # noqa: E402


def A(name, size=1000, digest=""):
    return Asset(name=name, size=size, url="https://example.invalid/" + name, digest=digest)


class SafeGameDeletionPaths(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.root = self.tmp / "Games" / "GameRepo"
        self.version = self.root / "v1"
        self.version.mkdir(parents=True)

    def test_accepts_exclusive_repo_root_and_direct_version(self):
        root = paths.safe_game_root(str(self.root), "owner/GameRepo", str(self.tmp / "Games"))
        self.assertEqual(root, self.root.resolve())
        self.assertEqual(paths.safe_version_folder(str(self.version), root), self.version.resolve())

    def test_rejects_root_with_wrong_repo_name(self):
        self.assertIsNone(paths.safe_game_root(str(self.root), "owner/OtherGame", str(self.tmp / "Games")))

    def test_rejects_game_root_outside_configured_install_dir(self):
        other_base = self.tmp / "Elsewhere"
        other_base.mkdir()
        self.assertIsNone(paths.safe_game_root(str(self.root), "owner/GameRepo", str(other_base)))

    def test_rejects_version_outside_game_root(self):
        outside = self.tmp / "outside"
        outside.mkdir()
        self.assertIsNone(paths.safe_version_folder(str(outside), self.root))

    def test_rejects_symlinked_game_root(self):
        link = self.tmp / "Games" / "GameRepoLink"
        try:
            link.symlink_to(self.root, target_is_directory=True)
        except (OSError, NotImplementedError):
            self.skipTest("sem suporte a symlink")
        self.assertIsNone(paths.safe_game_root(str(link), "owner/GameRepoLink", str(self.tmp / "Games")))

    def test_manual_restore_accepts_real_folder_and_rejects_symlink(self):
        manual = self.tmp / "manual-install"
        manual.mkdir()
        self.assertEqual(paths.safe_manual_restore_folder(str(manual)), manual.resolve())
        link = self.tmp / "manual-link"
        try:
            link.symlink_to(manual, target_is_directory=True)
        except (OSError, NotImplementedError):
            self.skipTest("sem suporte a symlink")
        self.assertIsNone(paths.safe_manual_restore_folder(str(link)))

    def test_manual_restore_rejects_symlinked_parent(self):
        real_parent = self.tmp / "real-parent"
        real_parent.mkdir()
        manual = real_parent / "Game"
        manual.mkdir()
        parent_link = self.tmp / "parent-link"
        try:
            parent_link.symlink_to(real_parent, target_is_directory=True)
        except (OSError, NotImplementedError):
            self.skipTest("sem suporte a symlink")
        self.assertIsNone(paths.safe_manual_restore_folder(str(parent_link / "Game")))

    def test_rejects_windows_reparse_points_in_guarded_paths(self):
        target = self.root
        real_lstat = Path.lstat

        def fake_lstat(path, *args, **kwargs):
            if Path(path) == target:
                return mock.Mock(st_mode=stat.S_IFDIR, st_file_attributes=0x400)
            return real_lstat(path, *args, **kwargs)

        with mock.patch.object(Path, "lstat", fake_lstat):
            self.assertTrue(paths._is_link_or_junction(target))
            self.assertIsNone(paths.safe_game_root(
                str(target), "owner/GameRepo", str(self.tmp / "Games")))
            self.assertFalse(backup._safe_backup_dir(target))

    def test_rejects_windows_reparse_point_manual_restore_target(self):
        manual = self.tmp / "manual-reparse"
        manual.mkdir()
        real_lstat = Path.lstat

        def fake_lstat(path, *args, **kwargs):
            if Path(path) == manual:
                return mock.Mock(st_mode=stat.S_IFDIR, st_file_attributes=0x400)
            return real_lstat(path, *args, **kwargs)

        with mock.patch.object(Path, "lstat", fake_lstat):
            self.assertIsNone(paths.safe_manual_restore_folder(str(manual)))

    def test_manual_restore_validates_executable_is_inside_folder(self):
        manual = self.tmp / "manual-exe"
        manual.mkdir()
        exe = manual / "game.exe"
        exe.write_bytes(b"MZ")
        outside = self.tmp / "outside.exe"
        outside.write_bytes(b"MZ")
        self.assertEqual(paths.safe_manual_restore_folder(str(manual), str(exe)), manual.resolve())
        self.assertIsNone(paths.safe_manual_restore_folder(str(manual), str(outside)))


class AssetPicking(unittest.TestCase):
    def test_prefers_windows_zip(self):
        assets = [A("Game-Linux-X64.zip"), A("Game-Windows.zip"), A("Game-macOS.dmg"),
                  A("Game-Source.zip"), A("Game-Windows-arm64.zip")]
        self.assertEqual(installer.pick_asset(assets).name, "Game-Windows.zip")

    def test_no_windows_package(self):
        self.assertIsNone(installer.pick_asset([A("a-linux.tar.gz"), A("b.AppImage"), A("notes.txt")]))

    def test_unlabeled_zip_is_acceptable(self):
        self.assertEqual(installer.pick_asset([A("Zelda64Recompiled.zip")]).name, "Zelda64Recompiled.zip")

    def test_hint_wins(self):
        assets = [A("Game-Windows.zip"), A("Game-Windows-Portable.zip")]
        self.assertEqual(installer.pick_asset(assets, "portable").name, "Game-Windows-Portable.zip")

    def test_darwin_is_not_windows(self):
        self.assertIsNone(installer.pick_asset([A("game-darwin.zip")]))


class ReleasePicking(unittest.TestCase):
    def test_stable_over_prerelease(self):
        data = [{"tag_name": "v2-beta", "prerelease": True}, {"tag_name": "v1", "prerelease": False}]
        self.assertEqual(pick_release(data).tag, "v1")

    def test_falls_back_to_prerelease(self):
        data = [{"tag_name": "v2-beta", "prerelease": True}, {"tag_name": "d", "draft": True}]
        self.assertEqual(pick_release(data, True).tag, "v2-beta")
        self.assertIsNone(pick_release(data, False))

    def test_empty(self):
        self.assertIsNone(pick_release([]))


class Extraction(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())

    def _zip(self, members: dict[str, bytes]) -> Path:
        p = self.tmp / "a.zip"
        with zipfile.ZipFile(p, "w") as z:
            for n, data in members.items():
                z.writestr(n, data)
        return p

    def test_extracts(self):
        z = self._zip({"Game/Game.exe": b"MZ", "Game/data/x.bin": b"1"})
        out = self.tmp / "out"
        installer.safe_extract_zip(z, out)
        self.assertTrue((out / "Game" / "Game.exe").is_file())

    def test_zip_slip_blocked(self):
        z = self._zip({"../evil.txt": b"x"})
        with self.assertRaises(InstallError):
            installer.safe_extract_zip(z, self.tmp / "out2")
        self.assertFalse((self.tmp / "evil.txt").exists())

    def test_absolute_path_blocked(self):
        z = self._zip({"/etc/evil": b"x"})
        with self.assertRaises(InstallError):
            installer.safe_extract_zip(z, self.tmp / "out3")

    def test_rejects_windows_device_names_and_ambiguous_components(self):
        names = [
            "CON", "NUL.txt", "PRN.log", "AUX", "CONIN$", "CONOUT$", "CLOCK$",
            "COM1", "LPT9", "COM¹", "LPT³", "trailing.", "trailing ",
            "bad?.txt", "bad\x01.txt",
        ]
        for index, name in enumerate(names):
            with self.subTest(name=name):
                z = self._zip({name: b"x"})
                with self.assertRaises(InstallError):
                    installer.safe_extract_zip(z, self.tmp / f"unsafe-{index}")
                self.assertFalse((self.tmp / f"unsafe-{index}" / name).exists())

    def test_cancel(self):
        z = self._zip({"a.bin": b"x" * 10})
        ev = threading.Event()
        ev.set()
        with self.assertRaises(Cancelled):
            installer.safe_extract_zip(z, self.tmp / "out4", cancel=ev)

    def test_rejects_parent_segments_even_when_normalized_inside(self):
        z = self._zip({"folder/../safe.txt": b"x"})
        with self.assertRaises(InstallError):
            installer.safe_extract_zip(z, self.tmp / "out-traversal")

    def test_rejects_backslash_traversal(self):
        z = self._zip({"..\\\\escape.txt": b"x"})
        with self.assertRaises(InstallError):
            installer.safe_extract_zip(z, self.tmp / "out-backslash")
        self.assertFalse((self.tmp / "escape.txt").exists())

    def test_revalidates_parent_created_during_extraction(self):
        z = self._zip({"nested/created.txt": b"payload"})
        out = self.tmp / "out-race"
        out.mkdir()
        outside = self.tmp / "outside-race"
        outside.mkdir()
        original = installer._ensure_real_directory
        swapped = False

        def swap_before_validation(path):
            nonlocal swapped
            path = Path(path)
            if path == out / "nested" and not swapped:
                swapped = True
                path.symlink_to(outside, target_is_directory=True)
            return original(path)

        with mock.patch.object(installer, "_ensure_real_directory", side_effect=swap_before_validation):
            with self.assertRaises(InstallError):
                installer.safe_extract_zip(z, out)
        self.assertFalse((outside / "created.txt").exists())

    def test_rejects_existing_symlink_in_destination(self):
        out = self.tmp / "out-link"
        out.mkdir()
        outside = self.tmp / "outside"
        outside.mkdir()
        try:
            (out / "pivot").symlink_to(outside, target_is_directory=True)
        except (OSError, NotImplementedError):
            self.skipTest("sem suporte a symlink")
        z = self._zip({"pivot/created.txt": b"x"})
        with self.assertRaises(InstallError):
            installer.safe_extract_zip(z, out)
        self.assertFalse((outside / "created.txt").exists())

    def test_rejects_symlink_as_extraction_root(self):
        real = self.tmp / "real-root"
        real.mkdir()
        link = self.tmp / "linked-root"
        try:
            link.symlink_to(real, target_is_directory=True)
        except (OSError, NotImplementedError):
            self.skipTest("sem suporte a symlink")
        z = self._zip({"created.txt": b"x"})
        with self.assertRaises(InstallError):
            installer.safe_extract_zip(z, link)
        self.assertFalse((real / "created.txt").exists())

    def test_rejects_symlinked_parent_of_extraction_root(self):
        real = self.tmp / "real-parent"
        real.mkdir()
        link = self.tmp / "linked-parent"
        try:
            link.symlink_to(real, target_is_directory=True)
        except (OSError, NotImplementedError):
            self.skipTest("sem suporte a symlink")
        z = self._zip({"created.txt": b"x"})
        with self.assertRaises(InstallError):
            installer.safe_extract_zip(z, link / "out")
        self.assertFalse((real / "out").exists())

    def test_exe_extraction_does_not_overwrite_existing_target(self):
        source = self.tmp / "Game.exe"
        source.write_bytes(b"new")
        dest = self.tmp / "exe-out"
        dest.mkdir()
        (dest / "Game.exe").write_bytes(b"existing")
        with self.assertRaises(FileExistsError):
            installer.extract(source, dest)
        self.assertEqual((dest / "Game.exe").read_bytes(), b"existing")

    def test_rejects_zip_symlink_member(self):
        z = self.tmp / "link.zip"
        with zipfile.ZipFile(z, "w") as archive:
            info = zipfile.ZipInfo("link")
            info.create_system = 3
            info.external_attr = (0o120777 << 16)
            archive.writestr(info, "outside")
        with self.assertRaises(InstallError):
            installer.safe_extract_zip(z, self.tmp / "out-zip-link")

    def test_rejects_too_many_entries(self):
        from unittest.mock import patch
        z = self._zip({"a": b"x", "b": b"y"})
        with patch("usagi_launcher.installer.MAX_ARCHIVE_ENTRIES", 1):
            with self.assertRaises(InstallError):
                installer.safe_extract_zip(z, self.tmp / "out-count")

    def test_rejects_declared_unpacked_size_before_writing(self):
        from unittest.mock import patch
        z = self._zip({"large.bin": b"x" * 16})
        with patch("usagi_launcher.installer.MAX_UNPACKED_BYTES", 10):
            with self.assertRaises(InstallError):
                installer.safe_extract_zip(z, self.tmp / "out-size")
        self.assertFalse((self.tmp / "out-size" / "large.bin").exists())

    def test_rejects_duplicate_paths(self):
        z = self.tmp / "duplicate.zip"
        with zipfile.ZipFile(z, "w") as archive:
            archive.writestr("same.txt", b"one")
            archive.writestr("same.txt", b"two")
        with self.assertRaises(InstallError):
            installer.safe_extract_zip(z, self.tmp / "out-duplicate")

    def test_7z_preflights_paths_and_limits_before_extracting(self):
        from types import SimpleNamespace
        from unittest.mock import patch

        class Fake7z:
            def __init__(self, *args, **kwargs):
                self.extracted = False
            def __enter__(self): return self
            def __exit__(self, *args): return False
            def list(self):
                return [SimpleNamespace(filename="../outside.txt", uncompressed=1,
                                         is_symlink=False, is_junction=False)]
            def extractall(self, path):
                self.extracted = True

        fake = SimpleNamespace(SevenZipFile=Fake7z)
        archive = self.tmp / "malicious.7z"
        archive.write_bytes(b"fake")
        with patch.dict("sys.modules", {"py7zr": fake}):
            with self.assertRaises(InstallError):
                installer.safe_extract_7z(archive, self.tmp / "out-7z")

    def test_find_exe_ignores_helpers(self):
        d = self.tmp / "g"
        (d / "bin").mkdir(parents=True)
        (d / "unins000.exe").write_bytes(b"x" * 5000)
        (d / "vc_redist.x64.exe").write_bytes(b"x" * 9000)
        (d / "bin" / "Banjo.exe").write_bytes(b"x")
        (d / "Launcher.exe").write_bytes(b"x")
        found = installer.find_executables(d, "Banjo Recomp")
        self.assertEqual(found[0].name, "Banjo.exe")
        self.assertNotIn("unins000.exe", [p.name for p in found])

    def test_unique_dir(self):
        d = self.tmp / "v1"
        d.mkdir()
        (d / "f").write_text("x")
        self.assertEqual(installer.unique_dir(d).name, "v1_2")


class FakeClient(GitHubClient):
    """Cliente que serve um zip em vez de baixar da rede."""

    def __init__(self, payload: bytes):
        super().__init__("")
        self.payload = payload

    def download(self, url, dest, progress=None, cancel=None, expected_size=0):
        Path(dest).parent.mkdir(parents=True, exist_ok=True)
        Path(dest).write_bytes(self.payload)
        if progress:
            progress(len(self.payload), len(self.payload))
        return Path(dest)


class InstallFlow(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w") as z:
            z.writestr("Game/Game.exe", b"MZ")
        self.payload = buf.getvalue()
        self.rel = Release("v1.0.0", "v1", "2026-01-01T00:00:00Z", False, "u", "")

    def _asset(self, digest=""):
        return A("Game-Windows.zip", len(self.payload), digest)

    def test_install_with_valid_digest(self):
        d = "sha256:" + hashlib.sha256(self.payload).hexdigest()
        res = installer.install(FakeClient(self.payload), self.rel, self._asset(d), "My: Game?",
                                self.tmp / "games", self.tmp / "dl")
        self.assertEqual(res.exe.name, "Game.exe")
        self.assertEqual(res.folder.name, "v1.0.0")
        self.assertEqual(res.root.name, "My_ Game_")
        self.assertFalse(any((self.tmp / "dl").iterdir()))  # zip removido

    def test_bad_digest_aborts_and_cleans(self):
        with self.assertRaises(InstallError):
            installer.install(FakeClient(self.payload), self.rel, self._asset("sha256:" + "0" * 64),
                              "Game", self.tmp / "games", self.tmp / "dl")
        self.assertFalse((self.tmp / "games" / "Game" / "v1.0.0").exists())
        self.assertFalse(any((self.tmp / "dl").iterdir()))

    def test_install_rejects_symlinked_install_root_before_creating_version(self):
        outside = self.tmp / "outside"
        outside.mkdir()
        sentinel = outside / "preserve.txt"
        sentinel.write_text("não apagar", encoding="utf-8")
        linked_root = self.tmp / "linked-games"
        try:
            linked_root.symlink_to(outside, target_is_directory=True)
        except (OSError, NotImplementedError):
            self.skipTest("Criação de symlink não disponível neste ambiente")

        with self.assertRaises(InstallError):
            installer.install(FakeClient(self.payload), self.rel, self._asset(),
                              "Game", linked_root, self.tmp / "dl")

        self.assertEqual(sentinel.read_text(encoding="utf-8"), "não apagar")
        self.assertFalse((outside / "Game" / "v1.0.0").exists())
        self.assertFalse(any((self.tmp / "dl").iterdir()))

    def test_repair_preserves_preexisting_reparo_directory(self):
        folder = self.tmp / "games" / "Game" / "v1.0.0"
        folder.mkdir(parents=True)
        old_staging = folder.with_name(folder.name + ".reparo")
        old_staging.mkdir()
        sentinel = old_staging / "keep.txt"
        sentinel.write_text("não apagar", encoding="utf-8")

        repaired = installer.repair(
            FakeClient(self.payload), self.rel, self._asset(), folder, self.tmp / "dl"
        )

        self.assertEqual(repaired, 1)
        self.assertEqual(sentinel.read_text(encoding="utf-8"), "não apagar")
        self.assertEqual((folder / "Game" / "Game.exe").read_bytes(), b"MZ")
        self.assertEqual(list(folder.parent.glob(f".{folder.name}.reparo-*")), [])


class CatalogTests(unittest.TestCase):
    def test_parse_repo(self):
        for text, want in [("Mr-Wiseguy/Zelda64Recomp", "Mr-Wiseguy/Zelda64Recomp"),
                           ("https://github.com/BanjoRecomp/BanjoRecomp/releases", "BanjoRecomp/BanjoRecomp"),
                           ("github.com/a/b.git", "a/b"),
                           ("git@github.com:a/b.git", "a/b"),
                           ("https://evil.example/?next=github.com/a/b", None),
                           ("https://evil.example/gitlab.com/a/b", None),
                           ("https://github.com.evil.example/a/b", None),
                           ("http://github.com/a/b", None),
                           ("https://user@github.com/a/b", None),
                           ("só-texto", None), ("", None), ("a/", None)]:
            self.assertEqual(catalog.parse_repo(text), want, text)

    def test_platform_guess(self):
        self.assertEqual(catalog.guess_platform("Recompilation of an N64 game"), "N64")
        self.assertEqual(catalog.guess_platform("Xbox 360 static recompilation"), "Xbox 360")\n        self.assertEqual(catalog.guess_platform("Xbox Series X native port"), "Xbox Series X/S")\n        self.assertEqual(catalog.guess_platform("Xbox Series S game"), "Xbox Series X/S")
        self.assertEqual(catalog.guess_platform("Wii port"), "Wii")
        self.assertEqual(catalog.guess_platform("algo"), "Outros")
        self.assertEqual(catalog.guess_platform("PS4 native port"), "PS4")
        self.assertEqual(catalog.guess_platform("PSP static recomp"), "PSP")
        self.assertEqual(catalog.guess_platform("Dreamcast port"), "Dreamcast")
        self.assertEqual(catalog.guess_platform("SNES port"), "SNES")
        self.assertEqual(catalog.guess_platform("NES recomp"), "NES")

    def test_bundled_catalog_valid(self):
        items = catalog.load_bundled()
        self.assertGreater(len(items), 70)
        keys = [e.key for e in items]
        self.assertEqual(len(keys), len(set(keys)), "repos duplicados")
        for e in items:
            self.assertIn(e.platform, catalog.PLATFORMS, e.repo)
            self.assertTrue(e.description, e.repo)

    def test_tool_filter(self):
        self.assertTrue(catalog.is_tool_repo("N64Recomp", "Tool to statically recompile N64 games"))
        self.assertTrue(catalog.is_tool_repo("XenonRecomp", ""))
        self.assertFalse(catalog.is_tool_repo("BanjoRecomp", "Banjo-Kazooie recompiled for PC"))

    def test_bundled_catalog_is_valid(self):
        games = catalog.load_bundled()
        self.assertGreaterEqual(len(games), 10)
        self.assertEqual(len({g.key for g in games}), len(games))
        for g in games:
            self.assertEqual(catalog.parse_repo(g.repo), g.repo)

    def test_merge_priority_and_hidden(self):
        u = [catalog.Entry("a/b", name="Meu", source="user")]
        b = [catalog.Entry("A/B", name="Cat", source="catalog"), catalog.Entry("c/d", source="catalog")]
        d = [catalog.Entry("a/b", source="discovered"), catalog.Entry("x/y", source="discovered"),
             catalog.Entry("z/w", source="discovered")]
        out = {e.key: e for e in catalog.merge(u, b, d, hidden={"z/w"})}
        self.assertEqual(set(out), {"a/b", "c/d", "x/y"})
        self.assertEqual(out["a/b"].name, "Meu")

    def test_discover_filters(self):
        class C:
            def search_repos(self, topic, stars):
                return [
                    {"full_name": "o/GameRecomp", "name": "GameRecomp", "description": "Mario 64 N64 recomp",
                     "stargazers_count": 50, "topics": ["recomp"]},
                    {"full_name": "o/N64Recomp", "name": "N64Recomp", "description": "Tool", "stargazers_count": 900},
                    {"full_name": "o/old", "name": "old", "archived": True},
                    {"full_name": "o/fork", "name": "fork", "fork": True},
                    {"full_name": "o/GameRecomp", "name": "GameRecomp"},
                ]
        items, err = catalog.discover(C(), ["recomp", "recompiled"], 5)
        self.assertIsNone(err)
        self.assertEqual([e.repo for e in items], ["o/GameRecomp"])
        self.assertEqual(items[0].platform, "N64")

    def test_discover_rate_limit_keeps_partial(self):
        class C:
            n = 0
            def search_repos(self, topic, stars):
                C.n += 1
                if C.n == 2:
                    raise RateLimitError(0)
                return [{"full_name": "o/AGame", "name": "AGame", "description": "recomp", "stargazers_count": 1}]
        items, err = catalog.discover(C(), ["a", "b", "c"], 0)
        self.assertEqual(len(items), 1)
        self.assertIsInstance(err, RateLimitError)


class Storage(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        paths.set_data_dir(self.tmp)

    def tearDown(self):
        paths.set_data_dir(None)

    def test_library_roundtrip_and_versions(self):
        lib = Library(self.tmp / "lib.json")
        lib.record_install("a/B", "B", "v1", "/g/B/v1", "/g/B/v1/b.exe", "/g/B")
        lib.record_install("a/b", "B", "v2", "/g/B/v2", "/g/B/v2/b.exe", "/g/B")
        again = Library(self.tmp / "lib.json")
        rec = again.get("A/B")
        self.assertEqual(rec["version"], "v2")
        self.assertEqual(len(rec["versions"]), 2)
        self.assertEqual(again.drop_old_versions("a/b"), ["/g/B/v1"])
        self.assertEqual(len(again.get("a/b")["versions"]), 1)

    def test_drop_only_successfully_deleted_old_versions(self):
        lib = Library(self.tmp / "partial.json")
        lib.record_install("a/b", "B", "v1", "/g/B/v1", None, "/g/B")
        lib.record_install("a/b", "B", "v2", "/g/B/v2", None, "/g/B")
        lib.record_install("a/b", "B", "v3", "/g/B/v3", None, "/g/B")
        self.assertEqual(lib.drop_old_versions("a/b", ["/g/B/v1"]), ["/g/B/v1"])
        rec = Library(self.tmp / "partial.json").get("a/b")
        self.assertEqual({v["version"] for v in rec["versions"]}, {"v2", "v3"})
        self.assertEqual(rec["version"], "v3")

    def test_corrupt_file_falls_back_to_backup(self):
        lib = Library(self.tmp / "lib.json")
        lib.record_install("a/b", "B", "v1", "/f", None, "/r")
        lib.record_install("a/b", "B", "v2", "/f2", None, "/r")  # cria .bak com v1
        (self.tmp / "lib.json").write_text("{corrompido", encoding="utf-8")
        self.assertEqual(Library(self.tmp / "lib.json").get("a/b")["version"], "v1")

    def test_settings_lists(self):
        s = Settings(self.tmp / "s.json")
        self.assertTrue(s.toggle("favorites", "a/b"))
        self.assertFalse(s.toggle("favorites", "a/b"))
        s.add_to("hidden", "x/y")
        s.add_to("hidden", "x/y")
        s.save()
        s2 = Settings(self.tmp / "s.json")
        self.assertEqual(s2.get("hidden"), ["x/y"])
        self.assertTrue(s2.get("include_prereleases"))

    def test_user_catalog_roundtrip(self):
        catalog.save_user([catalog.Entry("o/r", name="X", platform="N64")])
        self.assertEqual(catalog.load_user()[0].name, "X")


class FakeResp:
    def __init__(self, status=200, data=None, headers=None, text=""):
        self.status_code, self._data, self.headers, self.text = status, data, headers or {}, text
        self.closed = False
        self.ok = 200 <= status < 300

    def json(self):
        return self._data

    def iter_content(self, chunk_size):
        if self._data is not None:
            raw = json.dumps(self._data).encode("utf-8")
            for offset in range(0, len(raw), chunk_size):
                yield raw[offset:offset + chunk_size]
        elif self.text:
            raw = self.text.encode("utf-8")
            for offset in range(0, len(raw), chunk_size):
                yield raw[offset:offset + chunk_size]

    def close(self):
        self.closed = True


class ApiCache(unittest.TestCase):
    def test_etag_304_reuses_cache(self):
        sess = mock.Mock()
        sess.headers = {}
        sess.get.side_effect = [
            FakeResp(200, [{"tag_name": "v1"}], {"ETag": 'W/"1"', "X-RateLimit-Remaining": "50"}),
            FakeResp(304, None, {"X-RateLimit-Remaining": "50"}),
        ]
        c = GitHubClient("tok", session=sess)
        self.assertEqual(c.latest_release("o/r").tag, "v1")
        self.assertEqual(c.latest_release("o/r").tag, "v1")
        self.assertEqual(sess.get.call_args_list[1].kwargs["headers"]["If-None-Match"], 'W/"1"')
        self.assertEqual(c.rate_remaining, 50)
        self.assertEqual(sess.headers["Authorization"], "Bearer tok")

    def test_api_response_is_bounded_and_closed(self):
        class HugeResponse(FakeResp):
            def iter_content(self, _size):
                yield b"x" * (5 * 1024 * 1024 + 1)
        sess = mock.Mock()
        sess.headers = {}
        response = HugeResponse(200, {})
        sess.get.return_value = response
        with self.assertRaises(GitHubError):
            GitHubClient("", session=sess).repo_info("o/r")
        self.assertTrue(response.closed)
        self.assertTrue(sess.get.call_args.kwargs["stream"])
        self.assertFalse(sess.get.call_args.kwargs["allow_redirects"])

    def test_api_redirect_is_not_followed_and_response_closed(self):
        sess = mock.Mock()
        sess.headers = {}
        response = FakeResp(302, None, {"Location": "https://evil.example/"})
        sess.get.return_value = response
        with self.assertRaises(GitHubError):
            GitHubClient("", session=sess).repo_info("o/r")
        self.assertTrue(response.closed)
        self.assertFalse(sess.get.call_args.kwargs["allow_redirects"])

    def test_rate_limit_without_cache_raises(self):
        sess = mock.Mock()
        sess.headers = {}
        sess.get.return_value = FakeResp(403, None, {"X-RateLimit-Remaining": "0", "X-RateLimit-Reset": "99"})
        with self.assertRaises(RateLimitError):
            GitHubClient("", session=sess).repo_info("o/r")

    def test_rate_limit_with_cache_serves_stale(self):
        sess = mock.Mock()
        sess.headers = {}
        sess.get.side_effect = [FakeResp(200, {"a": 1}, {"ETag": "x"}),
                                FakeResp(403, None, {"X-RateLimit-Remaining": "0"})]
        c = GitHubClient("", session=sess)
        c.repo_info("o/r")
        self.assertEqual(c.repo_info("o/r"), {"a": 1})


class DownloadResponse:
    def __init__(self, status=200, headers=None, chunks=()):
        self.status_code = status
        self.headers = headers or {}
        self.ok = 200 <= status < 300
        self.chunks = chunks
        self.closed = False

    def __enter__(self):
        return self

    def __exit__(self, *_):
        self.close()

    def close(self):
        self.closed = True

    def iter_content(self, _size):
        yield from self.chunks


class SecureDownloads(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.session = mock.Mock()
        self.session.headers = {}
        dns = mock.patch(
            "usagi_launcher.github_api.socket.getaddrinfo",
            return_value=[(2, 1, 6, "", ("93.184.216.34", 443))],
        )
        dns.start()
        self.addCleanup(dns.stop)
        self.client = GitHubClient("secret-token", session=self.session)

    def test_rejects_non_https_and_local_targets_before_request(self):
        for url in ("http://example.com/file.zip", "https://user:pass@example.com/a",
                    "https://127.0.0.1/file", "https://[::1]/file",
                    "https://localhost/file", "https://example.com:8443/file"):
            with self.subTest(url=url), self.assertRaises(GitHubError):
                self.client.download(url, self.tmp / "out.zip")
        self.session.get.assert_not_called()

    def test_rejects_domain_resolving_to_private_ip(self):
        with mock.patch(
            "usagi_launcher.github_api.socket.getaddrinfo",
            return_value=[(2, 1, 6, "", ("10.0.0.8", 443))],
        ):
            with self.assertRaises(GitHubError):
                self.client.download("https://cdn.example.net/file", self.tmp / "out.zip")
        self.session.get.assert_not_called()

    def test_rejects_domain_with_mixed_public_and_private_dns_answers(self):
        with mock.patch(
            "usagi_launcher.github_api.socket.getaddrinfo",
            return_value=[
                (2, 1, 6, "", ("93.184.216.34", 443)),
                (2, 1, 6, "", ("192.168.1.10", 443)),
            ],
        ):
            with self.assertRaises(GitHubError):
                self.client.download("https://cdn.example.net/file", self.tmp / "out.zip")
        self.session.get.assert_not_called()

    def test_rejects_https_to_http_redirect_and_cleans_partial(self):
        self.session.get.return_value = DownloadResponse(
            302, {"Location": "http://example.com/payload"})
        dest = self.tmp / "out.zip"
        with self.assertRaises(GitHubError):
            self.client.download("https://github.com/example/file", dest)
        self.assertFalse(dest.exists())
        self.assertFalse((self.tmp / "out.zip.part").exists())
        self.assertTrue(self.session.get.return_value.closed)

    def test_external_redirect_does_not_receive_github_token(self):
        self.session.get.side_effect = [
            DownloadResponse(302, {"Location": "https://cdn.example.net/file"}),
            DownloadResponse(200, {"Content-Length": "4"}, [b"data"]),
        ]
        dest = self.tmp / "out.zip"
        self.client.download("https://github.com/example/file", dest, expected_size=4)
        self.assertEqual(dest.read_bytes(), b"data")
        self.assertEqual(self.session.get.call_args_list[1].kwargs["headers"]["Authorization"], None)
        self.assertFalse(self.session.get.call_args_list[0].kwargs["allow_redirects"])

    def test_download_does_not_follow_precreated_part_symlink(self):
        sentinel = self.tmp / "sentinel.txt"
        sentinel.write_bytes(b"keep this file")
        part_link = self.tmp / "out.zip.part"
        try:
            part_link.symlink_to(sentinel)
        except (OSError, NotImplementedError):
            self.skipTest("sem suporte a symlink")
        self.session.get.return_value = DownloadResponse(
            200, {"Content-Length": "4"}, [b"data"])
        dest = self.tmp / "out.zip"
        self.client.download("https://cdn.example.net/file", dest, expected_size=4)
        self.assertEqual(dest.read_bytes(), b"data")
        self.assertEqual(sentinel.read_bytes(), b"keep this file")
        self.assertTrue(part_link.is_symlink())

    def test_rejects_incomplete_download(self):
        self.session.get.return_value = DownloadResponse(
            200, {"Content-Length": "5"}, [b"four"])
        dest = self.tmp / "out.zip"
        with self.assertRaises(GitHubError):
            self.client.download("https://cdn.example.net/file", dest)
        self.assertFalse(dest.exists())
        self.assertFalse((self.tmp / "out.zip.part").exists())

    def test_rejects_content_length_different_from_release_asset_size(self):
        self.session.get.return_value = DownloadResponse(
            200, {"Content-Length": "4"}, [b"data"])
        dest = self.tmp / "wrong-size.zip"
        with self.assertRaises(GitHubError):
            self.client.download("https://cdn.example.net/file", dest, expected_size=5)
        self.assertFalse(dest.exists())
        self.assertEqual(list(self.tmp.glob(".wrong-size.zip.*.part")), [])


    def test_rejects_symlinked_download_parent_before_network_or_directory_creation(self):
        outside = self.tmp / "outside"
        outside.mkdir()
        linked = self.tmp / "linked"
        try:
            linked.symlink_to(outside, target_is_directory=True)
        except (OSError, NotImplementedError):
            self.skipTest("sem suporte a symlink")
        dest = linked / "nested" / "out.zip"
        with self.assertRaises(GitHubError):
            self.client.download("https://cdn.example.net/file", dest)
        self.session.get.assert_not_called()
        self.assertFalse((outside / "nested").exists())

    def test_rejects_symlinked_download_destination_before_network(self):
        sentinel = self.tmp / "sentinel.txt"
        sentinel.write_bytes(b"keep this file")
        dest = self.tmp / "out.zip"
        try:
            dest.symlink_to(sentinel)
        except (OSError, NotImplementedError):
            self.skipTest("sem suporte a symlink")
        with self.assertRaises(GitHubError):
            self.client.download("https://cdn.example.net/file", dest)
        self.session.get.assert_not_called()
        self.assertEqual(sentinel.read_bytes(), b"keep this file")


class Launch(unittest.TestCase):
    @unittest.skipIf(os.name == "nt", "script de shell")
    def test_launch_runs_in_game_folder(self):
        from usagi_launcher import launcher
        tmp = Path(tempfile.mkdtemp())
        script = tmp / "run.sh"
        script.write_text("#!/bin/sh\npwd > out.txt\necho \"$1\" >> out.txt\n")
        script.chmod(script.stat().st_mode | stat.S_IEXEC)
        proc = launcher.launch(script, "--play")
        proc.wait(5)
        lines = (tmp / "out.txt").read_text().split()
        self.assertEqual(Path(lines[0]).resolve(), tmp.resolve())
        self.assertEqual(lines[1], "--play")


if __name__ == "__main__":
    unittest.main(verbosity=2)


class RemoteCatalogDownloads(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.session = mock.Mock()
        self.session.headers = {}
        self.dns = mock.patch(
            "usagi_launcher.github_api.socket.getaddrinfo",
            return_value=[(2, 1, 6, "", ("93.184.216.34", 443))],
        )
        self.dns.start()
        self.addCleanup(self.dns.stop)
        self.remote = published.RemoteCatalog(self.tmp / "catalog-cache.json", session=self.session)

    def test_rejects_redirect_to_private_address(self):
        response = DownloadResponse(302, {"Location": "https://127.0.0.1/private/catalog.json"})
        self.session.get.return_value = response
        entries, message = self.remote.refresh()
        self.assertIsNone(entries)
        self.assertIn("recusado", message)
        self.session.get.assert_called_once()
        self.assertTrue(response.closed)

    def test_rejects_catalog_larger_than_limit_while_streaming(self):
        response = DownloadResponse(200, {}, [b"x" * published.MAX_BYTES, b"x"])
        self.session.get.return_value = response
        entries, message = self.remote.refresh()
        self.assertIsNone(entries)
        self.assertIn("grande demais", message)
        self.assertTrue(response.closed)

    def test_follows_valid_https_redirect_and_caches_catalog(self):
        payload = b'{"schema":1,"updated":"2026-11-29","games":[]}'
        first = DownloadResponse(302, {"Location": "https://cdn.example.net/catalog.json"})
        second = DownloadResponse(200, {"ETag": '"catalog-v1"'}, [payload])
        self.session.get.side_effect = [first, second]
        entries, message = self.remote.refresh()
        self.assertEqual(entries, [])
        self.assertIn("0 jogos", message)
        self.assertTrue(first.closed)
        self.assertTrue(second.closed)
        self.assertEqual(self.session.get.call_count, 2)
        for call in self.session.get.call_args_list:
            self.assertFalse(call.kwargs.get("allow_redirects", True))
            self.assertTrue(call.kwargs.get("stream"))
        cached = published.load_json(self.tmp / "catalog-cache.json", {})
        self.assertEqual(cached.get("etag"), '"catalog-v1"')



class BackupRestoreArchiveErrors(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.archive = self.tmp / "backup.zip"
        with zipfile.ZipFile(self.archive, "w") as z:
            z.writestr("saves/save.dat", b"save-data")
        self.target = self.tmp / "restored"

    def test_encrypted_archive_error_is_reported_as_backup_error(self):
        with mock.patch.object(backup.zipfile.ZipFile, "open", side_effect=RuntimeError("password required")):
            with self.assertRaises(backup.BackupError):
                backup.restore(self.archive, self.target)

    def test_unsupported_compression_is_reported_as_backup_error(self):
        with mock.patch.object(backup.zipfile.ZipFile, "open", side_effect=NotImplementedError("compression")):
            with self.assertRaises(backup.BackupError):
                backup.restore(self.archive, self.target)

    def test_truncated_archive_stream_is_reported_as_backup_error(self):
        with mock.patch.object(backup.zipfile.ZipFile, "open", side_effect=EOFError("truncated stream")):
            with self.assertRaises(backup.BackupError):
                backup.restore(self.archive, self.target)


class BackupRestoreDestinationRevalidation(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.archive = self.tmp / "backup.zip"
        with zipfile.ZipFile(self.archive, "w") as z:
            z.writestr("saves/save.dat", b"save-data")
        self.target = self.tmp / "restored"

    def test_changed_destination_is_rejected_before_replace_and_temp_is_removed(self):
        with mock.patch.object(backup, "_restore_destination_safe", side_effect=[True, False]):
            with mock.patch.object(backup.os, "replace") as replace:
                with self.assertRaises(backup.BackupError):
                    backup.restore(self.archive, self.target)
        replace.assert_not_called()
        self.assertEqual(list(self.target.rglob(".usagi-restore-*.tmp")), [])
        self.assertFalse((self.target / "saves" / "save.dat").exists())



class BackupRestoreWindowsPathValidation(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.archive = self.tmp / "backup.zip"
        self.target = self.tmp / "restored"

    def _restore_names(self, names):
        with zipfile.ZipFile(self.archive, "w") as z:
            for name in names:
                z.writestr(name, b"payload")
        return backup.restore(self.archive, self.target)

    def test_skips_windows_reserved_names_and_trailing_dot_or_space(self):
        names = ["saves/CON", "saves/NUL.txt", "saves/COM1.log",
                 "saves/trailing.", "saves/trailing ", "saves/valid.sav"]
        self.assertEqual(self._restore_names(names), 1)
        self.assertEqual((self.target / "saves" / "valid.sav").read_bytes(), b"payload")

    def test_skips_windows_invalid_characters_and_control_chars(self):
        names = ["saves/bad<name>.sav", "saves/bad|name.sav",
                 "saves/bad\x01name.sav", "saves/good.sav"]
        self.assertEqual(self._restore_names(names), 1)
        self.assertTrue((self.target / "saves" / "good.sav").is_file())

    def test_rejects_file_directory_path_conflicts(self):
        with zipfile.ZipFile(self.archive, "w") as z:
            z.writestr("saves", b"file")
            z.writestr("saves/game.dat", b"nested")
        with self.assertRaises(backup.BackupError):
            backup.restore(self.archive, self.target)

    def test_rejects_case_insensitive_file_directory_conflicts(self):
        with zipfile.ZipFile(self.archive, "w") as z:
            z.writestr("Saves/Game.dat", b"nested")
            z.writestr("saves", b"file")
        with self.assertRaises(backup.BackupError):
            backup.restore(self.archive, self.target)


class BackupRestoreWindowsDeviceNames(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.archive = self.tmp / "backup.zip"
        self.target = self.tmp / "restored"

    def test_skips_additional_windows_device_names(self):
        names = ["saves/CONIN$", "saves/CONOUT$.txt", "saves/CLOCK$",
                 "saves/COM¹", "saves/COM².log", "saves/COM³",
                 "saves/LPT¹", "saves/LPT².txt", "saves/LPT³",
                 "saves/valid.sav"]
        with zipfile.ZipFile(self.archive, "w") as z:
            for name in names:
                z.writestr(name, b"payload")
        self.assertEqual(backup.restore(self.archive, self.target), 1)
        self.assertEqual((self.target / "saves" / "valid.sav").read_bytes(), b"payload")

class BackupRestoreZipPreflight(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.archive = self.tmp / "backup.zip"
        with zipfile.ZipFile(self.archive, "w") as z:
            z.writestr("saves/save.dat", b"save-data")
        self.target = self.tmp / "restored"

    def _assert_rejected_before_zipfile(self, patcher):
        with patcher:
            with mock.patch.object(backup.zipfile, "ZipFile") as zip_constructor:
                with self.assertRaises(backup.BackupError):
                    backup.restore(self.archive, self.target)
                zip_constructor.assert_not_called()

    def test_entry_count_limit_is_checked_before_zipfile_load(self):
        self._assert_rejected_before_zipfile(
            mock.patch.object(backup, "MAX_RESTORE_ENTRIES", 0)
        )

    def test_central_directory_size_limit_is_checked_before_zipfile_load(self):
        self._assert_rejected_before_zipfile(
            mock.patch.object(backup, "MAX_RESTORE_CENTRAL_DIR_BYTES", 0)
        )

    def test_actual_entry_count_must_match_end_record(self):
        original = backup.zipfile._EndRecData

        def forged_count(fp):
            endrec = list(original(fp))
            endrec[backup.zipfile._ECD_ENTRIES_TOTAL] = 0
            endrec[backup.zipfile._ECD_ENTRIES_THIS_DISK] = 0
            return endrec

        self._assert_rejected_before_zipfile(
            mock.patch.object(backup.zipfile, "_EndRecData", side_effect=forged_count)
        )

class BackupRestoreZip64Preflight(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.archive = self.tmp / "backup.zip"
        with zipfile.ZipFile(self.archive, "w") as z:
            z.writestr("saves/save.dat", b"zip64-save-data")
        self.target = self.tmp / "restored"

    def test_restores_archive_with_zip64_end_records(self):
        data = self.archive.read_bytes()
        endrec = zipfile._EndRecData(io.BytesIO(data))
        self.assertIsNotNone(endrec)
        eocd_offset = endrec[zipfile._ECD_LOCATION]
        central_size = endrec[zipfile._ECD_SIZE]
        central_offset = endrec[zipfile._ECD_OFFSET]
        entries = endrec[zipfile._ECD_ENTRIES_TOTAL]

        zip64_offset = eocd_offset
        zip64_end = struct.pack(
            zipfile.structEndArchive64,
            zipfile.stringEndArchive64,
            zipfile.sizeEndCentDir64 - 12,
            45, 45, 0, 0, entries, entries, central_size, central_offset,
        )
        locator = struct.pack(
            zipfile.structEndArchive64Locator,
            zipfile.stringEndArchive64Locator, 0, zip64_offset, 1,
        )
        classic_end = struct.pack(
            zipfile.structEndArchive,
            zipfile.stringEndArchive,
            0, 0, 0xFFFF, 0xFFFF, 0xFFFFFFFF, 0xFFFFFFFF, 0,
        )
        rewritten = data[:eocd_offset] + zip64_end + locator + classic_end
        self.archive.write_bytes(rewritten)

        self.assertEqual(backup.restore(self.archive, self.target), 1)
        self.assertEqual(
            (self.target / "saves" / "save.dat").read_bytes(),
            b"zip64-save-data",
        )

