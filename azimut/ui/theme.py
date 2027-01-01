"""Thème Azimut : palette claire/sombre, feuille de style QSS maison et gestionnaire de thème."""
from __future__ import annotations

import inspect
import math
import time
import weakref
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from functools import lru_cache
from typing import Any

from PySide6.QtCore import QCoreApplication, QEvent, QEventLoop, QObject, QT_TRANSLATE_NOOP, Qt, Signal
from PySide6.QtGui import QColor, QFocusEvent, QFont, QGuiApplication, QPalette, QScreen
from PySide6.QtWidgets import QAbstractButton, QApplication, QWidget
from shiboken6 import isValid

from azimut.core import system_accessibility
from azimut.core.logs import get_logger
from azimut.core.prefs import DEFAULT_STYLE, KITS, Preferences, normalize_kit, normalize_style
from azimut.core.prefs import STYLES as STYLES
from azimut.ui.fonts import ui_base_font
from azimut.ui.indicators import build_images
from azimut.ui.theme_qss import NEU_QSS as _NEU_QSS
from azimut.ui.theme_qss import QSS as _QSS

log = get_logger(__name__)

THEMES: tuple[str, ...] = ("dark", "light")
APPEARANCES: tuple[str, ...] = ("system", "dark", "light")
# Thèmes d'icônes : Papicons (historique), Solar (Bold), Vadivam (trait) et Lucide Animées
# (lucide-animated, animé au survol).
ICON_THEMES: tuple[str, ...] = ("papicons", "solar", "vadivam", "animated")
# Marquage de la ligne choisie, dans tous les tableaux et arbres : barre ou encadrement.
SELECTION_STYLES: tuple[str, ...] = ("bar", "outline")
ZOOM_MIN, ZOOM_MAX = 0.8, 1.6
# Crans de zoom proposés dans les préférences ; le calibrage du premier lancement y retombe.
ZOOM_STEPS: tuple[float, ...] = (0.8, 0.85, 0.9, 1.0, 1.1, 1.25, 1.5)
TARGET_BODY_MM = 2.3            # corps de texte visé au premier lancement, sur l'écran
CALIBRATION_MIN, CALIBRATION_MAX = 0.85, 1.25
BASE_POINT_SIZE = 13.0          # repli de build_qss ; apply() reprend la taille du système
MIN_POINT_SIZE = 8.0            # plancher absolu : en dessous, le texte n'est plus lisible
# Échelle typographique unique, exprimée en fraction du corps (base × zoom). Des tailles
# absolues (10 pt de libellé, plancher de 13 pt pour un titre) inversaient la hiérarchie
# selon la police du système : sous Windows (9 pt), les libellés passaient au-dessus du
# corps ; sous macOS (13 pt), le titre du panneau latéral dépassait le nom du module.
CAPTION_SIZE_RATIO = 0.8        # libellés secondaires (pastilles, titres de source…)
TITLE_SIZE_RATIO = 1.2          # nom du module et titre d'une boîte de dialogue

# Accent Azimut : orange profond de l'aiguille, décliné pour chaque fond.
# nom : (clair, sombre)
# Palette « Azimut nuit » : fonds navy, surfaces ardoise, accent orange.
_PALETTE: dict[str, tuple[str, str]] = {
    # Variante claire : la page descend d'un cran, les surfaces montent, pour que
    # les cartes se détachent sans perdre la douceur du thème.
    "bg": ("#c5d0dc", "#0b131e"),
    "surface": ("#f1f5f9", "#132338"),
    "surface_alt": ("#e2e8f0", "#132338"),
    # Creux qui doivent rester visibles *sur* une surface : pistes du sélecteur
    # segmenté, gouttières de progression, plaques d'aperçu image et vidéo, boutons du
    # sélecteur numérique. En sombre, ``surface_alt`` a exactement la couleur de la
    # surface (tableaux à plat) : ce jeton-là en diffère. Les fonds désactivés (boutons,
    # champs, indicateur radio, piste de curseur) restent sur ``surface_alt`` : leur état
    # se lit au texte et au liseré, et un creux plus clair les ferait paraître relevés.
    "surface_sunken": ("#e2e8f0", "#243449"),
    "border": ("#9fb3c6", "#1e3552"),
    "text": ("#032b4c", "#f1f5f9"),
    "muted": ("#475569", "#94a3b8"),
    "primary": ("#e34b00", "#e8590c"),
    "primary_hover": ("#c2410c", "#f97316"),
    "success": ("#2f7554", "#327a55"),
    "success_hover": ("#276346", "#286b4a"),
    "danger": ("#c93b3b", "#c24141"),
    "danger_hover": ("#b13434", "#a03333"),
    # Pause : ambre distinct de l'action orange et du rouge d'annulation.
    "pause": ("#946600", "#f0b43c"),
    "pause_hover": ("#784f00", "#ffc65a"),
    "accent": ("#e34b00", "#e8590c"),
    "focus": ("#b8400a", "#e8590c"),
    "accent_hover": ("#c2410c", "#f97316"),
    "secondary": ("#dbe4ee", "#1b2c45"),
    "secondary_hover": ("#c7d4e1", "#24395a"),
    # Textes des pastilles : sur leur fond clair, chaque teinte atteint 4,5:1.
    "ok_txt": ("#1f5138", "#7cc79a"),
    "warn_txt": ("#7a3a05", "#ffb27a"),
    "err_txt": ("#7d1d1d", "#ff7b7b"),
    "info_txt": ("#33484f", "#a9bdd4"),
    "ok_bg": ("#aacdba", "#17382a"),
    "warn_bg": ("#dfc5af", "#3a2618"),
    "err_bg": ("#cfaeaa", "#362222"),
    "info_bg": ("#b4c6d6", "#16283d"),
    "accent_bg": ("#dfb79c", "#3a2313"),
    # Segments de la barre de progression de Convert : une teinte par famille de fichiers.
    "seg_image": ("#2f6f9f", "#4fa3e0"),
    "seg_audio": ("#6b4c9a", "#a98bf0"),
    "seg_video": ("#c2410c", "#e8590c"),
    "seg_copy": ("#64748b", "#8ea3b8"),
}
# Variantes à contraste élevé : liserés et anneau de focus plus francs.
# La bordure garde au moins 3:1 sur le fond, les surfaces et les creux des deux modes.
_HIGH_CONTRAST: dict[str, tuple[str, str]] = {
    "border": ("#64748b", "#6683a3"),
    "focus": ("#9a3412", "#ffb067"),
}
TOKEN_NAMES: tuple[str, ...] = tuple(_PALETTE)

# ─────────────────────────────────────────────────────────────────────────────
# Liquid Glass : couches translucides, liserés et halos d'arrière-plan
# ─────────────────────────────────────────────────────────────────────────────
# Les couleurs à transparence utilisent #AARRGGBB : QColor les lit comme les feuilles
# de style Qt, ce qui permet de peindre et de styler avec les mêmes jetons.
_GLASS: dict[str, dict[str, str]] = {
    "dark": {
        "bg_top": "#0b131e",
        "bg_bottom": "#0b131e",
        "glass_panel": "#f2132338",
        "glass_panel_alt": "#ff132338",
        # Cartes d'outils : plus transparentes que le chrome, pour laisser voir l'aurore.
        "glass_card": "#b8132338",
        "glass_rail": "#fa0b131e",
        "glass_stroke": "#661e3552",
        "glass_stroke_soft": "#331e3552",
        "glass_shine": "#66ffffff",
        "glass_field": "#ff132338",
        "glass_field_top": "#132338",
        "glass_field_bottom": "#0f1c2e",
        "glass_table": "#ff132338",
        "glass_table_alt": "#ff132338",
        "glass_menu": "#fc132338",
        "glass_button_top": "#1b2c45",
        "glass_button_bottom": "#132338",
        "glass_button_hover_top": "#24395a",
        "glass_button_hover_bottom": "#1b2c45",
        "glass_button_pressed_top": "#0f1c2e",
        "glass_button_pressed_bottom": "#0b131e",
        "page_hover": "#00000000",
        "action": "#e8590c",
        "action_hover": "#f97316",
    },
    "light": {
        "bg_top": "#c5d0dc",
        "bg_bottom": "#c5d0dc",
        "glass_panel": "#fbf7f9fb",
        "glass_panel_alt": "#f7f9fb",
        "glass_card": "#e2f7f9fb",
        "glass_rail": "#f4f1f5f9",
        "glass_stroke": "#88a3b4c6",
        "glass_stroke_soft": "#44a3b4c6",
        "glass_shine": "#ccf7f9fb",
        "glass_field": "#fdf7f9fb",
        "glass_field_top": "#f7f9fb",
        "glass_field_bottom": "#e2e8f0",
        "glass_table": "#f7f9fb",
        "glass_table_alt": "#eef3f7",
        "glass_menu": "#fdf7f9fb",
        "glass_button_top": "#e3ebf3",
        "glass_button_bottom": "#d5e0ea",
        "glass_button_hover_top": "#f1f5f9",
        "glass_button_hover_bottom": "#e2e8f0",
        "glass_button_pressed_top": "#c7d4e1",
        "glass_button_pressed_bottom": "#b8c8d8",
        "page_hover": "#18b8400a",
        # Orange d'action assombri : sur le fond clair, #e34b00 ne tenait que 2,7:1
        # (cases, curseurs, sélection) alors que le repère non textuel en demande 3.
        "action": "#b8400a",
        "action_hover": "#9a3000",
    },
}

# (x, y, rayon, couleur, alpha) : halos peints dans le repère de la fenêtre.
_AURORA: dict[str, tuple[tuple[float, float, float, str, int], ...]] = {
    # Une seule nappe, très basse : elle donne de la profondeur au verre sans
    # remettre la couleur au premier plan. Le reste du fond est un dégradé neutre.
    "dark": ((0.28, -0.18, 0.95, "#2d8cc0", 20),),
    "light": ((0.28, -0.18, 0.95, "#2d8cc0", 18),),
}

# ─────────────────────────────────────────────────────────────────────────────
# Kits de couleurs
# ─────────────────────────────────────────────────────────────────────────────
# Chaque kit est une palette complète en clair et en sombre ; le mode clair/sombre
# reste choisi séparément (theme). Le kit « azimut » reprend les tables historiques
# comme référence ; seul son liseré de contraste élevé est renforcé pour tenir 3:1.
_SEGMENTS: dict[str, dict[str, str]] = {
    "light": {"seg_image": "#2f6f9f", "seg_audio": "#6b4c9a",
              "seg_video": "#c2410c", "seg_copy": "#64748b"},
    "dark": {"seg_image": "#4fa3e0", "seg_audio": "#a98bf0",
             "seg_video": "#e8590c", "seg_copy": "#8ea3b8"},
}
_BASE_PALETTE_TOKENS: tuple[str, ...] = tuple(
    name for name in _PALETTE
    if name not in ("accent_bg", "seg_image", "seg_audio", "seg_video", "seg_copy"))

# Données sources des kits ajoutés : les 28 jetons de base, plus action/action_hover
# (réservés au verre, comme pour le thème d'origine).
_KIT_SOURCE: dict[str, dict[str, dict[str, str]]] = {
    "dune": {
        "light": {
            "bg": "#e6dccb", "surface": "#fbf7ef", "surface_alt": "#f0e7d9",
            "surface_sunken": "#e8ddcb", "border": "#c4ad91", "text": "#3a2618",
            "muted": "#6b5543", "primary": "#0b6e7a", "primary_hover": "#095963",
            "success": "#3f6b35", "success_hover": "#33592b", "danger": "#b03a2e",
            "danger_hover": "#963026", "pause": "#946600", "pause_hover": "#784f00",
            "accent": "#0b6e7a", "accent_hover": "#095963",
            "focus": "#095963", "secondary": "#f0e4d3", "secondary_hover": "#e4d3bc",
            "ok_txt": "#2f4f24", "warn_txt": "#715000", "err_txt": "#7d241b",
            "info_txt": "#2c4a74", "ok_bg": "#cbd8b6", "warn_bg": "#ead0a0",
            "err_bg": "#e3b9ae", "info_bg": "#c6cee2",
            "action": "#095963", "action_hover": "#074a52",
        },
        "dark": {
            "bg": "#17120f", "surface": "#241c17", "surface_alt": "#241c17",
            "surface_sunken": "#33271f", "border": "#564334", "text": "#f7efe6",
            "muted": "#bda892", "primary": "#3ecfcf", "primary_hover": "#66dfdf",
            "success": "#6f9a4a", "success_hover": "#83ae5c", "danger": "#e07157",
            "danger_hover": "#ec876f", "pause": "#e8b44a", "pause_hover": "#f7ca68",
            "accent": "#3ecfcf", "accent_hover": "#66dfdf",
            "focus": "#66dfdf", "secondary": "#2e231c", "secondary_hover": "#3d2f25",
            "ok_txt": "#a8d48a", "warn_txt": "#ffd592", "err_txt": "#ff9b86",
            "info_txt": "#a9c2ea", "ok_bg": "#24351a", "warn_bg": "#3f2c12",
            "err_bg": "#3d211b", "info_bg": "#1b2d48",
            "action": "#3ecfcf", "action_hover": "#66dfdf",
        },
    },
    "boreale": {
        "light": {
            "bg": "#ccdbe0", "surface": "#f2f8f9", "surface_alt": "#e0ecf0",
            "surface_sunken": "#d3e4e9", "border": "#93b3bc", "text": "#0b2b33",
            "muted": "#44606b", "primary": "#b03473", "primary_hover": "#93285d",
            "success": "#1f6f58", "success_hover": "#185b48", "danger": "#8c2a1b",
            "danger_hover": "#782214", "pause": "#9c5d00", "pause_hover": "#804900",
            "accent": "#b03473", "accent_hover": "#93285d",
            "focus": "#93285d", "secondary": "#d8e7ea", "secondary_hover": "#c4d9df",
            "ok_txt": "#14513f", "warn_txt": "#6e4308", "err_txt": "#77260f",
            "info_txt": "#1f4666", "ok_bg": "#b7d9cc", "warn_bg": "#e6cfae",
            "err_bg": "#e5bcae", "info_bg": "#b8cde2",
            "action": "#93285d", "action_hover": "#7a214d",
        },
        "dark": {
            "bg": "#07161c", "surface": "#0f252d", "surface_alt": "#0f252d",
            "surface_sunken": "#193943", "border": "#26525f", "text": "#eaf7f9",
            "muted": "#8fb3ba", "primary": "#ff7bc0", "primary_hover": "#ff9bd0",
            "success": "#34a17a", "success_hover": "#49b992", "danger": "#e05f3f",
            "danger_hover": "#ec7c60", "pause": "#f2be66", "pause_hover": "#ffd285",
            "accent": "#ff7bc0", "accent_hover": "#ff9bd0",
            "focus": "#ff9bd0", "secondary": "#14343f", "secondary_hover": "#1c4755",
            "ok_txt": "#7fd6b6", "warn_txt": "#ffc07a", "err_txt": "#ff9c84",
            "info_txt": "#a6c4e6", "ok_bg": "#123a30", "warn_bg": "#3b2a15",
            "err_bg": "#42241f", "info_bg": "#142f43",
            "action": "#ff7bc0", "action_hover": "#ff9bd0",
        },
    },
    "graphite": {
        "light": {
            "bg": "#d4d7db", "surface": "#f6f7f8", "surface_alt": "#e6e8eb",
            "surface_sunken": "#dfe2e6", "border": "#a9b0b8", "text": "#1c2228",
            "muted": "#545d67", "primary": "#946200", "primary_hover": "#7a5000",
            "success": "#1f6f4c", "success_hover": "#195b3e", "danger": "#c0392b",
            "danger_hover": "#a83225", "pause": "#2f6f9f", "pause_hover": "#245a83",
            "accent": "#946200", "accent_hover": "#7a5000",
            "focus": "#7a5000", "secondary": "#e4e7eb", "secondary_hover": "#d5d9df",
            "ok_txt": "#1a4e36", "warn_txt": "#8a3300", "err_txt": "#7c1d19",
            "info_txt": "#265464", "ok_bg": "#b8d3c4", "warn_bg": "#e3caa8",
            "err_bg": "#e0b8b4", "info_bg": "#c2d3d8",
            "action": "#7a5000", "action_hover": "#654200",
        },
        "dark": {
            "bg": "#0f1114", "surface": "#191c21", "surface_alt": "#191c21",
            "surface_sunken": "#262b32", "border": "#3f4753", "text": "#f0f2f5",
            "muted": "#9aa3ae", "primary": "#e9c13a", "primary_hover": "#f7d260",
            "success": "#2f9a6c", "success_hover": "#40ad7e", "danger": "#d95a4a",
            "danger_hover": "#e87566", "pause": "#5aa9d6", "pause_hover": "#7bbcdf",
            "accent": "#e9c13a", "accent_hover": "#f7d260",
            "focus": "#f7d260", "secondary": "#21262e", "secondary_hover": "#2c333d",
            "ok_txt": "#7fd0a8", "warn_txt": "#ff9552", "err_txt": "#ff8f83",
            "info_txt": "#9bc7d2", "ok_bg": "#123a2b", "warn_bg": "#3b2914",
            "err_bg": "#3d201d", "info_bg": "#17333d",
            "action": "#e9c13a", "action_hover": "#f7d260",
        },
    },
    "amethyste": {
        "light": {
            "bg": "#d9d2e2", "surface": "#faf7fd", "surface_alt": "#ede7f4",
            "surface_sunken": "#e7dfef", "border": "#b8a9c9", "text": "#2a1b3d",
            "muted": "#5f526d", "primary": "#5a7300", "primary_hover": "#485d00",
            "success": "#17605e", "success_hover": "#0f4d4b", "danger": "#b83a48",
            "danger_hover": "#9f2f3c", "pause": "#946600", "pause_hover": "#784f00",
            "accent": "#5a7300", "accent_hover": "#485d00",
            "focus": "#485d00", "secondary": "#e9e1f2", "secondary_hover": "#dcd1e9",
            "ok_txt": "#1b5552", "warn_txt": "#683f07", "err_txt": "#7b1f2c",
            "info_txt": "#254760", "ok_bg": "#bcd8d6", "warn_bg": "#d1b99a",
            "err_bg": "#e5bcc4", "info_bg": "#bdd1e3",
            "action": "#485d00", "action_hover": "#3b4d00",
        },
        "dark": {
            "bg": "#100d15", "surface": "#1d1728", "surface_alt": "#1d1728",
            "surface_sunken": "#292136", "border": "#4e3f66", "text": "#f4effa",
            "muted": "#b6a9c7", "primary": "#b4d642", "primary_hover": "#c8e95e",
            "success": "#2f9a8c", "success_hover": "#3db0a1", "danger": "#e0656b",
            "danger_hover": "#ec8286", "pause": "#e6b84e", "pause_hover": "#f2ca6a",
            "accent": "#b4d642", "accent_hover": "#c8e95e",
            "focus": "#c8e95e", "secondary": "#261e33", "secondary_hover": "#332846",
            "ok_txt": "#84d4ca", "warn_txt": "#ffc58a", "err_txt": "#ff9b93",
            "info_txt": "#a8c9ee", "ok_bg": "#123a37", "warn_bg": "#3d2b18",
            "err_bg": "#3e2124", "info_bg": "#172e45",
            "action": "#b4d642", "action_hover": "#c8e95e",
        },
    },
}


def _mix_hex(first: str, second: str, ratio: float) -> str:
    """Mélange deux couleurs opaques (#rrggbb) ; ratio 0 → premier, 1 → second."""
    a, b = QColor(first), QColor(second)
    return "#{:02x}{:02x}{:02x}".format(
        round(a.red() + (b.red() - a.red()) * ratio),
        round(a.green() + (b.green() - a.green()) * ratio),
        round(a.blue() + (b.blue() - a.blue()) * ratio))


def _assemble_kit_palette(mode: str, values: dict[str, str]) -> dict[str, str]:
    """Palette complète d'un kit : jetons de base, accent_bg dérivé et segments."""
    out = {name: values[name] for name in _BASE_PALETTE_TOKENS}
    out["accent_bg"] = _mix_hex(out["surface"], out["accent"], 0.22 if mode == "light" else 0.18)
    out.update(_SEGMENTS[mode])
    return out


_KIT_PALETTES: dict[str, dict[str, dict[str, str]]] = {
    "azimut": {
        "light": {name: pair[0] for name, pair in _PALETTE.items()},
        "dark": {name: pair[1] for name, pair in _PALETTE.items()},
    },
    **{
        kit: {mode: _assemble_kit_palette(mode, values) for mode, values in modes.items()}
        for kit, modes in _KIT_SOURCE.items()
    },
}
# Variantes à contraste élevé propres aux kits : liserés et focus assez francs pour
# garder 3:1 sur les surfaces, le fond et les creux de chaque mode.
_KIT_HIGH_CONTRAST: dict[str, dict[str, tuple[str, str]]] = {
    "azimut": _HIGH_CONTRAST,
    "dune": {"border": ("#8d7761", "#8f8176"), "focus": ("#074a52", "#9af0ee")},
    "boreale": {"border": ("#5d7d85", "#6f8b94"), "focus": ("#7a214d", "#ffc4df")},
    "graphite": {"border": ("#71777e", "#7f848b"), "focus": ("#654200", "#fff0a8")},
    "amethyste": {"border": ("#7a6792", "#7b6b90"), "focus": ("#3b4d00", "#e9ffa6")},
}


def _glass_for(mode: str, p: dict[str, str]) -> dict[str, str]:
    """Jetons de verre d'un kit, dérivés de sa palette claire ou sombre."""
    pre = lambda alpha, hexa: "#" + alpha + hexa[1:]
    if mode == "dark":
        field_bottom = _mix_hex(p["surface"], p["bg"], 0.35)
        return {
            "bg_top": p["bg"], "bg_bottom": p["bg"],
            "glass_panel": pre("f2", p["surface"]),
            "glass_panel_alt": pre("ff", p["surface"]),
            "glass_card": pre("b8", p["surface"]),
            "glass_rail": pre("fa", p["bg"]),
            "glass_stroke": pre("66", p["border"]),
            "glass_stroke_soft": pre("33", p["border"]),
            "glass_shine": "#66ffffff",
            "glass_field": pre("ff", p["surface"]),
            "glass_field_top": p["surface"],
            "glass_field_bottom": field_bottom,
            "glass_table": pre("ff", p["surface"]),
            "glass_table_alt": pre("ff", p["surface"]),
            "glass_menu": pre("fc", p["surface"]),
            "glass_button_top": p["secondary"],
            "glass_button_bottom": p["surface"],
            "glass_button_hover_top": p["secondary_hover"],
            "glass_button_hover_bottom": p["secondary"],
            "glass_button_pressed_top": p["surface_sunken"],
            "glass_button_pressed_bottom": p["bg"],
            "page_hover": "#00000000",
            "action": p["action"], "action_hover": p["action_hover"],
        }
    lifted = _mix_hex(p["surface"], "#ffffff", 0.35)
    table_alt = _mix_hex(p["surface_alt"], "#ffffff", 0.35)
    btn_top = _mix_hex(p["secondary"], "#ffffff", 0.30)
    btn_bottom = _mix_hex(p["secondary"], p["surface_alt"], 0.45)
    return {
        "bg_top": p["bg"], "bg_bottom": p["bg"],
        "glass_panel": pre("fb", lifted),
        "glass_panel_alt": lifted,
        "glass_card": pre("e2", lifted),
        "glass_rail": pre("f4", p["surface"]),
        "glass_stroke": pre("88", p["border"]),
        "glass_stroke_soft": pre("44", p["border"]),
        "glass_shine": pre("cc", lifted),
        "glass_field": pre("fd", lifted),
        "glass_field_top": lifted,
        "glass_field_bottom": p["surface_alt"],
        "glass_table": lifted,
        "glass_table_alt": table_alt,
        "glass_menu": pre("fd", lifted),
        "glass_button_top": btn_top,
        "glass_button_bottom": btn_bottom,
        "glass_button_hover_top": lifted,
        "glass_button_hover_bottom": p["surface_alt"],
        "glass_button_pressed_top": p["secondary_hover"],
        "glass_button_pressed_bottom": _mix_hex(p["secondary_hover"], p["border"], 0.30),
        "page_hover": "#18" + p["focus"][1:],
        "action": p["action"], "action_hover": p["action_hover"],
    }


_KIT_GLASS: dict[str, dict[str, dict[str, str]]] = {
    "azimut": _GLASS,
    **{
        kit: {mode: _glass_for(mode, values) for mode, values in modes.items()}
        for kit, modes in _KIT_SOURCE.items()
    },
}
_KIT_AURORA: dict[str, dict[str, tuple[tuple[float, float, float, str, int], ...]]] = {
    "azimut": _AURORA,
    "dune": {
        "light": ((0.25, -0.15, 0.95, "#d98a3c", 20),),
        "dark": ((0.25, -0.15, 0.95, "#e8863a", 16),),
    },
    "boreale": {
        "light": ((0.22, -0.18, 0.90, "#2aa7b5", 16), (0.85, -0.10, 0.65, "#8b6cf0", 12)),
        "dark": ((0.22, -0.18, 0.90, "#1fb6a6", 26), (0.85, -0.10, 0.65, "#7c5cff", 16)),
    },
    "graphite": {
        "light": ((0.30, -0.20, 1.0, "#5b8fd8", 12),),
        "dark": ((0.30, -0.20, 1.0, "#6a9df2", 12),),
    },
    "amethyste": {
        "light": ((0.25, -0.16, 0.95, "#8b5cf6", 17), (0.84, -0.12, 0.70, "#ec6f9a", 10)),
        "dark": ((0.25, -0.16, 0.95, "#8b5cf6", 24), (0.84, -0.12, 0.70, "#d9468f", 12)),
    },
}


@lru_cache(maxsize=32)
def _palette_cached(theme: str, high_contrast: bool, kit: str) -> dict[str, str]:
    """Palette mémorisée (ne pas modifier le dictionnaire renvoyé)."""
    if theme not in THEMES:
        raise ValueError(f"Thème inconnu : {theme!r}")
    if kit not in KITS:
        raise ValueError(f"Kit inconnu : {kit!r}")
    idx = 1 if theme == "dark" else 0
    out = dict(_KIT_PALETTES[kit][theme])
    if high_contrast:
        out.update({name: pair[idx] for name, pair in _KIT_HIGH_CONTRAST[kit].items()})
    return out


def palette(theme: str, high_contrast: bool = False, kit: str = "azimut") -> dict[str, str]:
    """Couleurs (hexadécimal) de tous les tokens pour un thème et un kit donnés."""
    return dict(_palette_cached(theme, bool(high_contrast), kit))


@lru_cache(maxsize=64)
def _glass_style_cached(theme: str, reduce_transparency: bool, kit: str) -> dict[str, str]:
    """Jetons du verre mémorisés (ne pas modifier le dictionnaire renvoyé)."""
    if theme not in THEMES:
        raise ValueError(f"Thème inconnu : {theme!r}")
    if kit not in KITS:
        raise ValueError(f"Kit inconnu : {kit!r}")
    style = dict(_KIT_GLASS[kit][theme])
    style["bg"] = _palette_cached(theme, False, kit)["bg"]  # fond de page, pour peindre l'environnement
    if reduce_transparency:
        for key, value in style.items():
            if key.startswith("glass_") and key not in ("glass_stroke", "glass_stroke_soft") and len(value) == 9:
                style[key] = "#ff" + value[3:]
        style["glass_shine"] = "#00FFFFFF"
    return style


def glass_style(theme: str, reduce_transparency: bool = False, kit: str = "azimut") -> dict[str, str]:
    """Jetons du verre (translucides, dégradés de boutons, fond) pour thème et kit donnés.

    ``reduce_transparency`` rend opaques les surfaces en verre et coupe le reflet :
    le réglage système « Réduire la transparence » retrouve alors des plaques nettes.
    """
    return dict(_glass_style_cached(theme, bool(reduce_transparency), kit))


@lru_cache(maxsize=64)
def _neu_style_cached(theme: str, high_contrast: bool, kit: str) -> dict[str, str]:
    """Jetons du style Neumorphism, dérivés de la palette (compatibles tous kits)."""
    if theme not in THEMES:
        raise ValueError(f"Thème inconnu : {theme!r}")
    if kit not in KITS:
        raise ValueError(f"Kit inconnu : {kit!r}")
    p = _palette_cached(theme, high_contrast, kit)
    if theme == "dark":
        base = _mix_hex(p["bg"], p["surface"], 0.46)
        top = _mix_hex(base, "#ffffff", 0.10)
        bottom = _mix_hex(base, "#000000", 0.26)
        inset = _mix_hex(base, "#000000", 0.22)
        inset_top = _mix_hex(inset, "#000000", 0.34)
        inset_bottom = _mix_hex(inset, "#ffffff", 0.10)
        edge_light = _mix_hex(base, "#ffffff", 0.28)
        edge_dark = _mix_hex(base, "#000000", 0.58)
        shadow_col = _mix_hex(base, "#000000", 0.72)
        light_col = _mix_hex(base, "#ffffff", 0.62)
        top_hover = _mix_hex(top, "#ffffff", 0.16)
        bottom_hover = _mix_hex(bottom, "#ffffff", 0.06)
        hover = "#16" + _mix_hex(base, "#ffffff", 0.55)[1:]
        border = _mix_hex(base, p["border"], 0.70)
    else:
        base = _mix_hex(p["bg"], p["surface"], 0.34)
        top = _mix_hex(base, "#ffffff", 0.30)
        bottom = _mix_hex(base, "#000000", 0.05)
        inset = _mix_hex(base, p["border"], 0.10 if high_contrast else 0.22)
        inset_top = _mix_hex(inset, "#000000", 0.09)
        inset_bottom = _mix_hex(inset, "#ffffff", 0.32)
        edge_light = _mix_hex(base, "#ffffff", 0.68)
        edge_dark = _mix_hex(base, "#000000", 0.22)
        shadow_col = _mix_hex(base, "#000000", 0.42)
        light_col = _mix_hex(base, "#ffffff", 0.80)
        top_hover = _mix_hex(top, "#ffffff", 0.24)
        bottom_hover = _mix_hex(bottom, "#ffffff", 0.14)
        hover = "#14" + p["text"][1:]
        border = _mix_hex(base, p["border"], 0.62)
    if high_contrast:
        # Contraste élevé : le bord et le contour atteignent 3:1 face à tous les fonds
        # de relief, dégradés de face et survols compris (WCAG 1.4.11).
        edge_dark = _mix_hex(edge_dark, "#000000", 0.30 if theme == "dark" else 0.45)
        edge_light = _mix_hex(edge_light, "#ffffff", 0.50 if theme == "dark" else 0.22)
        if theme == "dark":
            border = _mix_hex(border, "#ffffff", 0.55)
        else:
            border = _mix_hex(border, p["text"], 0.65)
    return {
        "neu_base": base, "neu_top": top, "neu_bottom": bottom,
        "neu_top_hover": top_hover, "neu_bottom_hover": bottom_hover,
        "neu_inset": inset, "neu_inset_top": inset_top, "neu_inset_bottom": inset_bottom,
        "neu_edge_light": edge_light, "neu_edge_dark": edge_dark,
        "neu_border": border, "neu_hover": hover,
        "neu_shadow": shadow_col, "neu_light": light_col,
    }


def neu_style(theme: str, high_contrast: bool = False, kit: str = "azimut") -> dict[str, str]:
    """Jetons neumorphes (hexadécimaux) pour un thème, un contraste et un kit donnés."""
    return dict(_neu_style_cached(theme, bool(high_contrast), kit))


def aurora_layers(theme: str, kit: str = "azimut") -> tuple[tuple[float, float, float, str, int], ...]:
    """Halos colorés de l'arrière-plan : position et rayon relatifs, couleur, opacité."""
    if theme not in THEMES:
        raise ValueError(f"Thème inconnu : {theme!r}")
    if kit not in KITS:
        raise ValueError(f"Kit inconnu : {kit!r}")
    return _KIT_AURORA[kit][theme]


def normalize_icon_theme(value: Any) -> str:
    """Thème d'icônes valide ; toute valeur inconnue retombe sur Papicons.

    « lucide » était la clé de l'ancien thème statique : une préférence restée sur le
    disque bascule sur le thème animé qui le remplace.
    """
    name = str(value or "").strip().lower()
    if name == "lucide":
        return "animated"
    return name if name in ICON_THEMES else "papicons"


def normalize_selection_style(value: Any) -> str:
    """Marquage de ligne valide ; toute valeur inconnue revient à la barre orange."""
    name = str(value or "").strip().lower()
    return name if name in SELECTION_STYLES else "bar"


# Noms affichés des kits, dans l'ordre de KITS. Les identifiants internes gardent les
# anciens noms de couleur (dune, boreale, graphite, amethyste) pour relire les
# préférences enregistrées ; le nom affiché suit la couleur d'accent du kit.
_KIT_LABELS: dict[str, str] = {
    "azimut": QT_TRANSLATE_NOOP("PreferencesPage", "Azimut"),
    "dune": QT_TRANSLATE_NOOP("PreferencesPage", "Lagon"),
    "boreale": QT_TRANSLATE_NOOP("PreferencesPage", "Aurore"),
    "graphite": QT_TRANSLATE_NOOP("PreferencesPage", "Signal"),
    "amethyste": QT_TRANSLATE_NOOP("PreferencesPage", "Absinthe"),
}


def kit_display_name(kit: str) -> str:
    """Nom traduit d'un kit de couleurs ; un identifiant inconnu retombe sur Azimut."""
    return QCoreApplication.translate("PreferencesPage", _KIT_LABELS[normalize_kit(kit)])


# Noms affichés des styles d'interface, dans l'ordre de STYLES.
_STYLE_LABELS: dict[str, str] = {
    "basic": QT_TRANSLATE_NOOP("PreferencesPage", "Basic"),
    "neumorphism": QT_TRANSLATE_NOOP("PreferencesPage", "Neumorphism"),
}


def style_display_name(style: str) -> str:
    """Nom traduit d'un style d'interface ; un identifiant inconnu retombe sur le style par défaut."""
    return QCoreApplication.translate("PreferencesPage", _STYLE_LABELS[normalize_style(style)])


def point_size_floor(base_point_size: float) -> float:
    """Plancher du corps de texte pour une taille de système donnée.

    Le plancher fixe de 10 pt d'avant ne laissait aucune marge sous 100 % aux systèmes dont
    la police fait moins : sur Windows (9 pt), 100 %, 90 % et 80 % donnaient tous 10 pt et
    seules les marges rétrécissaient. Le plancher suit donc la taille du système sans jamais
    la dépasser, et garde un minimum absolu pour la lisibilité.
    """
    return min(MIN_POINT_SIZE, float(base_point_size))


def _screen_density(screen: QScreen | None = None) -> float | None:
    """Pixels logiques par pouce d'un écran (le principal par défaut), None si inconnue.

    Hors écran (tests, CI), la taille physique rapportée est une valeur de synthèse
    (800 × 800 px pour 203,2 mm) : calibrer dessus figerait un zoom arbitraire.
    """
    if QGuiApplication.platformName() == "offscreen":
        return None
    screen = screen if screen is not None else QGuiApplication.primaryScreen()
    if screen is None:
        return None
    width = screen.geometry().width()
    millimetres = screen.physicalSize().width()
    if width <= 0 or millimetres <= 0:
        return None
    return width / (millimetres / 25.4)


def screen_key(screen: QScreen) -> str:
    """Clé d'un écran : son nom et son facteur d'échelle.

    Le facteur fait partie de la clé : le même moniteur passé de 150 % à 200 % (ou deux
    écrans portant le même nom de modèle) doit garder deux réglages distincts.
    """
    return f"{screen.name() or 'écran'}|{float(screen.devicePixelRatio()):.2f}"


def calibrated_zoom(base_point_size: float, logical_dpi: float, density: float) -> float:
    """Zoom amenant le corps de texte à ~2,3 mm sur un écran de densité donnée.

    Le corps vaut ``base × logical_dpi / 72`` pixels logiques (conversion point → pixel de
    Qt), donc ``corps / densité × 25,4`` millimètres. La densité seule relie un pixel à une
    taille physique : la résolution en pixels, elle, ne dit rien (un 27" 4K à 200 % est
    moins dense qu'un 13" en 1440 × 900). Le résultat est borné à 0,85–1,25, puis ramené
    au cran proposé le plus proche pour que les préférences affichent la valeur réelle.
    """
    if base_point_size <= 0 or logical_dpi <= 0 or density <= 0:
        return 1.0
    body_mm = (base_point_size * logical_dpi / 72.0) / density * 25.4
    if body_mm <= 0:
        return 1.0
    wanted = max(CALIBRATION_MIN, min(CALIBRATION_MAX, TARGET_BODY_MM / body_mm))
    steps = [step for step in ZOOM_STEPS if CALIBRATION_MIN <= step <= CALIBRATION_MAX]
    return min(steps, key=lambda step: abs(step - wanted))


def clamp_zoom(value: Any) -> float:
    """Ramène une valeur quelconque dans 0.8–1.6 (1.0 si elle est inexploitable)."""
    try:
        z = float(value)
    except (TypeError, ValueError):
        return 1.0
    if math.isnan(z):
        return 1.0
    return max(ZOOM_MIN, min(ZOOM_MAX, z))


def repolish(widget: QWidget) -> None:
    """À appeler après un changement de propriété dynamique (kind, level, dragOver…)."""
    style = widget.style()
    style.unpolish(widget)
    style.polish(widget)
    widget.update()


_busy_cursor_depth = 0


@contextmanager
def busy_cursor() -> Iterator[None]:
    """Affiche le curseur système d'attente pendant une opération bloquante.

    Qt ne met le curseur à jour qu'en traitant la boucle d'événements : on la laisse
    peindre le curseur d'attente avant l'opération, sans accepter de nouveaux clics.
    Les appels imbriqués partagent le même curseur, restauré une seule fois.
    """
    global _busy_cursor_depth
    if QApplication.instance() is None:
        yield
        return
    if _busy_cursor_depth == 0:
        QApplication.setOverrideCursor(Qt.CursorShape.WaitCursor)
    _busy_cursor_depth += 1
    try:
        if _busy_cursor_depth == 1:
            QApplication.processEvents(QEventLoop.ProcessEventsFlag.ExcludeUserInputEvents)
        yield
    finally:
        _busy_cursor_depth -= 1
        if _busy_cursor_depth == 0 and QApplication.instance() is not None:
            QApplication.restoreOverrideCursor()
            QApplication.processEvents(QEventLoop.ProcessEventsFlag.ExcludeUserInputEvents)


# ─────────────────────────────────────────────────────────────────────────────
# Anneau de focus
# ─────────────────────────────────────────────────────────────────────────────
_FOCUS_RING_OBJECTS = frozenset({"Card", "ContentCard", "DropZone"})
_KEYBOARD_FOCUS_REASONS = frozenset({
    Qt.FocusReason.TabFocusReason, Qt.FocusReason.BacktabFocusReason, Qt.FocusReason.ShortcutFocusReason,
})

# Le filtre voit *tous* les événements de l'application : on écarte les autres types
# par une seule comparaison ensembliste avant tout travail (des milliers par seconde).
_FOCUS_EVENTS = frozenset({
    QEvent.Type.MouseButtonPress, QEvent.Type.FocusIn, QEvent.Type.FocusOut,
})


def _has_focus_ring(widget: QWidget) -> bool:
    """Widgets dont le contour réagit au focus (boutons, cartes, zones de dépôt)."""
    return (isinstance(widget, QAbstractButton)
            or widget.property("focusRing") is True
            or widget.objectName() in _FOCUS_RING_OBJECTS)


class _FocusRingFilter(QObject):
    """N'allume le contour de focus qu'après une navigation au clavier.

    Qt conserve le focus après un clic souris : sans ce filtre, la carte Azimut cliquée (ou le
    bouton qui a ouvert l'onglet) restait cerclé d'orange, comme s'il était encore la cible
    active. La raison du focus est donc consignée dans la propriété dynamique « keyboardFocus »,
    que la feuille de style consulte ; un focus repris à la souris l'efface.
    """

    def eventFilter(self, watched: object, event: QEvent) -> bool:  # noqa: N802
        # Filtre installé sur toute l'application : pendant la destruction d'un widget,
        # Qt peut encore l'appeler avec un objet ou un événement déjà détruit.
        if not isValid(event) or not isValid(watched):
            return False
        kind = event.type()
        if kind not in _FOCUS_EVENTS:
            return False
        if not isinstance(watched, QWidget):
            return False
        if kind == QEvent.Type.MouseButtonPress:
            # Widget déjà focalisé au clavier : Qt n'émet pas de nouveau FocusIn, il faut
            # donc éteindre l'anneau ici, y compris quand le clic tombe sur un enfant.
            widget: QWidget | None = watched
            while widget is not None:
                if widget.property("keyboardFocus"):
                    widget.setProperty("keyboardFocus", False)
                    repolish(widget)
                    break
                widget = widget.parentWidget()
        elif not isinstance(event, QFocusEvent):
            return False
        elif kind == QEvent.Type.FocusIn and _has_focus_ring(watched):
            keyboard = event.reason() in _KEYBOARD_FOCUS_REASONS
            if watched.property("keyboardFocus") != keyboard:
                watched.setProperty("keyboardFocus", keyboard)
                repolish(watched)
        elif kind == QEvent.Type.FocusOut and watched.property("keyboardFocus"):
            watched.setProperty("keyboardFocus", False)
            repolish(watched)
        return False


def _install_app_filter(app: QApplication, attr: str, filter_type: type[QObject]) -> None:
    """Pose un filtre global sur l'application une seule fois (attribut marqueur)."""
    if getattr(app, attr, None) is not None:
        return
    flt = filter_type(app)
    app.installEventFilter(flt)
    setattr(app, attr, flt)


def install_focus_ring_filter(app: QApplication) -> None:
    """Installe le filtre d'anneau de focus une seule fois par application."""
    _install_app_filter(app, "_azimut_focus_filter", _FocusRingFilter)


# ─────────────────────────────────────────────────────────────────────────────
# Infobulles arrondies
# ─────────────────────────────────────────────────────────────────────────────
class _TooltipFilter(QObject):
    """Rend translucide la fenêtre des infobulles Qt (QTipLabel).

    QToolTip est une fenêtre de premier niveau opaque : le rayon du QSS ne coupe que le
    tracé, tandis que les coins restent remplis par la couleur du fond, d'où un haut
    carré. Le filtre s'applique à l'événement Polish de chaque QTipLabel, avant la
    création de la fenêtre native, pour que les coins hors du rayon soient transparents.
    """

    def eventFilter(self, watched: object, event: QEvent) -> bool:  # noqa: N802
        # Filtre installé sur toute l'application : pendant la destruction d'un widget,
        # Qt peut encore l'appeler avec un objet ou un événement déjà détruit.
        if not isValid(event) or not isValid(watched):
            return False
        if not (event.type() == QEvent.Type.Polish
                and isinstance(watched, QWidget)
                and watched.inherits("QTipLabel")):
            return False
        watched.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground, True)
        # Fenêtre sans cadre (translucidité documentée) et sans ombre native rectangulaire.
        watched.setWindowFlags(watched.windowFlags()
                               | Qt.WindowType.FramelessWindowHint
                               | Qt.WindowType.NoDropShadowWindowHint)
        return False


def install_tooltip_filter(app: QApplication) -> None:
    """Installe le filtre des infobulles arrondies une seule fois par application."""
    _install_app_filter(app, "_azimut_tooltip_filter", _TooltipFilter)


# ─────────────────────────────────────────────────────────────────────────────
# Feuille de style
# ─────────────────────────────────────────────────────────────────────────────

_FILLED_KINDS = (
    ("primary", "action", "action_hover"),
    ("success", "success", "success_hover"),
    ("danger", "danger", "danger_hover"),
    ("pause", "pause", "pause_hover"),
    ("accent", "accent", "accent_hover"),
)
# Variantes pleines : même liste que la feuille de style, partagée avec les contrôles.
FILLED_BUTTON_KINDS: tuple[str, ...] = tuple(kind for kind, _base, _hover in _FILLED_KINDS)

# Encres portées par un bouton plein : le blanc franc et l'encre des surfaces.
INK_LIGHT = "#ffffff"
INK_DARK = "#10171a"


def _luminance(color: QColor) -> float:
    """Luminance relative WCAG d'une couleur (0 → 1)."""
    def channel(value: float) -> float:
        value = max(0.0, min(1.0, value))
        return value / 12.92 if value <= 0.03928 else ((value + 0.055) / 1.055) ** 2.4
    red, green, blue, _alpha = color.getRgbF()
    return 0.2126 * channel(red) + 0.7152 * channel(green) + 0.0722 * channel(blue)


def contrast_ratio(first: str | QColor, second: str | QColor) -> float:
    """Rapport de contraste WCAG entre deux couleurs (1 → 21)."""
    first_lum, second_lum = _luminance(QColor(first)), _luminance(QColor(second))
    high, low = max(first_lum, second_lum), min(first_lum, second_lum)
    return (high + 0.05) / (low + 0.05)


def ink_on(fill: str | QColor) -> str:
    """Encre la plus lisible sur un fond plein : blanc ou encre des surfaces.

    L'orange d'action du thème clair est volontairement assombri pour les repères non
    textuels (cases, curseurs, sélection) : posé en aplat de bouton, l'encre foncée n'y
    tenait que 2,6:1 et le libellé paraissait éteint. Le choix se fait donc sur le
    contraste réel de chaque fond, pas sur une liste de teintes.
    """
    light = contrast_ratio(INK_LIGHT, fill)
    dark = contrast_ratio(INK_DARK, fill)
    return INK_LIGHT if light >= dark else INK_DARK


def _readable_on_surfaces(color: str, *backgrounds: str, minimum: float = 4.5) -> str:
    """Teinte d'accent lisible (≥ 4,5:1) sur tous les fonds donnés.

    Garde la teinte si elle passe le seuil ; sinon la rapproche du blanc sur fond
    sombre ou du noir sur fond clair, par pas de 5 %, jusqu'au seuil.
    """
    if not backgrounds or all(contrast_ratio(color, bg) >= minimum for bg in backgrounds):
        return color
    mean_luminance = sum(_luminance(QColor(bg)) for bg in backgrounds) / len(backgrounds)
    target = "#ffffff" if mean_luminance < 0.5 else "#000000"
    for step in range(1, 21):
        candidate = _mix_hex(color, target, step / 20)
        if all(contrast_ratio(candidate, bg) >= minimum for bg in backgrounds):
            return candidate
    return target


def _kind_rules(p: dict[str, str], g: dict[str, str], *, legacy_ink: bool = False,
                pad_v: int = 5, pad_h: int = 11) -> str:
    """Variantes de boutons (propriété dynamique « kind »).

    Pour le kit d'origine (``legacy_ink``), la règle de survol reste exactement la
    règle historique ; pour les kits ajoutés, l'encre de survol est recalculée si le
    fond change de famille de contraste.

    Au focus clavier, un bouton plein reçoit un liseré de 2 px dans la couleur de son
    encre : il tranche avec l'aplat (4,5:1 minimum) dans les deux modes, alors que le
    liseré d'accent se confondait avec le fond du bouton en clair. La marge interne
    perd 1 px de chaque côté (``pad_v``/``pad_h``, dérivés des marges de base de la
    feuille) pour que le bouton garde exactement sa taille.
    """
    out: list[str] = []
    colors = {**p, **g}
    for kind, base, hover in _FILLED_KINDS:
        base_color, hover_color = colors[base], colors[hover]
        ink = ink_on(base_color)
        hover_ink = ink_on(hover_color)
        pressed = QColor(base_color).darker(112).name()
        out.append(f'QPushButton[kind="{kind}"] {{ background-color: {base_color}; color: {ink}; '
                   f'border-color: {base_color}; }}')
        hover_rule = (f'QPushButton[kind="{kind}"]:hover {{ background-color: {hover_color}; '
                      f'border-color: {hover_color};')
        if not legacy_ink and hover_ink != ink:
            hover_rule += f' color: {hover_ink};'
        out.append(hover_rule + ' }')
        out.append(f'QPushButton[kind="{kind}"]:pressed {{ background-color: {pressed}; }}')
        out.append(f'QPushButton[kind="{kind}"]:focus[keyboardFocus="true"] {{ '
                   f'border: 2px solid {ink}; padding: {pad_v}px {pad_h}px; }}')
    out.append(f'QPushButton[kind="secondary"] {{ background-color: {p["surface"]}; '
               f'color: {p["text"]}; border-color: {p["border"]}; }}')
    out.append(f'QPushButton[kind="secondary"]:hover {{ background-color: {p["secondary"]}; '
               f'border-color: {p["muted"]}; }}')
    out.append(f'QPushButton[kind="ghost"] {{ background: transparent; color: {p["muted"]}; '
               'border-color: transparent; }')
    out.append(f'QPushButton[kind="ghost"]:hover {{ background-color: {p["secondary"]}; color: {p["text"]}; '
               f'border-color: {p["border"]}; }}')
    # Bouton d'état (journal affiché) : même surface qu'au survol, maintenue enfoncée.
    out.append(f'QPushButton[kind="ghost"]:checked {{ background-color: {p["secondary"]}; '
               f'color: {p["text"]}; border-color: {p["border"]}; }}')
    out.append(f'QPushButton[kind="ghost"]:checked:hover {{ background-color: {p["secondary_hover"]}; '
               f'color: {p["text"]}; border-color: {p["muted"]}; }}')
    return "\n".join(out)


def _neu_kind_rules(p: dict[str, str], g: dict[str, str], neu: dict[str, str], *,
                    pad_v: int = 5, pad_h: int = 11) -> str:
    """Variantes de boutons pleins et secondaires en style Neumorphism."""
    out: list[str] = []
    colors = {**p, **g}
    dark = QColor(neu["neu_base"]).lightnessF() < 0.5
    for kind, base, hover in _FILLED_KINDS:
        base_color, hover_color = colors[base], colors[hover]
        ink = ink_on(base_color)
        hover_ink = ink_on(hover_color)
        pressed = QColor(base_color).darker(112).name()
        edge_light = _mix_hex(base_color, "#ffffff", 0.34)
        edge_dark = _mix_hex(base_color, "#000000", 0.26)
        hover_light = _mix_hex(hover_color, "#ffffff", 0.34)
        hover_dark = _mix_hex(hover_color, "#000000", 0.26)
        # Aplat uni (contraste d'encre garanti) + biseau clair/foncé : le relief vient
        # des liserés, pas d'un dégradé qui ferait tomber l'encre sous 4,5:1.
        out.append(
            f'QPushButton[kind="{kind}"] {{ background-color: {base_color}; color: {ink}; '
            f'border-top: 1px solid {edge_light}; border-left: 1px solid {edge_light}; '
            f'border-right: 1px solid {edge_dark}; border-bottom: 1px solid {edge_dark}; }}')
        hover_rule = (
            f'QPushButton[kind="{kind}"]:hover {{ background-color: {hover_color}; '
            f'border-top: 1px solid {hover_light}; border-left: 1px solid {hover_light}; '
            f'border-right: 1px solid {hover_dark}; border-bottom: 1px solid {hover_dark};')
        if hover_ink != ink:
            hover_rule += f' color: {hover_ink};'
        out.append(hover_rule + ' }')
        out.append(
            f'QPushButton[kind="{kind}"]:pressed {{ background-color: {pressed}; '
            f'border-top: 1px solid {edge_dark}; border-left: 1px solid {edge_dark}; '
            f'border-right: 1px solid {edge_light}; border-bottom: 1px solid {edge_light}; }}')
        out.append(f'QPushButton[kind="{kind}"]:focus[keyboardFocus="true"] {{ '
                   f'border: 2px solid {ink}; padding: {pad_v}px {pad_h}px; }}')
    top_hover = _mix_hex(neu["neu_top"], "#ffffff", 0.16 if dark else 0.22)
    bottom_hover = _mix_hex(neu["neu_bottom"], "#ffffff", 0.06 if dark else 0.14)
    raised = (f'background-color: qlineargradient(x1:0, y1:0, x2:1, y2:1, stop:0 {neu["neu_top"]}, '
              f'stop:0.5 {neu["neu_base"]}, stop:1 {neu["neu_bottom"]})')
    raised_hover = (f'background: qlineargradient(x1:0, y1:0, x2:1, y2:1, stop:0 {top_hover}, '
                    f'stop:0.5 {neu["neu_base"]}, stop:1 {bottom_hover})')
    bevel = (f'border-top: 1px solid {neu["neu_edge_light"]}; border-left: 1px solid {neu["neu_edge_light"]}; '
             f'border-right: 1px solid {neu["neu_edge_dark"]}; border-bottom: 1px solid {neu["neu_edge_dark"]};')
    pressed = (f'background-color: qlineargradient(x1:0, y1:0, x2:1, y2:1, stop:0 {neu["neu_inset_top"]}, '
               f'stop:0.55 {neu["neu_inset"]}, stop:1 {neu["neu_inset_bottom"]})')
    pressed_bevel = (f'border-top: 1px solid {neu["neu_edge_dark"]}; '
                     f'border-left: 1px solid {neu["neu_edge_dark"]}; '
                     f'border-right: 1px solid {neu["neu_edge_light"]}; '
                     f'border-bottom: 1px solid {neu["neu_edge_light"]};')
    out.append(f'QPushButton[kind="secondary"] {{ {raised}; color: {p["text"]}; {bevel} }}')
    out.append(f'QPushButton[kind="secondary"]:hover {{ {raised_hover}; {bevel} }}')
    out.append(f'QPushButton[kind="secondary"]:pressed {{ {pressed}; {pressed_bevel} }}')
    out.append(f'QPushButton[kind="ghost"] {{ background: transparent; color: {p["muted"]}; border-color: transparent; }}')
    out.append(f'QPushButton[kind="ghost"]:hover {{ background: qlineargradient(x1:0, y1:0, x2:1, y2:1, '
               f'stop:0 {top_hover}, stop:1 {bottom_hover}); color: {p["text"]}; border-color: transparent; }}')
    out.append(f'QPushButton[kind="ghost"]:pressed {{ background-color: {neu["neu_inset"]}; '
               f'color: {p["text"]}; border-color: transparent; }}')
    out.append(f'QPushButton[kind="ghost"]:checked {{ {raised}; color: {p["text"]}; {bevel} }}')
    out.append(f'QPushButton[kind="ghost"]:checked:hover {{ {raised_hover}; color: {p["text"]}; {bevel} }}')
    out.append(f'QPushButton[kind="ghost"]:checked:pressed {{ {pressed}; {pressed_bevel} '
               f'color: {p["text"]}; }}')
    # Le focus clavier reste visible dans tous les états (coché ou pressé compris).
    out.append(f'QPushButton[kind="secondary"]:focus[keyboardFocus="true"] {{ '
               f'border: 2px solid {p["focus"]}; padding: {pad_v}px {pad_h}px; }}')
    out.append(f'QPushButton[kind="ghost"]:focus[keyboardFocus="true"] {{ '
               f'border: 2px solid {p["focus"]}; padding: {pad_v}px {pad_h}px; }}')
    return "\n".join(out)


def build_qss(theme: str, zoom: float = 1.0, *,
              high_contrast: bool = False, reduce_transparency: bool = False,
              base_point_size: float = BASE_POINT_SIZE, kit: str = "azimut",
              style: str = "basic") -> str:
    """Feuille de style complète pour un thème, un kit, un zoom et l'accessibilité.

    ``base_point_size`` est la taille de corps du système : 100 % la restitue telle
    quelle, sans l'agrandir artificiellement.
    """
    p = palette(theme, high_contrast, kit=kit)
    g = glass_style(theme, reduce_transparency, kit=kit)
    z = clamp_zoom(zoom)
    base = max(MIN_POINT_SIZE, float(base_point_size))
    floor = point_size_floor(base)
    mapping: dict[str, str] = dict(p)
    mapping.update(g)
    # Encre des textes sélectionnés (menus, listes, champs) : blanche sur le kit
    # d'origine ; pour les autres kits, calculée sur l'aplat d'action réel.
    mapping["selection_ink"] = "#ffffff" if kit == "azimut" else ink_on(g["action"])
    # Voile de survol des cellules : translucide pour laisser lire la couleur de ligne.
    veil = hover_veil(theme)
    mapping["hover_veil"] = f"#{veil.alpha():02x}{veil.red():02x}{veil.green():02x}{veil.blue():02x}"
    # Encre des CTA des cartes en verre : accent lisible sur la carte et au survol.
    mapping["card_cta"] = _readable_on_surfaces(p["focus"], p["surface"], p["secondary"])
    scale = {n: max(1, round(n * z)) for n in (2, 4, 6, 8, 10, 12, 14, 16, 24, 32)}
    for n, value in scale.items():
        mapping[f"p{n}"] = f"{value}px"
    # Focus des champs sur 2 px : le padding perd 1 px de chaque côté pour garder
    # exactement le gabarit Basic (même contrat que les boutons).
    mapping["field_pad_v"] = f"{max(1, scale[6] - 1)}px"
    mapping["field_pad_h"] = f"{max(1, scale[10] - 1)}px"
    indicator = max(12, round(16 * z))
    mapping["ind"] = f"{indicator}px"                     # cases et radios suivent le zoom
    mapping["ind_r"] = f"{max(3, round(indicator * 0.31))}px"
    mapping["ind_radio"] = f"{indicator // 2}px"
    # Tout dérive du corps réel (base × zoom) : les rapports restent identiques d'une
    # plateforme à l'autre, seule l'échelle change.
    body = max(floor, base * z)
    title = max(floor, round(body * TITLE_SIZE_RATIO, 1))
    mapping["module_title_size"] = f"{title:g}pt"       # nom du module : rang de titre
    mapping["dialog_title_size"] = f"{title:g}pt"
    mapping["welcome_title_size"] = f"{max(floor, round(body * 1.55, 1)):g}pt"
    mapping["side_title_size"] = f"{body:g}pt"          # « Réglages » : rang du corps
    mapping["caption_size"] = f"{max(floor, round(body * CAPTION_SIZE_RATIO, 1)):g}pt"
    check_ink = "#ffffff" if kit == "azimut" else ink_on(g["action"])
    images = build_images(theme, p, kit=kit, check_color=check_ink)
    for name in ("check", "radio", "chevron_right", "chevron_down", "chevron_up"):
        mapping[f"img_{name}"] = f'url("{images[name]}")' if name in images else "none"
    pad_v, pad_h = max(1, scale[6] - 1), max(1, scale[12] - 1)
    qss = _QSS.substitute(mapping)
    qss = qss.replace("__KINDS__", _kind_rules(p, g, legacy_ink=(kit == "azimut"),
                                               pad_v=pad_v, pad_h=pad_h))
    if theme == "light":
        # Accent ciblé du thème clair : l'onglet actif porte la couleur de la marque
        # au lieu de se fondre dans le bleu. Le sombre garde son onglet neutre.
        qss += """
QPushButton#AtlasPageButton:checked:enabled { color: $focus; }
QPushButton#AtlasPageButton:checked:enabled:hover { color: $focus; }
""".replace("$focus", p["focus"])
    if normalize_style(style) == "neumorphism":
        # Le style Basic reste strictement le gabarit historique ; le relief doux
        # s'ajoute par-dessus, avec ses propres jetons dérivés de la palette.
        neu = neu_style(theme, high_contrast, kit)
        # CTA des cartes en verre : la carte Neu est peinte avec les jetons de relief
        # (et un voile de survol) ; ces fonds entrent dans le calcul pour garder 4,5:1
        # sur la face réelle. La section Neu réécrit la règle de la feuille Basic.
        hover_tint = p["text"] if theme == "light" else "#ffffff"
        hover_alpha = (30 if theme == "light" else 34) / 255
        card_backgrounds = [p["surface"], p["secondary"]]
        for token_name in ("neu_top", "neu_base", "neu_bottom"):
            card_backgrounds.append(neu[token_name])
            card_backgrounds.append(_mix_hex(neu[token_name], hover_tint, hover_alpha))
        mapping["card_cta"] = _readable_on_surfaces(p["focus"], *card_backgrounds)
        mapping.update(neu)
        neu_qss = _NEU_QSS.substitute(mapping)
        neu_qss += "\n" + _neu_kind_rules(p, g, neu, pad_v=pad_v, pad_h=pad_h)
        qss += neu_qss
    return qss


def _build_palette(theme: str, high_contrast: bool = False,
                   reduce_transparency: bool = False, kit: str = "azimut",
                   style: str = "basic") -> QPalette:
    """Palette Qt cohérente (pour les widgets non couverts par le QSS)."""
    p = palette(theme, high_contrast, kit=kit)
    pal = QPalette()
    roles = (
        (QPalette.ColorRole.Window, "bg_top"),
        (QPalette.ColorRole.WindowText, "text"),
        (QPalette.ColorRole.Base, "surface_alt"),
        (QPalette.ColorRole.AlternateBase, "surface"),
        (QPalette.ColorRole.Text, "text"),
        (QPalette.ColorRole.Button, "secondary"),
        (QPalette.ColorRole.ButtonText, "text"),
        (QPalette.ColorRole.ToolTipBase, "glass_menu"),
        (QPalette.ColorRole.ToolTipText, "text"),
        (QPalette.ColorRole.PlaceholderText, "muted"),
        (QPalette.ColorRole.Highlight, "action"),
        (QPalette.ColorRole.Link, "action"),
    )
    merged = {**p, **glass_style(theme, reduce_transparency, kit=kit)}
    for role, name in roles:
        pal.setColor(role, QColor(merged[name]))
    highlight_ink = "#ffffff" if kit == "azimut" else ink_on(merged["action"])
    pal.setColor(QPalette.ColorRole.HighlightedText, QColor(highlight_ink))
    if normalize_style(style) == "neumorphism":
        neu = neu_style(theme, high_contrast, kit)
        for role, name in ((QPalette.ColorRole.Window, "neu_base"),
                           (QPalette.ColorRole.Base, "neu_inset"),
                           (QPalette.ColorRole.AlternateBase, "neu_base"),
                           (QPalette.ColorRole.Button, "neu_base"),
                           (QPalette.ColorRole.ToolTipBase, "neu_top")):
            pal.setColor(role, QColor(neu[name]))
    for role in (QPalette.ColorRole.WindowText, QPalette.ColorRole.Text, QPalette.ColorRole.ButtonText):
        pal.setColor(QPalette.ColorGroup.Disabled, role, QColor(p["muted"]))
    return pal


# ─────────────────────────────────────────────────────────────────────────────
# Gestionnaire de thème
# ─────────────────────────────────────────────────────────────────────────────
class ThemeManager(QObject):
    """Thème et zoom courants ; réapplique la feuille de style à chaud.

    Le zoom (avec les réglages d'accessibilité) et l'apparence choisie sont mémorisés :
    « system » suit le bureau, « Sombre » et « Clair » sont repris au lancement suivant.
    """

    changed = Signal(str)                     # "dark" | "light" (émis aussi quand zoom, kit ou icônes changent)
    accessibility_changed = Signal()          # animation, transparence ou contraste modifiés
    selection_style_changed = Signal(str)     # "bar" | "outline"

    _instance: "ThemeManager | None" = None

    def __init__(self, prefs: Preferences | None = None, parent: QObject | None = None) -> None:
        super().__init__(parent)
        self._prefs = prefs if prefs is not None else Preferences.instance()
        self._appearance: str = self._stored_appearance()
        self._theme: str = self._resolve(self._appearance)
        self._kit: str = normalize_kit(self._prefs.get("kit", "azimut"))
        self._style: str = normalize_style(self._prefs.get("style", DEFAULT_STYLE))
        self._icon_theme: str = normalize_icon_theme(self._prefs.get("icon_theme", "papicons"))
        stored_selection = self._prefs.get("selection_style", "bar")
        if not self._prefs.contains("selection_style"):
            # Migration : la clé de la version 0.2.3 de travail s'appelait « dedup_selection_style ».
            stored_selection = self._prefs.get("dedup_selection_style", stored_selection)
        self._selection_style: str = normalize_selection_style(stored_selection)
        # Une préférence explicite gagne ; sinon, on reprend le réglage du système.
        self._explicit: dict[str, bool] = {}
        self._flags: dict[str, bool] = {
            "reduce_motion": self._initial_flag("reduce_motion", system_accessibility.reduce_motion),
            "reduce_transparency": self._initial_flag(
                "reduce_transparency", system_accessibility.reduce_transparency),
            "high_contrast": self._initial_flag("high_contrast", system_accessibility.high_contrast),
        }
        self._last_accessibility_check = 0.0
        self._state_app: QApplication | None = None
        self._app: QApplication | None = None
        self._base_font: QFont | None = None
        # Zoom solidaire de l'écran : chaque écran garde le sien (voir `zoom_for`).
        self._screen_key: str | None = None
        # Après `_base_font` : le calibrage du premier lancement lit la taille du système.
        self._zoom: float = self._initial_zoom()
        self._scheme_hints: object | None = None
        self._prefs.changed.connect(self._on_pref_changed)

    @classmethod
    def instance(cls) -> "ThemeManager":
        if cls._instance is None:
            cls._instance = cls()
        return cls._instance

    # ── Accesseurs ──────────────────────────────────────────────────────────
    def theme(self) -> str:
        return self._theme

    def kit(self) -> str:
        """Kit de couleurs courant : « azimut », « dune », « boreale », « graphite » ou « amethyste »."""
        return self._kit

    def style(self) -> str:
        """Style d'interface courant : « neumorphism » (par défaut) ou « basic » (historique)."""
        return self._style

    def resolved_theme(self, appearance: str | None = None) -> str:
        """Thème effectif d'un choix, sans l'appliquer : sert aux aperçus en direct."""
        name = self._appearance if appearance is None else str(appearance)
        if name not in APPEARANCES:
            name = self._appearance
        return self._resolve(name)

    def zoom(self) -> float:
        return self._zoom

    def _stored_appearance(self) -> str:
        """Apparence enregistrée ; absente ou inconnue, elle revient à « system ».

        Une préférence « theme » écrite par une version antérieure est relue telle quelle :
        ses valeurs « dark » et « light » sont exactement celles d'aujourd'hui.
        """
        value = str(self._prefs.get("theme", "system") or "system").strip().lower()
        return value if value in APPEARANCES else "system"

    def _initial_zoom(self) -> float:
        """Zoom de départ : celui mémorisé par l'écran principal, sinon son calibrage.

        Le calibrage n'a lieu qu'une fois par écran (aucun réglage enregistré pour lui) et
        son résultat est mémorisé : il n'est plus recalculé ensuite. Sans écran mesurable,
        rien n'est figé et le repli est 100 %.
        """
        screen = QGuiApplication.primaryScreen()
        if screen is None:
            return 1.0
        self._screen_key = screen_key(screen)
        return self.zoom_for(screen)

    def zoom_for(self, screen: QScreen) -> float:
        """Zoom mémorisé pour cet écran ; à défaut, son calibrage (une seule fois)."""
        key = screen_key(screen)
        saved = self._saved_zooms()
        if key in saved:
            return saved[key]
        legacy = self._legacy_zoom()
        if legacy is not None:
            # Migration : l'ancienne valeur globale devient celle de l'écran courant.
            self._remember_zoom(key, legacy)
            return legacy
        density = _screen_density(screen)
        if density is None:
            return 1.0                        # écran non mesurable : ne rien figer
        zoom = calibrated_zoom(self.base_point_size(), screen.logicalDotsPerInch(), density)
        self._remember_zoom(key, zoom)
        self._prefs.set("zoom", zoom)         # miroir : dernière valeur appliquée
        return zoom

    def activate_screen(self, screen: QScreen | None) -> None:
        """Adopte le zoom de l'écran où se trouve la fenêtre (à chaque changement d'écran).

        Chaque écran a son réglage : passer la fenêtre sur un second moniteur reprend le
        zoom mémorisé pour lui, au lieu de garder une valeur globale unique.
        """
        if screen is None:
            return
        key = screen_key(screen)
        if key == self._screen_key:
            return
        self._screen_key = key
        self._set_zoom_value(self.zoom_for(screen))

    def _saved_zooms(self) -> dict[str, float]:
        """Zooms mémorisés par écran (lecture tolérante : une entrée illisible est ignorée)."""
        raw = self._prefs.get("zoom_by_screen", {})
        if not isinstance(raw, dict):
            return {}
        saved: dict[str, float] = {}
        for key, value in raw.items():
            try:
                saved[str(key)] = clamp_zoom(value)
            except (TypeError, ValueError):
                continue
        return saved

    def _remember_zoom(self, key: str | None, zoom: float) -> None:
        if key is None:
            return
        saved = self._saved_zooms()
        zoom = clamp_zoom(zoom)
        if key in saved and abs(saved[key] - zoom) < 1e-9:
            return                            # déjà enregistré : ne pas réécrire le disque
        saved[key] = zoom
        self._prefs.set("zoom_by_screen", saved)

    def _legacy_zoom(self) -> float | None:
        """Ancienne préférence globale, lue une seule fois pour migrer vers le par écran."""
        if self._prefs.contains("zoom_by_screen") or not self._prefs.contains("zoom"):
            return None
        return clamp_zoom(self._prefs.get("zoom", 1.0))

    def _set_zoom_value(self, z: float) -> None:
        z = clamp_zoom(z)
        if abs(z - self._zoom) < 1e-9:
            return
        self._zoom = z
        self._reapply()
        self.changed.emit(self._theme)

    def base_point_size(self) -> float:
        """Taille de corps du système (avant application du zoom), plancher absolu seul.

        La taille du système est reprise telle quelle : la relever à 10 pt retirait toute
        marge de zoom aux systèmes à 9 pt (voir ``point_size_floor``).
        """
        if self._base_font is not None:
            return max(MIN_POINT_SIZE, self._base_font.pointSizeF())
        app = QGuiApplication.instance()
        if app is not None:
            return max(MIN_POINT_SIZE, app.font().pointSizeF())
        return max(MIN_POINT_SIZE, BASE_POINT_SIZE)

    def appearance(self) -> str:
        """Choix persisté : « system », « dark » ou « light »."""
        return self._appearance

    def icon_theme(self) -> str:
        """Thème d'icônes persisté : « papicons », « solar », « vadivam » ou « animated »."""
        return self._icon_theme

    def selection_style(self) -> str:
        """Marquage de la ligne choisie dans les tableaux et arbres : « bar » ou « outline »."""
        return self._selection_style

    def reduce_motion(self) -> bool:
        return self._flags["reduce_motion"]

    def reduce_transparency(self) -> bool:
        return self._flags["reduce_transparency"]

    def high_contrast(self) -> bool:
        return self._flags["high_contrast"]

    # ── Modifications ───────────────────────────────────────────────────────
    def set_theme(self, name: str) -> None:
        """Choisit l'apparence ; « system » suit le réglage du système, et le reste est retenu.

        Le choix est enregistré : sombre ou clair est repris au lancement suivant.
        """
        if name not in APPEARANCES:
            raise ValueError(f"Apparence inconnue : {name!r}")
        resolved = self._resolve(name)
        changed = name != self._appearance or resolved != self._theme
        self._appearance = name
        self._theme = resolved
        # Enregistré avant la réapplication : la préférence reste la source de vérité, et
        # le signal qu'elle émet ne reboucle pas (l'apparence est déjà à jour).
        if str(self._prefs.get("theme", "system") or "system") != name:
            self._prefs.set("theme", name)
        if not changed:
            return
        self._reapply()
        self.changed.emit(self._theme)

    def set_kit(self, name: str) -> None:
        """Choisit le kit de couleurs, le mémorise et rafraîchit toute l'interface.

        Une valeur inconnue retombe sur le kit d'origine : une préférence abîmée ne doit
        jamais empêcher l'application de démarrer. Le mode clair/sombre est indépendant
        et conservé.
        """
        kit = normalize_kit(name)
        changed = kit != self._kit
        self._kit = kit
        if self._prefs.get("kit", "azimut") != kit:
            self._prefs.set("kit", kit)
        if not changed:
            return
        from azimut.ui import icons               # import tardif : icons lit ThemeManager
        icons.clear_cache()
        self._reapply()
        self.changed.emit(self._theme)
        log.debug("Kit de couleurs : %s", kit)

    def set_style(self, name: str) -> None:
        """Choisit le style d'interface, le mémorise et rafraîchit toute l'interface.

        Une valeur inconnue retombe sur le style par défaut (Neumorphism) : une préférence
        abîmée ne doit jamais empêcher l'application de démarrer. Thème, kit et zoom restent
        indépendants.
        """
        style = normalize_style(name)
        changed = style != self._style
        self._style = style
        if self._prefs.get("style", DEFAULT_STYLE) != style:
            self._prefs.set("style", style)
        if not changed:
            return
        self._reapply()
        self.changed.emit(self._theme)
        log.debug("Style d'interface : %s", style)

    def set_reduce_motion(self, enabled: bool) -> None:
        self._explicit["reduce_motion"] = True
        self._flags["reduce_motion"] = bool(enabled)
        self._prefs.set("reduce_motion", bool(enabled))

    def set_reduce_transparency(self, enabled: bool) -> None:
        self._explicit["reduce_transparency"] = True
        self._flags["reduce_transparency"] = bool(enabled)
        self._prefs.set("reduce_transparency", bool(enabled))

    def set_high_contrast(self, enabled: bool) -> None:
        self._explicit["high_contrast"] = True
        self._flags["high_contrast"] = bool(enabled)
        self._prefs.set("high_contrast", bool(enabled))

    def set_icon_theme(self, name: str) -> None:
        """Change le thème d'icônes à chaud et le mémorise pour les prochains lancements."""
        theme = normalize_icon_theme(name)
        if theme == self._icon_theme:
            return
        with busy_cursor():
            self._icon_theme = theme
            self._prefs.set("icon_theme", theme)
            from azimut.ui import icons               # import tardif : icons lit ThemeManager
            icons.clear_cache()
            self.changed.emit(self._theme)

    def set_selection_style(self, name: str) -> None:
        """Change le marquage de la ligne choisie dans toute l'application et le mémorise."""
        style = normalize_selection_style(name)
        if style == self._selection_style:
            return
        with busy_cursor():
            self._selection_style = style
            self._prefs.set("selection_style", style)
            self.selection_style_changed.emit(style)

    def set_zoom(self, z: float) -> None:
        """Choisit le zoom, mémorisé pour l'écran d'où vient le choix."""
        z = clamp_zoom(z)
        self._remember_zoom(self._screen_key, z)
        if abs(z - self._zoom) < 1e-9:
            return
        self._prefs.set("zoom", z)            # miroir : dernière valeur appliquée
        self._set_zoom_value(z)

    def toggle(self) -> None:
        self.set_theme("light" if self._theme == "dark" else "dark")

    def apply(self, app: QApplication) -> None:
        """Installe police, palette et feuille de style sur l'application."""
        self._app = app
        self._theme = self._resolve(self._appearance)
        if self._base_font is None:
            # Taille en points du système conservée ; famille remplacée par la pile libre embarquée.
            self._base_font = ui_base_font(app.font())
        base = self.base_point_size()
        font = QFont(self._base_font)
        # 100 % = taille du système ; le plancher suit cette taille (voir point_size_floor).
        font.setPointSizeF(max(point_size_floor(base), base * self._zoom))
        high_contrast = self.high_contrast()
        reduce_transparency = self.reduce_transparency()
        app.setPalette(_build_palette(self._theme, high_contrast, reduce_transparency, kit=self._kit,
                                      style=self._style))
        install_focus_ring_filter(app)
        install_tooltip_filter(app)
        # La police vient *avant* la feuille de style : le moteur de style de Qt fige la
        # police des widgets qu'il re-polit. Appliquée après, la nouvelle taille n'était
        # reprise que par une partie des textes ; les autres gardaient le zoom précédent
        # jusqu'au changement suivant (infobulle, boutons des cartes, onglets).
        app.setFont(font)
        app.setStyleSheet(build_qss(self._theme, self._zoom, high_contrast=high_contrast,
                                    reduce_transparency=reduce_transparency,
                                    base_point_size=base, kit=self._kit, style=self._style))
        # La feuille de style fait repartir de la police *par défaut* les widgets créés
        # après elle (13 pt sous macOS, quel que soit le zoom). La police doit donc être
        # la dernière chose posée : sans ce rappel, une fenêtre construite au lancement —
        # presque tout le texte de l'interface — apparaissait à 100 % et ne prenait le
        # zoom qu'au changement suivant (AZ-C12).
        app.setFont(font)
        self._watch_system_appearance(app)
        if self._state_app is not app:
            app.applicationStateChanged.connect(self._on_app_state)
            self._state_app = app
        log.debug("Thème appliqué : %s (choix : %s), kit %s, style %s, zoom %.2f",
                  self._theme, self._appearance, self._kit, self._style, self._zoom)

    # ── Interne ─────────────────────────────────────────────────────────────
    def _initial_flag(self, key: str, detector: Callable[[], bool | None]) -> bool:
        """Valeur initiale : préférence explicite, sinon réglage du système."""
        self._explicit[key] = self._prefs.contains(key)
        if self._explicit[key]:
            return bool(self._prefs.get(key, False))
        system_value = detector()
        return bool(system_value) if system_value is not None else False

    def refresh_accessibility(self, *, force: bool = False) -> None:
        """Relit les réglages système non figés par une préférence explicite."""
        now = time.monotonic()
        if not force and now - self._last_accessibility_check < 2.0:
            return
        self._last_accessibility_check = now
        detectors = {
            "reduce_motion": system_accessibility.reduce_motion,
            "reduce_transparency": system_accessibility.reduce_transparency,
            "high_contrast": system_accessibility.high_contrast,
        }
        changed = False
        for key, detector in detectors.items():
            if self._explicit.get(key, False):
                continue
            value = detector()
            enabled = bool(value) if value is not None else False
            if enabled != self._flags[key]:
                self._flags[key] = enabled
                changed = True
        if changed:
            self._reapply()
            self.accessibility_changed.emit()

    def _on_app_state(self, state: Qt.ApplicationState) -> None:
        """Au retour dans l'app, reprendre les réglages changés dans le système."""
        if state == Qt.ApplicationState.ApplicationActive:
            system_accessibility.clear_cache()
            self.refresh_accessibility(force=True)
            self._refresh_system_scheme()

    def _refresh_system_scheme(self) -> None:
        """Suit le thème du bureau même quand Qt ne signale pas le changement (Linux)."""
        if self._appearance != "system":
            return
        resolved = self._resolve("system")
        if resolved != self._theme:
            self._theme = resolved
            self._reapply()
            self.changed.emit(self._theme)

    def _reapply(self) -> None:
        if self._app is not None:
            with busy_cursor():
                self.apply(self._app)

    def _resolve(self, appearance: str) -> str:
        """Thème effectif : le choix explicite, sinon la préférence système."""
        if appearance in THEMES:
            return appearance
        app = QGuiApplication.instance()
        if app is None:
            return "dark"                       # avant QApplication : repli neutre
        scheme = app.styleHints().colorScheme()
        if scheme == Qt.ColorScheme.Light:
            return "light"
        if scheme == Qt.ColorScheme.Dark:
            return "dark"
        detected = system_accessibility.color_scheme()
        if detected in THEMES:
            return detected
        return "dark"                          # inconnu (offscreen, certains Linux) : repli historique

    def _watch_system_appearance(self, app: QApplication) -> None:
        """Réagit au basculement clair/sombre du système quand l'apparence est « system »."""
        hints = app.styleHints()
        if getattr(self, "_scheme_hints", None) is hints:
            return
        try:
            hints.colorSchemeChanged.connect(self._on_system_scheme)
        except (AttributeError, RuntimeError) as exc:      # Qt < 6.5
            log.debug("Signal colorSchemeChanged indisponible : %s", exc)
        self._scheme_hints = hints

    def _on_system_scheme(self, _scheme: object) -> None:
        self._refresh_system_scheme()

    def _on_pref_changed(self, key: str, value: object) -> None:
        """Suit l'apparence, le zoom et l'accessibilité modifiés ailleurs dans les préférences."""
        if key == "theme":
            self.set_theme(str(value or "system"))
        elif key == "kit":
            self.set_kit(str(value or "azimut"))
        elif key == "style":
            self.set_style(str(value or DEFAULT_STYLE))
        elif key == "zoom":
            z = clamp_zoom(value)
            if abs(z - self._zoom) >= 1e-9:
                self._zoom = z
                self._reapply()
                self.changed.emit(self._theme)
        elif key == "icon_theme":
            theme = normalize_icon_theme(value)
            if theme != self._icon_theme:
                self._icon_theme = theme
                from azimut.ui import icons
                icons.clear_cache()
                self.changed.emit(self._theme)
        elif key == "selection_style":
            style = normalize_selection_style(value)
            if style != self._selection_style:
                self._selection_style = style
                self.selection_style_changed.emit(style)
        elif key in self._flags:
            self._explicit[key] = True
            self._flags[key] = bool(value)
            self._reapply()
            self.accessibility_changed.emit()


def _slot_limit(slot: Callable) -> int | None:
    """Nombre maximal d'arguments positionnels acceptés par la méthode liée."""
    try:
        parameters = inspect.signature(slot).parameters.values()
    except (TypeError, ValueError):
        # Méthode native Qt sans signature introspectable (QWidget.update, repaint…) :
        # elle n'accepte aucun argument, comme une méthode Python sans paramètre.
        return 0
    if any(p.kind == inspect.Parameter.VAR_POSITIONAL for p in parameters):
        return None
    return sum(1 for p in parameters
               if p.kind in (inspect.Parameter.POSITIONAL_ONLY,
                             inspect.Parameter.POSITIONAL_OR_KEYWORD))


def connect_weak(signal: Any, receiver: QObject, slot: Callable) -> None:
    """Connecte ``signal`` à une méthode de ``receiver`` sans retenir l'objet en vie.

    Une connexion Qt vers une méthode liée garde une référence forte vers le widget :
    sans cette précaution, chaque fenêtre ou dialogue restait vivant jusqu'à la fin de
    l'application. La connexion est retirée quand le widget est détruit.
    """
    try:
        weak = weakref.WeakMethod(slot)
    except TypeError:                       # fonction, lambda ou objet appelable non lié
        weak = None
    limit = _slot_limit(slot)

    def _forward(*args: object) -> None:
        if weak is None:
            target = slot
        else:
            target = weak()
            if target is None:
                return
        try:
            if limit is None:
                target(*args)
            else:
                target(*args[:limit])
        except RuntimeError as exc:         # objet Qt détruit entre le signal et l'appel
            log.debug("Slot de thème ignoré (objet détruit) : %s", exc)

    def _disconnect(*_args: object) -> None:
        try:
            signal.disconnect(_forward)
        except (RuntimeError, TypeError) as exc:
            log.debug("Déconnexion de thème ignorée : %s", exc)

    try:
        signal.connect(_forward)
    except (RuntimeError, TypeError) as exc:
        log.debug("Connexion de thème impossible : %s", exc)
        return
    try:
        receiver.destroyed.connect(_disconnect)
    except (AttributeError, RuntimeError, TypeError) as exc:
        log.debug("Surveillance de destruction impossible : %s", exc)


def connect_theme(receiver: QObject, slot: Callable, signal: str = "changed") -> None:
    """Connecte un signal du ThemeManager à ``receiver`` sans prolonger sa vie."""
    connect_weak(getattr(ThemeManager.instance(), signal), receiver, slot)


#: Voile de survol des cellules, par thème : (rouge, vert, bleu, alpha).
_HOVER_VEIL: dict[str, tuple[int, int, int, int]] = {
    "dark": (255, 255, 255, 18),          # éclaircit une surface sombre
    "light": (0, 0, 0, 10),               # assombrit une surface claire
}


def hover_veil(theme: str | None = None) -> QColor:
    """Voile de survol neutre et translucide, qui ne remplace pas la couleur d'une ligne."""
    name = theme if theme is not None else ThemeManager.instance().theme()
    if name not in _HOVER_VEIL:
        raise ValueError(f"Thème inconnu : {name!r}")
    return QColor(*_HOVER_VEIL[name])


def selection_color(background: str | QColor | None = None) -> str:
    """Orange de sélection lisible (≥ 3:1) sur le fond de la ligne.

    Sur une ligne colorée (erreur, avertissement…), l'orange vif du thème clair tombe
    sous 3:1 : on prend alors l'orange d'action assombri, ou l'encre si besoin.
    """
    manager = ThemeManager.instance()
    accent = token("accent")
    if background is None:
        return accent
    bg = QColor(background) if isinstance(background, str) else background
    if not bg.isValid() or bg.alpha() == 0:
        return accent
    if contrast_ratio(accent, bg) >= 3.0:
        return accent
    action = glass_style(manager.theme(), kit=manager.kit())["action_hover"]
    candidates = (action, token("text"), "#ffffff", "#000000")
    for candidate in candidates:
        if contrast_ratio(candidate, bg) >= 3.0:
            return candidate
    return max(candidates, key=lambda color: contrast_ratio(color, bg))


def token(name: str) -> str:
    """Couleur hexadécimale du token pour le thème courant (KeyError si le nom est inconnu)."""
    manager = ThemeManager.instance()
    return _palette_cached(manager.theme(), bool(manager.high_contrast()), manager.kit())[name]


def use_neumorphism() -> bool:
    """Vrai quand le style d'interface appliqué est Neumorphism (sinon Basic)."""
    return ThemeManager.instance().style() == "neumorphism"


def caption_point_size() -> float:
    """Taille des libellés secondaires : une fraction du corps, jamais sous le plancher."""
    manager = ThemeManager.instance()
    floor = point_size_floor(manager.base_point_size())
    body = max(floor, manager.base_point_size() * manager.zoom())
    return max(floor, round(body * CAPTION_SIZE_RATIO, 1))


def action_color() -> str:
    """Encre des actions et sélections : jeton de verre, hors palette historique testée."""
    manager = ThemeManager.instance()
    return glass_style(manager.theme(), kit=manager.kit())["action"]


def accent_ink() -> str:
    """Encre lisible sur l'aplat d'accent du kit courant.

    Le kit d'origine garde son texte blanc historique sur l'orange. Pour les kits
    ajoutés, l'encre est choisie sur le contraste réel : blanc sur leurs accents
    sombres en mode clair, encre foncée sur leurs accents vifs en mode sombre.
    """
    manager = ThemeManager.instance()
    if manager.kit() == "azimut":
        return INK_LIGHT
    return ink_on(glass_style(manager.theme(), kit=manager.kit())["action"])


def scaled(px: float) -> int:
    """Taille logique mise à l'échelle du zoom courant (icônes, indicateurs, marges d'image)."""
    return max(1, round(px * ThemeManager.instance().zoom()))


def system_text_scale() -> float:
    """Facteur de la taille de texte du système par rapport au corps de référence.

    Les tailles exprimées en pixels (lettrage du titre) ne suivent pas la taille de
    corps choisie dans le système : ce facteur les y raccorde, sans réappliquer le
    zoom que `scaled` prend déjà en charge. Il ne descend jamais sous 1 : un système
    à 9 pt n'a pas à rapetisser le logotype sous sa taille de dessin.
    """
    return max(1.0, ThemeManager.instance().base_point_size() / BASE_POINT_SIZE)
