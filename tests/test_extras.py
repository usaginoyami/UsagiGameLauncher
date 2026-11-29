"""Segurança, filtro adulto, backup de saves e autoatualização."""
import hashlib
import io
import os
import sys
import tempfile
import unittest
from unittest import mock
import zipfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from usagi_launcher import backup, catalog, safety, scanner, selfupdate, sorting, stars  # noqa: E402
from usagi_launcher.catalog import Entry  # noqa: E402
from usagi_launcher.errors import InstallError  # noqa: E402
from usagi_launcher.github_api import Asset, Release  # noqa: E402


def asset(name="Game-Windows-x64.zip", digest="sha256:" + "a" * 64):
    return Asset(name, 10, "https://x.invalid/a", digest=digest)


class Safety(unittest.TestCase):
    def test_curated_game_does_not_interrupt(self):
        e = Entry("Zelda64Recomp/Zelda64Recomp", source="catalog")
        self.assertFalse(safety.needs_confirmation(safety.assess(e, None, asset())))

    def test_small_catalog_project_is_only_a_note(self):
        e = Entry("a/b", source="catalog", notes="Projeto pequeno ou de conta pouco conhecida: confira")
        f = safety.assess(e, None, asset())
        self.assertEqual(safety.top_level(f), safety.LOW)
        self.assertFalse(safety.needs_confirmation(f))

    def test_discovered_low_stars_asks(self):
        e = Entry("someone/Cool-Recomp", source="discovered", stars=3)
        self.assertTrue(safety.needs_confirmation(safety.assess(e, None, asset())))

    def test_double_extension_and_crack_are_high(self):
        e = Entry("a/b", source="catalog")
        self.assertEqual(safety.top_level(safety.assess(e, None, asset("game.pdf.exe"))), safety.HIGH)
        self.assertEqual(safety.top_level(safety.assess(e, None, asset("Game-crack.zip"))), safety.HIGH)

    def test_bare_exe_package_asks(self):
        e = Entry("a/b", source="catalog")
        self.assertTrue(safety.needs_confirmation(safety.assess(e, None, asset("Setup.exe"))))

    def test_generated_owner_and_fake_port_name(self):
        e = Entry("cynthyfibrillose74/Zelda-TP-PC-Port", source="discovered", stars=500)
        texts = " ".join(f.text for f in safety.assess(e, None, asset()))
        self.assertIn("gerado", texts)
        self.assertIn("port nativo", texts)

    def test_new_repo_flagged(self):
        from datetime import datetime, timezone
        now = datetime.now(timezone.utc).isoformat()
        e = Entry("a/b", source="discovered", stars=900, created_at=now)
        self.assertIn("criado há", safety.summary(safety.assess(e, None, asset())))

    def test_missing_digest_is_low_only(self):
        e = Entry("a/b", source="catalog")
        f = safety.assess(e, None, asset(digest=""))
        self.assertEqual(safety.top_level(f), safety.LOW)


class Adult(unittest.TestCase):
    def test_detection(self):
        self.assertTrue(catalog.is_adult_repo("Peeping-Dorm-Manager", ""))
        self.assertTrue(catalog.is_adult_repo("x", "an NSFW recomp"))
        self.assertTrue(catalog.is_adult_repo("x", "", ["hentai"]))
        self.assertFalse(catalog.is_adult_repo("Sussex-Recomp", "Essex county game"))
        self.assertFalse(catalog.is_adult_repo("Zelda64Recomp", "Majora's Mask"))

    def test_merge_hides_but_never_user_or_installed(self):
        a = Entry("a/adult", source="catalog", adult=True)
        d = Entry("b/disc", source="discovered", adult=True)
        u = Entry("c/mine", source="user", adult=True)
        inst = Entry("e/installed", source="catalog", adult=True)
        ok = Entry("f/fine", source="catalog")
        shown = {e.key for e in catalog.merge([u], [a, inst, ok], [d], show_adult=False, keep={"e/installed"})}
        self.assertEqual(shown, {"c/mine", "e/installed", "f/fine"})
        every = {e.key for e in catalog.merge([u], [a, inst, ok], [d], show_adult=True)}
        self.assertEqual(len(every), 5)

    def test_hidden_removes_catalog_but_not_user_entries(self):
        c = Entry("a/cat", source="catalog")
        d = Entry("b/disc", source="discovered")
        u = Entry("c/mine", source="user")
        shown = {e.key for e in catalog.merge([u], [c], [d], hidden={"a/cat", "b/disc", "c/mine"})}
        self.assertEqual(shown, {"c/mine"})

    def test_target_defaults_and_bundled_targets(self):
        self.assertEqual(Entry("a/b").target, "")
        self.assertIn("Windows", catalog.TARGETS)
        t = {e.repo: e.target for e in catalog.load_bundled() if e.target}
        self.assertEqual(t.get("antoxa2584x/burnout3-sw"), "Switch")
        self.assertEqual(t.get("Simeony2007/VibeRecomp-for-GoW-CoO"), "Portátil ARM64")

    def test_multiple_targets(self):
        from usagi_launcher import published
        # texto separado por vírgula, sem repetir, com a grafia padrão; Windows sozinho = vazio
        self.assertEqual(catalog.split_targets("windows, switch ; Android, WINDOWS"),
                         ["Windows", "Switch", "Android"])
        self.assertEqual(catalog.split_targets(["Linux", "linux", " Wii U "]), ["Linux", "Wii U"])
        self.assertEqual(catalog.join_targets("Windows"), "")
        self.assertEqual(catalog.join_targets(["Windows", "Android"]), "Windows, Android")
        e = Entry("a/b", target="switch,  Windows")
        self.assertEqual((e.target, e.targets), ("Switch, Windows", ["Switch", "Windows"]))
        self.assertTrue(e.runs_on_windows)
        self.assertEqual(Entry("a/b").targets, ["Windows"])
        self.assertTrue(Entry("a/b").runs_on_windows)
        self.assertFalse(Entry("a/b", target="Switch, Android").runs_on_windows)
        # o catálogo publicado guarda texto; quem lê também aceita lista e valores antigos de um só destino
        doc = published.build([Entry("a/multi", target="Windows, Android"), Entry("a/old", target="Switch")])
        by = {g["repo"]: g["target"] for g in doc["games"]}
        self.assertEqual(by, {"a/multi": "Windows, Android", "a/old": "Switch"})
        doc["games"][0]["target"] = ["Linux", "Windows", "Linux"]
        got = {x.repo: x.target for x in published.parse(doc)}
        self.assertEqual(got["a/old"], "Switch")
        self.assertEqual(sorted(got.values()), ["Linux, Windows", "Switch"])

    def test_bundled_catalog_flags(self):
        flagged = {e.repo for e in catalog.load_bundled() if e.adult}
        self.assertIn("NoRain211/doaxvb-re", flagged)
        self.assertNotIn("Zelda64Recomp/Zelda64Recomp", flagged)


class Backup(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.old = self.tmp / "Game" / "v1"
        for rel, data in {"saves/slot1.sav": b"S1", "Game.exe": b"MZ", "config.toml": b"c=1",
                          "mods/m.cfg": b"m", "data/assets.bin": b"x", "a.srm": b"srm"}.items():
            p = self.old / rel
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_bytes(data)

    def test_classify(self):
        c = backup.classify
        self.assertEqual(c(Path("saves/x.dat")), "save")
        self.assertEqual(c(Path("deep/Save/x.dat")), "save")
        self.assertEqual(c(Path("a.srm")), "save")
        self.assertEqual(c(Path("config.toml")), "config")
        self.assertEqual(c(Path("mods/a.zip")), "config")
        self.assertIsNone(c(Path("Game.exe")))
        self.assertIsNone(c(Path("data/assets.bin")))

    def test_backup_zip_has_saves_and_config(self):
        z = backup.make_backup(self.old, self.tmp / "Game" / backup.BACKUP_DIR, "v1")
        self.assertTrue(z and z.is_file())
        names = set(zipfile.ZipFile(z).namelist())
        self.assertEqual(names, {"saves/slot1.sav", "config.toml", "mods/m.cfg", "a.srm"})

    def test_backup_temp_symlink_is_not_followed(self):
        outside = self.tmp / "outside-temp.zip"
        outside.write_bytes(b"KEEP")
        backups = self.tmp / "Game" / backup.BACKUP_DIR
        backups.mkdir(parents=True)
        # O nome antigo era previsível: <timestamp>_<label>.tmp. Um .tmp
        # plantado não pode mais ser aberto como destino de escrita.
        planted = backups / "20261128-000000_v1.tmp"
        try:
            planted.symlink_to(outside)
        except (OSError, NotImplementedError):
            self.skipTest("sem suporte a symlink")
        result = backup.make_backup(self.old, backups, "v1")
        self.assertTrue(result.is_file())
        self.assertEqual(outside.read_bytes(), b"KEEP")
        self.assertTrue(planted.is_symlink())

    def test_backup_rejects_symlinked_backup_directory(self):
        outside = self.tmp / "outside-backups"
        outside.mkdir()
        planted = outside / "old.zip"
        planted.write_bytes(b"KEEP")
        link = self.tmp / "Game" / backup.BACKUP_DIR
        try:
            link.symlink_to(outside, target_is_directory=True)
        except (OSError, NotImplementedError):
            self.skipTest("sem suporte a symlink")
        with self.assertRaises(OSError):
            backup.make_backup(self.old, link, "v1")
        self.assertEqual(planted.read_bytes(), b"KEEP")
        self.assertEqual(list(outside.iterdir()), [planted])
        self.assertEqual(backup.list_backups(link), [])

    def test_prune_ignores_symlinked_backup_directory_and_zip_links(self):
        outside = self.tmp / "outside-prune"
        outside.mkdir()
        keep = outside / "keep.zip"
        keep.write_bytes(b"KEEP")
        link = self.tmp / "backup-dir-link"
        try:
            link.symlink_to(outside, target_is_directory=True)
        except (OSError, NotImplementedError):
            self.skipTest("sem suporte a symlink")
        backup.prune(link, keep=0)
        self.assertEqual(keep.read_bytes(), b"KEEP")
        self.assertEqual(backup.list_backups(link), [])

    def test_no_backup_when_nothing_to_save(self):
        empty = self.tmp / "E"
        (empty / "x").mkdir(parents=True)
        (empty / "x" / "Game.exe").write_bytes(b"MZ")
        self.assertIsNone(backup.make_backup(empty, self.tmp / "b", "v"))

    def test_carry_forward_only_saves_without_overwriting(self):
        new = self.tmp / "Game" / "v2"
        (new / "saves").mkdir(parents=True)
        (new / "saves" / "slot1.sav").write_bytes(b"NEW")
        (new / "config.toml").write_bytes(b"c=2")
        n = backup.carry_forward(self.old, new)
        self.assertEqual(n, 1)  # só a.srm: slot1.sav já existia na pasta nova
        self.assertEqual((new / "saves" / "slot1.sav").read_bytes(), b"NEW")
        self.assertEqual((new / "a.srm").read_bytes(), b"srm")
        self.assertEqual((new / "config.toml").read_bytes(), b"c=2")  # configuração não migra
        self.assertFalse((new / "mods").exists())

    def test_carry_forward_same_folder_is_noop(self):
        self.assertEqual(backup.carry_forward(self.old, self.old), 0)

    def test_restore_and_zip_slip(self):
        z = backup.make_backup(self.old, self.tmp / "b", "v1")
        target = self.tmp / "restored"
        self.assertEqual(backup.restore(z, target), 4)
        self.assertEqual((target / "saves" / "slot1.sav").read_bytes(), b"S1")
        evil = self.tmp / "evil.zip"
        with zipfile.ZipFile(evil, "w") as zz:
            zz.writestr("../../escape.txt", "x")
            zz.writestr("ok.txt", "y")
        self.assertEqual(backup.restore(evil, target), 1)
        self.assertFalse((self.tmp / "escape.txt").exists())

    def test_restore_rejects_symlinked_zip_source(self):
        outside = self.tmp / "real-backup.zip"
        with zipfile.ZipFile(outside, "w") as z:
            z.writestr("safe.txt", b"good")
        linked = self.tmp / "linked-backup.zip"
        try:
            linked.symlink_to(outside)
        except (OSError, NotImplementedError):
            self.skipTest("sem suporte a symlink")
        target = self.tmp / "restore-from-link"
        with self.assertRaises(backup.BackupError):
            backup.restore(linked, target)
        self.assertFalse(target.exists())

    def test_restore_rejects_symlinked_target_root(self):
        outside = self.tmp / "outside-target"
        outside.mkdir()
        archive = self.tmp / "target-root.zip"
        with zipfile.ZipFile(archive, "w") as z:
            z.writestr("owned.txt", b"bad")
        linked = self.tmp / "linked-target"
        try:
            linked.symlink_to(outside, target_is_directory=True)
        except (OSError, NotImplementedError):
            self.skipTest("sem suporte a symlink")
        with self.assertRaises(backup.BackupError):
            backup.restore(archive, linked)
        self.assertFalse((outside / "owned.txt").exists())

    def test_restore_rejects_symlinked_target_ancestor(self):
        outside = self.tmp / "outside-parent"
        outside.mkdir()
        linked = self.tmp / "linked-parent"
        try:
            linked.symlink_to(outside, target_is_directory=True)
        except (OSError, NotImplementedError):
            self.skipTest("sem suporte a symlink")
        archive = self.tmp / "target-ancestor.zip"
        with zipfile.ZipFile(archive, "w") as z:
            z.writestr("owned.txt", b"bad")
        with self.assertRaises(backup.BackupError):
            backup.restore(archive, linked / "restore")
        self.assertFalse((outside / "restore").exists())

    def test_restore_revalidates_parent_before_creating_staging_file(self):
        outside = self.tmp / "restore-race-outside"
        outside.mkdir()
        target = self.tmp / "restore-race-target"
        target.mkdir()
        archive = self.tmp / "restore-race.zip"
        with zipfile.ZipFile(archive, "w") as z:
            z.writestr("nested/owned.txt", b"secret")

        real_ensure = backup._ensure_real_directory
        planted = False

        def plant_parent_link(path):
            nonlocal planted
            result = real_ensure(path)
            path = Path(path)
            if path == target / "nested" and not planted:
                planted = True
                path.rmdir()
                path.symlink_to(outside, target_is_directory=True)
            return result

        with mock.patch.object(backup, "_ensure_real_directory", side_effect=plant_parent_link):
            with mock.patch.object(backup.tempfile, "mkstemp") as mkstemp:
                with self.assertRaises(backup.BackupError):
                    backup.restore(archive, target)

        self.assertTrue(planted)
        mkstemp.assert_not_called()
        self.assertEqual(list(outside.iterdir()), [])

    def test_restore_rejects_windows_and_backslash_traversal(self):
        evil = self.tmp / "paths.zip"
        with zipfile.ZipFile(evil, "w") as z:
            z.writestr(r"..\..\escape.txt", b"bad")
            z.writestr(r"C:\Windows\evil.txt", b"bad")
            z.writestr("/absolute.txt", b"bad")
            z.writestr("safe/ok.txt", b"good")
        target = self.tmp / "safe-restore"
        self.assertEqual(backup.restore(evil, target), 1)
        self.assertEqual((target / "safe" / "ok.txt").read_bytes(), b"good")
        self.assertFalse((self.tmp / "escape.txt").exists())

    def test_restore_does_not_follow_existing_symlink(self):
        outside = self.tmp / "outside-restore"
        outside.mkdir()
        target = self.tmp / "linked-restore"
        target.mkdir()
        try:
            (target / "pivot").symlink_to(outside, target_is_directory=True)
        except (OSError, NotImplementedError):
            self.skipTest("sem suporte a symlink")
        evil = self.tmp / "symlink.zip"
        with zipfile.ZipFile(evil, "w") as z:
            z.writestr("pivot/owned.txt", b"bad")
            z.writestr("safe.txt", b"good")
        self.assertEqual(backup.restore(evil, target), 1)
        self.assertFalse((outside / "owned.txt").exists())
        self.assertEqual((target / "safe.txt").read_bytes(), b"good")

    def test_restore_destination_symlink_swap_cannot_overwrite_target(self):
        outside = self.tmp / "restore-outside.txt"
        outside.write_bytes(b"KEEP")
        archive = self.tmp / "restore-symlink-race.zip"
        with zipfile.ZipFile(archive, "w") as z:
            z.writestr("owned.txt", b"RESTORED")
        target = self.tmp / "restore-race-target"
        target.mkdir()
        dest = target / "owned.txt"
        # Simula o estado perigoso encontrado após a checagem inicial:
        # o destino é um link simbólico. A restauração deve não o seguir.
        try:
            dest.symlink_to(outside)
        except (OSError, NotImplementedError):
            self.skipTest("sem suporte a symlink")
        self.assertEqual(backup.restore(archive, target), 0)
        self.assertEqual(outside.read_bytes(), b"KEEP")

    def test_restore_rejects_zip_symlink_entries(self):
        evil = self.tmp / "symlink-entry.zip"
        with zipfile.ZipFile(evil, "w") as z:
            info = zipfile.ZipInfo("link")
            info.create_system = 3
            info.external_attr = 0o120777 << 16
            z.writestr(info, "outside")
            z.writestr("safe.txt", b"good")
        target = self.tmp / "symlink-entry-target"
        self.assertEqual(backup.restore(evil, target), 1)
        self.assertFalse((target / "link").exists())

    def test_restore_limits_unpacked_size(self):
        from unittest.mock import patch
        evil = self.tmp / "oversized-restore.zip"
        with zipfile.ZipFile(evil, "w") as z:
            z.writestr("large.bin", b"x" * 16)
        with patch("usagi_launcher.backup.MAX_RESTORE_TOTAL_BYTES", 10):
            with self.assertRaises(backup.BackupError):
                backup.restore(evil, self.tmp / "oversized-target")
        self.assertFalse((self.tmp / "oversized-target" / "large.bin").exists())

    def test_restore_rejects_duplicate_paths(self):
        evil = self.tmp / "duplicate-restore.zip"
        with zipfile.ZipFile(evil, "w") as z:
            z.writestr("same.txt", b"one")
            z.writestr("same.txt", b"two")
        with self.assertRaises(backup.BackupError):
            backup.restore(evil, self.tmp / "duplicate-target")

    def test_prune_keeps_five(self):
        d = self.tmp / "p"
        d.mkdir()
        for i in range(8):
            (d / f"2026010{i}-000000_v.zip").write_bytes(b"x")
        backup.prune(d)
        self.assertEqual(len(list(d.glob("*.zip"))), backup.KEEP_BACKUPS)
        self.assertTrue((d / "20260107-000000_v.zip").exists())  # os mais novos ficam

    def test_symlinks_are_not_followed(self):
        outside = self.tmp / "outside"
        outside.mkdir()
        (outside / "secret.sav").write_bytes(b"secret")
        try:
            (self.old / "saves" / "link").symlink_to(outside, target_is_directory=True)
        except (OSError, NotImplementedError):
            self.skipTest("sem suporte a symlink")
        rels = [str(p) for p in backup.collect(self.old)["save"]]
        self.assertFalse(any("secret" in r for r in rels))

    def test_backup_creation_ignores_symlink_files_and_directories(self):
        outside = self.tmp / "outside-files"
        outside.mkdir()
        (outside / "secret.sav").write_bytes(b"secret")
        try:
            (self.old / "saves" / "linked.sav").symlink_to(outside / "secret.sav")
            (self.old / "linked-dir").symlink_to(outside, target_is_directory=True)
        except (OSError, NotImplementedError):
            self.skipTest("sem suporte a symlink")
        z = backup.make_backup(self.old, self.tmp / "safe-backups", "v1")
        names = set(zipfile.ZipFile(z).namelist())
        self.assertNotIn("saves/linked.sav", names)
        self.assertFalse(any("linked-dir" in name for name in names))
        self.assertNotIn(b"secret", zipfile.ZipFile(z).read("saves/slot1.sav"))

    def test_manual_full_backup_ignores_symlink_files(self):
        outside = self.tmp / "manual-outside"
        outside.mkdir()
        (outside / "secret.bin").write_bytes(b"secret")
        try:
            (self.old / "linked.bin").symlink_to(outside / "secret.bin")
        except (OSError, NotImplementedError):
            self.skipTest("sem suporte a symlink")
        dest, _ = backup.make_manual_backup(self.old, self.tmp / "safe-full.zip", full=True)
        names = set(zipfile.ZipFile(dest).namelist())
        self.assertNotIn("linked.bin", names)

    def test_carry_forward_does_not_follow_destination_symlink(self):
        outside = self.tmp / "carry-outside"
        outside.mkdir()
        new = self.tmp / "Game" / "v2"
        new.mkdir(parents=True)
        try:
            (new / "saves").symlink_to(outside, target_is_directory=True)
        except (OSError, NotImplementedError):
            self.skipTest("sem suporte a symlink")
        self.assertEqual(backup.carry_forward(self.old, new), 1)
        self.assertFalse((outside / "slot1.sav").exists())
        self.assertTrue((new / "a.srm").is_file())

    def test_carry_forward_revalidates_parent_before_copy(self):
        outside = self.tmp / "carry-race-outside"
        outside.mkdir()
        new = self.tmp / "Game" / "v2"
        new.mkdir(parents=True)
        original = backup._ensure_real_directory
        swapped = False

        def swap_before_validation(path):
            nonlocal swapped
            path = Path(path)
            if path == new / "saves" and not swapped:
                swapped = True
                path.symlink_to(outside, target_is_directory=True)
            return original(path)

        with mock.patch.object(backup, "_ensure_real_directory", side_effect=swap_before_validation):
            copied = backup.carry_forward(self.old, new)

        self.assertTrue(swapped)
        self.assertFalse((outside / "slot1.sav").exists())
        self.assertEqual(copied, 1)  # outro save, fora da pasta substituída, continua migrando
        self.assertTrue((new / "a.srm").is_file())

    def test_walk_ignores_non_regular_files(self):
        fifo = self.tmp / "pipe.sav"
        if not hasattr(__import__("os"), "mkfifo"):
            self.skipTest("FIFO indisponível")
        try:
            __import__("os").mkfifo(fifo)
        except OSError:
            self.skipTest("não foi possível criar FIFO")
        rels = [str(p) for p in backup.collect(self.old)["save"]]
        self.assertNotIn("pipe.sav", rels)


class ManualBackup(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.game = self.tmp / "Game" / "v1"
        for rel, data in {"saves/s1.sav": b"S", "Game.exe": b"MZ", "data/a.pak": b"P" * 1000,
                          "config.toml": b"c", "_backups/old.zip": b"zzz"}.items():
            p = self.game / rel
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_bytes(data)

    def test_full_backup_has_everything_but_backups_dir(self):
        dest, n = backup.make_manual_backup(self.game, self.tmp / "out" / "full.zip", full=True)
        names = set(zipfile.ZipFile(dest).namelist())
        self.assertEqual(names, {"saves/s1.sav", "Game.exe", "data/a.pak", "config.toml"})
        self.assertEqual(n, 4)
        self.assertFalse(list((self.tmp / "out").glob("*.part")))

    def test_manual_backup_part_symlink_is_not_followed(self):
        outside = self.tmp / "outside-manual.zip"
        outside.write_bytes(b"KEEP")
        dest = self.tmp / "manual.zip"
        planted = dest.with_name(dest.name + ".part")
        try:
            planted.symlink_to(outside)
        except (OSError, NotImplementedError):
            self.skipTest("sem suporte a symlink")
        result, _ = backup.make_manual_backup(self.game, dest, full=True)
        self.assertEqual(result, dest)
        self.assertEqual(outside.read_bytes(), b"KEEP")
        self.assertTrue(planted.is_symlink())

    def test_manual_backup_rejects_destination_symlink_without_overwriting_target(self):
        outside = self.tmp / "outside.zip"
        outside.write_bytes(b"KEEP")
        dest = self.tmp / "chosen.zip"
        try:
            dest.symlink_to(outside)
        except (OSError, NotImplementedError):
            self.skipTest("sem suporte a symlink")
        with self.assertRaises(backup.BackupError):
            backup.make_manual_backup(self.game, dest, full=True)
        self.assertEqual(outside.read_bytes(), b"KEEP")
        self.assertTrue(dest.is_symlink())

    def test_manual_backup_rejects_symlinked_destination_parent(self):
        outside = self.tmp / "outside-dir"
        outside.mkdir()
        link = self.tmp / "linked-output"
        try:
            link.symlink_to(outside, target_is_directory=True)
        except (OSError, NotImplementedError):
            self.skipTest("sem suporte a symlink")
        with self.assertRaises(backup.BackupError):
            backup.make_manual_backup(self.game, link / "backup.zip", full=True)
        self.assertEqual(list(outside.iterdir()), [])

    def test_manual_backup_rejects_existing_non_regular_destination(self):
        dest = self.tmp / "special.zip"
        try:
            os.mkfifo(dest)
        except (AttributeError, OSError, NotImplementedError):
            self.skipTest("sem suporte a FIFO")
        with self.assertRaises(backup.BackupError):
            backup.make_manual_backup(self.game, dest, full=True)
        self.assertTrue(dest.exists())

    def test_manual_backup_revalidates_destination_before_replace(self):
        from unittest.mock import patch

        dest = self.tmp / "revalidate.zip"
        real_check = backup._safe_backup_dir
        calls = 0

        def reject_final_check(path, create=False):
            nonlocal calls
            if Path(path) == dest.parent:
                calls += 1
                if calls == 2:
                    return False
            return real_check(path, create=create)

        with patch("usagi_launcher.backup._safe_backup_dir", side_effect=reject_final_check):
            with patch("usagi_launcher.backup.os.replace") as replace:
                with self.assertRaises(backup.BackupError):
                    backup.make_manual_backup(self.game, dest, full=True)

        self.assertEqual(calls, 2)
        replace.assert_not_called()
        self.assertFalse(dest.exists())
        self.assertEqual(list(self.tmp.glob(".revalidate.zip-*.part")), [])

    def test_saves_only_backup(self):
        dest, n = backup.make_manual_backup(self.game, self.tmp / "s.zip", full=False)
        self.assertEqual(set(zipfile.ZipFile(dest).namelist()), {"saves/s1.sav", "config.toml"})

    def test_roundtrip_restore(self):
        dest, _ = backup.make_manual_backup(self.game, self.tmp / "f.zip", full=True)
        target = self.tmp / "novo"
        self.assertEqual(backup.restore(dest, target), 4)
        self.assertEqual((target / "data" / "a.pak").read_bytes(), b"P" * 1000)

    def test_refuses_destination_inside_the_game_folder(self):
        with self.assertRaises(backup.BackupError):
            backup.make_manual_backup(self.game, self.game / "saves" / "b.zip", full=True)

    def test_refuses_non_zip_name_and_empty_saves(self):
        with self.assertRaises(backup.BackupError):
            backup.make_manual_backup(self.game, self.tmp / "b.txt", full=True)
        empty = self.tmp / "E"
        (empty / "x").mkdir(parents=True)
        (empty / "x" / "Game.exe").write_bytes(b"MZ")
        with self.assertRaises(backup.BackupError):
            backup.make_manual_backup(empty, self.tmp / "e.zip", full=False)
        self.assertFalse((self.tmp / "e.zip").exists())

    def test_cancel_leaves_no_partial_file(self):
        import threading
        ev = threading.Event()
        ev.set()
        with self.assertRaises(backup.BackupError):
            backup.make_manual_backup(self.game, self.tmp / "c.zip", full=True, cancel=ev)
        self.assertEqual(list(self.tmp.glob("c.zip*")), [])

    def test_not_enough_space(self):
        real = backup.shutil.disk_usage
        backup.shutil.disk_usage = lambda p: type("U", (), {"free": 10})()
        try:
            with self.assertRaises(backup.BackupError) as cm:
                backup.make_manual_backup(self.game, self.tmp / "d.zip", full=True)
            self.assertIn("espaço", str(cm.exception))
        finally:
            backup.shutil.disk_usage = real
        self.assertEqual(list(self.tmp.glob("d.zip*")), [])

    def test_progress_reaches_total(self):
        seen = []
        backup.make_manual_backup(self.game, self.tmp / "p.zip", full=True, progress=lambda ph, d, t: seen.append((d, t)))
        self.assertEqual(seen[-1][0], seen[-1][1])
        self.assertGreater(seen[-1][1], 0)

    def test_folder_size_skips_backups(self):
        self.assertEqual(backup.folder_size(self.game), 1 + 2 + 1000 + 1)


class FakeClient:
    def __init__(self, rel, payload=b""):
        self.rel, self.payload = rel, payload

    def latest_release(self, repo, allow_prerelease=True):
        return self.rel

    def download(self, url, dest, progress=None, cancel=None, expected_size=0):
        Path(dest).write_bytes(self.payload)
        return Path(dest)


def make_release(tag, payload=b"", digest=""):
    a = Asset("UsagiGameLauncher-Windows-x64.zip", len(payload), "https://x.invalid/u.zip", digest=digest)
    return Release(tag, tag, "2026-10-01T00:00:00Z", False, "https://github.com/x/y/releases/tag/" + tag, "", [a])


def zip_with(*names):
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        for n in names:
            z.writestr(n, b"MZ")
    return buf.getvalue()


class SelfUpdate(unittest.TestCase):
    def test_versions(self):
        self.assertEqual(selfupdate.parse_version("v1.2.3"), (1, 2, 3))
        self.assertTrue(selfupdate.is_newer("v1.0.1", "1.0.0"))
        self.assertTrue(selfupdate.is_newer("v1.10.0", "1.9.0"))
        self.assertFalse(selfupdate.is_newer("v1.0.0", "1.0.0"))
        self.assertFalse(selfupdate.is_newer("v1.0", "1.0.0"))
        self.assertFalse(selfupdate.is_newer("v0.9.9", "1.0.0"))
        self.assertFalse(selfupdate.is_newer("latest", "1.0.0"))

    def test_find_update(self):
        self.assertIsNone(selfupdate.find_update(FakeClient(make_release("v1.0.0"))))
        self.assertIsNone(selfupdate.find_update(FakeClient(None)))
        rel, asset_ = selfupdate.find_update(FakeClient(make_release("v2.0.0")))
        self.assertEqual(rel.tag, "v2.0.0")
        self.assertEqual(asset_.name, "UsagiGameLauncher-Windows-x64.zip")

    def test_download_extracts_and_finds_exe(self):
        payload = zip_with("UsagiGameLauncher/UsagiGameLauncher.exe", "UsagiGameLauncher/data/catalog.json")
        digest = "sha256:" + hashlib.sha256(payload).hexdigest()
        rel = make_release("v2.0.0", payload, digest)
        out = selfupdate.download_update(FakeClient(rel, payload), rel.assets[0], Path(tempfile.mkdtemp()) / "u")
        self.assertTrue((out / "UsagiGameLauncher.exe").is_file())
        self.assertTrue((out / "data" / "catalog.json").is_file())

    def test_download_preserves_preexisting_work_dir_contents(self):
        payload = zip_with("UsagiGameLauncher.exe")
        digest = "sha256:" + hashlib.sha256(payload).hexdigest()
        rel = make_release("v2.0.0", payload, digest)
        work = Path(tempfile.mkdtemp()) / "update"
        work.mkdir()
        backup = work / ".update-old" / "backup"
        backup.mkdir(parents=True)
        marker = backup / "RESTORE_FAILED.txt"
        marker.write_text("preservar rollback")
        out = selfupdate.download_update(FakeClient(rel, payload), rel.assets[0], work)
        self.assertTrue((out / "UsagiGameLauncher.exe").is_file())
        self.assertEqual(marker.read_text(), "preservar rollback")
        self.assertTrue((work / ".update-old" / "backup").is_dir())

    def test_download_uses_distinct_staging_directories(self):
        payload = zip_with("UsagiGameLauncher.exe")
        digest = "sha256:" + hashlib.sha256(payload).hexdigest()
        rel = make_release("v2.0.0", payload, digest)
        work = Path(tempfile.mkdtemp()) / "update"
        first = selfupdate.download_update(FakeClient(rel, payload), rel.assets[0], work)
        first_stage = first.parent
        marker = first_stage / "backup" / "RESTORE_FAILED.txt"
        marker.parent.mkdir()
        marker.write_text("preservar")
        second = selfupdate.download_update(FakeClient(rel, payload), rel.assets[0], work)
        self.assertNotEqual(first.parent, second.parent)
        self.assertEqual(marker.read_text(), "preservar")

    def test_download_rejects_symlinked_work_directory(self):
        outside = Path(tempfile.mkdtemp())
        parent = Path(tempfile.mkdtemp())
        linked = parent / "update"
        try:
            linked.symlink_to(outside, target_is_directory=True)
        except (OSError, NotImplementedError):
            self.skipTest("sem suporte a symlink")
        payload = zip_with("UsagiGameLauncher.exe")
        digest = "sha256:" + hashlib.sha256(payload).hexdigest()
        rel = make_release("v2.0.0", payload, digest)
        with self.assertRaises(InstallError):
            selfupdate.download_update(FakeClient(rel, payload), rel.assets[0], linked)
        self.assertEqual(list(outside.iterdir()), [])

    def test_bad_digest_changes_nothing(self):
        payload = zip_with("UsagiGameLauncher.exe")
        rel = make_release("v2.0.0", payload, "sha256:" + "0" * 64)
        with self.assertRaises(InstallError):
            selfupdate.download_update(FakeClient(rel, payload), rel.assets[0], Path(tempfile.mkdtemp()) / "u")

    def test_missing_digest_is_rejected(self):
        payload = zip_with("UsagiGameLauncher.exe")
        rel = make_release("v2.0.0", payload)
        with self.assertRaises(InstallError):
            selfupdate.download_update(FakeClient(rel, payload), rel.assets[0], Path(tempfile.mkdtemp()) / "u")

    def test_zip_without_exe_rejected(self):
        payload = zip_with("readme.txt")
        digest = "sha256:" + hashlib.sha256(payload).hexdigest()
        rel = make_release("v2.0.0", payload, digest)
        with self.assertRaises(InstallError):
            selfupdate.download_update(FakeClient(rel, payload), rel.assets[0], Path(tempfile.mkdtemp()) / "u")

    def test_updater_script(self):
        bat = selfupdate.build_updater_script(Path("C:/tmp/novo"), Path("C:/Apps/Usagi"), 4242)
        self.assertIn('tasklist /FI "PID eq 4242"', bat)
        self.assertIn("xcopy", bat)
        self.assertIn(":restore_backup", bat)
        self.assertIn('if exist "%DST%" goto restore_failed', bat)
        self.assertIn(":restore_failed", bat)
        self.assertIn('rmdir /S /Q "%DST%"', bat)
        self.assertIn('"%BAK%\\RESTORE_FAILED.txt"', bat)
        cleanup = bat.split(":cleanup", 1)[1]
        self.assertNotIn('rmdir /S /Q "%BAK%"', cleanup)
        self.assertIn(":backup_failed", bat)
        self.assertIn("UsagiGameLauncher.exe", bat)
        self.assertIn("\r\n", bat)
        self.assertNotIn("del /s", bat.lower())  # nunca apaga a pasta do programa

    def test_start_updater_uses_exclusive_script_per_run(self):
        root = Path(tempfile.mkdtemp())
        work = root / "update"
        work.mkdir()
        app = root / "app"
        app.mkdir()
        legacy = work / "aplicar_atualizacao.bat"
        legacy.write_text("preservar", encoding="utf-8")
        with mock.patch.object(selfupdate.sys, "executable", str(app / "UsagiGameLauncher.exe")), \
             mock.patch("subprocess.Popen") as popen:
            selfupdate.start_updater(root / "stage1" / "novo", work)
            selfupdate.start_updater(root / "stage2" / "novo", work)
        scripts = sorted(work.glob(".aplicar-atualizacao-*.bat"))
        self.assertEqual(len(scripts), 2)
        self.assertNotEqual(scripts[0], scripts[1])
        self.assertEqual(legacy.read_text(encoding="utf-8"), "preservar")
        self.assertEqual(popen.call_count, 2)
        launched = {call.args[0][2] for call in popen.call_args_list}
        self.assertEqual(launched, {str(path) for path in scripts})

    def test_start_updater_removes_script_if_launch_fails(self):
        root = Path(tempfile.mkdtemp())
        work = root / "update"
        work.mkdir()
        app = root / "app"
        app.mkdir()
        with mock.patch.object(selfupdate.sys, "executable", str(app / "UsagiGameLauncher.exe")), \
             mock.patch("subprocess.Popen", side_effect=OSError("falha")):
            with self.assertRaises(OSError):
                selfupdate.start_updater(root / "stage" / "novo", work)
        self.assertEqual(list(work.glob(".aplicar-atualizacao-*.bat")), [])

    def test_updater_escapes_percent_in_all_paths(self):
        bat = selfupdate.build_updater_script(
            Path("C:/Users/100%USERPROFILE%/AppData/Local/Usagi/update/novo"),
            Path("C:/Apps/100%TEMP%/Usagi"),
            4242,
        )
        self.assertIn('set "SRC=C:/Users/100%%USERPROFILE%%/AppData/Local/Usagi/update/novo"', bat)
        self.assertIn('set "DST=C:/Apps/100%%TEMP%%/Usagi"', bat)
        self.assertIn('set "BAK=C:/Users/100%%USERPROFILE%%/AppData/Local/Usagi/update/backup"', bat)
        self.assertIn('start "" "C:/Apps/100%%TEMP%%/Usagi/UsagiGameLauncher.exe"', bat)

    def test_updater_disables_delayed_expansion_for_literal_paths(self):
        bat = selfupdate.build_updater_script(
            Path("C:/Users/player!/AppData/Local/Usagi/update/novo"),
            Path("C:/Apps/Usagi!Launcher"),
            4242,
        )
        self.assertIn("setlocal DisableDelayedExpansion", bat)
        self.assertIn('set "SRC=C:/Users/player!/AppData/Local/Usagi/update/novo"', bat)
        self.assertIn('set "DST=C:/Apps/Usagi!Launcher"', bat)
        self.assertIn('start "" "C:/Apps/Usagi!Launcher/UsagiGameLauncher.exe"', bat)


class Stars(unittest.TestCase):
    def test_format(self):
        self.assertEqual(stars.format_stars(0), "0")
        self.assertEqual(stars.format_stars(56), "56")
        self.assertEqual(stars.format_stars(999), "999")
        self.assertEqual(stars.format_stars(1000), "1 mil")
        self.assertEqual(stars.format_stars(1234), "1,2 mil")
        self.assertEqual(stars.format_stars(15600), "15,6 mil")
        self.assertEqual(stars.format_stars(1_500_000), "1,5 mi")

    def test_cache_roundtrip_and_stale(self):
        path = Path(tempfile.mkdtemp()) / "stars.json"
        c = stars.StarCache(path)
        self.assertIsNone(c.get("A/B"))
        self.assertTrue(c.is_stale("A/B"))
        c.set("A/B", 42)
        c.save()
        c2 = stars.StarCache(path)
        self.assertEqual(c2.get("a/b"), 42)
        self.assertFalse(c2.is_stale("a/b"))
        c2._d["a/b"]["ts"] = 0
        self.assertTrue(c2.is_stale("a/b"))

    def test_corrupt_file_ignored(self):
        path = Path(tempfile.mkdtemp()) / "stars.json"
        path.write_text("{ nao e json")
        self.assertIsNone(stars.StarCache(path).get("a/b"))


class R:
    """Linha mínima com a mesma forma que a janela usa."""
    def __init__(self, name, stars=0, platform="N64", published="", played="", installed="",
                 update=False, source="catalog", key=None):
        self.entry = Entry(key or name.lower(), name=name, platform=platform, source=source, stars=stars)
        self.release = Release("v1", "v1", published, False, "", "", []) if published else None
        self.rec = {"last_played": played, "installed_at": installed} if (played or installed) else None
        if self.rec is not None:
            self.rec = {k: v for k, v in self.rec.items() if v}
        self.has_update = update

    @property
    def installed(self):
        return self.rec is not None


def names(rows, mode, favs=()):
    return [r.entry.name for r in sorting.sort_rows(rows, mode, lambda k: k in favs)]


class Sorting(unittest.TestCase):
    def setUp(self):
        self.rows = [
            R("beta", stars=50, platform="PS2", published="2026-03-01T00:00:00Z", played="2026-10-02"),
            R("Alpha", stars=900, platform="N64", published="2026-09-01T00:00:00Z", installed="2026-05-01"),
            R("gamma", stars=0, platform="Xbox"),
            R("Delta", stars=12, platform="N64", published="2025-01-01T00:00:00Z", played="2026-10-20",
              installed="2026-08-01", update=True),
        ]

    def test_name(self):
        self.assertEqual(names(self.rows, "name_az"), ["Alpha", "beta", "Delta", "gamma"])
        self.assertEqual(names(self.rows, "name_za"), ["gamma", "Delta", "beta", "Alpha"])

    def test_stars_unknown_last_in_both_directions(self):
        self.assertEqual(names(self.rows, "stars_desc"), ["Alpha", "beta", "Delta", "gamma"])
        self.assertEqual(names(self.rows, "stars_asc"), ["Delta", "beta", "Alpha", "gamma"])

    def test_platform_follows_catalog_order(self):
        self.assertEqual(names(self.rows, "platform"), ["Alpha", "Delta", "gamma", "beta"])  # N64, Xbox, PS2

    def test_release_and_played_and_installed(self):
        self.assertEqual(names(self.rows, "release_new"), ["Alpha", "beta", "Delta", "gamma"])
        self.assertEqual(names(self.rows, "played"), ["Delta", "beta", "Alpha", "gamma"])
        self.assertEqual(names(self.rows, "installed_new"), ["Delta", "Alpha", "beta", "gamma"])

    def test_default_puts_updates_installed_favorites_first(self):
        rows = self.rows + [R("Zed", key="zed")]
        self.assertEqual(names(rows, "default", favs={"zed"})[:4], ["Delta", "Alpha", "beta", "Zed"])

    def test_unknown_mode_falls_back_to_default(self):
        self.assertEqual(names(self.rows, "nao-existe"), names(self.rows, "default"))

    def test_all_modes_listed_once(self):
        self.assertEqual(len(sorting.MODE_KEYS), len(set(sorting.MODE_KEYS)))
        for m in sorting.MODE_KEYS:
            self.assertEqual(len(sorting.sort_rows(self.rows, m, lambda k: False)), 4)


def mkgame(base, rel, exe="Game.exe"):
    d = Path(base) / rel
    d.mkdir(parents=True, exist_ok=True)
    (d / exe).write_bytes(b"MZ" + b"0" * 64)
    return d


class Scanner(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.entries = [Entry("Zelda64Recomp/Zelda64Recomp", name="Zelda 64: Recompiled"),
                        Entry("BanjoRecomp/BanjoRecomp", name="Banjo: Recompiled"),
                        Entry("a/GT4", name="Gran Turismo 4", cover_title="Gran Turismo 4")]

    def test_describe(self):
        self.assertEqual(scanner.describe(Path("/g/Zelda/v1.2.0"))[1:], ("v1.2.0", "Zelda"))
        manual = Path("/g/Zelda64Recompiled")
        self.assertEqual(scanner.describe(manual), (manual, "manual", "Zelda64Recompiled"))
        self.assertEqual(scanner.describe(Path("/g/Game/1.0"))[1], "1.0")

    def test_name_score(self):
        self.assertEqual(scanner.name_score("Zelda64Recompiled", "Zelda64Recomp"), 1.0)
        self.assertEqual(scanner.name_score("Banjo-Recomp", "BanjoRecomp"), 1.0)
        self.assertEqual(scanner.name_score("Space", "PC"), 0.0)  # ruído só conta como palavra inteira
        self.assertEqual(scanner.name_score("Capcom", "Cap"), 0.0)

    def test_manual_folder_matches_by_repo_name(self):
        mkgame(self.tmp, "Zelda64Recompiled", "Zelda64Recompiled.exe")
        found = scanner.scan([self.tmp], self.entries)
        self.assertEqual(len(found), 1)
        self.assertEqual(found[0].match, "zelda64recomp/zelda64recomp")
        self.assertEqual(found[0].version, "manual")
        self.assertEqual(found[0].exe.name, "Zelda64Recompiled.exe")

    def test_versioned_layout_keeps_newest(self):
        mkgame(self.tmp, "Banjo/v1.0.0")
        mkgame(self.tmp, "Banjo/v1.10.0")
        mkgame(self.tmp, "Banjo/v1.2.0")
        found = scanner.scan([self.tmp], self.entries)
        self.assertEqual(len(found), 1)
        self.assertEqual(found[0].version, "v1.10.0")
        self.assertEqual(found[0].root.name, "Banjo")
        self.assertEqual(found[0].match, "banjorecomp/banjorecomp")

    def test_ambiguous_match_is_left_for_the_user(self):
        entries = self.entries + [Entry("fork/GT4-fork", name="Gran Turismo 4", cover_title="Gran Turismo 4")]
        mkgame(self.tmp, "Gran Turismo 4")
        f = scanner.scan([self.tmp], entries)[0]
        self.assertIsNone(f.match)
        self.assertEqual(len(f.alternatives), 2)

    def test_unknown_folder_has_no_match_and_installers_are_ignored(self):
        mkgame(self.tmp, "Outro Jogo Qualquer")
        mkgame(self.tmp, "SoInstalador", "setup.exe")
        found = scanner.scan([self.tmp], self.entries)
        self.assertEqual([f.label for f in found], ["Outro Jogo Qualquer"])
        self.assertIsNone(found[0].match)

    def test_known_folders_and_depth_limit(self):
        g = mkgame(self.tmp, "Zelda64Recompiled")
        self.assertEqual(scanner.scan([self.tmp], self.entries, {str(g)}), [])
        mkgame(self.tmp, "a/b/c/d/Deep")
        self.assertEqual([f.label for f in scanner.scan([self.tmp], self.entries, {str(g)})], [])

    def test_does_not_follow_symlinks(self):
        outside = Path(tempfile.mkdtemp())
        mkgame(outside, "Escondido")
        try:
            (self.tmp / "link").symlink_to(outside, target_is_directory=True)
        except (OSError, NotImplementedError):
            self.skipTest("sem symlink")
        self.assertEqual(scanner.scan([self.tmp], self.entries), [])

    def test_uses_original_catalog_name_not_the_renamed_one(self):
        e = Entry("x/y", name="Meu apelido")
        mkgame(self.tmp, "Nome Original")
        f = scanner.scan([self.tmp], [e], orig_names={"x/y": "Nome Original"})[0]
        self.assertEqual(f.match, "x/y")


class RepairDestinationSafety(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.folder = self.tmp / "installed"
        self.folder.mkdir()
        self.archive = self.tmp / "repair.zip"
        with zipfile.ZipFile(self.archive, "w") as z:
            z.writestr("game.exe", b"NEW-EXE")
            z.writestr("data/payload.bin", b"NEW-DATA")

    def _repair(self):
        from usagi_launcher import installer

        class Client:
            def download(_self, url, dest, *args, **kwargs):
                import shutil
                Path(dest).parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(self.archive, dest)
                return dest

        return installer.repair(
            Client(), Release("v1", "v1", "", False, "", ""), 
            Asset("game.zip", self.archive.stat().st_size, "https://example.com/game.zip", ""),
            self.folder, self.tmp / "downloads",
        )

    def test_repair_rejects_symlinked_directory_before_writing(self):
        outside = self.tmp / "outside"
        outside.mkdir()
        (outside / "payload.bin").write_bytes(b"ORIGINAL")
        try:
            (self.folder / "data").symlink_to(outside, target_is_directory=True)
        except (OSError, NotImplementedError):
            self.skipTest("sem suporte a symlink")
        with self.assertRaises(InstallError):
            self._repair()
        self.assertEqual((outside / "payload.bin").read_bytes(), b"ORIGINAL")

    def test_repair_rejects_symlinked_file_before_writing(self):
        outside = self.tmp / "outside.exe"
        outside.write_bytes(b"ORIGINAL")
        try:
            (self.folder / "game.exe").symlink_to(outside)
        except (OSError, NotImplementedError):
            self.skipTest("sem suporte a symlink")
        with self.assertRaises(InstallError):
            self._repair()
        self.assertEqual(outside.read_bytes(), b"ORIGINAL")

    def test_repair_updates_regular_files_and_preserves_saves(self):
        (self.folder / "game.exe").write_bytes(b"OLD-EXE")
        (self.folder / "save.srm").write_bytes(b"SAVE")
        self.assertEqual(self._repair(), 2)
        self.assertEqual((self.folder / "game.exe").read_bytes(), b"NEW-EXE")
        self.assertEqual((self.folder / "data" / "payload.bin").read_bytes(), b"NEW-DATA")
        self.assertEqual((self.folder / "save.srm").read_bytes(), b"SAVE")


if __name__ == "__main__":
    unittest.main(verbosity=1)
