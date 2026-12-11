"""Vérification et téléchargement des mises à jour, sans Qt et sans exécution.

Le manifeste et sa signature sont récupérés sur ``github.com`` ; les redirections ne
peuvent mener qu'aux hôtes GitHub de confiance, jamais vers une URL arbitraire. Le
téléchargement reprend avec ``Range``, écrit dans un fichier ``.part`` et ne remplace
le fichier final qu'après vérification de la taille et du SHA-256.
"""
from __future__ import annotations

import functools
import hashlib
import os
import re
import shutil
import socket
import ssl
import sys
import threading
import time
import urllib.error
import urllib.request
from contextlib import contextmanager, suppress
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Callable, Mapping, Protocol
from urllib.parse import urlparse

from packaging.version import InvalidVersion, Version

from azimut import __version__
from azimut.core.logs import get_logger
from azimut.core.paths import update_cache_dir
from azimut.core.updates.install import InstallTarget, detect_install_target
from azimut.core.updates.manifest import (
    MAX_ASSET_BYTES,
    MAX_MANIFEST_BYTES,
    MAX_SIGNATURE_BYTES,
    Asset,
    Manifest,
    SignatureError,
    UpdateError,
    build_asset_url,
    is_valid_asset_name,
    parse_manifest,
)

LATEST_MANIFEST_URL = "https://github.com/Baptousensible/Azimut/releases/latest/download/update.json"
CHECK_INTERVAL = timedelta(hours=24)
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
    "release-assets.githubusercontent.com",
    "objects.githubusercontent.com",
    # Ancien CDN S3 encore renvoyé par certains miroirs GitHub pour les assets de release.
    "github-production-release-asset-2e65be.s3.amazonaws.com",
})
_LOOPBACK_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})
_CONTENT_RANGE_RE = re.compile(r"^bytes\s+(\d+)-(\d+)/(\d+|\*)$")
_VERSION_TEXT_RE = re.compile(r"^\d+\.\d+\.\d+(?:-[0-9A-Za-z][0-9A-Za-z.-]*)?$")


class PrefsLike(Protocol):
    """Contrat minimal des préférences, pour garder ce module importable sans Qt."""

    def get(self, key: str, default: object = None) -> object: ...

    def set(self, key: str, value: object) -> None: ...


class NetworkError(UpdateError):
    """Réseau indisponible ou réponse HTTP inattendue."""


class DownloadError(UpdateError):
    """Téléchargement impossible ou fichier reçu corrompu."""


class CancelledError(UpdateError):
    """Téléchargement annulé par l'utilisateur ; le ``.part`` reste pour reprendre."""


class ManualUpdateRequired(UpdateError):
    """Version trop ancienne : l'application ne peut pas se mettre à jour toute seule."""

    def __init__(self, manifest: Manifest) -> None:
        super().__init__("Une mise à jour manuelle est nécessaire.")
        self.manifest = manifest


@dataclass(frozen=True)
class CheckResult:
    """Mise à jour disponible pour l'installation courante."""

    manifest: Manifest
    target: InstallTarget
    asset: Asset | None
    url: str | None
    current_version: str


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


def _network_error_text(exc: BaseException) -> str:
    """Message qui nomme la cause réelle d'un échec réseau, sans secret."""
    reason = getattr(exc, "reason", exc)
    if isinstance(reason, ssl.SSLCertVerificationError):
        return ("Le certificat HTTPS du serveur n'a pas pu être vérifié. "
                "Vérifiez la date de l'ordinateur, puis réessayez.")
    if isinstance(reason, ssl.SSLError):
        return "La connexion sécurisée avec le serveur de mises à jour a échoué."
    if isinstance(reason, socket.gaierror):
        return "Le nom du serveur de mises à jour n'a pas pu être trouvé (DNS)."
    if isinstance(reason, (TimeoutError, socket.timeout)):
        return "Le serveur de mises à jour ne répond pas (délai dépassé)."
    if isinstance(reason, ConnectionRefusedError):
        return "La connexion au serveur de mises à jour a été refusée."
    detail = getattr(reason, "strerror", None)
    if isinstance(detail, str) and detail:
        return f"Le serveur de mises à jour est injoignable ({detail})."
    return "Le serveur de mises à jour est injoignable."


def _parse_utc(text: object) -> datetime | None:
    if not isinstance(text, str) or not text:
        return None
    try:
        value = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return None
    if value.tzinfo is None:
        value = value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc)


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def verify_file(path: Path, size: int, sha256: str) -> bool:
    """Vrai si le fichier a exactement la taille et l'empreinte SHA-256 attendues."""
    try:
        return (path.is_file() and path.stat().st_size == size
                and _sha256_file(path) == sha256)
    except OSError:
        return False


def _matches(path: Path, asset: Asset) -> bool:
    return verify_file(path, asset.size, asset.sha256)


class UpdateService:
    """Service sans interface : l'UI appelle ``check`` puis ``download`` dans un fil."""

    def __init__(self, prefs: PrefsLike | None = None, *,
                 manifest_url: str = LATEST_MANIFEST_URL,
                 current_version: str = __version__,
                 target: InstallTarget | None = None,
                 cache_dir: Path | None = None,
                 opener: Callable[[str, Mapping[str, str], float], object] | None = None,
                 allow_loopback: bool = False,
                 now: Callable[[], datetime] | None = None) -> None:
        if prefs is None:
            from azimut.core.prefs import Preferences

            prefs = Preferences.instance()
        self._prefs: PrefsLike = prefs
        self.manifest_url = manifest_url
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

    @property
    def target(self) -> InstallTarget:
        """Installation détectée une fois, puis réutilisée."""
        if self._target is None:
            self._target = detect_install_target()
        return self._target

    @property
    def prefs(self) -> PrefsLike:
        return self._prefs

    def should_check(self) -> bool:
        """True si la vérification automatique est autorisée et due (24 h)."""
        if not bool(self._prefs.get("updates.check", True)):
            return False
        last = _parse_utc(self._prefs.get("updates.last_check", ""))
        if last is None:
            return True
        elapsed = self._now() - last
        return elapsed < timedelta(0) or elapsed >= CHECK_INTERVAL

    def _record_check(self) -> None:
        self._prefs.set("updates.last_check", self._now().replace(microsecond=0).isoformat())

    def _highest_seen(self) -> Version | None:
        value = self._prefs.get("updates.highest_seen", "")
        if not isinstance(value, str) or not value:
            return None
        try:
            return Version(value)
        except InvalidVersion:
            return None

    def _raise_high_water(self, version: Version) -> None:
        """Mémorise la version la plus récente vue pour ne pas rejouer une ancienne release."""
        highest = self._highest_seen()
        if highest is None or version > highest:
            self._prefs.set("updates.highest_seen", str(version))

    def _fetch(self, url: str, limit: int, *, timeout: float = 20.0) -> bytes:
        headers = {
            "User-Agent": USER_AGENT,
            "Accept": "application/octet-stream, application/json;q=0.9, */*;q=0.8",
            "Cache-Control": "no-cache",
        }
        try:
            with self._open(url, headers, timeout) as response:
                data = response.read(limit + 1)
        except UpdateError:
            raise
        except urllib.error.HTTPError as exc:
            log.warning("Mise à jour : %s a répondu HTTP %s", url, exc.code)
            if exc.code in (301, 302, 303, 307, 308):
                raise NetworkError("La redirection de mise à jour a été refusée.") from exc
            if exc.code == 403:
                raise NetworkError("GitHub a refusé la requête de mise à jour (HTTP 403).") from exc
            if exc.code == 404:
                raise NetworkError(
                    "Le serveur de mises à jour ne trouve pas le fichier demandé (HTTP 404).") from exc
            if exc.code == 429:
                raise NetworkError(
                    "Trop de demandes au serveur de mises à jour (HTTP 429). "
                    "Réessayez plus tard.") from exc
            if 500 <= exc.code < 600:
                raise NetworkError(
                    f"Le serveur de mises à jour a renvoyé une erreur (HTTP {exc.code}).") from exc
            raise NetworkError(f"Réponse HTTP {exc.code}.") from exc
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            reason = getattr(exc, "reason", exc)
            log.warning("Mise à jour : %s injoignable (%s: %s)", url,
                        type(reason).__name__, reason)
            raise NetworkError(_network_error_text(exc)) from exc
        if not isinstance(data, bytes):
            raise NetworkError("Réponse de mise à jour illisible.")
        if len(data) > limit:
            raise UpdateError("Réponse de mise à jour trop volumineuse.")
        return data

    def _open(self, url: str, headers: Mapping[str, str], timeout: float):
        if not is_allowed_url(url, allow_loopback=self._allow_loopback):
            raise NetworkError("Adresse de mise à jour refusée.")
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
            raise NetworkError("Redirection de mise à jour refusée.")
        return response

    def _fetch_manifest(self) -> Manifest:
        """Récupère manifeste et signature ; retente une fois en cas de signature invalide."""
        signature_url = self.manifest_url + ".sig"
        last_error: SignatureError | None = None
        for attempt in range(2):
            manifest_bytes = self._fetch(self.manifest_url, MAX_MANIFEST_BYTES)
            signature_bytes = self._fetch(signature_url, MAX_SIGNATURE_BYTES)
            try:
                return parse_manifest(manifest_bytes, signature_bytes)
            except SignatureError as exc:
                last_error = exc
                if attempt:
                    raise
        raise last_error or SignatureError("Signature de mise à jour invalide.")

    def check(self, manual: bool = False) -> CheckResult | None:
        """Cherche une mise à jour. ``manual`` ignore le délai et le refus de vérifier."""
        if not manual and not self.should_check():
            return None
        target = self.target
        if target.is_store:
            self._record_check()
            return None
        manifest = self._fetch_manifest()
        self._record_check()
        if manifest.version <= self._current:
            self._raise_high_water(self._current)
            return None
        highest = self._highest_seen()
        if highest is not None and manifest.version < highest:
            return None
        if not manual and self._prefs.get("updates.skipped_version", "") == manifest.version_text:
            return None
        if manifest.min_client is not None and self._current < manifest.min_client:
            raise ManualUpdateRequired(manifest)
        asset = manifest.asset(target.asset_key)
        url = build_asset_url(manifest.tag, asset.name) if asset is not None else None
        self._raise_high_water(manifest.version)
        return CheckResult(manifest=manifest, target=target, asset=asset, url=url,
                           current_version=self.current_version)

    @staticmethod
    def _lock_handle(handle, *, nonblocking: bool = True) -> None:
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

    @contextmanager
    def _version_lock(self, version_text: str, *,
                      cancel: threading.Event | None = None):
        """Verrou inter-processus borné : deux instances ne mélangent pas leurs ``.part``.

        L'attente est de 5 s maximum et vérifie régulièrement l'annulation : un second
        téléchargement ne peut donc ni écraser le premier ni bloquer le bouton « Annuler ».
        """
        if not isinstance(version_text, str) or not _VERSION_TEXT_RE.fullmatch(version_text):
            raise DownloadError("Version de cache invalide.")
        lock_path = self._cache_root / f".{version_text}.lock"
        try:
            lock_path.parent.mkdir(parents=True, exist_ok=True)
            handle = open(lock_path, "a+b")  # noqa: SIM115 - fermé dans le finally
        except OSError as exc:
            raise DownloadError("Le verrou du cache de mise à jour est inaccessible.") from exc
        deadline = time.monotonic() + 5.0
        while True:
            if cancel is not None and cancel.is_set():
                handle.close()
                raise CancelledError("Téléchargement annulé.")
            try:
                self._lock_handle(handle)
                break
            except ImportError as exc:
                handle.close()
                raise DownloadError("Le verrou du cache de mise à jour est indisponible.") from exc
            except OSError as exc:
                if time.monotonic() >= deadline:
                    handle.close()
                    raise DownloadError(
                        "Un autre téléchargement de cette version est déjà en cours.") from exc
                time.sleep(0.1)
        try:
            yield
        finally:
            with suppress(OSError):
                if sys.platform == "win32":
                    import msvcrt

                    handle.seek(0)
                    msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
                else:
                    import fcntl

                    fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
            handle.close()

    def download_dir(self, manifest: Manifest) -> Path:
        """Dossier de cache d'une version (nom validé, même pour un appelant direct)."""
        version_text = manifest.version_text
        if not isinstance(version_text, str) or not _VERSION_TEXT_RE.fullmatch(version_text):
            raise DownloadError("Version de cache invalide.")
        return self._cache_root / version_text

    def _prune_cache(self, keep: str) -> None:
        """Supprime les anciennes versions après un téléchargement vérifié.

        Un dossier contenant encore un ``.part`` récent est conservé : il sert à reprendre
        un téléchargement interrompu. Passé sept jours, ce ``.part`` est considéré comme
        orphelin et le dossier est supprimé. Seuls les noms de version validés sont touchés.
        """
        try:
            entries = list(self._cache_root.iterdir())
        except OSError:
            return
        for entry in entries:
            if entry.name == keep or not _VERSION_TEXT_RE.fullmatch(entry.name):
                continue
            try:
                if not entry.is_dir() or entry.is_symlink():
                    continue
                has_part = any(child.suffix == ".part" for child in entry.iterdir())
                if has_part and time.time() - entry.stat().st_mtime < 7 * 24 * 60 * 60:
                    continue
            except OSError:
                continue
            shutil.rmtree(entry, ignore_errors=True)

    def download_path(self, result: CheckResult) -> Path:
        """Chemin final du paquet décrit par le résultat."""
        if result.asset is None:
            raise DownloadError("Aucun paquet à télécharger pour cette installation.")
        # Asset est un type public : on revalide le nom ici plutôt que de faire confiance
        # à un appelant qui aurait construit un CheckResult à la main.
        if (not isinstance(result.manifest.version_text, str)
                or not _VERSION_TEXT_RE.fullmatch(result.manifest.version_text)
                or not is_valid_asset_name(result.asset.name)):
            raise DownloadError("Nom de paquet invalide.")
        return self.download_dir(result.manifest) / result.asset.name

    def download(self, result: CheckResult,
                 progress: Callable[[int, int], None] | None = None,
                 cancel: threading.Event | None = None) -> Path:
        """Télécharge et vérifie le paquet, avec reprise et écriture atomique."""
        if result.asset is not None:
            existing = self.download_path(result)
            if _matches(existing, result.asset):
                if progress is not None:
                    progress(result.asset.size, result.asset.size)
                return existing
        with self._version_lock(result.manifest.version_text, cancel=cancel):
            return self._download_locked(result, progress=progress, cancel=cancel)

    def _download_locked(self, result: CheckResult,
                         progress: Callable[[int, int], None] | None = None,
                         cancel: threading.Event | None = None) -> Path:
        asset = result.asset
        if asset is None or result.url is None:
            raise DownloadError("Aucun paquet à télécharger pour cette installation.")
        if not (1 <= asset.size <= MAX_ASSET_BYTES):
            raise DownloadError("Taille de paquet invalide.")
        if not is_valid_asset_name(asset.name):
            raise DownloadError("Nom de paquet invalide.")
        dest_dir = self.download_dir(result.manifest)
        try:
            dest_dir.mkdir(parents=True, exist_ok=True)
        except OSError as exc:
            raise DownloadError("Le dossier de téléchargement est inaccessible.") from exc
        dest = dest_dir / asset.name
        if _matches(dest, asset):
            self._prune_cache(result.manifest.version_text)
            if progress is not None:
                progress(asset.size, asset.size)
            return dest
        if dest.exists():
            try:
                dest.unlink()
            except OSError as exc:
                raise DownloadError("L'ancien téléchargement ne peut pas être remplacé.") from exc
        part = dest.with_name(dest.name + ".part")
        if _matches(part, asset):
            # Un téléchargement précédent est allé au bout sans pouvoir être renommé
            # (arrêt juste avant os.replace) : inutile de refaire tout le réseau.
            try:
                os.replace(part, dest)
            except OSError as exc:
                raise DownloadError(
                    "Le paquet vérifié ne peut pas être installé dans le cache.") from exc
            self._prune_cache(result.manifest.version_text)
            if progress is not None:
                progress(asset.size, asset.size)
            return dest
        try:
            have = part.stat().st_size
        except OSError:
            have = 0
        if have > asset.size:
            part.unlink(missing_ok=True)
            have = 0
        try:
            free = shutil.disk_usage(dest_dir).free
        except OSError:
            free = None
        if free is not None and free < max(0, asset.size - have) + 64 * 1024 * 1024:
            raise DownloadError("Espace disque insuffisant pour télécharger la mise à jour.")
        for attempt in range(2):
            try:
                have = part.stat().st_size if part.is_file() else 0
            except OSError:
                have = 0
            try:
                downloaded = self._download_once(result.url, part, dest, asset, have,
                                                 progress=progress, cancel=cancel)
                self._prune_cache(result.manifest.version_text)
                return downloaded
            except NetworkError:
                if attempt:
                    raise
                # Le premier échec peut être un lien CDN expiré : on retente une fois, en
                # conservant le .part pour reprendre là où le téléchargement s'est arrêté.
        raise DownloadError("Téléchargement impossible.")

    def _download_once(self, url: str, part: Path, dest: Path, asset: Asset, have: int, *,
                       progress: Callable[[int, int], None] | None,
                       cancel: threading.Event | None) -> Path:
        offset = max(0, min(have, asset.size))
        for _restart in range(3):
            if cancel is not None and cancel.is_set():
                raise CancelledError("Téléchargement annulé.")
            headers = {
                "User-Agent": USER_AGENT,
                "Accept": "application/octet-stream",
            }
            if offset:
                headers["Range"] = f"bytes={offset}-"
            try:
                response = self._open(url, headers, 30.0)
            except urllib.error.HTTPError as exc:
                if exc.code == 416 and offset:
                    part.unlink(missing_ok=True)
                    offset = 0
                    continue
                raise NetworkError(f"Réponse HTTP {exc.code} pendant le téléchargement.") from exc
            except (urllib.error.URLError, TimeoutError, OSError) as exc:
                raise NetworkError("Téléchargement interrompu par le réseau.") from exc
            with response:
                status = int(getattr(response, "status", 200) or 200)
                if status == 416 and offset:
                    part.unlink(missing_ok=True)
                    offset = 0
                    continue
                if status not in (200, 206):
                    raise NetworkError(f"Réponse HTTP {status} pendant le téléchargement.")
                if status == 206:
                    value = ""
                    try:
                        value = str(response.headers.get("Content-Range") or "")
                    except Exception:
                        value = ""
                    match = _CONTENT_RANGE_RE.match(value)
                    if match is None or int(match.group(1)) != offset:
                        part.unlink(missing_ok=True)
                        offset = 0
                        continue
                    mode = "ab"
                else:                                   # le serveur ignore Range : on repart de zéro
                    offset = 0
                    mode = "wb"
                try:
                    handle = open(part, mode)           # noqa: SIM115 - fermé explicitement
                except OSError as exc:
                    raise DownloadError("Le fichier de mise à jour ne peut pas être écrit.") from exc
                done = offset
                last_report = 0.0
                try:
                    if progress is not None:
                        progress(done, asset.size)
                    while True:
                        if cancel is not None and cancel.is_set():
                            raise CancelledError("Téléchargement annulé.")
                        try:
                            chunk = response.read(1024 * 1024)
                        except (OSError, TimeoutError) as exc:
                            raise NetworkError("Téléchargement interrompu par le réseau.") from exc
                        if not chunk:
                            break
                        if not isinstance(chunk, bytes):
                            raise DownloadError("Contenu de mise à jour illisible.")
                        if done + len(chunk) > asset.size:
                            raise DownloadError("Le paquet reçu dépasse la taille annoncée.")
                        try:
                            handle.write(chunk)
                        except OSError as exc:
                            raise DownloadError("Le fichier de mise à jour ne peut pas être écrit.") from exc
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
                        raise DownloadError("Le fichier de mise à jour n'a pas pu être finalisé.") from exc
                finally:
                    handle.close()
                try:
                    size = part.stat().st_size
                except OSError as exc:
                    raise DownloadError("Le fichier de mise à jour est introuvable.") from exc
                if size < asset.size:
                    # Le serveur a fermé proprement la connexion avant la fin : on garde
                    # le .part, la reprise Range repartira de cette position.
                    raise NetworkError("Téléchargement incomplet ; reprise en cours.")
                if size > asset.size:
                    part.unlink(missing_ok=True)
                    raise DownloadError("Le paquet téléchargé n'a pas la taille annoncée.")
                try:
                    digest = _sha256_file(part)
                except OSError as exc:
                    part.unlink(missing_ok=True)
                    raise DownloadError("Le paquet téléchargé ne peut pas être relu.") from exc
                if digest != asset.sha256:
                    part.unlink(missing_ok=True)
                    raise DownloadError("L'empreinte SHA-256 du paquet ne correspond pas.")
                try:
                    os.replace(part, dest)
                except OSError as exc:
                    raise DownloadError("Le paquet vérifié ne peut pas être installé dans le cache.") from exc
                if progress is not None:
                    progress(asset.size, asset.size)
                return dest
        raise DownloadError("Le téléchargement n'a pas pu reprendre.")

    def mark_skipped(self, version_text: str) -> None:
        """Ignore cette version pour les vérifications automatiques suivantes."""
        if isinstance(version_text, str) and _VERSION_TEXT_RE.fullmatch(version_text):
            self._prefs.set("updates.skipped_version", version_text)
