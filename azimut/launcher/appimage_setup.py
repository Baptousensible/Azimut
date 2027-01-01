"""Proposition d'installation de l'AppImage : dossier Applications et raccourci Bureau.

Au lancement d'une AppImage Linux, Azimut propose une fois de ranger son fichier et son
lien fixe ``Azimut.AppImage`` dans ``~/Applications`` puis de créer un raccourci sur le
Bureau. Un raccourci Azimut déjà présent est mis à jour, jamais dupliqué. La proposition
peut être refusée sans blocage ; l'action reste disponible dans les préférences.
"""
from __future__ import annotations

import os
from pathlib import Path

from PySide6.QtCore import QCoreApplication
from PySide6.QtWidgets import QMessageBox, QWidget

from azimut.core.logs import get_logger
from azimut.core.prefs import Preferences
from azimut.core.updates.launchers import (
    AppImageSetup,
    AppImageSetupError,
    appimage_setup_needed,
    current_appimage_file,
    default_applications_dir,
    install_appimage,
)
from azimut.ui.theme import busy_cursor

log = get_logger(__name__)

#: Clé de préférence : la proposition de démarrage n'est faite qu'une fois.
APPIMAGE_SETUP_KEY = "appimage_setup_offered"


def setup_needed_now() -> bool:
    """Vrai si Azimut tourne depuis une AppImage qui n'est pas encore rangée et lancée."""
    real = current_appimage_file()
    if real is None:
        return False
    try:
        return appimage_setup_needed(real)
    except Exception:
        log.debug("État d'installation de l'AppImage illisible", exc_info=True)
        return False


def proposal_needed(prefs: Preferences | None = None) -> bool:
    """Vrai si la proposition de démarrage n'a pas encore été faite et reste utile."""
    prefs = prefs or Preferences.instance()
    if bool(prefs.get(APPIMAGE_SETUP_KEY, False)):
        return False
    return setup_needed_now()


def _appimage_icon_source() -> Path | None:
    """Icône embarquée dans l'AppImage en cours, utilisée pour le raccourci du Bureau."""
    appdir = os.environ.get("APPDIR", "").strip()
    if not appdir or not os.path.isabs(appdir):
        return None
    candidate = Path(appdir) / "azimut.png"
    try:
        return candidate if candidate.is_file() else None
    except OSError:
        return None


def install_current_appimage(parent: QWidget | None = None, *, home: Path | None = None,
                             announce: bool = True) -> AppImageSetup | None:
    """Range l'AppImage courante dans ``~/Applications`` et prépare le lanceur du Bureau.

    Affiche un message de succès ou d'échec dans ``parent`` quand ``announce`` est vrai.
    Retourne le résultat, ou None si Azimut n'est pas lancé depuis une AppImage ou si
    l'installation a échoué.
    """
    real = current_appimage_file()
    if real is None:
        return None
    try:
        with busy_cursor():
            result = install_appimage(real, home=home, icon_source=_appimage_icon_source())
    except AppImageSetupError as exc:
        log.warning("Installation AppImage impossible (%s) : %s", exc.code, exc)
        if announce:
            QMessageBox.warning(
                parent,
                QCoreApplication.translate("AppImageSetup", "Installer Azimut"),
                QCoreApplication.translate(
                    "AppImageSetup",
                    "L'installation de l'AppImage a échoué : {message}")
                .format(message=str(exc)))
        return None
    except Exception:
        log.exception("Échec inattendu de l'installation de l'AppImage")
        if announce:
            QMessageBox.warning(
                parent,
                QCoreApplication.translate("AppImageSetup", "Installer Azimut"),
                QCoreApplication.translate(
                    "AppImageSetup",
                    "L'installation de l'AppImage a échoué. Consultez le journal pour le détail."))
        return None
    if announce:
        folder = str(result.path.parent)
        if result.desktop_error is not None:
            QMessageBox.warning(
                parent,
                QCoreApplication.translate("AppImageSetup", "Installer Azimut"),
                QCoreApplication.translate(
                    "AppImageSetup",
                    "Azimut est installé dans « {folder} », mais le raccourci du Bureau n'a pas "
                    "pu être créé : {message}")
                .format(folder=folder, message=result.desktop_error))
        else:
            if result.moved and result.created_shortcut:
                message = QCoreApplication.translate(
                    "AppImageSetup",
                    "Azimut a été déplacé dans « {folder} » et un raccourci a été créé sur le "
                    "Bureau.").format(folder=folder)
            elif result.moved:
                message = QCoreApplication.translate(
                    "AppImageSetup",
                    "Azimut a été déplacé dans « {folder} » ; le raccourci du Bureau a été mis "
                    "à jour.").format(folder=folder)
            elif result.created_shortcut:
                message = QCoreApplication.translate(
                    "AppImageSetup", "Un raccourci a été créé sur le Bureau.")
            else:
                message = QCoreApplication.translate(
                    "AppImageSetup", "Le raccourci du Bureau est à jour.")
            QMessageBox.information(
                parent, QCoreApplication.translate("AppImageSetup", "Installer Azimut"), message)
    return result


def propose_appimage_setup(prefs: Preferences | None = None,
                           parent: QWidget | None = None) -> bool:
    """Propose une fois de ranger l'AppImage et de créer le raccourci du Bureau.

    « Installer » déplace les fichiers et crée ou met à jour le raccourci ; « Non merci »
    mémorise le refus. Dans les deux cas, la question n'est plus reposée au démarrage ;
    l'action reste accessible dans les préférences. Retourne True si l'installation a
    réussi.
    """
    prefs = prefs or Preferences.instance()
    if not proposal_needed(prefs):
        return False
    folder = str(default_applications_dir())
    box = QMessageBox(parent)
    box.setIcon(QMessageBox.Icon.Question)
    box.setWindowTitle(QCoreApplication.translate("AppImageSetup", "Installer Azimut"))
    box.setText(
        QCoreApplication.translate(
            "AppImageSetup",
            "Installer Azimut dans « {folder} » et créer un raccourci sur le Bureau ?")
        .format(folder=folder))
    box.setInformativeText(QCoreApplication.translate(
        "AppImageSetup",
        "L'AppImage et son lien fixe « Azimut.AppImage » seront placés dans ce dossier "
        "s'ils ne s'y trouvent pas déjà. Un raccourci Azimut déjà présent sur le Bureau "
        "sera mis à jour au lieu d'être dupliqué."))
    install_button = box.addButton(
        QCoreApplication.translate("AppImageSetup", "Installer"),
        QMessageBox.ButtonRole.AcceptRole)
    decline_button = box.addButton(
        QCoreApplication.translate("AppImageSetup", "Non merci"),
        QMessageBox.ButtonRole.RejectRole)
    box.setDefaultButton(install_button)
    box.setEscapeButton(decline_button)
    box.exec()
    accepted = box.clickedButton() is install_button
    prefs.set(APPIMAGE_SETUP_KEY, True)
    if not accepted:
        return False
    return install_current_appimage(parent) is not None
