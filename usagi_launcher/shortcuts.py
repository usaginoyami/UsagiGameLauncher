"""Atalhos: .lnk no desktop e entrada de jogo fora da Steam (shortcuts.vdf).

Só funciona no Windows (PowerShell e registro). A lógica do arquivo da Steam é pura e testável.
"""
from __future__ import annotations

import os
import re
import shutil
import stat
import struct
import subprocess
import sys
import zlib
from datetime import datetime
from pathlib import Path


class ShortcutError(Exception):
    pass


MAX_SHORTCUTS_BYTES = 16 * 1024 * 1024
MAX_VDF_DEPTH = 64
MAX_VDF_ENTRIES = 100_000


def _safe_file_name(name: str) -> str:
    cleaned = re.sub(r'[<>:"/\\|?*\x00-\x1f]', " ", name).strip(" .")
    return re.sub(r"\s+", " ", cleaned)[:80] or "Jogo"


def _is_link_or_reparse(path: Path) -> bool:
    try:
        info = path.lstat()
    except FileNotFoundError:
        return False
    if stat.S_ISLNK(info.st_mode):
        return True
    attrs = getattr(info, "st_file_attributes", 0)
    return bool(attrs & getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400))


def _reject_link(path: Path) -> None:
    if _is_link_or_reparse(path):
        raise ShortcutError(f"Por segurança, não vou acessar um link na pasta da Steam: {path.name}")


def _require_directory(path: Path) -> None:
    _reject_link(path)
    try:
        info = path.lstat()
    except FileNotFoundError as e:
        raise ShortcutError(f"Pasta da Steam não encontrada: {path.name}") from e
    if not stat.S_ISDIR(info.st_mode):
        raise ShortcutError(f"O caminho não é uma pasta normal: {path.name}")


def _open_regular_read(path: Path):
    # Revalida o diretório pai no ponto de abertura; validar apenas o arquivo
    # não impede que um diretório Steam seja trocado por junction/reparse point.
    _require_directory(path.parent)
    _reject_link(path)
    flags = os.O_RDONLY | getattr(os, "O_BINARY", 0) | getattr(os, "O_NOFOLLOW", 0)
    fd = os.open(path, flags)
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise ShortcutError(f"O arquivo de atalhos não é um arquivo normal: {path.name}")
        return os.fdopen(fd, "rb")
    except BaseException:
        os.close(fd)
        raise


def _read_shortcuts(path: Path) -> bytes | None:
    _require_directory(path.parent)
    _reject_link(path)
    try:
        stream = _open_regular_read(path)
    except FileNotFoundError:
        return None
    with stream:
        data = stream.read(MAX_SHORTCUTS_BYTES + 1)
    if len(data) > MAX_SHORTCUTS_BYTES:
        raise ShortcutError("O arquivo de atalhos da Steam excede o limite seguro de 16 MiB.")
    return data


def _backup_shortcuts(source: Path) -> Path:
    """Cria backup exclusivo; nunca substitui um backup já existente."""
    _require_directory(source.parent)
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    for index in range(100):
        suffix = f"-{index}" if index else ""
        backup = source.with_name(f"shortcuts.vdf.usagi-{stamp}{suffix}.bak")
        _require_directory(source.parent)
        _reject_link(backup)
        flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_BINARY", 0)
        flags |= getattr(os, "O_NOFOLLOW", 0)
        try:
            fd = os.open(backup, flags, 0o600)
        except FileExistsError:
            continue
        try:
            with _open_regular_read(source) as src:
                with os.fdopen(fd, "wb") as dst:
                    shutil.copyfileobj(src, dst)
                    dst.flush()
                    os.fsync(dst.fileno())
        except BaseException:
            try:
                os.close(fd)
            except OSError:
                pass
            try:
                backup.unlink()
            except OSError:
                pass
            raise
        return backup
    raise ShortcutError("Não foi possível criar um nome exclusivo para o backup da Steam.")


def _write_shortcuts_atomic(target: Path, data: bytes) -> None:
    """Escreve em temporário exclusivo e troca o destino atomicamente."""
    _require_directory(target.parent)
    _reject_link(target)
    temp = target.with_suffix(".tmp")
    _reject_link(temp)
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_BINARY", 0)
    flags |= getattr(os, "O_NOFOLLOW", 0)
    _require_directory(target.parent)
    fd = os.open(temp, flags, 0o600)
    created = True
    try:
        with os.fdopen(fd, "wb") as stream:
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        _require_directory(target.parent)
        _reject_link(target)
        os.replace(temp, target)
        created = False
    finally:
        if created:
            try:
                temp.unlink()
            except FileNotFoundError:
                pass


# ------------------------------------------------------------------ desktop
LNK_SCRIPT = """$ErrorActionPreference = 'Stop'
$folder = [Environment]::GetFolderPath('Desktop')
$path = Join-Path $folder ($env:USAGI_NAME + '.lnk')
$s = (New-Object -ComObject WScript.Shell).CreateShortcut($path)
$s.TargetPath = $env:USAGI_TARGET
$s.WorkingDirectory = $env:USAGI_DIR
$s.Arguments = $env:USAGI_ARGS
$s.IconLocation = $env:USAGI_TARGET
$s.Save()
Write-Output $path
"""


def create_desktop_shortcut(name: str, exe: str | os.PathLike, args: str = "") -> Path:
    if sys.platform != "win32":
        raise ShortcutError("Atalhos do desktop só funcionam no Windows.")
    exe = Path(exe)
    if not exe.is_file():
        raise ShortcutError("O executável do jogo não foi encontrado.")
    env = dict(os.environ, USAGI_NAME=_safe_file_name(name), USAGI_TARGET=str(exe),
               USAGI_DIR=str(exe.parent), USAGI_ARGS=args)
    flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    try:
        r = subprocess.run(["powershell", "-NoProfile", "-NonInteractive", "-Command", LNK_SCRIPT],
                           env=env, capture_output=True, text=True, timeout=30, creationflags=flags)
    except (OSError, subprocess.SubprocessError) as e:
        raise ShortcutError(f"Não consegui rodar o PowerShell: {e}") from e
    out = (r.stdout or "").strip().splitlines()
    if r.returncode != 0 or not out:
        raise ShortcutError((r.stderr or "O Windows recusou criar o atalho.").strip()[:300])
    return Path(out[-1].strip())


# ------------------------------------------------------------------- Steam
# Formato binário do VDF: 0x00 = bloco, 0x01 = texto, 0x02 = inteiro de 32 bits, 0x08 = fim do bloco.
def _read_cstr(data: bytes, pos: int) -> tuple[str, int]:
    end = data.index(b"\x00", pos)
    return data[pos:end].decode("utf-8", "replace"), end + 1


def parse_vdf(data: bytes) -> dict:
    if not isinstance(data, bytes) or len(data) > MAX_SHORTCUTS_BYTES:
        raise ShortcutError("O arquivo de atalhos da Steam excede o limite seguro de 16 MiB.")
    entry_count = 0

    def block(pos: int, depth: int = 0) -> tuple[dict, int]:
        nonlocal entry_count
        if depth > MAX_VDF_DEPTH:
            raise ShortcutError("O arquivo de atalhos da Steam tem blocos aninhados demais.")
        out: dict = {}
        while True:
            if pos >= len(data):
                raise ShortcutError("O arquivo de atalhos da Steam está truncado: bloco sem terminador.")
            kind = data[pos]
            pos += 1
            if kind == 8:
                return out, pos
            entry_count += 1
            if entry_count > MAX_VDF_ENTRIES:
                raise ShortcutError("O arquivo de atalhos da Steam contém entradas demais.")
            key, pos = _read_cstr(data, pos)
            if kind == 0:
                out[key], pos = block(pos, depth + 1)
            elif kind == 1:
                out[key], pos = _read_cstr(data, pos)
            elif kind == 2:
                out[key] = struct.unpack_from("<I", data, pos)[0]
                pos += 4
            else:
                raise ShortcutError("Arquivo de atalhos da Steam em formato desconhecido.")
        return out, pos

    try:
        parsed, end = block(0)
        if end != len(data):
            raise ShortcutError("O arquivo de atalhos da Steam contém dados extras após o bloco principal.")
    except (ValueError, struct.error, IndexError) as e:
        raise ShortcutError("Não consegui ler o arquivo de atalhos da Steam.") from e
    return parsed


def dump_vdf(d: dict) -> bytes:
    """Serializa VDF sem permitir estruturas ou strings que gerem arquivo inválido."""
    out = bytearray()
    entry_count = 0

    def append(blob: bytes) -> None:
        if len(out) + len(blob) > MAX_SHORTCUTS_BYTES:
            raise ShortcutError("O arquivo de atalhos da Steam excede o limite seguro de 16 MiB.")
        out.extend(blob)

    def cstr(value: str) -> None:
        if not isinstance(value, str) or "\x00" in value:
            raise ShortcutError("Não é possível gravar texto inválido no arquivo de atalhos da Steam.")
        try:
            encoded = value.encode("utf-8")
        except UnicodeEncodeError as e:
            raise ShortcutError("Não é possível codificar texto do arquivo de atalhos da Steam.") from e
        append(encoded + b"\x00")

    def block(m: dict, depth: int = 0) -> None:
        nonlocal entry_count
        if depth > MAX_VDF_DEPTH:
            raise ShortcutError("O arquivo de atalhos da Steam tem blocos aninhados demais.")
        if not isinstance(m, dict):
            raise ShortcutError("A estrutura do arquivo de atalhos da Steam é inválida.")
        for key, val in m.items():
            entry_count += 1
            if entry_count > MAX_VDF_ENTRIES:
                raise ShortcutError("O arquivo de atalhos da Steam contém entradas demais.")
            if isinstance(val, dict):
                append(b"\x00")
                cstr(key)
                block(val, depth + 1)
            elif isinstance(val, int):
                append(b"\x02")
                cstr(key)
                append(struct.pack("<I", val & 0xFFFFFFFF))
            else:
                append(b"\x01")
                cstr(key)
                cstr(str(val))
        append(b"\x08")

    block(d)
    return bytes(out)


def steam_app_id(exe: str, name: str) -> int:
    return (zlib.crc32((exe + name).encode("utf-8")) & 0xFFFFFFFF) | 0x80000000


def add_to_vdf(data: bytes | None, name: str, exe: str, start_dir: str, args: str = "") -> tuple[bytes, bool]:
    """Acrescenta o jogo. Devolve (novo conteúdo, se acrescentou). Não duplica o mesmo jogo."""
    parsed = parse_vdf(data) if data else {}
    key = next((k for k in parsed if k.lower() == "shortcuts"), "shortcuts")
    shortcuts = parsed.get(key)
    if shortcuts is not None and not isinstance(shortcuts, dict):
        raise ShortcutError("A seção de atalhos do arquivo da Steam tem formato inválido.")
    if shortcuts is None:
        shortcuts = {}
    quoted = f'"{exe}"'
    for item in shortcuts.values():
        if not isinstance(item, dict):
            continue
        have = {k.lower(): v for k, v in item.items()}
        if have.get("exe") == quoted and have.get("appname") == name:
            return (data or dump_vdf({key: shortcuts})), False
    nxt = max((int(k) for k in shortcuts if str(k).isdigit()), default=-1) + 1
    shortcuts[str(nxt)] = {
        "appid": steam_app_id(quoted, name), "AppName": name, "Exe": quoted,
        "StartDir": f'"{start_dir}"', "icon": exe, "ShortcutPath": "", "LaunchOptions": args,
        "IsHidden": 0, "AllowDesktopConfig": 1, "AllowOverlay": 1, "OpenVR": 0, "Devkit": 0,
        "DevkitGameID": "", "DevkitOverrideAppID": 0, "LastPlayTime": 0, "FlatpakAppID": "",
        "tags": {},
    }
    parsed[key] = shortcuts
    return dump_vdf(parsed), True


def steam_dir() -> Path | None:
    if sys.platform != "win32":
        return None
    try:
        import winreg  # type: ignore

        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, r"Software\Valve\Steam") as k:
            value, _ = winreg.QueryValueEx(k, "SteamPath")
        p = Path(value)
        return p if p.is_dir() else None
    except OSError:
        return None


def steam_running() -> bool:
    if sys.platform != "win32":
        return False
    try:
        r = subprocess.run(["tasklist", "/FI", "IMAGENAME eq steam.exe", "/NH"], capture_output=True,
                           text=True, timeout=15, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    except (OSError, subprocess.SubprocessError):
        return False
    return "steam.exe" in (r.stdout or "").lower()


def add_to_steam(name: str, exe: str | os.PathLike, args: str = "", base: Path | None = None,
                 running: bool | None = None) -> list[Path]:
    """Adiciona o jogo à biblioteca da Steam de cada conta deste PC. Devolve os arquivos alterados."""
    exe = Path(exe)
    if not exe.is_file():
        raise ShortcutError("O executável do jogo não foi encontrado.")
    base = Path(base) if base is not None else steam_dir()
    if base is None:
        raise ShortcutError("Não encontrei a Steam neste computador.")
    if (steam_running() if running is None else running):
        raise ShortcutError("Feche a Steam antes de adicionar o jogo: ela regrava esse arquivo ao sair "
                            "e apagaria a mudança.")

    _require_directory(base)
    userdata = base / "userdata"
    _require_directory(userdata)
    users: list[Path] = []
    with os.scandir(userdata) as entries:
        for entry in entries:
            if not entry.name.isdigit() or entry.name == "0":
                continue
            if entry.is_dir(follow_symlinks=False):
                user = Path(entry.path)
                _reject_link(user)
                users.append(user)
    if not users:
        raise ShortcutError("Não achei nenhuma conta da Steam neste computador (abra a Steam uma vez).")

    changed: list[Path] = []
    for user in users:
        _require_directory(user)
        config = user / "config"
        _require_directory(user)
        _reject_link(config)
        if not config.exists():
            config.mkdir()
        _require_directory(config)
        target = config / "shortcuts.vdf"
        data = _read_shortcuts(target)
        new, added = add_to_vdf(data, name, str(exe), str(exe.parent), args)
        if not added:
            continue
        if data is not None:
            _backup_shortcuts(target)
        _write_shortcuts_atomic(target, new)
        changed.append(target)
    return changed
