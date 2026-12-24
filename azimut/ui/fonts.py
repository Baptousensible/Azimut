"""Polices embarquées d'Azimut.

Toutes les polices de l'application sont libres (SIL OFL 1.1) et livrées avec elle :

- Azimut Brand (Montserrat ExtraBold renommé) : lettrage du logotype de l'en-tête ;
- Azimut Sans (Noto Sans Regular, Medium, SemiBold, Bold renommé) : interface par défaut ;
- Azimut Mono (Noto Sans Mono Regular renommé) : journaux, diagnostics, aperçus texte ;
- Azimut Sans Arabic / Hebrew / Devanagari (Noto renommés) : écritures absentes de Noto Sans.

Les familles portent des noms uniques « Azimut … » : Qt rend donc toujours le fichier
embarqué, même si Noto Sans ou Montserrat sont installés sur le système (SIL OFL 1.1, sans
Reserved Font Name). Les polices sont enregistrées pour le processus seulement
(``QFontDatabase.addApplicationFont``) : rien n'est installé sur le système. Le CJK et les
emojis restent servis par les polices du système, via le repli par glyphe de Qt. Ce module est
le seul autorisé à nommer une famille de police ; le manifeste partagé vit dans
``azimut.core.font_manifest``.

Sous Windows, Qt 6.12 laisse DirectWrite choisir un rendu asymétrique (et le moteur GDI à
100 %) pour les polices sans instructions TrueType : les traits des graisses moyennes et
fortes des Azimut Sans non hintées s'y cassent en petits points. On demande donc
explicitement ``PreferNoHinting`` à Windows : DirectWrite utilise alors son lissage
symétrique, sans modifier le rendu des autres plateformes.
"""
from __future__ import annotations

import sys
from dataclasses import dataclass
from functools import lru_cache

from PySide6.QtGui import QFont, QFontDatabase, QGuiApplication

from azimut.core.font_manifest import (
    BRAND_FONT_FAMILY,
    BRAND_FONT_FILE,
    FIXED_FONT_FAMILY,
    FIXED_FONT_FILE,
    FONT_LICENSES,
    SCRIPT_FONTS,
    UI_FALLBACK_FAMILIES,
    UI_FONT_FAMILY,
    UI_FONT_FILES,
)
from azimut.core.logs import get_logger
from azimut.core.paths import resource_path

log = get_logger(__name__)

# Les polices embarquées sont issues des fichiers amont « unhinted » : sous Windows, le choix
# automatique de Qt 6.12 (DirectWrite asymétrique, ou GDI à 100 %) abîme leurs traits. Un
# hinting explicitement nul force le lissage symétrique de DirectWrite.
_IS_WINDOWS = sys.platform == "win32"

__all__ = [
    "BRAND_FONT_FAMILY", "BRAND_FONT_FILE", "FIXED_FONT_FAMILY", "FIXED_FONT_FILE",
    "FONT_LICENSES", "SCRIPT_FONTS", "UI_FALLBACK_FAMILIES", "UI_FONT_FAMILY",
    "UI_FONT_FILES", "brand_family", "brand_font", "fixed_family", "fixed_font",
    "ui_base_font", "ui_families", "ui_family", "ui_font",
]


@dataclass(frozen=True)
class _LoadedFonts:
    """Familles réellement chargées ; None quand le fichier correspondant est absent ou illisible."""

    brand: str | None
    ui: str | None
    fixed: str | None
    scripts: tuple[str, ...]


def _register_file(filename: str, expected_family: str) -> str | None:
    """Enregistre un TTF embarqué pour le processus ; None s'il manque ou reste illisible."""
    path = resource_path("fonts", filename)
    try:
        present = path.is_file()
    except OSError as exc:  # dossier illisible, lien cassé, droits refusés…
        log.warning("Police embarquée inaccessible : %s (%s)", path, exc)
        return None
    if not present:
        log.warning("Police embarquée introuvable : %s", path)
        return None
    try:
        font_id = QFontDatabase.addApplicationFont(str(path))
        families = QFontDatabase.applicationFontFamilies(font_id) if font_id >= 0 else []
    except Exception:  # noqa: BLE001 - une police illisible ne doit jamais bloquer le démarrage
        log.exception("Chargement de la police impossible : %s", path)
        return None
    if not families:
        log.warning("Police embarquée illisible : %s", path)
        return None
    family = families[0]
    if family != expected_family:
        log.warning("Famille inattendue pour %s : %r (attendu %r)", filename, family, expected_family)
    return family


@lru_cache(maxsize=1)
def _load_fonts() -> _LoadedFonts:
    """Enregistre toutes les polices embarquées une seule fois pour le processus."""
    brand = _register_file(BRAND_FONT_FILE, BRAND_FONT_FAMILY)
    if brand is None:
        log.warning("Police de marque indisponible : repli sur %r", BRAND_FONT_FAMILY)

    ui: str | None = None
    for filename in UI_FONT_FILES:
        family = _register_file(filename, UI_FONT_FAMILY)
        if family is not None and ui is None:
            ui = family
    if ui is None:
        log.warning("Police d'interface indisponible : repli sur la police du système")

    fixed = _register_file(FIXED_FONT_FILE, FIXED_FONT_FAMILY)
    if fixed is None:
        log.warning("Police à chasse fixe indisponible : repli sur la police fixe du système")

    scripts: list[str] = []
    for filename, expected in SCRIPT_FONTS:
        family = _register_file(filename, expected)
        if family is None:
            log.warning("Police %r indisponible : repli sur le système pour cette écriture", expected)
        else:
            scripts.append(family)

    return _LoadedFonts(brand, ui, fixed, tuple(scripts))


def _loaded() -> _LoadedFonts:
    """Polices chargées ; avant la création de QApplication, repli non mémorisé."""
    if QGuiApplication.instance() is None:
        log.debug("Application Qt absente : polices embarquées non enregistrées")
        return _LoadedFonts(None, None, None, ())
    return _load_fonts()


def brand_family() -> str:
    """Famille de marque réellement chargée (repli : « Azimut Brand »)."""
    return _loaded().brand or BRAND_FONT_FAMILY


def ui_family() -> str:
    """Famille d'interface : Azimut Sans embarquée, sinon la police système par défaut."""
    loaded = _loaded().ui
    if loaded:
        return loaded
    app = QGuiApplication.instance()
    if app is not None:
        return QFont(app.font()).family()
    return UI_FONT_FAMILY


def ui_families() -> tuple[str, ...]:
    """Pile d'interface ordonnée : Azimut Sans, écritures embarquées, CJK système."""
    families: list[str] = []
    for name in (ui_family(), *UI_FALLBACK_FAMILIES):
        if name and name not in families:
            families.append(name)
    return tuple(families)


def fixed_family() -> str:
    """Famille à chasse fixe : Azimut Mono embarquée, sinon celle du système."""
    loaded = _loaded().fixed
    if loaded:
        return loaded
    if QGuiApplication.instance() is not None:
        try:
            family = QFontDatabase.systemFont(QFontDatabase.SystemFont.FixedFont).family()
            if family:
                return family
        except Exception:  # noqa: BLE001 - repli ultime si Qt n'a aucune police fixe
            log.exception("Police fixe du système introuvable")
    return FIXED_FONT_FAMILY


def _coerce_weight(weight: int | QFont.Weight) -> QFont.Weight:
    """Normalise un poids Qt ou entier dans les bornes 1–1000 acceptées par Qt 6."""
    try:
        value = int(weight)
    except (TypeError, ValueError):
        return QFont.Weight.Normal
    return QFont.Weight(max(1, min(1000, value)))


def _apply_platform_hinting(font: QFont) -> None:
    """Sous Windows, rend les polices non hintées en lissage symétrique (DirectWrite)."""
    if _IS_WINDOWS:
        font.setHintingPreference(QFont.HintingPreference.PreferNoHinting)


def _apply_ui_families(font: QFont) -> None:
    font.setFamilies(list(ui_families()))
    font.setStyleHint(QFont.StyleHint.SansSerif)
    _apply_platform_hinting(font)


def ui_font(*, point_size: float | None = None, pixel_size: int | None = None,
            weight: int | QFont.Weight | None = None) -> QFont:
    """QFont de l'interface avec la pile embarquée.

    Sans taille précisée, la taille et la graisse viennent de la police applicative (donc du
    zoom courant). ``pixel_size`` l'emporte sur ``point_size``.
    """
    font = QFont()
    _apply_ui_families(font)
    if pixel_size is not None:
        font.setPixelSize(max(1, int(pixel_size)))
    elif point_size is not None:
        font.setPointSizeF(max(1.0, float(point_size)))
    if weight is not None:
        font.setWeight(_coerce_weight(weight))
    return font


def ui_base_font(system_font: QFont) -> QFont:
    """Copie la police système (taille en points conservée) avec la pile d'interface Azimut."""
    font = QFont(system_font)
    _apply_ui_families(font)
    return font


def fixed_font(*, point_size: float | None = None, pixel_size: int | None = None,
               weight: int | QFont.Weight | None = None) -> QFont:
    """QFont à chasse fixe embarquée, pour les journaux et aperçus texte."""
    font = QFont()
    font.setFamilies([fixed_family()])
    font.setStyleHint(QFont.StyleHint.Monospace)
    font.setFixedPitch(True)
    _apply_platform_hinting(font)
    if pixel_size is not None:
        font.setPixelSize(max(1, int(pixel_size)))
    elif point_size is not None:
        font.setPointSizeF(max(1.0, float(point_size)))
    if weight is not None:
        font.setWeight(_coerce_weight(weight))
    return font


def brand_font(pixel_size: int) -> QFont:
    """QFont du lettrage Azimut à la taille demandée, dans le poids du logotype."""
    font = QFont(brand_family())
    font.setPixelSize(max(1, int(pixel_size)))
    font.setWeight(QFont.Weight.ExtraBold)
    _apply_platform_hinting(font)
    return font
