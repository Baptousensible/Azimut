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
REQUIRED_FUNCTIONS = ("blake2b_file", "quick_digest", "similar_groups",
                      "pair_visual_images", "digest_files")

RETRY_MARKER = "__azimut_lot_trop_gros__"


class BatchRetry(OSError):
    """Fichier devenu trop gros pour un lot natif : à reprendre via le wrapper annulable."""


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


def digest_batch(paths: list[os.PathLike[str] | str], mode: str,
                 sizes: list[int] | tuple[int, ...] | None = None, *, limit: int = 0,
                 sample: int = 0, workers: int = 1, max_full_bytes: int = 0
                 ) -> list[tuple[str | None, bool, OSError | None]] | None:
    """Hache un lot de fichiers en Rust ; None si l'extension ou un chemin non UTF-8 l'interdit.

    Chaque résultat est ``(empreinte, complète, erreur)`` : ``erreur`` est un ``OSError``
    (fichier absent, illisible, lien symbolique refusé, objet non régulier), sinon None.
    Les calculs et les messages d'erreur sont identiques aux replis Python fichier par fichier.
    """
    module = load()
    if module is None:
        return None
    paths = list(paths)
    text_paths: list[str] = []
    for raw in paths:
        try:
            path = os.fspath(raw)
            if isinstance(path, bytes):
                path = os.fsdecode(path)
            path.encode("utf-8")              # les surrogates (noms non UTF-8) restent au repli
            if "\x00" in path:                # nom impossible côté système : le repli Python garde son erreur
                return None
        except (TypeError, UnicodeEncodeError):
            return None
        text_paths.append(path)
    raw_sizes = list(sizes) if sizes is not None else None
    try:
        wanted = max(1, int(workers))
    except (TypeError, ValueError):
        wanted = 1
    wanted = min(wanted, max(1, len(text_paths)))    # au-delà, Rust plafonne déjà au nombre de fichiers
    if not text_paths:
        if mode not in ("quick", "full"):
            raise ValueError(f"mode inconnu (attendu « quick » ou « full ») : {mode}")
        return []
    results = module.digest_files(text_paths, mode, raw_sizes, limit, sample, wanted,
                                  max(0, int(max_full_bytes)))
    if len(results) != len(paths):
        raise RuntimeError("résultat de hachage par lot incomplet")
    outcomes: list[tuple[str | None, bool, OSError | None]] = []
    for raw, (digest, full, code, message) in zip(paths, results, strict=True):
        error: OSError | None = None
        if code:
            try:
                detail = os.strerror(code)
            except (ValueError, OverflowError):
                detail = message or f"erreur système {code}"
            error = OSError(code, detail, os.fspath(raw))
        elif message == RETRY_MARKER:
            error = BatchRetry(f"fichier trop gros pour un lot natif : {os.fspath(raw)}")
        elif message:
            error = OSError(message)
        elif digest is None:
            error = OSError(f"lecture incomplète : {os.fspath(raw)}")
        outcomes.append((digest, full, error))
    return outcomes
