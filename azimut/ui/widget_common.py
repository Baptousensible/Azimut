"""Utilitaires partagés des composants graphiques Azimut (sans classes)."""
from __future__ import annotations

import html
import os
from typing import Iterable

from PySide6.QtCore import QMimeData

from azimut.core.prefs import Preferences
from azimut.ui.theme import token


def plain_tooltip(text: str) -> str:
    """Infobulle littérale : Qt n'a pas de format d'infobulle, <qt> + échappement fige le rendu."""
    return f"<qt>{html.escape(str(text))}</qt>"


def _paths_from_mime(mime: QMimeData | None) -> list[str]:
    """Chemins locaux absolus contenus dans les URL d'un QMimeData (sans doublon, ordre conservé)."""
    if mime is None or not mime.hasUrls():
        return []
    out: list[str] = []
    for url in mime.urls():
        if url.isLocalFile():
            p = os.path.abspath(url.toLocalFile())
            if p not in out:
                out.append(p)
    return out


def _start_dir() -> str:
    """Dernier dossier utilisé (préférence « last_dir ») s'il existe encore."""
    d = str(Preferences.instance().get("last_dir", "") or "")
    return d if d and os.path.isdir(d) else ""


def _remember_dir(path: str) -> None:
    p = path if os.path.isdir(path) else os.path.dirname(path)
    if p and os.path.isdir(p):
        Preferences.instance().set("last_dir", p)


def _normalize_extensions(extensions: Iterable[str] | None) -> frozenset[str] | None:
    if extensions is None:
        return None
    return frozenset(("." + e.lower().lstrip(".")) for e in extensions if e)


def _themed(color: str) -> str:
    """Token du thème → hexadécimal (un code hexadécimal passe tel quel)."""
    try:
        return token(color)
    except KeyError:
        return color
