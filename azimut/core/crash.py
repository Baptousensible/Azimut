"""Filet de sécurité global : journalise toute exception non rattrapée et prévient l'utilisateur."""
from __future__ import annotations

import sys
import traceback
from types import TracebackType
from typing import Callable

from PySide6.QtCore import QThread
from PySide6.QtWidgets import QApplication, QMessageBox

from azimut.core.logs import get_logger

log = get_logger("crash")
_dialog_open = False


def _show_dialog(exc_type: type[BaseException], exc: BaseException,
                 tb: TracebackType | None) -> None:
    global _dialog_open
    app = QApplication.instance()
    if app is None:
        return
    try:
        if QThread.currentThread() != app.thread():
            return                              # dialogue Qt interdit hors du fil graphique
    except (AttributeError, RuntimeError):
        return
    _dialog_open = True
    try:
        box = QMessageBox(
            QMessageBox.Icon.Critical,
            QApplication.translate("Crash", "Erreur inattendue"),
            QApplication.translate(
                "Crash",
                "Azimut a rencontré une erreur inattendue. Le détail a été écrit dans le journal ; "
                "vous pouvez l'envoyer avec « Exporter un diagnostic »."))
        box.setDetailedText("".join(traceback.format_exception(exc_type, exc, tb)))
        box.exec()
    finally:
        _dialog_open = False


def install_exception_hook() -> Callable[..., None]:
    """Remplace ``sys.excepthook`` et renvoie le nouveau hook (utile aux tests)."""
    previous = sys.excepthook

    def hook(exc_type: type[BaseException], exc: BaseException, tb: TracebackType | None) -> None:
        if issubclass(exc_type, KeyboardInterrupt):
            previous(exc_type, exc, tb)
            return
        log.critical("Exception non gérée", exc_info=(exc_type, exc, tb))
        if _dialog_open:
            return                              # une erreur pendant l'affichage ne doit pas boucler
        try:
            _show_dialog(exc_type, exc, tb)
        except Exception:                       # le journal reste la source de vérité
            log.exception("Affichage du dialogue d'erreur impossible")

    sys.excepthook = hook
    return hook
