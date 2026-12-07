"""Contenu de la fenêtre « À propos d'Azimut », commun au lanceur et aux modules autonomes."""
from __future__ import annotations

from PySide6.QtCore import QCoreApplication

from azimut import APP_NAME, __version__


def about_html() -> str:
    """Description d'Azimut, jamais celle de l'outil actuellement ouvert.

    Le contexte « AtlasWindow » est celui du lanceur : la phrase y est déjà traduite dans
    les catalogues. Un contexte propre obligerait à régénérer ceux-ci avant que ce
    dialogue ne suive la langue choisie ; les deux fenêtres partagent donc la même entrée.
    """
    description = QCoreApplication.translate("AtlasWindow", "Le couteau suisse de vos médias.")
    return f"<b>{APP_NAME}</b> {__version__}<br>{description}"
