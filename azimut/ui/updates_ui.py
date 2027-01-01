"""Interface des mises à jour : dialogue de version, téléchargement et handoff natif.

Le téléchargement est effectué dans un fil ; l'interface ne fait qu'afficher la
progression et ouvrir le paquet vérifié. Aucun exécutable téléchargé n'est lancé sans
confirmation explicite, et jamais pendant qu'un module travaille.
"""
from __future__ import annotations

import os
import shutil
import stat
import sys
import tempfile
import threading
import time
from pathlib import Path
from typing import Callable

from packaging.version import InvalidVersion, Version
from PySide6.QtCore import (
    QCoreApplication, QDate, QLocale, QObject, QProcess, QT_TRANSLATE_NOOP, QTimer, QUrl, Qt, Signal,
)
from PySide6.QtGui import QDesktopServices
from PySide6.QtWidgets import (
    QApplication,
    QHBoxLayout,
    QLabel,
    QMessageBox,
    QPushButton,
    QVBoxLayout,
    QWidget,
)

from azimut.core.fsutil import format_size
from azimut.core.logs import get_logger
from azimut.core.prefs import Preferences
from azimut.core.updates.apply import (
    UpdateApplyError,
    apply_appimage_update,
    apply_macos_dmg_update,
    apply_tar_update,
)
from azimut.core.updates.install import mark_downloaded
from azimut.core.updates.package_install import (
    can_install_package,
    install_system_package,
    installed_package_version,
)
from azimut.launcher import cli as launcher_cli
from azimut.core.updates import (
    IGNORED_CHECK_STATUSES,
    INSTALL_AT_CLOSE_KINDS,
    RELEASES_URL,
    Asset,
    CancelledError,
    CheckResult,
    InstallKind,
    InstallTarget,
    ManualUpdateRequired,
    Manifest,
    PendingInstall,
    UpdateError,
    UpdateService,
    verify_file,
)
from azimut.ui.controls import HoldConfirmButton, NoWheelComboBox
from azimut.ui.glass import GlassDialog
from azimut.ui.widgets import DialogHeader, LiquidProgressBar, plain_message

log = get_logger(__name__)

#: Attente maximale de la nouvelle fenêtre avant de fermer l'ancienne.
RESTART_READY_TIMEOUT_S = 180.0
_RESTART_POLL_MS = 100
#: Plage de la barre (en pourcents) pour les étapes dont l'avancement est mesurable.
_APPLY_STAGE_RANGES: dict[str, tuple[int, int]] = {
    "verify": (0, 100),
    "copy": (0, 85),
    "verify_installed": (85, 100),
    "extract": (0, 88),
}
#: Installations appliquées dans le processus même (les autres passent par un aide externe).
_APPLY_IN_APP_KINDS = (
    InstallKind.APPIMAGE, InstallKind.TAR, InstallKind.DMG, InstallKind.DEB, InstallKind.RPM,
)


def _restart_process_exited(pid: int) -> bool:
    """Vrai si le processus relancé n'existe plus (ou est terminé).

    POSIX : ``waitpid`` récolte un enfant direct devenu zombie, puis ``kill(pid, 0)``
    vérifie un processus détaché. Windows : ``OpenProcess`` puis ``WaitForSingleObject``
    (jamais ``os.kill(pid, 0)``, qui tuerait le processus sous Windows).
    """
    if pid <= 0:
        return False
    if sys.platform == "win32":
        try:
            import ctypes
            from ctypes import wintypes

            kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
            kernel32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
            kernel32.OpenProcess.restype = wintypes.HANDLE
            kernel32.WaitForSingleObject.argtypes = [wintypes.HANDLE, wintypes.DWORD]
            kernel32.WaitForSingleObject.restype = wintypes.DWORD
            kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
            kernel32.CloseHandle.restype = wintypes.BOOL
            handle = kernel32.OpenProcess(0x00100000, False, pid)  # SYNCHRONIZE
        except Exception:
            return False
        if not handle:
            # ERROR_INVALID_PARAMETER (87) : aucun processus avec ce PID. Un accès refusé
            # (5) signifie au contraire que le processus existe encore.
            return ctypes.get_last_error() == 87
        try:
            return kernel32.WaitForSingleObject(handle, 0) == 0  # WAIT_OBJECT_0
        except Exception:
            return False
        finally:
            kernel32.CloseHandle(handle)
    if hasattr(os, "waitpid") and hasattr(os, "WNOHANG"):
        try:
            reaped, _status = os.waitpid(pid, os.WNOHANG)
        except OSError:
            reaped = 0          # processus détaché : pas notre enfant direct
        if reaped == pid:
            return True
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return True
    except OSError:
        log.debug("Vérification du processus relancé impossible", exc_info=True)
    return False


def _date_text(value: str) -> str:
    """Date ISO du manifeste, affichée au format court de la langue de l'interface."""
    if not isinstance(value, str) or len(value) < 10 or value[4] != "-" or value[7] != "-":
        return ""
    try:
        date = QDate(int(value[0:4]), int(value[5:7]), int(value[8:10]))
    except ValueError:
        return ""
    if not date.isValid():
        return ""
    return QLocale().toString(date, QLocale.FormatType.ShortFormat)


def _install_label(kind: InstallKind, *, auto_apply: bool = False) -> str:
    """Libellé du bouton de handoff selon la forme d'installation."""
    if auto_apply and kind in (InstallKind.APPIMAGE, InstallKind.TAR, InstallKind.DMG,
                               InstallKind.PORTABLE, InstallKind.DEB, InstallKind.RPM):
        return QCoreApplication.translate("UpdateDialog", "Installer maintenant")
    if kind is InstallKind.INNO:
        return QCoreApplication.translate("UpdateDialog", "Ouvrir l'installeur")
    if kind is InstallKind.DMG:
        return QCoreApplication.translate("UpdateDialog", "Ouvrir le DMG")
    if kind in (InstallKind.DEB, InstallKind.RPM):
        return QCoreApplication.translate(
            "UpdateDialog", "Ouvrir dans le centre de logiciels")
    return QCoreApplication.translate("UpdateDialog", "Ouvrir le dossier")


def _check_failure_box(parent: QWidget | None, detail: str) -> tuple[QMessageBox, QPushButton, QPushButton]:
    """Boîte d'échec avec deux issues utiles : réessayer ou passer par la page Releases.

    Le bouton « Réessayer » est un bouton standard : Qt le traduit déjà. La page de
    téléchargement reste accessible même quand le contrôleur réseau de l'application
    ne peut pas joindre GitHub, par exemple derrière un proxy ou un antivirus.
    """
    box = QMessageBox(parent)
    box.setIcon(QMessageBox.Icon.Warning)
    box.setWindowTitle(QCoreApplication.translate("UpdateController", "Mises à jour"))
    box.setTextFormat(Qt.TextFormat.PlainText)
    box.setText(QCoreApplication.translate(
        "UpdateController", "Impossible de vérifier les mises à jour.\n{message}"
    ).format(message=detail))
    retry = box.addButton(QMessageBox.StandardButton.Retry)
    # La même phrase sert déjà dans UpdateDialog : réutiliser son contexte évite un
    # doublon dans les 27 catalogues, sans changer le texte affiché.
    page = box.addButton(
        QCoreApplication.translate("UpdateDialog", "Ouvrir la page de téléchargement"),
        QMessageBox.ButtonRole.ActionRole)
    box.addButton(QMessageBox.StandardButton.Close)
    return box, retry, page


# Table code stable → (contexte Qt, texte source français). Un seul endroit à compléter
# quand un code d'erreur est ajouté ; le texte affiché reste traduit dans les 27 langues.
_CATALOG_INVALID_MESSAGE = QT_TRANSLATE_NOOP("UpdateErrors", "Catalogue de mise à jour invalide.")
_APPLY_FAILED_MESSAGE = QT_TRANSLATE_NOOP("UpdateErrors", "La mise à jour n'a pas pu être installée.")
_ERROR_MESSAGES: dict[str, tuple[str, str]] = {
    'signature_invalid': (
        'UpdateErrors',
        QT_TRANSLATE_NOOP('UpdateErrors', 'Signature de mise à jour invalide.'),
    ),
    'manifest_size_invalid': (
        'UpdateErrors',
        QT_TRANSLATE_NOOP('UpdateErrors', 'Taille de manifeste invalide.'),
    ),
    'signature_size_invalid': (
        'UpdateErrors',
        QT_TRANSLATE_NOOP('UpdateErrors', 'Taille de signature invalide.'),
    ),
    'signature_unreadable': (
        'UpdateErrors',
        QT_TRANSLATE_NOOP('UpdateErrors', 'Signature de mise à jour illisible.'),
    ),
    'signature_key_id_invalid': (
        'UpdateErrors',
        QT_TRANSLATE_NOOP('UpdateErrors', 'Identifiant de clé invalide.'),
    ),
    'signature_unknown_key': (
        'UpdateErrors',
        QT_TRANSLATE_NOOP('UpdateErrors', 'Cette mise à jour a été signée par une clé inconnue.'),
    ),
    'signature_mismatch': (
        'UpdateErrors',
        QT_TRANSLATE_NOOP('UpdateErrors', 'La signature de la mise à jour ne correspond pas au manifeste.'),
    ),
    'manifest_unreadable': (
        'UpdateErrors',
        QT_TRANSLATE_NOOP('UpdateErrors', 'Manifeste de mise à jour illisible.'),
    ),
    'manifest_schema_unsupported': (
        'UpdateErrors',
        QT_TRANSLATE_NOOP('UpdateErrors', 'Version de manifeste non prise en charge.'),
    ),
    'manifest_field_invalid': (
        'UpdateErrors',
        QT_TRANSLATE_NOOP('UpdateErrors', 'Champ « {field} » invalide.'),
    ),
    'manifest_version_invalid': (
        'UpdateErrors',
        QT_TRANSLATE_NOOP('UpdateErrors', 'Version invalide dans « {field} ».'),
    ),
    'manifest_published_invalid': (
        'UpdateErrors',
        QT_TRANSLATE_NOOP('UpdateErrors', 'Date de publication invalide.'),
    ),
    'manifest_notes_url_invalid': (
        'UpdateErrors',
        QT_TRANSLATE_NOOP('UpdateErrors', 'Adresse des notes de version invalide.'),
    ),
    'manifest_notes_url_foreign': (
        'UpdateErrors',
        QT_TRANSLATE_NOOP('UpdateErrors', 'Adresse des notes de version hors du dépôt officiel.'),
    ),
    'manifest_no_assets': (
        'UpdateErrors',
        QT_TRANSLATE_NOOP('UpdateErrors', 'Aucun fichier publié dans le manifeste.'),
    ),
    'manifest_asset_key_invalid': (
        'UpdateErrors',
        QT_TRANSLATE_NOOP('UpdateErrors', 'Identifiant de fichier invalide.'),
    ),
    'manifest_asset_invalid': (
        'UpdateErrors',
        QT_TRANSLATE_NOOP('UpdateErrors', 'Description du fichier « {key} » invalide.'),
    ),
    'manifest_asset_name_invalid': (
        'UpdateErrors',
        QT_TRANSLATE_NOOP('UpdateErrors', 'Nom de fichier invalide pour « {key} ».'),
    ),
    'manifest_asset_name_invalid_generic': (
        'UpdateErrors',
        QT_TRANSLATE_NOOP('UpdateErrors', 'Nom de fichier invalide.'),
    ),
    'manifest_asset_name_mismatch': (
        'UpdateErrors',
        QT_TRANSLATE_NOOP('UpdateErrors', 'Le nom du fichier ne correspond pas à la version publiée.'),
    ),
    'manifest_asset_duplicate': (
        'UpdateErrors',
        QT_TRANSLATE_NOOP('UpdateErrors', 'Deux fichiers publiés portent le même nom.'),
    ),
    'manifest_asset_size_invalid': (
        'UpdateErrors',
        QT_TRANSLATE_NOOP('UpdateErrors', 'Taille de fichier invalide pour « {key} ».'),
    ),
    'manifest_asset_hash_invalid': (
        'UpdateErrors',
        QT_TRANSLATE_NOOP('UpdateErrors', 'Empreinte SHA-256 invalide pour « {key} ».'),
    ),
    'manifest_min_client_invalid': (
        'UpdateErrors',
        QT_TRANSLATE_NOOP('UpdateErrors', 'Version client minimale invalide.'),
    ),
    'manifest_tag_mismatch': (
        'UpdateErrors',
        QT_TRANSLATE_NOOP('UpdateErrors', 'Le tag de release ne correspond pas à la version.'),
    ),
    'manifest_tag_invalid': (
        'UpdateErrors',
        QT_TRANSLATE_NOOP('UpdateErrors', 'Tag de release invalide.'),
    ),
    'manual_required': (
        'UpdateErrors',
        QT_TRANSLATE_NOOP('UpdateErrors', 'Une mise à jour manuelle est nécessaire.'),
    ),
    'net_cert_verify': (
        'UpdateErrors',
        QT_TRANSLATE_NOOP('UpdateErrors', "Le certificat HTTPS du serveur n'a pas pu être vérifié. Vérifiez la date de l'ordinateur, puis réessayez."),
    ),
    'net_tls': (
        'UpdateErrors',
        QT_TRANSLATE_NOOP('UpdateErrors', 'La connexion sécurisée avec le serveur de mises à jour a échoué.'),
    ),
    'net_dns': (
        'UpdateErrors',
        QT_TRANSLATE_NOOP('UpdateErrors', "Le nom du serveur de mises à jour n'a pas pu être trouvé (DNS)."),
    ),
    'net_timeout': (
        'UpdateErrors',
        QT_TRANSLATE_NOOP('UpdateErrors', 'Le serveur de mises à jour ne répond pas (délai dépassé).'),
    ),
    'net_refused': (
        'UpdateErrors',
        QT_TRANSLATE_NOOP('UpdateErrors', 'La connexion au serveur de mises à jour a été refusée.'),
    ),
    'net_unreachable_detail': (
        'UpdateErrors',
        QT_TRANSLATE_NOOP('UpdateErrors', 'Le serveur de mises à jour est injoignable ({detail}).'),
    ),
    'net_unreachable': (
        'UpdateErrors',
        QT_TRANSLATE_NOOP('UpdateErrors', 'Le serveur de mises à jour est injoignable.'),
    ),
    'net_redirect_refused': (
        'UpdateErrors',
        QT_TRANSLATE_NOOP('UpdateErrors', 'La redirection de mise à jour a été refusée.'),
    ),
    'net_http_forbidden': (
        'UpdateErrors',
        QT_TRANSLATE_NOOP('UpdateErrors', 'GitHub a refusé la requête de mise à jour (HTTP 403).'),
    ),
    'net_http_not_found': (
        'UpdateErrors',
        QT_TRANSLATE_NOOP('UpdateErrors', 'Le serveur de mises à jour ne trouve pas le fichier demandé (HTTP 404).'),
    ),
    'net_http_too_many': (
        'UpdateErrors',
        QT_TRANSLATE_NOOP('UpdateErrors', 'Trop de demandes au serveur de mises à jour (HTTP 429). Réessayez plus tard.'),
    ),
    'net_http_server': (
        'UpdateErrors',
        QT_TRANSLATE_NOOP('UpdateErrors', 'Le serveur de mises à jour a renvoyé une erreur (HTTP {status}).'),
    ),
    'net_http_status': (
        'UpdateErrors',
        QT_TRANSLATE_NOOP('UpdateErrors', 'Réponse HTTP {status}.'),
    ),
    'net_response_incomplete': (
        'UpdateErrors',
        QT_TRANSLATE_NOOP('UpdateErrors', 'Réponse de mise à jour incomplète.'),
    ),
    'net_content_encoding': (
        'UpdateErrors',
        QT_TRANSLATE_NOOP('UpdateErrors', 'Le serveur a renvoyé un contenu compressé inattendu.'),
    ),
    'net_response_unreadable': (
        'UpdateErrors',
        QT_TRANSLATE_NOOP('UpdateErrors', 'Réponse de mise à jour illisible.'),
    ),
    'net_response_too_large': (
        'UpdateErrors',
        QT_TRANSLATE_NOOP('UpdateErrors', 'Réponse de mise à jour trop volumineuse.'),
    ),
    'net_url_refused': (
        'UpdateErrors',
        QT_TRANSLATE_NOOP('UpdateErrors', 'Adresse de mise à jour refusée.'),
    ),
    'download_no_package': (
        'UpdateErrors',
        QT_TRANSLATE_NOOP('UpdateErrors', 'Aucun paquet à télécharger pour cette installation.'),
    ),
    'download_invalid_size': (
        'UpdateErrors',
        QT_TRANSLATE_NOOP('UpdateErrors', 'Taille de paquet invalide.'),
    ),
    'download_invalid_name': (
        'UpdateErrors',
        QT_TRANSLATE_NOOP('UpdateErrors', 'Nom de paquet invalide.'),
    ),
    'download_asset_mismatch': (
        'UpdateErrors',
        QT_TRANSLATE_NOOP('UpdateErrors', 'Le paquet ne correspond pas à cette installation.'),
    ),
    'download_url_mismatch': (
        'UpdateErrors',
        QT_TRANSLATE_NOOP('UpdateErrors', "L'adresse de téléchargement ne correspond pas au manifeste."),
    ),
    'download_paused': (
        'UpdateErrors',
        QT_TRANSLATE_NOOP('UpdateErrors', 'Téléchargement en pause après plusieurs échecs réseau. Réessayez plus tard ; la reprise continuera.'),
    ),
    'download_invalid_version': (
        'UpdateErrors',
        QT_TRANSLATE_NOOP('UpdateErrors', 'Version de cache invalide.'),
    ),
    'download_dir_inaccessible': (
        'UpdateErrors',
        QT_TRANSLATE_NOOP('UpdateErrors', 'Le dossier de téléchargement est inaccessible.'),
    ),
    'download_replace_failed': (
        'UpdateErrors',
        QT_TRANSLATE_NOOP('UpdateErrors', "L'ancien téléchargement ne peut pas être remplacé."),
    ),
    'download_verify_install_failed': (
        'UpdateErrors',
        QT_TRANSLATE_NOOP('UpdateErrors', 'Le paquet vérifié ne peut pas être installé dans le cache.'),
    ),
    'download_disk_space': (
        'UpdateErrors',
        QT_TRANSLATE_NOOP('UpdateErrors', 'Espace disque insuffisant pour télécharger la mise à jour.'),
    ),
    'download_hash_mismatch': (
        'UpdateErrors',
        QT_TRANSLATE_NOOP('UpdateErrors', "L'empreinte SHA-256 du paquet ne correspond pas."),
    ),
    'download_impossible': (
        'UpdateErrors',
        QT_TRANSLATE_NOOP('UpdateErrors', 'Téléchargement impossible.'),
    ),
    'download_http_status': (
        'UpdateErrors',
        QT_TRANSLATE_NOOP('UpdateErrors', 'Réponse HTTP {status} pendant le téléchargement.'),
    ),
    'download_network_interrupted': (
        'UpdateErrors',
        QT_TRANSLATE_NOOP('UpdateErrors', 'Téléchargement interrompu par le réseau.'),
    ),
    'download_write_failed': (
        'UpdateErrors',
        QT_TRANSLATE_NOOP('UpdateErrors', 'Le fichier de mise à jour ne peut pas être écrit.'),
    ),
    'download_content_encoding': (
        'UpdateErrors',
        QT_TRANSLATE_NOOP('UpdateErrors', 'Le serveur a renvoyé un contenu compressé inattendu.'),
    ),
    'download_content_unreadable': (
        'UpdateErrors',
        QT_TRANSLATE_NOOP('UpdateErrors', 'Contenu de mise à jour illisible.'),
    ),
    'download_exceeds_size': (
        'UpdateErrors',
        QT_TRANSLATE_NOOP('UpdateErrors', 'Le paquet reçu dépasse la taille annoncée.'),
    ),
    'download_finalize_failed': (
        'UpdateErrors',
        QT_TRANSLATE_NOOP('UpdateErrors', "Le fichier de mise à jour n'a pas pu être finalisé."),
    ),
    'download_file_missing': (
        'UpdateErrors',
        QT_TRANSLATE_NOOP('UpdateErrors', 'Le fichier de mise à jour est introuvable.'),
    ),
    'download_incomplete': (
        'UpdateErrors',
        QT_TRANSLATE_NOOP('UpdateErrors', 'Téléchargement incomplet ; reprise en cours.'),
    ),
    'download_size_mismatch': (
        'UpdateErrors',
        QT_TRANSLATE_NOOP('UpdateErrors', "Le paquet téléchargé n'a pas la taille annoncée."),
    ),
    'download_unreadable_package': (
        'UpdateErrors',
        QT_TRANSLATE_NOOP('UpdateErrors', 'Le paquet téléchargé ne peut pas être relu.'),
    ),
    'download_resume_failed': (
        'UpdateErrors',
        QT_TRANSLATE_NOOP('UpdateErrors', "Le téléchargement n'a pas pu reprendre."),
    ),
    'download_cancelled': (
        'UpdateErrors',
        QT_TRANSLATE_NOOP('UpdateErrors', 'Téléchargement annulé.'),
    ),
    'download_lock_inaccessible': (
        'UpdateErrors',
        QT_TRANSLATE_NOOP('UpdateErrors', 'Le verrou du cache de mise à jour est inaccessible.'),
    ),
    'download_lock_unavailable': (
        'UpdateErrors',
        QT_TRANSLATE_NOOP('UpdateErrors', 'Le verrou du cache de mise à jour est indisponible.'),
    ),
    'download_lock_busy': (
        'UpdateErrors',
        QT_TRANSLATE_NOOP('UpdateErrors', 'Un autre téléchargement de cette version est déjà en cours.'),
    ),
    'catalog_stale': (
        'UpdateErrors',
        QT_TRANSLATE_NOOP('UpdateErrors', 'Le catalogue de mise à jour est trop ancien.'),
    ),
    'catalog_future': (
        'UpdateErrors',
        QT_TRANSLATE_NOOP('UpdateErrors', 'Le catalogue de mise à jour est daté dans le futur.'),
    ),
    'catalog_manifest_mismatch': (
        'UpdateErrors',
        QT_TRANSLATE_NOOP('UpdateErrors', 'Le manifeste ne correspond pas au catalogue signé.'),
    ),
    'catalog_missing': (
        'UpdateErrors',
        QT_TRANSLATE_NOOP('UpdateErrors', 'Le catalogue de mise à jour est introuvable sur la release.'),
    ),
    'catalog_not_configured': (
        'UpdateErrors',
        QT_TRANSLATE_NOOP('UpdateErrors', 'Catalogue de mise à jour non configuré.'),
    ),
    'releases_feed_invalid': (
        'UpdateErrors',
        QT_TRANSLATE_NOOP('UpdateErrors', 'La liste des anciennes versions est illisible.'),
    ),
    'release_asset_unavailable': (
        'UpdateErrors',
        QT_TRANSLATE_NOOP('UpdateErrors', "Aucun paquet n'est proposé pour cette version et cette installation."),
    ),
    'release_not_older': (
        'UpdateErrors',
        QT_TRANSLATE_NOOP('UpdateErrors', "Cette version n'est pas plus ancienne que la version installée."),
    ),
    'apply_source_invalid': (
        'UpdateErrors',
        QT_TRANSLATE_NOOP('UpdateErrors', 'Le paquet de mise à jour est invalide ou a changé.'),
    ),
    'apply_write_failed': (
        'UpdateErrors',
        QT_TRANSLATE_NOOP('UpdateErrors', 'La copie de mise à jour ne peut pas être écrite.'),
    ),
    'apply_target_missing': (
        'UpdateErrors',
        QT_TRANSLATE_NOOP('UpdateErrors', "L'installation actuelle d'Azimut est introuvable."),
    ),
    'apply_target_invalid': (
        'UpdateErrors',
        QT_TRANSLATE_NOOP('UpdateErrors', "L'installation actuelle d'Azimut n'est pas valide."),
    ),
    'apply_target_not_writable': (
        'UpdateErrors',
        QT_TRANSLATE_NOOP('UpdateErrors', "Le dossier d'installation n'est pas accessible en écriture."),
    ),
    'apply_verify_failed': (
        'UpdateErrors',
        QT_TRANSLATE_NOOP('UpdateErrors', 'Le fichier installé ne correspond pas au paquet vérifié.'),
    ),
    'apply_backup_failed': (
        'UpdateErrors',
        QT_TRANSLATE_NOOP('UpdateErrors', "L'ancienne installation ne peut pas être sauvegardée."),
    ),
    'apply_replace_failed': (
        'UpdateErrors',
        QT_TRANSLATE_NOOP('UpdateErrors', 'Le nouveau fichier ne peut pas être installé.'),
    ),
    'apply_archive_invalid': (
        'UpdateErrors',
        QT_TRANSLATE_NOOP('UpdateErrors', "L'archive de mise à jour est illisible ou invalide."),
    ),
    'apply_tool_missing': (
        'UpdateErrors',
        QT_TRANSLATE_NOOP('UpdateErrors', "Un outil nécessaire à l'installation est introuvable."),
    ),
    'apply_version_check_failed': (
        'UpdateErrors',
        QT_TRANSLATE_NOOP('UpdateErrors', 'Impossible de vérifier la version du nouveau paquet.'),
    ),
    'apply_version_mismatch': (
        'UpdateErrors',
        QT_TRANSLATE_NOOP('UpdateErrors', 'La version du nouveau paquet ne correspond pas.'),
    ),
    'apply_signature_invalid': (
        'UpdateErrors',
        QT_TRANSLATE_NOOP('UpdateErrors', 'La signature du paquet de mise à jour est invalide.'),
    ),
    'apply_package_tool_missing': (
        'UpdateErrors',
        QT_TRANSLATE_NOOP('UpdateErrors', 'Le gestionnaire de paquets requis est introuvable.'),
    ),
    'apply_package_auth_unavailable': (
        'UpdateErrors',
        QT_TRANSLATE_NOOP('UpdateErrors', "La demande d'autorisation administrateur n'a pas pu s'afficher."),
    ),
    'apply_package_auth_cancelled': (
        'UpdateErrors',
        QT_TRANSLATE_NOOP('UpdateErrors', "L'autorisation administrateur a été refusée ou annulée."),
    ),
    'apply_package_timeout': (
        'UpdateErrors',
        QT_TRANSLATE_NOOP('UpdateErrors', "Le gestionnaire de paquets n'a pas terminé dans le délai imparti."),
    ),
    'apply_package_failed': (
        'UpdateErrors',
        QT_TRANSLATE_NOOP('UpdateErrors', "Le gestionnaire de paquets n'a pas pu installer la mise à jour."),
    ),
    'apply_relaunch_failed': (
        'UpdateErrors',
        QT_TRANSLATE_NOOP('UpdateErrors', "La mise à jour est installée, mais Azimut n'a pas pu redémarrer."),
    ),
    'handoff_installer_failed': (
        'UpdateDialog',
        QT_TRANSLATE_NOOP('UpdateDialog', "L'installeur n'a pas pu être ouvert. Ouvrez le dossier et lancez-le manuellement."),
    ),
    'handoff_dmg_failed': (
        'UpdateDialog',
        QT_TRANSLATE_NOOP('UpdateDialog', "Le DMG n'a pas pu être ouvert. Ouvrez le dossier et lancez-le manuellement."),
    ),
    'handoff_package_failed': (
        'UpdateDialog',
        QT_TRANSLATE_NOOP('UpdateDialog', "L'installation n'a pas pu démarrer. Ouvrez le dossier et installez le paquet manuellement."),
    ),
    'handoff_software_center_failed': (
        'UpdateDialog',
        QT_TRANSLATE_NOOP('UpdateDialog', 'Le paquet a été téléchargé. Installez-le avec le centre de logiciels de votre système.'),
    ),
}
def _translated_error(exc: UpdateError) -> str:
    """Texte affichable d'une erreur du cœur, traduit à partir de son code stable."""
    fallback = str(exc) or QCoreApplication.translate("UpdateController", "Erreur inconnue.")
    code = getattr(exc, "code", "")
    params = getattr(exc, "params", None) or {}
    entry = _ERROR_MESSAGES.get(code) if isinstance(code, str) else None
    if entry is None and isinstance(code, str):
        if code.startswith("catalog_"):
            entry = ("UpdateErrors", _CATALOG_INVALID_MESSAGE)
        elif code.startswith("apply_"):
            entry = ("UpdateErrors", _APPLY_FAILED_MESSAGE)
    if entry is None:
        return fallback
    context, source = entry
    template = QCoreApplication.translate(context, source)
    try:
        return template.format(**params)
    except (KeyError, ValueError, IndexError):
        return fallback


def _is_error_code(text: str) -> bool:
    """Vrai si ``text`` est un code d'erreur stable connu (jamais un texte traduit)."""
    return isinstance(text, str) and (text in _ERROR_MESSAGES
                                     or text.startswith(("catalog_", "apply_")))


def _is_downgrade(result: CheckResult | None) -> bool:
    """Vrai si le manifeste choisi est strictement antérieur à la version installée."""
    if result is None:
        return False
    try:
        return result.manifest.version < Version(result.current_version)
    except InvalidVersion:
        return False


def _apply_downloaded_package(source: Path, target: InstallTarget, asset: Asset,
                              version_text: str, *, downgrade: bool = False,
                              progress: Callable[[str, int, int], None] | None = None) -> Path:
    """Applique le paquet téléchargé vérifié selon la forme d'installation détectée."""
    kind = target.kind
    if kind is InstallKind.APPIMAGE:
        if target.install_path is None:
            raise UpdateApplyError("Chemin d'installation introuvable.",
                                   code="apply_target_missing")
        return apply_appimage_update(
            source, target.install_path,
            expected_size=asset.size, expected_sha256=asset.sha256,
            new_name=asset.name, progress=progress)
    if kind is InstallKind.TAR:
        if target.install_path is None or target.install_root is None:
            raise UpdateApplyError("Chemin d'installation introuvable.",
                                   code="apply_target_missing")
        return apply_tar_update(
            source, target.install_path, target.install_root,
            expected_size=asset.size, expected_sha256=asset.sha256,
            expected_version=version_text, progress=progress)
    if kind is InstallKind.DMG:
        if target.install_path is None or target.install_root is None:
            raise UpdateApplyError("Chemin d'installation introuvable.",
                                   code="apply_target_missing")
        return apply_macos_dmg_update(
            source, target.install_path, target.install_root,
            expected_size=asset.size, expected_sha256=asset.sha256,
            expected_version=version_text,
            expected_team_id=os.environ.get("AZIMUT_MACOS_TEAM_ID") or None)
    if kind in (InstallKind.DEB, InstallKind.RPM):
        if target.install_path is None:
            raise UpdateApplyError("Chemin d'installation introuvable.",
                                   code="apply_target_missing")
        if progress is not None:
            progress("install", 0, 0)
        install_system_package(
            source, kind, expected_size=asset.size,
            expected_sha256=asset.sha256, downgrade=downgrade)
        installed = installed_package_version(kind)
        if (installed is not None and installed != version_text
                and not installed.startswith(f"{version_text}-")):
            raise UpdateApplyError("Version installée inattendue.",
                                   code="apply_version_mismatch")
        new_executable = target.install_path
        if not Path(new_executable).exists():
            new_executable = Path("/opt/azimut/Azimut")
            if not new_executable.exists():
                raise UpdateApplyError("Nouvelle version introuvable après installation.",
                                       code="apply_target_missing")
        return new_executable
    raise UpdateApplyError("Type d'installation non pris en charge.",
                           code="apply_target_invalid")


def _busy_provider_for(owner: object) -> Callable[[], bool] | None:
    """Garde-fou « traitement en cours » exposé par une fenêtre, s'il existe."""
    tab_busy = getattr(owner, "_tab_busy", None)
    if isinstance(tab_busy, set):
        return lambda: bool(tab_busy)
    busy = getattr(owner, "is_busy", None)
    return busy if callable(busy) else None


def ensure_update_controller(widget: QWidget, *,
                             require_welcome: bool | None = None) -> "UpdateController":
    """Retourne le contrôleur partagé, créé sur le propriétaire persistant.

    Remonte toute la chaîne des fenêtres : un module ou une page Préférences ne doit
    jamais créer un second contrôleur (et un second timer de 6 h) sur un dialogue
    éphémère, ni perdre le garde-fou « traitement en cours » du propriétaire.
    """
    node = widget.window()
    owner = node
    controller = None
    seen: set[int] = set()
    while node is not None and id(node) not in seen:
        seen.add(id(node))
        owner = node
        controller = getattr(node, "_update_controller", None)
        if controller is not None:
            break
        node = node.parent()
    if controller is None:
        controller = getattr(widget, "_update_controller", None)
        if controller is not None:
            owner = widget
    if controller is None:
        if require_welcome is None:
            require_welcome = bool(getattr(owner, "_embedded",
                                           getattr(widget, "_embedded", True)))
        controller = UpdateController(owner, busy_provider=_busy_provider_for(owner),
                                      require_welcome=require_welcome)
        # Le propriétaire porte la référence : les autres modules et les prochaines
        # ouvertures de Préférences réutilisent ce même contrôleur.
        owner._update_controller = controller
    widget._update_controller = controller
    return controller



class UpdateDialog(GlassDialog):
    """Détail d'une mise à jour disponible, avec téléchargement vérifié et handoff."""

    progressChanged = Signal(int, int)
    applyProgress = Signal(str, int, int)
    downloadFinished = Signal(str)
    downloadFailed = Signal(str)
    downloadCancelled = Signal()
    verificationFinished = Signal(bool)
    applyFinished = Signal(bool, str)

    @staticmethod
    def _can_auto_apply(result: CheckResult | None) -> bool:
        """Vrai si le paquet peut être remplacé sans élévation de privilèges."""
        if result is None or result.asset is None:
            return False
        target = result.target
        if target.kind is InstallKind.APPIMAGE:
            path = target.install_path
            return path is not None and path.parent.is_dir() and os.access(path.parent, os.W_OK)
        if target.kind is InstallKind.TAR:
            root = target.install_root
            return (target.install_path is not None and root is not None
                    and root.is_dir() and os.access(root.parent, os.W_OK))
        if target.kind is InstallKind.DMG:
            root = target.install_root
            if target.install_path is None or root is None:
                return False
            location = str(root)
            if "/AppTranslocation/" in location or location.startswith("/Volumes/"):
                return False
            return (root.name.endswith(".app") and root.is_dir()
                    and os.access(root.parent, os.W_OK))
        if target.kind is InstallKind.PORTABLE:
            path = target.install_path
            root = target.install_root
            return (sys.platform == "win32" and path is not None and root is not None
                    and path.name.lower() == "azimut.exe" and path.parent == root
                    and root.is_dir() and os.access(root.parent, os.W_OK))
        if target.kind in (InstallKind.DEB, InstallKind.RPM):
            # Le paquet système est installé par le gestionnaire de la distribution, avec
            # la demande d'autorisation de polkit. Azimut reste ouvert pendant cette
            # étape pour afficher la progression, puis la nouvelle version démarre.
            return target.install_path is not None and can_install_package(target.kind)
        return False

    def __init__(self, parent: QWidget | None, service: UpdateService,
                 result: CheckResult | None, *, manifest: Manifest | None = None,
                 manual_required: bool = False,
                 busy_provider: Callable[[], bool] | None = None) -> None:
        super().__init__(parent)
        self.service = service
        self.check_result = result
        self.manifest = result.manifest if result is not None else manifest
        self.manual_required = bool(manual_required)
        self._busy_provider = busy_provider
        self._downloaded: Path | None = None
        self._cancel = threading.Event()
        self._thread: threading.Thread | None = None
        self._closing = False
        self._verifying = False
        self._applying = False
        self._restarting = False
        self._restart_timer: QTimer | None = None
        self._ready_path: Path | None = None
        self._restart_started = 0.0
        self._restart_pid = 0
        self._restart_had_lock = False
        self._apply_percent = 0
        self._auto_apply = self._can_auto_apply(result)
        # Le bouton « installer » est réévalué chaque seconde : un traitement peut se
        # terminer sans signal auquel ce dialogue serait connecté.
        self._availability_timer = QTimer(self)
        self._availability_timer.setInterval(1000)
        self._availability_timer.timeout.connect(self._update_install_availability)
        if self.manifest is None:
            raise ValueError("UpdateDialog exige un manifeste.")
        self.is_downgrade = _is_downgrade(result)
        title = (self.tr("Installer une ancienne version") if self.is_downgrade
                 else self.tr("Mise à jour d'Azimut"))
        self.setWindowTitle(title)
        self.setModal(True)
        self.setMinimumWidth(520)

        layout = QVBoxLayout(self)
        layout.setContentsMargins(20, 18, 20, 16)
        layout.setSpacing(12)
        subtitle = (self.tr("La version {version} est antérieure à la version installée.")
                    if self.is_downgrade else self.tr("La version {version} est disponible."))
        subtitle = subtitle.format(version=self.manifest.version_text)
        self.header = DialogHeader(title, subtitle, "download")
        layout.addWidget(self.header)

        self.version_label = QLabel(
            self.tr("Version installée : {version}").format(
                version=result.current_version if result is not None else "—"))
        self.version_label.setTextFormat(Qt.TextFormat.PlainText)
        layout.addWidget(self.version_label)

        self.details_label = QLabel(self._details_text())
        self.details_label.setTextFormat(Qt.TextFormat.PlainText)
        self.details_label.setProperty("role", "muted")
        self.details_label.setWordWrap(True)
        layout.addWidget(self.details_label)

        if self.manual_required:
            manual = QLabel(self.tr("Cette version doit être installée manuellement."))
            manual.setWordWrap(True)
            layout.addWidget(manual)
        elif result is not None and result.asset is None:
            missing = QLabel(self.tr(
                "Aucun paquet n'est proposé pour cette installation. Ouvrez la page de téléchargement."))
            missing.setWordWrap(True)
            layout.addWidget(missing)

        self.notes_button = QPushButton(self.tr("Voir les nouveautés"))
        self.notes_button.setProperty("kind", "secondary")
        self.notes_button.clicked.connect(self._open_notes)
        notes_row = QHBoxLayout()
        notes_row.setSpacing(8)
        notes_row.addWidget(self.notes_button)
        notes_row.addStretch(1)
        layout.addLayout(notes_row)

        # Barre Azimut : son remplissage est découpé par la piste arrondie, donc les
        # extrémités restent rondes dès les premiers pourcents (la barre native peint
        # un pavé à coins carrés tant que le remplissage est plus étroit que son rayon).
        self.progress = LiquidProgressBar()
        self.progress.setRange(0, 100)
        self.progress.setValue(0)
        self.progress.setTextVisible(True)
        self.progress.setAccessibleName(self.tr("Progression du téléchargement"))
        self.progress.hide()
        layout.addWidget(self.progress)

        self.status_label = QLabel("")
        self.status_label.setTextFormat(Qt.TextFormat.PlainText)
        self.status_label.setProperty("role", "muted")
        self.status_label.setWordWrap(True)
        self.status_label.hide()
        layout.addWidget(self.status_label)

        # Deux rangées : les actions secondaires (ignorer, page de release) au-dessus,
        # les actions de la boîte en dessous. Une seule rangée de sept boutons débordait
        # de l'écran dès qu'une traduction s'allonge ou qu'on passe à 150 %.
        top_buttons = QHBoxLayout()
        top_buttons.setSpacing(8)
        bottom_buttons = QHBoxLayout()
        bottom_buttons.setSpacing(8)
        self.skip_button = QPushButton(self.tr("Ignorer cette version"))
        self.skip_button.setProperty("kind", "secondary")
        self.skip_button.clicked.connect(self._skip)
        self.later_button = QPushButton(self.tr("Plus tard"))
        self.later_button.setProperty("kind", "secondary")
        self.later_button.clicked.connect(self.reject)
        self.download_button = QPushButton(self.tr("Télécharger maintenant"))
        self.download_button.setProperty("kind", "primary")
        self.download_button.clicked.connect(self._start_download)
        self.cancel_button = HoldConfirmButton(self.tr("Annuler"))
        self.cancel_button.setProperty("kind", "secondary")
        self.cancel_button.clicked.connect(self._cancel_download)
        self.install_button = QPushButton(_install_label(
            result.target.kind if result is not None else InstallKind.UNKNOWN,
            auto_apply=self._auto_apply))
        self.install_button.setProperty("kind", "primary")
        self.install_button.clicked.connect(self._install)
        self.install_close_button = QPushButton(
            self.tr("Installer à la fermeture d'Azimut"))
        self.install_close_button.setProperty("kind", "secondary")
        self.install_close_button.clicked.connect(self._schedule_at_close)
        self.close_button = QPushButton(self.tr("Fermer"))
        self.close_button.setProperty("kind", "secondary")
        self.close_button.clicked.connect(self.reject)

        top_buttons.addWidget(self.skip_button)
        top_buttons.addStretch(1)
        bottom_buttons.addStretch(1)
        bottom_buttons.addWidget(self.later_button)
        bottom_buttons.addWidget(self.close_button)
        bottom_buttons.addWidget(self.cancel_button)
        bottom_buttons.addWidget(self.download_button)
        bottom_buttons.addWidget(self.install_close_button)
        bottom_buttons.addWidget(self.install_button)
        layout.addLayout(top_buttons)
        layout.addLayout(bottom_buttons)

        self.close_button.hide()
        self.cancel_button.hide()
        self.install_close_button.hide()
        self.install_button.hide()
        if self.manual_required or result is None or result.asset is None:
            self.download_button.hide()
            self.skip_button.hide()
            self.notes_button.setText(self.tr("Ouvrir la page de téléchargement"))
        elif self.is_downgrade:
            self.skip_button.hide()
        else:
            self.skip_button.show()
        if (self.service.prefs.get("updates.skipped_version", "")
                == self.manifest.version_text):
            self.skip_button.hide()
        if self.manual_required:
            self.close_button.show()
            self.later_button.hide()
        self.progressChanged.connect(self._on_progress)
        self.applyProgress.connect(self._on_apply_progress)
        self.downloadFinished.connect(self._on_download_finished)
        self.downloadFailed.connect(self._on_download_failed)
        self.downloadCancelled.connect(self._on_download_cancelled)
        self.verificationFinished.connect(self._on_verification_finished)
        self.applyFinished.connect(self._on_apply_finished)
        self._update_install_availability()
        self.adjustSize()

    def _details_text(self) -> str:
        """Taille et date de publication, sans exposer d'URL arbitraire."""
        assert self.manifest is not None
        if self.check_result is not None and self.check_result.asset is not None:
            size = format_size(self.check_result.asset.size)
        else:
            size = ""
        date = _date_text(self.manifest.published_at)
        if size and date:
            return self.tr("{size} · publiée le {date}").format(size=size, date=date)
        if size:
            return size
        if date:
            return self.tr("Publiée le {date}").format(date=date)
        return ""

    def _open_notes(self) -> None:
        if self.manifest is None:
            return
        QDesktopServices.openUrl(QUrl(self.manifest.notes_url))

    def _update_install_availability(self) -> None:
        """Rappelle qu'un traitement est en cours sans empêcher le téléchargement."""
        if self._applying:
            self.install_button.setEnabled(False)
            self._availability_timer.stop()
            return
        if self._downloaded is None or self.install_button.isHidden():
            self._availability_timer.stop()
            return
        busy = bool(self._busy_provider is not None and self._busy_provider())
        self.install_button.setEnabled(not busy)
        self.install_button.setToolTip(
            self.tr("Terminez le traitement en cours avant d'installer la mise à jour.")
            if busy else "")
        if busy:
            if not self._availability_timer.isActive():
                self._availability_timer.start()
        else:
            self._availability_timer.stop()

    def _start_download(self) -> None:
        if self.check_result is None or self.check_result.asset is None or self._thread is not None:
            return
        self._cancel.clear()
        self.download_button.hide()
        self.skip_button.setEnabled(False)
        self.later_button.setEnabled(False)
        self.cancel_button.setEnabled(True)
        self.cancel_button.show()
        self.progress.setAccessibleName(self.tr("Progression du téléchargement"))
        self.progress.setRange(0, 0)
        self.progress.show()
        self.status_label.setText(self.tr("Téléchargement en cours…"))
        self.status_label.show()
        self._thread = threading.Thread(target=self._download_worker,
                                        name="azimut-update-download", daemon=True)
        self._thread.start()

    def _emit_cancelled_if_requested(self) -> bool:
        """Émet l'annulation une seule fois si l'utilisateur l'a demandée entre-temps."""
        if not self._cancel.is_set():
            return False
        if not self._closing:
            self.downloadCancelled.emit()
        return True

    def _download_worker(self) -> None:
        assert self.check_result is not None
        try:
            path = self.service.download(
                self.check_result,
                progress=lambda done, total: None if self._closing
                else self.progressChanged.emit(done, total),
                cancel=self._cancel)
        except CancelledError:
            if not self._closing:
                self.downloadCancelled.emit()
        except UpdateError as exc:
            if not self._closing:
                self.downloadFailed.emit(_translated_error(exc))
        except Exception:                              # noqa: BLE001 - dernier rempart du fil
            log.exception("Téléchargement de mise à jour impossible")
            if not self._closing:
                self.downloadFailed.emit("")
        else:
            # L'annulation peut avoir été confirmée pendant le marquage système :
            # ne jamais annoncer un téléchargement terminé qui a été annulé.
            if self._emit_cancelled_if_requested():
                return
            # Le marquage système (xattr macOS, Zone.Identifier Windows) peut lancer
            # un sous-processus : il quitte le fil de l'interface.
            try:
                mark_downloaded(Path(path))
            except Exception:                          # noqa: BLE001 - marquage facultatif
                log.exception("Marquage du paquet de mise à jour impossible")
            if self._emit_cancelled_if_requested():
                return
            if not self._closing:
                self.downloadFinished.emit(str(path))

    def _on_progress(self, done: int, total: int) -> None:
        if total <= 0:
            return
        if self.progress.maximum() != 100:
            self.progress.setRange(0, 100)
        self.progress.setValue(min(100, round(100 * done / total)))

    def _on_download_finished(self, path: str) -> None:
        if self._cancel.is_set():
            self._on_download_cancelled()
            return
        self._thread = None
        self._downloaded = Path(path)
        if self.check_result is not None and self.check_result.target.kind is InstallKind.APPIMAGE:
            try:
                mode = self._downloaded.stat().st_mode
                self._downloaded.chmod(mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
            except OSError:
                log.warning("Impossible de rendre l'AppImage exécutable : %s", self._downloaded)
        self.progress.setRange(0, 100)
        self.progress.setValue(100)
        self.progress.hide()
        self.status_label.setText(self.tr("Téléchargement terminé et vérifié."))
        self.status_label.show()
        self.cancel_button.hide()
        self.skip_button.hide()
        self.download_button.hide()
        self.close_button.hide()
        self.later_button.setEnabled(True)
        self.later_button.show()
        self.install_button.show()
        if self._can_install_at_close():
            self.install_close_button.setEnabled(True)
            self.install_close_button.show()
        self._update_install_availability()

    def _on_download_failed(self, message: str) -> None:
        self._thread = None
        self.progress.hide()
        self.cancel_button.setEnabled(True)
        self.cancel_button.hide()
        self.download_button.show()
        self.skip_button.setEnabled(True)
        self.later_button.setEnabled(True)
        detail = message or self.tr("Erreur inconnue.")
        self.status_label.setText(self.tr("Téléchargement impossible : {message}").format(message=detail))
        self.status_label.show()

    def _on_download_cancelled(self) -> None:
        self._thread = None
        self.progress.hide()
        self.cancel_button.setEnabled(True)
        self.cancel_button.hide()
        self.download_button.show()
        self.skip_button.setEnabled(True)
        self.later_button.setEnabled(True)
        self.status_label.setText(self.tr("Téléchargement annulé ; il reprendra à cet endroit."))
        self.status_label.show()

    def _cancel_download(self) -> None:
        self._cancel.set()
        self.cancel_button.setEnabled(False)

    def _can_install_at_close(self) -> bool:
        """Vrai si Azimut peut installer ce paquet lui-même à sa fermeture."""
        return (self.check_result is not None and self._auto_apply
                and self.manifest is not None
                and self.check_result.target.kind in INSTALL_AT_CLOSE_KINDS)

    def _schedule_at_close(self) -> None:
        """Programme l'installation vérifiée à la fermeture d'Azimut."""
        if (self._downloaded is None or self.check_result is None or self._verifying
                or self._applying or not self._can_install_at_close()):
            return
        assert self.manifest is not None
        if not self.service.schedule_install_at_close(self.check_result):
            QMessageBox.warning(
                self, self.tr("Mise à jour d'Azimut"),
                _translated_error(UpdateError("", code="download_write_failed")))
            return
        self._availability_timer.stop()
        self.progress.hide()
        self.install_button.hide()
        self.install_close_button.hide()
        self.later_button.hide()
        self.close_button.show()
        self.close_button.setEnabled(True)
        self.status_label.setText(self.tr(
            "La version {version} sera installée à la fermeture d'Azimut."
        ).format(version=self.manifest.version_text))
        self.status_label.show()

    def _skip(self) -> None:
        assert self.manifest is not None
        self.service.mark_skipped(self.manifest.version_text)
        self.reject()

    def _open_folder(self, folder: Path) -> bool:
        if QDesktopServices.openUrl(QUrl.fromLocalFile(str(folder))):
            return True
        QMessageBox.warning(self, self.tr("Mise à jour d'Azimut"),
                            self.tr("Le dossier de téléchargement n'a pas pu être ouvert."))
        return False

    def _install(self) -> None:
        if (self._downloaded is None or self.check_result is None or self._verifying
                or self._applying):
            return
        if self._busy_provider is not None and self._busy_provider():
            QMessageBox.warning(
                self, self.tr("Mise à jour d'Azimut"),
                self.tr("Un traitement est en cours. Terminez-le avant d'installer la mise à jour."))
            return
        asset = self.check_result.asset
        if asset is None:
            self._install_file_changed()
            return
        kind = self.check_result.target.kind
        if self._auto_apply and kind in (InstallKind.APPIMAGE, InstallKind.TAR,
                                         InstallKind.DMG, InstallKind.DEB,
                                         InstallKind.RPM):
            # Ces installations vérifient elles-mêmes la taille et le SHA-256 pendant
            # la copie, l'extraction ou juste avant le gestionnaire : inutile de relire
            # tout le paquet une fois de plus avant d'afficher la confirmation.
            self._handoff()
            return
        # Le re-hachage relit 150 à 300 Mo : il se fait hors du fil de l'interface,
        # avec un état visible, pour que la boîte ne paraisse pas figée.
        self._verifying = True
        self._apply_percent = 0
        self.install_button.setEnabled(False)
        self.progress.setAccessibleName(self.tr("Progression de l'installation"))
        self.progress.setRange(0, 100)
        self.progress.setValue(0)
        self.progress.show()
        self.status_label.setText(self.tr("Vérification du fichier…"))
        self.status_label.show()
        path = self._downloaded
        threading.Thread(target=self._verify_worker,
                         args=(path, asset.size, asset.sha256),
                         name="azimut-update-verify", daemon=True).start()

    def _verify_worker(self, path: Path, size: int, sha256: str) -> None:
        """Relit le paquet hors du fil de l'interface avant le handoff."""
        def report(done: int, total: int) -> None:
            if not self._closing:
                self.applyProgress.emit("verify", done, total)

        verified = verify_file(path, size, sha256, progress=report)
        if not self._closing:
            self.verificationFinished.emit(verified)

    def _on_verification_finished(self, verified: bool) -> None:
        if self._closing:
            return
        self._verifying = False
        if not verified:
            self.progress.hide()
            self._install_file_changed()
            return
        self.status_label.clear()
        self.status_label.hide()
        self.progress.hide()
        self._apply_percent = 0
        self._update_install_availability()
        self._handoff()

    def _install_file_changed(self) -> None:
        """Le paquet a changé ou disparu : on repart d'un téléchargement propre."""
        self.progress.hide()
        self.progress.setRange(0, 100)
        self.progress.setValue(0)
        QMessageBox.warning(
            self, self.tr("Mise à jour d'Azimut"),
            self.tr("Le fichier téléchargé est incomplet ou a changé. "
                    "Téléchargez à nouveau la mise à jour."))
        self._downloaded = None
        self.install_button.hide()
        self.install_close_button.hide()
        self.download_button.show()
        self.later_button.setEnabled(True)
        self.later_button.show()
        self.close_button.hide()
        self.status_label.clear()
        self.status_label.hide()
        self._update_install_availability()

    def _record_outcome(self, status: str, message: str = "") -> None:
        """Enregistre le résultat pour l'afficher au prochain démarrage."""
        if self.manifest is None:
            return
        self.service.record_update_outcome(self.manifest.version_text, status, message)

    def _handoff(self) -> None:
        """Ouvre l'installeur, applique la mise à jour ou ouvre le dossier."""
        if self._downloaded is None or self.check_result is None:
            return
        if self._busy_provider is not None and self._busy_provider():
            QMessageBox.warning(
                self, self.tr("Mise à jour d'Azimut"),
                self.tr("Un traitement est en cours. Terminez-le avant d'installer la mise à jour."))
            self._update_install_availability()
            return
        path = self._downloaded
        asset = self.check_result.asset
        if asset is None:
            self._install_file_changed()
            return
        kind = self.check_result.target.kind
        if (self._auto_apply and kind is InstallKind.PORTABLE
                and self.check_result.target.install_path is not None
                and self.check_result.target.install_root is not None
                and self.manifest is not None):
            target = self.check_result.target
            argv = [sys.executable]
            if not getattr(sys, "frozen", False):
                argv.append(str(Path(sys.argv[0]).resolve()))
            argv += ["--apply-portable-update", str(path), str(os.getpid()),
                     str(asset.size), asset.sha256, self.manifest.version_text,
                     str(target.install_path), str(target.install_root)]
            try:
                detached = QProcess.startDetached(argv[0], argv[1:])
                started = detached[0] if isinstance(detached, tuple) else bool(detached)
            except (OSError, RuntimeError):
                started = False
            if not started:
                self._record_outcome("failed", "handoff_installer_failed")
                QMessageBox.warning(
                    self, self.tr("Mise à jour d'Azimut"),
                    self.tr("L'installeur n'a pas pu être ouvert. Ouvrez le dossier et lancez-le manuellement."))
                self._open_folder(path.parent)
                return
            self._record_outcome("started")
            QApplication.quit()
            return
        if (self._auto_apply and kind in (InstallKind.DEB, InstallKind.RPM)
                and self.check_result.target.install_path is not None
                and self.manifest is not None):
            # Le paquet système est installé pendant que cette fenêtre reste ouverte :
            # elle montre l'étape en cours jusqu'à l'affichage de la nouvelle version.
            self._record_outcome("started")
            self._start_apply()
            return
        if self._auto_apply and kind in (InstallKind.APPIMAGE, InstallKind.TAR, InstallKind.DMG):
            self._record_outcome("started")
            self._start_apply()
            return
        if kind is InstallKind.INNO:
            answer = QMessageBox.question(
                self, self.tr("Mise à jour d'Azimut"),
                self.tr("L'installeur va s'ouvrir et fermer Azimut. Continuer ?"),
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                QMessageBox.StandardButton.No)
            if answer != QMessageBox.StandardButton.Yes:
                return
            # Un petit second processus attend la fin d'Azimut avant de lancer
            # l'installeur : les fichiers n'étaient pas encore libérés quand Inno
            # démarrait, et SmartScreen pouvait apparaître derrière la fenêtre.
            argv = [sys.executable]
            if not getattr(sys, "frozen", False):
                argv.append(str(Path(sys.argv[0]).resolve()))
            argv += ["--apply-update", str(path), str(os.getpid()),
                     str(asset.size), asset.sha256]
            try:
                detached = QProcess.startDetached(argv[0], argv[1:])
                started = detached[0] if isinstance(detached, tuple) else bool(detached)
            except (OSError, RuntimeError):
                started = False
            if not started:
                self._record_outcome("failed", "handoff_installer_failed")
                QMessageBox.warning(
                    self, self.tr("Mise à jour d'Azimut"),
                    self.tr("L'installeur n'a pas pu être ouvert. Ouvrez le dossier et lancez-le manuellement."))
                self._open_folder(path.parent)
                return
            self._record_outcome("started")
            QApplication.quit()
            return
        if kind is InstallKind.DMG:
            if QDesktopServices.openUrl(QUrl.fromLocalFile(str(path))):
                self._record_outcome("started")
                return
            self._record_outcome("failed", "handoff_dmg_failed")
            QMessageBox.warning(
                self, self.tr("Mise à jour d'Azimut"),
                self.tr("Le DMG n'a pas pu être ouvert. Ouvrez le dossier et lancez-le manuellement."))
            self._open_folder(path.parent)
            return
        if kind in (InstallKind.DEB, InstallKind.RPM):
            answer = QMessageBox.question(
                self, self.tr("Mise à jour d'Azimut"),
                self.tr("Le paquet va s'ouvrir dans le centre de logiciels. Continuer ?"),
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                QMessageBox.StandardButton.No)
            if answer != QMessageBox.StandardButton.Yes:
                return
            if QDesktopServices.openUrl(QUrl.fromLocalFile(str(path))):
                self._record_outcome("started")
                return
            self._record_outcome("failed", "handoff_software_center_failed")
            QMessageBox.information(
                self, self.tr("Mise à jour d'Azimut"),
                self.tr("Le paquet a été téléchargé. Installez-le avec le centre de logiciels de votre système."))
            self._open_folder(path.parent)
            return
        if not self._open_folder(path.parent):
            return
        self._record_outcome("started")
        if kind in (InstallKind.PORTABLE, InstallKind.APPIMAGE, InstallKind.TAR):
            QMessageBox.information(
                self, self.tr("Mise à jour d'Azimut"),
                self.tr("Fermez Azimut avant de remplacer l'ancienne version."))

    def _start_apply(self) -> None:
        if (self._applying or self._downloaded is None or self.check_result is None
                or self.manifest is None):
            return
        self._applying = True
        self._apply_percent = 0
        self.install_button.setEnabled(False)
        self.close_button.setEnabled(False)
        self.progress.setAccessibleName(self.tr("Progression de l'installation"))
        self.progress.setRange(0, 0)
        self.progress.show()
        self.status_label.setText(self.tr("Installation de la mise à jour…"))
        self.status_label.show()
        threading.Thread(target=self._apply_worker, name="azimut-update-apply",
                         daemon=True).start()

    def _emit_apply_progress(self, stage: str, done: int, total: int) -> None:
        """Callback du fil d'installation : émet un signal vers l'interface."""
        if not self._closing:
            self.applyProgress.emit(stage, done, total)

    def _on_apply_progress(self, stage: str, done: int, total: int) -> None:
        if self._closing or not (self._applying or self._verifying):
            return
        labels = {
            "verify": self.tr("Vérification du fichier…"),
            "copy": self.tr("Copie des fichiers…"),
            "extract": self.tr("Extraction des fichiers…"),
            "verify_installed": self.tr("Vérification du fichier…"),
        }
        self.status_label.setText(labels.get(stage, self.tr("Installation de la mise à jour…")))
        self.status_label.show()
        bounds = _APPLY_STAGE_RANGES.get(stage)
        if bounds is not None and total > 0 and done >= 0:
            low, high = bounds
            percent = low + round((high - low) * min(1.0, done / total))
            self._apply_percent = max(self._apply_percent, min(high, percent))
            if self.progress.minimum() != 0 or self.progress.maximum() != 100:
                self.progress.setRange(0, 100)
            self.progress.setValue(max(0, min(100, self._apply_percent)))
        else:
            if self.progress.maximum() != 0 or self.progress.minimum() != 0:
                self.progress.setRange(0, 0)
        self.progress.show()

    def _apply_worker(self) -> None:
        if self._downloaded is None or self.check_result is None or self.manifest is None:
            if not self._closing:
                self.applyFinished.emit(False, "")
            return
        path = self._downloaded
        result = self.check_result
        asset = result.asset
        target = result.target
        version = self.manifest.version_text
        try:
            if asset is None:
                raise UpdateApplyError("Paquet introuvable.", code="apply_source_invalid")
            new_executable = _apply_downloaded_package(
                path, target, asset, version, downgrade=self.is_downgrade,
                progress=self._emit_apply_progress)
        except UpdateError as exc:
            self.service.record_update_outcome(version, "failed", exc.code)
            if not self._closing:
                self.applyFinished.emit(False, _translated_error(exc))
        except Exception:
            log.exception("Échec inattendu de l'application de la mise à jour")
            self.service.record_update_outcome(version, "failed", "apply_failed")
            if not self._closing:
                self.applyFinished.emit(False, "")
        else:
            self.service.discard_download(version)
            self.service.record_update_outcome(version, "done")
            if not self._closing:
                self.applyFinished.emit(True, str(new_executable))

    def _on_apply_finished(self, success: bool, payload: str) -> None:
        self._applying = False
        self.close_button.setEnabled(True)
        if success:
            self._restart_after_update(payload)
            return
        progress = getattr(self, "progress", None)
        if progress is not None:
            progress.hide()
            progress.setRange(0, 100)
            progress.setValue(0)
        self.status_label.hide()
        if self._auto_apply and self.check_result is not None:
            # Après un échec automatique, le bouton suivant propose le handoff manuel
            # (ouvrir le DMG ou le dossier) au lieu de retenter la même installation.
            self._auto_apply = False
            self.install_button.setText(_install_label(self.check_result.target.kind))
        self.install_button.setEnabled(True)
        self.install_close_button.hide()
        self.later_button.hide()
        self.close_button.show()
        self._update_install_availability()
        detail = payload or self.tr("Erreur inconnue.")
        plain_message(
            self, QMessageBox.Icon.Warning, self.tr("Mise à jour d'Azimut"),
            self.tr("L'installation n'a pas pu être terminée : {message}").format(
                message=detail))

    def _restart_after_update(self, executable: str) -> None:
        """Lance la nouvelle version et garde la fenêtre jusqu'à son premier affichage.

        L'ancienne version reste visible pendant le démarrage de la nouvelle (qui peut
        être long sur un PC lent) et lui laisse le verrou d'instance. Le marqueur écrit
        par la nouvelle version dès sa fenêtre affichée autorise la fermeture.
        """
        ready_path: Path | None = None
        # Les versions antérieures à l'option interne --update-ready la refusent : pour
        # une réinstallation d'ancienne version, on relance sans attendre de marqueur.
        if not self.is_downgrade:
            try:
                ready_dir = Path(tempfile.mkdtemp(prefix="azimut-update-ready-"))
                ready_path = ready_dir / "ready"
                self.destroyed.connect(
                    lambda _obj=None, path=ready_dir: shutil.rmtree(path, ignore_errors=True))
            except OSError:
                ready_path = None
        args = ["--update-ready", str(ready_path)] if ready_path is not None else []
        launched = False
        pid = 0
        try:
            detached = QProcess.startDetached(executable, args)
            if isinstance(detached, tuple):
                launched = bool(detached[0])
                if len(detached) > 1:
                    try:
                        pid = int(detached[1] or 0)
                    except (TypeError, ValueError):
                        pid = 0
            else:
                launched = bool(detached)
        except (OSError, RuntimeError, TypeError, ValueError):
            launched = False
        if not launched:
            if ready_path is not None:
                shutil.rmtree(ready_path.parent, ignore_errors=True)
            self.status_label.hide()
            self.progress.hide()
            self.install_button.hide()
            self.close_button.show()
            QMessageBox.information(
                self, self.tr("Mise à jour d'Azimut"),
                self.tr("Mise à jour installée. Redémarrez Azimut."))
            return
        # La nouvelle version doit pouvoir prendre le verrou d'instance à son démarrage.
        try:
            self._restart_had_lock = bool(launcher_cli.release_current_instance_lock())
        except Exception:
            self._restart_had_lock = False
            log.debug("Verrou d'instance non libéré avant la relance", exc_info=True)
        self._restarting = True
        self.close_button.setEnabled(False)
        self.later_button.setEnabled(False)
        self.skip_button.setEnabled(False)
        self.status_label.setText(self.tr("Mise à jour installée. Redémarrage…"))
        self.status_label.show()
        self.progress.setRange(0, 0)
        self.progress.show()
        self._ready_path = ready_path
        self._restart_pid = pid
        self._restart_started = time.monotonic()
        if ready_path is None:
            self._finish_restart()
            return
        timer = QTimer(self)
        timer.setInterval(_RESTART_POLL_MS)
        timer.timeout.connect(self._poll_restart_ready)
        timer.start()
        self._restart_timer = timer

    def _poll_restart_ready(self) -> None:
        if self._closing or not self._restarting:
            return
        ready = self._ready_path
        status = launcher_cli.read_update_ready_marker(ready)
        if status == "failed":
            self._restart_failed()
            return
        if status == "ready":
            self._finish_restart()
            return
        if self._restart_pid > 0 and _restart_process_exited(self._restart_pid):
            self._restart_failed()
            return
        if time.monotonic() - self._restart_started >= RESTART_READY_TIMEOUT_S:
            log.warning("La nouvelle version n'a pas affiché sa fenêtre dans le délai imparti")
            self._finish_restart()

    def _stop_restart_timer(self) -> None:
        timer = self._restart_timer
        self._restart_timer = None
        if timer is not None:
            timer.stop()
            timer.deleteLater()

    def _cleanup_ready_marker(self) -> None:
        ready = self._ready_path
        self._ready_path = None
        if ready is not None:
            shutil.rmtree(ready.parent, ignore_errors=True)

    def _finish_restart(self) -> None:
        self._stop_restart_timer()
        self._cleanup_ready_marker()
        # Un dialogue modal dont closeEvent() refuse la fermeture empêche
        # QApplication.quit() de terminer la boucle : on le rend fermable et on l'accepte
        # explicitement avant de quitter.
        self._restarting = False
        self._closing = True
        self._cancel.set()
        self._availability_timer.stop()
        self.accept()
        QApplication.quit()

    def _restart_failed(self) -> None:
        self._stop_restart_timer()
        self._cleanup_ready_marker()
        self._restart_pid = 0
        self._restarting = False
        if self._restart_had_lock:
            self._restart_had_lock = False
            try:
                launcher_cli.reacquire_current_instance_lock()
            except Exception:
                log.debug("Verrou d'instance non repris après l'échec", exc_info=True)
        self.status_label.hide()
        self.progress.hide()
        self.install_button.hide()
        self.close_button.show()
        self.close_button.setEnabled(True)
        QMessageBox.information(
            self, self.tr("Mise à jour d'Azimut"),
            self.tr("Mise à jour installée. Redémarrez Azimut."))

    def reject(self) -> None:
        """Ferme la boîte sans laisser le fil de téléchargement émettre vers un objet détruit."""
        if self._applying or self._restarting:
            return
        self._closing = True
        self._cancel.set()
        self._availability_timer.stop()
        super().reject()

    def closeEvent(self, event) -> None:  # noqa: N802 - API Qt
        if self._applying or self._restarting:
            event.ignore()
            return
        self._closing = True
        self._cancel.set()
        self._availability_timer.stop()
        super().closeEvent(event)


class ScheduledInstallDialog(GlassDialog):
    """Installe à la fermeture la mise à jour programmée, avec progression."""

    applyProgress = Signal(str, int, int)
    applyFinished = Signal(bool, str)

    def __init__(self, parent: QWidget | None, service: UpdateService,
                 pending: PendingInstall, target: InstallTarget) -> None:
        super().__init__(parent)
        self.service = service
        self.pending = pending
        self.target = target
        self.succeeded = False
        self._running = False
        self._closing = False
        self._apply_percent = 0
        title = QCoreApplication.translate("UpdateDialog", "Mise à jour d'Azimut")
        subtitle = QCoreApplication.translate(
            "UpdateDialog",
            "La version {version} sera installée à la fermeture d'Azimut."
        ).format(version=pending.version_text)
        self.setWindowTitle(title)
        self.setModal(True)
        self.setMinimumWidth(480)

        layout = QVBoxLayout(self)
        layout.setContentsMargins(20, 18, 20, 16)
        layout.setSpacing(12)
        self.header = DialogHeader(title, subtitle, "download")
        layout.addWidget(self.header)
        self.progress = LiquidProgressBar()
        self.progress.setRange(0, 0)
        self.progress.setTextVisible(True)
        self.progress.setAccessibleName(QCoreApplication.translate(
            "UpdateDialog", "Progression de l'installation"))
        self.progress.show()
        layout.addWidget(self.progress)
        self.status_label = QLabel(QCoreApplication.translate(
            "UpdateDialog", "Installation de la mise à jour…"))
        self.status_label.setTextFormat(Qt.TextFormat.PlainText)
        self.status_label.setProperty("role", "muted")
        self.status_label.setWordWrap(True)
        layout.addWidget(self.status_label)
        self.error_label = QLabel("")
        self.error_label.setTextFormat(Qt.TextFormat.PlainText)
        self.error_label.setWordWrap(True)
        self.error_label.hide()
        layout.addWidget(self.error_label)
        self.close_button = QPushButton(QCoreApplication.translate("UpdateDialog", "Fermer"))
        self.close_button.setProperty("kind", "secondary")
        self.close_button.clicked.connect(self.reject)
        self.close_button.hide()
        buttons = QHBoxLayout()
        buttons.addStretch(1)
        buttons.addWidget(self.close_button)
        layout.addLayout(buttons)
        self.applyProgress.connect(self._on_apply_progress)
        self.applyFinished.connect(self._on_apply_finished)
        self.adjustSize()

    def start(self) -> None:
        """Lance l'installation hors du fil de l'interface."""
        if self._running:
            return
        self._running = True
        threading.Thread(target=self._apply_worker, name="azimut-update-close-apply",
                         daemon=True).start()

    def _emit_apply_progress(self, stage: str, done: int, total: int) -> None:
        if not self._closing:
            self.applyProgress.emit(stage, done, total)

    def _on_apply_progress(self, stage: str, done: int, total: int) -> None:
        if self._closing or not self._running:
            return
        labels = {
            "verify": QCoreApplication.translate("UpdateDialog", "Vérification du fichier…"),
            "copy": QCoreApplication.translate("UpdateDialog", "Copie des fichiers…"),
            "extract": QCoreApplication.translate("UpdateDialog", "Extraction des fichiers…"),
            "verify_installed": QCoreApplication.translate(
                "UpdateDialog", "Vérification du fichier…"),
        }
        self.status_label.setText(labels.get(
            stage, QCoreApplication.translate("UpdateDialog", "Installation de la mise à jour…")))
        bounds = _APPLY_STAGE_RANGES.get(stage)
        if bounds is not None and total > 0 and done >= 0:
            low, high = bounds
            percent = low + round((high - low) * min(1.0, done / total))
            self._apply_percent = max(self._apply_percent, min(high, percent))
            if self.progress.minimum() != 0 or self.progress.maximum() != 100:
                self.progress.setRange(0, 100)
            self.progress.setValue(max(0, min(100, self._apply_percent)))
        elif self.progress.maximum() != 0 or self.progress.minimum() != 0:
            self.progress.setRange(0, 0)

    def _apply_worker(self) -> None:
        try:
            new_executable = _apply_downloaded_package(
                self.pending.path, self.target, self.pending.asset,
                self.pending.version_text, downgrade=self.pending.downgrade,
                progress=self._emit_apply_progress)
        except UpdateError as exc:
            self.service.record_update_outcome(self.pending.version_text, "failed", exc.code)
            if not self._closing:
                self.applyFinished.emit(False, _translated_error(exc))
        except Exception:                              # noqa: BLE001 - dernier rempart du fil
            log.exception("Échec inattendu de la mise à jour programmée")
            self.service.record_update_outcome(self.pending.version_text, "failed", "apply_failed")
            if not self._closing:
                self.applyFinished.emit(False, "")
        else:
            self.service.discard_download(self.pending.version_text)
            self.service.record_update_outcome(self.pending.version_text, "done")
            if not self._closing:
                self.applyFinished.emit(True, str(new_executable))

    def _on_apply_finished(self, success: bool, payload: str) -> None:
        self._running = False
        if success:
            self.succeeded = True
            self._closing = True
            self.accept()
            return
        self.progress.hide()
        self.status_label.hide()
        detail = payload or QCoreApplication.translate("UpdateController", "Erreur inconnue.")
        self.error_label.setText(QCoreApplication.translate(
            "UpdateDialog", "L'installation n'a pas pu être terminée : {message}"
        ).format(message=detail))
        self.error_label.show()
        self.close_button.show()
        self.close_button.setEnabled(True)
        self.adjustSize()

    def reject(self) -> None:
        if self._running:
            return
        self._closing = True
        super().reject()

    def closeEvent(self, event) -> None:  # noqa: N802 - API Qt
        if self._running:
            event.ignore()
            return
        self._closing = True
        super().closeEvent(event)


def _portable_update_argv(pending: PendingInstall, target: InstallTarget) -> list[str] | None:
    """Arguments de l'aide qui installe l'archive portable après la fermeture d'Azimut."""
    if target.install_path is None or target.install_root is None:
        return None
    argv = [sys.executable]
    if not getattr(sys, "frozen", False):
        argv.append(str(Path(sys.argv[0]).resolve()))
    argv += ["--apply-portable-update", str(pending.path), str(os.getpid()),
             str(pending.asset.size), pending.asset.sha256, pending.version_text,
             str(target.install_path), str(target.install_root), "norestart"]
    return argv


def _pending_update_problem(pending: PendingInstall, target: InstallTarget) -> str | None:
    """Code d'erreur stable si le plan programmé ne correspond plus à l'installation."""
    if target.kind is not pending.kind:
        return "download_asset_mismatch"
    if (target.asset_key is not None and pending.asset_key
            and target.asset_key != pending.asset_key):
        return "download_asset_mismatch"
    if pending.kind is InstallKind.APPIMAGE:
        return "apply_target_missing" if target.install_path is None else None
    if pending.kind in (InstallKind.TAR, InstallKind.DMG):
        if target.install_path is None or target.install_root is None:
            return "apply_target_missing"
        return None
    if pending.kind in (InstallKind.DEB, InstallKind.RPM):
        return "apply_target_missing" if target.install_path is None else None
    if pending.kind is InstallKind.PORTABLE:
        if target.install_path is None or target.install_root is None:
            return "apply_target_missing"
        if (target.install_path.name.lower() != "azimut.exe"
                or target.install_path.parent != target.install_root
                or not target.install_root.is_dir()):
            return "apply_target_invalid"
        return None
    return "apply_target_invalid"


def _pending_package_problem(pending: PendingInstall) -> str | None:
    """Code d'erreur stable si le paquet téléchargé n'est plus utilisable tel quel."""
    try:
        info = os.lstat(pending.path)
    except OSError:
        return "download_file_missing"
    if not stat.S_ISREG(info.st_mode):
        return "download_file_missing"
    if info.st_size != pending.asset.size:
        return "download_size_mismatch"
    return None


def _pending_install_refused(parent: QWidget | None, service: UpdateService,
                             pending: PendingInstall, code: str) -> bool:
    """Efface le plan devenu inapplicable, prévient l'utilisateur et garde Azimut ouvert."""
    service.cancel_pending_install()
    message = QCoreApplication.translate(
        "UpdateDialog", "L'installation n'a pas pu être terminée : {message}"
    ).format(message=_translated_error(UpdateError("", code=code)))
    plain_message(parent, QMessageBox.Icon.Warning,
                  QCoreApplication.translate("UpdateDialog", "Mise à jour d'Azimut"), message)
    return False


def _launch_portable_on_close(parent: QWidget | None, service: UpdateService,
                              pending: PendingInstall,
                              target: InstallTarget) -> bool:
    """Confie l'archive portable à l'aide externe, sans relancer Azimut ensuite."""
    argv = _portable_update_argv(pending, target)
    started = False
    if argv is not None:
        try:
            detached = QProcess.startDetached(argv[0], argv[1:])
            started = detached[0] if isinstance(detached, tuple) else bool(detached)
        except (OSError, RuntimeError):
            started = False
    if not started:
        service.record_update_outcome(
            pending.version_text, "failed", "handoff_installer_failed")
        message = QCoreApplication.translate(
            "UpdateDialog", "L'installation n'a pas pu être terminée : {message}"
        ).format(message=_translated_error(
            UpdateError("", code="handoff_installer_failed")))
        plain_message(parent, QMessageBox.Icon.Warning,
                      QCoreApplication.translate("UpdateDialog", "Mise à jour d'Azimut"), message)
        return False
    service.record_update_outcome(pending.version_text, "started")
    return True


def run_pending_update_on_close(parent: QWidget | None, service: UpdateService) -> bool:
    """Installe la mise à jour programmée à la fermeture d'Azimut.

    Retourne True si la fermeture peut continuer (aucune mise à jour programmée, ou
    installation réussie), False si elle a échoué et que la fenêtre doit rester ouverte
    pour montrer pourquoi.
    """
    pending_lookup = getattr(service, "pending_install", None)
    if not callable(pending_lookup):
        return True
    pending = pending_lookup()
    if pending is None:
        return True
    target = service.target
    problem = _pending_update_problem(pending, target)
    if problem is not None:
        return _pending_install_refused(parent, service, pending, problem)
    package_problem = _pending_package_problem(pending)
    if package_problem is not None:
        return _pending_install_refused(parent, service, pending, package_problem)
    if pending.kind is InstallKind.PORTABLE:
        return _launch_portable_on_close(parent, service, pending, target)
    if pending.kind not in _APPLY_IN_APP_KINDS:
        return _pending_install_refused(parent, service, pending, "apply_target_invalid")
    dialog = ScheduledInstallDialog(parent, service, pending, target)
    try:
        dialog.start()
        dialog.exec()
        return bool(dialog.succeeded)
    finally:
        dialog.deleteLater()


class OlderVersionsDialog(GlassDialog):
    """Choix d'une version antérieure publiée, chargée et vérifiée hors du fil UI."""

    versionsLoaded = Signal(object)
    versionsFailed = Signal(str)
    versionReady = Signal(object)
    versionFailed = Signal(str)

    def __init__(self, parent: QWidget | None, service: UpdateService) -> None:
        super().__init__(parent)
        self.service = service
        self.selected_result: CheckResult | None = None
        self._closing = False
        self._loading = False
        self._checking = False
        self._versions = ()
        title = QCoreApplication.translate("UpdateDialog", "Installer une ancienne version")
        self.setWindowTitle(title)
        self.setModal(True)
        self.setMinimumWidth(480)

        layout = QVBoxLayout(self)
        layout.setContentsMargins(20, 18, 20, 16)
        layout.setSpacing(12)
        self.header = DialogHeader(
            title,
            self.tr("Choisissez une version antérieure à celle qui est installée."),
            "download")
        layout.addWidget(self.header)

        self.status_label = QLabel(self.tr("Chargement des anciennes versions…"))
        self.status_label.setTextFormat(Qt.TextFormat.PlainText)
        self.status_label.setProperty("role", "muted")
        self.status_label.setWordWrap(True)
        layout.addWidget(self.status_label)

        self.version_label = QLabel(self.tr("Version à installer"))
        layout.addWidget(self.version_label)
        self.version_combo = NoWheelComboBox()
        self.version_combo.setEnabled(False)
        self.version_combo.currentIndexChanged.connect(self._on_selection_changed)
        layout.addWidget(self.version_combo)

        top_buttons = QHBoxLayout()
        bottom_buttons = QHBoxLayout()
        self.page_button = QPushButton(
            QCoreApplication.translate("UpdateDialog", "Ouvrir la page de téléchargement"))
        self.page_button.setProperty("kind", "secondary")
        self.page_button.clicked.connect(self._open_page)
        self.retry_button = QPushButton(self.tr("Réessayer"))
        self.retry_button.setProperty("kind", "secondary")
        self.retry_button.clicked.connect(self._load_versions)
        self.retry_button.hide()
        self.close_button = QPushButton(QCoreApplication.translate("UpdateDialog", "Fermer"))
        self.close_button.setProperty("kind", "secondary")
        self.close_button.clicked.connect(self.reject)
        self.install_button = QPushButton(self.tr("Installer cette version"))
        self.install_button.setProperty("kind", "primary")
        self.install_button.clicked.connect(self._install_selected)
        self.install_button.setEnabled(False)
        self.install_button.hide()
        top_buttons.addWidget(self.page_button)
        top_buttons.addStretch(1)
        bottom_buttons.addStretch(1)
        bottom_buttons.addWidget(self.close_button)
        bottom_buttons.addWidget(self.retry_button)
        bottom_buttons.addWidget(self.install_button)
        layout.addLayout(top_buttons)
        layout.addLayout(bottom_buttons)

        self.versionsLoaded.connect(self._on_versions_loaded)
        self.versionsFailed.connect(self._on_versions_failed)
        self.versionReady.connect(self._on_version_ready)
        self.versionFailed.connect(self._on_version_failed)
        self._load_versions()

    def _load_versions(self) -> None:
        if self._closing or self._loading or self._checking:
            return
        self._loading = True
        self.retry_button.hide()
        self.install_button.hide()
        self.install_button.setEnabled(False)
        self.version_combo.clear()
        self.version_combo.setEnabled(False)
        self.status_label.setText(self.tr("Chargement des anciennes versions…"))
        self.status_label.show()
        threading.Thread(target=self._load_worker, name="azimut-old-versions",
                         daemon=True).start()

    def _load_worker(self) -> None:
        try:
            versions = self.service.list_older_versions()
        except UpdateError as exc:
            if not self._closing:
                self.versionsFailed.emit(_translated_error(exc))
        except Exception:                              # noqa: BLE001 - dernier rempart du fil
            log.exception("Chargement des anciennes versions impossible")
            if not self._closing:
                self.versionsFailed.emit("")
        else:
            if not self._closing:
                self.versionsLoaded.emit(versions)

    def _on_versions_loaded(self, versions: object) -> None:
        if self._closing:
            return
        self._loading = False
        self._versions = tuple(versions) if versions else ()
        if not self._versions:
            self.status_label.setText(self.tr("Aucune version plus ancienne n'est publiée."))
            self.status_label.show()
            return
        for item in self._versions:
            date = _date_text(getattr(item, "published_at", ""))
            label = (f"{item.version_text} — {date}" if date else str(item.version_text))
            self.version_combo.addItem(label, item.version_text)
        self.version_combo.setEnabled(True)
        self.install_button.show()
        self.install_button.setEnabled(self.version_combo.count() > 0)
        self.status_label.hide()

    def _on_versions_failed(self, message: str) -> None:
        if self._closing:
            return
        self._loading = False
        self.retry_button.show()
        self.version_combo.setEnabled(False)
        self.install_button.hide()
        detail = message or QCoreApplication.translate("UpdateController", "Erreur inconnue.")
        self.status_label.setText(
            self.tr("Impossible de charger les anciennes versions : {message}")
            .format(message=detail))
        self.status_label.show()

    def _on_selection_changed(self, _index: int) -> None:
        if self._loading or self._checking:
            return
        self.install_button.setEnabled(self.version_combo.currentData() is not None)
        if self.status_label.isVisible() and self._versions:
            self.status_label.hide()

    def _install_selected(self) -> None:
        if self._closing or self._loading or self._checking:
            return
        version_text = self.version_combo.currentData()
        if not isinstance(version_text, str) or not version_text:
            return
        self._checking = True
        self.install_button.setEnabled(False)
        self.retry_button.hide()
        self.version_combo.setEnabled(False)
        self.status_label.setText(self.tr("Vérification de la version…"))
        self.status_label.show()
        threading.Thread(target=self._check_worker, args=(version_text,),
                         name="azimut-old-version-check", daemon=True).start()

    def _check_worker(self, version_text: str) -> None:
        try:
            result = self.service.check_older_version(version_text)
        except UpdateError as exc:
            if not self._closing:
                self.versionFailed.emit(_translated_error(exc))
        except Exception:                              # noqa: BLE001 - dernier rempart du fil
            log.exception("Vérification de l'ancienne version impossible")
            if not self._closing:
                self.versionFailed.emit("")
        else:
            if not self._closing:
                self.versionReady.emit(result)

    def _on_version_failed(self, message: str) -> None:
        if self._closing:
            return
        self._checking = False
        self.version_combo.setEnabled(True)
        self.install_button.setEnabled(self.version_combo.currentData() is not None)
        detail = message or QCoreApplication.translate("UpdateController", "Erreur inconnue.")
        self.status_label.setText(
            self.tr("Impossible de vérifier cette version : {message}").format(message=detail))
        self.status_label.show()

    def _on_version_ready(self, result: object) -> None:
        if self._closing:
            return
        self._checking = False
        self.selected_result = result  # type: ignore[assignment]
        self._closing = True
        self.accept()

    def _open_page(self) -> None:
        QDesktopServices.openUrl(QUrl(RELEASES_URL))

    def reject(self) -> None:
        self._closing = True
        super().reject()

    def closeEvent(self, event) -> None:  # noqa: N802 - API Qt
        self._closing = True
        super().closeEvent(event)


class UpdateController(QObject):
    """Lance les vérifications hors du fil de l'interface et présente le résultat."""

    checked = Signal(object, bool)
    failed = Signal(str, bool)
    manual = Signal(object, bool)

    def __init__(self, parent: QWidget | None, *, service: UpdateService | None = None,
                 busy_provider: Callable[[], bool] | None = None,
                 require_welcome: bool = True) -> None:
        super().__init__(parent)
        self._parent = parent
        self._prefs = service.prefs if service is not None else Preferences.instance()
        self.service = service or UpdateService(self._prefs)
        self._busy_provider = busy_provider
        self._require_welcome = require_welcome
        self._running = False
        self._cursor = False
        self._pending_manual = False
        # Une seule file : ("check", CheckResult | None, manuel) ou
        # ("manual", Manifest, manuel). Deux files séparées pouvaient se perdre
        # mutuellement en arrêtant le même timer.
        self._deferred: tuple[str, object, bool] | None = None
        self._deferred_timer = QTimer(self)
        self._deferred_timer.setSingleShot(True)
        self._deferred_timer.setInterval(5 * 60 * 1000)
        self._deferred_timer.timeout.connect(self._retry_deferred)
        # La vérification automatique ne doit pas s'arrêter à la première session :
        # le service applique lui-même la limite de 24 h.
        self._periodic = QTimer(self)
        self._periodic.setInterval(6 * 60 * 60 * 1000)
        self._periodic.timeout.connect(self._periodic_check)
        self._periodic.start()
        self._outcome_timer = QTimer(self)
        self._outcome_timer.setSingleShot(True)
        self._outcome_timer.setInterval(1500)
        self._outcome_timer.timeout.connect(self.show_pending_outcome)
        if parent is not None:
            self._outcome_timer.start()
        self.checked.connect(self._on_checked)
        self.failed.connect(self._on_failed)
        self.manual.connect(self._on_manual)

    def show_pending_outcome(self) -> None:
        """Affiche une seule fois le résultat de la mise à jour précédente."""
        if isinstance(self._parent, QWidget):
            if (not self._parent.isVisible() or self._running
                    or QApplication.activeModalWidget() is not None
                    or (self._busy_provider is not None and self._busy_provider())):
                self._outcome_timer.start()
                return
        pending = getattr(self.service, "pending_update_outcome", None)
        if not callable(pending):
            return
        outcome = pending()
        if not outcome:
            return
        clear = getattr(self.service, "clear_update_outcome", None)
        if callable(clear):
            clear()
        status = str(outcome.get("status", ""))
        version = str(outcome.get("version", ""))
        message = str(outcome.get("message", "") or "")
        if status == "started":
            try:
                if Version(self.service.current_version) >= Version(version):
                    status = "done"
            except InvalidVersion:
                log.debug("Version enregistrée invalide dans le résultat de mise à jour")
        if status == "done":
            QMessageBox.information(
                self._parent, self.tr("Mises à jour"),
                self.tr("Azimut utilise maintenant la version {version}.").format(
                    version=version))
        elif status == "failed":
            detail = message
            if _is_error_code(message):
                translated = _translated_error(UpdateError("", code=message))
                if translated:
                    detail = translated
            detail = detail or self.tr("Erreur inconnue.")
            plain_message(
                self._parent, QMessageBox.Icon.Warning, self.tr("Mises à jour"),
                self.tr("L'installation de la version {version} a échoué : {message}").format(
                    version=version, message=detail))
        elif status == "started":
            QMessageBox.information(
                self._parent, self.tr("Mises à jour"),
                self.tr("L'installation de la version {version} a été lancée.").format(
                    version=version))

    def check(self, manual: bool = False) -> bool:
        """Démarre une vérification ; ``manual`` ignore le délai et l'opt-out."""
        if self._running:
            # Un clic manuel pendant une vérification automatique ne doit pas être perdu :
            # le résultat en cours sera présenté comme demandé par l'utilisateur.
            if manual:
                self._pending_manual = True
            return False
        if not manual:
            if os.environ.get("AZIMUT_NO_UPDATE_CHECK") == "1":
                return False
            if self._require_welcome and not bool(self._prefs.get("welcome_seen", False)):
                return False
        self._running = True
        if manual:
            QApplication.setOverrideCursor(Qt.CursorShape.WaitCursor)
            self._cursor = True
        threading.Thread(target=self._run, args=(manual,),
                         name="azimut-update-check", daemon=True).start()
        return True

    def _run(self, manual: bool) -> None:
        try:
            result = self.service.check(manual=manual)
        except ManualUpdateRequired as exc:
            self.manual.emit(exc.manifest, manual)
        except UpdateError as exc:
            self.failed.emit(_translated_error(exc), manual)
        except Exception:                              # noqa: BLE001 - dernier rempart du fil
            log.exception("Vérification de mise à jour impossible")
            self.failed.emit("", manual)
        else:
            self.checked.emit(result, manual)

    def _finish(self) -> None:
        self._running = False
        if self._cursor:
            QApplication.restoreOverrideCursor()
            self._cursor = False

    def _periodic_check(self) -> None:
        if not self._running:
            self.check(manual=False)

    def _retry_deferred(self) -> None:
        """Représente un résultat arrivé pendant un traitement ou une modale."""
        if self._running:
            self._deferred_timer.start()
            return
        if self._deferred is None:
            return
        kind, payload, manual = self._deferred
        self._deferred = None
        if kind == "manual":
            self._on_manual(payload, manual)
        else:
            self._on_checked(payload, manual)

    def _take_pending_manual(self) -> bool:
        """Consomme un clic manuel arrivé pendant une vérification déjà en cours."""
        pending = self._pending_manual
        self._pending_manual = False
        return pending

    def _on_checked(self, result: object, manual: bool) -> None:
        self._finish()
        # Toujours consommer le drapeau, même si ce résultat était déjà manuel :
        # sinon un second clic resterait actif pour la vérification suivante.
        manual = self._take_pending_manual() or manual
        if result is None:
            if manual:
                self._deferred = None
                self._deferred_timer.stop()
                status = getattr(self.service, "last_check_status", None)
                if status in IGNORED_CHECK_STATUSES:
                    QMessageBox.information(
                        self._parent, self.tr("Mises à jour"),
                        self.tr("Aucune mise à jour n'a été retenue : la release publiée a été "
                                "ignorée (date ou version incohérente)."))
                else:
                    QMessageBox.information(self._parent, self.tr("Mises à jour"),
                                            self.tr("Azimut est à jour."))
            # Une vérification automatique « rien à faire » (délai de 24 h) ne doit pas
            # annuler une notification différée qui attend la fin d'un traitement.
            return
        if not manual:
            if self._deferred is not None and self._deferred[0] == "manual":
                # Une mise à jour manuelle en attente est plus urgente qu'un résultat normal,
                # y compris une version déjà programmée à la fermeture.
                return
            # Une mise à jour déjà programmée à la fermeture n'est pas reproposée par
            # une vérification automatique : une vérification manuelle reste possible.
            pending_lookup = getattr(self.service, "pending_install", None)
            if callable(pending_lookup):
                try:
                    pending = pending_lookup()
                except Exception:
                    log.debug("Mise à jour programmée illisible", exc_info=True)
                    pending = None
                if (pending is not None
                        and pending.version_text == result.manifest.version_text):
                    deferred = self._deferred
                    if deferred is None:
                        self._deferred_timer.stop()
                    elif deferred[0] == "check":
                        # Ne retirer que la vérification différée de cette même version.
                        deferred_manifest = getattr(deferred[1], "manifest", None)
                        if (getattr(deferred_manifest, "version_text", None)
                                == result.manifest.version_text):
                            self._deferred = None
                            self._deferred_timer.stop()
                    log.info("Mise à jour %s déjà programmée à la fermeture d'Azimut",
                             result.manifest.version_text)
                    return
            if result.asset is None:                   # plateforme non couverte : page en manuel
                self._deferred = None
                self._deferred_timer.stop()
                log.info("Mise à jour %s sans paquet pour cette installation",
                         result.manifest.version_text)
                return
            if (self._busy_provider is not None and self._busy_provider()) \
                    or QApplication.activeModalWidget() is not None:
                self._deferred = ("check", result, manual)
                self._deferred_timer.start()
                log.info("Mise à jour disponible, notification différée : activité en cours")
                return
        self._deferred = None
        self._deferred_timer.stop()
        dialog = UpdateDialog(self._parent, self.service, result,  # type: ignore[arg-type]
                              busy_provider=self._busy_provider)
        try:
            dialog.exec()
        finally:
            delete_later = getattr(dialog, "deleteLater", None)
            if callable(delete_later):
                delete_later()

    def _on_failed(self, message: str, manual: bool) -> None:
        self._finish()
        manual = self._take_pending_manual() or manual
        if not manual:
            log.warning("Vérification de mise à jour impossible : %s", message or "erreur inconnue")
            return
        detail = message or self.tr("Erreur inconnue.")
        box, retry, page = _check_failure_box(self._parent, detail)
        box.exec()
        clicked = box.clickedButton()
        box.deleteLater()
        if clicked is page:
            QDesktopServices.openUrl(QUrl(RELEASES_URL))
        elif clicked is retry:
            self.check(manual=True)

    def _on_manual(self, manifest: object, manual: bool) -> None:
        self._finish()
        manual = self._take_pending_manual() or manual
        if not manual and ((self._busy_provider is not None and self._busy_provider())
                           or QApplication.activeModalWidget() is not None):
            self._deferred = ("manual", manifest, manual)
            self._deferred_timer.start()
            return
        self._deferred = None
        self._deferred_timer.stop()
        dialog = UpdateDialog(self._parent, self.service, None,
                              manifest=manifest, manual_required=True,  # type: ignore[arg-type]
                              busy_provider=self._busy_provider)
        try:
            dialog.exec()
        finally:
            delete_later = getattr(dialog, "deleteLater", None)
            if callable(delete_later):
                delete_later()
