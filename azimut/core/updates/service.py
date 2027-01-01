"""Vérification et téléchargement des mises à jour, sans Qt et sans exécution.

Le manifeste et sa signature sont récupérés sur ``github.com`` ; les redirections ne
peuvent mener qu'aux hôtes GitHub de confiance, jamais vers une URL arbitraire. Le
téléchargement reprend avec ``Range``, écrit dans un fichier ``.part`` et ne remplace
le fichier final qu'après vérification de la taille et du SHA-256.
"""
from __future__ import annotations

import functools
import hashlib
import http.client
import json
import os
import re
import shutil
import socket
import ssl
import stat
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.request
from contextlib import contextmanager, suppress
from xml.etree import ElementTree
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Callable, Mapping, Protocol
from urllib.parse import urlparse

from packaging.version import InvalidVersion, Version

from azimut import __version__
from azimut.core.logs import get_logger
from azimut.core.paths import update_cache_dir
from azimut.core.updates import keys as update_keys
from azimut.core.updates.catalog import (
    LATEST_CATALOG_URL,
    MAX_CATALOG_BYTES,
    Catalog,
    parse_catalog,
    verify_catalog_manifest,
)
from azimut.core.updates.install import (
    InstallKind,
    InstallTarget,
    asset_key_matches_kind,
    detect_install_target,
)
from azimut.core.updates.manifest import (
    MAX_ASSET_BYTES,
    MAX_MANIFEST_BYTES,
    MAX_SIGNATURE_BYTES,
    REPOSITORY,
    Asset,
    Manifest,
    ManifestError,
    SignatureError,
    UpdateError,
    build_asset_url,
    build_manifest_url,
    is_valid_asset_name,
    is_valid_tag,
    parse_manifest,
)

LATEST_MANIFEST_URL = "https://github.com/Baptousensible/Azimut/releases/latest/download/update.json"
RELEASES_FEED_URL = f"https://github.com/{REPOSITORY}/releases.atom"
RELEASES_API_URL = f"https://api.github.com/repos/{REPOSITORY}/releases"
RELEASES_API_PAGE_SIZE = 100
MAX_RELEASE_PAGES = 3
MAX_FEED_BYTES = 4 * 1024 * 1024
MAX_RELEASES_API_BYTES = 4 * 1024 * 1024
MAX_OLDER_VERSIONS = 30
CATALOG_URL_ENV = "AZIMUT_UPDATE_CATALOG_URL"
CHECK_INTERVAL = timedelta(hours=24)
MAX_PUBLICATION_SKEW = timedelta(hours=24)
# Lecture par petits blocs : l'annulation et la progression restent réactives sur une
# connexion lente, et une échéance globale empêche une réponse distillée d'occuper le fil.
_FETCH_CHUNK_BYTES = 64 * 1024
_DOWNLOAD_CHUNK_BYTES = 64 * 1024
_MIN_FETCH_DEADLINE = 60.0
# Huit tentatives sans progrès réel mettent le téléchargement en pause ; le .part reste
# pour reprendre plus tard. Délais exponentiels plafonnés à 30 s (comme ArtCraft).
MAX_DOWNLOAD_ATTEMPTS = 8
# Un octet reçu par tentative ne doit pas réinitialiser les compteurs sans fin : il faut
# au moins ce progrès pour repartir à zéro, et la boucle a un plafond global de tentatives.
MIN_PROGRESS_BYTES = 64 * 1024
MAX_TOTAL_DOWNLOAD_ATTEMPTS = 64
DOWNLOAD_RETRY_DELAYS = (1.0, 2.0, 4.0, 8.0, 16.0, 30.0, 30.0)
OUTCOME_FILE_NAME = "last-result.json"
OUTCOME_STATUSES = frozenset({"started", "done", "failed"})
PENDING_FILE_NAME = "pending-install.json"
#: Installations qu'Azimut peut appliquer lui-même, donc programmer à la fermeture.
INSTALL_AT_CLOSE_KINDS = frozenset({
    InstallKind.APPIMAGE, InstallKind.TAR, InstallKind.DMG,
    InstallKind.DEB, InstallKind.RPM, InstallKind.PORTABLE,
})
IGNORED_CHECK_STATUSES = frozenset({
    "ignored_published", "ignored_future", "ignored_stored_date",
    "ignored_replay", "ignored_version",
})
USER_AGENT = f"Azimut/{__version__} (+https://github.com/Baptousensible/Azimut)"
log = get_logger(__name__)
# Binaires figés : l'OpenSSL embarqué ne trouve pas toujours le magasin de certificats
# de la machine. Le paquet macOS 0.2.2 n'en trouvait aucun et toute vérification HTTPS
# échouait. On recharge donc le bundle du système quand le contexte par défaut est vide.
_CA_FALLBACKS = (
    Path("/etc/ssl/cert.pem"),                   # macOS
    Path("/etc/ssl/certs/ca-certificates.crt"),  # Debian, Ubuntu, Arch
    Path("/etc/pki/tls/certs/ca-bundle.crt"),    # Fedora, RHEL
)
_ALLOWED_HOSTS = frozenset({
    "github.com",
    "api.github.com",
    "raw.githubusercontent.com",
    "release-assets.githubusercontent.com",
    "objects.githubusercontent.com",
    # Ancien CDN S3 encore renvoyé par certains miroirs GitHub pour les assets de release.
    "github-production-release-asset-2e65be.s3.amazonaws.com",
})
_LOOPBACK_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})
_CONTENT_RANGE_RE = re.compile(r"^bytes\s+(\d+)-(\d+)/(\d+|\*)$", re.IGNORECASE)
_VERSION_TEXT_RE = re.compile(r"^\d+\.\d+\.\d+(?:-[0-9A-Za-z][0-9A-Za-z.-]*)?$")
_SHA256_RE = re.compile(r"^[0-9a-f]{64}$")
_ASSET_KEY_RE = re.compile(r"^[a-z0-9-]{1,64}$")
_RELEASES_TAG_PREFIX = f"https://github.com/{REPOSITORY}/releases/tag/"


class PrefsLike(Protocol):
    """Contrat minimal des préférences, pour garder ce module importable sans Qt."""

    def get(self, key: str, default: object = None) -> object: ...

    def set(self, key: str, value: object) -> None: ...


class NetworkError(UpdateError):
    """Réseau indisponible ou réponse HTTP inattendue."""


class _PermanentNetworkError(NetworkError):
    """Erreur réseau définitive (statut HTTP client, URL refusée) : inutile de réessayer."""


class DownloadError(UpdateError):
    """Téléchargement impossible ou fichier reçu corrompu."""


class CancelledError(UpdateError):
    """Téléchargement annulé par l'utilisateur ; le ``.part`` reste pour reprendre."""


class ManualUpdateRequired(UpdateError):
    """Version trop ancienne : l'application ne peut pas se mettre à jour toute seule."""

    def __init__(self, manifest: Manifest) -> None:
        super().__init__("Une mise à jour manuelle est nécessaire.", code="manual_required")
        self.manifest = manifest


def _transient_download_status(status: int) -> bool:
    """Vrai pour un statut HTTP temporaire (délai, quota, erreur serveur) qui mérite un nouvel essai."""
    return status in (408, 425, 429) or 500 <= status < 600


class _HashMismatchError(DownloadError):
    """Le paquet complet n'a pas l'empreinte annoncée (reprise ou réponse corrompue)."""


@dataclass(frozen=True)
class CheckResult:
    """Mise à jour disponible pour l'installation courante."""

    manifest: Manifest
    target: InstallTarget
    asset: Asset | None
    url: str | None
    current_version: str


@dataclass(frozen=True)
class AvailableVersion:
    """Ancienne version publiée, proposée pour un retour arrière explicite."""

    version: Version
    version_text: str
    tag: str
    published_at: str = ""


@dataclass(frozen=True)
class PendingInstall:
    """Mise à jour téléchargée et vérifiée, programmée pour la fermeture d'Azimut."""

    version_text: str
    asset: Asset
    kind: InstallKind
    asset_key: str
    downgrade: bool
    path: Path


def is_allowed_url(url: str, *, allow_loopback: bool = False) -> bool:
    """True si l'URL est HTTPS sur un hôte GitHub autorisé (ou loopback explicite en test)."""
    try:
        parsed = urlparse(str(url))
        if parsed.username or parsed.password:
            return False
        host = (parsed.hostname or "").lower()
        port = parsed.port
        if allow_loopback and parsed.scheme == "http" and host in _LOOPBACK_HOSTS:
            return port is not None and 1 <= port <= 65535
        if parsed.scheme != "https" or port not in (None, 443):
            return False
        return host in _ALLOWED_HOSTS
    except (TypeError, ValueError):
        # ``urlparse().port`` lève ValueError pour un port invalide : cette barrière
        # de sécurité doit toujours répondre False, jamais propager une exception.
        return False


class _SafeRedirectHandler(urllib.request.HTTPRedirectHandler):
    """Refuse une redirection qui sortirait des hôtes GitHub autorisés."""

    def __init__(self, allow_loopback: bool = False) -> None:
        super().__init__()
        self.allow_loopback = bool(allow_loopback)

    def redirect_request(self, req, fp, code, msg, headers, newurl):  # noqa: N802 - API urllib
        if not is_allowed_url(newurl, allow_loopback=self.allow_loopback):
            raise urllib.error.HTTPError(
                newurl, code, "Redirection de mise à jour refusée", headers, fp)
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def _has_ca(context: ssl.SSLContext) -> bool:
    """Vrai si le contexte contient au moins une autorité de certification."""
    try:
        return int(context.cert_store_stats().get("x509_ca", 0)) > 0
    except (AttributeError, TypeError, ValueError):
        return False


@functools.lru_cache(maxsize=1)
def _ssl_context() -> ssl.SSLContext:
    """Contexte HTTPS avec un magasin de CA utilisable dans un binaire figé.

    ``create_default_context()`` ne charge aucune autorité quand l'OpenSSL embarqué a été
    compilé avec un chemin absent de la machine. C'est le cas du paquet macOS officiel :
    sans ce repli, la vérification des mises à jour échoue alors que le réseau fonctionne.
    """
    context = ssl.create_default_context()
    if _has_ca(context):
        return context
    for candidate in _CA_FALLBACKS:
        try:
            if not candidate.is_file():
                continue
            context.load_verify_locations(cafile=str(candidate))
        except (OSError, ssl.SSLError):
            continue
        if _has_ca(context):
            log.info("Mise à jour : certificats HTTPS chargés depuis %s", candidate)
            break
    else:
        log.warning("Mise à jour : aucun magasin de certificats HTTPS trouvé")
    return context


def _network_error_info(exc: BaseException) -> tuple[str, str, dict[str, object]]:
    """Code stable, message français et paramètres d'un échec réseau, sans secret."""
    reason = getattr(exc, "reason", exc)
    if isinstance(reason, ssl.SSLCertVerificationError):
        return ("net_cert_verify",
                "Le certificat HTTPS du serveur n'a pas pu être vérifié. "
                "Vérifiez la date de l'ordinateur, puis réessayez.", {})
    if isinstance(reason, ssl.SSLError):
        return ("net_tls",
                "La connexion sécurisée avec le serveur de mises à jour a échoué.", {})
    if isinstance(reason, socket.gaierror):
        return ("net_dns",
                "Le nom du serveur de mises à jour n'a pas pu être trouvé (DNS).", {})
    if isinstance(reason, (TimeoutError, socket.timeout)):
        return ("net_timeout",
                "Le serveur de mises à jour ne répond pas (délai dépassé).", {})
    if isinstance(reason, ConnectionRefusedError):
        return ("net_refused",
                "La connexion au serveur de mises à jour a été refusée.", {})
    detail = getattr(reason, "strerror", None)
    if isinstance(detail, str) and detail:
        return ("net_unreachable_detail",
                f"Le serveur de mises à jour est injoignable ({detail}).",
                {"detail": detail})
    return ("net_unreachable", "Le serveur de mises à jour est injoignable.", {})


def _network_error_text(exc: BaseException) -> str:
    """Message qui nomme la cause réelle d'un échec réseau, sans secret."""
    return _network_error_info(exc)[1]


def _network_error(exc: BaseException) -> NetworkError:
    """Construit une :class:`NetworkError` traduisible à partir de l'exception d'origine."""
    code, message, params = _network_error_info(exc)
    return NetworkError(message, code=code, params=params)


def _parse_utc(text: object) -> datetime | None:
    if not isinstance(text, str) or not text:
        return None
    try:
        value = datetime.fromisoformat(text.replace("Z", "+00:00"))
        if value.tzinfo is None:
            value = value.replace(tzinfo=timezone.utc)
        return value.astimezone(timezone.utc)
    except (ValueError, OverflowError):
        return None


def _sha256_file(path: Path, *, cancel: threading.Event | None = None,
                 progress: Callable[[int, int], None] | None = None) -> str:
    """SHA-256 d'un fichier régulier, sans suivre un lien symbolique.

    L'annulation est vérifiée entre chaque bloc : un gros paquet ou un disque lent
    ne doit pas ignorer le bouton « Annuler » pendant le hachage final. ``progress``
    reçoit (octets lus, taille totale) après chaque bloc, pour afficher l'avancement.
    """
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_BINARY", 0)
    fd = os.open(Path(path), flags)
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise OSError(f"Pas un fichier régulier : {path}")
        total = os.fstat(fd).st_size
        digest = hashlib.sha256()
        done = 0
        with os.fdopen(fd, "rb") as handle:
            fd = -1
            while True:
                if cancel is not None and cancel.is_set():
                    raise CancelledError("Téléchargement annulé.", code="download_cancelled")
                chunk = handle.read(1024 * 1024)
                if not chunk:
                    break
                digest.update(chunk)
                done += len(chunk)
                if progress is not None:
                    with suppress(Exception):
                        progress(done, total)
            if cancel is not None and cancel.is_set():
                raise CancelledError("Téléchargement annulé.", code="download_cancelled")
        return digest.hexdigest()
    finally:
        if fd >= 0:
            os.close(fd)


def verify_file(path: Path, size: int, sha256: str, *,
                cancel: threading.Event | None = None,
                progress: Callable[[int, int], None] | None = None) -> bool:
    """Vrai si le fichier est régulier, de la taille et de l'empreinte attendues."""
    try:
        candidate = Path(path)
        info = os.lstat(candidate)
        if not stat.S_ISREG(info.st_mode) or info.st_size != size:
            return False
        return _sha256_file(candidate, cancel=cancel, progress=progress) == sha256
    except (OSError, TypeError, ValueError):
        return False


def _ensure_private_dir(path: Path) -> None:
    """Crée un dossier privé (0700) et refuse un lien symbolique ou un fichier."""
    path = Path(path)
    path.mkdir(parents=True, exist_ok=True, mode=0o700)
    info = os.lstat(path)
    if stat.S_ISLNK(info.st_mode) or not stat.S_ISDIR(info.st_mode):
        raise OSError(f"Dossier privé invalide : {path}")
    if os.name == "posix":
        os.chmod(path, 0o700)


def _open_private_lock(path: Path):
    """Ouvre un verrou 0600 sans suivre de lien symbolique ni accepter un fichier spécial."""
    flags = os.O_RDWR | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_BINARY", 0)
    fd = os.open(path, flags, 0o600)
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise OSError(f"Verrou non régulier : {path}")
        if hasattr(os, "fchmod"):
            with suppress(OSError):
                os.fchmod(fd, 0o600)
        return os.fdopen(fd, "a+b")
    except BaseException:
        os.close(fd)
        raise


def _lock_file_handle(handle, *, nonblocking: bool = True) -> None:
    """Pose un verrou exclusif sur le fichier, éventuellement sans attendre."""
    if sys.platform == "win32":
        import msvcrt

        handle.seek(0, os.SEEK_END)
        if handle.tell() == 0:
            handle.write(b"0")
            handle.flush()
        handle.seek(0)
        msvcrt.locking(handle.fileno(),
                       msvcrt.LK_NBLCK if nonblocking else msvcrt.LK_LOCK, 1)
    else:
        import fcntl

        flags = fcntl.LOCK_EX | (fcntl.LOCK_NB if nonblocking else 0)
        fcntl.flock(handle.fileno(), flags)


def _unlock_file_handle(handle) -> None:
    """Libère un verrou exclusif posé par ``_lock_file_handle``."""
    if sys.platform == "win32":
        import msvcrt

        handle.seek(0)
        msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
    else:
        import fcntl

        fcntl.flock(handle.fileno(), fcntl.LOCK_UN)


def _try_lock_file(path: Path):
    """Ouvre et verrouille sans attendre un fichier de verrou ; None s'il est tenu."""
    try:
        handle = _open_private_lock(path)
    except OSError:
        return None
    try:
        _lock_file_handle(handle)
    except (OSError, ImportError):
        handle.close()
        return None
    return handle


def _release_lock_file(handle) -> None:
    if handle is None:
        return
    try:
        with suppress(OSError):
            _unlock_file_handle(handle)
    finally:
        handle.close()


def _has_recent_file(directory: Path, now: float, retention: float) -> bool:
    """Vrai si le dossier contient au moins un fichier régulier récent."""
    for root, dirs, files in os.walk(directory, followlinks=False):
        root_path = Path(root)
        dirs[:] = [name for name in dirs if not (root_path / name).is_symlink()]
        for name in files:
            try:
                info = os.lstat(root_path / name)
            except OSError:
                continue
            if stat.S_ISREG(info.st_mode) and now - info.st_mtime < retention:
                return True
    return False


def _open_private_part(path: Path, *, append: bool):
    """Ouvre un fichier ``.part`` 0600 sans suivre de lien symbolique."""
    flags = (os.O_WRONLY | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0)
             | getattr(os, "O_BINARY", 0))
    flags |= os.O_APPEND if append else os.O_TRUNC
    fd = os.open(path, flags, 0o600)
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise OSError(f"Paquet partiel non régulier : {path}")
        if hasattr(os, "fchmod"):
            with suppress(OSError):
                os.fchmod(fd, 0o600)
        return os.fdopen(fd, "ab" if append else "wb")
    except BaseException:
        os.close(fd)
        raise


def replace_with_retry(source: Path, destination: Path, *, attempts: int = 5,
                       delay: float = 0.05) -> None:
    """Remplace un fichier, avec de petites reprises pour les verrous antivirus Windows."""
    last: OSError | None = None
    for attempt in range(attempts):
        try:
            os.replace(source, destination)
            return
        except OSError as exc:
            last = exc
            if attempt + 1 >= attempts:
                break
            time.sleep(delay * (attempt + 1))
    raise last if last is not None else OSError("Remplacement impossible")


_replace_with_retry = replace_with_retry          # compatibilité des appelants historiques


def _unlink_file(path: Path) -> None:
    """Supprime un fichier en transformant une erreur réelle en erreur de mise à jour."""
    try:
        Path(path).unlink()
    except FileNotFoundError:
        return
    except OSError as exc:
        raise DownloadError("L'ancien téléchargement ne peut pas être remplacé.",
                            code="download_replace_failed") from exc


def _has_unexpected_content_encoding(headers: object) -> bool:
    """Vrai si le serveur compresse la réponse alors qu'on exige l'identité."""
    try:
        value = headers.get("Content-Encoding") if headers is not None else None
    except Exception:
        return False
    if value is None:
        return False
    encodings = [part.strip().lower() for part in str(value).split(",") if part.strip()]
    return any(encoding != "identity" for encoding in encodings)


def _content_length(headers: object) -> int | None:
    """Content-Length numérique, ou None s'il est absent ou illisible."""
    try:
        value = headers.get("Content-Length") if headers is not None else None
    except Exception:
        return None
    if value is None:
        return None
    text = str(value).strip()
    if not text.isdigit():
        return None
    try:
        return int(text)
    except ValueError:
        return None


def _parse_content_range(value: str) -> tuple[int, int, int | None] | None:
    """Lit ``Content-Range`` sans accepter un entier démesuré (limite de conversion Python)."""
    match = _CONTENT_RANGE_RE.match(value)
    if match is None:
        return None
    try:
        start = int(match.group(1))
        end = int(match.group(2))
        total = None if match.group(3) == "*" else int(match.group(3))
    except ValueError:
        return None
    return start, end, total


def _matches(path: Path, asset: Asset, *, cancel: threading.Event | None = None) -> bool:
    return verify_file(path, asset.size, asset.sha256, cancel=cancel)


def _atomic_write_private_json(root: Path, name: str, payload: Mapping[str, object]) -> None:
    """Écrit un petit JSON privé (0600) de façon atomique dans un dossier existant."""
    fd, temporary = tempfile.mkstemp(prefix=f".{name}.", suffix=".tmp", dir=root)
    tmp = Path(temporary)
    try:
        try:
            if hasattr(os, "fchmod"):
                os.fchmod(fd, 0o600)
            handle = os.fdopen(fd, "w", encoding="utf-8", newline="\n")
        except BaseException:
            os.close(fd)
            raise
        with handle:
            handle.write(json.dumps(payload, ensure_ascii=False, sort_keys=True) + "\n")
            handle.flush()
            os.fsync(handle.fileno())
        replace_with_retry(tmp, root / name)
        if os.name == "posix":
            with suppress(OSError):
                os.chmod(root / name, 0o600)
    except BaseException:
        with suppress(OSError):
            tmp.unlink(missing_ok=True)
        raise


def write_update_outcome(cache_root: Path, version_text: str, status: str,
                         message: str = "", *, now: datetime | None = None) -> None:
    """Écrit le résultat d'une installation dans le cache, sans Qt et sans secret."""
    if not isinstance(version_text, str) or not _VERSION_TEXT_RE.fullmatch(version_text):
        return
    if status not in OUTCOME_STATUSES:
        return
    if not isinstance(message, str):
        message = ""
    timestamp = now if now is not None else datetime.now(timezone.utc)
    if timestamp.tzinfo is None:
        timestamp = timestamp.replace(tzinfo=timezone.utc)
    payload = {
        "version": version_text,
        "status": status,
        "message": message[:500],
        "at": timestamp.astimezone(timezone.utc).replace(microsecond=0).isoformat(),
    }
    root = Path(cache_root)
    _ensure_private_dir(root)
    _atomic_write_private_json(root, OUTCOME_FILE_NAME, payload)
    # Un résultat d'installation remplace toute mise à jour programmée à la fermeture.
    with suppress(OSError):
        (root / PENDING_FILE_NAME).unlink(missing_ok=True)


def read_update_outcome(cache_root: Path) -> dict[str, object] | None:
    """Lit le dernier résultat d'installation, ou None s'il est absent ou illisible."""
    path = Path(cache_root) / OUTCOME_FILE_NAME
    try:
        flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_BINARY", 0)
        fd = os.open(path, flags)
        try:
            if not stat.S_ISREG(os.fstat(fd).st_mode):
                return None
            with os.fdopen(fd, "r", encoding="utf-8") as handle:
                fd = -1
                raw = handle.read(4096)
        finally:
            if fd >= 0:
                os.close(fd)
    except (OSError, UnicodeError):
        return None
    try:
        value = json.loads(raw)
    except (ValueError, RecursionError):
        return None
    if not isinstance(value, dict):
        return None
    version = value.get("version")
    status = value.get("status")
    message = value.get("message", "")
    if (not isinstance(version, str) or not _VERSION_TEXT_RE.fullmatch(version)
            or status not in OUTCOME_STATUSES or not isinstance(message, str)):
        return None
    return {"version": version, "status": status, "message": message[:500],
            "at": value.get("at", "") if isinstance(value.get("at", ""), str) else ""}


def write_pending_install(cache_root: Path, version_text: str, asset: Asset,
                          kind: InstallKind, asset_key: str, downgrade: bool,
                          *, now: datetime | None = None) -> bool:
    """Écrit la mise à jour programmée à la fermeture, sans jamais lever."""
    if (not isinstance(version_text, str) or not _VERSION_TEXT_RE.fullmatch(version_text)
            or not isinstance(asset_key, str)
            or (asset_key and not _ASSET_KEY_RE.fullmatch(asset_key))
            or not isinstance(downgrade, bool)
            or kind not in INSTALL_AT_CLOSE_KINDS):
        return False
    if (not is_valid_asset_name(asset.name) or not 1 <= asset.size <= MAX_ASSET_BYTES
            or not _SHA256_RE.fullmatch(asset.sha256)):
        return False
    timestamp = now if now is not None else datetime.now(timezone.utc)
    if timestamp.tzinfo is None:
        timestamp = timestamp.replace(tzinfo=timezone.utc)
    payload = {
        "version": version_text,
        "asset": {"name": asset.name, "size": asset.size, "sha256": asset.sha256},
        "kind": kind.value,
        "asset_key": asset_key,
        "downgrade": downgrade,
        "at": timestamp.astimezone(timezone.utc).replace(microsecond=0).isoformat(),
    }
    root = Path(cache_root)
    try:
        _ensure_private_dir(root)
        _atomic_write_private_json(root, PENDING_FILE_NAME, payload)
    except OSError as exc:
        log.warning("Mise à jour non programmée : %s", exc)
        return False
    return True


def read_pending_install(cache_root: Path | None = None) -> PendingInstall | None:
    """Lit la mise à jour programmée à la fermeture, ou None si absente ou invalide."""
    root = _checked_cache_root(cache_root)
    if root is None:
        return None
    path = root / PENDING_FILE_NAME
    try:
        flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_BINARY", 0)
        info = os.lstat(path)
        if os.path.islink(path) or not stat.S_ISREG(info.st_mode):
            return None
        fd = os.open(path, flags)
        try:
            opened = os.fstat(fd)
            # Sur les systèmes sans O_NOFOLLOW (Windows), vérifie aussi que le fichier
            # ouvert est bien celui examiné juste avant.
            if (not stat.S_ISREG(opened.st_mode)
                    or opened.st_dev != info.st_dev or opened.st_ino != info.st_ino):
                return None
            with os.fdopen(fd, "r", encoding="utf-8") as handle:
                fd = -1
                raw = handle.read(4096)
        finally:
            if fd >= 0:
                os.close(fd)
    except (OSError, UnicodeError):
        return None
    try:
        value = json.loads(raw)
    except (ValueError, RecursionError):
        return None
    if not isinstance(value, dict):
        return None
    version_text = value.get("version")
    asset_raw = value.get("asset")
    kind_raw = value.get("kind")
    asset_key = value.get("asset_key")
    downgrade = value.get("downgrade")
    if (not isinstance(version_text, str) or not _VERSION_TEXT_RE.fullmatch(version_text)
            or not isinstance(asset_raw, dict)):
        return None
    name = asset_raw.get("name")
    size = asset_raw.get("size")
    digest = asset_raw.get("sha256")
    if (not isinstance(name, str) or not is_valid_asset_name(name)
            or not isinstance(size, int) or isinstance(size, bool)
            or not 1 <= size <= MAX_ASSET_BYTES
            or not isinstance(digest, str) or not _SHA256_RE.fullmatch(digest)
            or not isinstance(kind_raw, str)):
        return None
    try:
        kind = InstallKind(kind_raw)
    except ValueError:
        return None
    if (kind not in INSTALL_AT_CLOSE_KINDS
            or not isinstance(asset_key, str)
            or (asset_key and not _ASSET_KEY_RE.fullmatch(asset_key))
            or not isinstance(downgrade, bool)):
        return None
    return PendingInstall(
        version_text=version_text,
        asset=Asset(name=name, size=size, sha256=digest),
        kind=kind,
        asset_key=asset_key,
        downgrade=downgrade,
        path=root / version_text / name,
    )


def clear_pending_install(cache_root: Path | None = None) -> None:
    """Retire la mise à jour programmée à la fermeture, sans toucher au paquet."""
    root = _checked_cache_root(cache_root)
    if root is None:
        return
    with suppress(OSError):
        (root / PENDING_FILE_NAME).unlink(missing_ok=True)


def _remove_cache_entry(entry: Path) -> None:
    """Retire un dossier ou fichier du cache, sans jamais suivre un lien symbolique."""
    info = os.lstat(entry)
    if stat.S_ISDIR(info.st_mode) and not stat.S_ISLNK(info.st_mode):
        shutil.rmtree(entry)
    else:
        entry.unlink()


def _checked_cache_root(cache_root: Path | None) -> Path | None:
    """Dossier de cache existant et réel (jamais un lien symbolique), ou None."""
    if cache_root is None:
        from azimut.core.paths import update_cache_dir

        root = Path(update_cache_dir())
    else:
        root = Path(cache_root)
    try:
        root_info = os.lstat(root)
    except OSError:
        return None
    if not stat.S_ISDIR(root_info.st_mode) or stat.S_ISLNK(root_info.st_mode):
        return None
    return root


def remove_cached_version(cache_root: Path, version_text: str) -> None:
    """Supprime le paquet téléchargé d'une version, une fois installée.

    Le verrou de version n'est jamais supprimé : un autre processus pourrait le tenir
    et une nouvelle instance créerait alors un second verrou. Le résultat de mise à jour
    (``last-result.json``) et les autres versions restent intacts. Un échec de nettoyage
    est seulement journalisé : il ne doit pas faire échouer une installation réussie.
    """
    if not isinstance(version_text, str) or not _VERSION_TEXT_RE.fullmatch(version_text):
        return
    root = _checked_cache_root(cache_root)
    if root is None:
        return
    entry = root / version_text
    if not os.path.lexists(entry):
        return
    handle = _try_lock_file(root / f".{version_text}.lock")
    if handle is None:
        return                                         # verrou tenu : on ne touche à rien
    try:
        _remove_cache_entry(entry)
    except OSError as exc:
        log.debug("Cache de mise à jour non nettoyé (%s) : %s", entry, exc)
    finally:
        _release_lock_file(handle)


def clear_update_cache(cache_root: Path | None = None) -> None:
    """Vide le cache des mises à jour (paquets, verrous, résultat en attente).

    Utilisé à la désinstallation : un paquet téléchargé pour une version future ne doit
    pas être réutilisé après une réinstallation d'une ancienne version. Seuls les
    éléments du dossier de cache sont retirés, sans suivre de lien symbolique ; les
    préférences et les fichiers utilisateur ne sont pas touchés.
    """
    root = _checked_cache_root(cache_root)
    if root is None:
        return
    try:
        entries = list(root.iterdir())
    except OSError as exc:
        log.debug("Cache de mise à jour illisible (%s) : %s", root, exc)
        return
    for entry in entries:
        try:
            _remove_cache_entry(entry)
        except OSError as exc:
            log.warning("Cache de mise à jour non nettoyé (%s) : %s", entry, exc)


class UpdateService:
    """Service sans interface : l'UI appelle ``check`` puis ``download`` dans un fil."""

    def __init__(self, prefs: PrefsLike | None = None, *,
                 manifest_url: str = LATEST_MANIFEST_URL,
                 releases_feed_url: str = RELEASES_FEED_URL,
                 releases_api_url: str = RELEASES_API_URL,
                 current_version: str = __version__,
                 target: InstallTarget | None = None,
                 cache_dir: Path | None = None,
                 opener: Callable[[str, Mapping[str, str], float], object] | None = None,
                 allow_loopback: bool = False,
                 now: Callable[[], datetime] | None = None,
                 retry_delays: tuple[float, ...] | None = None,
                 sleep: Callable[[float], None] | None = None,
                 catalog_url: str | None = None) -> None:
        if prefs is None:
            from azimut.core.prefs import Preferences

            prefs = Preferences.instance()
        self._prefs: PrefsLike = prefs
        self.manifest_url = manifest_url
        self.releases_feed_url = releases_feed_url
        self.releases_api_url = releases_api_url
        # Catalogue signé de fraîcheur : obligatoire par défaut (fail-closed). Un catalogue
        # absent, périmé ou daté du futur bloque la vérification ; le flux GitHub non signé
        # n'est plus utilisé comme repli anti-rejeu. Une URL explicite reste stricte et une
        # chaîne vide désactive explicitement le catalogue.
        self.catalog_url: str | None
        self._catalog_required = True
        if catalog_url is None:
            configured = os.environ.get(CATALOG_URL_ENV)
            if configured is None:
                self.catalog_url = LATEST_CATALOG_URL
            else:
                configured = configured.strip()
                self.catalog_url = configured or None
                self._catalog_required = bool(configured)
        else:
            configured = catalog_url.strip()
            self.catalog_url = configured or None
            self._catalog_required = bool(configured)
        self._last_check_status: str | None = None
        self.current_version = current_version
        try:
            self._current = Version(current_version)
        except InvalidVersion as exc:
            raise ValueError(f"Version courante invalide : {current_version!r}") from exc
        self._target = target
        self._cache_root = Path(cache_dir) if cache_dir is not None else update_cache_dir()
        self._opener = opener
        self._allow_loopback = bool(allow_loopback)
        self._now = now or (lambda: datetime.now(timezone.utc))
        self._retry_delays = tuple(DOWNLOAD_RETRY_DELAYS if retry_delays is None else retry_delays)
        self._sleep = sleep or time.sleep
        # Un paquet resté d'une version déjà installée (mise à jour appliquée, puis
        # redémarrage) n'a plus de raison d'occuper le cache : on le retire dès le
        # démarrage, sans attendre la prochaine vérification.
        self._prune_cache()

    @property
    def target(self) -> InstallTarget:
        """Installation détectée une fois, puis réutilisée."""
        if self._target is None:
            self._target = detect_install_target()
        return self._target

    @property
    def prefs(self) -> PrefsLike:
        return self._prefs

    @property
    def last_check_status(self) -> str | None:
        """Résultat détaillé du dernier contrôle (``up_to_date``, ``ignored_replay``…).

        Permet à l'interface et à la ligne de commande de distinguer une version à jour
        d'une release publiée mais rejetée par les garde-fous anti-rejeu.
        """
        return self._last_check_status

    def should_check(self) -> bool:
        """True si la vérification automatique est autorisée et due (24 h)."""
        if not bool(self._prefs.get("updates.check", True)):
            return False
        last = _parse_utc(self._prefs.get("updates.last_check", ""))
        if last is None:
            return True
        elapsed = self._now_utc() - last
        return elapsed < timedelta(0) or elapsed >= CHECK_INTERVAL

    def _record_check(self) -> None:
        self._prefs.set("updates.last_check", self._now_utc().replace(microsecond=0).isoformat())

    def _now_utc(self) -> datetime:
        now = self._now()
        if now.tzinfo is None:
            now = now.replace(tzinfo=timezone.utc)
        return now.astimezone(timezone.utc)

    def record_update_outcome(self, version_text: str, status: str, message: str = "") -> None:
        """Mémorise le démarrage ou le résultat d'une installation pour le prochain lancement."""
        try:
            write_update_outcome(self._cache_root, version_text, status, message, now=self._now_utc())
        except OSError as exc:
            log.warning("Résultat de mise à jour non enregistré : %s", exc)

    def pending_update_outcome(self) -> dict[str, object] | None:
        """Dernier résultat d'installation non encore présenté, ou None."""
        return read_update_outcome(self._cache_root)

    def clear_update_outcome(self) -> None:
        try:
            (self._cache_root / OUTCOME_FILE_NAME).unlink(missing_ok=True)
        except OSError as exc:
            log.debug("Résultat de mise à jour non supprimé : %s", exc)

    def discard_download(self, version_text: str) -> None:
        """Supprime le paquet téléchargé d'une version, une fois installée."""
        remove_cached_version(self._cache_root, version_text)

    def schedule_install_at_close(self, result: CheckResult) -> bool:
        """Programme l'installation du paquet vérifié à la fermeture d'Azimut."""
        try:
            asset, _url = self._validated_download(result)
        except UpdateError:
            return False
        target = result.target
        if target.kind not in INSTALL_AT_CLOSE_KINDS:
            return False
        try:
            downgrade = Version(result.manifest.version_text) < self._current
        except InvalidVersion:
            return False
        path = self.download_path(result)
        try:
            info = os.lstat(path)
        except OSError:
            return False
        if not stat.S_ISREG(info.st_mode) or info.st_size != asset.size:
            return False
        return write_pending_install(
            self._cache_root, result.manifest.version_text, asset,
            target.kind, target.asset_key or "", downgrade)

    def pending_install(self) -> PendingInstall | None:
        """Mise à jour programmée à la fermeture encore applicable, ou None."""
        pending = read_pending_install(self._cache_root)
        if pending is None:
            return None
        try:
            version = Version(pending.version_text)
        except InvalidVersion:
            self.cancel_pending_install()
            return None
        if version == self._current or (not pending.downgrade and version < self._current):
            # Déjà installée ou remplacée par une version plus récente.
            self.cancel_pending_install()
            return None
        return pending

    def cancel_pending_install(self) -> None:
        """Annule une installation programmée à la fermeture."""
        clear_pending_install(self._cache_root)

    def _highest_seen(self) -> Version | None:
        value = self._prefs.get("updates.highest_seen", "")
        if not isinstance(value, str) or not value:
            return None
        try:
            return Version(value)
        except (InvalidVersion, ValueError):
            return None

    def _raise_high_water(self, version: Version) -> None:
        """Mémorise la version la plus récente vue pour ne pas rejouer une ancienne release."""
        highest = self._highest_seen()
        if highest is None or version > highest:
            self._prefs.set("updates.highest_seen", str(version))

    def _highest_published_at(self) -> datetime | None:
        return _parse_utc(self._prefs.get("updates.highest_published_at", ""))

    def _raise_published_high_water(self, published: datetime) -> None:
        """Mémorise la date de publication la plus récente vue (anti-rejeu)."""
        highest = self._highest_published_at()
        now = self._now_utc()
        if highest is not None and highest > now + MAX_PUBLICATION_SKEW:
            highest = None
        # Une petite avance d'horloge est tolérée mais ne doit pas bloquer les
        # mises à jour suivantes : le repère ne dépasse jamais l'heure locale.
        effective = min(published, now)
        if highest is None or effective > highest:
            self._prefs.set(
                "updates.highest_published_at",
                effective.astimezone(timezone.utc).isoformat().replace("+00:00", "Z"))

    def _fetch(self, url: str, limit: int, *, timeout: float = 20.0) -> bytes:
        headers = {
            "User-Agent": USER_AGENT,
            "Accept": "application/octet-stream, application/json;q=0.9, */*;q=0.8",
            "Accept-Encoding": "identity",
            "Cache-Control": "no-cache",
        }
        effective_timeout = max(timeout, _MIN_FETCH_DEADLINE)
        deadline = time.monotonic() + effective_timeout
        try:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise NetworkError(
                    "Le serveur de mises à jour ne répond pas (délai dépassé).",
                    code="net_timeout")
            # L'attente des en-têtes est bornée par le même budget que le corps : un
            # serveur qui distille ses en-têtes ne peut pas retenir le fil sans fin.
            with self._open(url, headers, min(timeout, max(0.1, remaining))) as response:
                if time.monotonic() > deadline:
                    raise NetworkError(
                        "Le serveur de mises à jour ne répond pas (délai dépassé).",
                        code="net_timeout")
                if _has_unexpected_content_encoding(getattr(response, "headers", None)):
                    raise NetworkError(
                        "Le serveur a renvoyé un contenu compressé inattendu.",
                        code="net_content_encoding")
                reader = getattr(response, "read1", None) or response.read
                data = bytearray()
                while True:
                    if time.monotonic() > deadline:
                        raise NetworkError(
                            "Le serveur de mises à jour ne répond pas (délai dépassé).",
                            code="net_timeout")
                    chunk = reader(min(_FETCH_CHUNK_BYTES, limit + 1 - len(data)))
                    if not isinstance(chunk, bytes):
                        raise NetworkError("Réponse de mise à jour illisible.",
                                           code="net_response_unreadable")
                    if not chunk:
                        break
                    data.extend(chunk)
                    if len(data) > limit:
                        break
        except UpdateError:
            raise
        except http.client.IncompleteRead as exc:
            raise NetworkError("Réponse de mise à jour incomplète.",
                               code="net_response_incomplete") from exc
        except http.client.HTTPException as exc:
            raise NetworkError("Réponse de mise à jour illisible.",
                               code="net_response_unreadable") from exc
        except urllib.error.HTTPError as exc:
            log.warning("Mise à jour : %s a répondu HTTP %s", url, exc.code)
            if exc.code in (301, 302, 303, 307, 308):
                raise NetworkError("La redirection de mise à jour a été refusée.",
                                   code="net_redirect_refused") from exc
            if exc.code == 403:
                raise NetworkError("GitHub a refusé la requête de mise à jour (HTTP 403).",
                                   code="net_http_forbidden") from exc
            if exc.code == 404:
                raise NetworkError(
                    "Le serveur de mises à jour ne trouve pas le fichier demandé (HTTP 404).",
                    code="net_http_not_found") from exc
            if exc.code == 429:
                raise NetworkError(
                    "Trop de demandes au serveur de mises à jour (HTTP 429). "
                    "Réessayez plus tard.", code="net_http_too_many") from exc
            if 500 <= exc.code < 600:
                raise NetworkError(
                    f"Le serveur de mises à jour a renvoyé une erreur (HTTP {exc.code}).",
                    code="net_http_server", params={"status": exc.code}) from exc
            raise NetworkError(f"Réponse HTTP {exc.code}.", code="net_http_status",
                               params={"status": exc.code}) from exc
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            reason = getattr(exc, "reason", exc)
            log.warning("Mise à jour : %s injoignable (%s: %s)", url,
                        type(reason).__name__, reason)
            raise _network_error(exc) from exc
        if len(data) > limit:
            raise UpdateError("Réponse de mise à jour trop volumineuse.",
                              code="net_response_too_large")
        return bytes(data)

    def _open(self, url: str, headers: Mapping[str, str], timeout: float):
        if not is_allowed_url(url, allow_loopback=self._allow_loopback):
            raise NetworkError("Adresse de mise à jour refusée.", code="net_url_refused")
        if self._opener is not None:
            response = self._opener(url, headers, timeout)
        else:
            opener = urllib.request.build_opener(
                _SafeRedirectHandler(self._allow_loopback),
                urllib.request.HTTPSHandler(context=_ssl_context()))
            request = urllib.request.Request(url, headers=dict(headers), method="GET")
            response = opener.open(request, timeout=timeout)
        final = str(response.geturl())
        if not is_allowed_url(final, allow_loopback=self._allow_loopback):
            response.close()
            raise NetworkError("Redirection de mise à jour refusée.", code="net_redirect_refused")
        return response

    def _fetch_catalog(self) -> Catalog | None:
        """Récupère et vérifie le catalogue signé obligatoire.

        Un catalogue ou une signature absents (404) lèvent ``catalog_missing`` ; un
        catalogue périmé ou daté du futur lève ``catalog_stale``/``catalog_future``. Une
        signature ou une liaison invalide échoue aussi : plus aucun repli sur le flux
        GitHub non signé. Seule une désactivation explicite (``catalog_url`` vide à la
        construction) autorise l'absence de catalogue.
        """
        catalog_url = self.catalog_url
        if not catalog_url:
            if self._catalog_required:
                raise UpdateError("Le catalogue de mise à jour est obligatoire.",
                                  code="catalog_missing")
            return None
        signature_url = catalog_url + ".sig"
        last_error: SignatureError | None = None
        for attempt in range(2):
            try:
                catalog_bytes = self._fetch(catalog_url, MAX_CATALOG_BYTES)
            except NetworkError as exc:
                if exc.code == "net_http_not_found":
                    log.warning("Catalogue de mise à jour introuvable (%s).", catalog_url)
                    raise UpdateError(
                        "Le catalogue de mise à jour est introuvable sur la release.",
                        code="catalog_missing") from exc
                raise
            try:
                signature_bytes = self._fetch(signature_url, MAX_SIGNATURE_BYTES)
            except NetworkError as exc:
                if exc.code == "net_http_not_found":
                    log.warning("Signature du catalogue introuvable (%s).", signature_url)
                    raise UpdateError(
                        "Le catalogue de mise à jour est introuvable sur la release.",
                        code="catalog_missing") from exc
                raise
            try:
                catalog = parse_catalog(catalog_bytes, signature_bytes,
                                        now=self._now_utc(),
                                        expected_manifest_url=self.manifest_url)
                return catalog
            except SignatureError as exc:
                last_error = exc
                if attempt:
                    raise
            except UpdateError:
                raise
        raise last_error or SignatureError("Signature de mise à jour invalide.")

    @staticmethod
    def _feed_tags(payload: bytes, message: str) -> list[tuple[str, str]]:
        """Extrait les couples (tag, date) des entrées valides du flux Atom public."""
        try:
            root = ElementTree.fromstring(payload)
        except (ElementTree.ParseError, ValueError, LookupError) as exc:
            raise UpdateError(message, code="releases_feed_invalid") from exc
        atom = "{http://www.w3.org/2005/Atom}"
        if root.tag not in (f"{atom}feed", "feed"):
            raise UpdateError(message, code="releases_feed_invalid")
        entries = root.findall(f"{atom}entry") or root.findall("entry")
        tags: list[tuple[str, str]] = []
        for entry in entries:
            published = (entry.findtext(f"{atom}updated")
                         or entry.findtext(f"{atom}published")
                         or entry.findtext("updated") or entry.findtext("published") or "").strip()
            links = entry.findall(f"{atom}link") or entry.findall("link")
            for link in links:
                href = str(link.get("href") or "")
                if not href.startswith(_RELEASES_TAG_PREFIX):
                    continue
                tag = href[len(_RELEASES_TAG_PREFIX):]
                if is_valid_tag(tag):
                    tags.append((tag, published))
                    break
        return tags

    def _parse_latest_release_tag(self, payload: bytes) -> str | None:
        """Tag de la release stable la plus récente du flux Atom public, ou None.

        Le flux est trié par date de publication, pas par numéro de version : un correctif
        de maintenance publié après une version majeure peut apparaître en premier. On
        retient donc la version stable la plus haute, pas la première entrée.
        """
        best_version: Version | None = None
        best_tag: str | None = None
        for tag, _published in self._feed_tags(
                payload, "La liste des versions publiées est illisible."):
            try:
                version = Version(tag[1:])
            except (InvalidVersion, ValueError):
                continue
            if version.is_prerelease:
                continue                       # /releases/latest ignore les préversions
            if best_version is None or version > best_version:
                best_version = version
                best_tag = tag
        return best_tag

    def _verify_manifest_is_latest(self, manifest: Manifest, fallback: UpdateError) -> None:
        """Refuse un manifeste antérieur à la dernière release publiée (contrôle direct).

        Le contrôle normal exige désormais un catalogue signé frais et n'utilise plus le flux
        Atom non signé comme repli. Cette méthode reste disponible pour un contrôle explicite
        ou des appelants historiques ; une signature invalide est refusée avant elle.
        """
        payload = self._fetch(self.releases_feed_url, MAX_FEED_BYTES)
        latest_tag = self._parse_latest_release_tag(payload)
        if latest_tag is None:
            raise UpdateError("Aucune release publiée n'a été trouvée pour vérifier la fraîcheur.",
                              code="releases_feed_invalid")
        latest_version = Version(latest_tag[1:])
        if manifest.version < latest_version:
            log.warning("Mise à jour ignorée : manifeste %s antérieur à la dernière release %s.",
                        manifest.version_text, latest_tag)
            raise UpdateError(
                "Le manifeste de mise à jour est antérieur à la dernière release publiée.",
                code=fallback.code)

    def _fetch_manifest_at(self, url: str, *, catalog: Catalog | None = None) -> Manifest:
        """Récupère un manifeste signé à une URL donnée ; retente une signature invalide."""
        signature_url = url + ".sig"
        last_error: SignatureError | None = None
        for attempt in range(2):
            manifest_bytes = self._fetch(url, MAX_MANIFEST_BYTES)
            signature_bytes = self._fetch(signature_url, MAX_SIGNATURE_BYTES)
            try:
                manifest = parse_manifest(manifest_bytes, signature_bytes)
            except SignatureError as exc:
                last_error = exc
                if attempt:
                    raise
                continue
            if catalog is not None:
                verify_catalog_manifest(catalog, manifest_bytes)
                if manifest.version_text != catalog.version or manifest.tag != catalog.tag:
                    raise ManifestError("Le catalogue ne correspond pas au manifeste.",
                                        code="catalog_manifest_mismatch")
            return manifest
        raise last_error or SignatureError("Signature de mise à jour invalide.")

    def _fetch_manifest(self) -> Manifest:
        """Récupère le catalogue obligatoire, le manifeste et sa signature."""
        catalog = self._fetch_catalog()
        return self._fetch_manifest_at(self.manifest_url, catalog=catalog)

    def _rollback_floor(self) -> Version | None:
        """Version minimale de retour arrière après une compromission de clé, ou None."""
        raw = getattr(update_keys, "MIN_ROLLBACK_VERSION", None)
        if not isinstance(raw, str) or not raw:
            return None
        try:
            return Version(raw)
        except (InvalidVersion, ValueError):
            return None

    def _remember_older_version(self, found: dict[Version, AvailableVersion],
                                tag: object, published: object) -> None:
        """Ajoute une release au résultat si son tag est valide et plus ancien."""
        if not is_valid_tag(tag):
            return
        version_text = tag[1:]
        try:
            version = Version(version_text)
        except (InvalidVersion, ValueError):
            return
        if version >= self._current:
            return
        floor = self._rollback_floor()
        if floor is not None and version < floor:
            return
        published_text = published if isinstance(published, str) else ""
        if _parse_utc(published_text) is None:
            published_text = ""
        found.setdefault(version, AvailableVersion(
            version=version, version_text=version_text, tag=tag,
            published_at=published_text))

    def _parse_release_feed(self, payload: bytes) -> list[AvailableVersion]:
        """Liste les releases plus anciennes que la version installée, de la plus récente
        à la plus ancienne. Seuls les liens GitHub officiels et les tags valides comptent.
        """
        found: dict[Version, AvailableVersion] = {}
        for tag, published in self._feed_tags(
                payload, "La liste des anciennes versions est illisible."):
            self._remember_older_version(found, tag, published)
        return sorted(found.values(), key=lambda item: item.version, reverse=True)[:MAX_OLDER_VERSIONS]

    def _parse_releases_api(self, payload: bytes) -> list[tuple[str, str]]:
        """Extrait les couples (tag, date) d'une page JSON de l'API GitHub Releases."""
        try:
            data = json.loads(payload.decode("utf-8"))
        except (UnicodeDecodeError, ValueError, RecursionError) as exc:
            raise UpdateError("La liste des anciennes versions est illisible.",
                              code="releases_feed_invalid") from exc
        if not isinstance(data, list):
            raise UpdateError("La liste des anciennes versions est illisible.",
                              code="releases_feed_invalid")
        records: list[tuple[str, str]] = []
        for item in data:
            if not isinstance(item, dict) or item.get("draft") is True:
                continue
            tag = item.get("tag_name")
            published = item.get("published_at") or item.get("created_at") or ""
            if isinstance(tag, str):
                records.append((tag, published if isinstance(published, str) else ""))
        return records

    @staticmethod
    def _allows_feed_fallback(exc: UpdateError) -> bool:
        """Vrai si l'échec de l'API justifie d'essayer le flux Atom public."""
        if not isinstance(exc, NetworkError):
            return True
        return exc.code in {
            "net_http_forbidden", "net_http_not_found", "net_http_too_many",
            "net_http_server", "net_http_status", "net_response_too_large",
            "net_response_unreadable", "net_response_incomplete",
        }

    def _list_older_versions_api(self) -> list[AvailableVersion]:
        found: dict[Version, AvailableVersion] = {}
        separator = "&" if "?" in self.releases_api_url else "?"
        for page in range(1, MAX_RELEASE_PAGES + 1):
            url = (f"{self.releases_api_url}{separator}per_page={RELEASES_API_PAGE_SIZE}"
                   f"&page={page}")
            records = self._parse_releases_api(self._fetch(url, MAX_RELEASES_API_BYTES))
            for tag, published in records:
                self._remember_older_version(found, tag, published)
            if (len(records) < RELEASES_API_PAGE_SIZE
                    or len(found) >= MAX_OLDER_VERSIONS):
                break
        return sorted(found.values(), key=lambda item: item.version, reverse=True)[:MAX_OLDER_VERSIONS]

    def list_older_versions(self) -> list[AvailableVersion]:
        """Anciennes versions publiées sur GitHub, de la plus récente à la plus ancienne.

        L'API Releases paginée couvre bien plus que les 10 entrées du flux Atom ; le
        flux sert de repli si l'API est limitée (HTTP 403/429) ou illisible. Chaque
        manifeste reste ensuite vérifié par sa signature Ed25519 avant installation.
        """
        try:
            return self._list_older_versions_api()
        except UpdateError as exc:
            if not self._allows_feed_fallback(exc):
                raise
            log.info("Anciennes versions : repli sur le flux Atom (%s)",
                     getattr(exc, "code", type(exc).__name__))
        payload = self._fetch(self.releases_feed_url, MAX_FEED_BYTES)
        return self._parse_release_feed(payload)

    def check_older_version(self, version_text: str) -> CheckResult:
        """Prépare une ancienne version explicitement choisie.

        Le manifeste de cette release est récupéré à l'adresse construite depuis son tag,
        sa signature Ed25519 est vérifiée, puis le paquet correspondant au type
        d'installation est sélectionné. Aucun repère anti-rejeu n'est modifié : ce choix
        est volontaire et ne doit pas empêcher les mises à jour futures.
        """
        if not isinstance(version_text, str) or not _VERSION_TEXT_RE.fullmatch(version_text):
            raise ManifestError("Version invalide dans « version ».",
                                code="manifest_version_invalid", params={"field": "version"})
        try:
            version = Version(version_text)
        except (InvalidVersion, ValueError) as exc:
            raise ManifestError("Version invalide dans « version ».",
                                code="manifest_version_invalid", params={"field": "version"}) from exc
        if version >= self._current:
            raise UpdateError("Cette version n'est pas plus ancienne que la version installée.",
                              code="release_not_older")
        floor = self._rollback_floor()
        if floor is not None and version < floor:
            raise UpdateError(
                "Cette version est antérieure au plancher de retour arrière défini après "
                "rotation de clé.", code="release_rollback_blocked")
        tag = f"v{version_text}"
        manifest_url = build_manifest_url(tag)
        manifest = self._fetch_manifest_at(manifest_url)
        if manifest.version != version or manifest.tag != tag:
            raise ManifestError("Le tag de release ne correspond pas à la version.",
                                code="manifest_tag_mismatch")
        target = self.target
        asset_key = target.asset_key
        if asset_key is not None and not asset_key_matches_kind(target.kind, asset_key):
            asset = None
        else:
            asset = manifest.asset(asset_key)
        if asset is None:
            raise UpdateError("Aucun paquet n'est proposé pour cette version et cette installation.",
                              code="release_asset_unavailable")
        url = build_asset_url(manifest.tag, asset.name)
        return CheckResult(manifest=manifest, target=target, asset=asset, url=url,
                           current_version=self.current_version)

    def check(self, manual: bool = False) -> CheckResult | None:
        """Cherche une mise à jour. ``manual`` ignore le délai et le refus de vérifier."""
        self._last_check_status = None
        if not manual and not self.should_check():
            self._last_check_status = "not_due"
            return None
        target = self.target
        if target.is_store:
            self._record_check()
            self._last_check_status = "store"
            return None
        manifest = self._fetch_manifest()
        self._record_check()
        # Nettoyage opportuniste : paquets déjà installés, anciens téléchargements,
        # verrous orphelins. Ne touche jamais au paquet d'une version future ni à un
        # .part récent.
        self._prune_cache()
        published = _parse_utc(manifest.published_at)
        if published is None:
            log.warning("Mise à jour ignorée : date de publication absente ou invalide.")
            self._last_check_status = "ignored_published"
            return None
        now = self._now_utc()
        if published > now + MAX_PUBLICATION_SKEW:
            log.warning("Mise à jour ignorée : date de publication dans le futur (%s).",
                        manifest.published_at)
            self._last_check_status = "ignored_future"
            return None
        stored_published = self._prefs.get("updates.highest_published_at", "")
        highest_published = _parse_utc(stored_published)
        if stored_published not in ("", None) and (
                highest_published is None
                or highest_published > now + MAX_PUBLICATION_SKEW):
            log.warning("Mise à jour ignorée : date de publication enregistrée invalide.")
            self._raise_published_high_water(published)
            self._last_check_status = "ignored_stored_date"
            return None
        if highest_published is not None and published < highest_published:
            log.info("Mise à jour ignorée : release du %s antérieure à %s (rejeu probable).",
                     manifest.published_at, stored_published)
            self._last_check_status = "ignored_replay"
            return None
        if manifest.version <= self._current:
            self._raise_high_water(self._current)
            self._raise_published_high_water(published)
            self._last_check_status = "up_to_date"
            return None
        highest = self._highest_seen()
        if highest is not None and manifest.version < highest:
            self._last_check_status = "ignored_version"
            return None
        # Enregistrer dès qu'un manifeste valide est vu, même s'il est ignoré ensuite :
        # le profil neuf est ainsi épinglé avant toute réponse à l'utilisateur.
        self._raise_high_water(manifest.version)
        self._raise_published_high_water(published)
        if not manual and self._prefs.get("updates.skipped_version", "") == manifest.version_text:
            self._last_check_status = "skipped"
            return None
        if manifest.min_client is not None and self._current < manifest.min_client:
            self._last_check_status = "manual_required"
            raise ManualUpdateRequired(manifest)
        # Défense en profondeur : le paquet proposé doit être celui du type d'installation
        # détecté (un RPM ne reçoit jamais un .deb, etc.). Le manifeste lie déjà chaque clé
        # à un suffixe ; on refuse aussi un InstallTarget incohérent construit à la main.
        if target.asset_key is not None and not asset_key_matches_kind(target.kind, target.asset_key):
            log.warning("Mise à jour : paquet %s incompatible avec l'installation %s",
                        target.asset_key, target.kind.value)
            asset = None
        else:
            asset = manifest.asset(target.asset_key)
        url = build_asset_url(manifest.tag, asset.name) if asset is not None else None
        self._last_check_status = "update_available"
        return CheckResult(manifest=manifest, target=target, asset=asset, url=url,
                           current_version=self.current_version)

    @staticmethod
    def _lock_handle(handle, *, nonblocking: bool = True) -> None:
        """Pose un verrou exclusif sur le fichier, éventuellement sans attendre."""
        _lock_file_handle(handle, nonblocking=nonblocking)

    @staticmethod
    def _unlock_handle(handle) -> None:
        """Libère le verrou exclusif posé par ``_lock_handle``."""
        _unlock_file_handle(handle)

    @contextmanager
    def _version_lock(self, version_text: str, *,
                      cancel: threading.Event | None = None):
        """Verrou inter-processus borné : deux instances ne mélangent pas leurs ``.part``.

        L'attente est de 5 s maximum et vérifie régulièrement l'annulation : un second
        téléchargement ne peut donc ni écraser le premier ni bloquer le bouton « Annuler ».
        """
        if not isinstance(version_text, str) or not _VERSION_TEXT_RE.fullmatch(version_text):
            raise DownloadError("Version de cache invalide.", code="download_invalid_version")
        lock_path = self._cache_root / f".{version_text}.lock"
        try:
            _ensure_private_dir(lock_path.parent)
            handle = _open_private_lock(lock_path)
        except OSError as exc:
            raise DownloadError("Le verrou du cache de mise à jour est inaccessible.",
                                code="download_lock_inaccessible") from exc
        deadline = time.monotonic() + 5.0
        while True:
            if cancel is not None and cancel.is_set():
                handle.close()
                raise CancelledError("Téléchargement annulé.", code="download_cancelled")
            try:
                self._lock_handle(handle)
                break
            except ImportError as exc:
                handle.close()
                raise DownloadError("Le verrou du cache de mise à jour est indisponible.",
                                    code="download_lock_unavailable") from exc
            except OSError as exc:
                if time.monotonic() >= deadline:
                    handle.close()
                    raise DownloadError(
                        "Un autre téléchargement de cette version est déjà en cours.",
                        code="download_lock_busy") from exc
                time.sleep(0.1)
        try:
            yield
        finally:
            with suppress(OSError):
                self._unlock_handle(handle)
            handle.close()

    def download_dir(self, manifest: Manifest) -> Path:
        """Dossier de cache d'une version (nom validé, même pour un appelant direct)."""
        version_text = manifest.version_text
        if not isinstance(version_text, str) or not _VERSION_TEXT_RE.fullmatch(version_text):
            raise DownloadError("Version de cache invalide.", code="download_invalid_version")
        return self._cache_root / version_text

    def _prune_cache(self, keep: str | None = None) -> None:
        """Supprime les paquets des versions déjà installées et les anciens restes.

        Appelé après un téléchargement vérifié (``keep`` = version à conserver) et à
        chaque contrôle réussi. Pour les versions autres que la courante, tout fichier
        récent (moins de sept jours) protège le dossier ; une version future reste aussi
        conservée (paquet téléchargé en attente). Le paquet de la version courante, lui,
        est retiré : il vient d'être installé. Le verrou de version est pris sans attente
        avant la suppression et n'est jamais supprimé. Seuls les noms validés sont touchés.
        """
        if self._cache_root.is_symlink():
            return
        try:
            entries = list(self._cache_root.iterdir())
        except OSError:
            return
        now = time.time()
        retention = 7 * 24 * 60 * 60
        for entry in entries:
            name = entry.name
            if name == keep or not _VERSION_TEXT_RE.fullmatch(name):
                continue
            try:
                if not entry.is_dir() or entry.is_symlink():
                    continue
                version = Version(name)
                if version != self._current and _has_recent_file(entry, now, retention):
                    continue
                if version > self._current:
                    continue
                lock_path = self._cache_root / f".{name}.lock"
                handle = _try_lock_file(lock_path)
                if handle is None:
                    continue
                try:
                    _remove_cache_entry(entry)
                except OSError as exc:
                    log.debug("Cache de mise à jour non nettoyé (%s) : %s", entry, exc)
                finally:
                    _release_lock_file(handle)
            except (OSError, InvalidVersion):
                continue

    def download_path(self, result: CheckResult) -> Path:
        """Chemin final du paquet décrit par le résultat."""
        if result.asset is None:
            raise DownloadError("Aucun paquet à télécharger pour cette installation.",
                                code="download_no_package")
        # Asset est un type public : on revalide le nom ici plutôt que de faire confiance
        # à un appelant qui aurait construit un CheckResult à la main.
        if (not isinstance(result.manifest.version_text, str)
                or not _VERSION_TEXT_RE.fullmatch(result.manifest.version_text)
                or not is_valid_asset_name(result.asset.name)):
            raise DownloadError("Nom de paquet invalide.", code="download_invalid_name")
        return self.download_dir(result.manifest) / result.asset.name

    def _validated_download(self, result: CheckResult) -> tuple[Asset, str]:
        """Valide le paquet et reconstruit l'URL à partir du manifeste signé."""
        asset = result.asset
        if asset is None:
            raise DownloadError("Aucun paquet à télécharger pour cette installation.",
                                code="download_no_package")
        if not (1 <= asset.size <= MAX_ASSET_BYTES):
            raise DownloadError("Taille de paquet invalide.", code="download_invalid_size")
        if not is_valid_asset_name(asset.name):
            raise DownloadError("Nom de paquet invalide.", code="download_invalid_name")
        target = getattr(result, "target", None)
        asset_key = getattr(target, "asset_key", None)
        kind = getattr(target, "kind", None)
        if not asset_key_matches_kind(kind, asset_key):
            raise DownloadError("Le paquet ne correspond pas à cette installation.",
                                code="download_asset_mismatch")
        expected_asset = result.manifest.asset(asset_key)
        if expected_asset is None or expected_asset != asset:
            raise DownloadError("Le paquet ne correspond pas à cette installation.",
                                code="download_asset_mismatch")
        try:
            expected_url = build_asset_url(result.manifest.tag, asset.name)
        except UpdateError as exc:
            raise DownloadError("Adresse de téléchargement invalide.",
                                code="download_url_mismatch") from exc
        if result.url != expected_url:
            raise DownloadError("L'adresse de téléchargement ne correspond pas au manifeste.",
                                code="download_url_mismatch")
        return asset, expected_url

    def download(self, result: CheckResult,
                 progress: Callable[[int, int], None] | None = None,
                 cancel: threading.Event | None = None) -> Path:
        """Télécharge et vérifie le paquet, avec reprise et écriture atomique."""
        asset, _url = self._validated_download(result)
        existing = self.download_path(result)
        if _matches(existing, asset, cancel=cancel):
            if progress is not None:
                progress(asset.size, asset.size)
            return existing
        with self._version_lock(result.manifest.version_text, cancel=cancel):
            return self._download_locked(result, progress=progress, cancel=cancel)

    def _download_locked(self, result: CheckResult,
                         progress: Callable[[int, int], None] | None = None,
                         cancel: threading.Event | None = None) -> Path:
        asset, url = self._validated_download(result)
        dest_dir = self.download_dir(result.manifest)
        try:
            _ensure_private_dir(dest_dir)
        except OSError as exc:
            raise DownloadError("Le dossier de téléchargement est inaccessible.",
                                code="download_dir_inaccessible") from exc
        dest = dest_dir / asset.name
        if _matches(dest, asset, cancel=cancel):
            self._prune_cache(result.manifest.version_text)
            if progress is not None:
                progress(asset.size, asset.size)
            return dest
        if os.path.lexists(dest):
            if dest.is_dir() and not dest.is_symlink():
                raise DownloadError("L'ancien téléchargement ne peut pas être remplacé.",
                                    code="download_replace_failed")
            _unlink_file(dest)
        part = dest.with_name(dest.name + ".part")
        if part.is_symlink():
            _unlink_file(part)
        if _matches(part, asset, cancel=cancel):
            # Un téléchargement précédent est allé au bout sans pouvoir être renommé
            # (arrêt juste avant os.replace) : inutile de refaire tout le réseau.
            try:
                replace_with_retry(part, dest)
            except OSError as exc:
                raise DownloadError(
                    "Le paquet vérifié ne peut pas être installé dans le cache.",
                    code="download_verify_install_failed") from exc
            self._prune_cache(result.manifest.version_text)
            if progress is not None:
                progress(asset.size, asset.size)
            return dest
        try:
            have = part.stat().st_size if part.is_file() else 0
        except OSError:
            have = 0
        if have > asset.size:
            _unlink_file(part)
            have = 0
        fresh_retry_available = True
        network_attempt = 0
        no_progress_attempts = 0
        total_attempts = 0
        last_have = have
        while True:
            try:
                have = part.stat().st_size if part.is_file() else 0
            except OSError:
                have = 0
            try:
                free = shutil.disk_usage(dest_dir).free
            except OSError:
                free = None
            if free is not None and free < max(0, asset.size - have) + 64 * 1024 * 1024:
                raise DownloadError(
                    "Espace disque insuffisant pour télécharger la mise à jour.",
                    code="download_disk_space")
            try:
                downloaded = self._download_once(url, part, dest, asset, have,
                                                 progress=progress, cancel=cancel)
                self._prune_cache(result.manifest.version_text)
                return downloaded
            except _HashMismatchError as exc:
                if have > 0 and fresh_retry_available:
                    # Le préfixe repris était corrompu (ou le serveur a renvoyé une
                    # plage incohérente) : on jette le .part et on retente depuis zéro.
                    fresh_retry_available = False
                    _unlink_file(part)
                    network_attempt = 0
                    no_progress_attempts = 0
                    last_have = 0
                    continue
                raise DownloadError(str(exc), code="download_hash_mismatch") from exc
            except NetworkError as exc:
                if (isinstance(exc, _PermanentNetworkError)
                        or exc.code in ("net_url_refused", "net_redirect_refused")):
                    raise
                total_attempts += 1
                try:
                    new_have = part.stat().st_size if part.is_file() else 0
                except OSError:
                    new_have = 0
                if new_have > last_have:
                    gained = new_have - last_have
                    last_have = new_have
                    if gained >= MIN_PROGRESS_BYTES or new_have >= asset.size:
                        no_progress_attempts = 0
                        network_attempt = 0
                    else:
                        # Progrès minuscule : il compte comme une tentative sans progrès
                        # réel pour qu'un serveur livrant un octet par connexion ne boucle
                        # pas indéfiniment.
                        no_progress_attempts += 1
                else:
                    no_progress_attempts += 1
                if (no_progress_attempts >= MAX_DOWNLOAD_ATTEMPTS
                        or total_attempts >= MAX_TOTAL_DOWNLOAD_ATTEMPTS):
                    raise DownloadError(
                        "Téléchargement en pause après plusieurs échecs réseau. "
                        "Réessayez plus tard ; la reprise continuera.",
                        code="download_paused") from exc
                if network_attempt >= len(self._retry_delays):
                    raise
                delay = self._retry_delays[network_attempt]
                network_attempt += 1
                if cancel is not None:
                    if cancel.wait(delay):
                        raise CancelledError("Téléchargement annulé.",
                                             code="download_cancelled") from exc
                elif delay > 0:
                    self._sleep(delay)
        raise DownloadError("Téléchargement impossible.", code="download_impossible")

    def _download_once(self, url: str, part: Path, dest: Path, asset: Asset, have: int, *,
                       progress: Callable[[int, int], None] | None,
                       cancel: threading.Event | None) -> Path:
        offset = max(0, min(have, asset.size))
        for _restart in range(3):
            if cancel is not None and cancel.is_set():
                raise CancelledError("Téléchargement annulé.", code="download_cancelled")
            headers = {
                "User-Agent": USER_AGENT,
                "Accept": "application/octet-stream",
                "Accept-Encoding": "identity",
            }
            if offset:
                headers["Range"] = f"bytes={offset}-"
            try:
                response = self._open(url, headers, 30.0)
            except urllib.error.HTTPError as exc:
                if exc.code == 416 and offset:
                    _unlink_file(part)
                    offset = 0
                    continue
                error_class = (NetworkError if _transient_download_status(exc.code)
                               else _PermanentNetworkError)
                raise error_class(
                    f"Réponse HTTP {exc.code} pendant le téléchargement.",
                    code="download_http_status", params={"status": exc.code}) from exc
            except (urllib.error.URLError, TimeoutError, OSError,
                    http.client.HTTPException) as exc:
                raise NetworkError("Téléchargement interrompu par le réseau.",
                                   code="download_network_interrupted") from exc
            with response:
                raw_status = getattr(response, "status", 200)
                try:
                    status = int(raw_status or 200)
                except (TypeError, ValueError, OverflowError) as exc:
                    raise DownloadError("Réponse HTTP de téléchargement illisible.",
                                        code="download_content_unreadable") from exc
                if status == 416 and offset:
                    _unlink_file(part)
                    offset = 0
                    continue
                if status not in (200, 206):
                    error_class = (NetworkError if _transient_download_status(status)
                                   else _PermanentNetworkError)
                    raise error_class(f"Réponse HTTP {status} pendant le téléchargement.",
                                      code="download_http_status", params={"status": status})
                response_headers = getattr(response, "headers", None)
                if _has_unexpected_content_encoding(response_headers):
                    raise DownloadError(
                        "Le serveur a renvoyé un contenu compressé inattendu.",
                        code="download_content_encoding")
                declared_length = _content_length(response_headers)
                if status == 206:
                    value = ""
                    try:
                        value = str(response_headers.get("Content-Range") or "")
                    except Exception:
                        value = ""
                    parsed_range = _parse_content_range(value)
                    if parsed_range is None or parsed_range[0] != offset:
                        _unlink_file(part)
                        offset = 0
                        continue
                    start, end, total = parsed_range
                    if end < start:
                        _unlink_file(part)
                        offset = 0
                        continue
                    if total is not None:
                        if total != asset.size:
                            raise DownloadError(
                                "Le paquet téléchargé n'a pas la taille annoncée.",
                                code="download_size_mismatch")
                        if end >= total:
                            _unlink_file(part)
                            offset = 0
                            continue
                    if declared_length is not None:
                        if declared_length > asset.size - offset:
                            raise DownloadError(
                                "Le paquet reçu dépasse la taille annoncée.",
                                code="download_exceeds_size")
                        if declared_length != asset.size - offset:
                            raise NetworkError(
                                "Téléchargement incomplet ; reprise en cours.",
                                code="download_incomplete")
                    mode = "ab"
                else:                                   # le serveur ignore Range : on repart de zéro
                    offset = 0
                    mode = "wb"
                    if declared_length is not None:
                        if declared_length > asset.size:
                            raise DownloadError(
                                "Le paquet reçu dépasse la taille annoncée.",
                                code="download_exceeds_size")
                        if declared_length != asset.size:
                            raise NetworkError(
                                "Téléchargement incomplet ; reprise en cours.",
                                code="download_incomplete")
                try:
                    handle = _open_private_part(part, append=(mode == "ab"))
                except OSError as exc:
                    raise DownloadError("Le fichier de mise à jour ne peut pas être écrit.",
                                        code="download_write_failed") from exc
                done = offset
                last_report = 0.0
                try:
                    if progress is not None:
                        progress(done, asset.size)
                    reader = getattr(response, "read1", None) or response.read
                    while True:
                        if cancel is not None and cancel.is_set():
                            raise CancelledError("Téléchargement annulé.", code="download_cancelled")
                        try:
                            chunk = reader(_DOWNLOAD_CHUNK_BYTES)
                        except http.client.IncompleteRead as exc:
                            partial = exc.partial
                            if isinstance(partial, bytes) and partial:
                                if done + len(partial) > asset.size:
                                    raise DownloadError(
                                        "Le paquet reçu dépasse la taille annoncée.",
                                        code="download_exceeds_size") from exc
                                try:
                                    handle.write(partial)
                                except OSError as write_exc:
                                    raise DownloadError(
                                        "Le fichier de mise à jour ne peut pas être écrit.",
                                        code="download_write_failed") from write_exc
                                done += len(partial)
                            if done == asset.size:
                                # Le serveur a coupé juste après le dernier octet : le
                                # fichier est complet, on passe à la vérification.
                                break
                            raise NetworkError(
                                "Téléchargement incomplet ; reprise en cours.",
                                code="download_incomplete") from exc
                        except (OSError, TimeoutError,
                                http.client.HTTPException) as exc:
                            raise NetworkError("Téléchargement interrompu par le réseau.",
                                               code="download_network_interrupted") from exc
                        if not chunk:
                            break
                        if not isinstance(chunk, bytes):
                            raise DownloadError("Contenu de mise à jour illisible.",
                                                code="download_content_unreadable")
                        if done + len(chunk) > asset.size:
                            raise DownloadError("Le paquet reçu dépasse la taille annoncée.",
                                                code="download_exceeds_size")
                        try:
                            handle.write(chunk)
                        except OSError as exc:
                            raise DownloadError("Le fichier de mise à jour ne peut pas être écrit.",
                                                code="download_write_failed") from exc
                        done += len(chunk)
                        if progress is not None:
                            now = time.monotonic()
                            if done >= asset.size or now - last_report >= 0.15:
                                last_report = now
                                progress(done, asset.size)
                    try:
                        handle.flush()
                        os.fsync(handle.fileno())
                    except OSError as exc:
                        raise DownloadError("Le fichier de mise à jour n'a pas pu être finalisé.",
                                            code="download_finalize_failed") from exc
                finally:
                    handle.close()
                try:
                    size = part.stat().st_size
                except OSError as exc:
                    raise DownloadError("Le fichier de mise à jour est introuvable.",
                                        code="download_file_missing") from exc
                if size < asset.size:
                    # Le serveur a fermé proprement la connexion avant la fin : on garde
                    # le .part, la reprise Range repartira de cette position.
                    raise NetworkError("Téléchargement incomplet ; reprise en cours.",
                                       code="download_incomplete")
                if size > asset.size:
                    _unlink_file(part)
                    raise DownloadError("Le paquet téléchargé n'a pas la taille annoncée.",
                                        code="download_size_mismatch")
                try:
                    digest = _sha256_file(part, cancel=cancel)
                except OSError as exc:
                    _unlink_file(part)
                    raise DownloadError("Le paquet téléchargé ne peut pas être relu.",
                                        code="download_unreadable_package") from exc
                if digest != asset.sha256:
                    _unlink_file(part)
                    raise _HashMismatchError(
                        "L'empreinte SHA-256 du paquet ne correspond pas.",
                        code="download_hash_mismatch")
                if cancel is not None and cancel.is_set():
                    raise CancelledError("Téléchargement annulé.", code="download_cancelled")
                try:
                    replace_with_retry(part, dest)
                except OSError as exc:
                    raise DownloadError(
                        "Le paquet vérifié ne peut pas être installé dans le cache.",
                        code="download_verify_install_failed") from exc
                if progress is not None:
                    progress(asset.size, asset.size)
                return dest
        raise DownloadError("Le téléchargement n'a pas pu reprendre.",
                            code="download_resume_failed")

    def mark_skipped(self, version_text: str) -> None:
        """Ignore cette version pour les vérifications automatiques suivantes."""
        if isinstance(version_text, str) and _VERSION_TEXT_RE.fullmatch(version_text):
            self._prefs.set("updates.skipped_version", version_text)
