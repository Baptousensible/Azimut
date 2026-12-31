"""Accélérateur natif optionnel d'Azimut (extension Rust ``azimut._native``).

L'extension est facultative : si elle est absente, ne se charge pas ou si
``AZIMUT_SANS_NATIVE=1`` est défini, ``load()`` renvoie None et les modules
(Dedup, Scope, Convert, Live Photos) utilisent leur repli
Python, avec le même résultat pour les cas pris en charge.
"""
from __future__ import annotations

import importlib
import math
import os
import threading
from typing import Any

# Fonctions que l'extension doit exposer pour être utilisée (garde-fou contre une
# bibliothèque d'une autre version laissée dans azimut/).
REQUIRED_FUNCTIONS = ("blake2b_file", "quick_digest", "similar_groups",
                      "pair_visual_images", "digest_files", "image_probe",
                      "media_duration", "dedup_inventory")

RETRY_MARKER = "__azimut_lot_trop_gros__"
# Version de l'API native attendue : une extension d'une autre version est refusée.
REQUIRED_API_VERSION = 2
# Durée maximale plausible (10 ans) : au-delà, la valeur est jugée forgée et ignorée.
MAX_MEDIA_SECONDS = 10 * 365.25 * 24 * 3600.0
# Constante pour tester le repli Windows sans remplacer os.name (Path dépend de os.name).
_IS_POSIX = os.name == "posix"


class BatchRetry(OSError):
    """Fichier devenu trop gros pour un lot natif : à reprendre via le wrapper annulable."""


class BatchCancelled(Exception):
    """Lot de sondes annulé entre deux paquets : ne pas relancer le repli Python."""


class SizeChanged(OSError):
    """Fichier dont la taille ne correspond plus à celle attendue (inventaire ou lecture)."""


_MODULE: Any = None
_TRIED = False
_LOAD_LOCK = threading.RLock()


def load() -> Any:
    """Renvoie le module ``azimut._native`` s'il est utilisable, sinon None.

    L'échec est mémorisé (une seule tentative d'import) ; le verrou empêche un second
    thread d'utiliser le repli Python pendant le premier chargement. AZIMUT_SANS_NATIVE=1
    reste vérifié à chaque appel pour que les tests puissent forcer le repli Python.
    """
    global _MODULE, _TRIED
    if os.environ.get("AZIMUT_SANS_NATIVE", "").strip() == "1":
        return None
    module = _MODULE
    if module is not None:
        return module
    with _LOAD_LOCK:
        if _MODULE is not None:
            return _MODULE
        if _TRIED:
            return None
        try:
            candidate = importlib.import_module("azimut._native")
        except ImportError:
            candidate = None
        if candidate is not None:
            version = getattr(candidate, "API_VERSION", None)
            if (type(version) is not int or version != REQUIRED_API_VERSION
                    or not all(callable(getattr(candidate, name, None))
                               for name in REQUIRED_FUNCTIONS)):
                candidate = None
        _TRIED = True
        if candidate is None:
            return None
        _MODULE = candidate
        return _MODULE


def digest_batch(paths: list[os.PathLike[str] | str], mode: str,
                 sizes: list[int] | tuple[int, ...] | None = None, *, limit: int = 0,
                 sample: int = 0, workers: int = 1, max_full_bytes: int = 0,
                 cancel: Any = None
                 ) -> list[tuple[str | None, bool, OSError | None]] | None:
    """Hache un lot de fichiers en Rust ; None si l'extension, un chemin ou l'annulation l'exige.

    Chaque résultat est ``(empreinte, complète, erreur)`` : ``erreur`` est un ``OSError``
    (fichier absent, illisible, lien symbolique refusé, objet non régulier), sinon None.
    Les calculs, les codes d'erreur (`errno`) et les messages sont identiques aux replis Python
    fichier par fichier ; sous Windows, l'attribut `winerror` n'est pas renseigné.
    Avec ``cancel``, le lot est traité en un seul appel natif et renvoie None si
    l'annulation est demandée ; le rappel est interrogé périodiquement côté Rust.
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
    if cancel is None:
        results = module.digest_files(text_paths, mode, raw_sizes, limit, sample, wanted,
                                      max(0, int(max_full_bytes)))
        if results is None:
            return None
        if len(results) != len(paths):
            raise RuntimeError("résultat de hachage par lot incomplet")
    else:
        results = module.digest_files(text_paths, mode, raw_sizes, limit, sample, wanted,
                                      max(0, int(max_full_bytes)), cancel)
        if results is None:
            return None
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
            error = (SizeChanged(message) if message.startswith("taille modifiée")
                     else OSError(message))
        elif digest is None:
            error = OSError(f"lecture incomplète : {os.fspath(raw)}")
        outcomes.append((digest, full, error))
    return outcomes


def _utf8_path(raw: os.PathLike[str] | str) -> str | None:
    """Chemin texte UTF-8 sans octet nul, ou None pour laisser le repli Python agir."""
    try:
        path = os.fspath(raw)
        if isinstance(path, bytes):
            path = os.fsdecode(path)
        path.encode("utf-8")
    except (TypeError, UnicodeEncodeError):
        return None
    return None if "\x00" in path else path


def _normalize_image_probe(result: Any) -> tuple[int, int, int, bool | None] | None:
    """Valide le résultat brut des sondes d'image (même contrat pour l'unité et le lot)."""
    if result is None:
        return None
    width, height, orientation, multiframe = result
    if width <= 0 or height <= 0:
        return None
    return int(width), int(height), int(orientation), (
        None if multiframe is None else bool(multiframe))


def image_probe(path: os.PathLike[str] | str) -> tuple[int, int, int, bool | None] | None:
    """(largeur, hauteur, orientation EXIF, multi-images) lus dans l'en-tête, ou None.

    ``None`` couvre l'extension absente, un format non pris en charge, un fichier non
    régulier ou un en-tête douteux : l'appelant garde alors Pillow comme référence.
    """
    module = load()
    if module is None:
        return None
    text = _utf8_path(path)
    if text is None:
        return None
    return _normalize_image_probe(module.image_probe(text))


def _batch_paths(paths: Any) -> list[str | None] | None:
    """Chemins texte UTF-8 d'un lot ; ``None`` à la position des chemins non exploitables.

    Un seul nom non UTF-8 ou avec octet nul ne force plus le repli de tout le lot : la
    sonde native traite les autres chemins et l'appelant garde son résultat None local.
    """
    try:
        raw_paths = list(paths)
    except TypeError:
        return None
    return [_utf8_path(raw) for raw in raw_paths]


def _batch_workers(workers: Any) -> int:
    try:
        return max(0, int(workers))
    except (TypeError, ValueError):
        return 0


def _batch_call(name: str, paths: Any, workers: Any, label: str,
                cancel: Any = None) -> list[Any] | None:
    """Appelle une sonde par lot ; None si l'extension ou l'API manque.

    Quand ``cancel`` est fourni, le lot entier est passé en un appel natif et
    l'annulation est vérifiée pendant le calcul côté Rust. Une annulation lève
    :class:`BatchCancelled` pour ne jamais être confondue avec l'absence de l'extension
    ni déclencher le repli Python. Les chemins non UTF-8 reçoivent ``None`` à leur
    position sans priver les autres du chemin natif.
    """
    module = load()
    function = getattr(module, name, None) if module is not None else None
    if not callable(function):
        return None
    texts = _batch_paths(paths)
    if texts is None:
        return None
    if cancel is not None and cancel():
        raise BatchCancelled(f"sonde {label} annulée")
    valid_indices = [index for index, text in enumerate(texts) if text is not None]
    if not valid_indices:
        return [None] * len(texts)
    valid_paths = [texts[index] for index in valid_indices]
    worker_count = _batch_workers(workers)
    if cancel is None:
        raw_results = function(valid_paths, worker_count)
    else:
        raw_results = function(valid_paths, worker_count, cancel)
        if raw_results is None:
            raise BatchCancelled(f"sonde {label} annulée")
        if cancel():
            raise BatchCancelled(f"sonde {label} annulée")
    if len(raw_results) != len(valid_paths):
        raise RuntimeError(f"résultat de sonde {label} par lot incomplet")
    if len(valid_indices) == len(texts):
        return list(raw_results)
    merged: list[Any] = [None] * len(texts)
    for index, result in zip(valid_indices, raw_results, strict=True):
        merged[index] = result
    return merged


def image_probe_many(paths: Any, workers: int = 0, cancel: Any = None
                     ) -> list[tuple[int, int, int, bool | None] | None] | None:
    """Sonde un lot d'images en parallèle ; None si l'extension ou l'API manque.

    Chaque élément vaut le même résultat que :func:`image_probe`, ou None pour laisser
    l'appelant utiliser Pillow fichier par fichier. Un chemin non UTF-8 reçoit None à
    sa position sans forcer le repli des autres fichiers du lot.
    ``cancel`` est vérifié périodiquement pendant un calcul natif unique ; s'il devient
    vrai, la sonde lève ``BatchCancelled`` sans attendre la fin du lot.
    """
    results = _batch_call("image_probe_many", paths, workers, "d'images", cancel=cancel)
    if results is None:
        return None
    return [_normalize_image_probe(result) for result in results]


def _normalize_duration(value: Any) -> float | None:
    if value is None:
        return None
    try:
        seconds = float(value)
    except (TypeError, ValueError):
        return None
    return seconds if (math.isfinite(seconds) and 0.0 <= seconds <= MAX_MEDIA_SECONDS) else None


def media_duration(path: os.PathLike[str] | str) -> float | None:
    """Durée en secondes lue dans l'en-tête d'un média, ou None pour le repli ffprobe."""
    module = load()
    if module is None:
        return None
    text = _utf8_path(path)
    if text is None:
        return None
    return _normalize_duration(module.media_duration(text))


def media_duration_many(paths: Any, workers: int = 0, cancel: Any = None
                        ) -> list[float | None] | None:
    """Sonde la durée d'un lot de médias en parallèle ; None si l'API par lot manque.

    Chaque élément vaut la durée en secondes, ou None pour laisser ffprobe trancher.
    Un chemin non UTF-8 reçoit None à sa position sans forcer le repli des autres.
    ``cancel`` est vérifié périodiquement pendant un calcul natif unique ; s'il devient
    vrai, le lot lève ``BatchCancelled`` sans attendre la fin.
    """
    results = _batch_call("media_duration_many", paths, workers, "de durée", cancel=cancel)
    if results is None:
        return None
    return [_normalize_duration(value) for value in results]


def dedup_inventory(roots: list[os.PathLike[str] | str], recursive: bool,
                    extensions: Any, skip_hidden: bool, min_size: int,
                    cancel: Any = None
                    ) -> tuple[list[tuple[int, str, int, float]],
                               tuple[int, int, int, int, int, int],
                               list[tuple[int, str, int]], bool] | None:
    """Inventaire Dedup en Rust ; None si l'extension ou un cas limite impose le repli Python."""
    module = load()
    if module is None or not _IS_POSIX:
        return None
    text_roots: list[str] = []
    for raw in roots:
        text = _utf8_path(raw)
        if text is None:
            return None
        text_roots.append(text)
    if extensions is None:
        text_extensions = None
    else:
        text_extensions = []
        for extension in extensions:
            if not isinstance(extension, str) or not extension.isascii():
                return None
            text_extensions.append(extension.lower())
    try:
        minimum = max(0, int(min_size))
    except (TypeError, ValueError):
        return None
    result = module.dedup_inventory(text_roots, bool(recursive), text_extensions,
                                    bool(skip_hidden), minimum, cancel)
    if result is None:
        return None
    items, counts, errors, cancelled = result
    return items, counts, errors, bool(cancelled)
