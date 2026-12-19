"""Tests : kits de couleurs (Dune, Boréale, Graphite, Améthyste), indépendants du clair/sombre."""
from __future__ import annotations

import os

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import json
import re

import pytest
from PySide6.QtCore import QPoint, QPointF, QRectF, Qt
from PySide6.QtGui import QColor, QImage, QPainter, QPalette, QWheelEvent
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication, QLabel, QVBoxLayout, QWidget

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
    ThemeManager, accent_ink, action_color, aurora_layers, build_qss, glass_style,
    ink_on, palette, selection_color, token,
)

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
    assert len(pal) == 31
    for name, value in pal.items():
        assert re.fullmatch(r"#[0-9a-f]{6}", value), (kit, theme, name)


@pytest.mark.parametrize(("kit", "theme", "expected"), [
    ("dune", "light", {"bg": "#e6dccb", "surface": "#fbf7ef", "border": "#c4ad91",
                       "accent": "#b45309", "accent_hover": "#9a3f0c", "text": "#3a2618"}),
    ("dune", "dark", {"bg": "#17120f", "surface": "#241c17", "border": "#49382c",
                      "accent": "#e8863a", "accent_hover": "#f6a35c", "text": "#f7efe6"}),
    ("boreale", "light", {"bg": "#ccdbe0", "surface": "#f2f8f9", "border": "#93b3bc",
                          "accent": "#0c7c8b", "accent_hover": "#0a6f7d", "text": "#0b2b33"}),
    ("boreale", "dark", {"bg": "#07161c", "surface": "#0f252d", "border": "#1d4350",
                         "accent": "#2ec4b6", "accent_hover": "#5eead4", "text": "#eaf7f9"}),
    ("graphite", "light", {"bg": "#d4d7db", "surface": "#f6f7f8", "border": "#a9b0b8",
                           "accent": "#2b63d9", "accent_hover": "#1f4fae", "text": "#1c2228"}),
    ("graphite", "dark", {"bg": "#0f1114", "surface": "#191c21", "border": "#333a44",
                          "accent": "#5b9bf8", "accent_hover": "#8bbaff", "text": "#f0f2f5"}),
    ("amethyste", "light", {"bg": "#d9d2e2", "surface": "#faf7fd", "border": "#b8a9c9",
                           "accent": "#6d28d9", "accent_hover": "#5b21b6", "text": "#2a1b3d"}),
    ("amethyste", "dark", {"bg": "#100d15", "surface": "#1b1624", "border": "#3d3150",
                          "accent": "#b18cff", "accent_hover": "#c9adff", "text": "#f4effa"}),
])
def test_kit_palettes_match_the_approved_previews(kit, theme, expected):
    pal = palette(theme, kit=kit)
    for name, value in expected.items():
        assert pal[name] == value, (kit, theme, name)


@pytest.mark.parametrize("theme", THEMES)
def test_segments_are_shared_with_the_original_kit(theme):
    reference = {name: palette(theme)[name] for name in
                 ("seg_image", "seg_audio", "seg_video", "seg_copy")}
    for kit in NEW_KITS:
        assert {name: palette(theme, kit=kit)[name] for name in reference} == reference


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


@pytest.mark.parametrize("kit", NEW_KITS)
@pytest.mark.parametrize("theme", THEMES)
def test_kit_high_contrast_variants_remain_readable(kit, theme):
    low, high = palette(theme, kit=kit), palette(theme, True, kit=kit)
    expected = {
        "dune": {"light": ("#8d7761", "#7d3007"), "dark": ("#8f8176", "#ffb877")},
        "boreale": {"light": ("#5d7d85", "#075964"), "dark": ("#6f8b94", "#8ff5e6")},
        "graphite": {"light": ("#71777e", "#173f8c"), "dark": ("#7f848b", "#a9caff")},
        "amethyste": {"light": ("#7a6792", "#4c1d95"), "dark": ("#7b6b90", "#d7c3ff")},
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
                        ("success", "success_hover"), ("danger", "danger_hover")):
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


def test_original_kit_output_is_unchanged():
    for theme in THEMES:
        assert build_qss(theme) == build_qss(theme, kit="azimut")
        assert build_qss(theme, high_contrast=True, reduce_transparency=True) == \
            build_qss(theme, high_contrast=True, reduce_transparency=True, kit="azimut")
        assert glass_style(theme, False, kit="azimut") == glass_style(theme)
        assert aurora_layers(theme, "azimut") == aurora_layers(theme)
        assert palette(theme, kit="azimut") == palette(theme)
    assert palette("light")["border"] == "#9fb3c6"
    assert palette("dark")["border"] == "#1e3552"
    assert palette("light", high_contrast=True)["border"] == "#94a3b8"
    assert palette("dark", high_contrast=True)["border"] == "#54708f"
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
            ["Azimut", "Dune", "Boréale", "Graphite", "Améthyste"]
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
            ["Azimut", "Dune", "Boréale", "Graphite", "Améthyste"]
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
