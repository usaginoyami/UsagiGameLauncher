from __future__ import annotations

import os
import sys
from pathlib import Path

APP_DIR_NAME = "UsagiGameLauncher"
_override: Path | None = None


def set_data_dir(path: str | os.PathLike | None) -> None:
    """Define uma pasta de dados alternativa (perfil separado, testes)."""
    global _override
    _override = Path(path) if path else None


def data_dir() -> Path:
    if _override is not None:
        base = _override
    elif os.environ.get("USAGI_DATA_DIR"):
        base = Path(os.environ["USAGI_DATA_DIR"])
    else:
        root = (
            os.environ.get("LOCALAPPDATA")
            or os.environ.get("XDG_DATA_HOME")
            or str(Path.home() / ".local" / "share")
        )
        from . import edition
        base = Path(root) / edition.data_folder()
    base.mkdir(parents=True, exist_ok=True)
    return base


def sub_dir(name: str) -> Path:
    p = data_dir() / name
    p.mkdir(parents=True, exist_ok=True)
    return p


def default_install_dir() -> Path:
    return Path.home() / "Games" / APP_DIR_NAME


def resource_path(rel: str) -> Path:
    """Caminho de um recurso empacotado (funciona dentro do PyInstaller)."""
    root = Path(getattr(sys, "_MEIPASS", Path(__file__).resolve().parent.parent))
    return root / rel


def _is_link_or_junction(path: Path) -> bool:
    """Detecta symlinks, junctions e qualquer reparse point do Windows."""
    import stat

    path = Path(path)
    try:
        info = path.lstat()
    except FileNotFoundError:
        return False
    except OSError:
        return True
    if stat.S_ISLNK(info.st_mode):
        return True
    attrs = getattr(info, "st_file_attributes", 0)
    reparse = getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400)
    if attrs & reparse:
        return True
    is_junction = getattr(path, "is_junction", None)
    try:
        return bool(is_junction()) if callable(is_junction) else False
    except OSError:
        return True


def safe_game_root(root: str | os.PathLike, repo: str, install_dir: str | os.PathLike) -> Path | None:
    """Valida a pasta-raiz exclusiva de um jogo antes de uma remoção recursiva."""
    if (not isinstance(root, (str, os.PathLike)) or not isinstance(repo, str)
            or not isinstance(install_dir, (str, os.PathLike))):
        return None
    candidate, base = Path(root), Path(install_dir)
    repo_name = repo.rsplit("/", 1)[-1] if isinstance(repo, str) else ""
    safe_repo_name = "".join(c if c.isalnum() or c in "._-" else "_" for c in repo_name).strip(" .")
    if (not candidate.is_absolute() or not base.is_absolute() or _is_link_or_junction(base) or not safe_repo_name
            or candidate.name != safe_repo_name):
        return None
    if any(part == ".." for part in candidate.parts) or _is_link_or_junction(candidate):
        return None
    try:
        resolved = candidate.resolve(strict=True)
        home = Path.home().resolve()
        resolved_base = base.resolve(strict=True)
        if (not resolved.is_dir() or resolved == Path(resolved.anchor) or resolved == home
                or resolved_base == Path(resolved_base.anchor) or resolved_base == home):
            return None
        if resolved.parent != resolved_base or resolved.parent == home:
            return None
    except (OSError, RuntimeError):
        return None
    return resolved


def safe_version_folder(folder: str | os.PathLike, root: Path) -> Path | None:
    """Aceita somente uma pasta de versão direta, existente e sem link, dentro da raiz."""
    if not isinstance(folder, (str, os.PathLike)):
        return None
    candidate = Path(folder)
    if not candidate.is_absolute() or _is_link_or_junction(candidate):
        return None
    try:
        resolved_root = root.resolve(strict=True)
        resolved = candidate.resolve(strict=True)
        if not resolved.is_dir() or resolved.parent != resolved_root:
            return None
        return resolved
    except (OSError, RuntimeError):
        return None




def safe_manual_restore_folder(folder: str | os.PathLike, exe: str | os.PathLike | None = None) -> Path | None:
    """Valida uma instalação manual antes de gravar arquivos nela durante uma restauração."""
    if not isinstance(folder, (str, os.PathLike)) or (exe is not None and not isinstance(exe, (str, os.PathLike))):
        return None
    candidate = Path(folder)
    if not candidate.is_absolute() or any(part == ".." for part in candidate.parts):
        return None
    try:
        # Verifica cada componente existente para não atravessar symlinks ou junctions.
        current = Path(candidate.anchor)
        for part in candidate.parts[1:]:
            current = current / part
            if _is_link_or_junction(current):
                return None
        resolved = candidate.resolve(strict=True)
        if not resolved.is_dir() or resolved == Path(resolved.anchor) or resolved == Path.home().resolve():
            return None
        if exe:
            executable = Path(exe)
            if not executable.is_absolute() or any(part == ".." for part in executable.parts):
                return None
            current = Path(executable.anchor)
            for part in executable.parts[1:]:
                current = current / part
                if _is_link_or_junction(current):
                    return None
            resolved_exe = executable.resolve(strict=True)
            if not resolved_exe.is_file() or resolved_exe == resolved or resolved not in resolved_exe.parents:
                return None
        return resolved
    except (OSError, RuntimeError):
        return None
