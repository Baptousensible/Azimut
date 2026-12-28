"""Archive de diagnostic : versions, binaires, journaux et préférences expurgées."""
from __future__ import annotations

import contextlib
import json
import os
import platform
import re
import sys
import tempfile
import zipfile
from pathlib import Path
from typing import Any

from azimut import __version__
from azimut.core import binaries
from azimut.core.paths import user_config_dir, user_log_dir

_LOG_PATTERNS = ("azimut.log*",)
_PATH_HINTS = ("path", "dir", "folder", "recent", "last_", "root", "destination", "output")
# Un chemin personnel est expurgé depuis son début jusqu'à la fin de la ligne : un
# dossier ou un fichier peut contenir espaces, apostrophes, parenthèses, etc., et les
# URL ont déjà été mises de côté. Les chemins Windows peuvent être écrits avec des
# antislashs doublés (repr Python / JSON) ou un préfixe UNC doublé aussi.
_URL = re.compile(r"(?i)\b(?:https?|ftp)://[^\s\"'<>]+")
_FILE_URL = re.compile(r"(?i)\bfile:[^\r\n\x00]*")
# Ligne de trace Python : seul le chemin entre guillemets est retiré, le numéro de
# ligne qui suit (« , line 42 ») reste lisible.
_TRACE = re.compile(r'(?m)^(\s*File ")[^"\r\n]*(")')
# Chemin absolu nu : lecteur Windows avec / ou \, partage UNC, ~/…, /… ou //…
# (le \x00 protège les URL déjà mises de côté par un espace réservé).
_BARE = re.compile(
    r"(?<![A-Za-z0-9_])(?:[A-Za-z]:[\\/]|\\\\|~[\\/]|/+(?=[^\s/]))[^\r\n\x00]*")


def _looks_like_path(value: str) -> bool:
    return (value.startswith(("/", "~", "\\\\"))
            or (len(value) > 2 and value[1] == ":" and value[2] in "\\/"))


def sanitize(value: Any, key: str = "") -> Any:
    """Retire les chemins personnels des préférences avant de les joindre.

    Les clés qui désignent un dossier ou un fichier sont remplacées en bloc ; toute
    chaîne qui ressemble à un chemin absolu l'est aussi, y compris dans une liste.
    """
    lowered = key.lower()
    if isinstance(value, dict):
        return {k: sanitize(v, k) for k, v in value.items()}
    if isinstance(value, list):
        return [sanitize(v, "") for v in value]
    if isinstance(value, str):
        if _looks_like_path(value) or any(hint in lowered for hint in _PATH_HINTS):
            return "<expurgé>"
    return value


def _system_text() -> str:
    from PySide6 import __version__ as pyside_version
    from PySide6.QtCore import qVersion

    return "\n".join([
        f"Azimut {__version__}",
        f"Python {sys.version.split()[0]}",
        f"PySide6 {pyside_version} (Qt {qVersion()})",
        f"Système {platform.platform()}",
        f"Architecture {platform.machine()}",
    ]) + "\n"


def _binaries_text() -> str:
    lines = []
    for name in binaries.KNOWN_BINARIES:
        try:
            info = binaries.resolve(name)
        except Exception as exc:                     # un binaire cassé ne doit pas bloquer l'archive
            lines.append(f"{name} : erreur ({exc})")
            continue
        if info is None or not info.available:
            lines.append(f"{name} : introuvable")
        else:
            lines.append(f"{name} : {info.source} — {info.version or 'version inconnue'} — {info.path}")
    return "\n".join(lines) + "\n"


def _preferences_text(prefs_path: Path) -> str:
    try:
        raw = json.loads(prefs_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return "{}\n"
    return json.dumps(sanitize(raw), indent=2, ensure_ascii=False, sort_keys=True) + "\n"


def redact_log(text: str) -> str:
    """Retire les chemins personnels d'un texte (journal, rapport de binaires).

    Les URL et les chemins relatifs sont conservés ; les chemins absolus Unix, Windows
    (y compris les partages UNC) et les chemins commençant par ``~`` deviennent
    ``<chemin>``, même quand un dossier contient des espaces.
    """
    urls: list[str] = []

    def keep_url(match: re.Match) -> str:
        urls.append(match.group())
        return f"\x00U{len(urls) - 1}\x00"

    text = _URL.sub(keep_url, text)
    text = _TRACE.sub(r"\1<chemin>\2", text)
    text = _FILE_URL.sub("<chemin>", text)
    text = _BARE.sub("<chemin>", text)
    for index, url in enumerate(urls):
        text = text.replace(f"\x00U{index}\x00", url)
    return text


def build_diagnostic(destination: Path, *, logs_dir: Path | None = None,
                     prefs_path: Path | None = None) -> Path:
    """Écrit une archive ZIP et renvoie son chemin ; les erreurs de lecture sont tolérées."""
    destination = Path(destination)
    destination.parent.mkdir(parents=True, exist_ok=True)
    logs = Path(logs_dir) if logs_dir is not None else user_log_dir()
    prefs = Path(prefs_path) if prefs_path is not None else user_config_dir() / "preferences.json"
    # Écriture dans un temporaire voisin puis remplacement atomique : un lien placé sur la
    # destination est remplacé, jamais suivi, et une archive tronquée ne reste pas sur disque.
    fd, tmp_name = tempfile.mkstemp(dir=str(destination.parent), prefix=destination.name + ".",
                                   suffix=".tmp")
    os.close(fd)
    try:
        with zipfile.ZipFile(tmp_name, "w", zipfile.ZIP_DEFLATED) as archive:
            archive.writestr("systeme.txt", _system_text())
            archive.writestr("binaires.txt", redact_log(_binaries_text()))
            archive.writestr("preferences.json", _preferences_text(prefs))
            for pattern in _LOG_PATTERNS:
                for log_path in sorted(logs.glob(pattern)):
                    if log_path.is_file():
                        try:
                            archive.writestr(f"journaux/{log_path.name}",
                                            redact_log(log_path.read_text(encoding="utf-8", errors="replace")))
                        except (OSError, ValueError):
                            continue
        os.replace(tmp_name, destination)
    except BaseException:
        with contextlib.suppress(OSError):
            os.unlink(tmp_name)
        raise
    return destination
