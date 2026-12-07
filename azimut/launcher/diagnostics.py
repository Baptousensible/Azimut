"""Archive de diagnostic : versions, binaires, journaux et préférences expurgées."""
from __future__ import annotations

import json
import platform
import sys
import zipfile
from pathlib import Path
from typing import Any

from azimut import __version__
from azimut.core import binaries
from azimut.core.paths import user_config_dir, user_log_dir

_LOG_PATTERNS = ("azimut.log*",)
_PATH_HINTS = ("path", "dir", "folder", "recent", "last_", "root", "destination", "output")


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


def build_diagnostic(destination: Path, *, logs_dir: Path | None = None,
                     prefs_path: Path | None = None) -> Path:
    """Écrit une archive ZIP et renvoie son chemin ; les erreurs de lecture sont tolérées."""
    destination = Path(destination)
    destination.parent.mkdir(parents=True, exist_ok=True)
    logs = Path(logs_dir) if logs_dir is not None else user_log_dir()
    prefs = Path(prefs_path) if prefs_path is not None else user_config_dir() / "preferences.json"
    with zipfile.ZipFile(destination, "w", zipfile.ZIP_DEFLATED) as archive:
        archive.writestr("systeme.txt", _system_text())
        archive.writestr("binaires.txt", _binaries_text())
        archive.writestr("preferences.json", _preferences_text(prefs))
        for pattern in _LOG_PATTERNS:
            for log_path in sorted(logs.glob(pattern)):
                if log_path.is_file():
                    try:
                        archive.write(log_path, f"journaux/{log_path.name}")
                    except OSError:
                        continue
    return destination
