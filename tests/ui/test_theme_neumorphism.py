"""Tests : style d'interface Neumorphism (préférence, QSS, jetons, sélecteurs, rendu)."""
from __future__ import annotations

import os

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import re

import pytest
from PySide6.QtCore import QPoint, QRectF, Qt
from PySide6.QtGui import QBrush, QColor, QFont, QImage, QPainter
from PySide6.QtTest import QTest
from PySide6.QtWidgets import (
    QApplication, QCheckBox, QComboBox, QLabel, QLineEdit, QPushButton, QSlider, QSpinBox,
    QToolTip, QVBoxLayout, QWidget,
)

from azimut.core import system_accessibility
from azimut.core.module_spec import ModuleSpec
from azimut.core.prefs import DEFAULTS, STYLES, Preferences, normalize_style
from azimut.launcher.welcome_dialog import WelcomeDialog
from azimut.ui import neumorphism
from azimut.ui.action_morph import ActionMorphOverlay
from azimut.ui.appearance_preview import AppearancePreview
from azimut.ui.controls import CountdownButton, HoldConfirmButton, SegmentedControl, ValueBubble
from azimut.ui.preferences_dialog import PreferencesPage
from azimut.ui.theme import (
    ZOOM_STEPS, ThemeManager, action_color, build_qss, contrast_ratio, glass_style, ink_on,
    neu_style, palette, style_display_name, token,
)
from azimut.ui.widgets import Card, DropZone, PathDropZone

ALL_KITS = ("azimut", "dune", "boreale", "graphite", "amethyste")
THEMES = ("light", "dark")
NEU_TOKENS = {
    "neu_base", "neu_top", "neu_bottom", "neu_top_hover", "neu_bottom_hover", "neu_inset",
    "neu_inset_top", "neu_inset_bottom", "neu_edge_light", "neu_edge_dark", "neu_border",
    "neu_hover", "neu_shadow", "neu_light",
}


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
    tm.set_zoom(1.0)
    monkeypatch.setattr(ThemeManager, "_instance", tm)
    yield tm
    qt_app.setFont(font)
    qt_app.setPalette(pal)
    qt_app.setStyleSheet(sheet)


def _spec(module_id: str, order: int) -> ModuleSpec:
    return ModuleSpec(id=module_id, name=module_id.capitalize(), tagline=f"Rôle de {module_id}.",
                      icon="info", entry=f"x:{module_id}", order=order)


# ── Préférence et ThemeManager ────────────────────────────────────────────────
def test_style_preference_defaults_and_normalization(prefs):
    assert STYLES == ("basic", "neumorphism")
    assert DEFAULTS["style"] == "neumorphism"
    assert prefs.get("style") == "neumorphism"
    assert normalize_style(None) == "neumorphism"
    assert normalize_style("  ") == "neumorphism"
    assert normalize_style(" BASIC ") == "basic"
    assert normalize_style(" NEUMORPHISM ") == "neumorphism"
    assert normalize_style("inconnu") == "neumorphism"
    seen: list[tuple] = []
    prefs.changed.connect(lambda *args: seen.append(args))
    prefs.set("style", " Neumorphism ")
    assert prefs.get("style") == "neumorphism"
    assert seen and seen[-1][0] == "style"
    assert Preferences(prefs.path).get("style") == "neumorphism"
    prefs.set("style", "klingon")
    assert prefs.get("style") == "neumorphism"
    prefs.set("style", "basic")
    assert Preferences(prefs.path).get("style") == "basic"
    assert style_display_name("basic") == "Basic"
    assert style_display_name("neumorphism") == "Neumorphism"
    assert style_display_name("inconnu") == "Neumorphism"


def test_theme_manager_applies_and_persists_style(manager, qt_app, prefs):
    marker = "/* ══════════════════ Neumorphism ══════════════════ */"
    manager.set_theme("light")
    manager.apply(qt_app)
    assert manager.style() == "neumorphism"
    assert neumorphism.is_active()
    neu_sheet = qt_app.styleSheet()
    assert marker in neu_sheet

    seen: list[tuple] = []
    manager.changed.connect(lambda *args: seen.append(args))
    manager.set_style("basic")
    assert manager.style() == "basic"
    assert prefs.get("style") == "basic"
    assert not neumorphism.is_active()
    assert len(seen) == 1
    basic_sheet = qt_app.styleSheet()
    assert marker not in basic_sheet
    assert basic_sheet != neu_sheet
    assert Preferences(prefs.path).get("style") == "basic"

    manager.set_style("basic")                       # valeur identique : pas de signal
    assert len(seen) == 1

    manager.set_style("inconnu")                     # valeur abîmée : retour au défaut
    assert manager.style() == "neumorphism"
    assert prefs.get("style") == "neumorphism"
    assert len(seen) == 2
    assert neumorphism.is_active()

    prefs.set("style", "basic")                      # modification externe suivie
    assert manager.style() == "basic"
    assert not neumorphism.is_active()
    # Un Basic déjà enregistré reste Basic au redémarrage (pas de migration forcée).
    assert ThemeManager(prefs).style() == "basic"
    prefs.set("style", "neumorphism")
    assert manager.style() == "neumorphism"
    tm = ThemeManager(prefs)
    assert tm.style() == "neumorphism"


# ── QSS et jetons ─────────────────────────────────────────────────────────────
@pytest.mark.parametrize("theme", THEMES)
def test_qss_basic_is_untouched_and_neu_appends_its_section(theme):
    basic = build_qss(theme)
    assert basic == build_qss(theme, style="basic")
    neu = build_qss(theme, style="neumorphism")
    assert neu != basic
    assert neu.startswith(basic)
    marker = "/* ══════════════════ Neumorphism ══════════════════ */"
    assert marker not in basic and marker in neu
    assert "$" not in neu and "__" not in neu
    assert "[kind=\"primary\"]" in neu


@pytest.mark.parametrize("kit", ALL_KITS)
@pytest.mark.parametrize("theme", THEMES)
def test_neu_qss_uses_neu_tokens_and_keeps_kit_colors(kit, theme):
    qss = build_qss(theme, high_contrast=True, kit=kit, style="neumorphism")
    n = neu_style(theme, True, kit)
    g = glass_style(theme, kit=kit)
    p = palette(theme, True, kit=kit)
    assert set(n) == NEU_TOKENS
    for token_name in NEU_TOKENS:
        assert re.fullmatch(r"#(?:[0-9a-f]{6}|[0-9a-f]{8})", n[token_name]), token_name
    for token_name in ("neu_base", "neu_top", "neu_bottom", "neu_inset_top", "neu_inset_bottom",
                       "neu_edge_light", "neu_edge_dark", "neu_border", "neu_top_hover",
                       "neu_bottom_hover"):
        assert n[token_name] in qss, token_name
    assert g["action"] in qss and p["focus"] in qss
    assert "$" not in qss and "__" not in qss


@pytest.mark.parametrize("kit", ALL_KITS)
@pytest.mark.parametrize("theme", THEMES)
def test_neu_qss_covers_core_surfaces_and_controls(kit, theme):
    qss = build_qss(theme, kit=kit, style="neumorphism")
    for selector in (
        "QMenuBar", "QMenu", "QToolTip", "QTabBar::tab",
        "QPushButton[kind=\"primary\"]", "QPushButton[kind=\"secondary\"]",
        "QLineEdit", "QSpinBox", "QComboBox", "QComboBox QAbstractItemView",
        "QCheckBox::indicator", "QRadioButton::indicator",
        "QSlider::groove:horizontal", "QSlider::handle:horizontal",
        "QSlider::groove:vertical", "QSlider::handle:vertical",
        "QProgressBar", "QTableView", "QHeaderView::section",
        "QScrollBar::handle:vertical", "QLabel#StatusChip", "QFrame#DropZone",
    ):
        assert selector in qss, selector


@pytest.mark.parametrize("kit", ALL_KITS)
@pytest.mark.parametrize("theme", THEMES)
@pytest.mark.parametrize("high_contrast", (False, True))
def test_neu_tokens_keep_text_contrast(kit, theme, high_contrast):
    p = palette(theme, high_contrast, kit=kit)
    n = neu_style(theme, high_contrast, kit)
    assert n == neumorphism.tokens_for(theme, kit, high_contrast)
    for fg in ("text", "muted"):
        for bg in ("neu_base", "neu_top", "neu_bottom", "neu_inset"):
            assert contrast_ratio(p[fg], n[bg]) >= 4.5, (kit, theme, high_contrast, fg, bg)


@pytest.mark.parametrize("kit", ALL_KITS)
@pytest.mark.parametrize("theme", THEMES)
def test_neu_high_contrast_keeps_control_boundaries_visible(kit, theme):
    """Contraste élevé : bord et contour atteignent 3:1 sur tous les fonds de relief (WCAG 1.4.11)."""
    n = neu_style(theme, True, kit)
    edge = n["neu_edge_dark"] if theme == "light" else n["neu_edge_light"]
    backgrounds = ("neu_base", "neu_top", "neu_bottom", "neu_inset", "neu_inset_top",
                   "neu_inset_bottom", "neu_top_hover", "neu_bottom_hover")
    for bg in backgrounds:
        assert contrast_ratio(edge, n[bg]) >= 3.0, (kit, theme, "edge", bg)
        assert contrast_ratio(n["neu_border"], n[bg]) >= 3.0, (kit, theme, "border", bg)


@pytest.mark.parametrize("theme", THEMES)
def test_neu_secondary_and_ghost_buttons_show_pressed_and_focus_states(theme):
    """Boutons secondaire et fantôme : enfoncement creux et anneau de focus de 2 px."""
    qss = build_qss(theme, kit="dune", style="neumorphism")
    n = neu_style(theme, False, "dune")
    p = palette(theme, False, kit="dune")
    pressed = 'QPushButton[kind="secondary"]:pressed {'
    assert pressed in qss
    assert qss.index(pressed) > qss.index('QPushButton[kind="secondary"] {')
    rule = qss[qss.index(pressed):].split("}", 1)[0]
    assert n["neu_inset"] in rule
    assert f'border-top: 1px solid {n["neu_edge_dark"]}' in rule
    assert f'border-bottom: 1px solid {n["neu_edge_light"]}' in rule
    ghost_pressed = 'QPushButton[kind="ghost"]:pressed {'
    assert ghost_pressed in qss
    ghost_rule = qss[qss.index(ghost_pressed):].split("}", 1)[0]
    assert f'background-color: {n["neu_inset"]}' in ghost_rule
    ghost_checked_hover = 'QPushButton[kind="ghost"]:checked:hover {'
    ghost_checked_pressed = 'QPushButton[kind="ghost"]:checked:pressed {'
    assert ghost_checked_pressed in qss
    assert qss.index(ghost_checked_pressed) > qss.index(ghost_checked_hover)
    checked_rule = qss[qss.index(ghost_checked_pressed):].split("}", 1)[0]
    assert n["neu_inset"] in checked_rule
    assert f'border-top: 1px solid {n["neu_edge_dark"]}' in checked_rule
    assert f'border-bottom: 1px solid {n["neu_edge_light"]}' in checked_rule
    for kind in ("secondary", "ghost"):
        focus = (f'QPushButton[kind="{kind}"]:focus[keyboardFocus="true"] {{ '
                 f'border: 2px solid {p["focus"]}; padding: ')
        assert focus in qss, kind
        assert re.search(
            rf'QPushButton\[kind="{kind}"\]:focus\[keyboardFocus="true"\] \{{ border: 2px solid '
            rf'#[0-9a-f]{{6}}; padding: \d+px \d+px; \}}', qss), kind
        assert qss.index(f'QPushButton[kind="{kind}"]:focus[keyboardFocus="true"] {{') > qss.index(
            ghost_checked_pressed)
    assert f'QLineEdit:focus {{\n    border: 2px solid {p["focus"]}; padding: 5px 9px; }}' in qss
    assert (f'QSpinBox:focus, QDoubleSpinBox:focus, QComboBox:focus {{\n'
            f'    border: 2px solid {p["focus"]}; padding: 5px 32px 5px 9px; }}') in qss


def test_neu_filled_buttons_use_readable_ink_and_solid_fill():
    """Les boutons pleins gardent un aplat lisible (encre ≥ 4,5:1), sans dégradé."""
    for kit in ALL_KITS:
        for theme in THEMES:
            qss = build_qss(theme, kit=kit, style="neumorphism")
            colors = {**palette(theme, kit=kit), **glass_style(theme, kit=kit)}
            for kind, token_name in (("primary", "action"), ("success", "success"),
                                     ("danger", "danger")):
                base = colors[token_name]
                ink = ink_on(base)
                rule = (f'QPushButton[kind="{kind}"] {{ background-color: {base}; color: '
                        f'{ink};')
                assert rule in qss, (kit, theme, kind)
                assert contrast_ratio(ink, base) >= 4.5


def test_neu_output_prompt_border_is_visible():
    """La bordure du bandeau de sortie utilise l'action (≥ 3:1), pas l'accent clair trop pâle."""
    for kit in ALL_KITS:
        for theme in THEMES:
            n = neu_style(theme, False, kit)
            action = glass_style(theme, kit=kit)["action"]
            qss = build_qss(theme, kit=kit, style="neumorphism")
            rule = (f"QFrame#OutputPrompt {{ background-color: {n['neu_base']}; "
                    f"border: 1px solid {action}; }}")
            assert rule in qss, (kit, theme)
            assert contrast_ratio(action, n["neu_base"]) >= 3.0, (kit, theme)


@pytest.mark.parametrize("kit", ALL_KITS)
@pytest.mark.parametrize("theme", THEMES)
def test_neu_tooltip_outline_is_one_rounded_border(kit, theme):
    """Infobulle : un contour unique et lisible (le biseau effaçait le haut sur fond clair)."""
    n = neu_style(theme, False, kit)
    qss = build_qss(theme, kit=kit, style="neumorphism")
    rule = (f"QToolTip {{ background-color: {n['neu_top']}; "
            f"border: 1px solid {n['neu_edge_dark']}; border-radius: 8px; }}")
    assert rule in qss, (kit, theme)
    section = qss.split("/* ══════════════════ Neumorphism ══════════════════ */", 1)[1]
    tooltip = re.search(r"QToolTip \{[^}]*\}", section)
    assert tooltip is not None
    assert "border-top" not in tooltip.group(0)
    assert contrast_ratio(n["neu_edge_dark"], n["neu_top"]) >= 1.4, (kit, theme)


@pytest.mark.parametrize("style", ("basic", "neumorphism"))
@pytest.mark.parametrize("theme", THEMES)
def test_tooltip_window_is_translucent_so_corners_stay_rounded(manager, qt_app, theme, style):
    """Le QTipLabel devient translucide avant affichage : les coins du rayon sont vides."""
    manager.set_theme(theme)
    manager.apply(qt_app)
    first_filter = getattr(qt_app, "_azimut_tooltip_filter", None)
    assert first_filter is not None
    manager.apply(qt_app)
    assert getattr(qt_app, "_azimut_tooltip_filter", None) is first_filter
    manager.set_style(style)
    qt_app.processEvents()
    host = QWidget()
    layout = QVBoxLayout(host)
    button = QPushButton("Bouton")
    button.setToolTip("Infobulle de test")
    layout.addWidget(button)
    host.resize(240, 140)
    host.show()
    qt_app.processEvents()
    try:
        QToolTip.showText(button.mapToGlobal(QPoint(8, 8)), "Infobulle de test", button)
        QTest.qWait(80)
        tips = [w for w in qt_app.topLevelWidgets()
                if w.isVisible() and w.metaObject().className() == "QTipLabel"]
        assert len(tips) == 1
        tip = tips[0]
        assert tip.testAttribute(Qt.WidgetAttribute.WA_TranslucentBackground)
        assert tip.windowFlags() & Qt.WindowType.NoDropShadowWindowHint
        assert tip.windowFlags() & Qt.WindowType.FramelessWindowHint
        image = tip.grab().toImage()
        assert image.width() > 20 and image.height() > 20
        for x, y in ((0, 0), (image.width() - 1, 0),
                     (0, image.height() - 1), (image.width() - 1, image.height() - 1)):
            assert image.pixelColor(x, y).alpha() == 0
        assert image.pixelColor(image.width() // 2, image.height() // 2).alpha() == 255
        if style == "neumorphism":
            # Contour fermé : le liseré borde le haut et le bas de l'infobulle.
            edge = QColor(neu_style(theme, False, manager.kit())["neu_edge_dark"])
            for x, y in ((image.width() // 2, 0), (image.width() // 2, image.height() - 1)):
                pixel = image.pixelColor(x, y)
                assert pixel.alpha() == 255
                assert (abs(pixel.red() - edge.red()) + abs(pixel.green() - edge.green())
                        + abs(pixel.blue() - edge.blue())) <= 24
    finally:
        QToolTip.hideText()
        QTest.qWait(400)
        host.close()
        host.deleteLater()
        qt_app.processEvents()


def test_action_morph_capsule_takes_the_matte_neu_relief(manager, qt_app):
    """La capsule Démarrer/Annuler garde sa forme et sa cinématique, avec un biseau mat."""
    manager.set_theme("light")
    manager.apply(qt_app)
    manager.set_style("basic")
    qt_app.processEvents()
    parent = QWidget()
    run = CountdownButton("Démarrer", countdown_ms=100)
    cancel = QPushButton("Annuler")
    overlay = ActionMorphOverlay(run, cancel, parent)
    try:
        def render() -> QImage:
            image = QImage(220, 80, QImage.Format.Format_ARGB32)
            image.fill(Qt.GlobalColor.transparent)
            painter = QPainter(image)
            painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
            overlay._fill_capsule(painter, QRectF(20, 16, 170, 46),
                                  QBrush(QColor(action_color())), gloss=1.0)
            painter.end()
            return image

        basic = render()
        manager.set_style("neumorphism")
        qt_app.processEvents()
        neu_image = render()
        assert bytes(basic.constBits()) != bytes(neu_image.constBits())
        assert neu_image.pixelColor(100, 39).alpha() == 255
        assert basic.pixelColor(8, 39).alpha() == 0
        assert neu_image.pixelColor(8, 39).alpha() == 0       # pas d'ombre hors gabarit
        top = neu_image.pixelColor(100, 18).lightnessF()
        bottom = neu_image.pixelColor(100, 59).lightnessF()
        assert top > bottom                                   # lumière en haut, ombre en bas
    finally:
        overlay.deleteLater()
        run.deleteLater()
        cancel.deleteLater()
        parent.deleteLater()
        qt_app.processEvents()


def test_value_bubble_takes_the_neu_bevel(manager, qt_app):
    manager.set_theme("light")
    manager.apply(qt_app)
    manager.set_style("basic")
    qt_app.processEvents()
    parent = QWidget()
    bubble = ValueBubble(parent)
    try:
        assert "border-top" not in bubble.styleSheet()
        manager.set_style("neumorphism")
        qt_app.processEvents()
        sheet = bubble.styleSheet()
        assert token("accent") in sheet
        assert ink_on(token("accent")) in sheet
        assert "border-top: 1px solid" in sheet
        assert "border-right: 1px solid" in sheet
    finally:
        bubble.deleteLater()
        parent.deleteLater()
        qt_app.processEvents()


def test_hold_hint_bubble_takes_the_neu_bevel(manager, qt_app):
    """Le rappel d'un bouton à maintien suit le style neu : biseau clair/foncé et encre du kit."""
    manager.set_theme("light")
    manager.apply(qt_app)
    manager.set_style("neumorphism")
    host = QWidget()
    layout = QVBoxLayout(host)
    layout.setContentsMargins(40, 70, 40, 40)
    button = HoldConfirmButton("Effacer", hold_ms=260)
    button.HOLD_HINT_MS = 150
    layout.addWidget(button)
    host.resize(520, 220)
    try:
        host.show()
        qt_app.processEvents()
        QTest.mousePress(button, Qt.MouseButton.LeftButton, pos=button.rect().center())
        QTest.qWait(20)
        QTest.mouseRelease(button, Qt.MouseButton.LeftButton, pos=button.rect().center())
        qt_app.processEvents()
        assert button.is_hold_hint_visible()
        bubble = host.findChild(QLabel, "HoldHintBubble")
        assert bubble is not None and bubble.isVisible()
        sheet = bubble.styleSheet()
        assert token("accent") in sheet
        assert ink_on(token("accent")) in sheet
        assert "border-top: 1px solid" in sheet
        assert "border-right: 1px solid" in sheet
    finally:
        host.close()
        host.deleteLater()
        qt_app.processEvents()


# ── Tailles conservées ────────────────────────────────────────────────────────
def test_control_size_hints_match_basic(manager, qt_app):
    """Mêmes gabarits qu'en Basic : la navigation et les manipulations restent identiques."""
    manager.set_theme("light")
    manager.apply(qt_app)
    manager.set_style("basic")
    qt_app.processEvents()

    def measure() -> dict[str, tuple[int, int]]:
        host = QWidget()
        layout = QVBoxLayout(host)
        widgets: dict[str, QWidget] = {}
        for name, widget in (
            ("button", QPushButton("Convertir")),
            ("primary", QPushButton("Convertir")),
            ("secondary", QPushButton("Secondaire")),
            ("ghost", QPushButton("Discret")),
            ("line", QLineEdit()),
            ("combo", QComboBox()),
            ("spin", QSpinBox()),
            ("check", QCheckBox("Case")),
            ("slider", QSlider(Qt.Orientation.Horizontal)),
            ("segmented", SegmentedControl(fit_width=True)),
            ("card", Card("Carte")),
        ):
            if name in ("primary", "secondary", "ghost"):
                widget.setProperty("kind", name)
            if name == "segmented":
                segment = widget
                segment.addItem("Basic", "basic")
                segment.addItem("Neumorphism", "neumorphism")
            layout.addWidget(widget)
            widgets[name] = widget
        host.resize(360, 520)
        host.show()
        qt_app.processEvents()
        try:
            return {name: (w.sizeHint().width(), w.sizeHint().height())
                    for name, w in widgets.items()}
        finally:
            host.close()
            host.deleteLater()
            qt_app.processEvents()

    basic = measure()
    manager.set_style("neumorphism")
    qt_app.processEvents()
    assert measure() == basic


def test_import_zones_keep_basic_geometry_in_neumorphism(manager, qt_app):
    """Zones de dépôt (fichiers ou dossier) : même gabarit qu'en Basic, en Dedup aussi."""
    from azimut.modules.dedup import MODULE
    from azimut.modules.dedup.window import DedupWindow

    manager.set_theme("light")
    manager.apply(qt_app)
    manager.set_style("basic")
    qt_app.processEvents()
    host = QWidget()
    layout = QVBoxLayout(host)
    path_zone = PathDropZone("Dossier A :")
    drop_zone = DropZone("Glissez ici des fichiers ou des dossiers")
    layout.addWidget(path_zone)
    layout.addWidget(drop_zone)
    host.resize(420, 320)
    host.show()
    dedup = DedupWindow(MODULE)
    dedup.resize(1250, 800)
    dedup.show()
    dedup.field_a.set_path("/home/user/Photos")
    qt_app.processEvents()
    try:
        def snapshot() -> list[tuple[int, ...]]:
            zones = (path_zone, drop_zone, dedup.field_a, dedup.field_b, dedup._folders_card)
            return [(w.width(), w.height(), w.sizeHint().height(),
                     w.minimumSizeHint().height(), w.minimumHeight()) for w in zones]

        basic = snapshot()
        manager.set_style("neumorphism")
        qt_app.processEvents()
        assert snapshot() == basic
        assert dedup.field_a.height() == dedup.field_b.height() == 104
        assert path_zone.minimumHeight() == 104 and drop_zone.minimumHeight() == 96
    finally:
        dedup.close()
        host.close()
        host.deleteLater()
        qt_app.processEvents()


# ── Rendu neumorphe ──────────────────────────────────────────────────────────
def _face_lightness(image: QImage, x: int, y: int, size: int = 5) -> float:
    values = [image.pixelColor(px, py).lightnessF()
              for py in range(y, y + size) for px in range(x, x + size)]
    return sum(values) / len(values)


@pytest.mark.parametrize("theme", THEMES)
def test_paint_helpers_sculpt_raised_and_inset_faces(qt_app, theme):
    tok = neumorphism.tokens_for(theme, "dune")
    assert neumorphism.is_dark(tok) is (theme == "dark")

    def render(inset: bool) -> QImage:
        image = QImage(110, 84, QImage.Format.Format_ARGB32)
        image.fill(Qt.GlobalColor.transparent)
        painter = QPainter(image)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        rect = QRectF(12, 12, 86, 60)
        if inset:
            face = neumorphism.paint_inset(painter, rect, 10, t=tok)
        else:
            face = neumorphism.paint_raised(painter, rect, 10, band=8, t=tok)
        painter.end()
        return image, face

    raised, raised_face = render(False)
    inset, inset_face = render(True)
    assert raised_face.width() < inset_face.width()
    assert raised.pixelColor(raised_face.center().toPoint()).alpha() == 255
    assert inset.pixelColor(inset_face.center().toPoint()).alpha() == 255
    # Ombre/lumière visibles autour de la face levée, absentes autour de la face creusée.
    assert raised.pixelColor(round(raised_face.left()) - 3,
                             round(raised_face.center().y())).alpha() > 0
    assert inset.pixelColor(round(inset_face.left()) - 3,
                            round(inset_face.center().y())).alpha() == 0
    # Lumière en haut à gauche, ombre en bas à droite : sens inversé pour le creux.
    r_top = _face_lightness(raised, round(raised_face.left()) + 6, round(raised_face.top()) + 6)
    r_bottom = _face_lightness(raised, round(raised_face.right()) - 11,
                               round(raised_face.bottom()) - 11)
    assert r_top > r_bottom
    i_top = _face_lightness(inset, round(inset_face.left()) + 6, round(inset_face.top()) + 6)
    i_bottom = _face_lightness(inset, round(inset_face.right()) - 11,
                               round(inset_face.bottom()) - 11)
    assert i_bottom > i_top
    assert bytes(raised.constBits()) != bytes(inset.constBits())


@pytest.mark.parametrize("theme", THEMES)
@pytest.mark.parametrize("size", ((140, 90), (64, 44)))
def test_paint_raised_never_clips_its_shadow_at_widget_edges(qt_app, theme, size):
    """La double ombre reste visible dans la marge et ne touche jamais le pourtour du widget."""
    tok = neumorphism.tokens_for(theme, "azimut")
    w, h = size
    base = QColor(tok["neu_base"])

    def gap(image: QImage, x: int, y: int) -> int:
        c = image.pixelColor(x, y)
        return abs(c.red() - base.red()) + abs(c.green() - base.green()) + abs(c.blue() - base.blue())

    for band in (2.0, 2.6, 5.0, 8.0, 10.0):
        image = QImage(w, h, QImage.Format.Format_ARGB32_Premultiplied)
        image.fill(base)
        painter = QPainter(image)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        face = neumorphism.paint_raised(painter, QRectF(0, 0, w, h), 12, band=band, t=tok)
        painter.end()
        perimeter = max(
            [gap(image, x, y) for x in range(w) for y in (0, h - 1)]
            + [gap(image, x, y) for y in range(h) for x in (0, w - 1)])
        assert perimeter <= 2, (theme, size, band, perimeter)
        if band >= 5.0:
            # Ombre sombre visible juste à droite et juste sous la face levée.
            assert gap(image, round(face.right()) + 1, h // 2) >= 4, (theme, size, band)
            assert gap(image, w // 2, round(face.bottom()) + 1) >= 4, (theme, size, band)


def test_shadow_cache_follows_painter_density(qt_app, monkeypatch):
    """Le cache d'ombres rend à la densité de l'écran du painter."""
    from azimut.ui import motion
    argb = QColor(0, 0, 0, 128).rgba()
    low = motion._rrect_shadow(40, 30, 6, 4, argb, 6, 1.0)
    high = motion._rrect_shadow(40, 30, 6, 4, argb, 6, 2.0)
    assert low.devicePixelRatio() == 1.0
    assert high.devicePixelRatio() == 2.0
    assert (high.width(), high.height()) == (low.width() * 2, low.height() * 2)

    seen: list[float] = []
    original = motion._rrect_shadow

    def spy(w, h, radius, blur, rgba, layers, dpr=1.0):
        seen.append(dpr)
        return original(w, h, radius, blur, rgba, layers, dpr)

    monkeypatch.setattr(motion, "_rrect_shadow", spy)
    target = QImage(240, 160, QImage.Format.Format_ARGB32_Premultiplied)
    target.setDevicePixelRatio(2.0)
    target.fill(Qt.GlobalColor.transparent)
    painter = QPainter(target)
    motion.soft_rrect(painter, 20, 20, 40, 30, 6, QColor(0, 0, 0, 128), 4)
    painter.end()
    assert seen == [2.0]
    assert target.pixelColor(80, 70).alpha() > 0


def test_shadow_cache_stays_bounded_by_entries_and_bytes(qt_app, monkeypatch):
    from azimut.ui import motion
    saved = dict(motion._SHADOW_CACHE)
    motion._SHADOW_CACHE.clear()
    try:
        argb = QColor(0, 0, 0, 64).rgba()
        for index in range(motion._SHADOW_CACHE_MAX + 6):
            motion._rrect_shadow(10 + index, 10, 2, 2, argb, 3, 1.0)
        assert len(motion._SHADOW_CACHE) <= motion._SHADOW_CACHE_MAX

        motion._SHADOW_CACHE.clear()
        monkeypatch.setattr(motion, "_SHADOW_CACHE_BYTES", 250_000)
        large = QColor(0, 0, 0, 128).rgba()
        for index in range(6):
            motion._rrect_shadow(120 + index * 10, 80, 8, 6, large, 6, 1.0)
        assert 1 <= len(motion._SHADOW_CACHE) < 6
        total = sum(image.sizeInBytes() for image in motion._SHADOW_CACHE.values())
        assert total <= 250_000
    finally:
        motion._SHADOW_CACHE.clear()
        motion._SHADOW_CACHE.update(saved)


def test_drop_zone_uses_a_shallow_neu_well(manager, qt_app, monkeypatch):
    """La zone de dépôt garde un creux léger : un creux complet la faisait paraître plus grande."""
    seen: list[dict] = []
    original = neumorphism.paint_inset

    def record(painter, rect, radius, **kwargs):
        seen.append(dict(kwargs))
        return original(painter, rect, radius, **kwargs)

    monkeypatch.setattr(neumorphism, "paint_inset", record)
    manager.set_theme("light")
    manager.apply(qt_app)
    manager.set_style("basic")
    qt_app.processEvents()
    host = QWidget()
    layout = QVBoxLayout(host)
    zone = PathDropZone("Dossier A :")
    layout.addWidget(zone)
    host.resize(360, 160)
    host.show()
    qt_app.processEvents()
    try:
        zone.grab()                       # Basic : aucune peinture neumorphe
        assert not seen
        manager.set_style("neumorphism")
        qt_app.processEvents()
        seen.clear()
        zone.grab()
        assert seen
        assert all(0.2 <= float(call.get("depth", 1.0)) <= 0.5 for call in seen)
    finally:
        host.close()
        host.deleteLater()
        qt_app.processEvents()


@pytest.mark.parametrize("theme", THEMES)
def test_neu_drop_zone_paints_a_dashed_outline_and_a_visible_well(manager, qt_app, theme):
    """En Neumorphism, la zone garde un creux lisible et un contour en tirets (absent du QSS)."""
    manager.set_theme(theme)
    manager.apply(qt_app)
    manager.set_style("neumorphism")
    qt_app.processEvents()
    host = QWidget()
    layout = QVBoxLayout(host)
    card = Card("Dossiers")
    zone = PathDropZone("Dossier A :")
    card.body_layout.addWidget(zone)
    layout.addWidget(card)
    host.resize(420, 240)
    host.show()
    qt_app.processEvents()
    try:
        image = zone.grab().toImage()
        tok = neumorphism.tokens_for(theme, manager.kit())
        assert image.pixelColor(image.width() // 2, image.height() // 2).alpha() == 255
        top = image.pixelColor(10, 10).lightnessF()
        bottom = image.pixelColor(image.width() - 11, image.height() - 11).lightnessF()
        assert bottom - top >= 0.06                 # le creux reste visible malgré sa faible profondeur
        edge = QColor(tok["neu_edge_light"] if neumorphism.is_dark(tok) else tok["neu_edge_dark"])
        row = [image.pixelColor(x, 0) for x in range(image.width() // 4, image.width() * 3 // 4)]
        on = sum(1 for c in row if abs(c.red() - edge.red()) + abs(c.green() - edge.green())
                 + abs(c.blue() - edge.blue()) <= 12)
        assert on >= len(row) // 4                   # tirets pleins…
        assert on <= len(row) * 3 // 4               # … séparés par des vides
    finally:
        host.close()
        host.deleteLater()
        qt_app.processEvents()


def test_paint_inset_depth_keeps_the_face_close_to_its_base(qt_app):
    """Le paramètre ``depth`` adoucit le creux sans changer le rendu par défaut."""
    for theme in THEMES:
        tok = neumorphism.tokens_for(theme, "azimut")

        def render(depth: float | None = None, colors=None, tok=tok) -> QImage:
            image = QImage(120, 80, QImage.Format.Format_ARGB32)
            image.fill(Qt.GlobalColor.transparent)
            painter = QPainter(image)
            painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
            if depth is None:
                neumorphism.paint_inset(painter, QRectF(10, 10, 100, 60), 8, t=tok, colors=colors)
            else:
                neumorphism.paint_inset(painter, QRectF(10, 10, 100, 60), 8, t=tok, depth=depth)
            painter.end()
            return image

        deep = render()
        explicit = render(colors=(tok["neu_inset_top"], tok["neu_inset"], tok["neu_inset_bottom"]))
        assert bytes(deep.constBits()) == bytes(explicit.constBits())
        shallow = render(depth=0.35)
        base = QColor(tok["neu_base"])
        c_deep = deep.pixelColor(60, 40)
        c_shallow = shallow.pixelColor(60, 40)
        deep_gap = (abs(c_deep.red() - base.red()) + abs(c_deep.green() - base.green())
                    + abs(c_deep.blue() - base.blue()))
        shallow_gap = (abs(c_shallow.red() - base.red()) + abs(c_shallow.green() - base.green())
                       + abs(c_shallow.blue() - base.blue()))
        assert shallow_gap < deep_gap
        assert c_shallow.alpha() == 255
        assert bytes(shallow.constBits()) != bytes(deep.constBits())


# ── Sélecteurs segmentés : mêmes bords gauche et droit ────────────────────────
def _mirror_diff(image: QImage) -> int:
    """Plus grand écart entre un pixel et son symétrique gauche-droite (somme RGBA)."""
    width, height = image.width(), image.height()
    worst = 0
    for y in range(height):
        for x in range(width // 2):
            a = image.pixelColor(x, y)
            b = image.pixelColor(width - 1 - x, y)
            worst = max(worst, abs(a.red() - b.red()) + abs(a.green() - b.green())
                        + abs(a.blue() - b.blue()) + abs(a.alpha() - b.alpha()))
    return worst


@pytest.mark.parametrize("kit", ALL_KITS)
@pytest.mark.parametrize("theme", THEMES)
def test_neu_segmented_control_has_the_same_ends(manager, qt_app, theme, kit):
    """Le sélecteur Neumorphism n'épaissit plus le côté gauche.

    Un seul segment vide centre la piste et le pouce : chaque pixel doit se retrouver
    identique de l'autre côté. L'ancien éclairage diagonal (paint_inset / paint_raised)
    donnait un bord gauche sombre et épais face à un bord droit clair (écart > 200).
    """
    manager.set_theme(theme)
    manager.set_kit(kit)
    manager.apply(qt_app)
    manager.set_style("neumorphism")
    qt_app.processEvents()
    combo = SegmentedControl()
    combo.addItem("", "only")
    combo.resize(combo.sizeHint())
    combo.show()
    qt_app.processEvents()
    try:
        image = QImage(combo.size(), QImage.Format.Format_ARGB32)
        image.fill(Qt.GlobalColor.transparent)
        combo.render(image)
        assert _mirror_diff(image) <= 8
        width, height = image.width(), image.height()
        # Liseré du haut et du bas : une seule teinte sur toute la largeur.
        for y in (1, height - 2):
            tones = {image.pixelColor(x, y).name() for x in (width // 4, width // 2,
                                                              3 * width // 4)}
            assert len(tones) == 1
    finally:
        combo.close()
        combo.deleteLater()
        qt_app.processEvents()


@pytest.mark.parametrize("theme", THEMES)
def test_neu_segmented_control_stays_even_with_a_choice_on_the_left(manager, qt_app, theme):
    """« Système » sélectionné à gauche : piste et pouce gardent des bords symétriques."""
    manager.set_theme(theme)
    manager.apply(qt_app)
    manager.set_style("neumorphism")
    qt_app.processEvents()
    combo = SegmentedControl()
    for text, data in (("Système", "system"), ("Sombre", "dark"), ("Clair", "light")):
        combo.addItem(text, data)
    combo.resize(combo.sizeHint())
    combo.show()
    qt_app.processEvents()
    try:
        image = QImage(combo.size(), QImage.Format.Format_ARGB32)
        image.fill(Qt.GlobalColor.transparent)
        combo.render(image)
        width, height = image.width(), image.height()
        mid = height // 2
        # Les deux extrémités de la piste (hors pouce) ont la même couleur au milieu.
        left = image.pixelColor(1, mid)
        right = image.pixelColor(width - 2, mid)
        assert abs(left.red() - right.red()) + abs(left.green() - right.green()) \
            + abs(left.blue() - right.blue()) <= 6
        # Le pouce du segment gauche est symétrique autour de son centre.
        segment = round(combo._slot_width())
        for x in (5, 6, 7):
            a = image.pixelColor(x, mid)
            b = image.pixelColor(segment - 1 - x, mid)
            assert abs(a.red() - b.red()) + abs(a.green() - b.green()) \
                + abs(a.blue() - b.blue()) + abs(a.alpha() - b.alpha()) <= 8
    finally:
        combo.close()
        combo.deleteLater()
        qt_app.processEvents()


def test_neu_card_renders_a_raised_surface(manager, qt_app):
    manager.set_theme("light")
    manager.apply(qt_app)
    manager.set_style("basic")
    qt_app.processEvents()

    def render() -> QImage:
        host = QWidget()
        layout = QVBoxLayout(host)
        card = Card("Carte")
        layout.addWidget(card)
        host.resize(260, 150)
        host.show()
        qt_app.processEvents()
        image = card.grab().toImage()
        host.close()
        host.deleteLater()
        qt_app.processEvents()
        return image

    basic = render()
    manager.set_style("neumorphism")
    qt_app.processEvents()
    neu = render()
    assert neu.size() == basic.size()
    assert neu.hasAlphaChannel()
    assert bytes(neu.constBits()) != bytes(basic.constBits())
    center = neu.pixelColor(neu.width() // 2, neu.height() // 2)
    assert center.alpha() == 255


@pytest.mark.parametrize("theme", THEMES)
def test_neu_card_face_fills_the_widget_footprint(manager, qt_app, theme):
    """La face Neu occupe tout le gabarit : carte et texte gardent les marges Basic."""
    manager.set_theme(theme)
    manager.apply(qt_app)

    def render(style: str) -> tuple[QImage, object, int]:
        manager.set_style(style)
        qt_app.processEvents()
        host = QWidget()
        layout = QVBoxLayout(host)
        card = Card("Dossiers")
        card.body_layout.addWidget(QLabel("Contenu de la carte"))
        layout.addWidget(card)
        host.resize(300, 180)
        host.show()
        qt_app.processEvents()
        image = card.grab().toImage()
        title = card.title_label.geometry()
        mid_y, mid_x = image.height() // 2, image.width() // 2
        span_x = sum(1 for x in range(image.width()) if image.pixelColor(x, mid_y).alpha() == 255)
        span_y = sum(1 for y in range(image.height()) if image.pixelColor(mid_x, y).alpha() == 255)
        host.close()
        host.deleteLater()
        qt_app.processEvents()
        return image, title, span_x, span_y

    basic, basic_title, basic_x, basic_y = render("basic")
    neu, neu_title, neu_x, neu_y = render("neumorphism")
    assert neu.size() == basic.size()
    assert neu_title == basic_title
    assert neu_title.top() >= 12 and neu_title.left() >= 16
    # La face Neu est opaque dans les deux dimensions (seul l'anticrénelage du liseré
    # occupe le pixel de bord) : aucune bande d'ombre ne la rogne.
    assert basic_x == basic.width() and basic_y == basic.height()
    assert neu_x >= neu.width() - 2 and neu_y >= neu.height() - 2
    # Le relief intérieur reste lisible : plus clair en haut à gauche qu'en bas à droite.
    assert _face_lightness(neu, 7, 7) > _face_lightness(neu, neu.width() - 12, neu.height() - 12)


@pytest.mark.parametrize("kit", ALL_KITS)
@pytest.mark.parametrize("theme", THEMES)
def test_neu_card_relief_keeps_muted_text_contrast(manager, qt_app, kit, theme):
    """Le relief intérieur ne fait pas tomber le texte atténué sous 4,5:1 sur la carte."""
    manager.set_kit(kit)
    manager.set_theme(theme)
    manager.apply(qt_app)
    manager.set_style("neumorphism")
    qt_app.processEvents()
    host = QWidget()
    layout = QVBoxLayout(host)
    card = Card()
    layout.addWidget(card)
    host.resize(280, 160)
    host.show()
    qt_app.processEvents()
    try:
        image = card.grab().toImage()
        muted = palette(theme, False, kit=kit)["muted"]
        points = ((8, 8), (image.width() // 2, 8), (image.width() - 9, 8),
                  (8, image.height() // 2), (image.width() // 2, image.height() // 2),
                  (image.width() - 9, image.height() // 2),
                  (8, image.height() - 9), (image.width() // 2, image.height() - 9),
                  (image.width() - 9, image.height() - 9))
        for x, y in points:
            assert contrast_ratio(muted, image.pixelColor(x, y).name()) >= 4.5, (kit, theme, x, y)
    finally:
        host.close()
        host.deleteLater()
        qt_app.processEvents()


@pytest.mark.parametrize("zoom", (*ZOOM_STEPS, 1.6))
@pytest.mark.parametrize("base", (9.0, 13.0))
def test_neu_card_geometry_matches_basic_at_every_zoom_and_base_size(
        manager, qt_app, zoom, base):
    """Zoom et taille système : face pleine et marges du texte identiques à Basic."""
    base_font = QFont(qt_app.font())
    base_font.setPointSizeF(base)
    manager._base_font = base_font
    manager.set_theme("light")

    def render(style: str) -> tuple: 
        manager.set_style(style)
        manager.set_zoom(zoom)
        manager.apply(qt_app)
        qt_app.processEvents()
        host = QWidget()
        layout = QVBoxLayout(host)
        card = Card("Dossiers")
        card.body_layout.addWidget(QLabel("Contenu de la carte"))
        layout.addWidget(card)
        host.resize(320, 200)
        host.show()
        qt_app.processEvents()
        try:
            image = card.grab().toImage()
            mid_y, mid_x = image.height() // 2, image.width() // 2
            span_x = sum(1 for x in range(image.width())
                         if image.pixelColor(x, mid_y).alpha() == 255)
            span_y = sum(1 for y in range(image.height())
                         if image.pixelColor(mid_x, y).alpha() == 255)
            return (card.size(), card.title_label.geometry(), image.width(), image.height(),
                    span_x, span_y)
        finally:
            host.close()
            host.deleteLater()
            qt_app.processEvents()

    basic = render("basic")
    neu = render("neumorphism")
    assert neu[:4] == basic[:4]
    assert basic[4] == basic[2] and basic[5] == basic[3]
    assert neu[4] >= neu[2] - 2 and neu[5] >= neu[3] - 2
    title = neu[1]
    assert title.top() >= 12 and title.left() >= 16


@pytest.mark.parametrize("zoom", (*ZOOM_STEPS, 1.6))
def test_neu_module_card_geometry_matches_basic_at_every_zoom(manager, qt_app, zoom):
    """Cartes de modules : même gabarit qu'en Basic et textes dans les marges à tout zoom."""
    from azimut.launcher.atlas_widgets import ModuleCard

    spec = _spec("convert", 0)
    manager.set_theme("light")

    def render(style: str) -> tuple:
        manager.set_style(style)
        manager.set_zoom(zoom)
        manager.apply(qt_app)
        qt_app.processEvents()
        host = QWidget()
        layout = QVBoxLayout(host)
        card = ModuleCard(spec)
        layout.addWidget(card)
        host.resize(340, 360)
        host.show()
        qt_app.processEvents()
        try:
            image = card.grab().toImage()
            mid_y, mid_x = image.height() // 2, image.width() // 2
            span_x = sum(1 for x in range(image.width())
                         if image.pixelColor(x, mid_y).alpha() == 255)
            span_y = sum(1 for y in range(image.height())
                         if image.pixelColor(mid_x, y).alpha() == 255)
            return (card.size(), card.sizeHint(), card.name_label.geometry().getRect(),
                    card.tagline_label.geometry().getRect(), card.open_button.geometry().getRect(),
                    image.width(), image.height(), span_x, span_y,
                    card.name_label.mapTo(card, card.name_label.rect().topLeft()),
                    card._metrics.margin_x, card._metrics.margin_y)
        finally:
            host.close()
            host.deleteLater()
            qt_app.processEvents()

    basic = render("basic")
    neu = render("neumorphism")
    assert neu[:7] == basic[:7]
    assert neu[7] >= neu[5] - 2 and neu[8] >= neu[6] - 2
    assert neu[9].x() >= neu[10] - 1 and neu[9].y() >= neu[11] - 1


@pytest.mark.parametrize("dpr", (1.25, 1.5, 2.0))
def test_neu_card_face_fills_a_high_density_render(manager, qt_app, dpr):
    """Écran haute densité : la face reste opaque jusqu'aux bords, sans marge transparente."""
    manager.set_theme("light")
    manager.set_style("neumorphism")
    manager.apply(qt_app)
    host = QWidget()
    layout = QVBoxLayout(host)
    card = Card("Dossiers")
    layout.addWidget(card)
    host.resize(300, 180)
    host.show()
    qt_app.processEvents()
    try:
        size = card.size()
        image = QImage(round(size.width() * dpr), round(size.height() * dpr),
                       QImage.Format.Format_ARGB32_Premultiplied)
        image.setDevicePixelRatio(dpr)
        image.fill(Qt.GlobalColor.transparent)
        painter = QPainter(image)
        # QImage porte déjà le DPR : le QPainter applique l'échelle tout seul.
        card.render(painter, QPoint(0, 0))
        painter.end()
        mid_y, mid_x = image.height() // 2, image.width() // 2
        opaque_x = [x for x in range(image.width())
                    if image.pixelColor(x, mid_y).alpha() >= 250]
        opaque_y = [y for y in range(image.height())
                    if image.pixelColor(mid_x, y).alpha() >= 250]
        tolerance = 3 * dpr
        assert opaque_x and opaque_x[0] <= tolerance
        assert opaque_x[-1] >= image.width() - 1 - tolerance
        assert opaque_y and opaque_y[0] <= tolerance
        assert opaque_y[-1] >= image.height() - 1 - tolerance
        assert image.pixelColor(0, 0).alpha() == 0
    finally:
        host.close()
        host.deleteLater()
        qt_app.processEvents()


@pytest.mark.parametrize("kit", ALL_KITS)
@pytest.mark.parametrize("theme", THEMES)
@pytest.mark.parametrize("high_contrast", (False, True))
def test_neu_card_cta_stays_readable_on_static_and_hovered_face(
        manager, qt_app, kit, theme, high_contrast):
    """Le bouton « Ouvrir » est peint avec le bon jeton et garde 4,5:1 sur la face Neu."""
    manager.set_theme(theme)
    manager.set_kit(kit)
    manager.set_high_contrast(high_contrast)
    manager.set_style("neumorphism")
    manager.apply(qt_app)
    qss = build_qss(theme, high_contrast=high_contrast, kit=kit, style="neumorphism")
    rules = re.findall(r'QFrame#ContentCard\[glass="true"\] QPushButton:enabled '
                       r'\{ color: (#[0-9a-f]{6}); \}', qss)
    assert len(rules) == 2
    cta = rules[-1]
    target = QColor(cta)
    host = QWidget()
    layout = QVBoxLayout(host)
    card = Card(glass=True, hover_glow=True)
    button = QPushButton("Ouvrir")
    button.setProperty("kind", "ghost")
    card.body_layout.addWidget(button)
    layout.addWidget(card)
    host.resize(280, 160)
    host.show()
    qt_app.processEvents()
    try:
        # Le texte réellement peint porte la couleur de la règle Neu (cascade complète).
        button_image = button.grab().toImage()
        painted = 0
        for y in range(button_image.height()):
            for x in range(button_image.width()):
                pixel = button_image.pixelColor(x, y)
                if pixel.alpha() > 100 and (
                        abs(pixel.red() - target.red())
                        + abs(pixel.green() - target.green())
                        + abs(pixel.blue() - target.blue()) < 40):
                    painted += 1
        assert painted > 0, (kit, theme, high_contrast)
        for hover in (0.0, 1.0):
            card._hover.value = hover
            card.update()
            qt_app.processEvents()
            image = card.grab().toImage()
            points = ((8, 8), (image.width() // 2, 8), (image.width() - 9, 8),
                      (8, image.height() // 2), (image.width() - 9, image.height() // 2),
                      (8, image.height() - 9), (image.width() // 2, image.height() - 9),
                      (image.width() - 9, image.height() - 9))
            for x, y in points:
                assert contrast_ratio(cta, image.pixelColor(x, y).name()) >= 4.5, (
                    kit, theme, high_contrast, hover, x, y)
    finally:
        host.close()
        host.deleteLater()
        qt_app.processEvents()


@pytest.mark.parametrize("theme", THEMES)
@pytest.mark.parametrize("zoom", (0.8, 1.0, 1.5))
@pytest.mark.parametrize("high_contrast", (False, True))
def test_neu_persistent_notification_face_fills_its_card_rect(
        manager, qt_app, theme, zoom, high_contrast):
    """La notification Neu garde le gabarit Basic, ses marges de texte et son ombre."""
    from azimut.ui.notification import PersistentNotification

    manager.set_theme(theme)
    manager.set_high_contrast(high_contrast)
    manager.set_zoom(zoom)
    manager.set_style("basic")
    manager.apply(qt_app)
    qt_app.processEvents()
    host = QWidget()
    host.resize(700, 500)
    host.show()
    qt_app.processEvents()
    card = PersistentNotification(host, "Titre", "Message")
    try:
        card.resize(420, 180)
        qt_app.processEvents()
        rect = card._card_rect()
        mid_y, mid_x = round(rect.center().y()), round(rect.center().x())
        basic = card.grab().toImage()
        manager.set_style("neumorphism")
        qt_app.processEvents()
        neu = card.grab().toImage()
        assert neu.size() == basic.size()
        # Face pleine sur les quatre bords, comme la carte Basic.
        for x, y in ((round(rect.left()) + 1, mid_y), (round(rect.right()) - 1, mid_y),
                     (mid_x, round(rect.top()) + 1), (mid_x, round(rect.bottom()) - 1)):
            assert basic.pixelColor(x, y).alpha() == 255, (x, y)
            assert neu.pixelColor(x, y).alpha() == 255, (x, y)
        # La double ombre reste peinte dans la marge PAD réservée autour de la carte.
        assert neu.pixelColor(round(rect.left()) - 4, mid_y).alpha() > 0
        title = card._title_label.geometry()
        assert title.left() >= round(rect.left()) + round(16 * zoom)
        assert title.top() >= round(rect.top()) + round(10 * zoom)
    finally:
        card.deleteLater()
        host.close()
        host.deleteLater()
        qt_app.processEvents()


# ── Aperçu ────────────────────────────────────────────────────────────────────
def test_appearance_preview_tracks_pending_style_and_keeps_state_tuple(manager, qt_app):
    manager.set_theme("dark")
    manager.apply(qt_app)
    preview = AppearancePreview()
    try:
        assert preview.style() == "neumorphism"
        assert preview.state() == (manager.appearance(), manager.zoom(), "papicons", "bar", False)
        preview.set_state("dark", 1.0, "papicons", "bar", False)
        assert preview.style() == "neumorphism"
        preview.set_state("dark", 1.0, "papicons", "bar", False, "boreale", "basic")
        assert preview.state() == ("dark", 1.0, "papicons", "bar", False)
        assert preview.kit() == "boreale"
        assert preview.style() == "basic"
        preview.set_state("dark", 1.0, "papicons", "bar", False, "boreale")
        assert preview.style() == "basic"                # style omis : conservé
        preview.set_state("dark", 1.0, "papicons", "bar", False, "boreale", "inconnu")
        assert preview.style() == "neumorphism"

        def render(style: str) -> QImage:
            preview.set_state("dark", 1.0, "papicons", "bar", False, "azimut", style)
            preview.resize(preview.sizeHint())
            image = QImage(preview.size(), QImage.Format.Format_ARGB32)
            image.fill(Qt.GlobalColor.transparent)
            preview.render(image)
            return image

        basic = render("basic")
        neu = render("neumorphism")
        assert not basic.isNull() and not neu.isNull()
        assert bytes(basic.constBits()) != bytes(neu.constBits())
    finally:
        preview.deleteLater()


# ── Sélecteurs dans les Préférences et l'accueil ──────────────────────────────
def test_preferences_page_style_selector_previews_saves_and_resets(manager, prefs, qt_app):
    manager.set_theme("light")
    manager.apply(qt_app)
    page = PreferencesPage()
    try:
        assert isinstance(page.style_combo, SegmentedControl)
        assert isinstance(page.theme_combo, SegmentedControl)
        assert isinstance(page.kit_combo, SegmentedControl)
        assert page.style_combo.count() == 2
        assert [page.style_combo.itemText(i) for i in range(2)] == ["Basic", "Neumorphism"]
        assert page.style_combo.findData("basic") == 0
        assert page.style_combo.findData("neumorphism") == 1
        assert page.style_combo.currentData() == "neumorphism"
        assert page.style_combo.accessibleName() == "Style"
        assert any(label.text() == "Style" for label in page.findChildren(QLabel))
        assert not page.save_button.isEnabled()
        assert page.appearance_preview.style() == "neumorphism"

        page.style_combo.setCurrentIndex(page.style_combo.findData("basic"))
        qt_app.processEvents()
        assert page.save_button.isEnabled()
        assert page.appearance_preview.style() == "basic"
        assert manager.style() == "neumorphism"            # pas appliqué avant Enregistrer

        page.reset()
        assert page.style_combo.currentData() == "neumorphism"
        assert page.appearance_preview.style() == "neumorphism"
        assert not page.save_button.isEnabled()

        page.style_combo.setCurrentIndex(page.style_combo.findData("basic"))
        page._save_clicked()
        assert manager.style() == "basic"
        assert prefs.get("style") == "basic"
        assert page.appearance_preview.style() == "basic"
        assert not page.save_button.isEnabled()
        assert "/* ══════════════════ Neumorphism ══════════════════ */" not in qt_app.styleSheet()

        manager.set_style("neumorphism")
        page.refresh()
        assert page.style_combo.currentData() == "neumorphism"
        assert page.appearance_preview.style() == "neumorphism"
        assert manager.style() == "neumorphism"
    finally:
        page.deleteLater()
        qt_app.processEvents()


def test_welcome_selector_applies_style_immediately_and_refreshes_preview(
        manager, prefs, qt_app):
    manager.set_theme("light")
    manager.apply(qt_app)
    specs = [_spec("convert", 0), _spec("rename", 1)]
    dlg = WelcomeDialog(prefs=prefs, specs=specs)
    try:
        dlg.show()
        qt_app.processEvents()
        dlg._go_to(1, animate=False)
        qt_app.processEvents()
        combo = dlg.style_combo
        assert isinstance(combo, SegmentedControl)
        assert isinstance(dlg.kit_combo, SegmentedControl)
        assert combo.count() == 2
        assert [combo.itemText(i) for i in range(2)] == ["Basic", "Neumorphism"]
        assert combo.currentData() == "neumorphism"
        assert combo.accessibleName() == "Style"
        assert dlg.style_label.text() == "Style"
        assert combo.geometry().right() <= dlg.theme_card.contentsRect().right()

        before = dlg.theme_preview.grab().toImage()
        QTest.mouseClick(combo, Qt.MouseButton.LeftButton,
                         pos=QPoint(round(combo._slot_width() * 0.5), combo.height() // 2))
        qt_app.processEvents()
        assert combo.currentData() == "basic"
        assert manager.style() == "basic"
        assert prefs.get("style") == "basic"
        assert not neumorphism.is_active()
        after = dlg.theme_preview.grab().toImage()
        assert before.size() == after.size()
        assert bytes(before.constBits()) != bytes(after.constBits())
    finally:
        dlg.close()
        dlg.deleteLater()
        qt_app.processEvents()
