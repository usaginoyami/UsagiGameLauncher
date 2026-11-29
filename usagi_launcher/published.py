"""Catálogo curado: o curador publica, o cliente recebe.

Formato (catalog/catalog.json no repositório):
    {"schema": 1, "updated": "...", "games": [{"repo", "name", "platform", "target", "description",
     "notes", "asset_hint", "homepage", "cover_title", "adult", "cover": "covers/x.jpg"}]}
`cover` é um caminho relativo (ao catalog.json) ou um link https.
`target` (portado para) é texto com uma ou mais plataformas separadas por vírgula ("Windows, Switch");
vazio quer dizer só Windows. Quem lê também aceita uma lista JSON.
"""
from __future__ import annotations

import base64
import json
import re
import time
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import urljoin, urlparse

import requests

from . import catalog
from .jsonio import load_json, save_json
from .errors import GitHubError
from .github_api import GitHubClient

SCHEMA = 1
REPO = "usaginoyami/UsagiGameLauncher"
BRANCH = "main"
DIR = "catalog"
CATALOG_URL = f"https://raw.githubusercontent.com/{REPO}/{BRANCH}/{DIR}/catalog.json"
MAX_BYTES = 5 * 1024 * 1024
MAX_GAMES = 3000
_FIELDS = ("repo", "name", "platform", "target", "description", "notes", "asset_hint",
           "homepage", "cover_title", "link", "added_at")
_SAFE_COVER = re.compile(r"^covers/[A-Za-z0-9._-]{1,80}\.(?:jpg|png|webp|gif)$")
_REMOTE_ASSET_HINT = re.compile(r"^[A-Za-z0-9][A-Za-z0-9 _.-]{0,99}$")


class CatalogError(Exception):
    pass


def cover_file_name(key: str, ext: str) -> str:
    return "covers/" + re.sub(r"[^a-z0-9._-]", "_", key.lower())[:70] + "." + ext


def build(entries: list[catalog.Entry], covers: dict[str, str] | None = None) -> dict:
    """`covers` mapeia a chave do jogo ao caminho relativo da capa que será publicada."""
    covers = covers or {}
    games = []
    for e in entries:
        item = {f: getattr(e, f) for f in _FIELDS}
        item["adult"] = bool(e.adult)
        if not item["added_at"]:
            del item["added_at"]
        cover = covers.get(e.key) or (e.cover if e.cover.lower().startswith("https://") else "")
        if cover:
            item["cover"] = cover
        games.append(item)
    games.sort(key=lambda g: g["name"].casefold())
    return {"schema": SCHEMA, "updated": datetime.now(timezone.utc).isoformat(timespec="seconds"),
            "games": games}


def _reject_export_link(path: Path) -> None:
    """Impede que a exportação atravesse symlinks ou junctions no destino."""
    import stat

    path = Path(path)
    # Verifica toda a cadeia antes de mkdir(parents=True): validar apenas a
    # pasta final deixa passar um ancestral que redireciona a exportação.
    for current in reversed((path, *path.parents)):
        try:
            info = current.lstat()
        except FileNotFoundError:
            continue
        attrs = getattr(info, "st_file_attributes", 0)
        reparse = getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400)
        if stat.S_ISLNK(info.st_mode) or attrs & reparse:
            raise OSError(f"Destino de exportação contém link ou junction: {current}")
        if not stat.S_ISDIR(info.st_mode):
            raise OSError(f"Destino de exportação não é uma pasta: {current}")


def write_folder(dest: Path, data: dict, cover_bytes: dict[str, bytes]) -> Path:
    """Grava catalog.json e covers/ numa pasta pronta para copiar para o repositório."""
    import os
    import tempfile

    dest = Path(dest)
    # Validate the full path before mkdir(parents=True), which would follow
    # a symlinked ancestor and create the destination outside the chosen tree.
    _reject_export_link(dest)
    dest.mkdir(parents=True, exist_ok=True)
    _reject_export_link(dest)
    covers_dir = dest / "covers"
    _reject_export_link(covers_dir)
    covers_dir.mkdir(exist_ok=True)
    _reject_export_link(covers_dir)

    for rel, blob in cover_bytes.items():
        if not _SAFE_COVER.fullmatch(rel):
            continue
        target = dest / rel
        fd, temp_name = tempfile.mkstemp(prefix=f".{target.name}.", suffix=".tmp", dir=covers_dir)
        temp = Path(temp_name)
        try:
            with os.fdopen(fd, "wb") as stream:
                stream.write(blob)
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(temp, target)
        finally:
            try:
                temp.unlink()
            except FileNotFoundError:
                pass
    save_json(dest / "catalog.json", data)
    return dest / "catalog.json"


# ---------------------------------------------------------------- leitura (cliente)
def _clean_cover(value: object, base_url: str) -> str:
    if not isinstance(value, str) or not value:
        return ""
    url = urljoin(base_url, value) if _SAFE_COVER.match(value) else value
    parsed = urlparse(url)
    return url if parsed.scheme == "https" and parsed.netloc else ""


def _clean_target(value: object) -> str:
    """Aceita "Switch", "Windows, Android" ou uma lista; grava sempre como texto separado por vírgula."""
    if isinstance(value, list):
        return catalog.join_targets(value[:catalog.MAX_TARGETS])
    if isinstance(value, str):
        return catalog.join_targets(value[:300])
    return ""


def _clean_date(value: object) -> str:
    text = str(value or "")[:32]
    return text if re.match(r"^\d{4}-\d{2}-\d{2}", text) else ""


def parse(raw: object, base_url: str = CATALOG_URL) -> list[catalog.Entry]:
    """Valida o JSON recebido e devolve as entradas. Ignora o que estiver malformado."""
    if not isinstance(raw, dict) or raw.get("schema") != SCHEMA:
        raise CatalogError("Formato de catálogo desconhecido.")
    games = raw.get("games")
    if not isinstance(games, list) or len(games) > MAX_GAMES:
        raise CatalogError("Catálogo inválido.")
    out: list[catalog.Entry] = []
    seen: set[str] = set()
    for g in games:
        if not isinstance(g, dict):
            continue
        repo = catalog.parse_repo(str(g.get("repo", "")))
        if not repo or repo.lower() in seen:
            continue
        seen.add(repo.lower())
        # O catálogo remoto não pode fornecer regex arbitrária: padrões com
        # quantificadores aninhados podem travar a interface (ReDoS). Aqui o
        # campo é uma dica literal; regex continua disponível no catálogo local.
        raw_hint = g.get("asset_hint", "")
        hint = raw_hint.strip() if isinstance(raw_hint, str) else ""
        if not _REMOTE_ASSET_HINT.fullmatch(hint):
            hint = ""
        e = catalog.Entry(
            repo=repo,
            name=str(g.get("name", ""))[:80],
            platform=str(g.get("platform") or "Outros")[:30],
            target=_clean_target(g.get("target", "")),
            description=str(g.get("description", ""))[:600],
            notes=str(g.get("notes", ""))[:400],
            asset_hint=hint,
            homepage=catalog.safe_external_url(str(g.get("homepage", ""))[:200]),
            cover_title=str(g.get("cover_title", ""))[:80],
            added_at=_clean_date(g.get("added_at")),
            link=catalog.safe_external_url(g.get("link", "")),
            cover=_clean_cover(g.get("cover"), base_url),
            adult=bool(g.get("adult")),
            source="catalog",
        )
        out.append(e)
    return out


class RemoteCatalog:
    """Baixa o catálogo publicado, guarda cópia em disco e usa a cópia se estiver sem rede."""

    def __init__(self, cache_path: Path, url: str = CATALOG_URL, session=None):
        self.cache_path = Path(cache_path)
        self.url = url
        self.session = session or requests.Session()
        self.session.headers.setdefault("User-Agent", "UsagiGameLauncher")

    def cached(self) -> tuple[list[catalog.Entry], str]:
        data = load_json(self.cache_path, {})
        try:
            return parse(data.get("catalog"), self.url), str(data.get("updated", ""))
        except (CatalogError, AttributeError):
            return [], ""

    def refresh(self, force: bool = False) -> tuple[list[catalog.Entry] | None, str]:
        """(entradas, mensagem). entradas=None quando nada mudou ou deu erro."""
        stored = load_json(self.cache_path, {})
        headers = {}
        if not force and isinstance(stored, dict) and stored.get("etag"):
            headers["If-None-Match"] = stored["etag"]
        response = None
        current = self.url
        try:
            for redirect_count in range(6):
                GitHubClient._validate_download_url(current)
                response = self.session.get(
                    current, headers=headers, timeout=(10, 20), stream=True,
                    allow_redirects=False,
                )
                if response.status_code not in (301, 302, 303, 307, 308):
                    break
                location = response.headers.get("Location")
                response.close()
                if not location or redirect_count >= 5:
                    return None, "Redirecionamento do catálogo inválido ou excessivo."
                current = urljoin(current, location)
            else:
                return None, "Redirecionamento do catálogo excessivo."

            if response.status_code == 304:
                return None, "Catálogo em dia."
            if response.status_code == 404:
                return None, "O catálogo ainda não foi publicado."
            if not response.ok:
                return None, f"Não consegui baixar o catálogo (HTTP {response.status_code})."
            length = response.headers.get("Content-Length")
            if length and length.isdigit() and int(length) > MAX_BYTES:
                return None, "Catálogo grande demais; ignorado."

            content = bytearray()
            for chunk in response.iter_content(64 * 1024):
                if chunk:
                    content.extend(chunk)
                    if len(content) > MAX_BYTES:
                        return None, "Catálogo grande demais; ignorado."
            data = json.loads(bytes(content))
            entries = parse(data, self.url)
            etag = response.headers.get("ETag", "")
        except requests.RequestException as e:
            return None, f"Sem conexão para atualizar o catálogo ({e.__class__.__name__})."
        except GitHubError:
            return None, "Download do catálogo recusado: destino HTTPS público inválido."
        except (ValueError, CatalogError) as e:
            return None, f"Catálogo recebido é inválido: {e}"
        finally:
            if response is not None:
                response.close()

        save_json(self.cache_path, {"etag": etag, "ts": time.time(),
                                    "updated": str(data.get("updated", "")), "catalog": data})
        return entries, f"Catálogo atualizado: {len(entries)} jogos."


# ------------------------------------------------------------ publicação (curador)
def publish_to_github(token: str, files: dict[str, bytes], message: str,
                      repo: str = REPO, branch: str = BRANCH, session=None) -> int:
    """Envia os arquivos (caminho no repositório → bytes) pela API de conteúdo do GitHub.
    Devolve quantos arquivos mudaram. Precisa de um token com permissão de escrita em Contents."""
    if not token:
        raise CatalogError("Informe um token do GitHub com permissão de escrita (Configurações).")
    s = session or requests.Session()
    s.headers.update({"Authorization": f"Bearer {token}", "Accept": "application/vnd.github+json",
                      "User-Agent": "UsagiGameLauncher"})
    changed = 0
    for path, blob in files.items():
        url = f"https://api.github.com/repos/{repo}/contents/{path}"
        r = s.get(url, params={"ref": branch}, timeout=20)
        sha = ""
        if r.status_code == 200:
            info = r.json()
            sha = info.get("sha", "")
            try:
                if base64.b64decode(info.get("content", "")) == blob:
                    continue  # igual ao que já está publicado
            except ValueError:
                pass
        elif r.status_code not in (404,):
            raise CatalogError(f"GitHub respondeu {r.status_code} ao ler {path}.")
        body = {"message": message, "content": base64.b64encode(blob).decode(), "branch": branch}
        if sha:
            body["sha"] = sha
        w = s.put(url, json=body, timeout=60)
        if w.status_code == 401 or w.status_code == 403:
            raise CatalogError("O GitHub recusou a gravação: confira se o token tem permissão de "
                               "escrita em Contents deste repositório.")
        if not w.ok:
            raise CatalogError(f"Falha ao publicar {path} (HTTP {w.status_code}).")
        changed += 1
    return changed


# ------------------------------------------------- importar edições feitas no celular
_COMPARE = _FIELDS[:-1] + ("adult",)  # tudo que o curador edita, menos o link (comparado à parte)


def import_plan(local: list[catalog.Entry], remote: list[catalog.Entry],
                known_covers: dict[str, str] | None = None) -> dict:
    """Compara o catálogo publicado com o do curador (desktop).

    Devolve {"upsert": [Entry], "remove": [chave], "covers": [(chave, url)]}:
    jogos novos ou editados lá, jogos que sumiram de lá e capas novas para baixar."""
    known_covers = known_covers or {}
    mine = {e.key: e for e in local}
    theirs = {e.key: e for e in remote}
    upsert, covers = [], []
    for key, r in theirs.items():
        m = mine.get(key)
        changed = m is None or any(getattr(m, f) != getattr(r, f) for f in _COMPARE + ("link",))
        if changed:
            upsert.append(r)
        if r.cover and known_covers.get(key) != r.cover:
            covers.append((key, r.cover))
    remove = [k for k in mine if k not in theirs]
    return {"upsert": upsert, "remove": remove, "covers": covers}
