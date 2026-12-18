"""Interface des mises à jour : dialogue de version, téléchargement et handoff natif.

Le téléchargement est effectué dans un fil ; l'interface ne fait qu'afficher la
progression et ouvrir le paquet vérifié. Aucun exécutable téléchargé n'est lancé sans
confirmation explicite, et jamais pendant qu'un module travaille.
"""
from __future__ import annotations

import os
import stat
import sys
import threading
from pathlib import Path
from typing import Callable

from packaging.version import InvalidVersion, Version
from PySide6.QtCore import QCoreApplication, QDate, QLocale, QObject, QProcess, QTimer, QUrl, Qt, Signal
from PySide6.QtGui import QDesktopServices
from PySide6.QtWidgets import (
    QApplication,
    QHBoxLayout,
    QLabel,
    QMessageBox,
    QProgressBar,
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
from azimut.core.updates import (
    RELEASES_URL,
    CancelledError,
    CheckResult,
    InstallKind,
    ManualUpdateRequired,
    Manifest,
    UpdateError,
    UpdateService,
    verify_file,
)
from azimut.ui.controls import HoldConfirmButton
from azimut.ui.glass import GlassDialog
from azimut.ui.widgets import DialogHeader

log = get_logger(__name__)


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
                               InstallKind.PORTABLE):
        return QCoreApplication.translate("UpdateDialog", "Installer et redémarrer")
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


def _translated_error(exc: UpdateError) -> str:
    """Texte affichable d'une erreur du cœur, traduit à partir de son code stable."""
    fallback = str(exc) or QCoreApplication.translate("UpdateController", "Erreur inconnue.")
    code = getattr(exc, "code", "")
    params = getattr(exc, "params", None) or {}
    try:
        if code == "signature_invalid":
            template = QCoreApplication.translate("UpdateErrors", "Signature de mise à jour invalide.")
        elif code == "manifest_size_invalid":
            template = QCoreApplication.translate("UpdateErrors", "Taille de manifeste invalide.")
        elif code == "signature_size_invalid":
            template = QCoreApplication.translate("UpdateErrors", "Taille de signature invalide.")
        elif code == "signature_unreadable":
            template = QCoreApplication.translate("UpdateErrors", "Signature de mise à jour illisible.")
        elif code == "signature_key_id_invalid":
            template = QCoreApplication.translate("UpdateErrors", "Identifiant de clé invalide.")
        elif code == "signature_unknown_key":
            template = QCoreApplication.translate(
                "UpdateErrors", "Cette mise à jour a été signée par une clé inconnue.")
        elif code == "signature_mismatch":
            template = QCoreApplication.translate(
                "UpdateErrors", "La signature de la mise à jour ne correspond pas au manifeste.")
        elif code == "manifest_unreadable":
            template = QCoreApplication.translate("UpdateErrors", "Manifeste de mise à jour illisible.")
        elif code == "manifest_schema_unsupported":
            template = QCoreApplication.translate("UpdateErrors", "Version de manifeste non prise en charge.")
        elif code == "manifest_field_invalid":
            template = QCoreApplication.translate("UpdateErrors", "Champ « {field} » invalide.")
        elif code == "manifest_version_invalid":
            template = QCoreApplication.translate("UpdateErrors", "Version invalide dans « {field} ».")
        elif code == "manifest_published_invalid":
            template = QCoreApplication.translate("UpdateErrors", "Date de publication invalide.")
        elif code == "manifest_notes_url_invalid":
            template = QCoreApplication.translate("UpdateErrors", "Adresse des notes de version invalide.")
        elif code == "manifest_notes_url_foreign":
            template = QCoreApplication.translate(
                "UpdateErrors", "Adresse des notes de version hors du dépôt officiel.")
        elif code == "manifest_no_assets":
            template = QCoreApplication.translate("UpdateErrors", "Aucun fichier publié dans le manifeste.")
        elif code == "manifest_asset_key_invalid":
            template = QCoreApplication.translate("UpdateErrors", "Identifiant de fichier invalide.")
        elif code == "manifest_asset_invalid":
            template = QCoreApplication.translate("UpdateErrors", "Description du fichier « {key} » invalide.")
        elif code == "manifest_asset_name_invalid":
            template = QCoreApplication.translate("UpdateErrors", "Nom de fichier invalide pour « {key} ».")
        elif code == "manifest_asset_name_invalid_generic":
            template = QCoreApplication.translate("UpdateErrors", "Nom de fichier invalide.")
        elif code == "manifest_asset_name_mismatch":
            template = QCoreApplication.translate(
                "UpdateErrors", "Le nom du fichier ne correspond pas à la version publiée.")
        elif code == "manifest_asset_duplicate":
            template = QCoreApplication.translate(
                "UpdateErrors", "Deux fichiers publiés portent le même nom.")
        elif code == "manifest_asset_size_invalid":
            template = QCoreApplication.translate("UpdateErrors", "Taille de fichier invalide pour « {key} ».")
        elif code == "manifest_asset_hash_invalid":
            template = QCoreApplication.translate(
                "UpdateErrors", "Empreinte SHA-256 invalide pour « {key} ».")
        elif code == "manifest_min_client_invalid":
            template = QCoreApplication.translate("UpdateErrors", "Version client minimale invalide.")
        elif code == "manifest_tag_mismatch":
            template = QCoreApplication.translate(
                "UpdateErrors", "Le tag de release ne correspond pas à la version.")
        elif code == "manifest_tag_invalid":
            template = QCoreApplication.translate("UpdateErrors", "Tag de release invalide.")
        elif code == "manual_required":
            template = QCoreApplication.translate(
                "UpdateErrors", "Une mise à jour manuelle est nécessaire.")
        elif code == "net_cert_verify":
            template = QCoreApplication.translate(
                "UpdateErrors", "Le certificat HTTPS du serveur n'a pas pu être vérifié. "
                "Vérifiez la date de l'ordinateur, puis réessayez.")
        elif code == "net_tls":
            template = QCoreApplication.translate(
                "UpdateErrors", "La connexion sécurisée avec le serveur de mises à jour a échoué.")
        elif code == "net_dns":
            template = QCoreApplication.translate(
                "UpdateErrors", "Le nom du serveur de mises à jour n'a pas pu être trouvé (DNS).")
        elif code == "net_timeout":
            template = QCoreApplication.translate(
                "UpdateErrors", "Le serveur de mises à jour ne répond pas (délai dépassé).")
        elif code == "net_refused":
            template = QCoreApplication.translate(
                "UpdateErrors", "La connexion au serveur de mises à jour a été refusée.")
        elif code == "net_unreachable_detail":
            template = QCoreApplication.translate(
                "UpdateErrors", "Le serveur de mises à jour est injoignable ({detail}).")
        elif code == "net_unreachable":
            template = QCoreApplication.translate(
                "UpdateErrors", "Le serveur de mises à jour est injoignable.")
        elif code == "net_redirect_refused":
            template = QCoreApplication.translate(
                "UpdateErrors", "La redirection de mise à jour a été refusée.")
        elif code == "net_http_forbidden":
            template = QCoreApplication.translate(
                "UpdateErrors", "GitHub a refusé la requête de mise à jour (HTTP 403).")
        elif code == "net_http_not_found":
            template = QCoreApplication.translate(
                "UpdateErrors", "Le serveur de mises à jour ne trouve pas le fichier demandé (HTTP 404).")
        elif code == "net_http_too_many":
            template = QCoreApplication.translate(
                "UpdateErrors", "Trop de demandes au serveur de mises à jour (HTTP 429). "
                "Réessayez plus tard.")
        elif code == "net_http_server":
            template = QCoreApplication.translate(
                "UpdateErrors", "Le serveur de mises à jour a renvoyé une erreur (HTTP {status}).")
        elif code == "net_http_status":
            template = QCoreApplication.translate("UpdateErrors", "Réponse HTTP {status}.")
        elif code == "net_response_incomplete":
            template = QCoreApplication.translate("UpdateErrors", "Réponse de mise à jour incomplète.")
        elif code in ("net_content_encoding", "download_content_encoding"):
            template = QCoreApplication.translate("UpdateErrors", "Contenu de mise à jour illisible.")
        elif code == "net_response_unreadable":
            template = QCoreApplication.translate("UpdateErrors", "Réponse de mise à jour illisible.")
        elif code == "net_response_too_large":
            template = QCoreApplication.translate("UpdateErrors", "Réponse de mise à jour trop volumineuse.")
        elif code == "net_url_refused":
            template = QCoreApplication.translate("UpdateErrors", "Adresse de mise à jour refusée.")
        elif code == "download_no_package":
            template = QCoreApplication.translate(
                "UpdateErrors", "Aucun paquet à télécharger pour cette installation.")
        elif code == "download_invalid_size":
            template = QCoreApplication.translate("UpdateErrors", "Taille de paquet invalide.")
        elif code == "download_invalid_name":
            template = QCoreApplication.translate("UpdateErrors", "Nom de paquet invalide.")
        elif code == "download_asset_mismatch":
            template = QCoreApplication.translate(
                "UpdateErrors", "Le paquet ne correspond pas à cette installation.")
        elif code == "download_url_mismatch":
            template = QCoreApplication.translate(
                "UpdateErrors", "L'adresse de téléchargement ne correspond pas au manifeste.")
        elif code == "download_paused":
            template = QCoreApplication.translate(
                "UpdateErrors",
                "Téléchargement en pause après plusieurs échecs réseau. "
                "Réessayez plus tard ; la reprise continuera.")
        elif code == "download_invalid_version":
            template = QCoreApplication.translate("UpdateErrors", "Version de cache invalide.")
        elif code == "download_dir_inaccessible":
            template = QCoreApplication.translate("UpdateErrors", "Le dossier de téléchargement est inaccessible.")
        elif code == "download_replace_failed":
            template = QCoreApplication.translate(
                "UpdateErrors", "L'ancien téléchargement ne peut pas être remplacé.")
        elif code == "download_verify_install_failed":
            template = QCoreApplication.translate(
                "UpdateErrors", "Le paquet vérifié ne peut pas être installé dans le cache.")
        elif code == "download_disk_space":
            template = QCoreApplication.translate(
                "UpdateErrors", "Espace disque insuffisant pour télécharger la mise à jour.")
        elif code == "download_hash_mismatch":
            template = QCoreApplication.translate(
                "UpdateErrors", "L'empreinte SHA-256 du paquet ne correspond pas.")
        elif code == "download_impossible":
            template = QCoreApplication.translate("UpdateErrors", "Téléchargement impossible.")
        elif code == "download_http_status":
            template = QCoreApplication.translate(
                "UpdateErrors", "Réponse HTTP {status} pendant le téléchargement.")
        elif code == "download_network_interrupted":
            template = QCoreApplication.translate(
                "UpdateErrors", "Téléchargement interrompu par le réseau.")
        elif code == "download_write_failed":
            template = QCoreApplication.translate(
                "UpdateErrors", "Le fichier de mise à jour ne peut pas être écrit.")
        elif code == "download_content_unreadable":
            template = QCoreApplication.translate("UpdateErrors", "Contenu de mise à jour illisible.")
        elif code == "download_exceeds_size":
            template = QCoreApplication.translate(
                "UpdateErrors", "Le paquet reçu dépasse la taille annoncée.")
        elif code == "download_finalize_failed":
            template = QCoreApplication.translate(
                "UpdateErrors", "Le fichier de mise à jour n'a pas pu être finalisé.")
        elif code == "download_file_missing":
            template = QCoreApplication.translate(
                "UpdateErrors", "Le fichier de mise à jour est introuvable.")
        elif code == "download_incomplete":
            template = QCoreApplication.translate(
                "UpdateErrors", "Téléchargement incomplet ; reprise en cours.")
        elif code == "download_size_mismatch":
            template = QCoreApplication.translate(
                "UpdateErrors", "Le paquet téléchargé n'a pas la taille annoncée.")
        elif code == "download_unreadable_package":
            template = QCoreApplication.translate(
                "UpdateErrors", "Le paquet téléchargé ne peut pas être relu.")
        elif code == "download_resume_failed":
            template = QCoreApplication.translate(
                "UpdateErrors", "Le téléchargement n'a pas pu reprendre.")
        elif code == "download_cancelled":
            template = QCoreApplication.translate("UpdateErrors", "Téléchargement annulé.")
        elif code == "download_lock_inaccessible":
            template = QCoreApplication.translate(
                "UpdateErrors", "Le verrou du cache de mise à jour est inaccessible.")
        elif code == "download_lock_unavailable":
            template = QCoreApplication.translate(
                "UpdateErrors", "Le verrou du cache de mise à jour est indisponible.")
        elif code == "download_lock_busy":
            template = QCoreApplication.translate(
                "UpdateErrors", "Un autre téléchargement de cette version est déjà en cours.")
        elif code == "catalog_stale":
            template = QCoreApplication.translate(
                "UpdateErrors", "Le catalogue de mise à jour est trop ancien.")
        elif code == "catalog_future":
            template = QCoreApplication.translate(
                "UpdateErrors", "Le catalogue de mise à jour est daté dans le futur.")
        elif code == "catalog_manifest_mismatch":
            template = QCoreApplication.translate(
                "UpdateErrors", "Le manifeste ne correspond pas au catalogue signé.")
        elif isinstance(code, str) and code.startswith("catalog_"):
            template = QCoreApplication.translate(
                "UpdateErrors", "Catalogue de mise à jour invalide.")
        elif code == "apply_target_not_writable":
            template = QCoreApplication.translate(
                "UpdateErrors", "Le dossier d'installation n'est pas accessible en écriture.")
        elif isinstance(code, str) and code.startswith("apply_"):
            template = QCoreApplication.translate(
                "UpdateErrors", "La mise à jour n'a pas pu être installée.")
        else:
            return fallback
        return template.format(**params)
    except (KeyError, ValueError, IndexError):
        return fallback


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
        self._auto_apply = self._can_auto_apply(result)
        # Le bouton « installer » est réévalué chaque seconde : un traitement peut se
        # terminer sans signal auquel ce dialogue serait connecté.
        self._availability_timer = QTimer(self)
        self._availability_timer.setInterval(1000)
        self._availability_timer.timeout.connect(self._update_install_availability)
        if self.manifest is None:
            raise ValueError("UpdateDialog exige un manifeste.")
        self.setWindowTitle(self.tr("Mise à jour d'Azimut"))
        self.setModal(True)
        self.setMinimumWidth(520)

        layout = QVBoxLayout(self)
        layout.setContentsMargins(20, 18, 20, 16)
        layout.setSpacing(12)
        subtitle = (self.tr("La version {version} est disponible.")
                    .format(version=self.manifest.version_text))
        self.header = DialogHeader(self.tr("Mise à jour d'Azimut"), subtitle, "sparkles")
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

        self.progress = QProgressBar()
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
        self.download_button = QPushButton(self.tr("Télécharger la mise à jour"))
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
        bottom_buttons.addWidget(self.install_button)
        layout.addLayout(top_buttons)
        layout.addLayout(bottom_buttons)

        self.close_button.hide()
        self.cancel_button.hide()
        self.install_button.hide()
        if self.manual_required or result is None or result.asset is None:
            self.download_button.hide()
            self.skip_button.hide()
            self.notes_button.setText(self.tr("Ouvrir la page de téléchargement"))
        else:
            self.skip_button.show()
        if (self.service.prefs.get("updates.skipped_version", "")
                == self.manifest.version_text):
            self.skip_button.hide()
        if self.manual_required:
            self.close_button.show()
            self.later_button.hide()
        self.progressChanged.connect(self._on_progress)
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
        self.progress.setRange(0, 0)
        self.progress.show()
        self.status_label.setText(self.tr("Téléchargement en cours…"))
        self.status_label.show()
        self._thread = threading.Thread(target=self._download_worker,
                                        name="azimut-update-download", daemon=True)
        self._thread.start()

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
            # Le marquage système (xattr macOS, Zone.Identifier Windows) peut lancer
            # un sous-processus : il quitte le fil de l'interface.
            try:
                mark_downloaded(Path(path))
            except Exception:                          # noqa: BLE001 - marquage facultatif
                log.exception("Marquage du paquet de mise à jour impossible")
            if not self._closing:
                self.downloadFinished.emit(str(path))

    def _on_progress(self, done: int, total: int) -> None:
        if total <= 0:
            return
        if self.progress.maximum() != 100:
            self.progress.setRange(0, 100)
        self.progress.setValue(min(100, round(100 * done / total)))

    def _on_download_finished(self, path: str) -> None:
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
        self.later_button.hide()
        self.download_button.hide()
        self.close_button.show()
        self.install_button.show()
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
        # Le re-hachage relit 150 à 300 Mo : il se fait hors du fil de l'interface,
        # avec un état visible, pour que la boîte ne paraisse pas figée.
        self._verifying = True
        self.install_button.setEnabled(False)
        self.status_label.setText(self.tr("Vérification du fichier…"))
        self.status_label.show()
        path = self._downloaded
        threading.Thread(target=self._verify_worker,
                         args=(path, asset.size, asset.sha256),
                         name="azimut-update-verify", daemon=True).start()

    def _verify_worker(self, path: Path, size: int, sha256: str) -> None:
        """Relit le paquet hors du fil de l'interface avant le handoff."""
        verified = verify_file(path, size, sha256)
        if not self._closing:
            self.verificationFinished.emit(verified)

    def _on_verification_finished(self, verified: bool) -> None:
        if self._closing:
            return
        self._verifying = False
        if not verified:
            self._install_file_changed()
            return
        self.status_label.clear()
        self.status_label.hide()
        self._update_install_availability()
        self._handoff()

    def _install_file_changed(self) -> None:
        """Le paquet a changé ou disparu : on repart d'un téléchargement propre."""
        QMessageBox.warning(
            self, self.tr("Mise à jour d'Azimut"),
            self.tr("Le fichier téléchargé est incomplet ou a changé. "
                    "Téléchargez à nouveau la mise à jour."))
        self._downloaded = None
        self.install_button.hide()
        self.download_button.show()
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
        if self._auto_apply and kind is InstallKind.PORTABLE:
            target = self.check_result.target
            if (self.manifest is None or target.install_path is None
                    or target.install_root is None):
                return
            answer = QMessageBox.question(
                self, self.tr("Mise à jour d'Azimut"),
                self.tr("La mise à jour va remplacer Azimut et le redémarrer. Continuer ?"),
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                QMessageBox.StandardButton.No)
            if answer != QMessageBox.StandardButton.Yes:
                return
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
                self._record_outcome(
                    "failed",
                    self.tr("L'installeur n'a pas pu être ouvert. Ouvrez le dossier et lancez-le manuellement."))
                QMessageBox.warning(
                    self, self.tr("Mise à jour d'Azimut"),
                    self.tr("L'installeur n'a pas pu être ouvert. Ouvrez le dossier et lancez-le manuellement."))
                self._open_folder(path.parent)
                return
            self._record_outcome("started")
            QApplication.quit()
            return
        if self._auto_apply and kind in (InstallKind.APPIMAGE, InstallKind.TAR, InstallKind.DMG):
            answer = QMessageBox.question(
                self, self.tr("Mise à jour d'Azimut"),
                self.tr("La mise à jour va remplacer Azimut et le redémarrer. Continuer ?"),
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                QMessageBox.StandardButton.No)
            if answer != QMessageBox.StandardButton.Yes:
                return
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
                self._record_outcome(
                    "failed",
                    self.tr("L'installeur n'a pas pu être ouvert. Ouvrez le dossier et lancez-le manuellement."))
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
            self._record_outcome(
                "failed",
                self.tr("Le DMG n'a pas pu être ouvert. Ouvrez le dossier et lancez-le manuellement."))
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
            self._record_outcome(
                "failed",
                self.tr("Le paquet a été téléchargé. Installez-le avec le centre de logiciels de votre système."))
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
        self.install_button.setEnabled(False)
        self.close_button.setEnabled(False)
        self.status_label.setText(self.tr("Installation de la mise à jour…"))
        self.status_label.show()
        threading.Thread(target=self._apply_worker, name="azimut-update-apply",
                         daemon=True).start()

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
            if target.kind is InstallKind.APPIMAGE:
                if target.install_path is None:
                    raise UpdateApplyError("Chemin d'installation introuvable.",
                                           code="apply_target_missing")
                new_executable = apply_appimage_update(
                    path, target.install_path,
                    expected_size=asset.size, expected_sha256=asset.sha256)
            elif target.kind is InstallKind.TAR:
                if target.install_path is None or target.install_root is None:
                    raise UpdateApplyError("Chemin d'installation introuvable.",
                                           code="apply_target_missing")
                new_executable = apply_tar_update(
                    path, target.install_path, target.install_root,
                    expected_size=asset.size, expected_sha256=asset.sha256,
                    expected_version=version)
            elif target.kind is InstallKind.DMG:
                if target.install_path is None or target.install_root is None:
                    raise UpdateApplyError("Chemin d'installation introuvable.",
                                           code="apply_target_missing")
                new_executable = apply_macos_dmg_update(
                    path, target.install_path, target.install_root,
                    expected_size=asset.size, expected_sha256=asset.sha256,
                    expected_version=version,
                    expected_team_id=os.environ.get("AZIMUT_MACOS_TEAM_ID") or None)
            else:
                raise UpdateApplyError("Type d'installation non pris en charge.",
                                       code="apply_target_invalid")
        except UpdateError as exc:
            self.service.record_update_outcome(version, "failed", exc.code)
            if not self._closing:
                self.applyFinished.emit(False, _translated_error(exc))
        except Exception:
            log.exception("Échec inattendu de l'application de la mise à jour")
            self.service.record_update_outcome(version, "failed", "Erreur inconnue")
            if not self._closing:
                self.applyFinished.emit(False, "")
        else:
            self.service.record_update_outcome(version, "done")
            if not self._closing:
                self.applyFinished.emit(True, str(new_executable))

    def _on_apply_finished(self, success: bool, payload: str) -> None:
        self._applying = False
        self.close_button.setEnabled(True)
        if success:
            self.status_label.setText(self.tr("Mise à jour installée. Redémarrage…"))
            launched = False
            try:
                detached = QProcess.startDetached(payload, [])
                launched = detached[0] if isinstance(detached, tuple) else bool(detached)
            except (OSError, RuntimeError):
                launched = False
            if launched:
                QApplication.quit()
                return
            self.status_label.hide()
            self.install_button.hide()
            self.close_button.show()
            QMessageBox.information(
                self, self.tr("Mise à jour d'Azimut"),
                self.tr("Mise à jour installée. Redémarrez Azimut."))
            return
        self.status_label.hide()
        if self._auto_apply and self.check_result is not None:
            # Après un échec automatique, le bouton suivant propose le handoff manuel
            # (ouvrir le DMG ou le dossier) au lieu de retenter la même installation.
            self._auto_apply = False
            self.install_button.setText(_install_label(self.check_result.target.kind))
        self.install_button.setEnabled(True)
        self._update_install_availability()
        detail = payload or self.tr("Erreur inconnue.")
        QMessageBox.warning(
            self, self.tr("Mise à jour d'Azimut"),
            self.tr("La mise à jour n'a pas pu être installée : {message}").format(
                message=detail))

    def reject(self) -> None:
        """Ferme la boîte sans laisser le fil de téléchargement émettre vers un objet détruit."""
        if self._applying:
            return
        self._closing = True
        self._cancel.set()
        self._availability_timer.stop()
        super().reject()

    def closeEvent(self, event) -> None:  # noqa: N802 - API Qt
        if self._applying:
            event.ignore()
            return
        self._closing = True
        self._cancel.set()
        self._availability_timer.stop()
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
                self.tr("Azimut a été mis à jour vers la version {version}.").format(
                    version=version))
        elif status == "failed":
            detail = message
            if message and message.islower() and message.replace("_", "").isalnum():
                translated = _translated_error(UpdateError("", code=message))
                if translated:
                    detail = translated
            detail = detail or self.tr("Erreur inconnue.")
            QMessageBox.warning(
                self._parent, self.tr("Mises à jour"),
                self.tr("La mise à jour vers la version {version} a échoué : {message}").format(
                    version=version, message=detail))
        elif status == "started":
            QMessageBox.information(
                self._parent, self.tr("Mises à jour"),
                self.tr("La mise à jour vers la version {version} a été lancée.").format(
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
                QMessageBox.information(self._parent, self.tr("Mises à jour"),
                                        self.tr("Azimut est à jour."))
            # Une vérification automatique « rien à faire » (délai de 24 h) ne doit pas
            # annuler une notification différée qui attend la fin d'un traitement.
            return
        if not manual:
            if self._deferred is not None and self._deferred[0] == "manual":
                # Une mise à jour manuelle en attente est plus urgente qu'un résultat normal.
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
