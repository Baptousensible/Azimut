"""Tests : kits de couleurs (Lagon, Aurore, Signal, Absinthe), indépendants du clair/sombre."""
from __future__ import annotations

import os

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import json
import math
import re

import pytest
from PySide6.QtCore import QPoint, QPointF, QRectF, Qt
from PySide6.QtGui import QColor, QImage, QPainter, QPalette, QWheelEvent
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication, QLabel, QPushButton, QVBoxLayout, QWidget

from azimut.core import system_accessibility
from azimut.core.module_spec import ModuleSpec
from azimut.core.prefs import DEFAULTS, KITS, Preferences, normalize_kit
from azimut.launcher.welcome_dialog import WelcomeDialog
from azimut.ui import indicators
from azimut.ui.appearance_preview import AppearancePreview
from azimut.ui.controls import CheckBox, SegmentedControl, ValueBubble
from azimut.ui.notification import PersistentNotification
from azimut.ui.preferences_dialog import PreferencesPage
from azimut.ui.theme import (
    FILLED_BUTTON_KINDS, ThemeManager, accent_ink, action_color, aurora_layers, build_qss,
    glass_style, ink_on, palette, selection_color, token,
)
from azimut.ui.widgets import LiquidProgressBar

NEW_KITS = ("dune", "boreale", "graphite", "amethyste")
ALL_KITS = ("azimut",) + NEW_KITS
THEMES = ("light", "dark")


@pytest.fixture(scope="module")
def qt_app():
    return QApplication.instance() or QApplication([])


@pytest.fixture
def prefs(tmp_path):
    return Preferences(tmp_path / "preferences.json")


@pytest.fixture
def manager(qt_app, prefs, monkeypatch):
    """ThemeManager isolé (préférences temporaires) installé comme singleton."""
    monkeypatch.setattr(system_accessibility, "color_scheme", lambda: None)
    font, sheet, pal = qt_app.font(), qt_app.styleSheet(), qt_app.palette()
    tm = ThemeManager(prefs)
    monkeypatch.setattr(ThemeManager, "_instance", tm)
    yield tm
    qt_app.setFont(font)
    qt_app.setPalette(pal)
    qt_app.setStyleSheet(sheet)


def _wcag(first: str, second: str) -> float:
    """Rapport de contraste WCAG, calculé indépendamment du code de thème."""
    def luminance(hexa: str) -> float:
        def channel(value: float) -> float:
            value = max(0.0, min(1.0, value))
            return value / 12.92 if value <= 0.03928 else ((value + 0.055) / 1.055) ** 2.4
        red, green, blue, _alpha = QColor(hexa).getRgbF()
        return 0.2126 * channel(red) + 0.7152 * channel(green) + 0.0722 * channel(blue)
    high, low = sorted((luminance(first), luminance(second)), reverse=True)
    return (high + 0.05) / (low + 0.05)


def _oklab(hexa: str) -> tuple[float, float, float]:
    """Clarté, axe rouge-vert et axe jaune-bleu OKLab d'une couleur (calcul autonome)."""
    def linear(value: float) -> float:
        return value / 12.92 if value <= 0.04045 else ((value + 0.055) / 1.055) ** 2.4
    red, green, blue, _alpha = QColor(hexa).getRgbF()
    r, g, b = linear(red), linear(green), linear(blue)
    l = 0.4122214708 * r + 0.5363325363 * g + 0.0514459929 * b
    m = 0.2119034982 * r + 0.6806995451 * g + 0.1073969566 * b
    s = 0.0883024619 * r + 0.2817188376 * g + 0.6299787005 * b
    l_, m_, s_ = l ** (1 / 3), m ** (1 / 3), s ** (1 / 3)
    return (0.2104542553 * l_ + 0.7936177850 * m_ - 0.0040720468 * s_,
            1.9779984951 * l_ - 2.4285922050 * m_ + 0.4505937099 * s_,
            0.0259040371 * l_ + 0.7827717662 * m_ - 0.8086757660 * s_)


def _delta_e(first: str, second: str) -> float:
    """Écart perceptuel OKLab (≈ 0,02 à peine visible, ≥ 0,05 net)."""
    a, b = _oklab(first), _oklab(second)
    return math.sqrt(sum((a[i] - b[i]) ** 2 for i in range(3)))


def _hue_gap(first: str, second: str) -> float:
    """Écart de teinte en degrés, sur le cercle chromatique (0 à 180)."""
    def hue(hexa: str) -> float:
        _light, a, b = _oklab(hexa)
        return math.degrees(math.atan2(b, a)) % 360.0
    diff = abs(hue(first) - hue(second)) % 360.0
    return min(diff, 360.0 - diff)


# ── Préférences ──────────────────────────────────────────────────────────────
def test_kit_preference_defaults_and_normalization(tmp_prefs):
    assert DEFAULTS["kit"] == "azimut"
    assert KITS == ("azimut", "dune", "boreale", "graphite", "amethyste")
    assert tmp_prefs.get("kit") == "azimut"
    assert normalize_kit(None) == "azimut"
    assert normalize_kit("  ") == "azimut"
    assert normalize_kit(" DUNE ") == "dune"
    assert normalize_kit(" AMETHYSTE ") == "amethyste"
    assert normalize_kit("inconnu") == "azimut"
    tmp_prefs.set("kit", "Boreale")
    assert tmp_prefs.get("kit") == "boreale"
    assert Preferences(tmp_prefs.path).get("kit") == "boreale"
    tmp_prefs.set("kit", "klingon")
    assert tmp_prefs.get("kit") == "azimut"


# ── Palettes ─────────────────────────────────────────────────────────────────
@pytest.mark.parametrize("kit", ALL_KITS)
@pytest.mark.parametrize("theme", THEMES)
def test_every_kit_palette_has_all_tokens(kit, theme):
    pal = palette(theme, kit=kit)
    assert len(pal) == 33
    for name, value in pal.items():
        assert re.fullmatch(r"#[0-9a-f]{6}", value), (kit, theme, name)


@pytest.mark.parametrize(("kit", "theme", "expected"), [
    ("dune", "light", {"bg": "#e6dccb", "surface": "#fbf7ef", "border": "#c4ad91",
                       "primary": "#0b6e7a", "primary_hover": "#095963",
                       "accent": "#0b6e7a", "accent_hover": "#095963", "focus": "#095963",
                       "text": "#3a2618", "warn_txt": "#715000", "warn_bg": "#ead0a0",
                       "info_txt": "#2c4a74", "info_bg": "#c6cee2"}),
    ("dune", "dark", {"bg": "#17120f", "surface": "#241c17", "border": "#564334",
                      "primary": "#3ecfcf", "primary_hover": "#66dfdf",
                      "accent": "#3ecfcf", "accent_hover": "#66dfdf", "focus": "#66dfdf",
                      "text": "#f7efe6", "warn_txt": "#ffd592", "warn_bg": "#3f2c12",
                      "info_txt": "#a9c2ea", "info_bg": "#1b2d48"}),
    ("boreale", "light", {"bg": "#ccdbe0", "surface": "#f2f8f9", "border": "#93b3bc",
                          "primary": "#b03473", "primary_hover": "#93285d",
                          "accent": "#b03473", "accent_hover": "#93285d", "focus": "#93285d",
                          "text": "#0b2b33", "danger": "#8c2a1b", "danger_hover": "#782214",
                          "err_txt": "#77260f", "err_bg": "#e5bcae",
                          "info_txt": "#1f4666", "info_bg": "#b8cde2"}),
    ("boreale", "dark", {"bg": "#07161c", "surface": "#0f252d", "border": "#26525f",
                         "primary": "#ff7bc0", "primary_hover": "#ff9bd0",
                         "accent": "#ff7bc0", "accent_hover": "#ff9bd0", "focus": "#ff9bd0",
                         "text": "#eaf7f9", "danger": "#e05f3f", "danger_hover": "#ec7c60",
                         "err_txt": "#ff9c84", "err_bg": "#42241f",
                         "info_txt": "#a6c4e6", "info_bg": "#142f43"}),
    ("graphite", "light", {"bg": "#d4d7db", "surface": "#f6f7f8", "border": "#a9b0b8",
                           "primary": "#946200", "primary_hover": "#7a5000",
                           "accent": "#946200", "accent_hover": "#7a5000", "focus": "#7a5000",
                           "text": "#1c2228", "warn_txt": "#8a3300",
                           "info_txt": "#265464", "info_bg": "#c2d3d8"}),
    ("graphite", "dark", {"bg": "#0f1114", "surface": "#191c21", "border": "#3f4753",
                          "primary": "#e9c13a", "primary_hover": "#f7d260",
                          "accent": "#e9c13a", "accent_hover": "#f7d260", "focus": "#f7d260",
                          "text": "#f0f2f5", "warn_txt": "#ff9552",
                          "info_txt": "#9bc7d2", "info_bg": "#17333d"}),
    ("amethyste", "light", {"bg": "#d9d2e2", "surface": "#faf7fd", "border": "#b8a9c9",
                           "primary": "#5a7300", "primary_hover": "#485d00",
                           "accent": "#5a7300", "accent_hover": "#485d00", "focus": "#485d00",
                           "text": "#2a1b3d", "success": "#17605e", "success_hover": "#0f4d4b"}),
    ("amethyste", "dark", {"bg": "#100d15", "surface": "#1d1728", "border": "#4e3f66",
                          "primary": "#b4d642", "primary_hover": "#c8e95e",
                          "accent": "#b4d642", "accent_hover": "#c8e95e", "focus": "#c8e95e",
                          "text": "#f4effa", "success": "#2f9a8c", "success_hover": "#3db0a1",
                          "danger": "#e0656b", "danger_hover": "#ec8286",
                          "err_txt": "#ff9b93", "err_bg": "#3e2124"}),
])
def test_kit_palettes_match_the_approved_previews(kit, theme, expected):
    pal = palette(theme, kit=kit)
    for name, value in expected.items():
        assert pal[name] == value, (kit, theme, name)


@pytest.mark.parametrize(("kit", "theme", "expected"), [
    ("dune", "light", {"action": "#095963", "action_hover": "#074a52"}),
    ("dune", "dark", {"action": "#3ecfcf", "action_hover": "#66dfdf"}),
    ("boreale", "light", {"action": "#93285d", "action_hover": "#7a214d"}),
    ("boreale", "dark", {"action": "#ff7bc0", "action_hover": "#ff9bd0"}),
    ("graphite", "light", {"action": "#7a5000", "action_hover": "#654200"}),
    ("graphite", "dark", {"action": "#e9c13a", "action_hover": "#f7d260"}),
    ("amethyste", "light", {"action": "#485d00", "action_hover": "#3b4d00"}),
    ("amethyste", "dark", {"action": "#b4d642", "action_hover": "#c8e95e"}),
])
def test_kit_action_colors_match_the_approved_accents(kit, theme, expected):
    glass = glass_style(theme, kit=kit)
    assert {name: glass[name] for name in expected} == expected


@pytest.mark.parametrize(("kit", "theme", "pause", "pause_hover"), [
    ("azimut", "light", "#946600", "#784f00"),
    ("azimut", "dark", "#f0b43c", "#ffc65a"),
    ("dune", "light", "#946600", "#784f00"),
    ("dune", "dark", "#e8b44a", "#f7ca68"),
    ("boreale", "light", "#9c5d00", "#804900"),
    ("boreale", "dark", "#f2be66", "#ffd285"),
    ("graphite", "light", "#2f6f9f", "#245a83"),
    ("graphite", "dark", "#5aa9d6", "#7bbcdf"),
    ("amethyste", "light", "#946600", "#784f00"),
    ("amethyste", "dark", "#e6b84e", "#f2ca6a"),
])
def test_pause_colours_are_tailored_to_each_kit(kit, theme, pause, pause_hover):
    """La pause a sa propre famille d'ambre (bleu chez Signal, dont l'action est déjà dorée)."""
    pal = palette(theme, kit=kit)
    assert (pal["pause"], pal["pause_hover"]) == (pause, pause_hover)


@pytest.mark.parametrize("kit", ALL_KITS)
@pytest.mark.parametrize("theme", THEMES)
def test_pause_stays_distinct_from_start_and_cancel(kit, theme):
    """La pause ne se confond ni avec l'action de départ ni avec le rouge d'annulation."""
    pal = palette(theme, kit=kit)
    assert _hue_gap(pal["pause"], pal["accent"]) >= 30.0, (kit, theme)
    assert _hue_gap(pal["pause"], pal["danger"]) >= 30.0, (kit, theme)
    assert _delta_e(pal["pause"], pal["accent"]) >= 0.08, (kit, theme)
    assert _delta_e(pal["pause"], pal["danger"]) >= 0.08, (kit, theme)


@pytest.mark.parametrize("theme", THEMES)
def test_segments_are_shared_with_the_original_kit(theme):
    reference = {name: palette(theme)[name] for name in
                 ("seg_image", "seg_audio", "seg_video", "seg_copy")}
    for kit in NEW_KITS:
        assert {name: palette(theme, kit=kit)[name] for name in reference} == reference


@pytest.mark.parametrize("kit", NEW_KITS)
def test_dark_borders_keep_cards_distinct_from_surfaces(kit):
    """En sombre, les cartes gagnent un liseré plus net sans devenir criard."""
    pal = palette("dark", kit=kit)
    assert _wcag(pal["border"], pal["surface"]) >= 1.7


@pytest.mark.parametrize("kit", NEW_KITS)
@pytest.mark.parametrize("theme", THEMES)
def test_accent_background_is_a_soft_mix_of_surface_and_accent(kit, theme):
    pal = palette(theme, kit=kit)
    assert pal["accent_bg"] not in (pal["surface"], pal["accent"])
    ratio = 0.22 if theme == "light" else 0.18
    surf, accent = QColor(pal["surface"]), QColor(pal["accent"])
    expected = "#{:02x}{:02x}{:02x}".format(
        round(surf.red() + (accent.red() - surf.red()) * ratio),
        round(surf.green() + (accent.green() - surf.green()) * ratio),
        round(surf.blue() + (accent.blue() - surf.blue()) * ratio))
    assert pal["accent_bg"] == expected


@pytest.mark.parametrize("kit", ALL_KITS)
@pytest.mark.parametrize("theme", THEMES)
def test_kit_high_contrast_variants_remain_readable(kit, theme):
    low, high = palette(theme, kit=kit), palette(theme, True, kit=kit)
    expected = {
        "azimut": {"light": ("#64748b", "#9a3412"), "dark": ("#6683a3", "#ffb067")},
        "dune": {"light": ("#8d7761", "#074a52"), "dark": ("#8f8176", "#9af0ee")},
        "boreale": {"light": ("#5d7d85", "#7a214d"), "dark": ("#6f8b94", "#ffc4df")},
        "graphite": {"light": ("#71777e", "#654200"), "dark": ("#7f848b", "#fff0a8")},
        "amethyste": {"light": ("#7a6792", "#3b4d00"), "dark": ("#7b6b90", "#e9ffa6")},
    }
    assert (high["border"], high["focus"]) == expected[kit][theme]
    for surface in ("surface", "bg", "surface_sunken"):
        assert _wcag(high["border"], high[surface]) >= 3.0, (kit, theme, surface)
        assert _wcag(high["focus"], high[surface]) >= 3.0, (kit, theme, surface)
        assert _wcag(high["border"], high[surface]) > _wcag(low["border"], low[surface])
        assert _wcag(high["focus"], high[surface]) >= _wcag(low["focus"], low[surface])


@pytest.mark.parametrize("kit", ALL_KITS)
@pytest.mark.parametrize("theme", THEMES)
def test_all_kits_meet_text_and_button_contrast(kit, theme):
    pal, glass = palette(theme, kit=kit), glass_style(theme, kit=kit)
    for fg, bg in (("text", "bg"), ("text", "surface"), ("text", "surface_alt"),
                   ("text", "surface_sunken"), ("text", "accent_bg"),
                   ("muted", "surface"), ("muted", "bg")):
        assert _wcag(pal[fg], pal[bg]) >= 4.5, (kit, theme, fg, bg)
    for fg, bg in (("ok_txt", "ok_bg"), ("warn_txt", "warn_bg"),
                   ("err_txt", "err_bg"), ("info_txt", "info_bg")):
        assert _wcag(pal[fg], pal[bg]) >= 4.5, (kit, theme, fg, bg)
    merged = {**pal, **glass}
    for base, hover in (("action", "action_hover"), ("accent", "accent_hover"),
                        ("success", "success_hover"), ("danger", "danger_hover"),
                        ("pause", "pause_hover")):
        for fill in (merged[base], merged[hover]):
            assert _wcag(ink_on(fill), fill) >= 4.5, (kit, theme, base, fill)


def test_palette_unknown_kit_and_helpers_validate_inputs():
    for helper in (palette, glass_style, aurora_layers):
        with pytest.raises(ValueError):
            helper("dark", kit="inconnu")
        with pytest.raises(ValueError):
            helper("sepia", kit="dune")
    with pytest.raises(ValueError):
        build_qss("dark", kit="inconnu")


def test_original_kit_remains_default_reference():
    for theme in THEMES:
        assert build_qss(theme) == build_qss(theme, kit="azimut")
        assert build_qss(theme, high_contrast=True, reduce_transparency=True) == \
            build_qss(theme, high_contrast=True, reduce_transparency=True, kit="azimut")
        assert glass_style(theme, False, kit="azimut") == glass_style(theme)
        assert aurora_layers(theme, "azimut") == aurora_layers(theme)
        assert palette(theme, kit="azimut") == palette(theme)
    assert palette("light")["border"] == "#9fb3c6"
    assert palette("dark")["border"] == "#1e3552"
    assert palette("light", high_contrast=True)["border"] == "#64748b"
    assert palette("dark", high_contrast=True)["border"] == "#6683a3"
    qss = build_qss("dark")
    assert "selection-color: #ffffff" in qss
    assert "QPushButton[kind=\"primary\"] { background-color: #e8590c; color: #10171a;" in qss


@pytest.mark.parametrize("kit", NEW_KITS)
@pytest.mark.parametrize("theme", THEMES)
def test_qss_uses_kit_palette_and_contrast_selection_ink(kit, theme):
    pal, glass = palette(theme, kit=kit), glass_style(theme, kit=kit)
    qss = build_qss(theme, kit=kit)
    assert pal["bg"] in qss and glass["action"] in qss
    expected_ink = ink_on(glass["action"])
    active = f"selection-background-color: {glass['action']}; selection-color: {expected_ink};"
    assert qss.count(active) >= 2                       # champs et listes déroulantes
    assert (f"QComboBox QAbstractItemView::item:selected {{ background-color: {glass['action']}; "
            f"color: {expected_ink}; }}") in qss
    assert (f"QMenu::item:selected {{ background-color: {glass['action']}; "
            f"color: {expected_ink}; }}") in qss
    if expected_ink != "#ffffff":
        assert "selection-color: #ffffff" not in qss


def test_new_kits_in_dark_mode_get_a_dark_selection_ink():
    for kit in NEW_KITS:
        assert ink_on(glass_style("dark", kit=kit)["action"]) == "#10171a"
        assert ink_on(glass_style("light", kit=kit)["action"]) == "#ffffff"


STATE_TOKENS = ("success", "success_hover", "danger", "danger_hover", "pause", "pause_hover",
                "ok_txt", "warn_txt", "err_txt", "info_txt")


def _progress_pill_colour(manager, qt_app, kit: str, theme: str, value: int) -> str:
    """Couleur peinte dans la marge gauche de la pastille du pourcentage."""
    manager.set_theme(theme)
    manager.set_kit(kit)
    manager.set_style("basic")
    manager.apply(qt_app)
    bar = LiquidProgressBar()
    try:
        bar.setRange(0, 100)
        bar.setValue(value)
        bar.resize(240, bar.height())
        bar.show()
        qt_app.processEvents()
        rect = QRectF(bar.rect()).adjusted(0.75, 0.75, -0.75, -0.75)
        box = bar._percentage_box(rect, bar._percentage_font(rect), bar.text())
        image = bar.grab().toImage()
        return image.pixelColor(round(box.left()) + 3, round(box.center().y())).name()
    finally:
        bar.close()
        bar.deleteLater()


@pytest.mark.parametrize("kit", ALL_KITS)
@pytest.mark.parametrize("theme", THEMES)
def test_progress_percentage_sits_on_a_kit_tinted_pill(manager, qt_app, kit, theme):
    """Le pourcentage est posé sur une pastille teintée par le kit, sur la piste comme sur le remplissage."""
    expected = palette(theme, kit=kit)["accent_bg"]
    assert _progress_pill_colour(manager, qt_app, kit, theme, 0) == expected     # sur la piste
    assert _progress_pill_colour(manager, qt_app, kit, theme, 50) == expected    # à cheval sur le front
    assert _progress_pill_colour(manager, qt_app, kit, theme, 100) == expected   # sur le remplissage


def test_progress_without_text_draws_no_empty_pill(manager, qt_app):
    """Sans texte (format vide ou attente), aucune capsule vide n'est peinte au centre."""
    manager.set_theme("light")
    manager.set_kit("amethyste")
    manager.apply(qt_app)
    bar = LiquidProgressBar()
    try:
        bar.setRange(0, 100)
        bar.setValue(100)
        bar.setFormat("")
        bar.resize(240, 14)
        bar.show()
        qt_app.processEvents()
        assert bar.text() == ""
        image = bar.grab().toImage()
        assert image.pixelColor(116, bar.height() // 2).name() != token("accent_bg")
    finally:
        bar.close()
        bar.deleteLater()


@pytest.mark.parametrize("kit", NEW_KITS)
@pytest.mark.parametrize("theme", THEMES)
def test_accent_stays_hue_separated_from_state_colours(kit, theme):
    """Chaque accent reste à l'écart des teintes d'état (≥ 30°), dans les deux modes."""
    pal = palette(theme, kit=kit)
    for name in STATE_TOKENS:
        gap = _hue_gap(pal["accent"], pal[name])
        assert gap >= 30.0, (kit, theme, name, round(gap, 1))


@pytest.mark.parametrize("kit", NEW_KITS)
@pytest.mark.parametrize("theme", THEMES)
def test_accent_hover_is_visible_and_dark_accents_stay_calm(kit, theme):
    """Le survol de l'accent se voit (ΔE ≥ 0,05) et l'accent sombre ne dépasse pas L* 0,85."""
    pal = palette(theme, kit=kit)
    assert _delta_e(pal["accent"], pal["accent_hover"]) >= 0.05, (kit, theme)
    if theme == "dark":
        assert _oklab(pal["accent"])[0] <= 0.85, (kit, round(_oklab(pal["accent"])[0], 3))


@pytest.mark.parametrize("kind", FILLED_BUTTON_KINDS)
@pytest.mark.parametrize("kit", ALL_KITS)
@pytest.mark.parametrize("theme", THEMES)
def test_filled_button_focus_ring_is_visible(manager, qt_app, kit, theme, kind):
    """Au clavier, un bouton plein montre un liseré de 2 px dans la couleur de son encre."""
    manager.apply(qt_app)
    manager.set_theme(theme)
    manager.set_kit(kit)
    host = QWidget()
    layout = QVBoxLayout(host)
    button = QPushButton("Convertir")
    button.setProperty("kind", kind)
    layout.addWidget(button)
    host.resize(220, 80)
    host.show()
    host.activateWindow()
    qt_app.processEvents()
    try:
        def render() -> QImage:
            qt_app.processEvents()
            image = QImage(button.size(), QImage.Format.Format_ARGB32)
            image.fill(Qt.GlobalColor.transparent)
            button.render(image)
            return image

        button.clearFocus()
        qt_app.processEvents()
        size_before, hint_before = button.size(), button.sizeHint()
        plain = render()

        button.setFocus(Qt.FocusReason.TabFocusReason)
        qt_app.processEvents()
        assert button.hasFocus()
        assert button.property("keyboardFocus") is True
        assert button.sizeHint() == hint_before, (kit, theme, kind)
        assert button.size() == size_before, (kit, theme, kind)
        focused = render()
        assert plain.size() == focused.size()

        changed = [(x, y) for y in range(plain.height()) for x in range(plain.width())
                   if plain.pixelColor(x, y) != focused.pixelColor(x, y)]
        assert changed, (kit, theme, kind)
        colors = {**palette(theme, kit=kit), **glass_style(theme, kit=kit)}
        base = colors["action" if kind == "primary" else kind]
        ink = ink_on(base)
        assert _wcag(ink, base) >= 4.5, (kit, theme, kind)
        assert any(focused.pixelColor(x, y).name() == ink for x, y in changed), (kit, theme, kind)
    finally:
        button.clearFocus()
        host.close()
        host.deleteLater()
        qt_app.processEvents()


# ── Verre, aurore, caches d'images ───────────────────────────────────────────
@pytest.mark.parametrize("theme", THEMES)
def test_glass_and_aurora_are_derived_per_kit(theme):
    reference_keys = set(glass_style(theme))
    reference_aurora = aurora_layers(theme)
    for kit in NEW_KITS:
        glass = glass_style(theme, kit=kit)
        assert set(glass) == reference_keys
        assert glass["bg"] == palette(theme, kit=kit)["bg"]
        pal = palette(theme, kit=kit)
        assert glass["action"] in (pal["accent"], pal["accent_hover"])
        aurora = aurora_layers(theme, kit=kit)
        assert aurora and aurora != reference_aurora
        for _fx, _fy, _fr, color, alpha in aurora:
            assert re.fullmatch(r"#[0-9a-f]{6}", color)
            assert 0 < alpha <= 255
        reduced = glass_style(theme, True, kit=kit)
        assert reduced["glass_shine"] == "#00FFFFFF"
        for key, value in reduced.items():
            if key.startswith("glass_") and len(value) == 9 and key not in (
                    "glass_stroke", "glass_stroke_soft", "glass_shine"):
                assert value.startswith("#ff"), (kit, key, value)


@pytest.mark.parametrize("kit", ALL_KITS)
def test_indicator_cache_folders_are_separated_per_kit(kit, tmp_path, monkeypatch, qapp):
    monkeypatch.setattr(indicators, "user_cache_dir", lambda: tmp_path)
    for theme in THEMES:
        expected = tmp_path / "indicators" / (theme if kit == "azimut" else f"{kit}-{theme}")
        assert indicators._target_dir(theme, kit) == expected
        assert expected.is_dir()
        paths = indicators.build_images(
            theme, palette(theme, kit=kit), kit=kit,
            check_color="#ffffff" if kit == "azimut"
            else ink_on(glass_style(theme, kit=kit)["action"]))
        assert set(paths) == {"check", "radio", "chevron_right", "chevron_down", "chevron_up"}
        assert all(path.startswith(expected.as_posix()) for path in paths.values())
        assert all(os.path.exists(path) for path in paths.values())


def test_check_mark_ink_changes_for_bright_dark_kit_accents(tmp_path, monkeypatch, qapp):
    monkeypatch.setattr(indicators, "user_cache_dir", lambda: tmp_path)
    white = indicators.build_images("dark", palette("dark"), kit="azimut",
                                    check_color="#ffffff")
    dark_ink = ink_on(glass_style("dark", kit="dune")["action"])
    assert dark_ink != "#ffffff"
    coloured = indicators.build_images("dark", palette("dark", kit="dune"), kit="dune",
                                       check_color=dark_ink)
    with open(white["check"], "rb") as first, open(coloured["check"], "rb") as second:
        assert first.read() != second.read()


# ── ThemeManager ─────────────────────────────────────────────────────────────
def test_set_kit_persists_emits_and_keeps_the_appearance(manager, prefs, qt_app):
    got: list[str] = []
    manager.changed.connect(got.append)
    assert manager.kit() == "azimut" and prefs.get("kit") == "azimut"
    manager.set_kit("boreale")
    assert manager.kit() == "boreale" and prefs.get("kit") == "boreale"
    assert got == ["dark"]
    manager.set_kit("BOREALE")
    assert got == ["dark"]                                # inchangé : aucun signal
    manager.set_kit("  ")                                 # invalide → kit d'origine
    assert manager.kit() == "azimut" and prefs.get("kit") == "azimut"
    assert got == ["dark", "dark"]

    manager.set_theme("light")
    manager.set_kit("graphite")
    assert manager.theme() == "light" and manager.kit() == "graphite"
    manager.toggle()
    assert manager.theme() == "dark" and manager.kit() == "graphite"
    assert Preferences(prefs.path).get("kit") == "graphite"


def test_external_kit_change_and_corrupt_values_are_followed(manager, prefs, tmp_path, qapp):
    got: list[str] = []
    manager.changed.connect(got.append)
    prefs.set("kit", "dune")
    assert manager.kit() == "dune" and got == ["dark"]
    prefs.set("kit", "klingon")
    assert manager.kit() == "azimut"
    corrupt = tmp_path / "corrupt.json"
    corrupt.write_text(json.dumps({"kit": "inconnu", "theme": "light"}), encoding="utf-8")
    fresh = ThemeManager(Preferences(corrupt))
    assert fresh.kit() == "azimut" and fresh.theme() == "light"


def test_apply_installs_kit_palette_tokens_and_accessible_selection(manager, qt_app):
    manager.apply(qt_app)
    manager.set_kit("dune")
    assert palette(manager.theme(), kit="dune")["bg"] in qt_app.styleSheet()
    assert token("accent") == palette(manager.theme(), kit="dune")["accent"]
    assert action_color() == glass_style(manager.theme(), kit="dune")["action"]
    assert selection_color() == token("accent")
    assert accent_ink() == ink_on(glass_style(manager.theme(), kit="dune")["action"])
    assert qt_app.palette().color(QPalette.ColorRole.HighlightedText).name() == accent_ink()

    manager.set_theme("light")
    assert accent_ink() == "#ffffff"
    assert palette("light", kit="dune")["bg"] in qt_app.styleSheet()
    manager.set_kit("azimut")
    assert accent_ink() == "#ffffff"
    assert token("accent") == palette("light", kit="azimut")["accent"]


def test_accent_ink_stays_readable_on_notification_gradients(manager):
    for kit in NEW_KITS:
        for theme in THEMES:
            manager.set_theme(theme)
            manager.set_kit(kit)
            ink = accent_ink()
            pal = palette(theme, kit=kit)
            for background in (pal["accent"], pal["accent_hover"]):
                assert _wcag(ink, background) >= 4.5, (kit, theme, background)
    manager.set_theme("light")
    manager.set_kit("azimut")
    assert accent_ink() == "#ffffff"


def test_checkbox_check_keeps_azimut_white_and_follows_new_kits(manager):
    def check_colours(kit: str, theme: str) -> set[str]:
        manager.set_theme(theme)
        manager.set_kit(kit)
        box = CheckBox("Option")
        box._p = 1.0
        image = QImage(36, 36, QImage.Format.Format_ARGB32)
        image.fill(Qt.GlobalColor.transparent)
        painter = QPainter(image)
        box._paint_check(painter, QRectF(4.0, 4.0, 28.0, 28.0), accent_ink())
        painter.end()
        colours = {image.pixelColor(x, y).name() for x in range(36) for y in range(36)
                   if image.pixelColor(x, y).alpha() > 240}
        box.deleteLater()
        return colours

    assert "#ffffff" in check_colours("azimut", "light")
    assert "#ffffff" in check_colours("azimut", "dark")
    assert "#ffffff" in check_colours("dune", "light")
    assert "#10171a" in check_colours("dune", "dark")
    assert "#10171a" in check_colours("boreale", "dark")
    assert "#ffffff" in check_colours("graphite", "light")


def test_glass_style_cache_separates_kits():
    from azimut.ui import glass

    assert glass._style_for("dark", "dune", False) != glass._style_for("dark", "boreale", False)
    assert glass._style_for("light", "graphite", True) == glass_style("light", True, kit="graphite")


def test_value_bubble_follows_kit_and_contrast(manager, qt_app):
    manager.apply(qt_app)
    manager.set_theme("light")
    manager.set_kit("dune")
    parent = QWidget()
    bubble = ValueBubble(parent)
    assert token("accent") in bubble.styleSheet()
    assert ink_on(token("accent")) in bubble.styleSheet()
    assert "#10171a" not in bubble.styleSheet()          # accent foncé : encre blanche
    manager.set_theme("dark")
    assert ink_on(token("accent")) == "#10171a"
    assert "#10171a" in bubble.styleSheet()
    manager.set_kit("graphite")
    assert token("accent") in bubble.styleSheet()
    parent.deleteLater()


def test_persistent_notification_uses_kit_accent_ink(manager, qt_app):
    manager.apply(qt_app)
    manager.set_style("basic")
    manager.set_theme("dark")
    manager.set_kit("boreale")
    host = QWidget()
    card = PersistentNotification(host, "Titre", "Message")
    ink = accent_ink()
    assert ink == "#10171a"
    assert f"color: {ink};" in card._title_label.styleSheet()
    color = QColor(ink)
    rgb = f"{color.red()}, {color.green()}, {color.blue()}"
    assert f"rgba({rgb}, 235)" in card._body_label.styleSheet()
    manager.set_theme("light")
    manager.set_kit("dune")
    assert accent_ink() == "#ffffff"
    assert "color: #ffffff;" in card._title_label.styleSheet()
    card.deleteLater()
    host.deleteLater()


# ── Aperçu et réglages ───────────────────────────────────────────────────────
def test_appearance_preview_keeps_five_item_state_and_follows_kit(manager, qt_app):
    manager.set_theme("dark")
    preview = AppearancePreview()
    try:
        zoom = manager.zoom()
        assert preview.state() == (manager.appearance(), zoom, "papicons", "bar", False)
        assert preview.kit() == "azimut"
        preview.set_state("dark", 1.0, "papicons", "bar", False, "boreale")
        assert preview.state() == ("dark", 1.0, "papicons", "bar", False)
        assert preview.kit() == "boreale"
        preview.set_state("light", 1.0, "papicons", "bar")   # kit omis : conservé
        assert preview.kit() == "boreale"
        preview.set_state("light", 1.0, "papicons", "bar", False, "inconnu")
        assert preview.kit() == "azimut"

        def render(kit: str) -> QImage:
            preview.set_state("dark", 1.0, "papicons", "bar", False, kit)
            preview.resize(preview.sizeHint())
            image = QImage(preview.size(), QImage.Format.Format_ARGB32)
            image.fill(Qt.GlobalColor.transparent)
            preview.render(image)
            return image

        base = render("azimut")
        assert not base.isNull()
        assert bytes(base.constBits()) != bytes(render("dune").constBits())
        assert bytes(render("dune").constBits()) != bytes(render("graphite").constBits())
    finally:
        preview.deleteLater()


def test_preferences_page_kit_selector_previews_saves_and_resets(manager, prefs, qt_app):
    page = PreferencesPage()
    try:
        assert isinstance(page.kit_combo, SegmentedControl)
        assert [page.kit_combo.itemText(i) for i in range(page.kit_combo.count())] == \
            ["Azimut", "Lagon", "Aurore", "Signal", "Absinthe"]
        assert all(page.kit_combo.findData(kit) == i for i, kit in enumerate(ALL_KITS))
        assert page.kit_combo.currentData() == "azimut"
        assert page.kit_combo.accessibleName() == "Kit de couleurs"
        assert any(label.text() == "Kit de couleurs" for label in page.findChildren(QLabel))
        assert not page.save_button.isEnabled()
        page.kit_combo.setCurrentIndex(page.kit_combo.findData("dune"))
        assert page.appearance_preview.kit() == "dune"
        assert page.appearance_preview.state()[0] == manager.appearance()
        assert page.save_button.isEnabled()
        assert manager.kit() == "azimut" and prefs.get("kit") == "azimut"
        page.reset()
        assert page.kit_combo.currentData() == "azimut"
        assert page.appearance_preview.kit() == "azimut"
        assert not page.save_button.isEnabled()

        page.kit_combo.setCurrentIndex(page.kit_combo.findData("graphite"))
        page._save_clicked()
        assert manager.kit() == "graphite" and prefs.get("kit") == "graphite"
        assert not page.save_button.isEnabled()
        assert page.appearance_preview.kit() == "graphite"

        manager.set_kit("boreale")
        page.refresh()
        assert page.kit_combo.currentData() == "boreale"
        assert page.appearance_preview.kit() == "boreale"
    finally:
        page.deleteLater()


def test_kit_selectors_fit_their_cards_at_150_percent(manager, prefs, qt_app):
    """Au zoom 1,5, les cinq kits restent visibles et cliquables dans leur carte."""
    manager.apply(qt_app)
    manager.set_zoom(1.5)
    host = QWidget()
    layout = QVBoxLayout(host)
    layout.setContentsMargins(0, 0, 0, 0)
    page = PreferencesPage()
    layout.addWidget(page)
    host.resize(900, 760)
    host.show()
    qt_app.processEvents()
    QTest.qWait(50)
    try:
        assert page.kit_combo.geometry().right() <= page.kit_combo.parentWidget().contentsRect().right()
        QTest.mouseClick(page.kit_combo, Qt.MouseButton.LeftButton,
                         pos=QPoint(round(page.kit_combo._slot_width() * 4.5),
                                    page.kit_combo.height() // 2))
        assert page.kit_combo.currentData() == "amethyste"
        assert page.appearance_preview.kit() == "amethyste"
    finally:
        host.close()
        host.deleteLater()
        qt_app.processEvents()

    specs = [_spec(name, index) for index, name in enumerate(("convert", "dedup", "rename"))]
    dlg = WelcomeDialog(prefs=prefs, specs=specs)
    try:
        dlg.show()
        qt_app.processEvents()
        dlg._go_to(1, animate=False)
        dlg.resize(776, 600)
        qt_app.processEvents()
        QTest.qWait(50)
        assert dlg._narrow_layout
        assert dlg.kit_combo.geometry().right() <= dlg.theme_card.contentsRect().right()
        QTest.mouseClick(dlg.kit_combo, Qt.MouseButton.LeftButton,
                         pos=QPoint(round(dlg.kit_combo._slot_width() * 4.5),
                                    dlg.kit_combo.height() // 2))
        assert dlg.kit_combo.currentData() == "amethyste"
        assert manager.kit() == "amethyste"
    finally:
        dlg.close()
        dlg.deleteLater()
        qt_app.processEvents()


def test_kit_selector_changes_with_wheel_events(manager, prefs, qt_app):
    page = PreferencesPage()
    try:
        start = page.kit_combo.currentIndex()
        forward = start + 1 < page.kit_combo.count()
        delta = -120 if forward else 120
        expected = start + 1 if forward else start - 1
        event = QWheelEvent(QPointF(10, 10), QPointF(10, 10), QPoint(0, 0), QPoint(0, delta),
                            Qt.MouseButton.NoButton, Qt.KeyboardModifier.NoModifier,
                            Qt.ScrollPhase.NoScrollPhase, False)
        QApplication.sendEvent(page.kit_combo, event)
        assert page.kit_combo.currentIndex() == expected
        assert event.isAccepted()
        assert page.save_button.isEnabled()
    finally:
        page.deleteLater()


def _spec(module_id: str, order: int) -> ModuleSpec:
    return ModuleSpec(id=module_id, name=module_id.capitalize(), tagline=f"Rôle de {module_id}.",
                      icon="info", entry=f"x:{module_id}", order=order)


def test_welcome_dialog_offers_and_applies_kits(manager, prefs, qt_app):
    specs = [_spec(name, index) for index, name in enumerate(("convert", "dedup", "rename"))]
    dlg = WelcomeDialog(prefs=prefs, specs=specs)
    try:
        assert isinstance(dlg.kit_combo, SegmentedControl)
        assert all(dlg.kit_combo.findData(kit) == i for i, kit in enumerate(ALL_KITS))
        assert dlg.kit_combo.currentData() == "azimut"
        dlg._retranslate()
        assert [dlg.kit_combo.itemText(i) for i in range(dlg.kit_combo.count())] == \
            ["Azimut", "Lagon", "Aurore", "Signal", "Absinthe"]
        assert dlg.kit_label.text() == "Kit de couleurs"
        assert dlg.kit_combo.accessibleName() == "Kit de couleurs"
        dlg.kit_combo.setCurrentIndex(dlg.kit_combo.findData("boreale"))
        assert manager.kit() == "boreale" and prefs.get("kit") == "boreale"
        dlg.kit_combo.setCurrentIndex(dlg.kit_combo.findData("azimut"))
        assert manager.kit() == "azimut" and prefs.get("kit") == "azimut"
    finally:
        dlg.close()
        dlg.deleteLater()

    manager.set_kit("graphite")
    dlg = WelcomeDialog(prefs=prefs, specs=specs)
    try:
        assert dlg.kit_combo.currentData() == "graphite"
    finally:
        dlg.close()
        dlg.deleteLater()
