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
from datetime import datetime
from typing import Any, Mapping
from urllib.parse import quote, urlparse

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey
from packaging.version import InvalidVersion, Version

from azimut.core.updates.keys import PUBLIC_KEYS

MANIFEST_SCHEMA = 1
MAX_MANIFEST_BYTES = 64 * 1024
MAX_SIGNATURE_BYTES = 4 * 1024
MAX_SIGNATURES = 4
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

# Nom exact attendu pour chaque plateforme publiée. Le manifeste est signé, mais lier
# le nom à la clé et à la version empêche une erreur de publication de livrer le paquet
# d'une autre plateforme. Garder ce tableau aligné avec packaging/make_update_manifest.py.
ASSET_SUFFIXES: dict[str, str] = {
    "windows-x64-installer": "windows-x64-setup.exe",
    "windows-x64-portable": "windows-x64-portable.zip",
    "windows-arm64-installer": "windows-arm64-setup.exe",
    "windows-arm64-portable": "windows-arm64-portable.zip",
    "macos-arm64-dmg": "macos-arm64.dmg",
    "macos-x64-dmg": "macos-x64.dmg",
    "linux-x64-appimage": "linux-x86_64.AppImage",
    "linux-x64-deb": "linux-x86_64.deb",
    "linux-x64-rpm": "linux-x86_64.rpm",
    "linux-x64-tar": "linux-x86_64.tar.gz",
}
_WINDOWS_RESERVED_NAMES = frozenset({
    "CON", "PRN", "AUX", "NUL",
    *(f"COM{index}" for index in range(1, 10)),
    *(f"LPT{index}" for index in range(1, 10)),
})


def is_valid_asset_name(name: object) -> bool:
    """Vrai si le nom peut servir de nom de fichier publié (aucun séparateur de chemin).

    Les noms réservés de Windows (``CON``, ``NUL``, ``COM1``…) et les points finaux sont
    refusés : Windows les interprète comme un périphérique ou les tronque, ce qui peut
    créer une collision ou écrire hors du fichier attendu.
    """
    if not isinstance(name, str) or not _ASSET_NAME_RE.fullmatch(name):
        return False
    if name.endswith("."):
        return False
    stem = name.split(".", 1)[0].upper()
    return stem not in _WINDOWS_RESERVED_NAMES


class UpdateError(Exception):
    """Erreur de mise à jour destinée à l'utilisateur (message déjà sans secret).

    ``code`` est un identifiant stable que l'interface traduit ; ``params`` contient
    les valeurs à insérer dans le texte (champ, clé, code HTTP…). Le message français
    reste le repli pour la ligne de commande et les journaux.
    """

    def __init__(self, message: str = "", *, code: str = "update_error",
                 params: Mapping[str, object] | None = None) -> None:
        super().__init__(message)
        self.code = code
        self.params = dict(params or {})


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


def _signature_entries(payload: Mapping[str, Any]) -> list[tuple[str, str]]:
    """Entrées (key_id, signature) d'une signature simple ou d'une rotation de clé.

    Le format historique ``{"key_id": ..., "signature": ...}`` reste à la racine : les
    clients ≤ 0.3.3 lisent ces deux champs et ignorent les champs inconnus. Pendant une
    rotation, les signatures des autres clés sont ajoutées dans ``signatures`` (4 au
    total, racine comprise). Une enveloppe ``{"signatures": [...]}`` seule reste
    acceptée pour compatibilité.
    """
    if "signatures" in payload:
        raw_entries = payload.get("signatures")
        if not isinstance(raw_entries, list) or not 1 <= len(raw_entries) <= MAX_SIGNATURES:
            raise SignatureError("Signature de mise à jour illisible.", code="signature_unreadable")
        entries: list[Any] = list(raw_entries)
        if "key_id" in payload or "signature" in payload:
            entries.insert(0, {"key_id": payload.get("key_id"),
                               "signature": payload.get("signature")})
            if len(entries) > MAX_SIGNATURES:
                raise SignatureError("Signature de mise à jour illisible.",
                                     code="signature_unreadable")
    else:
        entries = [payload]
    result: list[tuple[str, str]] = []
    seen: set[str] = set()
    for entry in entries:
        if not isinstance(entry, dict):
            raise SignatureError("Signature de mise à jour illisible.", code="signature_unreadable")
        key_id = entry.get("key_id")
        signature_b64 = entry.get("signature")
        if not isinstance(key_id, str) or not _KEY_ID_RE.fullmatch(key_id):
            raise SignatureError("Identifiant de clé invalide.", code="signature_key_id_invalid")
        if not isinstance(signature_b64, str) or not signature_b64:
            raise SignatureError("Signature de mise à jour illisible.", code="signature_unreadable")
        if key_id in seen:
            raise SignatureError("Signature de mise à jour illisible.", code="signature_unreadable")
        seen.add(key_id)
        result.append((key_id, signature_b64))
    return result


def verify_signature(manifest_bytes: bytes, signature_bytes: bytes) -> str:
    """Vérifie la signature détachée et retourne l'identifiant de clé utilisé.

    Plusieurs signatures sont acceptées si au moins une signature d'une clé connue est
    valide ; une clé inconnue est ignorée pour qu'un client ancien continue de vérifier
    la signature qu'il connaît pendant une rotation. Lève :class:`SignatureError` pour
    tout problème, sans jamais exposer de contenu potentiellement hostile dans le message.
    """
    if not isinstance(manifest_bytes, bytes) or not isinstance(signature_bytes, bytes):
        raise SignatureError("Signature de mise à jour invalide.", code="signature_invalid")
    if not manifest_bytes or len(manifest_bytes) > MAX_MANIFEST_BYTES:
        raise SignatureError("Taille de manifeste invalide.", code="manifest_size_invalid")
    if not signature_bytes or len(signature_bytes) > MAX_SIGNATURE_BYTES:
        raise SignatureError("Taille de signature invalide.", code="signature_size_invalid")
    try:
        payload = json.loads(signature_bytes.decode("utf-8"))
    except (UnicodeDecodeError, ValueError, RecursionError) as exc:
        # Signature non fiable (fichier servi par le réseau) : jamais de RecursionError non gérée.
        raise SignatureError("Signature de mise à jour illisible.", code="signature_unreadable") from exc
    if not isinstance(payload, dict):
        raise SignatureError("Signature de mise à jour illisible.", code="signature_unreadable")
    entries = _signature_entries(payload)
    unknown_key = False
    mismatch: SignatureError | None = None
    unreadable: SignatureError | None = None
    invalid: SignatureError | None = None
    for key_id, signature_b64 in entries:
        public_b64 = PUBLIC_KEYS.get(key_id)
        if public_b64 is None:
            unknown_key = True
            continue
        try:
            signature = base64.b64decode(signature_b64, validate=True)
            public_raw = base64.b64decode(public_b64, validate=True)
        except (binascii.Error, ValueError, TypeError) as exc:
            # Une entrée connue mais malformée ne doit pas bloquer une autre signature
            # valide pendant une rotation : on garde l'erreur pour la fin.
            unreadable = SignatureError("Signature de mise à jour illisible.",
                                        code="signature_unreadable")
            unreadable.__cause__ = exc
            continue
        if len(signature) != 64 or len(public_raw) != 32:
            invalid = SignatureError("Signature de mise à jour invalide.",
                                     code="signature_invalid")
            continue
        try:
            Ed25519PublicKey.from_public_bytes(public_raw).verify(signature, manifest_bytes)
            return key_id
        except (InvalidSignature, ValueError, TypeError) as exc:
            mismatch = SignatureError(
                "La signature de la mise à jour ne correspond pas au manifeste.",
                code="signature_mismatch")
            mismatch.__cause__ = exc
    if mismatch is not None:
        raise mismatch
    if unreadable is not None:
        raise unreadable
    if invalid is not None:
        raise invalid
    if unknown_key:
        raise SignatureError("Cette mise à jour a été signée par une clé inconnue.",
                             code="signature_unknown_key")
    raise SignatureError("Signature de mise à jour invalide.", code="signature_invalid")


def _require_str(data: Mapping[str, Any], key: str, *, max_length: int = 500) -> str:
    value = data.get(key)
    if not isinstance(value, str) or not value or len(value) > max_length:
        raise ManifestError(f"Champ « {key} » invalide.", code="manifest_field_invalid",
                            params={"field": key})
    return value


def _parse_version(text: str, field: str) -> tuple[str, Version]:
    if not _VERSION_RE.fullmatch(text):
        raise ManifestError(f"Version invalide dans « {field} ».",
                            code="manifest_version_invalid", params={"field": field})
    try:
        return text, Version(text)
    except InvalidVersion as exc:
        raise ManifestError(f"Version invalide dans « {field} ».",
                            code="manifest_version_invalid", params={"field": field}) from exc


def _parse_published_at(value: object) -> str:
    if not isinstance(value, str) or not value or len(value) > 64:
        raise ManifestError("Date de publication invalide.", code="manifest_published_invalid")
    candidate = value.replace("Z", "+00:00")
    try:
        parsed = datetime.fromisoformat(candidate)
    except ValueError as exc:
        raise ManifestError("Date de publication invalide.", code="manifest_published_invalid") from exc
    if parsed.tzinfo is None:
        raise ManifestError("Date de publication invalide.", code="manifest_published_invalid")
    return value


def _parse_notes_url(value: object, tag: str) -> str:
    if not isinstance(value, str) or len(value) > 500:
        raise ManifestError("Adresse des notes de version invalide.", code="manifest_notes_url_invalid")
    expected = NOTES_URL_PREFIX + tag
    if value != expected:
        raise ManifestError("Adresse des notes de version hors du dépôt officiel.",
                            code="manifest_notes_url_foreign")
    parsed = urlparse(value)
    if parsed.scheme != "https" or parsed.username or parsed.password or parsed.port not in (None, 443):
        raise ManifestError("Adresse des notes de version invalide.", code="manifest_notes_url_invalid")
    if parsed.netloc.lower() != "github.com":
        raise ManifestError("Adresse des notes de version hors du dépôt officiel.",
                            code="manifest_notes_url_foreign")
    return value


def _parse_assets(value: object, version_text: str) -> dict[str, Asset]:
    if not isinstance(value, dict) or not value:
        raise ManifestError("Aucun fichier publié dans le manifeste.", code="manifest_no_assets")
    assets: dict[str, Asset] = {}
    names: set[str] = set()
    for key, raw in value.items():
        if not isinstance(key, str) or not _ASSET_KEY_RE.fullmatch(key):
            raise ManifestError("Identifiant de fichier invalide.", code="manifest_asset_key_invalid")
        if not isinstance(raw, dict):
            raise ManifestError(f"Description du fichier « {key} » invalide.",
                                code="manifest_asset_invalid", params={"key": key})
        name = raw.get("name")
        size = raw.get("size")
        digest = raw.get("sha256")
        if not is_valid_asset_name(name):
            raise ManifestError(f"Nom de fichier invalide pour « {key} ».",
                                code="manifest_asset_name_invalid", params={"key": key})
        folded = name.casefold()
        if folded in names:
            raise ManifestError("Deux fichiers publiés portent le même nom.",
                                code="manifest_asset_duplicate")
        suffix = ASSET_SUFFIXES.get(key)
        if suffix is not None and name != f"Azimut-{version_text}-{suffix}":
            raise ManifestError(
                f"Le nom du fichier « {key} » ne correspond pas à la version publiée.",
                code="manifest_asset_name_mismatch", params={"key": key})
        if not isinstance(size, int) or isinstance(size, bool) or not 1 <= size <= MAX_ASSET_BYTES:
            raise ManifestError(f"Taille de fichier invalide pour « {key} ».",
                                code="manifest_asset_size_invalid", params={"key": key})
        if not isinstance(digest, str) or not _SHA256_RE.fullmatch(digest):
            raise ManifestError(f"Empreinte SHA-256 invalide pour « {key} ».",
                                code="manifest_asset_hash_invalid", params={"key": key})
        names.add(folded)
        assets[key] = Asset(name=name, size=size, sha256=digest)
    return assets


def parse_manifest(manifest_bytes: bytes, signature_bytes: bytes) -> Manifest:
    """Vérifie la signature puis valide tous les champs utilisés par l'application."""
    verify_signature(manifest_bytes, signature_bytes)
    try:
        data = json.loads(manifest_bytes.decode("utf-8"))
    except (UnicodeDecodeError, ValueError, RecursionError) as exc:
        raise ManifestError("Manifeste de mise à jour illisible.", code="manifest_unreadable") from exc
    if not isinstance(data, dict):
        raise ManifestError("Manifeste de mise à jour illisible.", code="manifest_unreadable")
    schema = data.get("schema")
    if not isinstance(schema, int) or isinstance(schema, bool) or schema != MANIFEST_SCHEMA:
        raise ManifestError("Version de manifeste non prise en charge.", code="manifest_schema_unsupported")
    version_text = _require_str(data, "version", max_length=64)
    version_text, version = _parse_version(version_text, "version")
    tag = _require_str(data, "tag", max_length=80)
    if not _TAG_RE.fullmatch(tag) or tag != f"v{version_text}":
        raise ManifestError("Le tag de release ne correspond pas à la version.",
                            code="manifest_tag_mismatch")
    notes_url = _parse_notes_url(data.get("notes_url"), tag)
    published_at = _parse_published_at(data.get("published_at"))
    assets = _parse_assets(data.get("assets"), version_text)
    min_client_text = data.get("min_client")
    min_client: Version | None = None
    if min_client_text not in (None, ""):
        if not isinstance(min_client_text, str):
            raise ManifestError("Version client minimale invalide.", code="manifest_min_client_invalid")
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


def is_valid_tag(tag: object) -> bool:
    """Vrai si le tag est un ``v<version>`` valide pour une release Azimut."""
    return isinstance(tag, str) and len(tag) <= 80 and bool(_TAG_RE.fullmatch(tag))


def build_asset_url(tag: str, name: str) -> str:
    """URL de téléchargement reconstruite, jamais lue depuis le manifeste."""
    if not is_valid_tag(tag):
        raise ManifestError("Tag de release invalide.", code="manifest_tag_invalid")
    if not is_valid_asset_name(name):
        raise ManifestError("Nom de fichier invalide.", code="manifest_asset_name_invalid_generic")
    return f"{ASSET_URL_PREFIX}{quote(tag, safe='')}/{quote(name, safe='')}"


def build_manifest_url(tag: str) -> str:
    """URL reconstruite du manifeste d'une release précise, jamais lue du réseau."""
    if not is_valid_tag(tag):
        raise ManifestError("Tag de release invalide.", code="manifest_tag_invalid")
    return f"{ASSET_URL_PREFIX}{quote(tag, safe='')}/update.json"
