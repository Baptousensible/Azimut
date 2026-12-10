"""Manifeste de mise à jour : validation stricte et vérification de signature Ed25519.

Le manifeste ne contient aucune URL de téléchargement : le nom du fichier et le tag de
release sont validés, puis l'URL est reconstruite sur ``github.com``. Une signature
détachée (``update.json.sig``) couvre les octets exacts du manifeste ; sans elle, aucun
champ n'est lu.
"""
from __future__ import annotations

import base64
import binascii
import json
import re
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Mapping
from urllib.parse import quote, urlparse

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey
from packaging.version import InvalidVersion, Version

from azimut.core.updates.keys import PUBLIC_KEYS

MANIFEST_SCHEMA = 1
MAX_MANIFEST_BYTES = 64 * 1024
MAX_SIGNATURE_BYTES = 4 * 1024
MAX_ASSET_BYTES = 2 * 1024 ** 3
REPOSITORY = "Baptousensible/Azimut"
RELEASES_URL = f"https://github.com/{REPOSITORY}/releases"
NOTES_URL_PREFIX = f"{RELEASES_URL}/tag/"
ASSET_URL_PREFIX = f"https://github.com/{REPOSITORY}/releases/download/"

_VERSION_RE = re.compile(r"^\d+\.\d+\.\d+(?:-[0-9A-Za-z][0-9A-Za-z.-]*)?$")
_TAG_RE = re.compile(r"^v\d+\.\d+\.\d+(?:-[0-9A-Za-z][0-9A-Za-z.-]*)?$")
_KEY_ID_RE = re.compile(r"^[0-9a-f]{8,64}$")
_ASSET_KEY_RE = re.compile(r"^[a-z0-9][a-z0-9-]{0,63}$")
_ASSET_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")
_SHA256_RE = re.compile(r"^[0-9a-f]{64}$")


def is_valid_asset_name(name: object) -> bool:
    """Vrai si le nom peut servir de nom de fichier publié (aucun séparateur de chemin)."""
    return isinstance(name, str) and bool(_ASSET_NAME_RE.fullmatch(name))


class UpdateError(Exception):
    """Erreur de mise à jour destinée à l'utilisateur (message déjà sans secret)."""


class SignatureError(UpdateError):
    """Signature absente, inconnue ou invalide : le manifeste est refusé."""


class ManifestError(UpdateError):
    """Manifeste signé mais mal formé ou hors du format attendu."""


@dataclass(frozen=True)
class Asset:
    """Fichier publié pour une plateforme, tel que décrit par le manifeste."""

    name: str
    size: int
    sha256: str


@dataclass(frozen=True)
class Manifest:
    """Manifeste vérifié et validé."""

    schema: int
    version: Version
    version_text: str
    tag: str
    published_at: str
    notes_url: str
    assets: Mapping[str, Asset]
    min_client: Version | None = None

    def asset(self, key: str | None) -> Asset | None:
        """Asset correspondant à une clé de plateforme, ou None s'il n'est pas publié."""
        return self.assets.get(key) if key else None


def key_id_for(public_b64: str) -> str:
    """Identifiant stable d'une clé publique (même calcul que le script de génération)."""
    import hashlib

    return hashlib.sha256(base64.b64decode(public_b64)).hexdigest()[:16]


def verify_signature(manifest_bytes: bytes, signature_bytes: bytes) -> str:
    """Vérifie la signature détachée et retourne l'identifiant de clé utilisé.

    Lève :class:`SignatureError` pour tout problème, sans jamais exposer de contenu
    potentiellement hostile dans le message.
    """
    if not isinstance(manifest_bytes, bytes) or not isinstance(signature_bytes, bytes):
        raise SignatureError("Signature de mise à jour invalide.")
    if not manifest_bytes or len(manifest_bytes) > MAX_MANIFEST_BYTES:
        raise SignatureError("Taille de manifeste invalide.")
    if not signature_bytes or len(signature_bytes) > MAX_SIGNATURE_BYTES:
        raise SignatureError("Taille de signature invalide.")
    try:
        payload = json.loads(signature_bytes.decode("utf-8"))
    except (UnicodeDecodeError, ValueError, RecursionError) as exc:
        # Signature non fiable (fichier servi par le réseau) : jamais de RecursionError non gérée.
        raise SignatureError("Signature de mise à jour illisible.") from exc
    if not isinstance(payload, dict):
        raise SignatureError("Signature de mise à jour illisible.")
    key_id = payload.get("key_id")
    signature_b64 = payload.get("signature")
    if not isinstance(key_id, str) or not _KEY_ID_RE.fullmatch(key_id):
        raise SignatureError("Identifiant de clé invalide.")
    if not isinstance(signature_b64, str):
        raise SignatureError("Signature de mise à jour illisible.")
    public_b64 = PUBLIC_KEYS.get(key_id)
    if public_b64 is None:
        raise SignatureError("Cette mise à jour a été signée par une clé inconnue.")
    try:
        signature = base64.b64decode(signature_b64, validate=True)
        public_raw = base64.b64decode(public_b64, validate=True)
    except (binascii.Error, ValueError, TypeError) as exc:
        raise SignatureError("Signature de mise à jour illisible.") from exc
    if len(signature) != 64 or len(public_raw) != 32:
        raise SignatureError("Signature de mise à jour invalide.")
    try:
        Ed25519PublicKey.from_public_bytes(public_raw).verify(signature, manifest_bytes)
    except (InvalidSignature, ValueError, TypeError) as exc:
        raise SignatureError("La signature de la mise à jour ne correspond pas au manifeste.") from exc
    return key_id


def _require_str(data: Mapping[str, Any], key: str, *, max_length: int = 500) -> str:
    value = data.get(key)
    if not isinstance(value, str) or not value or len(value) > max_length:
        raise ManifestError(f"Champ « {key} » invalide.")
    return value


def _parse_version(text: str, field: str) -> tuple[str, Version]:
    if not _VERSION_RE.fullmatch(text):
        raise ManifestError(f"Version invalide dans « {field} ».")
    try:
        return text, Version(text)
    except InvalidVersion as exc:
        raise ManifestError(f"Version invalide dans « {field} ».") from exc


def _parse_published_at(value: object) -> str:
    if value is None or value == "":
        return ""
    if not isinstance(value, str) or len(value) > 64:
        raise ManifestError("Date de publication invalide.")
    candidate = value.replace("Z", "+00:00")
    try:
        parsed = datetime.fromisoformat(candidate)
    except ValueError as exc:
        raise ManifestError("Date de publication invalide.") from exc
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return value


def _parse_notes_url(value: object, tag: str) -> str:
    if not isinstance(value, str) or len(value) > 500:
        raise ManifestError("Adresse des notes de version invalide.")
    expected = NOTES_URL_PREFIX + tag
    if value != expected:
        raise ManifestError("Adresse des notes de version hors du dépôt officiel.")
    parsed = urlparse(value)
    if parsed.scheme != "https" or parsed.username or parsed.password or parsed.port not in (None, 443):
        raise ManifestError("Adresse des notes de version invalide.")
    if parsed.netloc.lower() != "github.com":
        raise ManifestError("Adresse des notes de version hors du dépôt officiel.")
    return value


def _parse_assets(value: object) -> dict[str, Asset]:
    if not isinstance(value, dict) or not value:
        raise ManifestError("Aucun fichier publié dans le manifeste.")
    assets: dict[str, Asset] = {}
    names: set[str] = set()
    for key, raw in value.items():
        if not isinstance(key, str) or not _ASSET_KEY_RE.fullmatch(key):
            raise ManifestError("Identifiant de fichier invalide.")
        if not isinstance(raw, dict):
            raise ManifestError(f"Description du fichier « {key} » invalide.")
        name = raw.get("name")
        size = raw.get("size")
        digest = raw.get("sha256")
        if not is_valid_asset_name(name):
            raise ManifestError(f"Nom de fichier invalide pour « {key} ».")
        if name in names:
            raise ManifestError("Deux fichiers publiés portent le même nom.")
        if not isinstance(size, int) or isinstance(size, bool) or not 1 <= size <= MAX_ASSET_BYTES:
            raise ManifestError(f"Taille de fichier invalide pour « {key} ».")
        if not isinstance(digest, str) or not _SHA256_RE.fullmatch(digest):
            raise ManifestError(f"Empreinte SHA-256 invalide pour « {key} ».")
        names.add(name)
        assets[key] = Asset(name=name, size=size, sha256=digest)
    return assets


def parse_manifest(manifest_bytes: bytes, signature_bytes: bytes) -> Manifest:
    """Vérifie la signature puis valide tous les champs utilisés par l'application."""
    verify_signature(manifest_bytes, signature_bytes)
    try:
        data = json.loads(manifest_bytes.decode("utf-8"))
    except (UnicodeDecodeError, ValueError, RecursionError) as exc:
        raise ManifestError("Manifeste de mise à jour illisible.") from exc
    if not isinstance(data, dict):
        raise ManifestError("Manifeste de mise à jour illisible.")
    schema = data.get("schema")
    if not isinstance(schema, int) or isinstance(schema, bool) or schema != MANIFEST_SCHEMA:
        raise ManifestError("Version de manifeste non prise en charge.")
    version_text = _require_str(data, "version", max_length=64)
    version_text, version = _parse_version(version_text, "version")
    tag = _require_str(data, "tag", max_length=80)
    if not _TAG_RE.fullmatch(tag) or tag != f"v{version_text}":
        raise ManifestError("Le tag de release ne correspond pas à la version.")
    notes_url = _parse_notes_url(data.get("notes_url"), tag)
    published_at = _parse_published_at(data.get("published_at"))
    assets = _parse_assets(data.get("assets"))
    min_client_text = data.get("min_client")
    min_client: Version | None = None
    if min_client_text not in (None, ""):
        if not isinstance(min_client_text, str):
            raise ManifestError("Version client minimale invalide.")
        _, min_client = _parse_version(min_client_text, "min_client")
    return Manifest(
        schema=schema,
        version=version,
        version_text=version_text,
        tag=tag,
        published_at=published_at,
        notes_url=notes_url,
        assets=assets,
        min_client=min_client,
    )


def build_asset_url(tag: str, name: str) -> str:
    """URL de téléchargement reconstruite, jamais lue depuis le manifeste."""
    if not isinstance(tag, str) or not _TAG_RE.fullmatch(tag):
        raise ManifestError("Tag de release invalide.")
    if not is_valid_asset_name(name):
        raise ManifestError("Nom de fichier invalide.")
    return f"{ASSET_URL_PREFIX}{quote(tag, safe='')}/{quote(name, safe='')}"
