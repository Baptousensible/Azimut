"""Résolution d'outils système dans des emplacements de confiance, jamais dans le PATH.

Un processus local peut modifier le PATH hérité par Azimut. Pour les outils qui
vérifient une signature, élèvent les privilèges ou lisent un fichier en tant que
root, chercher d'abord dans le PATH permettrait de lancer un faux outil. On ne
considère donc que des dossiers système fixes, non modifiables par les autres
comptes. Les outils d'interface sans privilège (aperçu PDF, accessibilité) acceptent en
plus quelques dossiers locaux d'installation (``/usr/local/bin``,
``/opt/homebrew/bin``) s'ils ne sont pas modifiables par un autre compte.
"""
from __future__ import annotations

import os
import re
import stat
import sys
from pathlib import Path

_SYSTEM_DIRS = ("/usr/bin", "/bin", "/usr/sbin", "/sbin")
_LOCAL_DIRS = ("/usr/local/bin", "/opt/homebrew/bin")
_TOOL_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*\Z")


def _windows_system32() -> Path:
    """Dossier System32 réel de Windows (API système, repli sur les variables usuelles)."""
    if os.name == "nt":
        try:
            import ctypes

            buffer = ctypes.create_unicode_buffer(32768)
            directory = (Path(buffer.value) if ctypes.windll.kernel32  # type: ignore[attr-defined]
                         .GetSystemDirectoryW(buffer, len(buffer)) else None)
        except Exception:                                # API indisponible : repli
            directory = None
        if directory is not None:
            return directory
    root = os.environ.get("SystemRoot") or os.environ.get("WINDIR") or r"C:\Windows"
    return Path(root) / "System32"


def _dir_is_trusted(directory: Path, *, allow_local: bool) -> bool:
    """Dossier réel, non modifiable par groupe ou tiers ; racine (ou compte courant)."""
    try:
        info = os.stat(directory)
    except OSError:
        return False
    if not stat.S_ISDIR(info.st_mode):
        return False
    if info.st_mode & 0o022:
        return False
    if info.st_uid == 0:
        return True
    if allow_local and hasattr(os, "geteuid") and info.st_uid == os.geteuid():
        return True
    return False


def find_system_tool(name: str, *, allow_local: bool = False) -> str | None:
    """Chemin absolu d'un outil système, ou None s'il est absent des dossiers de confiance.

    ``allow_local`` applique la politique du module : il autorise en plus les dossiers
    locaux pour les outils sans privilège, et jamais pour un outil élevé, un gestionnaire
    de paquets ou une vérification de signature. Le PATH et les chemins relatifs ne sont
    jamais consultés.
    """
    if not isinstance(name, str) or not _TOOL_NAME_RE.fullmatch(name):
        return None
    if sys.platform == "win32":
        executable = name if name.lower().endswith(".exe") else f"{name}.exe"
        candidate = _windows_system32() / executable
        try:
            info = candidate.stat()
        except OSError:
            return None
        return str(candidate) if stat.S_ISREG(info.st_mode) else None
    directories = _SYSTEM_DIRS + (_LOCAL_DIRS if allow_local else ())
    for directory in directories:
        path = Path(directory)
        if not _dir_is_trusted(path, allow_local=allow_local):
            continue
        candidate = path / name
        try:
            info = candidate.stat()
        except OSError:
            continue
        if stat.S_ISREG(info.st_mode) and os.access(candidate, os.X_OK):
            return str(candidate)
    return None


__all__ = ("find_system_tool",)
