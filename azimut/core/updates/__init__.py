"""Mises à jour d'Azimut : manifeste signé, téléchargement vérifié, handoff natif.

Le cœur ne dépend pas de Qt et n'exécute jamais un fichier téléchargé : l'interface
demande confirmation, ouvre l'installeur natif ou le dossier, et laisse le système
appliquer le paquet.
"""
from __future__ import annotations

from .install import InstallKind, InstallTarget, detect_install_target, mark_downloaded
from .manifest import (
    RELEASES_URL,
    Asset,
    Manifest,
    ManifestError,
    SignatureError,
    UpdateError,
    build_asset_url,
    is_valid_asset_name,
    parse_manifest,
    verify_signature,
)
from .service import (
    CHECK_INTERVAL,
    LATEST_MANIFEST_URL,
    CancelledError,
    CheckResult,
    DownloadError,
    ManualUpdateRequired,
    NetworkError,
    UpdateService,
    is_allowed_url,
    verify_file,
)

__all__ = [
    "Asset",
    "CHECK_INTERVAL",
    "CancelledError",
    "CheckResult",
    "DownloadError",
    "InstallKind",
    "InstallTarget",
    "LATEST_MANIFEST_URL",
    "Manifest",
    "ManifestError",
    "ManualUpdateRequired",
    "NetworkError",
    "RELEASES_URL",
    "SignatureError",
    "UpdateError",
    "UpdateService",
    "build_asset_url",
    "detect_install_target",
    "is_allowed_url",
    "is_valid_asset_name",
    "mark_downloaded",
    "parse_manifest",
    "verify_file",
    "verify_signature",
]
