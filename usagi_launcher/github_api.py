from __future__ import annotations

import ipaddress
import json
import os
import socket
import stat
import threading
import tempfile
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable
from urllib.parse import urlencode, urljoin, urlsplit

import requests

from . import gitlab_api
from .errors import Cancelled, GitHubError, NotFoundError, RateLimitError
from .jsonio import load_json, save_json

API = "https://api.github.com"
USER_AGENT = "UsagiGameLauncher/1.0"
MAX_CACHE_ENTRIES = 400
MAX_DOWNLOAD_BYTES = 20 * 1024 ** 3
MAX_API_RESPONSE_BYTES = 5 * 1024 * 1024  # limite para evitar consumo ilimitado de memória


def _ensure_download_directory(path: Path) -> Path:
    """Cria e revalida cada componente do destino, sem atravessar links/reparse points."""
    path = Path(os.path.abspath(path))
    current = Path(path.anchor)
    for part in path.parts[1:]:
        current = current / part
        try:
            info = current.lstat()
        except FileNotFoundError:
            try:
                current.mkdir()
            except FileExistsError:
                pass
            try:
                info = current.lstat()
            except OSError as e:
                raise GitHubError("Diretório de download não é seguro.") from e
        except OSError as e:
            raise GitHubError("Não foi possível validar o diretório de download.") from e
        attrs = getattr(info, "st_file_attributes", 0)
        reparse = getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400)
        if stat.S_ISLNK(info.st_mode) or attrs & reparse or not stat.S_ISDIR(info.st_mode):
            raise GitHubError("Destino de download contém link, junction ou componente inválido.")
    return path


def _reject_download_link(path: Path) -> None:
    """Recusa links/reparse points no nome final do arquivo de download."""
    try:
        info = Path(path).lstat()
    except FileNotFoundError:
        return
    except OSError as e:
        raise GitHubError("Não foi possível validar o arquivo de destino.") from e
    attrs = getattr(info, "st_file_attributes", 0)
    reparse = getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400)
    if stat.S_ISLNK(info.st_mode) or attrs & reparse:
        raise GitHubError("Destino de download não pode ser link ou junction.")


@dataclass
class Asset:
    name: str
    size: int
    url: str
    digest: str = ""
    downloads: int = 0


@dataclass
class Release:
    tag: str
    name: str
    published_at: str
    prerelease: bool
    html_url: str
    body: str
    assets: list[Asset] = field(default_factory=list)


def parse_asset(d: dict) -> Asset:
    return Asset(
        name=d.get("name", ""),
        size=int(d.get("size") or 0),
        url=d.get("browser_download_url", ""),
        digest=d.get("digest") or "",
        downloads=int(d.get("download_count") or 0),
    )


def parse_release(d: dict) -> Release:
    return Release(
        tag=d.get("tag_name", ""),
        name=d.get("name") or d.get("tag_name", ""),
        published_at=d.get("published_at") or d.get("created_at") or "",
        prerelease=bool(d.get("prerelease")),
        html_url=d.get("html_url", ""),
        body=d.get("body") or "",
        assets=[parse_asset(a) for a in d.get("assets", [])],
    )


def pick_release(releases: list[dict], allow_prerelease: bool = True) -> Release | None:
    """Prefere a release estável mais recente; cai para pré-release se permitido."""
    live = [r for r in releases if not r.get("draft")]
    for r in live:
        if not r.get("prerelease"):
            return parse_release(r)
    if allow_prerelease:
        for r in live:
            return parse_release(r)
    return None


def _read_bounded_response(response, limit: int = MAX_API_RESPONSE_BYTES) -> bytes:
    """Lê uma resposta HTTP em streaming com limite rígido de memória."""
    length = response.headers.get("Content-Length")
    if length and length.isdigit() and int(length) > limit:
        raise GitHubError("A resposta da API excede o limite seguro.")
    content = bytearray()
    for chunk in response.iter_content(64 * 1024):
        if chunk:
            content.extend(chunk)
            if len(content) > limit:
                raise GitHubError("A resposta da API excede o limite seguro.")
    return bytes(content)


class GitHubClient:
    """Cliente mínimo da API do GitHub com cache por ETag.

    Respostas 304 não contam no limite da API, então atualizar a lista é barato.
    """

    def __init__(self, token: str = "", cache_path: str | os.PathLike | None = None,
                 session: requests.Session | None = None):
        self.session = session or requests.Session()
        self.session.headers.update({
            "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": "2022-11-28",
            "User-Agent": USER_AGENT,
        })
        self.set_token(token)
        self.cache_path = Path(cache_path) if cache_path else None
        self._lock = threading.Lock()
        self._cache: dict[str, dict] = {}
        self.rate_remaining: int | None = None
        if self.cache_path:
            data = load_json(self.cache_path, {})
            if isinstance(data, dict):
                self._cache = data

    # ---------------------------------------------------------------- token
    def set_token(self, token: str) -> None:
        token = (token or "").strip()
        if token:
            self.session.headers["Authorization"] = f"Bearer {token}"
        else:
            self.session.headers.pop("Authorization", None)

    # ---------------------------------------------------------------- cache
    @staticmethod
    def _key(path: str, params: dict | None) -> str:
        return path + ("?" + urlencode(sorted(params.items())) if params else "")

    def flush(self) -> None:
        if not self.cache_path:
            return
        with self._lock:
            if len(self._cache) > MAX_CACHE_ENTRIES:
                keep = sorted(self._cache.items(), key=lambda kv: kv[1].get("ts", 0), reverse=True)
                self._cache = dict(keep[:MAX_CACHE_ENTRIES])
            snapshot = dict(self._cache)
        try:
            save_json(self.cache_path, snapshot)
        except OSError:
            pass

    # ------------------------------------------------------------- requests
    def get_json(self, path: str, params: dict | None = None, base: str = API) -> Any:
        key = self._key(path if base == API else base + path, params)
        with self._lock:
            entry = self._cache.get(key)
        headers = {}
        if base != API:  # outro serviço: nunca manda o token do GitHub para lá
            headers["Authorization"] = None
        if entry and entry.get("etag"):
            headers["If-None-Match"] = entry["etag"]
        try:
            r = self.session.get(
                base + path, params=params, headers=headers, timeout=(10, 20),
                stream=True, allow_redirects=False,
            )
        except requests.RequestException as e:
            if entry:
                return entry["data"]
            raise GitHubError(f"Sem conexão com o GitHub: {e}") from e

        try:
            remaining = r.headers.get("X-RateLimit-Remaining")
            if remaining is not None and remaining.isdigit():
                self.rate_remaining = int(remaining)

            if r.status_code == 304 and entry:
                entry["ts"] = time.time()
                return entry["data"]

            if r.status_code == 429 or (r.status_code == 403 and remaining == "0"):
                if entry:
                    return entry["data"]
                reset = r.headers.get("X-RateLimit-Reset", "0")
                raise RateLimitError(int(reset) if reset.isdigit() else 0)

            if r.status_code == 404:
                raise NotFoundError(f"Não encontrado: {path}")
            if not r.ok:
                try:
                    error_text = _read_bounded_response(r, 64 * 1024).decode("utf-8", "replace")
                except GitHubError:
                    error_text = ""
                if r.status_code == 403 and "rate limit" in error_text.lower():
                    if entry:
                        return entry["data"]
                    reset = r.headers.get("X-RateLimit-Reset", "0")
                    raise RateLimitError(int(reset) if reset.isdigit() else 0)
                raise GitHubError(f"GitHub respondeu {r.status_code} em {path}")

            try:
                data = json.loads(_read_bounded_response(r))
            except (ValueError, UnicodeDecodeError) as e:
                raise GitHubError(f"Resposta JSON inválida da API em {path}.") from e

            etag = r.headers.get("ETag")
            if etag:
                with self._lock:
                    self._cache[key] = {"etag": etag, "ts": time.time(), "data": data}
            return data
        finally:
            r.close()

    # ------------------------------------------------------------ endpoints
    def repo_info(self, full_name: str) -> dict:
        if gitlab_api.is_gitlab(full_name):
            return gitlab_api.to_repo_info(
                self.get_json(gitlab_api.project_path(full_name), base=gitlab_api.API))
        return self.get_json(f"/repos/{full_name}")

    def latest_release(self, full_name: str, allow_prerelease: bool = True) -> Release | None:
        if gitlab_api.is_gitlab(full_name):
            data = self.get_json(gitlab_api.project_path(full_name) + "/releases", {"per_page": 10},
                                 base=gitlab_api.API)
            return gitlab_api.pick_release(data, allow_prerelease)
        data = self.get_json(f"/repos/{full_name}/releases", {"per_page": 10})
        return pick_release(data, allow_prerelease)

    def release_by_tag(self, full_name: str, tag: str) -> Release | None:
        from urllib.parse import quote
        if gitlab_api.is_gitlab(full_name):
            try:
                return gitlab_api.parse_release(self.get_json(
                    gitlab_api.project_path(full_name) + "/releases/" + quote(tag, safe=""),
                    base=gitlab_api.API))
            except NotFoundError:
                return None
        try:
            return parse_release(self.get_json(f"/repos/{full_name}/releases/tags/{quote(tag, safe='')}"))
        except NotFoundError:
            return None

    def search_repos(self, topic: str, min_stars: int = 10, per_page: int = 50) -> list[dict]:
        q = f"topic:{topic} stars:>={int(min_stars)} archived:false"
        data = self.get_json(
            "/search/repositories",
            {"q": q, "sort": "stars", "order": "desc", "per_page": per_page},
        )
        return data.get("items", [])

    # ------------------------------------------------------------- download
    @staticmethod
    def _validate_download_url(url: str) -> str:
        """Aceita somente HTTPS público; redirects são validados um a um."""
        try:
            parsed = urlsplit(url)
            host = (parsed.hostname or "").rstrip(".").lower()
            port = parsed.port
        except (TypeError, ValueError) as e:
            raise GitHubError("URL de download inválida.") from e
        if (parsed.scheme.lower() != "https" or not host or parsed.username is not None
                or parsed.password is not None or port not in (None, 443)):
            raise GitHubError("Download recusado: somente URLs HTTPS públicas são permitidas.")
        if host == "localhost" or host.endswith(".localhost") or host.endswith(".local"):
            raise GitHubError("Download recusado: endereço local não permitido.")
        try:
            address = ipaddress.ip_address(host.strip("[]"))
        except ValueError:
            address = None
        if address is not None:
            if not address.is_global or address.is_multicast:
                raise GitHubError("Download recusado: endereço IP não público.")
        else:
            # Hostnames também podem apontar para loopback, rede privada ou link-local.
            # Falha fechada se o DNS não puder ser validado.
            try:
                resolved = socket.getaddrinfo(host, port or 443, type=socket.SOCK_STREAM)
                addresses = {ipaddress.ip_address(item[4][0].split("%", 1)[0])
                             for item in resolved}
            except (OSError, ValueError) as e:
                raise GitHubError("Não foi possível validar o endereço do servidor de download.") from e
            if not addresses or any(not item.is_global or item.is_multicast for item in addresses):
                raise GitHubError("Download recusado: o domínio resolve para um endereço não público.")
        return host

    def download(self, url: str, dest: str | os.PathLike,
                 progress: Callable[[int, int], None] | None = None,
                 cancel: threading.Event | None = None, expected_size: int = 0) -> Path:
        dest = Path(os.path.abspath(dest))
        if expected_size > MAX_DOWNLOAD_BYTES:
            raise GitHubError("O arquivo excede o limite seguro de 20 GiB.")
        _ensure_download_directory(dest.parent)
        _reject_download_link(dest)
        part: Path | None = None
        try:
            current = url
            response = None
            for redirect_count in range(6):
                host = self._validate_download_url(current)
                headers = {"Accept": "*/*"}
                if not (host == "github.com" or host.endswith(".github.com")
                        or host.endswith(".githubusercontent.com")):
                    headers["Authorization"] = None  # nunca envia PAT para CDN/host externo
                response = self.session.get(
                    current, stream=True, timeout=(15, 30), headers=headers,
                    allow_redirects=False,
                )
                if response.status_code not in (301, 302, 303, 307, 308):
                    break
                location = response.headers.get("Location")
                response.close()
                if not location or redirect_count >= 5:
                    raise GitHubError("Redirecionamento de download inválido ou excessivo.")
                current = urljoin(current, location)
            else:
                raise GitHubError("Redirecionamento de download excessivo.")

            with response:
                if response.status_code == 404:
                    raise NotFoundError("Arquivo da release não encontrado.")
                if not response.ok:
                    raise GitHubError(f"Download falhou (HTTP {response.status_code}).")
                content_length = response.headers.get("Content-Length")
                if content_length:
                    try:
                        advertised_size = int(content_length)
                    except (TypeError, ValueError) as e:
                        raise GitHubError("O servidor informou um tamanho de download inválido.") from e
                    if expected_size and advertised_size != expected_size:
                        raise GitHubError("O tamanho informado pelo servidor não corresponde ao tamanho do asset da release.")
                total = int(content_length or expected_size or 0)
                if total > MAX_DOWNLOAD_BYTES:
                    raise GitHubError("O download excede o limite seguro de 20 GiB.")
                done = 0
                _ensure_download_directory(dest.parent)
                _reject_download_link(dest)
                fd, part_name = tempfile.mkstemp(
                    prefix=f".{dest.name}.", suffix=".part", dir=dest.parent
                )
                part = Path(part_name)
                with os.fdopen(fd, "wb") as f:
                    for chunk in response.iter_content(256 * 1024):
                        if cancel is not None and cancel.is_set():
                            raise Cancelled()
                        if chunk:
                            if done + len(chunk) > MAX_DOWNLOAD_BYTES:
                                raise GitHubError("O download excedeu o limite seguro de 20 GiB.")
                            f.write(chunk)
                            done += len(chunk)
                            if progress:
                                progress(done, total)
            if total and done != total:
                raise GitHubError("Download incompleto: tamanho recebido diferente do esperado.")
            _ensure_download_directory(dest.parent)
            _reject_download_link(dest)
            _reject_download_link(part)
            os.replace(part, dest)
            part = None
        except BaseException:
            if part is not None:
                try:
                    part.unlink()
                except OSError:
                    pass
            raise
        return dest
