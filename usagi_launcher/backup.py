"""Backup e migração de saves ao atualizar um jogo.

Cada versão fica em pasta própria (Jogo\\v1.0, Jogo\\v1.1). Projetos que guardam os saves
junto do executável perderiam o progresso ao trocar de pasta. Antes de atualizar, o launcher:
  1. compacta os arquivos de save e de configuração da versão antiga em Jogo\\_backups\\*.zip
  2. copia os saves para a pasta da versão nova, sem sobrescrever nada que ela já tenha

Saves que o jogo grava fora da pasta (ex.: %APPDATA%) não são tocados por atualizações.
Só os arquivos de save migram; configurações ficam apenas no backup para não trazer
ajustes de uma versão antiga para uma nova.
"""
from __future__ import annotations

import lzma
import os
import shutil
import stat
import struct
import tempfile
import zipfile
import zlib
from datetime import datetime
from pathlib import Path

SAVE_DIRS = {"save", "saves", "savedata", "save_data", "saved", "savegames", "save_games",
             "profiles", "profile", "memcards", "memory_cards", "memorycards", "sstates", "states"}
CONFIG_DIRS = {"config", "configs", "mods", "settings", "user", "userdata", "controller_mappings"}
SAVE_EXT = {".sav", ".srm", ".eep", ".sra", ".fla", ".mpk", ".mcr", ".mcd", ".mc", ".bin.sav",
            ".state", ".savestate"}
CONFIG_EXT = {".ini", ".toml", ".cfg", ".conf"}
MAX_FILE = 256 * 1024 * 1024
MAX_TOTAL = 2 * 1024 ** 3
KEEP_BACKUPS = 5
BACKUP_DIR = "_backups"


def _is_link_or_junction(path: Path) -> bool:
    """Detecta symlinks, junctions e qualquer reparse point do Windows."""
    path = Path(path)
    try:
        info = path.lstat()
        if stat.S_ISLNK(info.st_mode):
            return True
        attrs = getattr(info, "st_file_attributes", 0)
        reparse = getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400)
        if attrs & reparse:
            return True
        is_junction = getattr(path, "is_junction", None)
        return bool(is_junction()) if callable(is_junction) else False
    except FileNotFoundError:
        return False
    except OSError:
        return True


def _safe_backup_dir(path: Path, create: bool = False) -> bool:
    """Aceita diretórios de backup reais, sem symlinks/junctions em nenhum componente."""
    path = Path(path)
    if not path.is_absolute():
        return False
    try:
        current = Path(path.anchor)
        for part in path.parts[1:]:
            current = current / part
            if _is_link_or_junction(current):
                return False
            if current.exists() and not current.is_dir():
                return False
        if create:
            path.mkdir(parents=True, exist_ok=True)
        current = Path(path.anchor)
        for part in path.parts[1:]:
            current = current / part
            if _is_link_or_junction(current) or not current.is_dir():
                return False
        return True
    except (OSError, RuntimeError):
        return False


def _regular_file_stat(path: Path):
    """Retorna lstat apenas para arquivos regulares; links e arquivos especiais são ignorados."""
    try:
        info = Path(path).lstat()
    except OSError:
        return None
    if not stat.S_ISREG(info.st_mode) or _is_link_or_junction(path):
        return None
    # No Windows, arquivos com atributo reparse point não devem ser seguidos.
    attrs = getattr(info, "st_file_attributes", 0)
    reparse = getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400)
    if attrs & reparse:
        return None
    return info


def _validate_open_file(fp, path: Path) -> None:
    """Confere que o descritor aberto veio do arquivo regular selecionado."""
    try:
        opened = os.fstat(fp.fileno())
    except (AttributeError, OSError, ValueError) as e:
        raise BackupError("Não foi possível validar o arquivo de backup aberto.") from e
    current = _regular_file_stat(path)
    if (current is None or not stat.S_ISREG(opened.st_mode)
            or (opened.st_dev, opened.st_ino) != (current.st_dev, current.st_ino)):
        raise BackupError("O backup precisa ser um arquivo ZIP regular, sem links simbólicos ou arquivos especiais.")


def _validate_open_zip(z: zipfile.ZipFile, path: Path) -> None:
    """Confere novamente a origem do ZIP depois de abrir o leitor."""
    _validate_open_file(z.fp, path)


MAX_RESTORE_CENTRAL_DIR_BYTES = 64 * 1024 ** 2


def _preflight_restore_zip(fp) -> None:
    """Valida limites e estrutura do diretório central antes de ZipFile alocá-lo."""
    endrec = zipfile._EndRecData(fp)
    if not endrec:
        raise BackupError("O arquivo não contém um diretório ZIP válido.")

    entry_count = endrec[zipfile._ECD_ENTRIES_TOTAL]
    entries_on_disk = endrec[zipfile._ECD_ENTRIES_THIS_DISK]
    central_size = endrec[zipfile._ECD_SIZE]
    central_offset = endrec[zipfile._ECD_OFFSET]
    if (not isinstance(entry_count, int) or not isinstance(entries_on_disk, int)
            or not isinstance(central_size, int) or not isinstance(central_offset, int)
            or min(entry_count, entries_on_disk, central_size, central_offset) < 0):
        raise BackupError("O diretório central do ZIP contém limites inválidos.")
    if entry_count != entries_on_disk:
        raise BackupError("Backups ZIP divididos em vários discos não são suportados.")
    if entry_count > MAX_RESTORE_ENTRIES:
        raise BackupError("O backup contém arquivos demais.")
    if central_size > MAX_RESTORE_CENTRAL_DIR_BYTES:
        raise BackupError("O diretório central do backup é grande demais.")

    concat = endrec[zipfile._ECD_LOCATION] - central_size - central_offset
    if endrec[zipfile._ECD_SIGNATURE] == zipfile.stringEndArchive64:
        concat -= zipfile.sizeEndCentDir64 + zipfile.sizeEndCentDir64Locator
    start_dir = central_offset + concat
    fp.seek(0, os.SEEK_END)
    file_size = fp.tell()
    if start_dir < 0 or start_dir > file_size or central_size > file_size - start_dir:
        raise BackupError("O diretório central do backup está fora dos limites do arquivo.")

    fp.seek(start_dir)
    consumed = 0
    actual_entries = 0
    while consumed < central_size:
        if actual_entries >= MAX_RESTORE_ENTRIES:
            raise BackupError("O backup contém arquivos demais.")
        if central_size - consumed < zipfile.sizeCentralDir:
            raise BackupError("O diretório central do backup está truncado.")
        fixed = fp.read(zipfile.sizeCentralDir)
        if len(fixed) != zipfile.sizeCentralDir:
            raise BackupError("O diretório central do backup está truncado.")
        centdir = struct.unpack(zipfile.structCentralDir, fixed)
        if centdir[zipfile._CD_SIGNATURE] != zipfile.stringCentralDir:
            raise BackupError("O diretório central do backup contém uma entrada inválida.")
        variable_size = (centdir[zipfile._CD_FILENAME_LENGTH]
                         + centdir[zipfile._CD_EXTRA_FIELD_LENGTH]
                         + centdir[zipfile._CD_COMMENT_LENGTH])
        record_size = zipfile.sizeCentralDir + variable_size
        if record_size > central_size - consumed:
            raise BackupError("Uma entrada do diretório central excede os limites do ZIP.")
        fp.seek(variable_size, os.SEEK_CUR)
        consumed += record_size
        actual_entries += 1

    if consumed != central_size or actual_entries != entry_count:
        raise BackupError("A quantidade de entradas do diretório central não confere.")
    fp.seek(0)


def _walk(folder: Path):
    """Percorre apenas diretórios reais e produz apenas arquivos regulares."""
    folder = Path(folder)
    if _is_link_or_junction(folder):
        return
    for dirpath, dirnames, filenames in os.walk(folder, followlinks=False):
        base = Path(dirpath)
        kept = []
        for name in dirnames:
            child = base / name
            try:
                if child.is_dir() and not _is_link_or_junction(child):
                    kept.append(name)
            except OSError:
                continue
        dirnames[:] = kept
        for name in filenames:
            p = base / name
            if _regular_file_stat(p) is not None:
                yield p


def _write_file_to_zip(z: zipfile.ZipFile, source: Path, arcname: str) -> int:
    """Escreve um arquivo regular sem reabrir links simbólicos; retorna bytes copiados."""
    source = Path(source)
    before = _regular_file_stat(source)
    if before is None:
        raise OSError(f"Arquivo não regular ou link: {source}")
    flags = os.O_RDONLY | getattr(os, "O_BINARY", 0) | getattr(os, "O_NOFOLLOW", 0)
    fd = os.open(source, flags)
    try:
        opened = os.fstat(fd)
        if not stat.S_ISREG(opened.st_mode) or (opened.st_dev, opened.st_ino) != (before.st_dev, before.st_ino):
            raise OSError(f"Arquivo mudou durante o backup: {source}")
        info = zipfile.ZipInfo(arcname, date_time=datetime.fromtimestamp(opened.st_mtime).timetuple()[:6])
        info.compress_type = z.compression
        info.external_attr = (stat.S_IFREG | (opened.st_mode & 0o777)) << 16
        copied = 0
        with os.fdopen(fd, "rb", closefd=False) as src, z.open(info, "w") as dst:
            while chunk := src.read(1024 * 1024):
                dst.write(chunk)
                copied += len(chunk)
        if copied != opened.st_size:
            raise OSError(f"Arquivo mudou durante o backup: {source}")
        return copied
    finally:
        os.close(fd)


def _ensure_real_directory(path: Path) -> Path:
    """Cria e revalida cada componente, sem atravessar symlinks ou junctions."""
    path = Path(os.path.abspath(path))
    current = Path(path.anchor)
    for part in path.parts[1:]:
        current = current / part
        if _is_link_or_junction(current):
            raise OSError(f"Diretório de destino contém link ou junction: {current}")
        try:
            current.mkdir()
        except FileExistsError:
            pass
        except OSError:
            if not current.is_dir() or _is_link_or_junction(current):
                raise OSError(f"Diretório de destino não é seguro: {current}")
        if _is_link_or_junction(current) or not current.is_dir():
            raise OSError(f"Diretório de destino não é seguro: {current}")
    return path


def _copy_regular_file(source: Path, dest: Path) -> bool:
    """Copia sem seguir links de origem/destino e sem sobrescrever arquivo existente."""
    source, dest = Path(source), Path(dest)
    before = _regular_file_stat(source)
    if before is None or _is_link_or_junction(dest) or dest.exists():
        return False
    flags = os.O_RDONLY | getattr(os, "O_BINARY", 0) | getattr(os, "O_NOFOLLOW", 0)
    fd = os.open(source, flags)
    try:
        opened = os.fstat(fd)
        if not stat.S_ISREG(opened.st_mode) or (opened.st_dev, opened.st_ino) != (before.st_dev, before.st_ino):
            return False
        # Cria os diretórios um a um e verifica novamente antes da abertura exclusiva.
        _ensure_real_directory(dest.parent)
        if _is_link_or_junction(dest) or dest.exists():
            return False
        _ensure_real_directory(dest.parent)
        if _is_link_or_junction(dest) or dest.exists():
            return False
        # O_EXCL impede sobrescrita e não segue um link no nome final.
        out_fd = os.open(dest, os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_BINARY", 0), 0o666)
        try:
            with os.fdopen(fd, "rb", closefd=False) as src, os.fdopen(out_fd, "wb") as out:
                shutil.copyfileobj(src, out, 1024 * 1024)
            shutil.copystat(source, dest, follow_symlinks=False)
            return True
        except BaseException:
            try:
                dest.unlink()
            except OSError:
                pass
            raise
    finally:
        os.close(fd)


def classify(rel: Path) -> str | None:
    """'save', 'config' ou None para um caminho relativo à pasta do jogo."""
    parts = [x.lower() for x in rel.parts]
    dirs, name = parts[:-1], parts[-1]
    if any(d in SAVE_DIRS for d in dirs):
        return "save"
    if Path(name).suffix in SAVE_EXT:
        return "save"
    if any(d in CONFIG_DIRS for d in dirs):
        return "config"
    if Path(name).suffix in CONFIG_EXT and len(parts) <= 2:
        return "config"
    return None


def collect(folder: Path) -> dict[str, list[Path]]:
    """Arquivos relativos a `folder`, separados em 'save' e 'config'."""
    out: dict[str, list[Path]] = {"save": [], "config": []}
    total = 0
    folder = Path(folder)
    if not folder.is_dir():
        return out
    for p in _walk(folder):
        rel = p.relative_to(folder)
        kind = classify(rel)
        if not kind:
            continue
        info = _regular_file_stat(p)
        if info is None:
            continue
        size = info.st_size
        if size > MAX_FILE or total + size > MAX_TOTAL:
            continue
        total += size
        out[kind].append(rel)
    return out


def make_backup(old_folder: Path, backups_dir: Path, label: str) -> Path | None:
    """Zip com saves e configurações da versão antiga. None se não havia nada."""
    files = collect(old_folder)
    rels = files["save"] + files["config"]
    if not rels:
        return None
    backups_dir = Path(backups_dir)
    if not _safe_backup_dir(backups_dir, create=True):
        raise OSError("A pasta de backups não é segura ou contém links simbólicos.")
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    safe = "".join(c if c.isalnum() or c in "._-" else "_" for c in label)[:40] or "versao"
    dest = backups_dir / f"{stamp}_{safe}.zip"
    fd, tmp_name = tempfile.mkstemp(prefix=f".{dest.stem}-", suffix=".tmp", dir=backups_dir)
    tmp = Path(tmp_name)
    try:
        with os.fdopen(fd, "w+b") as raw:
            with zipfile.ZipFile(raw, "w", zipfile.ZIP_DEFLATED) as z:
                for rel in rels:
                    try:
                        _write_file_to_zip(z, Path(old_folder) / rel, rel.as_posix())
                    except OSError:
                        continue
            raw.flush()
            os.fsync(raw.fileno())
        if not _safe_backup_dir(dest.parent):
            raise BackupError("A pasta de destino mudou ou deixou de ser segura durante o backup.")
        if _is_link_or_junction(dest) or (dest.exists() and _regular_file_stat(dest) is None):
            raise BackupError("O arquivo de destino mudou ou deixou de ser seguro durante o backup.")
        os.replace(tmp, dest)
    except BaseException:
        try:
            tmp.unlink()
        except OSError:
            pass
        raise
    prune(backups_dir)
    return dest


def prune(backups_dir: Path, keep: int = KEEP_BACKUPS) -> None:
    backups_dir = Path(backups_dir)
    if not _safe_backup_dir(backups_dir):
        return
    zips = sorted((p for p in backups_dir.glob("*.zip")
                   if _regular_file_stat(p) is not None), key=lambda p: p.name, reverse=True)
    for old in zips[keep:]:
        try:
            old.unlink()
        except OSError:
            pass


def carry_forward(old_folder: Path, new_folder: Path) -> int:
    """Copia os saves da versão antiga para a nova sem sobrescrever. Devolve quantos copiou."""
    old_folder, new_folder = Path(old_folder), Path(new_folder)
    if (not old_folder.is_dir() or _is_link_or_junction(old_folder)
            or _is_link_or_junction(new_folder) or old_folder.resolve() == new_folder.resolve()):
        return 0
    n = 0
    for rel in collect(old_folder)["save"]:
        dest = new_folder / rel
        try:
            dest.resolve().relative_to(new_folder.resolve())
            current = new_folder
            unsafe = False
            for part in rel.parts[:-1]:
                current = current / part
                if _is_link_or_junction(current):
                    unsafe = True
                    break
            if unsafe or _is_link_or_junction(dest):
                continue
            if _copy_regular_file(old_folder / rel, dest):
                n += 1
        except (OSError, ValueError):
            continue
    return n


MAX_RESTORE_ENTRIES = 100_000
MAX_RESTORE_FILE_BYTES = 8 * 1024 ** 3
MAX_RESTORE_TOTAL_BYTES = 20 * 1024 ** 3


def _restore_destination_safe(root: Path, dest: Path) -> bool:
    """Revalida o caminho de escrita sem atravessar links ou sair da raiz."""
    try:
        root = Path(root).resolve(strict=True)
        dest = Path(dest)
        relative = dest.relative_to(root)
        dest.resolve().relative_to(root)
        current = root
        for index, part in enumerate(relative.parts):
            current = current / part
            if _is_link_or_junction(current):
                return False
            # Componentes intermediários existentes precisam ser diretórios reais.
            if index < len(relative.parts) - 1 and current.exists() and not current.is_dir():
                return False
        return True
    except (OSError, RuntimeError, ValueError):
        return False

def _windows_restore_component_safe(part: str) -> bool:
    """Rejeita nomes que o Windows normaliza ou interpreta como dispositivos."""
    if not part or part.endswith((" ", ".")) or any(ord(char) < 32 for char in part):
        return False
    if any(char in '<>:"\\|?*' for char in part):
        return False
    stem = part.split(".", 1)[0].rstrip(" .").casefold()
    reserved = {"con", "prn", "aux", "nul", "conin$", "conout$", "clock$"}
    reserved.update(f"com{i}" for i in range(1, 10))
    reserved.update(f"lpt{i}" for i in range(1, 10))
    # Windows também reconhece algarismos sobrescritos em nomes COM/LPT.
    reserved.update(f"com{i}" for i in "¹²³")
    reserved.update(f"lpt{i}" for i in "¹²³")
    return stem not in reserved


def _restore_archive(backup_zip: Path, target: Path) -> int:
    """Restaura backup sem permitir traversal, links ou consumo ilimitado de disco."""
    target = Path(target)
    backup_zip = Path(backup_zip)
    n = total = 0
    with backup_zip.open("rb") as raw:
        _validate_open_file(raw, backup_zip)
        _preflight_restore_zip(raw)
        with zipfile.ZipFile(raw) as z:
            _validate_open_zip(z, backup_zip)
            if not _safe_backup_dir(target, create=True):
                raise BackupError("A pasta de destino da restauração não é segura ou contém links simbólicos.")
            root = target.resolve(strict=True)
            infos = z.infolist()
            if len(infos) > MAX_RESTORE_ENTRIES:
                raise BackupError("O backup contém arquivos demais.")
            safe_infos = []
            seen: set[str] = set()
            for info in infos:
                name = info.filename.replace("\\", "/")
                parts = name.split("/")
                if (not name or name.startswith("/") or name.startswith("//")
                        or "\\x00" in name or ":" in name
                        or any(part in ("", ".", "..") for part in parts[:-1])):
                    continue
                clean = name.rstrip("/")
                clean_parts = clean.split("/")
                if (not clean or any(part in ("", ".", "..") for part in clean_parts)
                        or any(not _windows_restore_component_safe(part) for part in clean_parts)):
                    continue
                mode = (info.external_attr >> 16) & 0o170000
                if mode in (0o120000, 0o060000):
                    continue
                if info.is_dir():
                    continue
                key_parts = [part.casefold() for part in clean_parts]
                key = "/".join(key_parts)
                if (key in seen or any("/".join(key_parts[:i]) in seen for i in range(1, len(key_parts)))
                        or any(existing.startswith(key + "/") for existing in seen)):
                    raise BackupError(f"O backup contém caminhos duplicados ou conflitantes: {name}")
                seen.add(key)
                if info.file_size < 0 or info.file_size > MAX_RESTORE_FILE_BYTES:
                    raise BackupError(f"Arquivo grande demais no backup: {name}")
                total += info.file_size
                if total > MAX_RESTORE_TOTAL_BYTES:
                    raise BackupError("O conteúdo do backup excede o limite seguro de 20 GiB.")
                safe_infos.append((info, clean.split("/")))

            restored = 0
            for info, parts in safe_infos:
                dest = root.joinpath(*parts)
                if not _restore_destination_safe(root, dest):
                    continue
                if dest.exists() and dest.is_dir():
                    continue
                # Revalida e cria os diretórios um a um. O check inicial acima não
                # protege contra uma junction/symlink introduzida antes do staging.
                try:
                    _ensure_real_directory(dest.parent)
                except OSError as e:
                    raise BackupError("A pasta de destino da restauração deixou de ser segura.") from e
                if not _restore_destination_safe(root, dest):
                    raise BackupError("A pasta de destino mudou durante a restauração.")
                # Escreve em arquivo exclusivo no mesmo diretório e publica por replace.
                # Assim, um link criado no destino após a validação nunca é seguido.
                fd, tmp_name = tempfile.mkstemp(prefix=".usagi-restore-", suffix=".tmp", dir=dest.parent)
                tmp = Path(tmp_name)
                written = 0
                try:
                    with os.fdopen(fd, "wb") as out, z.open(info) as src:
                        while chunk := src.read(1024 * 1024):
                            written += len(chunk)
                            restored += len(chunk)
                            if written > info.file_size or written > MAX_RESTORE_FILE_BYTES or restored > MAX_RESTORE_TOTAL_BYTES:
                                raise BackupError("O conteúdo real do backup excede os limites de segurança.")
                            out.write(chunk)
                        out.flush()
                        os.fsync(out.fileno())
                    if written != info.file_size:
                        raise BackupError(f"Tamanho inesperado no arquivo do backup: {info.filename}")
                    if not _restore_destination_safe(root, dest):
                        raise BackupError("A pasta ou o arquivo de destino mudou durante a restauração.")
                    os.replace(tmp, dest)
                except BaseException:
                    try:
                        tmp.unlink()
                    except OSError:
                        pass
                    raise
                n += 1
    return n



def restore(backup_zip: Path, target: Path) -> int:
    """Restaura um ZIP e normaliza falhas de leitura/compressão como BackupError."""
    try:
        return _restore_archive(backup_zip, target)
    except BackupError:
        raise
    except (OSError, ValueError, RuntimeError, NotImplementedError, EOFError,
            zipfile.BadZipFile, zipfile.LargeZipFile, zlib.error, lzma.LZMAError) as e:
        raise BackupError(f"Não foi possível ler ou restaurar este backup: {e}") from e


def list_backups(backups_dir: Path) -> list[Path]:
    backups_dir = Path(backups_dir)
    if not _safe_backup_dir(backups_dir):
        return []
    return sorted((p for p in backups_dir.glob("*.zip")
                   if _regular_file_stat(p) is not None), key=lambda p: p.name, reverse=True)


# ------------------------------------------------------------ backup manual
class BackupError(Exception):
    pass


def folder_size(folder: Path, skip_backups: bool = True) -> int:
    total = 0
    for p in _walk(Path(folder)):
        if skip_backups and BACKUP_DIR in p.relative_to(folder).parts[:-1]:
            continue
        try:
            total += p.stat().st_size
        except OSError:
            pass
    return total


def _check_dest(folder: Path, dest: Path, needed: int) -> None:
    folder = Path(folder).resolve()
    # Preserve o caminho lexical do arquivo final: resolve() aqui seguiria um
    # symlink escolhido como destino e poderia sobrescrever o arquivo apontado.
    dest = Path(os.path.abspath(os.fspath(dest)))
    if dest.suffix.lower() != ".zip":
        raise BackupError("O arquivo de backup precisa terminar em .zip.")
    if not _safe_backup_dir(dest.parent, create=True):
        raise BackupError("A pasta de destino não pode conter links simbólicos ou junctions.")
    try:
        resolved_parent = dest.parent.resolve(strict=True)
        dest = resolved_parent / dest.name
        dest.relative_to(folder)
    except ValueError:
        pass
    except (OSError, RuntimeError) as e:
        raise BackupError(f"Não consegui validar a pasta de destino: {e}") from e
    else:
        raise BackupError("O backup não pode ser salvo dentro da pasta do próprio jogo.")
    if _is_link_or_junction(dest):
        raise BackupError("O arquivo de destino não pode ser um link simbólico ou junction.")
    if dest.exists() and _regular_file_stat(dest) is None:
        raise BackupError("O destino já existe e não é um arquivo regular.")
    try:
        free = shutil.disk_usage(dest.parent).free
    except OSError as e:
        raise BackupError(f"Não consegui usar essa pasta: {e}") from e
    if needed and free < needed:
        raise BackupError(f"Pouco espaço no destino: o backup pode precisar de até {needed // 2**20} MB "
                          f"e há {free // 2**20} MB livres.")


def make_manual_backup(folder: Path, dest: Path, full: bool, progress=None, cancel=None) -> tuple[Path, int]:
    """Backup sob demanda: só saves/configs ou a pasta inteira. Devolve (zip, nº de arquivos).

    Grava num .part e só renomeia no fim, então um cancelamento ou erro nunca deixa um zip pela metade.
    """
    folder, dest = Path(folder), Path(dest)
    if not folder.is_dir():
        raise BackupError("A pasta do jogo não existe mais.")
    if full:
        rels = [p.relative_to(folder) for p in _walk(folder)
                if BACKUP_DIR not in p.relative_to(folder).parts[:-1]]
    else:
        c = collect(folder)
        rels = c["save"] + c["config"]
    if not rels:
        raise BackupError("Não encontrei saves nem configurações nesta pasta. "
                          "Use “O jogo inteiro” se quiser guardar tudo.")
    sizes = {}
    for rel in rels:
        info = _regular_file_stat(folder / rel)
        if info is None:
            sizes[rel] = 0
        else:
            sizes[rel] = info.st_size
    total = sum(sizes.values())
    _check_dest(folder, dest, total)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{dest.name}-", suffix=".part", dir=dest.parent)
    tmp = Path(tmp_name)
    done = n = 0
    try:
        with os.fdopen(fd, "w+b") as raw:
            with zipfile.ZipFile(raw, "w", zipfile.ZIP_DEFLATED, compresslevel=3) as z:
                for rel in rels:
                    if cancel is not None and cancel.is_set():
                        raise BackupError("Backup cancelado.")
                    try:
                        copied = _write_file_to_zip(z, folder / rel, rel.as_posix())
                    except OSError:
                        continue  # arquivo sumiu, virou link ou está em uso: segue com o resto
                    n += 1
                    done += copied
                    if progress:
                        progress("Compactando", done, total)
            raw.flush()
            os.fsync(raw.fileno())
        if not _safe_backup_dir(dest.parent):
            raise BackupError("A pasta de destino mudou ou deixou de ser segura durante o backup.")
        if _is_link_or_junction(dest) or (dest.exists() and _regular_file_stat(dest) is None):
            raise BackupError("O arquivo de destino mudou ou deixou de ser seguro durante o backup.")
        os.replace(tmp, dest)
    except BaseException:
        try:
            tmp.unlink()
        except OSError:
            pass
        raise
    return dest, n
