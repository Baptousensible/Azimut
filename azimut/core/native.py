"""Accélérateur natif optionnel d'Azimut (extension Rust ``azimut._native``).

L'extension est facultative : si elle est absente, ne se charge pas ou si
``AZIMUT_SANS_NATIVE=1`` est défini, ``load()`` renvoie None et les moteurs Dedup
et Scope utilisent leur repli Python, avec le même résultat.
"""
from __future__ import annotations

import os
from typing import Any

# Fonctions que l'extension doit exposer pour être utilisée (garde-fou contre une
# bibliothèque d'une autre version laissée dans azimut/).
REQUIRED_FUNCTIONS = ("blake2b_file", "quick_digest", "similar_groups")

_MODULE: Any = None
_TRIED = False


def load() -> Any:
    """Renvoie le module ``azimut._native`` s'il est utilisable, sinon None.

    L'échec est mémorisé (une seule tentative d'import) ; AZIMUT_SANS_NATIVE=1 reste
    vérifié à chaque appel pour que les tests puissent forcer le repli Python.
    """
    if os.environ.get("AZIMUT_SANS_NATIVE", "").strip() == "1":
        return None
    global _MODULE, _TRIED
    if _MODULE is not None:
        return _MODULE
    if _TRIED:
        return None
    _TRIED = True
    try:
        from azimut import _native
    except ImportError:
        return None
    if not all(callable(getattr(_native, name, None)) for name in REQUIRED_FUNCTIONS):
        return None
    _MODULE = _native
    return _MODULE
