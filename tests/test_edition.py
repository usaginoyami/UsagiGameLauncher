"""Edições, catálogo publicado, segredos, tempo de jogo, atalhos, versões e reparo."""
import base64
import hashlib
import io
import json
import sys
import tempfile
import unittest
from unittest import mock
import zipfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from usagi_launcher import (edition, installer, paths, published, selfupdate, shortcuts,  # noqa: E402
                            sorting, tracking, vault)
from usagi_launcher.catalog import Entry  # noqa: E402
from usagi_launcher.errors import GitHubError, InstallError  # noqa: E402
from usagi_launcher.github_api import Asset, Release  # noqa: E402
from usagi_launcher.library import Library  # noqa: E402
from usagi_launcher.settings import SECRET_KEYS, Settings  # noqa: E402


class Resp:
    def __init__(self, status=200, body=None, headers=None, content=None):
        self.status_code = status
        self._body = body
        self.headers = headers or {}
        self.content = content if content is not None else json.dumps(body).encode()
        self.ok = status < 400
        self.closed = False

    def iter_content(self, chunk_size):
        for offset in range(0, len(self.content), chunk_size):
            yield self.content[offset:offset + chunk_size]

    def close(self):
        self.closed = True

    def json(self):
        if self._body is None:
            raise ValueError("sem json")
        return self._body


class Session:
    def __init__(self, *responses):
        self.responses = list(responses)
        self.headers = {}
        self.calls = []

    def get(self, url, **kw):
        self.calls.append(("GET", url, kw))
        r = self.responses.pop(0)
        if isinstance(r, Exception):
            raise r
        return r

    def put(self, url, **kw):
        self.calls.append(("PUT", url, kw))
        return self.responses.pop(0)


# ------------------------------------------------------------------ edição
class Edition(unittest.TestCase):
    def tearDown(self):
        edition.set_edition(None)

    def test_default_is_curator(self):
        edition.set_edition(None)
        self.assertEqual(edition.current(), edition.CURATOR)

    def test_client_names_and_assets(self):
        edition.set_edition(edition.CLIENT)
        self.assertTrue(edition.is_client())
        self.assertEqual(edition.exe_name(), "UsagiGameClient.exe")
        self.assertTrue(edition.asset_matches("UsagiGameLauncher-Client-Windows-x64.zip"))
        self.assertFalse(edition.asset_matches("UsagiGameLauncher-Windows-x64.zip"))
        edition.set_edition(edition.CURATOR)
        self.assertTrue(edition.asset_matches("UsagiGameLauncher-Windows-x64.zip"))
        self.assertFalse(edition.asset_matches("UsagiGameLauncher-Client-Windows-x64.zip"))

    def test_data_folder_differs(self):
        edition.set_edition(edition.CLIENT)
        a = edition.data_folder()
        edition.set_edition(edition.CURATOR)
        self.assertNotEqual(a, edition.data_folder())

    def test_self_update_picks_own_package(self):
        zips = [Asset("UsagiGameLauncher-Windows-x64.zip", 1, "u1"),
                Asset("UsagiGameLauncher-Client-Windows-x64.zip", 1, "u2")]
        rel = Release("v9.0.0", "v9", "2026-10-01T00:00:00Z", False, "", "", zips)

        class C:
            def latest_release(self, *a, **k):
                return rel

        edition.set_edition(edition.CLIENT)
        self.assertIn("Client", selfupdate.find_update(C())[1].name)
        edition.set_edition(edition.CURATOR)
        self.assertNotIn("Client", selfupdate.find_update(C())[1].name)


# ------------------------------------------------------------- jogos de fora
class External(unittest.TestCase):
    def test_repo_id_is_unique_and_safe(self):
        from usagi_launcher import catalog
        a = catalog.external_repo("Azimuth!", set())
        self.assertEqual(a, "ext/azimuth")
        self.assertEqual(catalog.external_repo("Azimuth", {a}), "ext/azimuth-2")
        self.assertEqual(catalog.external_repo("???", set()), "ext/jogo")
        self.assertTrue(catalog.parse_repo(a))

    def test_entry_external_url_and_roundtrip(self):
        from usagi_launcher import catalog
        e = Entry("ext/azimuth", name="Azimuth", platform="Xbox One", link="https://x.itch.io/azimuth", source="user")
        self.assertTrue(e.external)
        self.assertEqual(e.url, "https://x.itch.io/azimuth")
        self.assertFalse(Entry("a/b").external)
        self.assertEqual(Entry("ext/semlink").url, "")
        back = catalog.Entry.from_dict(e.to_dict())
        self.assertEqual(back.link, e.link)
        self.assertIn("Xbox One", catalog.PLATFORMS)

    def test_published_keeps_https_link_only(self):
        doc = published.build([Entry("ext/a", name="A", link="https://x.itch.io/a"),
                               Entry("ext/b", name="B", link="http://x/b")])
        by = {e.key: e for e in published.parse(doc)}
        self.assertEqual(by["ext/a"].link, "https://x.itch.io/a")
        self.assertEqual(by["ext/b"].link, "")

    def test_external_links_reject_credentials_local_ips_and_unsafe_hosts(self):
        from usagi_launcher import catalog
        for value in (
            "http://example.com/game",
            "https://user:pass@example.com/game",
            "https://127.0.0.1/game",
            "https://10.0.0.8/game",
            "https://[::1]/game",
            "https://localhost/game",
            "https://printer.local/game",
            "https://example.com:8443/game",
            "https://example.com\\\\@127.0.0.1/game",
            "https://example.com/line\\nbreak",
        ):
            with self.subTest(value=value):
                self.assertEqual(catalog.safe_external_url(value), "")
        self.assertEqual(
            catalog.safe_external_url("https://x.itch.io/game"),
            "https://x.itch.io/game",
        )

    def test_external_entry_never_exposes_unsafe_link(self):
        from usagi_launcher import catalog
        entry = Entry("ext/game", name="Game", link="https://127.0.0.1/")
        self.assertEqual(entry.url, "")
        raw = {"schema": 1, "games": [{
            "repo": "ext/game", "name": "Game",
            "link": "https://user:pass@example.com/game",
            "homepage": "https://localhost/",
        }]}
        parsed = published.parse(raw)[0]
        self.assertEqual(parsed.link, "")
        self.assertEqual(parsed.homepage, "")


class ImportPlan(unittest.TestCase):
    def test_new_edited_removed_and_covers(self):
        local = [Entry("a/one", name="One"), Entry("a/two", name="Two"), Entry("a/gone", name="Gone")]
        remote = [Entry("a/one", name="One"), Entry("a/two", name="Dois", cover="https://x/c.jpg"),
                  Entry("ext/new", name="Novo", link="https://x.itch.io/n")]
        plan = published.import_plan(local, remote, {})
        self.assertEqual({e.key for e in plan["upsert"]}, {"a/two", "ext/new"})
        self.assertEqual(plan["remove"], ["a/gone"])
        self.assertEqual(plan["covers"], [("a/two", "https://x/c.jpg")])
        again = published.import_plan(remote, remote, {"a/two": "https://x/c.jpg"})
        self.assertEqual((again["upsert"], again["remove"], again["covers"]), ([], [], []))

    def test_link_change_counts(self):
        a = Entry("ext/x", name="X", link="https://a/")
        b = Entry("ext/x", name="X", link="https://b/")
        self.assertEqual(len(published.import_plan([a], [b])["upsert"]), 1)


# ------------------------------------------------------------------ GitLab
class GitLab(unittest.TestCase):
    def test_parse_links(self):
        from usagi_launcher import catalog
        self.assertEqual(catalog.parse_repo("https://gitlab.com/group/sub/proj"), "gl:group/sub/proj")
        self.assertEqual(catalog.parse_repo("https://gitlab.com/g/p/-/releases"), "gl:g/p")
        self.assertEqual(catalog.parse_repo("https://gitlab.com/g/p.git"), "gl:g/p")
        self.assertEqual(catalog.parse_repo("gl:g/p"), "gl:g/p")
        self.assertIsNone(catalog.parse_repo("https://gitlab.com/onlyone"))
        self.assertIsNone(catalog.parse_repo("https://gitlab.com/g/../etc"))
        self.assertEqual(catalog.parse_repo("o/r"), "o/r")
        self.assertEqual(catalog.parse_repo("https://github.com/o/r"), "o/r")

    def test_entry_helpers(self):
        e = Entry("gl:group/sub/proj")
        self.assertTrue(e.gitlab)
        self.assertFalse(e.external)
        self.assertEqual(e.url, "https://gitlab.com/group/sub/proj")
        self.assertEqual(e.name, "proj")
        self.assertFalse(Entry("o/r").gitlab)

    def test_release_conversion(self):
        from usagi_launcher import gitlab_api
        rels = [
            {"tag_name": "v2-rc", "upcoming_release": True, "released_at": "2026-10-02T00:00:00Z"},
            {"tag_name": "v1.0", "name": "Um", "description": "notas", "released_at": "2026-09-01T00:00:00Z",
             "_links": {"self": "https://gitlab.com/g/p/-/releases/v1.0"},
             "assets": {"links": [
                 {"name": "Game-Windows.zip", "url": "https://gitlab.com/g/p/-/package/x",
                  "direct_asset_url": "https://gitlab.com/g/p/-/releases/v1.0/downloads/Game-Windows.zip"},
                 {"name": "inseguro", "url": "http://x/y.zip"}], "sources": [{"format": "zip", "url": "u"}]}},
        ]
        stable = gitlab_api.pick_release(rels, True)
        self.assertEqual(stable.tag, "v1.0")
        self.assertEqual([a.name for a in stable.assets], ["Game-Windows.zip"])
        self.assertTrue(stable.assets[0].url.endswith("downloads/Game-Windows.zip"))
        self.assertFalse(stable.prerelease)
        only_pre = gitlab_api.pick_release(rels[:1], True)
        self.assertTrue(only_pre.prerelease)
        self.assertIsNone(gitlab_api.pick_release(rels[:1], False))

    def test_repo_info_shape(self):
        from usagi_launcher import gitlab_api
        info = gitlab_api.to_repo_info({"path_with_namespace": "g/p", "path": "p", "star_count": 7,
                                        "description": None, "topics": ["recomp"]})
        self.assertEqual((info["full_name"], info["stargazers_count"], info["description"]), ("gl:g/p", 7, ""))

    def test_client_routes_and_never_leaks_github_token(self):
        import requests
        from usagi_launcher.github_api import GitHubClient

        seen = []

        class Rec(requests.adapters.BaseAdapter):
            def send(self, request, **kw):
                seen.append((request.url, request.headers.get("Authorization")))
                r = requests.Response()
                r.status_code = 200
                r._content = b"[]" if "releases" in request.url else b'{"path_with_namespace":"g/p","star_count":3}'
                r._content_consumed = True
                r.headers["Content-Type"] = "application/json"
                r.url = request.url
                return r

            def close(self):
                pass

        s = requests.Session()
        s.mount("https://", Rec())
        c = GitHubClient("ghp_SEGREDO", session=s)
        self.assertEqual(c.repo_info("gl:g/p")["stargazers_count"], 3)
        self.assertIsNone(c.latest_release("gl:g/p"))
        c.repo_info("o/r")
        gl = [a for u, a in seen if "gitlab.com" in u]
        self.assertTrue(gl and all(a is None for a in gl), "token do GitHub não vai ao GitLab")
        self.assertTrue(any("projects/g%2Fp/releases" in u for u, _ in seen))
        gh = [a for u, a in seen if "api.github.com" in u]
        self.assertEqual(gh, ["Bearer ghp_SEGREDO"])

    def test_download_sends_token_only_to_github_hosts(self):
        from usagi_launcher.github_api import GitHubClient
        c = GitHubClient("ghp_SEGREDO")
        tmp = Path(tempfile.mkdtemp())
        c.session.get = lambda url, **kw: (_ for _ in ()).throw(RuntimeError(kw["headers"]))
        with mock.patch(
            "usagi_launcher.github_api.socket.getaddrinfo",
            return_value=[(2, 1, 6, "", ("93.184.216.34", 443))],
        ):
            for url, with_token in (("https://gitlab.com/x.zip", False), ("https://evil.example/x.zip", False),
                                    ("https://github.com/o/r/releases/download/v1/x.zip", True),
                                    ("https://objects.githubusercontent.com/x", True)):
                with self.assertRaises(RuntimeError) as cm:
                    c.download(url, tmp / "f.zip")
                headers = cm.exception.args[0]
                self.assertEqual("Authorization" in headers, not with_token, url)

    def test_download_rejects_declared_oversize_before_network(self):
        from usagi_launcher.github_api import GitHubClient, MAX_DOWNLOAD_BYTES
        c = GitHubClient("")
        called = []
        c.session.get = lambda *a, **k: called.append(a)
        with self.assertRaises(GitHubError):
            c.download("https://github.com/o/r/a.zip", Path(tempfile.mkdtemp()) / "a.zip",
                       expected_size=MAX_DOWNLOAD_BYTES + 1)
        self.assertEqual(called, [])

    def test_download_rejects_stream_over_limit_and_removes_partial(self):
        from unittest.mock import patch
        from usagi_launcher.github_api import GitHubClient

        class Response:
            status_code = 200
            ok = True
            headers = {}
            def __enter__(self): return self
            def __exit__(self, *args): return False
            def iter_content(self, size):
                yield b"x" * 6
                yield b"x" * 5

        c = GitHubClient("")
        c.session.get = lambda *a, **k: Response()
        tmp = Path(tempfile.mkdtemp())
        dest = tmp / "oversize.zip"
        with patch("usagi_launcher.github_api.MAX_DOWNLOAD_BYTES", 10):
            with self.assertRaises(GitHubError):
                c.download("https://github.com/o/r/a.zip", dest)
        self.assertFalse(dest.exists())
        self.assertFalse(dest.with_name(dest.name + ".part").exists())

    def test_published_accepts_gitlab_entries(self):
        doc = published.build([Entry("gl:g/sub/p", name="P")])
        self.assertEqual(published.parse(doc)[0].repo, "gl:g/sub/p")

    def test_readme_image_urls_for_gitlab(self):
        from usagi_launcher import covers
        url = covers.readme_image_url("![x](docs/shot.png)", "gl:g/p")
        self.assertEqual(url, "https://gitlab.com/g/p/-/raw/HEAD/docs/shot.png")


# ------------------------------------------------------------------ cofre
class Secrets(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.path = self.tmp / "settings.json"

    def test_secrets_leave_the_file(self):
        v = vault.MemoryBackend()
        s = Settings(self.path, backend=v)
        s.set("github_token", "ghp_secret")
        s.set("steamgriddb_key", "k")
        s.set("install_dir", "D:/Jogos")
        s.save()
        raw = json.loads(self.path.read_text())
        self.assertEqual(raw["github_token"], "")
        self.assertNotIn("ghp_secret", self.path.read_text())
        self.assertEqual(raw["install_dir"], "D:/Jogos")
        again = Settings(self.path, backend=v)
        self.assertEqual(again.get("github_token"), "ghp_secret")
        self.assertEqual(again.get("steamgriddb_key"), "k")

    def test_plaintext_is_migrated(self):
        self.path.write_text(json.dumps({"github_token": "old", "igdb_client_secret": "s"}))
        v = vault.MemoryBackend()
        s = Settings(self.path, backend=v)
        self.assertFalse(s.secrets_protected())
        self.assertEqual(s.get("github_token"), "old")
        s.save()
        self.assertTrue(s.secrets_protected())
        self.assertEqual(v.get("github_token"), "old")
        self.assertEqual(json.loads(self.path.read_text())["github_token"], "")


    def test_no_vault_keeps_file(self):
        s = Settings(self.path, backend=None)
        s.set("github_token", "x")
        s.save()
        self.assertEqual(json.loads(self.path.read_text())["github_token"], "x")
        self.assertFalse(s.secrets_protected())

    def test_failing_vault_falls_back_to_file(self):
        class Broken(vault.MemoryBackend):
            def set(self, name, value):
                return False

        s = Settings(self.path, backend=Broken())
        s.set("github_token", "x")
        s.save()
        self.assertEqual(json.loads(self.path.read_text())["github_token"], "x")
        self.assertFalse(s.secrets_protected())

    def test_clearing_deletes_from_vault(self):
        v = vault.MemoryBackend()
        s = Settings(self.path, backend=v)
        s.set("github_token", "x")
        s.save()
        s.set("github_token", "")
        s.save()
        self.assertIsNone(v.get("github_token"))
        self.assertEqual(Settings(self.path, backend=v).get("github_token"), "")

    def test_all_secret_keys_are_known_defaults(self):
        s = Settings(self.path, backend=None)
        for k in SECRET_KEYS:
            self.assertIn(k, s._data)


# ---------------------------------------------------- catálogo publicado
def sample_entries():
    return [
        Entry("a/Zelda", name="Zelda", platform="N64", description="d", cover_title="Zelda"),
        Entry("b/Hot", name="Hot", platform="Xbox", adult=True, notes="n", asset_hint="win"),
    ]


class Published(unittest.TestCase):
    def test_build_and_parse_roundtrip(self):
        doc = published.build(sample_entries(), {"a/zelda": "covers/a_zelda.png"})
        entries = published.parse(doc)
        by = {e.key: e for e in entries}
        self.assertEqual(set(by), {"a/zelda", "b/hot"})
        self.assertTrue(by["b/hot"].adult)
        self.assertEqual(by["b/hot"].asset_hint, "win")
        self.assertEqual(by["a/zelda"].cover, published.CATALOG_URL.rsplit("/", 1)[0] + "/covers/a_zelda.png")
        self.assertEqual(by["a/zelda"].source, "catalog")

    def test_build_does_not_leak_local_state(self):
        e = Entry("a/b", name="B", stars=99, pushed_at="x", created_at="y", cover="C:/Users/me/cover.png")
        g = published.build([e])["games"][0]
        for k in ("stars", "pushed_at", "created_at", "source"):
            self.assertNotIn(k, g)
        self.assertNotIn("cover", g)  # caminho local nunca é publicado

    def test_parse_rejects_bad_documents(self):
        for bad in (None, [], {"schema": 2, "games": []}, {"schema": 1, "games": "x"}):
            with self.assertRaises(published.CatalogError):
                published.parse(bad)

    def test_remote_asset_hints_are_literal_and_bounded(self):
        doc = {"schema": 1, "games": [
            {"repo": "a/safe", "asset_hint": "portable"},
            {"repo": "a/pattern", "asset_hint": "^(a+)+$"},
            {"repo": "a/too-long", "asset_hint": "x" * 101},
        ]}
        by = {entry.key: entry for entry in published.parse(doc)}
        self.assertEqual(by["a/safe"].asset_hint, "portable")
        self.assertEqual(by["a/pattern"].asset_hint, "")
        self.assertEqual(by["a/too-long"].asset_hint, "")

    def test_parse_skips_bad_entries_and_dedupes(self):
        doc = {"schema": 1, "games": [
            {"repo": "ok/one", "name": "One"}, {"repo": "OK/One"}, {"repo": "not a repo"},
            "string", {"repo": "x/y", "asset_hint": "(unclosed"},
            {"repo": "p/q", "cover": "http://insecure/x.png"},
            {"repo": "r/s", "cover": "file:///etc/passwd"},
            {"repo": "t/u", "cover": "../../evil.png"},
            {"repo": "v/w", "cover": "https://images.igdb.com/a.jpg", "homepage": "javascript:alert(1)"},
        ]}
        by = {e.key: e for e in published.parse(doc)}
        self.assertEqual(set(by), {"ok/one", "x/y", "p/q", "r/s", "t/u", "v/w"})
        self.assertEqual(by["x/y"].asset_hint, "")
        self.assertEqual(by["p/q"].cover, "")
        self.assertEqual(by["r/s"].cover, "")
        self.assertEqual(by["t/u"].cover, "")
        self.assertEqual(by["v/w"].cover, "https://images.igdb.com/a.jpg")
        self.assertEqual(by["v/w"].homepage, "")

    def test_write_folder_ignores_unsafe_cover_names(self):
        tmp = Path(tempfile.mkdtemp())
        doc = published.build(sample_entries())
        out = published.write_folder(tmp, doc, {"covers/ok.png": b"x", "../escape.png": b"y",
                                                "covers/../../e2.png": b"z"})
        self.assertTrue(out.is_file())
        self.assertTrue((tmp / "covers" / "ok.png").is_file())
        self.assertFalse((tmp.parent / "escape.png").exists())

    def test_write_folder_rejects_symlinked_covers_directory(self):
        tmp = Path(tempfile.mkdtemp())
        dest = tmp / "catalog"
        dest.mkdir()
        outside = tmp / "outside"
        outside.mkdir()
        sentinel = outside / "ok.png"
        sentinel.write_bytes(b"keep")
        (dest / "covers").symlink_to(outside, target_is_directory=True)
        with self.assertRaises(OSError):
            published.write_folder(dest, published.build(sample_entries()), {"covers/ok.png": b"overwrite"})
        self.assertEqual(sentinel.read_bytes(), b"keep")

    def test_write_folder_rejects_symlinked_catalog_destination(self):
        tmp = Path(tempfile.mkdtemp())
        outside = tmp / "outside"
        outside.mkdir()
        link = tmp / "catalog"
        link.symlink_to(outside, target_is_directory=True)
        with self.assertRaises(OSError):
            published.write_folder(link, published.build(sample_entries()), {"covers/ok.png": b"x"})
        self.assertFalse((outside / "covers").exists())

    def test_write_folder_rejects_symlinked_ancestor_before_creating_destination(self):
        tmp = Path(tempfile.mkdtemp())
        outside = tmp / "outside"
        outside.mkdir()
        linked_parent = tmp / "linked-parent"
        try:
            linked_parent.symlink_to(outside, target_is_directory=True)
        except (OSError, NotImplementedError):
            self.skipTest("sem suporte a symlink")
        dest = linked_parent / "catalog"
        with self.assertRaises(OSError):
            published.write_folder(dest, published.build(sample_entries()), {"covers/ok.png": b"x"})
        self.assertFalse((outside / "catalog").exists())

    def test_remote_refresh_cache_and_304(self):
        tmp = Path(tempfile.mkdtemp())
        doc = published.build(sample_entries())
        s = Session(Resp(200, doc, {"ETag": 'W/"1"'}), Resp(304, None, content=b""))
        rc = published.RemoteCatalog(tmp / "c.json", session=s)
        entries, msg = rc.refresh()
        self.assertEqual(len(entries), 2)
        self.assertIn("2 jogos", msg)
        self.assertEqual(len(rc.cached()[0]), 2)
        none, msg2 = rc.refresh()
        self.assertIsNone(none)
        self.assertEqual(s.calls[1][2]["headers"]["If-None-Match"], 'W/"1"')

    def test_remote_errors_keep_cache(self):
        import requests
        tmp = Path(tempfile.mkdtemp())
        doc = published.build(sample_entries())
        rc = published.RemoteCatalog(tmp / "c.json", session=Session(Resp(200, doc)))
        rc.refresh()
        for resp in (requests.ConnectionError("x"), Resp(404, {}), Resp(500, {}),
                     Resp(200, {"schema": 9, "games": []}), Resp(200, None, content=b"not json"),
                     Resp(200, {}, content=b"x" * (published.MAX_BYTES + 1))):
            rc2 = published.RemoteCatalog(tmp / "c.json", session=Session(resp))
            got, msg = rc2.refresh()
            self.assertIsNone(got, msg)
            self.assertEqual(len(rc2.cached()[0]), 2)  # a cópia boa continua valendo

    def test_publish_creates_updates_and_skips(self):
        new_blob, same_blob = b"novo", b"igual"
        s = Session(
            Resp(404, {}),  # catalog.json não existe
            Resp(201, {}),
            Resp(200, {"sha": "abc", "content": base64.b64encode(same_blob).decode()}),  # igual: pula
            Resp(200, {"sha": "def", "content": base64.b64encode(b"antigo").decode()}),
            Resp(200, {}),
        )
        n = published.publish_to_github("tok", {"catalog/catalog.json": new_blob,
                                                "catalog/covers/a.png": same_blob,
                                                "catalog/covers/b.png": new_blob}, "msg", session=s)
        self.assertEqual(n, 2)
        puts = [c for c in s.calls if c[0] == "PUT"]
        self.assertNotIn("sha", puts[0][2]["json"])
        self.assertEqual(puts[1][2]["json"]["sha"], "def")
        self.assertEqual(s.headers["Authorization"], "Bearer tok")

    def test_publish_needs_token_and_reports_denied(self):
        with self.assertRaises(published.CatalogError):
            published.publish_to_github("", {"a": b"x"}, "m", session=Session())
        with self.assertRaises(published.CatalogError) as cm:
            published.publish_to_github("t", {"a": b"x"}, "m", session=Session(Resp(404, {}), Resp(403, {})))
        self.assertIn("permissão", str(cm.exception))


# --------------------------------------------------- tempo, status e notas
class FakeSettings:
    def __init__(self):
        self.d = {}

    def get(self, k):
        return self.d.get(k)

    def set(self, k, v):
        self.d[k] = v


class FakeProc:
    def __init__(self):
        import threading
        self.done = threading.Event()

    def wait(self):
        self.done.wait(5)


class Tracking(unittest.TestCase):
    def test_format(self):
        self.assertEqual(tracking.fmt_playtime(0), "0 min")
        self.assertEqual(tracking.fmt_playtime(30), "menos de 1 min")
        self.assertEqual(tracking.fmt_playtime(25 * 60), "25 min")
        self.assertEqual(tracking.fmt_playtime(3600), "1 h")
        self.assertEqual(tracking.fmt_playtime(3600 * 2 + 5 * 60), "2 h 05 min")

    def test_status_and_note(self):
        s = FakeSettings()
        tracking.set_meta(s, "A/B", status="playing", note="  gostei  ")
        self.assertEqual(tracking.status_of(s, "a/b"), "playing")
        self.assertEqual(tracking.note_of(s, "a/b"), "gostei")
        tracking.set_meta(s, "a/b", status="invalido")
        self.assertEqual(tracking.status_of(s, "a/b"), "")
        tracking.set_meta(s, "a/b", note="")
        self.assertEqual(s.get("game_meta"), {})  # sem nada, a entrada some

    def test_tracker_credits_when_game_closes(self):
        import time
        clock = [100.0]
        got = []
        t = tracking.PlayTracker(lambda r, secs: got.append((r, secs)), clock=lambda: clock[0])
        p = FakeProc()
        self.assertTrue(t.track("a/b", p))
        self.assertTrue(t.is_running("a/b"))
        clock[0] = 100.0 + 600
        p.done.set()
        for _ in range(100):
            if got:
                break
            time.sleep(0.02)
        self.assertEqual(got, [("a/b", 600.0)])
        self.assertFalse(t.is_running("a/b"))

    def test_short_sessions_and_elevated_launch_are_ignored(self):
        import time
        got = []
        clock = [0.0]
        t = tracking.PlayTracker(lambda r, s: got.append(s), clock=lambda: clock[0])
        p = FakeProc()
        t.track("a/b", p)
        clock[0] = 3
        p.done.set()
        time.sleep(0.2)
        self.assertEqual(got, [])
        self.assertFalse(t.track("x/y", None))

    def test_stop_all_credits_and_prevents_double_count(self):
        import time
        clock = [0.0]
        got = []
        t = tracking.PlayTracker(lambda r, s: got.append(s), clock=lambda: clock[0])
        p = FakeProc()
        t.track("a/b", p)
        clock[0] = 120
        self.assertEqual(t.stop_all(), {"a/b": 120})
        p.done.set()
        time.sleep(0.2)
        self.assertEqual(got, [])  # a thread não conta de novo

    def test_library_playtime_and_versions(self):
        lib = Library(Path(tempfile.mkdtemp()) / "l.json")
        lib.record_install("a/b", "B", "v1", "/g/v1", "/g/v1/b.exe", "/g")
        lib.record_install("a/b", "B", "v2", "/g/v2", "/g/v2/b.exe", "/g")
        lib.add_playtime("a/b", 90)
        lib.add_playtime("a/b", 30)
        self.assertEqual(lib.get("a/b")["playtime"], 120)
        self.assertTrue(lib.use_version("a/b", "v1"))
        rec = lib.get("a/b")
        self.assertEqual((rec["version"], rec["folder"], rec["exe"]), ("v1", "/g/v1", "/g/v1/b.exe"))
        self.assertFalse(lib.use_version("a/b", "v9"))
        self.assertFalse(lib.use_version("x/y", "v1"))
        again = Library(lib.path)
        self.assertEqual(again.get("a/b")["version"], "v1")

    def test_sort_by_playtime_and_status(self):
        class R:
            def __init__(self, name, rec=None, status=""):
                self.entry = Entry("a/" + name, name=name)
                self.rec, self.status, self.release = rec, status, None

        rows = [R("c"), R("a", {"playtime": 60}), R("b", {"playtime": 600})]
        out = sorting.sort_rows(rows, "playtime", lambda k: False)
        self.assertEqual([r.entry.name for r in out], ["b", "a", "c"])
        rows = [R("a", status="done"), R("b", status="playing"), R("c"), R("d", status="want")]
        out = sorting.sort_rows(rows, "status", lambda k: False)
        self.assertEqual([r.entry.name for r in out], ["b", "d", "a", "c"])


class Novidades(unittest.TestCase):
    def test_sort_added_last_first(self):
        class R:
            def __init__(self, name, added=""):
                self.entry = Entry("a/" + name, name=name)
                self.added, self.rec, self.release, self.status = added, None, None, ""

        rows = [R("a", "2026-10-01T10:00:00"), R("b"), R("c", "2026-11-02T09:00:00"), R("d", "2026-10-20T08:00:00")]
        out = sorting.sort_rows(rows, "added_new", lambda k: False)
        self.assertEqual([r.entry.name for r in out], ["c", "d", "a", "b"])
        self.assertIn("added_new", sorting.MODE_KEYS)

    def test_added_at_published_and_validated(self):
        doc = published.build([Entry("a/x", name="X", added_at="2026-11-02T09:00:00"), Entry("a/y", name="Y")])
        self.assertNotIn("added_at", [g for g in doc["games"] if g["repo"] == "a/y"][0])
        by = {e.key: e for e in published.parse(doc)}
        self.assertEqual(by["a/x"].added_at, "2026-11-02T09:00:00")
        bad = {"schema": 1, "games": [{"repo": "a/z", "added_at": "ontem"}]}
        self.assertEqual(published.parse(bad)[0].added_at, "")


# ------------------------------------------------------------------ atalhos
class Steam(unittest.TestCase):
    def test_roundtrip_and_no_duplicate(self):
        data, added = shortcuts.add_to_vdf(None, "Zelda", "C:/g/z.exe", "C:/g", "-fullscreen")
        self.assertTrue(added)
        parsed = shortcuts.parse_vdf(data)
        item = parsed["shortcuts"]["0"]
        self.assertEqual(item["AppName"], "Zelda")
        self.assertEqual(item["Exe"], '"C:/g/z.exe"')
        self.assertEqual(item["StartDir"], '"C:/g"')
        self.assertEqual(item["LaunchOptions"], "-fullscreen")
        self.assertTrue(item["appid"] & 0x80000000)
        self.assertEqual(shortcuts.dump_vdf(parsed), data)
        again, added2 = shortcuts.add_to_vdf(data, "Zelda", "C:/g/z.exe", "C:/g")
        self.assertFalse(added2)
        self.assertEqual(again, data)
        more, added3 = shortcuts.add_to_vdf(data, "Mario", "C:/g/m.exe", "C:/g")
        self.assertTrue(added3)
        self.assertEqual(list(shortcuts.parse_vdf(more)["shortcuts"]), ["0", "1"])

    def test_keeps_other_shortcuts_untouched(self):
        existing = shortcuts.dump_vdf({"shortcuts": {"0": {"appid": 5, "AppName": "Outro", "Exe": '"x.exe"',
                                                           "tags": {"0": "fav"}}}})
        new, added = shortcuts.add_to_vdf(existing, "Zelda", "C:/g/z.exe", "C:/g")
        parsed = shortcuts.parse_vdf(new)
        self.assertTrue(added)
        self.assertEqual(parsed["shortcuts"]["0"]["tags"]["0"], "fav")
        self.assertEqual(parsed["shortcuts"]["0"]["AppName"], "Outro")

    def test_corrupt_file_is_refused(self):
        with self.assertRaises(shortcuts.ShortcutError):
            shortcuts.add_to_vdf(b"\x05garbage", "A", "C:/a.exe", "C:/")
        with self.assertRaises(shortcuts.ShortcutError):
            shortcuts.parse_vdf(b"\x00shortcuts")  # truncado

    def test_add_to_steam_backs_up_and_writes_each_account(self):
        base = Path(tempfile.mkdtemp())
        exe = base / "g" / "z.exe"
        exe.parent.mkdir()
        exe.write_bytes(b"MZ")
        cfg = base / "userdata" / "1234" / "config"
        cfg.mkdir(parents=True)
        original = shortcuts.dump_vdf({"shortcuts": {}})
        (cfg / "shortcuts.vdf").write_bytes(original)
        (base / "userdata" / "5678").mkdir()  # conta sem arquivo ainda
        (base / "userdata" / "0").mkdir()  # pasta especial: ignorada
        changed = shortcuts.add_to_steam("Zelda", exe, base=base, running=False)
        self.assertEqual(len(changed), 2)
        baks = list(cfg.glob("shortcuts.vdf.usagi-*.bak"))
        self.assertEqual(len(baks), 1)
        self.assertEqual(baks[0].read_bytes(), original)
        self.assertIn("Zelda", shortcuts.parse_vdf((cfg / "shortcuts.vdf").read_bytes())["shortcuts"]["0"]["AppName"])
        self.assertFalse((base / "userdata" / "0" / "config").exists())
        self.assertEqual(shortcuts.add_to_steam("Zelda", exe, base=base, running=False), [])

    def test_refuses_while_steam_runs_or_missing(self):
        base = Path(tempfile.mkdtemp())
        exe = base / "z.exe"
        exe.write_bytes(b"MZ")
        (base / "userdata" / "1").mkdir(parents=True)
        with self.assertRaises(shortcuts.ShortcutError):
            shortcuts.add_to_steam("Z", exe, base=base, running=True)
        with self.assertRaises(shortcuts.ShortcutError):
            shortcuts.add_to_steam("Z", base / "nao.exe", base=base, running=False)
        with self.assertRaises(shortcuts.ShortcutError):
            shortcuts.add_to_steam("Z", exe, base=Path(tempfile.mkdtemp()), running=False)

    def test_desktop_shortcut_off_windows_is_clear_error(self):
        if sys.platform != "win32":
            with self.assertRaises(shortcuts.ShortcutError):
                shortcuts.create_desktop_shortcut("Z", __file__)

    def test_file_name_is_cleaned(self):
        self.assertEqual(shortcuts._safe_file_name('Zelda: "MM" / 64?'), "Zelda MM 64")
        self.assertEqual(shortcuts._safe_file_name("..."), "Jogo")


# ------------------------------------------------------------------- reparo
class FakeClient:
    def __init__(self, payload):
        self.payload = payload

    def download(self, url, dest, progress=None, cancel=None, expected_size=0):
        Path(dest).parent.mkdir(parents=True, exist_ok=True)
        Path(dest).write_bytes(self.payload)
        return Path(dest)


def zip_bytes(files):
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        for n, c in files.items():
            z.writestr(n, c)
    return buf.getvalue()


class Repair(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.folder = self.tmp / "game" / "v1"
        (self.folder / "saves").mkdir(parents=True)
        (self.folder / "game.exe").write_bytes(b"CORRUPTED")
        (self.folder / "saves" / "slot1.sav").write_bytes(b"MEU PROGRESSO")
        (self.folder / "config.ini").write_text("meu ajuste")
        self.downloads = self.tmp / "dl"

    def _run(self, payload, digest=""):
        asset = Asset("Game-Windows.zip", len(payload), "u", digest=digest)
        rel = Release("v1", "v1", "", False, "", "", [asset])
        return installer.repair(FakeClient(payload), rel, asset, self.folder, self.downloads)

    def test_restores_binaries_keeps_saves(self):
        payload = zip_bytes({"game.exe": b"GOOD", "saves/slot1.sav": b"VAZIO", "data/new.pak": b"P",
                             "config.ini": "padrao"})
        n = self._run(payload)
        self.assertEqual((self.folder / "game.exe").read_bytes(), b"GOOD")
        self.assertEqual((self.folder / "saves" / "slot1.sav").read_bytes(), b"MEU PROGRESSO")
        self.assertEqual((self.folder / "data" / "new.pak").read_bytes(), b"P")
        self.assertEqual((self.folder / "config.ini").read_text(), "padrao")  # configs voltam ao padrão
        self.assertEqual(n, 3)
        self.assertFalse(self.folder.with_name("v1.reparo").exists())
        self.assertEqual(list(self.downloads.glob("*")), [])

    def test_bad_checksum_changes_nothing(self):
        payload = zip_bytes({"game.exe": b"GOOD"})
        with self.assertRaises(InstallError):
            self._run(payload, digest="sha256:" + "0" * 64)
        self.assertEqual((self.folder / "game.exe").read_bytes(), b"CORRUPTED")

    def test_good_checksum_passes(self):
        payload = zip_bytes({"game.exe": b"GOOD"})
        self._run(payload, digest="sha256:" + hashlib.sha256(payload).hexdigest())
        self.assertEqual((self.folder / "game.exe").read_bytes(), b"GOOD")

    def test_unsafe_zip_changes_nothing(self):
        payload = zip_bytes({"../evil.exe": b"X"})
        with self.assertRaises(InstallError):
            self._run(payload)
        self.assertFalse((self.tmp / "game" / "evil.exe").exists())
        self.assertEqual((self.folder / "game.exe").read_bytes(), b"CORRUPTED")


if __name__ == "__main__":
    unittest.main()
