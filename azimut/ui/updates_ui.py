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

from PySide6.QtCore import QCoreApplication, QObject, QProcess, QTimer, QUrl, Qt, Signal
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
from azimut.ui.glass import GlassDialog
from azimut.ui.widgets import DialogHeader

log = get_logger(__name__)


def _date_text(value: str) -> str:
    """Date ISO affichée sans dépendre de la locale (le format reste stable et lisible)."""
    return value[:10] if isinstance(value, str) and len(value) >= 10 and value[4] == "-" \
        and value[7] == "-" else ""


def _install_label(kind: InstallKind) -> str:
    """Libellé du bouton de handoff selon la forme d'installation."""
    if kind is InstallKind.INNO:
        return QCoreApplication.translate("UpdateDialog", "Ouvrir l'installeur")
    if kind is InstallKind.DMG:
        return QCoreApplication.translate("UpdateDialog", "Ouvrir le DMG")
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
        self.cancel_button = QPushButton(self.tr("Annuler"))
        self.cancel_button.setProperty("kind", "secondary")
        self.cancel_button.clicked.connect(self._cancel_download)
        self.install_button = QPushButton(_install_label(
            result.target.kind if result is not None else InstallKind.UNKNOWN))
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
        if self.manual_required:
            self.close_button.show()
            self.later_button.hide()
        self.progressChanged.connect(self._on_progress)
        self.downloadFinished.connect(self._on_download_finished)
        self.downloadFailed.connect(self._on_download_failed)
        self.downloadCancelled.connect(self._on_download_cancelled)
        self.verificationFinished.connect(self._on_verification_finished)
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
                self.downloadFailed.emit(str(exc))
        except Exception:                              # noqa: BLE001 - dernier rempart du fil
            log.exception("Téléchargement de mise à jour impossible")
            if not self._closing:
                self.downloadFailed.emit("")
        else:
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
        mark_downloaded(self._downloaded)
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
        if self._downloaded is None or self.check_result is None or self._verifying:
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

    def _handoff(self) -> None:
        """Ouvre l'installeur ou le dossier, une fois le paquet revérifié."""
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
                QMessageBox.warning(
                    self, self.tr("Mise à jour d'Azimut"),
                    self.tr("L'installeur n'a pas pu être ouvert. Ouvrez le dossier et lancez-le manuellement."))
                self._open_folder(path.parent)
                return
            QApplication.quit()
            return
        if kind is InstallKind.DMG:
            if not QDesktopServices.openUrl(QUrl.fromLocalFile(str(path))):
                QMessageBox.warning(
                    self, self.tr("Mise à jour d'Azimut"),
                    self.tr("Le DMG n'a pas pu être ouvert. Ouvrez le dossier et lancez-le manuellement."))
                self._open_folder(path.parent)
            return
        if not self._open_folder(path.parent):
            return
        if kind in (InstallKind.PORTABLE, InstallKind.APPIMAGE, InstallKind.TAR):
            QMessageBox.information(
                self, self.tr("Mise à jour d'Azimut"),
                self.tr("Fermez Azimut avant de remplacer l'ancienne version."))
        elif kind in (InstallKind.DEB, InstallKind.RPM):
            QMessageBox.information(
                self, self.tr("Mise à jour d'Azimut"),
                self.tr("Le paquet a été téléchargé. Installez-le avec le centre de logiciels de votre système."))

    def reject(self) -> None:
        """Ferme la boîte sans laisser le fil de téléchargement émettre vers un objet détruit."""
        self._closing = True
        self._cancel.set()
        self._availability_timer.stop()
        super().reject()

    def closeEvent(self, event) -> None:  # noqa: N802 - API Qt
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
        self.checked.connect(self._on_checked)
        self.failed.connect(self._on_failed)
        self.manual.connect(self._on_manual)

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
            self.failed.emit(str(exc), manual)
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
        dialog.exec()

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
        dialog.exec()
