"""Catalogue signé de fraîcheur pour les mises à jour.

Le manifeste de release reste la source des fichiers et des empreintes. Le catalogue ajoute une preuve de fraîcheur : il est signé avec la même clé Ed25519, contient la date
de génération, une durée de validité bornée à 24 h et le SHA-256 exact du manifeste.
Il est obligatoire et vérifié fail-closed : absent, périmé ou daté du futur, il bloque la
vérification au lieu de se replier sur le flux public non signé. Une tâche planifiée le
re-signe toutes les douze heures sur la branche ``update-catalog-data`` ; les releases
restent immuables.

"""
from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Mapping

from packaging.version import InvalidVersion, Version

from azimut.core.updates.manifest import (
    REPOSITORY,
    ManifestError,
    UpdateError,
    verify_signature,
)

CATALOG_SCHEMA = 1
# Le catalogue doit être re-signé toutes les moins de 24 h. Les releases publiées étant
# immuables, il est servi depuis une branche dédiée, mise à jour par la tâche planifiée.
CATALOG_BRANCH = "update-catalog-data"
LATEST_CATALOG_URL = (
    f"https://raw.githubusercontent.com/{REPOSITORY}/{CATALOG_BRANCH}/update-catalog.json"
)
MAX_CATALOG_BYTES = 16 * 1024
MAX_CATALOG_AGE = timedelta(hours=24)
MAX_CATALOG_FUTURE_SKEW = timedelta(minutes=5)
_VERSION_RE = re.compile(r"^\d+\.\d+\.\d+(?:-[0-9A-Za-z][0-9A-Za-z.-]*)?$")
_SHA256_RE = re.compile(r"^[0-9a-f]{64}$")


@dataclass(frozen=True)
class Catalog:
    """Catalogue vérifié et encore frais."""

    schema: int
    generated_at: str
    max_age_seconds: int
    repository: str
    manifest_url: str
    manifest_sha256: str
    version: str
    tag: str


def _require_str(data: Mapping[str, object], key: str, *, max_length: int) -> str:
    value = data.get(key)
    if not isinstance(value, str) or not value or len(value) > max_length:
        raise ManifestError(f"Champ de catalogue « {key} » invalide.",
                            code="catalog_field_invalid", params={"field": key})
    return value


def _parse_utc(value: str, *, field: str) -> datetime:
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError as exc:
        raise ManifestError(f"Date de catalogue invalide : {field}.",
                            code="catalog_date_invalid", params={"field": field}) from exc
    if parsed.tzinfo is None:
        raise ManifestError(f"Date de catalogue sans fuseau : {field}.",
                            code="catalog_date_invalid", params={"field": field})
    try:
        return parsed.astimezone(timezone.utc)
    except (ValueError, OverflowError) as exc:
        raise ManifestError(f"Date de catalogue invalide : {field}.",
                            code="catalog_date_invalid", params={"field": field}) from exc


def parse_catalog(catalog_bytes: bytes, signature_bytes: bytes, *,
                  now: datetime, expected_manifest_url: str,
                  expected_repository: str = REPOSITORY,
                  max_age: timedelta = MAX_CATALOG_AGE,
                  require_fresh: bool = True) -> Catalog:
    """Vérifie la signature, le schéma, le dépôt, le manifeste lié et la fraîcheur.

    Par défaut (``require_fresh=True``), la date du catalogue doit être fraîche (ni trop
    ancienne ni dans le futur) : le client ne se replie plus sur le flux GitHub non signé.
    ``require_fresh=False`` ne sert qu'à un contrôle de liaison explicite hors vérification.
    """
    if not isinstance(catalog_bytes, bytes):
        raise ManifestError("Catalogue de mise à jour illisible.", code="catalog_unreadable")
    if not catalog_bytes or len(catalog_bytes) > MAX_CATALOG_BYTES:
        raise ManifestError("Taille de catalogue invalide.", code="catalog_size_invalid")
    # La signature est vérifiée avant toute lecture JSON.
    verify_signature(catalog_bytes, signature_bytes)
    try:
        data = json.loads(catalog_bytes.decode("utf-8"))
    except (UnicodeDecodeError, ValueError, RecursionError) as exc:
        raise ManifestError("Catalogue de mise à jour illisible.",
                            code="catalog_unreadable") from exc
    if not isinstance(data, dict):
        raise ManifestError("Catalogue de mise à jour illisible.", code="catalog_unreadable")
    schema = data.get("schema")
    if not isinstance(schema, int) or isinstance(schema, bool) or schema != CATALOG_SCHEMA:
        raise ManifestError("Version de catalogue non prise en charge.",
                            code="catalog_schema_unsupported")
    generated_at = _require_str(data, "generated_at", max_length=64)
    generated_dt = _parse_utc(generated_at, field="generated_at")
    max_age_seconds = data.get("max_age_seconds")
    if (not isinstance(max_age_seconds, int) or isinstance(max_age_seconds, bool)
            or not 60 <= max_age_seconds <= int(MAX_CATALOG_AGE.total_seconds())):
        raise ManifestError("Durée de validité du catalogue invalide.",
                            code="catalog_max_age_invalid")
    repository = _require_str(data, "repository", max_length=200)
    if repository != expected_repository:
        raise ManifestError("Catalogue de mise à jour hors du dépôt officiel.",
                            code="catalog_repository_mismatch")
    manifest_url = _require_str(data, "manifest_url", max_length=500)
    if manifest_url != expected_manifest_url:
        raise ManifestError("Catalogue de mise à jour lié à un autre manifeste.",
                            code="catalog_manifest_url_mismatch")
    manifest_sha256 = _require_str(data, "manifest_sha256", max_length=64)
    if not _SHA256_RE.fullmatch(manifest_sha256):
        raise ManifestError("Empreinte de manifeste invalide dans le catalogue.",
                            code="catalog_manifest_hash_invalid")
    version = _require_str(data, "version", max_length=64)
    tag = _require_str(data, "tag", max_length=80)
    if not _VERSION_RE.fullmatch(version):
        raise ManifestError("Version de catalogue invalide.", code="catalog_version_invalid")
    try:
        Version(version)
    except InvalidVersion as exc:
        raise ManifestError("Version de catalogue invalide.",
                            code="catalog_version_invalid") from exc
    if tag != f"v{version}":
        raise ManifestError("Le tag du catalogue ne correspond pas à sa version.",
                            code="catalog_tag_mismatch")
    if require_fresh:
        now_utc = now if now.tzinfo is not None else now.replace(tzinfo=timezone.utc)
        now_utc = now_utc.astimezone(timezone.utc)
        if generated_dt > now_utc + MAX_CATALOG_FUTURE_SKEW:
            raise UpdateError("Le catalogue de mise à jour est daté dans le futur.",
                              code="catalog_future")
        allowed_age = min(timedelta(seconds=max_age_seconds), max_age)
        if now_utc - generated_dt > allowed_age:
            raise UpdateError("Le catalogue de mise à jour est trop ancien.",
                              code="catalog_stale")
    return Catalog(
        schema=schema,
        generated_at=generated_at,
        max_age_seconds=max_age_seconds,
        repository=repository,
        manifest_url=manifest_url,
        manifest_sha256=manifest_sha256,
        version=version,
        tag=tag,
    )


def verify_catalog_manifest(catalog: Catalog, manifest_bytes: bytes) -> None:
    """Vérifie que les octets du manifeste correspondent à l'empreinte du catalogue."""
    if not isinstance(manifest_bytes, bytes):
        raise ManifestError("Manifeste de mise à jour illisible.",
                            code="catalog_manifest_mismatch")
    digest = hashlib.sha256(manifest_bytes).hexdigest()
    if digest != catalog.manifest_sha256:
        raise ManifestError("Le manifeste ne correspond pas au catalogue signé.",
                            code="catalog_manifest_mismatch")


def build_catalog(manifest_bytes: bytes, manifest: dict[str, object], *,
                  generated_at: str, max_age_seconds: int = 86400,
                  manifest_url: str,
                  repository: str = REPOSITORY) -> dict[str, object]:
    """Construit le dictionnaire du catalogue à partir d'un manifeste déjà validé."""
    version = manifest.get("version")
    tag = manifest.get("tag")
    if not isinstance(version, str) or not _VERSION_RE.fullmatch(version):
        raise ManifestError("Version de manifeste invalide.", code="manifest_version_invalid",
                            params={"field": "version"})
    if not isinstance(tag, str) or tag != f"v{version}":
        raise ManifestError("Tag de manifeste invalide.", code="manifest_tag_mismatch")
    if not isinstance(max_age_seconds, int) or isinstance(max_age_seconds, bool) \
            or not 60 <= max_age_seconds <= int(MAX_CATALOG_AGE.total_seconds()):
        raise ManifestError("Durée de validité du catalogue invalide.",
                            code="catalog_max_age_invalid")
    if not isinstance(manifest_bytes, bytes):
        raise ManifestError("Manifeste de mise à jour illisible.",
                            code="catalog_unreadable")
    parsed = _parse_utc(generated_at, field="generated_at")
    generated = parsed.replace(microsecond=0).isoformat().replace("+00:00", "Z")
    return {
        "schema": CATALOG_SCHEMA,
        "repository": repository,
        "generated_at": generated,
        "max_age_seconds": max_age_seconds,
        "manifest_url": manifest_url,
        "manifest_sha256": hashlib.sha256(manifest_bytes).hexdigest(),
        "version": version,
        "tag": tag,
    }
