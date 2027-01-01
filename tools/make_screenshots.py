#!/usr/bin/env python3
"""Génère les planches d'aperçu du README (dossier screenshots/).

Les captures sont prises hors écran, à partir de l'interface réelle, dans un dossier
temporaire : les préférences de l'utilisateur ne sont ni lues ni modifiées. Chaque
planche montre l'interface en français, à 1600 px de large, avec les réglages courants :
thème clair et thème sombre, cinq kits de couleurs, styles Basic et Neumorphism.

Les binaires ffmpeg, ffprobe et exiftool doivent être présents dans bin/ (comme dans
les paquets) pour que les cartes d'outils affichent leurs pastilles sans avertissement.

Usage : python tools/make_screenshots.py
"""
from __future__ import annotations

import os
import sys
import tempfile
from pathlib import Path

from PIL import Image, ImageDraw, ImageFont

ROOT = Path(__file__).resolve().parent.parent
FONTS = ROOT / "azimut" / "resources" / "fonts"
OUT_DIR = ROOT / "screenshots"

# Captures : largeur de la fenêtre d'Azimut ; la page Préférences est un peu plus haute
# pour montrer toute la carte Apparence et ses boutons.
WINDOW_W = 1600
ATLAS_H = 870
PREFS_H = 1080

# Planche : deux colonnes (clair / sombre), mêmes marges et gouttière que les anciennes.
BOARD_W = 1760
MARGIN = 48
GAP = 32
SHOT_W = (BOARD_W - 2 * MARGIN - GAP) // 2
SS = 2                       # suréchantillonnage : texte, coins et pastilles lissés

BG = "#0b1220"
TITLE_FG = "#f8fafc"
SUBTITLE_FG = "#94a3b8"
NAME_FG = "#f8fafc"
LABEL_FG = "#cbd5e1"
FOOTER_FG = "#94a3b8"
SHOT_OUTLINE = "#263449"
DOT_RING = "#475569"
CORNER = 10
SWATCH_TOKENS = ("bg", "surface", "border", "primary", "primary_hover")
STYLE_NOTES = {
    "basic": "surfaces à plat, style historique",
    "neumorphism": "reliefs doux, style par défaut",
}


def _isolate() -> tempfile.TemporaryDirectory:
    """Dossier temporaire pour HOME/XDG : aucune préférence réelle n'est touchée."""
    os.environ["QT_QPA_PLATFORM"] = "offscreen"
    os.environ["AZIMUT_NO_UPDATE_CHECK"] = "1"   # aucune vérification de mise à jour
    tmp = tempfile.TemporaryDirectory(prefix="azimut-captures-")
    for var in ("HOME", "USERPROFILE", "APPDATA", "LOCALAPPDATA",
                "XDG_DATA_HOME", "XDG_CONFIG_HOME", "XDG_CACHE_HOME"):
        os.environ[var] = os.path.join(tmp.name, var.lower())
    return tmp


def _pump(ms: int) -> None:
    """Laisse tourner la boucle d'événements Qt pendant `ms` millisecondes."""
    from PySide6.QtCore import QEventLoop, QTimer

    loop = QEventLoop()
    QTimer.singleShot(ms, loop.quit)
    loop.exec()


def _create_app():
    from PySide6.QtWidgets import QApplication

    from azimut.core import i18n
    from azimut.core.prefs import Preferences
    from azimut.ui.theme import ThemeManager

    app = QApplication.instance() or QApplication(["make_screenshots"])
    if sys.platform != "darwin":
        app.setStyle("Fusion")                    # rendu homogène, comme l'application
    font = app.font()
    if font.pointSizeF() < 10.0:
        font.setPointSizeF(10.0)                  # hors écran, Qt part souvent de 9 pt
        app.setFont(font)
    prefs = Preferences.instance()
    prefs.set("updates.check", False)             # aucune vérification de mise à jour
    prefs.set("language", "fr")
    i18n.install(app, "fr")                       # captures toujours en français
    theme = ThemeManager.instance()
    # Apparence par défaut : sans réduction d'animations ni de transparence, contraste normal.
    theme.set_reduce_motion(False)
    theme.set_reduce_transparency(False)
    theme.set_high_contrast(False)
    theme.apply(app)
    theme.set_zoom(1.0)
    return app, theme


def _capture(window, page: int, height: int, scratch: Path) -> Image.Image:
    """Redimensionne la fenêtre, ouvre la page demandée et renvoie sa capture."""
    window.resize(WINDOW_W, height)
    _pump(120)
    window.show_page(page)
    _pump(120)
    for _ in range(80):                           # attend la fin du glissement de page
        if not window.pages.is_animating():
            break
        _pump(30)
    _pump(350)                                    # laisse passer les mises à jour différées
    if not window.grab().save(str(scratch)):
        raise RuntimeError(f"écriture impossible : {scratch}")
    with Image.open(scratch) as shot:
        return shot.convert("RGB")


def _render(theme, window, scratch: Path) -> dict[tuple[str, ...], Image.Image]:
    """Capture les états utiles : accueil et Préférences par kit, accueil par style."""
    from azimut.core.prefs import KITS, STYLES
    from azimut.launcher.atlas_window import AtlasWindow

    shots: dict[tuple[str, ...], Image.Image] = {}
    theme.set_style("neumorphism")
    for kit in KITS:
        for mode in ("light", "dark"):
            theme.set_theme(mode)
            theme.set_kit(kit)
            _pump(120)
            shots[("atlas", kit, mode)] = _capture(
                window, AtlasWindow.PAGE_TOOLS, ATLAS_H, scratch)
            shots[("prefs", kit, mode)] = _capture(
                window, AtlasWindow.PAGE_PREFERENCES, PREFS_H, scratch)
            scroll = window.preferences_page.scroll
            if scroll.verticalScrollBar().maximum() > 0 or scroll.horizontalScrollBar().maximum() > 0:
                raise RuntimeError(
                    f"La page Préférences ne tient pas dans {PREFS_H} px : augmentez PREFS_H.")
    theme.set_kit("azimut")
    for style in STYLES:
        for mode in ("light", "dark"):
            theme.set_theme(mode)
            theme.set_style(style)
            _pump(120)
            shots[("style", style, mode)] = _capture(
                window, AtlasWindow.PAGE_TOOLS, ATLAS_H, scratch)
    return shots


def _font(filename: str, size: int) -> ImageFont.FreeTypeFont:
    return ImageFont.truetype(str(FONTS / filename), size * SS)


def _swatches(theme: str, kit: str) -> list[str]:
    from azimut.ui.theme import palette

    tokens = palette(theme, kit=kit)
    return [tokens[name] for name in SWATCH_TOKENS]


def _draw_swatches(draw: ImageDraw.ImageDraw, x: int, center_y: int, colors: list[str]) -> None:
    size = 13 * SS
    step = size + 6 * SS
    radius = size // 2
    for index, color in enumerate(colors):
        left = x + index * step
        box = (left, center_y - radius, left + size, center_y + radius)
        draw.ellipse(box, fill=color, outline=DOT_RING, width=SS)


def _paste_shot(board: Image.Image, draw: ImageDraw.ImageDraw, shot: Image.Image,
                x: int, y: int, shot_h: int) -> None:
    """Colle une capture aux coins arrondis, avec un fin liseré."""
    width, height = SHOT_W * SS, shot_h * SS
    image = shot.convert("RGBA").resize((width, height), Image.Resampling.LANCZOS)
    mask = Image.new("L", (width, height), 0)
    ImageDraw.Draw(mask).rounded_rectangle(
        (0, 0, width - 1, height - 1), radius=CORNER * SS, fill=255)
    board.paste(image, (x * SS, y * SS), mask)
    draw.rounded_rectangle(
        (x * SS, y * SS, x * SS + width - 1, y * SS + height - 1),
        radius=CORNER * SS, outline=SHOT_OUTLINE, width=SS)


def _draw_note(draw: ImageDraw.ImageDraw, x: int, top: int, name: str,
               name_font: ImageFont.FreeTypeFont, note: str,
               note_font: ImageFont.FreeTypeFont) -> None:
    """Écrit une note à droite du nom, centrée sur sa hauteur visible."""
    name_box = draw.textbbox((0, 0), name, font=name_font)
    note_box = draw.textbbox((0, 0), note, font=note_font)
    offset = (name_box[3] - name_box[1] - (note_box[3] - note_box[1])) // 2
    target_top = top + name_box[1] + offset
    draw.text((x, target_top - note_box[1]), note, font=note_font, fill=SUBTITLE_FG)


def _compose_board(title: str, subtitle: str, rows: list[dict], footer: str) -> Image.Image:
    """Assemble une planche : titre, lignes (nom, clair, sombre) et pied de page."""
    title_font = _font("AzimutSans-Bold.ttf", 46)
    sub_font = _font("AzimutSans-Regular.ttf", 21)
    name_font = _font("AzimutSans-Bold.ttf", 30)
    label_font = _font("AzimutSans-SemiBold.ttf", 20)
    note_font = _font("AzimutSans-Regular.ttf", 20)
    foot_font = _font("AzimutSans-Regular.ttf", 19)

    first = rows[0]["left"]
    shot_h = round(first.height * SHOT_W / first.width)
    row_pitch = 74 + shot_h + 38
    height = 160 + len(rows) * row_pitch + 68
    board = Image.new("RGB", (BOARD_W * SS, height * SS), BG)
    draw = ImageDraw.Draw(board)

    draw.text((MARGIN * SS, 44 * SS), title, font=title_font, fill=TITLE_FG)
    draw.text((MARGIN * SS, 108 * SS), subtitle, font=sub_font, fill=SUBTITLE_FG)

    y = 160
    for row in rows:
        draw.text((MARGIN * SS, y * SS), row["name"], font=name_font, fill=NAME_FG)
        if row.get("note"):
            name_width = draw.textlength(row["name"], font=name_font)
            _draw_note(draw, MARGIN * SS + int(name_width) + 16 * SS, y * SS,
                       row["name"], name_font, row["note"], note_font)
        columns = (
            (MARGIN, row["left"], row.get("left_colors"), "Clair"),
            (MARGIN + SHOT_W + GAP, row["right"], row.get("right_colors"), "Sombre"),
        )
        for x, shot, colors, label in columns:
            label_x, label_y = x * SS, (y + 44) * SS
            draw.text((label_x, label_y), label, font=label_font, fill=LABEL_FG)
            if colors:
                box = draw.textbbox((0, 0), label, font=label_font)
                center_y = label_y + (box[1] + box[3]) // 2
                swatch_x = label_x + int(draw.textlength(label, font=label_font)) + 14 * SS
                _draw_swatches(draw, swatch_x, center_y, colors)
            _paste_shot(board, draw, shot, x, y + 74, shot_h)
        y += row_pitch
    draw.text((MARGIN * SS, (y - 2) * SS), footer, font=foot_font, fill=FOOTER_FG)
    return board.resize((BOARD_W, height), Image.Resampling.LANCZOS)


def main() -> int:
    tmp = _isolate()
    try:
        if str(ROOT) not in sys.path:
            sys.path.insert(0, str(ROOT))         # python tools/make_screenshots.py
        from azimut import __version__
        from azimut.core import binaries
        from azimut.core.prefs import KITS, STYLES
        from azimut.launcher.atlas_window import AtlasWindow
        from azimut.launcher.registry import discover_with_errors
        from azimut.ui.theme import kit_display_name, style_display_name

        _app, theme = _create_app()
        specs, errors = discover_with_errors()
        if errors:
            print(f"Modules indisponibles, absents des captures : {errors}", file=sys.stderr)
        missing = sorted({name for spec in specs for name in spec.requires
                          if not getattr(binaries.resolve(name), "available", False)})
        if missing:
            print("Binaires requis introuvables : " + ", ".join(missing)
                  + ". Installez bin/<plateforme>/ avant de générer les captures.",
                  file=sys.stderr)
            return 1

        window = AtlasWindow(specs, errors)
        window.show()
        _pump(150)
        shots = _render(theme, window, Path(tmp.name) / "capture.png")
        window.close()
        _pump(100)

        names = " · ".join(kit_display_name(kit) for kit in KITS)

        def kit_rows(view: str) -> list[dict]:
            return [{
                "name": kit_display_name(kit),
                "left": shots[(view, kit, "light")],
                "right": shots[(view, kit, "dark")],
                "left_colors": _swatches("light", kit),
                "right_colors": _swatches("dark", kit),
            } for kit in KITS]

        style_rows = [{
            "name": style_display_name(style),
            "note": STYLE_NOTES.get(style, ""),
            "left": shots[("style", style, "light")],
            "right": shots[("style", style, "dark")],
        } for style in STYLES]

        kit_footer = ("Rendu réel de l'interface Azimut (zoom 100 %, style Neumorphism) "
                      "avec les kits de couleurs intégrés")
        boards = {
            "apercu-atlas-kits.png": _compose_board(
                "Azimut — aperçus des kits de couleurs",
                f"{names} — modes clair et sombre · Accueil (Atlas) · version {__version__}",
                kit_rows("atlas"), kit_footer),
            "apercu-preferences-kits.png": _compose_board(
                "Azimut — aperçus des kits de couleurs",
                f"{names} — modes clair et sombre · Préférences > Apparence · version {__version__}",
                kit_rows("prefs"), kit_footer),
            "apercu-styles.png": _compose_board(
                "Azimut — styles Basic et Neumorphism",
                f"Surfaces à plat et reliefs doux — modes clair et sombre · kit Azimut · "
                f"Accueil (Atlas) · version {__version__}",
                style_rows,
                "Rendu réel de l'interface Azimut (zoom 100 %) avec le kit Azimut"),
        }
        OUT_DIR.mkdir(exist_ok=True)
        for filename, board in boards.items():
            path = OUT_DIR / filename
            board.save(path, optimize=True)
            print(f"Écrit {path.relative_to(ROOT)} ({board.width} × {board.height})")
        return 0
    finally:
        tmp.cleanup()


if __name__ == "__main__":
    raise SystemExit(main())
