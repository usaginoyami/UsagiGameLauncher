from __future__ import annotations

import json
import os
import shutil
import stat
from pathlib import Path
from typing import Any


def _is_link_or_reparse(path: Path) -> bool:
    """Detecta links simbólicos e reparse points (incluindo junctions no Windows)."""
    try:
        info = path.lstat()
    except FileNotFoundError:
        return False
    if stat.S_ISLNK(info.st_mode):
        return True
    attrs = getattr(info, "st_file_attributes", 0)
    reparse = getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400)
    return bool(attrs & reparse)


def _reject_link(path: Path) -> None:
    if _is_link_or_reparse(path):
        raise OSError(f"Recusado caminho que é link ou reparse point: {path.name}")


def _open_regular_read(path: Path):
    _reject_link(path)
    flags = os.O_RDONLY | getattr(os, "O_BINARY", 0) | getattr(os, "O_NOFOLLOW", 0)
    fd = os.open(path, flags)
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode):
            raise OSError(f"Não é um arquivo regular: {path.name}")
        return os.fdopen(fd, "r", encoding="utf-8")
    except BaseException:
        os.close(fd)
        raise


def _write_new_file(path: Path, writer) -> None:
    """Cria sem seguir nem sobrescrever um arquivo temporário preexistente."""
    _reject_link(path)
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_BINARY", 0)
    flags |= getattr(os, "O_NOFOLLOW", 0)
    fd = os.open(path, flags, 0o600)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            writer(stream)
            stream.flush()
            os.fsync(stream.fileno())
    except BaseException:
        try:
            path.unlink()
        except OSError:
            pass
        raise


def _backup_file(source: Path, backup: Path) -> None:
    """Copia o arquivo anterior para backup sem seguir links na origem/destino."""
    _reject_link(source)
    _reject_link(backup)
    temp = backup.with_name(backup.name + ".tmp")
    temp_created = False
    try:
        with _open_regular_read(source) as src:
            flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_BINARY", 0)
            flags |= getattr(os, "O_NOFOLLOW", 0)
            fd = os.open(temp, flags, 0o600)
            temp_created = True
            try:
                with os.fdopen(fd, "wb") as dst:
                    shutil.copyfileobj(src.buffer, dst)
                    dst.flush()
                    os.fsync(dst.fileno())
            except BaseException:
                try:
                    temp.unlink()
                except OSError:
                    pass
                raise
        _reject_link(backup)
        os.replace(temp, backup)
        temp_created = False
    finally:
        if temp_created:
            try:
                temp.unlink()
            except FileNotFoundError:
                pass


def load_json(path: str | os.PathLike, default: Any) -> Any:
    """Lê JSON; se o arquivo estiver corrompido ou for link, tenta o backup .bak."""
    path = Path(path)
    for candidate in (path, path.with_suffix(path.suffix + ".bak")):
        try:
            with _open_regular_read(candidate) as stream:
                return json.load(stream)
        except (FileNotFoundError, json.JSONDecodeError, OSError, UnicodeDecodeError):
            continue
    return default


def _ensure_real_directory(path: Path) -> None:
    """Cria diretórios um a um, recusando symlinks/junctions em toda a cadeia."""
    path = Path(path)
    current = Path(path.anchor)
    _reject_link(current)
    for part in path.parts[1:]:
        current = current / part
        try:
            current.mkdir()
        except FileExistsError:
            pass
        _reject_link(current)
        if not current.is_dir():
            raise OSError(f"Não é um diretório real: {current.name}")


def save_json(path: str | os.PathLike, data: Any) -> None:
    """Grava JSON atomicamente, recusando links nos destinos e arquivos auxiliares."""
    path = Path(path)
    _ensure_real_directory(path.parent)
    _reject_link(path.parent)
    tmp = path.with_suffix(path.suffix + ".tmp")
    backup = path.with_suffix(path.suffix + ".bak")

    _reject_link(path)
    _reject_link(tmp)
    _reject_link(backup)

    def write_json(stream) -> None:
        json.dump(data, stream, ensure_ascii=False, indent=2)

    temp_created = False
    try:
        _write_new_file(tmp, write_json)
        temp_created = True
        if path.exists():
            _backup_file(path, backup)
        _reject_link(path)
        os.replace(tmp, path)
        temp_created = False
    finally:
        if temp_created:
            try:
                tmp.unlink()
            except FileNotFoundError:
                pass
