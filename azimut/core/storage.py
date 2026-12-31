"""Stockage abstrait de documents JSON (collection / clé) et implémentation locale."""
from __future__ import annotations

import json
import os
import re
import stat
import threading
from abc import ABC, abstractmethod
from pathlib import Path

from azimut.core.fsutil import atomic_write_bytes, document_lock
from azimut.core.logs import get_logger
from azimut.core.paths import user_data_dir

_log = get_logger("storage")

_UNSAFE = re.compile(r"[^A-Za-z0-9._-]")
_MAX_NAME = 150
# Un document JSON local (historique, annulation, préférences de module) reste borné :
# un fichier externe corrompu ou géant ne doit pas épuiser la mémoire (REV-R5).
MAX_DOCUMENT_BYTES = 64 * 1024 * 1024


class StorageBackend(ABC):
    """Interface de stockage : toute future synchronisation Cloud s'y branchera."""

    @abstractmethod
    def load(self, collection: str, key: str) -> dict | None: ...

    @abstractmethod
    def save(self, collection: str, key: str, data: dict) -> None: ...

    @abstractmethod
    def delete(self, collection: str, key: str) -> None: ...

    @abstractmethod
    def list_keys(self, collection: str) -> list[str]: ...


def _sanitize(name: str) -> str:
    """Nom sûr : seuls ``[A-Za-z0-9._-]`` sont conservés, jamais de « . » / « .. » seuls."""
    safe = _UNSAFE.sub("_", str(name))[:_MAX_NAME]
    if not safe.strip("."):                       # vide, « . », « .. », « ... »
        safe = safe.replace(".", "_") or "_"
    return safe


class LocalJsonStorage(StorageBackend):
    """``<root>/<collection>/<key>.json`` : écriture atomique, lecture tolérante."""

    def __init__(self, root: Path | None = None) -> None:
        self._root = Path(root) if root is not None else user_data_dir() / "storage"
        self._lock = threading.RLock()

    @property
    def root(self) -> Path:
        return self._root

    def _dir(self, collection: str) -> Path:
        return self._root / _sanitize(collection)

    def _file(self, collection: str, key: str) -> Path:
        return self._dir(collection) / (_sanitize(key) + ".json")

    def path_for(self, collection: str, key: str) -> Path:
        """Chemin du document ; permet à l'appelant de prendre le verrou inter-processus."""
        return self._file(collection, key)

    def load(self, collection: str, key: str) -> dict | None:
        """Document ou ``None`` (absent, illisible, corrompu, trop grand ou non-objet JSON)."""
        path = self._file(collection, key)
        with self._lock:
            fd = -1
            try:
                flags = (os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
                         | getattr(os, "O_NONBLOCK", 0) | getattr(os, "O_BINARY", 0))
                fd = os.open(path, flags)
                info = os.fstat(fd)
                if not stat.S_ISREG(info.st_mode) or info.st_size > MAX_DOCUMENT_BYTES:
                    return None
                with os.fdopen(fd, "rb") as handle:
                    fd = -1
                    raw = handle.read(MAX_DOCUMENT_BYTES + 1)
                if len(raw) > MAX_DOCUMENT_BYTES:
                    return None
                data = json.loads(raw.decode("utf-8"))
            except (OSError, UnicodeError, ValueError, RecursionError):
                return None
            finally:
                if fd >= 0:
                    os.close(fd)
        return data if isinstance(data, dict) else None


    def save(self, collection: str, key: str, data: dict) -> None:
        if not isinstance(data, dict):
            raise TypeError("Le document à enregistrer doit être un dictionnaire.")
        text = json.dumps(data, indent=2, ensure_ascii=False, default=str)
        # backslashreplace donne une borne supérieure de surrogatepass (un surrogate
        # échappé occupe 6 octets au lieu de 3) : un seul encodage suffit, et les
        # mêmes octets sont écrits sans ré-encoder le texte.
        encoded = text.encode("utf-8", errors="backslashreplace")
        size = len(encoded)
        if size > MAX_DOCUMENT_BYTES:
            raise OSError(f"document JSON trop volumineux : {size} octets "
                          f"(maximum {MAX_DOCUMENT_BYTES})")
        path = self._file(collection, key)
        # Verrou du document d'abord : attendre un autre processus ne doit pas geler
        # les lectures et écritures des autres documents via self._lock.
        with document_lock(path):
            with self._lock:
                atomic_write_bytes(path, encoded)

    def delete(self, collection: str, key: str) -> None:
        """Supprime le document ; sans effet s'il n'existe pas."""
        path = self._file(collection, key)
        with document_lock(path):
            with self._lock:
                try:
                    path.unlink()
                except FileNotFoundError as exc:
                    _log.debug("Document déjà absent (%s) : %s", path, exc)
                except OSError as e:
                    _log.warning("Suppression impossible (%s) : %s", path, e)

    def list_keys(self, collection: str) -> list[str]:
        """Clés (assainies) de la collection, triées ; liste vide si la collection n'existe pas."""
        folder = self._dir(collection)
        with self._lock:
            try:
                return sorted(p.stem for p in folder.glob("*.json") if p.is_file())
            except OSError:
                return []


_storage: StorageBackend | None = None
_storage_lock = threading.Lock()


def get_storage() -> StorageBackend:
    """Singleton paresseux (``LocalJsonStorage`` par défaut)."""
    global _storage
    with _storage_lock:
        if _storage is None:
            _storage = LocalJsonStorage()
        return _storage


def set_storage(backend: StorageBackend) -> None:
    """Remplace le singleton (tests, futur Cloud)."""
    global _storage
    with _storage_lock:
        _storage = backend
