"""Atualização do próprio launcher pelas releases do repositório dele no GitHub.

No .exe (PyInstaller), baixa o zip, confere o SHA-256 quando publicado, extrai numa pasta
temporária e entrega a troca para um script .bat que espera o launcher fechar, copia os
arquivos por cima e abre a versão nova. Rodando pelo código-fonte, só abre a página da release.
"""
from __future__ import annotations

import os
import re
import shutil
import sys
import tempfile
import threading
from pathlib import Path
from typing import Callable

from . import __version__, backup, edition, installer
from .errors import InstallError
from .github_api import Asset, GitHubClient, Release

REPO = "usaginoyami/UsagiGameLauncher"
CHECK_EVERY = 12 * 3600


def parse_version(tag: str) -> tuple[int, ...]:
    nums = re.findall(r"\d+", tag.split("-")[0])
    return tuple(int(n) for n in nums[:4]) or (0,)


def is_newer(tag: str, current: str = __version__) -> bool:
    a, b = parse_version(tag), parse_version(current)
    n = max(len(a), len(b))
    return a + (0,) * (n - len(a)) > b + (0,) * (n - len(b))


def find_update(client: GitHubClient) -> tuple[Release, Asset | None] | None:
    """Release estável mais nova que a versão em uso, com o pacote Windows (se houver)."""
    rel = client.latest_release(REPO, allow_prerelease=False)
    if rel is None or not is_newer(rel.tag):
        return None
    mine = [a for a in rel.assets if edition.asset_matches(a.name)]
    return rel, installer.pick_asset(mine, "windows|win")


def can_self_replace() -> bool:
    """Só no .exe empacotado e com permissão de escrita na pasta do programa."""
    if not getattr(sys, "frozen", False):
        return False
    app_dir = Path(sys.executable).resolve().parent
    try:
        with tempfile.NamedTemporaryFile(dir=app_dir, prefix=".w", delete=True):
            pass
    except OSError:
        return False
    return True


def download_update(client: GitHubClient, asset: Asset, work_dir: Path,
                    progress: Callable[[str, int, int], None] | None = None,
                    cancel: threading.Event | None = None) -> Path:
    """Baixa e extrai; devolve a pasta que contém o executável novo."""
    work_dir = Path(work_dir).absolute()
    if not backup._safe_backup_dir(work_dir, create=True):
        raise InstallError("A pasta de trabalho da atualização não é segura ou contém links simbólicos.")
    # Cada execução recebe uma pasta exclusiva. Nunca apaga backups de rollback ou
    # arquivos deixados por outra atualização.
    stage = Path(tempfile.mkdtemp(prefix=".update-", dir=work_dir))
    try:
        archive = stage / installer.safe_name(asset.name)
        client.download(asset.url, archive, (lambda d, t: progress("Baixando", d, t)) if progress else None,
                        cancel, asset.size)
        expected = installer.parse_digest(asset.digest)
        if not re.fullmatch(r"[0-9a-f]{64}", expected):
            raise InstallError("A atualização não publicou um SHA-256 válido. Download recusado.")
        if installer.sha256_file(archive, cancel) != expected:
            raise InstallError("O SHA-256 da atualização não confere. Nada foi alterado.")
        out = stage / "novo"
        out.mkdir()
        installer.extract(archive, out, (lambda d, t: progress("Extraindo", d, t)) if progress else None, cancel)
        archive.unlink(missing_ok=True)
        for exe in out.rglob(edition.exe_name()):
            return exe.parent
        raise InstallError(f"A atualização não contém {edition.exe_name()}. Nada foi alterado.")
    except BaseException:
        shutil.rmtree(stage, ignore_errors=True)
        raise


def _bat_path(path: Path) -> str:
    """Escapa % em caminhos literais inseridos em um arquivo .bat."""
    return str(path).replace("%", "%%")


def build_updater_script(new_dir: Path, app_dir: Path, pid: int) -> str:
    """Script .bat: espera o launcher fechar, faz backup, atualiza e restaura se falhar."""
    new_dir, app_dir = Path(new_dir), Path(app_dir)
    src_path, dst_path = _bat_path(new_dir), _bat_path(app_dir)
    backup_path, exe_path = _bat_path(new_dir.parent / "backup"), _bat_path(app_dir / edition.exe_name())
    return "\r\n".join([
        "@echo off",
        "chcp 65001 >nul",
        "setlocal DisableDelayedExpansion",
        f'set "SRC={src_path}"',
        f'set "DST={dst_path}"',
        f'set "BAK={backup_path}"',
        ":wait",
        f'tasklist /FI "PID eq {pid}" 2>nul | find "{pid}" >nul',
        "if not errorlevel 1 (",
        "  timeout /t 1 /nobreak >nul",
        "  goto wait",
        ")",
        'if exist "%BAK%" rmdir /S /Q "%BAK%"',
        'mkdir "%BAK%"',
        'xcopy "%DST%\\*" "%BAK%\\" /E /H /K /Y /I /Q >nul',
        "if errorlevel 1 goto backup_failed",
        'xcopy "%SRC%\\*" "%DST%\\" /E /H /K /Y /I /Q >nul',
        "if errorlevel 1 goto restore_backup",
        f'start "" "{exe_path}"',
        "goto cleanup",
        ":restore_backup",
        'rmdir /S /Q "%DST%"',
        'if exist "%DST%" goto restore_failed',
        'xcopy "%BAK%\\*" "%DST%\\" /E /H /K /Y /I /Q >nul',
        "if errorlevel 1 goto restore_failed",
        'echo A atualizacao falhou; backup restaurado. > "%DST%\\update_failed.txt"',
        'rmdir /S /Q "%BAK%" >nul 2>&1',
        "goto cleanup",
        ":restore_failed",
        'echo Falha ao restaurar. Backup preservado em "%BAK%". > "%BAK%\\RESTORE_FAILED.txt"',
        "goto cleanup",
        ":backup_failed",
        'echo Nao foi possivel criar backup; atualizacao cancelada. > "%DST%\\update_failed.txt"',
        ":cleanup",
        'rmdir /S /Q "%SRC%" >nul 2>&1',
        '(goto) 2>nul & del "%~f0"',
        "",
    ])


def start_updater(new_dir: Path, work_dir: Path) -> None:
    """Grava e dispara um .bat exclusivo (só Windows). O chamador deve fechar o launcher."""
    import subprocess

    work_dir = Path(work_dir).absolute()
    if not backup._safe_backup_dir(work_dir):
        raise InstallError("A pasta de trabalho da atualização não é segura ou contém links.")

    app_dir = Path(sys.executable).resolve().parent
    # mkstemp cria o arquivo de forma exclusiva: não segue links nem sobrescreve
    # um script deixado por outra execução ou colocado previamente no diretório.
    fd, bat_name = tempfile.mkstemp(prefix=".aplicar-atualizacao-", suffix=".bat", dir=work_dir)
    bat = Path(bat_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="") as script:
            script.write(build_updater_script(new_dir, app_dir, os.getpid()))
        flags = getattr(subprocess, "CREATE_NO_WINDOW", 0) | getattr(subprocess, "DETACHED_PROCESS", 0)
        subprocess.Popen(["cmd.exe", "/c", str(bat)], creationflags=flags, close_fds=True)
    except BaseException:
        try:
            bat.unlink()
        except OSError:
            pass
        raise
