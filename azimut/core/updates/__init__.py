"""Mises à jour d'Azimut : manifeste signé, téléchargement vérifié, handoff natif.

Le cœur ne dépend pas de Qt et n'exécute jamais un fichier téléchargé : l'interface
demande confirmation, ouvre l'installeur natif ou le dossier, et laisse le système
appliquer le paquet.
"""
from __future__ import annotations

from .apply import (
    UpdateApplyError,
    apply_appimage_update,
    apply_macos_dmg_update,
    apply_tar_update,
    apply_zip_update,
    recover_interrupted_replace,
    replace_file_transactionally,
    safe_extract_tar,
    safe_extract_zip,
    swap_directory_transactionally,
    verify_macos_bundle,
)
from .catalog import (
    CATALOG_SCHEMA,
    MAX_CATALOG_AGE,
    Catalog,
    build_catalog,
    parse_catalog,
    verify_catalog_manifest,
)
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
    read_update_outcome,
    verify_file,
    write_update_outcome,
)

__all__ = [
    "Asset",
    "CATALOG_SCHEMA",
    "CHECK_INTERVAL",
    "CancelledError",
    "Catalog",
    "CheckResult",
    "DownloadError",
    "InstallKind",
    "InstallTarget",
    "LATEST_MANIFEST_URL",
    "MAX_CATALOG_AGE",
    "Manifest",
    "ManifestError",
    "ManualUpdateRequired",
    "NetworkError",
    "RELEASES_URL",
    "SignatureError",
    "UpdateApplyError",
    "UpdateError",
    "UpdateService",
    "apply_appimage_update",
    "apply_macos_dmg_update",
    "apply_tar_update",
    "apply_zip_update",
    "build_asset_url",
    "build_catalog",
    "detect_install_target",
    "is_allowed_url",
    "is_valid_asset_name",
    "mark_downloaded",
    "parse_catalog",
    "parse_manifest",
    "read_update_outcome",
    "recover_interrupted_replace",
    "replace_file_transactionally",
    "safe_extract_tar",
    "safe_extract_zip",
    "swap_directory_transactionally",
    "verify_catalog_manifest",
    "verify_file",
    "verify_macos_bundle",
    "verify_signature",
    "write_update_outcome",
]
