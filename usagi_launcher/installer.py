from __future__ import annotations

import os
import hashlib
import re
import shutil
import stat
import tempfile
import threading
import zipfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable

from .errors import Cancelled, InstallError
from .github_api import Asset, GitHubClient, Release

Progress = Callable[[str, int, int], None]

MAX_UNPACKED_BYTES = 20 * 1024 ** 3  # alinhado ao limite máximo de download
MAX_ARCHIVE_ENTRIES = 100_000
MAX_ARCHIVE_FILE_BYTES = 8 * 1024 ** 3

_BAD_TOKENS = {
    "linux", "macos", "mac", "osx", "darwin", "android", "arm", "arm64", "aarch64",
    "appimage", "flatpak", "deb", "rpm", "dmg", "source", "src", "symbols", "pdb",
    "debug", "apk", "ios", "steamdeck", "tar", "gz", "xz",
}
_WIN_TOKENS = {"windows", "win", "win64", "win32", "w64"}
_EXT_SCORE = {".zip": 30, ".7z": 20, ".exe": 5}
_IGNORED_EXE = re.compile(
    r"(unins|uninst|crash|vc_?redist|vcredist|setup|installer|dxsetup|dotnet|"
    r"updater|reporter|helper|7z|ffmpeg)", re.I)


def safe_name(text: str) -> str:
    s = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "_", text).strip(" .")
    return s or "jogo"


def _tokens(name: str) -> set[str]:
    return set(re.split(r"[^a-z0-9]+", name.lower())) - {""}


def score_asset(asset: Asset, hint: str = "") -> int:
    """Pontua um arquivo da release como pacote Windows. <= 0 significa descartar."""
    ext = Path(asset.name).suffix.lower()
    if ext not in _EXT_SCORE:
        return -1
    toks = _tokens(asset.name)
    if toks & _BAD_TOKENS:
        return -1
    score = _EXT_SCORE[ext]
    if toks & _WIN_TOKENS or "windows" in asset.name.lower():
        score += 40
    if toks & {"x64", "amd64", "x86_64"} or "x86_64" in asset.name.lower():
        score += 5
    if hint:
        try:
            if re.search(hint, asset.name, re.I):
                score += 60
        except re.error:
            pass
    return score


def pick_asset(assets: list[Asset], hint: str = "") -> Asset | None:
    ranked = sorted(((score_asset(a, hint), a) for a in assets), key=lambda t: -t[0])
    if ranked and ranked[0][0] > 0:
        return ranked[0][1]
    return None


def parse_digest(digest: str) -> str:
    if digest and digest.lower().startswith("sha256:"):
        return digest.split(":", 1)[1].strip().lower()
    return ""


def sha256_file(path: Path, cancel: threading.Event | None = None) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        while chunk := f.read(1 << 20):
            if cancel is not None and cancel.is_set():
                raise Cancelled()
            h.update(chunk)
    return h.hexdigest()


def _inside(base: Path, target: Path) -> bool:
    return target == base or base in target.parents


def _is_link_or_junction(path: Path) -> bool:
    """Detecta symlinks e qualquer reparse point do Windows sem seguir o destino."""
    try:
        info = path.lstat()
    except FileNotFoundError:
        return False
    if stat.S_ISLNK(info.st_mode):
        return True
    attrs = getattr(info, "st_file_attributes", 0)
    reparse = getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400)
    return bool(attrs & reparse)


def _ensure_real_directory(path: Path) -> Path:
    """Cria/valida a pasta sem atravessar symlinks ou junctions preexistentes."""
    path = Path(os.path.abspath(path))
    current = Path(path.anchor)
    if _is_link_or_junction(current):
        raise InstallError(f"Destino contém link ou reparse point: {current}")
    for part in path.parts[1:]:
        current = current / part
        if _is_link_or_junction(current):
            raise InstallError(f"Destino contém link ou reparse point: {current}")
        try:
            current.mkdir()
        except FileExistsError:
            pass
        except OSError:
            if not current.is_dir() or _is_link_or_junction(current):
                raise InstallError(f"Destino não é uma pasta segura: {current}")
        if _is_link_or_junction(current) or not current.is_dir():
            raise InstallError(f"Destino não é uma pasta segura: {current}")
    return path


def _windows_component_safe(part: str) -> bool:
    """Rejeita nomes que o Windows normaliza ou interpreta como dispositivos."""
    if not part or part.endswith((" ", ".")) or any(ord(char) < 32 for char in part):
        return False
    if any(char in '<>:"\\|?*' for char in part):
        return False
    stem = part.split(".", 1)[0].rstrip(" .").casefold()
    reserved = {"con", "prn", "aux", "nul", "conin$", "conout$", "clock$"}
    reserved.update(f"com{i}" for i in range(1, 10))
    reserved.update(f"lpt{i}" for i in range(1, 10))
    reserved.update(f"com{i}" for i in "¹²³")
    reserved.update(f"lpt{i}" for i in "¹²³")
    return stem not in reserved


def _validated_member_path(dest: Path, raw_name: str, archive_label: str,
                           is_dir_hint: bool | None = None) -> tuple[Path, bool]:
    """Valida um caminho de membro antes de tocar no sistema de arquivos."""
    name = raw_name.replace("\\", "/")
    parts = name.split("/")
    if (not name or name.startswith("/") or name.startswith("//")
            or re.match(r"^[A-Za-z]:", name) or "\x00" in name
            or any(part in ("", ".", "..") for part in parts[:-1])
            or any(":" in part for part in parts)):
        raise InstallError(f"Caminho inseguro dentro do {archive_label}: {raw_name}")
    is_dir = name.endswith("/") if is_dir_hint is None else is_dir_hint
    clean = name.rstrip("/")
    components = clean.split("/")
    if (not clean or any(part in ("", ".", "..") for part in components)
            or any(not _windows_component_safe(part) for part in components)):
        raise InstallError(f"Caminho inseguro dentro do {archive_label}: {raw_name}")
    target = dest.joinpath(*components)
    resolved = target.resolve()
    if not _inside(dest, resolved):
        raise InstallError(f"Caminho inseguro dentro do {archive_label}: {raw_name}")
    current = dest
    for part in clean.split("/"):
        current = current / part
        if _is_link_or_junction(current):
            raise InstallError(f"Destino contém link ou reparse point: {current}")
    return target, is_dir


def _check_archive_limits(entries: list[tuple[str, int]], archive_label: str) -> int:
    if len(entries) > MAX_ARCHIVE_ENTRIES:
        raise InstallError(f"O {archive_label} contém arquivos demais.")
    total = 0
    seen: set[str] = set()
    for name, size in entries:
        if size < 0 or size > MAX_ARCHIVE_FILE_BYTES:
            raise InstallError(f"Arquivo grande demais dentro do {archive_label}: {name}")
        total += size
        if total > MAX_UNPACKED_BYTES:
            raise InstallError("O pacote descompactado é grande demais para ser seguro.")
        key = name.replace("\\", "/").rstrip("/").casefold()
        if key in seen:
            raise InstallError(f"O {archive_label} contém caminhos duplicados: {name}")
        seen.add(key)
    return total


def safe_extract_zip(archive: Path, dest: Path, progress: Callable[[int, int], None] | None = None,
                     cancel: threading.Event | None = None) -> None:
    dest = _ensure_real_directory(Path(dest))
    with zipfile.ZipFile(archive) as zf:
        infos = zf.infolist()
        if len(infos) > MAX_ARCHIVE_ENTRIES:
            raise InstallError("O ZIP contém arquivos demais.")
        entries = []
        for info in infos:
            mode = (info.external_attr >> 16) & 0o170000
            if mode in (0o120000, 0o060000):
                raise InstallError(f"Links não são permitidos dentro do ZIP: {info.filename}")
            entries.append((info.filename, info.file_size))
        total = _check_archive_limits(entries, "ZIP")
        done = 0
        for info in infos:
            if cancel is not None and cancel.is_set():
                raise Cancelled()
            target, is_dir = _validated_member_path(dest, info.filename, "ZIP")
            if is_dir or info.is_dir():
                _ensure_real_directory(target)
                continue
            # Não use mkdir(parents=True) diretamente: um componente pode ter
            # virado symlink/junction depois da validação inicial do membro.
            _ensure_real_directory(target.parent)
            target, _ = _validated_member_path(dest, info.filename, "ZIP")
            written = 0
            with zf.open(info) as src, open(target, "xb") as out:
                while chunk := src.read(1 << 20):
                    if cancel is not None and cancel.is_set():
                        raise Cancelled()
                    written += len(chunk)
                    done += len(chunk)
                    if written > info.file_size or written > MAX_ARCHIVE_FILE_BYTES or done > MAX_UNPACKED_BYTES:
                        raise InstallError("O conteúdo real do ZIP excede os limites de segurança.")
                    out.write(chunk)
                    if progress:
                        progress(done, total)
            if written != info.file_size:
                raise InstallError(f"Tamanho inesperado no arquivo do ZIP: {info.filename}")


def safe_extract_7z(archive: Path, dest: Path, progress: Callable[[int, int], None] | None = None,
                    cancel: threading.Event | None = None) -> None:
    try:
        import py7zr  # type: ignore
    except ImportError as e:
        raise InstallError("Este jogo usa .7z. Instale o suporte com: pip install py7zr") from e
    dest = _ensure_real_directory(Path(dest))
    try:
        # Nunca deixe o py7zr gravar diretamente na pasta de instalação. A extração
        # ocorre em uma área temporária isolada; só copiamos arquivos regulares
        # depois de validar a árvore efetivamente criada.
        with tempfile.TemporaryDirectory(prefix="usagi-7z-") as staging_name:
            staging = Path(staging_name)
            with py7zr.SevenZipFile(archive, max_extract_size=MAX_UNPACKED_BYTES) as z:
                infos = z.list()
                entries: list[tuple[str, int]] = []
                validated_entries: list[tuple[str, int, Path, bool]] = []
                path_types: dict[str, bool] = {}
                for info in infos:
                    name = str(getattr(info, "filename", "") or "")
                    is_dir = bool(getattr(info, "is_directory", False))
                    is_file = bool(getattr(info, "is_file", False))
                    if getattr(info, "is_symlink", False) or getattr(info, "is_junction", False):
                        raise InstallError(f"Links não são permitidos dentro do 7z: {name}")
                    if not is_dir and not is_file:
                        raise InstallError(f"Tipo de arquivo não permitido dentro do 7z: {name}")
                    size = int(getattr(info, "uncompressed", 0) or 0)
                    entries.append((name, size))
                    target, _ = _validated_member_path(dest, name, "7z", is_dir_hint=is_dir)
                    relative = target.relative_to(dest)
                    key = relative.as_posix().casefold()
                    if key in path_types:
                        raise InstallError(f"O 7z contém caminhos duplicados: {name}")
                    path_types[key] = is_dir
                    validated_entries.append((name, size, relative, is_dir))
                    if target.exists():
                        if is_dir and target.is_dir() and not _is_link_or_junction(target):
                            pass
                        else:
                            raise InstallError(f"Destino já contém um arquivo: {target}")

                total = _check_archive_limits(entries, "7z")
                directory_ancestors: set[str] = set()
                file_paths = {key for key, is_dir in path_types.items() if not is_dir}
                for key in path_types:
                    parts = key.split("/")
                    directory_ancestors.update("/".join(parts[:i]) for i in range(1, len(parts)))
                if file_paths & directory_ancestors:
                    raise InstallError("O 7z contém conflito entre arquivos e diretórios.")

                if cancel is not None and cancel.is_set():
                    raise Cancelled()
                z.extractall(path=staging)

            # Inspeciona a árvore real, não apenas os metadados declarados no arquivo.
            actual_files: set[str] = set()
            actual_dirs: set[str] = set()
            for base, dirnames, filenames in os.walk(staging, followlinks=False):
                parent = Path(base)
                for name in list(dirnames):
                    path = parent / name
                    if _is_link_or_junction(path) or not path.is_dir():
                        raise InstallError(f"Diretório extraído inválido no 7z: {name}")
                    actual_dirs.add(path.relative_to(staging).as_posix().casefold())
                for name in filenames:
                    path = parent / name
                    try:
                        info = path.lstat()
                    except OSError as e:
                        raise InstallError(f"Arquivo extraído inválido no 7z: {name}") from e
                    attrs = getattr(info, "st_file_attributes", 0)
                    reparse = getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400)
                    if (not stat.S_ISREG(info.st_mode) or _is_link_or_junction(path)
                            or attrs & reparse):
                        raise InstallError(f"Arquivo não regular ou link extraído do 7z: {name}")
                    actual_files.add(path.relative_to(staging).as_posix().casefold())

            expected_files = {rel.as_posix().casefold() for _, _, rel, is_dir in validated_entries if not is_dir}
            expected_dirs = {rel.as_posix().casefold() for _, _, rel, is_dir in validated_entries if is_dir}
            for key in list(expected_files):
                parts = key.split("/")
                expected_dirs.update("/".join(parts[:i]) for i in range(1, len(parts)))
            if actual_files != expected_files or actual_dirs != expected_dirs:
                raise InstallError("A árvore extraída do 7z não corresponde aos membros validados.")

            done = 0
            for name, expected_size, relative, is_dir in validated_entries:
                if cancel is not None and cancel.is_set():
                    raise Cancelled()
                target = dest / relative
                if is_dir:
                    _ensure_real_directory(target)
                    continue
                source = staging / relative
                try:
                    before = source.lstat()
                except OSError as e:
                    raise InstallError(f"Arquivo não foi extraído corretamente: {name}") from e
                if not stat.S_ISREG(before.st_mode) or _is_link_or_junction(source):
                    raise InstallError(f"Arquivo temporário inválido no 7z: {name}")
                flags = os.O_RDONLY | getattr(os, "O_BINARY", 0) | getattr(os, "O_NOFOLLOW", 0)
                try:
                    source_fd = os.open(source, flags)
                except OSError as e:
                    raise InstallError(f"Não foi possível abrir o arquivo temporário do 7z: {name}") from e
                try:
                    opened = os.fstat(source_fd)
                    if (not stat.S_ISREG(opened.st_mode)
                            or (opened.st_dev, opened.st_ino) != (before.st_dev, before.st_ino)):
                        raise InstallError(f"Arquivo temporário mudou durante a validação: {name}")
                    _ensure_real_directory(target.parent)
                    _validated_member_path(dest, relative.as_posix(), "7z", is_dir_hint=False)
                    _ensure_real_directory(target.parent)
                    out_fd = os.open(
                        target,
                        os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_BINARY", 0),
                        0o666,
                    )
                    written = 0
                    try:
                        with os.fdopen(source_fd, "rb", closefd=False) as src, os.fdopen(out_fd, "wb") as out:
                            while chunk := src.read(1 << 20):
                                if cancel is not None and cancel.is_set():
                                    raise Cancelled()
                                written += len(chunk)
                                done += len(chunk)
                                if (written > expected_size or written > MAX_ARCHIVE_FILE_BYTES
                                        or done > MAX_UNPACKED_BYTES):
                                    raise InstallError("O conteúdo real do 7z excede os limites de segurança.")
                                out.write(chunk)
                                if progress:
                                    progress(done, total)
                        if written != expected_size:
                            raise InstallError(f"Tamanho inesperado no arquivo 7z: {name}")
                    except BaseException:
                        try:
                            target.unlink()
                        except OSError:
                            pass
                        raise
                finally:
                    os.close(source_fd)
            if progress and total == 0:
                progress(0, 0)
    except getattr(py7zr, "DecompressionBombError", type("_NoBombError", (Exception,), {})) as e:
        raise InstallError("O conteúdo descompactado do 7z excede o limite seguro de 20 GiB.") from e

def extract(archive: Path, dest: Path, progress: Callable[[int, int], None] | None = None,
            cancel: threading.Event | None = None) -> None:
    ext = archive.suffix.lower()
    if ext == ".zip":
        safe_extract_zip(archive, dest, progress, cancel)
    elif ext == ".7z":
        safe_extract_7z(archive, dest, progress, cancel)
    elif ext == ".exe":
        safe_dest = _ensure_real_directory(Path(dest))
        target, _ = _validated_member_path(safe_dest, archive.name, "executável", is_dir_hint=False)
        with open(archive, "rb") as src, open(target, "xb") as out:
            shutil.copyfileobj(src, out, length=1024 * 1024)
    else:
        raise InstallError(f"Formato não suportado: {ext}")


def find_executables(folder: Path, game_name: str = "") -> list[Path]:
    """Lista executáveis candidatos, o mais provável primeiro."""
    folder = Path(folder)
    name_tokens = _tokens(game_name)
    scored: list[tuple[float, Path]] = []
    for p in folder.rglob("*.exe"):
        if not p.is_file() or _IGNORED_EXE.search(p.name):
            continue
        depth = len(p.relative_to(folder).parts) - 1
        overlap = len(_tokens(p.stem) & name_tokens)
        try:
            size_mb = p.stat().st_size / (1024 * 1024)
        except OSError:
            size_mb = 0
        scored.append((overlap * 20 - depth * 5 + min(size_mb, 50) / 5, p))
    scored.sort(key=lambda t: -t[0])
    return [p for _, p in scored]


def unique_dir(path: Path) -> Path:
    if not path.exists() or not any(path.iterdir()):
        return path
    i = 2
    while True:
        cand = path.with_name(f"{path.name}_{i}")
        if not cand.exists():
            return cand
        i += 1


@dataclass
class InstallResult:
    folder: Path
    root: Path
    exe: Path | None
    candidates: list[Path] = field(default_factory=list)
    asset_name: str = ""
    backup: Path | None = None  # zip com os saves da versão anterior
    carried: int = 0  # saves copiados para a pasta nova


def install(client: GitHubClient, release: Release, asset: Asset, game_name: str,
            install_root: Path, downloads_dir: Path, progress: Progress | None = None,
            cancel: threading.Event | None = None, folder_name: str = "") -> InstallResult:
    """Baixa, verifica (SHA-256 quando publicado) e extrai em pasta própria da versão."""

    def rep(phase: str) -> Callable[[int, int], None]:
        return lambda d, t: progress(phase, d, t) if progress else None

    game_root = Path(install_root) / safe_name(folder_name or game_name)
    folder = unique_dir(game_root / safe_name(release.tag or "versao"))
    archive = Path(downloads_dir) / safe_name(asset.name)

    client.download(asset.url, archive, rep("Baixando"), cancel, asset.size)
    try:
        expected = parse_digest(asset.digest)
        if expected:
            if progress:
                progress("Verificando", 0, 0)
            if sha256_file(archive, cancel) != expected:
                raise InstallError("O SHA-256 do arquivo baixado não confere. Instalação cancelada.")
        folder_preexisted = folder.exists()
        _ensure_real_directory(folder)
        try:
            extract(archive, folder, rep("Extraindo"), cancel)
        except BaseException:
            # Só remova uma pasta criada por esta instalação; nunca atravesse
            # um ancestral que tenha virado link/reparse point.
            if (not folder_preexisted and not _is_link_or_junction(folder)
                    and folder.is_dir()):
                try:
                    _ensure_real_directory(folder.parent)
                except InstallError:
                    pass
                else:
                    shutil.rmtree(folder, ignore_errors=True)
            raise
    finally:
        try:
            archive.unlink()
        except OSError:
            pass

    candidates = find_executables(folder, game_name)
    return InstallResult(folder=folder, root=game_root,
                         exe=candidates[0] if candidates else None,
                         candidates=candidates, asset_name=asset.name)


def repair(client: GitHubClient, release: Release, asset: Asset, folder: Path, downloads_dir: Path,
           progress: Progress | None = None, cancel: threading.Event | None = None) -> int:
    """Baixa o pacote de novo e recoloca os arquivos por cima da pasta instalada.

    Saves existentes nunca são sobrescritos. Extrai numa pasta temporária primeiro, então um
    download ou pacote ruim não estraga a instalação. Devolve quantos arquivos foram regravados."""
    from . import backup

    folder = Path(folder).absolute()
    if not backup._safe_backup_dir(folder) or not folder.is_dir():
        raise InstallError("A pasta de instalação é inválida ou contém um link.")

    def rep(phase: str) -> Callable[[int, int], None]:
        return lambda d, t: progress(phase, d, t) if progress else None

    archive = Path(downloads_dir) / safe_name(asset.name)
    tmp: Path | None = None
    client.download(asset.url, archive, rep("Baixando"), cancel, asset.size)
    try:
        expected = parse_digest(asset.digest)
        if expected and sha256_file(archive, cancel) != expected:
            raise InstallError("O SHA-256 do arquivo baixado não confere. Nada foi alterado.")
        tmp = Path(tempfile.mkdtemp(prefix=f".{folder.name}.reparo-", dir=folder.parent))
        extract(archive, tmp, rep("Extraindo"), cancel)
        if progress:
            progress("Recolocando arquivos", 0, 0)
        # Valida toda a árvore de destino antes de sobrescrever qualquer arquivo.
        # Um link/junction preexistente poderia redirecionar a cópia para fora do jogo.
        if backup._is_link_or_junction(folder) or not folder.is_dir():
            raise InstallError("A pasta de instalação é inválida ou contém um link.")
        absolute = folder.absolute()
        current = Path(absolute.anchor)
        for part in absolute.parts[1:]:
            current = current / part
            if backup._is_link_or_junction(current):
                raise InstallError(f"A pasta de instalação contém um link ou junction: {current}")
        root = absolute.resolve()
        pending: list[tuple[Path, Path, Path]] = []
        for src in sorted(p for p in tmp.rglob("*") if p.is_file()):
            if backup._is_link_or_junction(src) or backup._regular_file_stat(src) is None:
                raise InstallError(f"Arquivo temporário de reparo inválido: {src.name}")
            rel = src.relative_to(tmp)
            if rel.is_absolute() or any(part in ("", ".", "..") for part in rel.parts):
                raise InstallError("O pacote contém um caminho inválido durante o reparo.")
            dest = root / rel
            if not _inside(root, dest.resolve()):
                raise InstallError("O destino do reparo sai da pasta de instalação.")
            parent = root
            for part in rel.parts[:-1]:
                parent = parent / part
                if backup._is_link_or_junction(parent):
                    raise InstallError(f"O destino do reparo contém um link ou junction: {parent}")
                if parent.exists() and not parent.is_dir():
                    raise InstallError(f"O destino do reparo não é uma pasta: {parent}")
            if backup._is_link_or_junction(dest):
                raise InstallError(f"O arquivo de destino é um link ou junction: {dest}")
            if dest.exists():
                if backup._regular_file_stat(dest) is None:
                    raise InstallError(f"O destino não é um arquivo regular: {dest}")
                if backup.classify(rel) == "save":
                    continue
            pending.append((src, dest, rel))

        n = 0
        for src, dest, _rel in pending:
            dest.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(src, dest)
            n += 1
        return n
    finally:
        if tmp is not None:
            shutil.rmtree(tmp, ignore_errors=True)
        try:
            archive.unlink()
        except OSError:
            pass
