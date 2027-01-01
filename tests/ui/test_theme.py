from __future__ import annotations

import os

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import re
from types import SimpleNamespace

import pytest
from PySide6.QtCore import QPoint, Qt
from PySide6.QtGui import QColor, QFont
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication, QLabel, QPushButton, QTabBar, QVBoxLayout, QWidget

from azimut.core import binaries, system_accessibility
from azimut.core.module_spec import ModuleSpec
from azimut.core.prefs import Preferences
from azimut.ui import app as app_module
from azimut.ui import theme as theme_module
from azimut.ui.theme import (
    MIN_POINT_SIZE, TOKEN_NAMES, ThemeManager, build_qss, calibrated_zoom, glass_style, hover_veil,
    palette, point_size_floor, scaled, token,
)


@pytest.fixture(scope="module")
def qt_app():
    return QApplication.instance() or QApplication([])


@pytest.fixture
def prefs(tmp_path):
    return Preferences(tmp_path / "prefs.json")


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


# ── Palette ──────────────────────────────────────────────────────────────────
@pytest.mark.parametrize("theme", ["dark", "light"])
def test_all_tokens_exist_in_both_themes(theme):
    pal = palette(theme)
    assert len(TOKEN_NAMES) == 33
    assert set(pal) == set(TOKEN_NAMES)
    for name in TOKEN_NAMES:
        assert re.fullmatch(r"#[0-9a-f]{6}", pal[name]), (theme, name)


def test_palette_values_match_spec():
    attendu = {
        "bg": ("#c5d0dc", "#0b131e"),
        "primary": ("#e34b00", "#e8590c"),
        "ok_bg": ("#aacdba", "#17382a"),
        "secondary_hover": ("#c7d4e1", "#24395a"),
        "danger": ("#c93b3b", "#c24141"),
        "surface_sunken": ("#e2e8f0", "#243449"),
    }
    for name, (clair, sombre) in attendu.items():
        assert palette("light")[name] == clair
        assert palette("dark")[name] == sombre


def test_orange_tokens_follow_the_theme_accent():
    """L'accent reprend l'orange de l'aiguille, adapté à chaque fond."""
    assert palette("light")["accent"] == "#e34b00"
    assert palette("dark")["accent"] == palette("dark")["focus"] == "#e8590c"
    assert palette("light")["accent_hover"] == "#c2410c"
    assert palette("dark")["accent_hover"] == "#f97316"
    for theme in ("light", "dark"):
        qss = build_qss(theme)
        for old in ("#a95a0b", "#eaa25c", "#8f4b08", "#f2b273", "#8a5109", "#e5ae6d",
                    "#f6ebdb", "#33291d", "#f3e7d8", "#33281d"):
            assert old not in qss


def test_sunken_surface_stays_visible_on_the_surface():
    """Pistes, gouttières et plaques d'aperçu gardent un fond perceptible.

    En thème sombre, ``surface_alt`` a exactement la couleur de la surface : un fond
    peint avec ce jeton disparaît dès qu'il est posé sur une carte.
    """
    for theme in ("dark", "light"):
        colours = palette(theme)
        assert colours["surface_sunken"] != colours["surface"], theme
        assert colours["surface_sunken"] != colours["bg"], theme
        # Les boutons haut/bas du sélecteur numérique portent ce fond, comme la barre
        # de progression : sur la surface, ``surface_alt`` s'y confondait en sombre.
        for selector in ("QSpinBox::up-button", "QSpinBox::down-button", "QProgressBar"):
            rule = re.search(re.escape(selector) + r"[^}]*\}", build_qss(theme))
            assert rule and colours["surface_sunken"] in rule.group(0), (theme, selector)


def _wcag(first: str, second: str) -> float:
    """Rapport de contraste WCAG, calculé ici pour ne pas tester le code avec lui-même."""
    def luminance(hexa: str) -> float:
        def channel(value: float) -> float:
            value = max(0.0, min(1.0, value))
            return value / 12.92 if value <= 0.03928 else ((value + 0.055) / 1.055) ** 2.4
        red, green, blue, _alpha = QColor(hexa).getRgbF()
        return 0.2126 * channel(red) + 0.7152 * channel(green) + 0.0722 * channel(blue)
    high, low = sorted((luminance(first), luminance(second)), reverse=True)
    return (high + 0.05) / (low + 0.05)


@pytest.mark.parametrize("theme", ["light", "dark"])
def test_filled_button_labels_meet_contrast(theme):
    """L'encre des boutons pleins est choisie sur le contraste réel de leur fond."""
    colours, glass = palette(theme), glass_style(theme)
    qss = build_qss(theme)
    for kind, base in (("primary", "action"), ("success", "success"),
                       ("danger", "danger"), ("pause", "pause"), ("accent", "accent")):
        rule = re.search(rf'QPushButton\[kind="{kind}"\] \{{[^}}]*\}}', qss)
        assert rule, (theme, kind)
        ink = re.search(r"; color: (#[0-9a-f]{6});", rule.group(0))
        assert ink, (theme, kind)
        fill = glass.get(base) or colours[base]
        assert _wcag(ink.group(1), fill) >= 4.5, (theme, kind)


def test_light_primary_button_keeps_its_orange_with_a_light_label():
    """L'orange d'action du thème clair reste tel quel ; c'est le libellé qui s'éclaire.

    Encre foncée sur cet orange assombri : 3,3:1, le bouton paraissait éteint.
    """
    def primary_rule(theme: str) -> str:
        return re.search(r'QPushButton\[kind="primary"\] \{[^}]*\}',
                         build_qss(theme)).group(0)

    light = primary_rule("light")
    assert glass_style("light")["action"] in light          # orange inchangé
    assert "color: #ffffff" in light
    assert "color: #10171a" in primary_rule("dark")         # orange vif : encre foncée


def test_palette_unknown_theme():
    with pytest.raises(ValueError):
        palette("sepia")
    with pytest.raises(ValueError):
        hover_veil("sepia")


def test_icon_theme_is_persisted_reloaded_and_normalized(manager, prefs):
    """Le choix est écrit, relu depuis le disque, et une valeur inconnue retombe sur Papicons."""
    assert manager.icon_theme() == "papicons"
    manager.set_icon_theme("animated")
    assert manager.icon_theme() == "animated"
    assert prefs.get("icon_theme") == "animated"

    reloaded = Preferences(prefs.path)
    assert reloaded.get("icon_theme") == "animated"
    assert ThemeManager(reloaded).icon_theme() == "animated"

    manager.set_icon_theme("solar")
    assert manager.icon_theme() == "solar"
    assert Preferences(prefs.path).get("icon_theme") == "solar"
    manager.set_icon_theme("vadivam")
    assert manager.icon_theme() == "vadivam"
    assert ThemeManager(Preferences(prefs.path)).icon_theme() == "vadivam"
    assert theme_module.normalize_icon_theme(" Solar ") == "solar"
    assert theme_module.normalize_icon_theme("VADIVAM") == "vadivam"

    manager.set_icon_theme("lucide")                  # ancienne clé du thème remplacé
    assert manager.icon_theme() == "animated"

    manager.set_icon_theme("nope")
    assert manager.icon_theme() == "papicons"
    assert Preferences(prefs.path).get("icon_theme") == "papicons"


def test_selection_style_is_persisted_reloaded_and_normalized(manager, prefs):
    """Le marquage de ligne est enregistré, relu et retombe sur la barre."""
    assert manager.selection_style() == "bar"
    got: list[str] = []
    manager.selection_style_changed.connect(got.append)
    manager.set_selection_style("outline")
    manager.set_selection_style("outline")                # sans effet : pas de second signal
    assert got == ["outline"]
    assert manager.selection_style() == "outline"
    assert prefs.get("selection_style") == "outline"

    reloaded = Preferences(prefs.path)
    assert ThemeManager(reloaded).selection_style() == "outline"

    manager.set_selection_style("nope")
    assert manager.selection_style() == "bar"
    assert Preferences(prefs.path).get("selection_style") == "bar"


def test_legacy_dedup_selection_key_is_migrated(qt_app, prefs):
    """La clé de travail de 0.2.3 est relue une fois, puis remplacée par « selection_style »."""
    prefs.set("dedup_selection_style", "outline")
    manager = ThemeManager(prefs)
    assert manager.selection_style() == "outline"
    manager.set_selection_style("bar")
    assert prefs.get("selection_style") == "bar"


def test_appearance_preview_scales_exactly_across_zoom_changes(manager):
    """L'aperçu suit la taille choisie, même quand elle diffère fortement de l'appliquée."""
    from azimut.ui.appearance_preview import AppearancePreview

    manager.set_zoom(1.5)
    preview = AppearancePreview()
    try:
        preview.set_state("dark", 0.8, "papicons", "bar")
        assert preview.height() == 152
        assert preview.sizeHint().width() == 336
    finally:
        preview.deleteLater()

    manager.set_zoom(0.8)
    preview = AppearancePreview()
    try:
        preview.set_state("dark", 1.5, "papicons", "bar")
        assert preview.height() == 285
        assert preview.sizeHint().width() == 630
    finally:
        preview.deleteLater()


def test_selection_preview_resizes_with_the_text_size(manager):
    """L'aperçu suit le zoom : sa hauteur fixe ne reste pas à la taille d'ouverture."""
    from azimut.ui.controls import SelectionPreview

    preview = SelectionPreview()
    try:
        assert preview.height() == scaled(88)
        manager.set_zoom(1.5)
        assert preview.height() == scaled(88) == 132
        assert preview.minimumWidth() == scaled(180)
        manager.set_zoom(1.0)
        assert preview.height() == scaled(88) == 88
    finally:
        preview.deleteLater()


def test_external_selection_change_is_followed(manager, prefs):
    """La préférence écrite ailleurs met l'aperçu et les vues à jour sans redémarrage."""
    got: list[str] = []
    manager.selection_style_changed.connect(got.append)
    prefs.set("selection_style", "outline")
    assert manager.selection_style() == "outline"
    assert got == ["outline"]


def test_data_table_gets_the_global_selection_marker(manager, qt_app):
    """Les tableaux suivent le marquage global, avec la barre ou le cadre orange."""
    from azimut.ui.widgets import Column, DataTable

    manager.apply(qt_app)
    manager.set_selection_style("outline")
    table = DataTable([Column("name", "Nom", width=200),
                       Column("size", "Taille", width=120)])
    table.data_model.set_rows([{"name": "a", "size": 1}, {"name": "b", "size": 2}])
    table.resize(600, 240)
    table.show()
    try:
        table.selectRow(0)
        qt_app.processEvents()
        image = table.viewport().grab().toImage()
        rect = table.visualRect(table.model().index(0, 0))
        accent = token("accent")
        assert _same_pixel(image, rect.center().x(), rect.top(), accent)
        assert _same_pixel(image, rect.center().x(), rect.bottom(), accent)
        assert _same_pixel(image, image.width() - 1, rect.center().y(), accent)
        assert not _same_pixel(image, 1, rect.center().y(), accent)

        manager.set_selection_style("bar")
        qt_app.processEvents()
        image = table.viewport().grab().toImage()
        assert _same_pixel(image, 1, rect.center().y(), accent)
        assert not _same_pixel(image, rect.center().x(), rect.top(), accent)

        table.clearSelection()
        qt_app.processEvents()
        image = table.viewport().grab().toImage()
        assert not _same_pixel(image, 1, rect.center().y(), accent)
    finally:
        manager.set_selection_style("bar")
        table.close()


def test_selected_table_row_keeps_semantic_colors(manager, qt_app):
    """Une ligne d'erreur sélectionnée garde son fond et son texte rouges."""
    from azimut.ui.widgets import Column, DataTable

    manager.apply(qt_app)
    table = DataTable([Column("name", "Nom", width=420)])
    table.data_model.set_rows([{"name": "Erreur", "_tag": "err", "_fg_name": "err_txt"},
                               {"name": "Normale"}])
    table.resize(520, 140)
    table.show()
    try:
        table.selectRow(0)
        qt_app.processEvents()
        image = table.viewport().grab().toImage()
        rect = table.visualRect(table.model().index(0, 0))
        assert _same_pixel(image, 320, rect.center().y(), token("err_bg"))
        wanted = QColor(token("err_txt"))
        red = 0
        for y in range(rect.top(), rect.bottom() + 1):
            for x in range(rect.left(), rect.right() + 1):
                pixel = image.pixelColor(x, y)
                if (abs(pixel.red() - wanted.red()) <= 18
                        and abs(pixel.green() - wanted.green()) <= 18
                        and abs(pixel.blue() - wanted.blue()) <= 18):
                    red += 1
        assert red > 10

        manager.set_theme("light")
        manager.apply(qt_app)
        qt_app.processEvents()
        image = table.viewport().grab().toImage()
        assert _same_pixel(image, 320, rect.center().y(), token("err_bg"))
        wanted = QColor(token("err_txt"))
        assert any(
            abs(image.pixelColor(x, y).red() - wanted.red()) <= 18
            and abs(image.pixelColor(x, y).green() - wanted.green()) <= 18
            and abs(image.pixelColor(x, y).blue() - wanted.blue()) <= 18
            for y in range(rect.top(), rect.bottom() + 1)
            for x in range(rect.left(), rect.right() + 1))
    finally:
        table.close()


@pytest.mark.parametrize("style", ["bar", "outline"])
def test_selected_table_row_keeps_its_alternate_background(manager, qt_app, style):
    """Une ligne sélectionnée garde sa bande alternée, en barre comme en encadré."""
    from azimut.ui import neumorphism as neu
    from azimut.ui.widgets import Column, DataTable

    manager.set_theme("light")
    manager.apply(qt_app)
    manager.set_selection_style(style)
    if neu.is_active():
        tok = neu.tokens()
        first, second = tok["neu_inset"], tok["neu_base"]
    else:
        first, second = token("surface"), token("surface_alt")
    table = DataTable([Column("name", "Nom", width=420)])
    table.data_model.set_rows([{"name": "a"}, {"name": "b"}, {"name": "c"}])
    table.resize(520, 160)
    table.show()
    try:
        for row, expected in ((0, first), (1, second)):
            table.selectRow(row)
            qt_app.processEvents()
            image = table.viewport().grab().toImage()
            selected = table.visualRect(table.model().index(row, 0))
            assert _same_pixel(image, 320, selected.center().y(), expected)
        QTest.mouseMove(table.viewport(), QPoint(320, selected.center().y()))
        qt_app.processEvents()
        image = table.viewport().grab().toImage()
        assert _same_pixel(image, 320, selected.center().y(), second)
    finally:
        manager.set_selection_style("bar")
        table.close()


@pytest.mark.parametrize("theme", ["light", "dark"])
def test_hovered_table_cell_keeps_its_row_colour(manager, qt_app, theme):
    """Le survol pose un voile translucide : la couleur verte, rouge ou ambre reste lisible."""
    from azimut.ui import neumorphism as neu
    from azimut.ui.widgets import Column, DataTable

    manager.set_theme(theme)
    manager.apply(qt_app)
    table = DataTable([Column("name", "Nom", width=420)])
    table.data_model.set_rows([{"name": "a"}, {"name": "b"}, {"name": "c", "_tag": "err"}])
    table.resize(520, 200)
    table.show()
    try:
        veil = hover_veil(theme)
        alpha = veil.alphaF()
        if neu.is_active():
            tok = neu.tokens()
            rows = ((0, tok["neu_inset"]), (1, tok["neu_base"]), (2, token("err_bg")))
        else:
            rows = ((0, token("surface")), (1, token("surface_alt")), (2, token("err_bg")))
        for row, base in rows:
            rect = table.visualRect(table.model().index(row, 0))
            x, y = 320, rect.center().y()
            QTest.mouseMove(table.viewport(), QPoint(5, table.viewport().height() - 2))
            qt_app.processEvents()
            QTest.mouseMove(table.viewport(), QPoint(x, y))
            qt_app.processEvents()
            image = table.viewport().grab().toImage()
            background = QColor(base)
            expected = QColor(
                round(veil.red() * alpha + background.red() * (1 - alpha)),
                round(veil.green() * alpha + background.green() * (1 - alpha)),
                round(veil.blue() * alpha + background.blue() * (1 - alpha)))
            assert _same_pixel(image, x, y, expected.name()), (row, base)
            assert not _same_pixel(image, x, y, token("secondary")), (row, base)
    finally:
        table.close()


def test_item_hover_uses_a_translucent_veil():
    """Le survol des tableaux et arbres est un voile, plus un aplat opaque qui blanchit la case."""
    for theme in ("light", "dark"):
        veil = hover_veil(theme)
        hexa = f"#{veil.alpha():02x}{veil.red():02x}{veil.green():02x}{veil.blue():02x}"
        assert ("QTableView::item:hover, QTreeView::item:hover, QListView::item:hover "
                f"{{ background-color: {hexa}; }}") in build_qss(theme)


def test_result_grid_headers_follow_the_dropdown_plate():
    """Les en-têtes des grilles de résultats se fondent dans la plaque, sans séparateurs."""
    for theme in ("light", "dark"):
        qss = build_qss(theme)
        rule = next(block for block in qss.split("}")
                    if "QTableView#DataTable QHeaderView::section" in block)
        for selector in ("QTableView#DataTable QHeaderView::section",
                         "QTreeView#DedupTree QHeaderView::section",
                         "QTreeView#ScopeTree QHeaderView::section"):
            assert selector in rule
        assert "background-color: transparent" in rule
        assert f"color: {palette(theme)['muted']}" in rule
        assert "border-right" not in rule
        assert "border-bottom: 1px solid" in rule
        # Le tableau peint sa propre pastille de survol sur la ligne.
        assert "QTableView#DataTable::item:hover { background-color: transparent; }" in qss


def test_tree_current_row_marker_handles_the_branch_column(manager, qt_app):
    """Un arbre indenté marque sa ligne courante même si x = 0 est la colonne des chevrons."""
    from PySide6.QtGui import QStandardItem, QStandardItemModel
    from PySide6.QtWidgets import QAbstractItemView, QTreeView

    from azimut.ui.selection import attach_row_marker, paint_row_markers

    class MarkedTree(QTreeView):
        def paintEvent(self, event) -> None:  # noqa: N802 - API Qt
            super().paintEvent(event)
            paint_row_markers(self, event)

    manager.apply(qt_app)
    view = MarkedTree()
    view.setSelectionMode(QAbstractItemView.SelectionMode.NoSelection)
    view.setIndentation(scaled(18))
    model = QStandardItemModel(view)
    model.appendRow(QStandardItem("Mère"))
    view.setModel(model)
    attach_row_marker(view, use_current=True)
    view.resize(420, 160)
    view.show()
    try:
        view.setCurrentIndex(model.index(0, 0))
        qt_app.processEvents()
        image = view.viewport().grab().toImage()
        rect = view.visualRect(model.index(0, 0))
        assert _same_pixel(image, 1, rect.center().y(), token("accent"))
    finally:
        view.close()


def _same_pixel(image, x: int, y: int, name: str, tolerance: int = 4) -> bool:
    if not (0 <= x < image.width() and 0 <= y < image.height()):
        return False
    pixel, wanted = image.pixelColor(x, y), QColor(name)
    return (abs(pixel.red() - wanted.red()) <= tolerance
            and abs(pixel.green() - wanted.green()) <= tolerance
            and abs(pixel.blue() - wanted.blue()) <= tolerance)


def test_brand_logo_has_a_variant_per_theme(qapp):
    """Le logo de l'interface change de tracés avec le thème, l'icône de fenêtre reste à part."""
    from azimut.ui import icons
    dark = icons.brand_pixmap("azimut_wordmark", 80, "dark")
    light = icons.brand_pixmap("azimut_wordmark", 80, "light")
    assert not dark.isNull() and not light.isNull()
    assert bytes(dark.toImage().constBits()) != bytes(light.toImage().constBits())
    assert not icons.brand_pixmap("azimut_wordmark", 80, "inconnu").isNull()
    assert not icons.app_icon().isNull()


# ── QSS ──────────────────────────────────────────────────────────────────────
def test_build_qss_contains_theme_background():
    dark, light = build_qss("dark"), build_qss("light")
    assert palette("dark")["bg"] in dark and palette("light")["bg"] not in dark
    assert palette("light")["bg"] in light and palette("dark")["bg"] not in light


def test_build_qss_covers_widgets_and_button_kinds():
    qss = build_qss("dark")
    for sel in ("QMainWindow", "QFrame#Card", "QGroupBox", "QLineEdit", "QComboBox", "QCheckBox", "QProgressBar",
                "QSpinBox::up-button", "QSpinBox::down-arrow",
                "QTableView", "QHeaderView", "QPlainTextEdit", "QScrollBar", "QToolBar", "QDockWidget",
                "QDockWidget#SideDock", "QWidget#SideDockTitleBar", "QLabel#SideDockTitle", "QTabWidget",
                "QTabBar", "QTabWidget#ToolsTabs::pane", "QTabWidget#ToolsTabs QTabBar::tab:selected",
                "QToolButton#TabCloseButton", "QMainWindow[embedded=\"true\"]",
                "QFrame#Card[embedded=\"true\"]", "QMenu", "QToolTip",
                "QPushButton#AtlasHeaderButton:focus", "QPushButton#SwapButton"):
        assert sel in qss, sel
    assert "QPushButton#SwapButton { padding: 0; }" in qss
    assert "border-radius: 8px" in qss               # conteneurs arrondis
    assert "border-radius: 6px" in qss               # boutons et champs
    for kind in ("primary", "success", "danger", "accent", "secondary", "ghost"):
        assert f'QPushButton[kind="{kind}"]' in qss
    assert "$" not in qss and "__KINDS__" not in qss
    assert "QTabWidget#ToolsTabs::pane { border: none; }" in qss
    # La carte « Dossiers à comparer » garde la surface commune aux autres cartes.
    assert 'QFrame#ContentCard[surface="page"]' not in qss


def test_build_qss_zoom_scales_paddings():
    assert build_qss("dark", 1.6) != build_qss("dark", 1.0)



def test_vertical_slider_fills_from_the_bottom():
    qss = build_qss("light")
    assert "QSlider::add-page:vertical" in qss
    assert "QSlider::sub-page:vertical { background-color: transparent" in qss


def test_horizontal_slider_fill_follows_reading_direction(manager, qt_app):
    """En RTL, la portion orange du curseur horizontal part de la droite."""
    from PySide6.QtCore import Qt
    from azimut.ui.widgets import SeekSlider

    qss = build_qss("light")
    assert 'QSlider[rtlFill="true"]::sub-page:horizontal' in qss
    assert 'QSlider[rtlFill="true"]::add-page:horizontal' in qss
    manager.set_theme("light")
    manager.set_style("basic")
    manager.apply(qt_app)
    slider = SeekSlider(Qt.Orientation.Horizontal)
    slider.setRange(0, 100)
    slider.setValue(25)
    slider.resize(220, 24)
    slider.show()
    slider.setLayoutDirection(Qt.LayoutDirection.LeftToRight)
    qt_app.processEvents()

    def orange_columns() -> list[int]:
        image = slider.grab().toImage()
        return [x for x in range(image.width()) for y in range(image.height())
                if (lambda c: c.red() > 180 and c.green() < 130 and c.blue() < 80)(
                    image.pixelColor(x, y))]

    left = orange_columns()
    assert left and max(left) < slider.width() // 2
    slider.setLayoutDirection(Qt.LayoutDirection.RightToLeft)
    qt_app.processEvents()
    right = orange_columns()
    assert right and min(right) > slider.width() // 2
    slider.close()


def test_appearance_preview_mirrors_its_mockup_in_rtl(manager, qt_app):
    """La maquette d'apparence bascule ses colonnes et sa sélection avec le sens de lecture."""
    from PySide6.QtCore import Qt
    from azimut.ui.appearance_preview import AppearancePreview

    manager.set_theme("light")
    manager.apply(qt_app)
    preview = AppearancePreview()
    preview.set_state("light", 1.0, manager.icon_theme(), "bar", False, preview.kit())
    preview.resize(420, 190)
    preview.show()
    qt_app.processEvents()

    def accent_xs() -> list[int]:
        image = preview.grab().toImage()
        return [x for x in range(image.width()) for y in range(image.height())
                if (lambda c: c.red() > 170 and c.red() - c.green() > 90 and c.red() - c.blue() > 120)(
                    image.pixelColor(x, y))]

    preview.setLayoutDirection(Qt.LayoutDirection.LeftToRight)
    qt_app.processEvents()
    left = accent_xs()
    assert left and sum(x < preview.width() // 2 for x in left) > sum(x > preview.width() // 2 for x in left)
    preview.setLayoutDirection(Qt.LayoutDirection.RightToLeft)
    qt_app.processEvents()
    right = accent_xs()
    assert right and sum(x > preview.width() // 2 for x in right) > sum(x < preview.width() // 2 for x in right)
    preview.close()


def test_page_nav_hover_darkens_in_light_theme_only():
    """Les boutons de page foncent au survol en clair ; le thème sombre garde son rendu."""
    def hover_fill(theme: str) -> str:
        rule = re.search(r"QPushButton#AtlasPageButton:hover \{([^}]*)\}", build_qss(theme))
        assert rule is not None, theme
        value = re.search(r"background-color: (#[0-9a-fA-F]{8})", rule.group(1))
        assert value is not None, rule.group(1)
        return value.group(1)

    light = QColor(hover_fill("light"))
    assert light.alpha() > 0
    assert light.lightness() < QColor(palette("light")["surface_alt"]).lightness()
    assert QColor(hover_fill("dark")).alpha() == 0


def test_focus_ring_is_reserved_for_keyboard_navigation():
    qss = build_qss("dark")
    for selector in ('QFrame#Card:focus[keyboardFocus="true"]',
                     'QFrame#DropZone:focus[keyboardFocus="true"]',
                     'QPushButton:focus[keyboardFocus="true"]'):
        assert selector in qss, selector
    # Un clic souris ne doit plus laisser de contour orange persistant.
    assert "\nQFrame#Card:focus {" not in qss
    assert "\nQPushButton:focus {" not in qss


@pytest.mark.parametrize("theme", ["light", "dark"])
def test_active_page_button_keeps_its_size_when_focused(manager, qt_app, theme):
    """Onglet actif (kind primary) : le focus clavier ne change ni sa taille ni sa marge."""
    manager.apply(qt_app)
    manager.set_theme(theme)
    host = QWidget()
    layout = QVBoxLayout(host)
    button = QPushButton("Outils")
    button.setObjectName("AtlasPageButton")
    button.setCheckable(True)
    button.setChecked(True)
    button.setProperty("kind", "primary")
    layout.addWidget(button)
    host.resize(220, 80)
    host.show()
    host.activateWindow()
    qt_app.processEvents()
    try:
        button.clearFocus()
        qt_app.processEvents()
        size_before, hint_before = button.size(), button.sizeHint()
        button.setFocus(Qt.FocusReason.TabFocusReason)
        qt_app.processEvents()
        assert button.hasFocus()
        assert button.property("keyboardFocus") is True
        assert button.sizeHint() == hint_before, theme
        assert button.size() == size_before, theme
    finally:
        button.clearFocus()
        host.close()
        host.deleteLater()
        qt_app.processEvents()


def _font_size(qss: str, selector: str) -> float:
    """Taille de police déclarée dans le bloc d'un sélecteur de la feuille."""
    for block in qss.split("}"):
        if selector in block:
            found = re.search(r"font-size: ([\d.]+)pt", block)
            if found:
                return float(found.group(1))
    raise AssertionError(f"aucune taille de police pour {selector}")


def test_titles_and_captions_share_one_scale():
    """Nom du module, panneau latéral, boîte de dialogue et libellés : un seul corps."""
    qss = build_qss("dark", 1.0)
    body = 13.0
    assert _font_size(qss, "QLabel#ModuleName") == pytest.approx(body * 1.2)
    assert _font_size(qss, "QLabel#DialogTitle") == pytest.approx(body * 1.2)
    assert _font_size(qss, "QLabel#SideDockTitle") == body      # rang du corps, pas au-dessus
    assert _font_size(qss, "QLabel#StatusChip") == pytest.approx(body * 0.8)
    # Le zoom multiplie toute l'échelle sans changer les rapports.
    zoomed = build_qss("dark", 1.6)
    assert _font_size(zoomed, "QLabel#ModuleName") == pytest.approx(25.0)
    assert _font_size(zoomed, "QLabel#SideDockTitle") == pytest.approx(20.8)


def test_type_hierarchy_is_the_same_for_a_nine_or_a_thirteen_point_system():
    """Windows (9 pt) et macOS (13 pt) doivent produire la même hiérarchie relative."""
    for base in (9.0, 13.0):
        qss = build_qss("dark", 0.85, base_point_size=base)
        module = _font_size(qss, "QLabel#ModuleName")
        side = _font_size(qss, "QLabel#SideDockTitle")
        dialog = _font_size(qss, "QLabel#DialogTitle")
        caption = _font_size(qss, "QLabel#StatusChip")
        assert caption <= side < module <= dialog, base
        assert module == dialog, base


def test_reduce_transparency_makes_glass_opaque():
    assert glass_style("dark")["glass_panel"] == "#f2132338"
    opaque = glass_style("dark", reduce_transparency=True)
    assert opaque["glass_panel"] == "#ff132338"
    assert opaque["glass_shine"] == "#00FFFFFF"


def test_tool_cards_have_a_translucent_veil_in_both_themes():
    """Les cartes d'outils laissent passer l'aurore, sans devenir illisibles."""
    for theme in ("light", "dark"):
        veil = QColor(glass_style(theme)["glass_card"])
        panel = QColor(glass_style(theme)["glass_panel"])
        assert 140 <= veil.alpha() < panel.alpha() < 255
        opaque = QColor(glass_style(theme, reduce_transparency=True)["glass_card"])
        assert opaque.alpha() == 255
    qss = build_qss("dark")
    assert 'QFrame#ContentCard[glass="true"] { background: transparent' in qss


def test_regular_cards_keep_their_opaque_surface():
    """Le verre ne fuit pas vers les tableaux et formulaires qui utilisent aussi Card."""
    qss = build_qss("light")
    assert 'QFrame#ContentCard { background-color: $surface;' not in qss
    assert f'QFrame#ContentCard {{ background-color: {palette("light")["surface"]};' in qss


def test_high_contrast_uses_stronger_border():
    assert palette("light")["border"] == "#9fb3c6"
    assert palette("light", high_contrast=True)["border"] == "#64748b"
    assert "#64748b" in build_qss("light", high_contrast=True)


def test_borders_and_selection_marker_meet_non_text_contrast(manager):
    """En contraste élevé, les kits gardent un liseré perceptible ; la marque de sélection reste lisible."""
    from azimut.core.prefs import KITS
    from azimut.ui.theme import selection_color
    for kit in KITS:
        for theme in ("light", "dark"):
            pal = palette(theme, high_contrast=True, kit=kit)
            for background in ("surface", "bg", "surface_sunken"):
                assert _wcag(pal["border"], pal[background]) >= 3.0, (kit, theme, background)
    for kit in KITS:
        for theme in ("light", "dark"):
            manager.set_theme(theme)
            manager.set_kit(kit)
            for background in ("surface", "ok_bg", "warn_bg", "err_bg", "info_bg", "accent_bg"):
                color = palette(theme, kit=kit)[background]
                marker = selection_color(color)
                assert _wcag(marker, color) >= 3.0, (kit, theme, background)


def test_light_theme_separates_page_and_cards():
    """La page claire descend, les surfaces montent : les cartes se détachent."""
    light = palette("light")
    assert light["bg"] == "#c5d0dc"
    assert light["surface"] == "#f1f5f9"
    assert light["surface_alt"] == "#e2e8f0"
    veil = QColor(glass_style("light")["glass_card"])
    assert veil.alpha() >= 220


def test_dedup_tree_keeps_its_action_color_under_selection():
    """Dedup marque la ligne choisie d'une barre orange, sans fond orange."""
    for theme in ("light", "dark"):
        qss = build_qss(theme)
        assert "QTreeView#DedupTree { selection-background-color: transparent;" in qss
        assert ("QTreeView#DedupTree::item:selected, QTreeView#DedupTree::item:hover "
                "{ background: transparent; }") in qss


def test_all_item_views_share_the_global_selection_marker():
    """Tableaux, arbres et listes n'ont plus de fond orange : la marque est peinte par la vue."""
    for theme in ("light", "dark"):
        qss = build_qss(theme)
        assert "selection-background-color: transparent; selection-color:" in qss
        assert ("QTableView::item:selected, QTreeView::item:selected, QListView::item:selected "
                "{ background-color: transparent; }") in qss
        # Les listes déroulantes restent des contrôles à fond orange.
        assert "QComboBox QAbstractItemView::item:selected { background-color:" in qss


def test_scope_type_tree_keeps_its_row_color_on_hover():
    """Le survol générique des arbres ne doit pas repeindre une ligne d'erreur."""
    for theme in ("light", "dark"):
        qss = build_qss(theme)
        assert "QTreeView#ScopeKindTree::item { background: transparent; }" in qss
        assert "QTreeView#ScopeKindTree::item:selected, QTreeView#ScopeKindTree::item:hover { background: transparent; }" in qss


def test_light_theme_puts_orange_on_active_tab():
    """L'onglet actif n'est coloré qu'en clair ; le sombre garde son onglet neutre."""
    light = build_qss("light")
    assert "QPushButton#AtlasPageButton:checked:enabled { color: #b8400a; }" in light
    assert "QPushButton#AtlasPageButton:checked:enabled:hover { color: #b8400a; }" in light
    dark = build_qss("dark")
    assert "QPushButton#AtlasPageButton:checked:enabled { color:" not in dark


@pytest.mark.parametrize("theme", ["light", "dark"])
@pytest.mark.parametrize("kit", ["azimut", "dune", "boreale", "graphite", "amethyste"])
def test_card_ctas_use_kit_accent_in_both_themes(theme, kit):
    """Les boutons « Ouvrir » des cartes en verre portent l'accent du kit en clair et en sombre."""
    qss = build_qss(theme, kit=kit)
    colours = palette(theme, kit=kit)
    values = []
    for state in ("", ":hover"):
        rule = re.search(rf'QFrame#ContentCard\[glass="true"\] QPushButton:enabled{state} '
                         r'\{ color: (#[0-9a-f]{6}); \}', qss)
        assert rule is not None, (theme, kit, state)
        values.append(rule.group(1))
    assert values[0] == values[1]
    assert _wcag(values[0], colours["surface"]) >= 4.5, (theme, kit)
    assert _wcag(values[0], colours["secondary"]) >= 4.5, (theme, kit)


@pytest.mark.parametrize("theme", ["light", "dark"])
def test_card_cta_render_is_accented_when_enabled_and_muted_when_disabled(manager, qt_app, theme):
    """Rendu réel : « Ouvrir » prend l'accent du thème, puis l'encre atténuée si désactivé."""
    from azimut.ui.widgets import Card

    manager.apply(qt_app)
    manager.set_theme(theme)
    host = QWidget()
    layout = QVBoxLayout(host)
    card = Card(glass=True)
    button = QPushButton("Ouvrir")
    button.setProperty("kind", "ghost")
    card.body_layout.addWidget(button)
    layout.addWidget(card)
    host.resize(220, 140)
    host.show()
    try:
        qt_app.processEvents()
        QTest.qWait(50)
        rules = re.findall(r'QFrame#ContentCard\[glass="true"\] QPushButton:enabled '
                           r'\{ color: (#[0-9a-f]{6}); \}',
                           build_qss(theme, style=manager.style()))
        assert rules
        accent = QColor(rules[-1])
        muted = QColor(palette(theme)["muted"])

        def near_pixels(colour: QColor) -> int:
            image = button.grab().toImage()
            total = 0
            for y in range(image.height()):
                for x in range(image.width()):
                    pixel = image.pixelColor(x, y)
                    if pixel.alpha() > 100 and (
                            abs(pixel.red() - colour.red())
                            + abs(pixel.green() - colour.green())
                            + abs(pixel.blue() - colour.blue()) < 60):
                        total += 1
            return total

        assert near_pixels(accent) > 0
        assert near_pixels(muted) == 0
        button.setEnabled(False)
        qt_app.processEvents()
        QTest.qWait(30)
        assert near_pixels(accent) == 0
        assert near_pixels(muted) > 0
    finally:
        host.close()
        host.deleteLater()
        qt_app.processEvents()


# ── ThemeManager ─────────────────────────────────────────────────────────────
def test_defaults(manager):
    assert manager.appearance() == "system"
    assert manager.theme() == "dark"                  # offscreen : schéma inconnu, repli sombre
    assert manager.zoom() == 1.0
    assert manager.selection_style() == "bar"


def test_system_appearance_uses_the_detected_scheme(qt_app, prefs, monkeypatch):
    monkeypatch.setattr(system_accessibility, "color_scheme", lambda: "light")
    tm = ThemeManager(prefs)
    assert tm.appearance() == "system" and tm.theme() == "light"


def test_appearance_preview_paints_the_pending_system_theme(qt_app, prefs, monkeypatch):
    """L'aperçu lui-même peint le thème du bureau quand « Système » est choisi."""
    from azimut.ui.appearance_preview import AppearancePreview
    from azimut.ui.theme import palette

    prefs.set("theme", "dark")
    monkeypatch.setattr(system_accessibility, "color_scheme", lambda: "light")
    monkeypatch.setattr(ThemeManager, "_instance", ThemeManager(prefs))
    preview = AppearancePreview()
    try:
        preview.resize(420, 190)
        preview.set_state("system", 1.0, "papicons", "bar", False, "azimut", "basic")
        preview.show()
        qt_app.processEvents()
        image = preview.grab().toImage()
        assert _same_pixel(image, 6, 6, palette("light")["bg"])
        assert not _same_pixel(image, 6, 6, palette("dark")["bg"])
    finally:
        preview.close()
        preview.deleteLater()


def test_resolved_theme_previews_system_without_applying(qt_app, prefs, monkeypatch):
    """Un aperçu de « Système » suit le bureau, même si le thème appliqué est explicite."""
    prefs.set("theme", "dark")
    monkeypatch.setattr(system_accessibility, "color_scheme", lambda: "light")
    tm = ThemeManager(prefs)
    assert tm.appearance() == "dark" and tm.theme() == "dark"
    assert tm.resolved_theme("system") == "light"
    assert tm.resolved_theme("dark") == "dark"
    assert tm.theme() == "dark"                    # la résolution n'applique rien


def test_stored_theme_is_restored_at_launch(qt_app, prefs, monkeypatch):
    """Préférence « dark » sur le disque : le lancement la reprend, sans suivre le schéma détecté."""
    prefs.set("theme", "dark")
    monkeypatch.setattr(system_accessibility, "color_scheme", lambda: "light")

    manager = ThemeManager(prefs)

    assert manager.appearance() == "dark"
    assert manager.theme() == "dark"


def test_unknown_stored_theme_falls_back_to_system(qt_app, prefs, monkeypatch):
    """Une valeur illisible ne fige pas l'application sur un thème arbitraire."""
    prefs.set("theme", "sepia")
    monkeypatch.setattr(system_accessibility, "color_scheme", lambda: "light")

    assert ThemeManager(prefs).appearance() == "system"


def test_linux_color_scheme_reads_gnome_then_kde(monkeypatch):
    values = {"color-scheme": "prefer-light", "gtk-theme": "Adwaita"}
    monkeypatch.setattr(system_accessibility, "_gsettings_text",
                        lambda schema, key: values.get(key))
    monkeypatch.setattr(system_accessibility, "_kde_color_scheme", lambda: "dark")
    monkeypatch.setenv("XDG_CURRENT_DESKTOP", "GNOME")
    assert system_accessibility._linux_color_scheme() == "light"
    values["color-scheme"] = "prefer-dark"
    assert system_accessibility._linux_color_scheme() == "dark"
    values["color-scheme"] = "default"
    values["gtk-theme"] = "Adwaita"
    assert system_accessibility._linux_color_scheme() == "light"     # thème GTK clair
    monkeypatch.setenv("XDG_CURRENT_DESKTOP", "KDE")
    assert system_accessibility._linux_color_scheme() == "dark"


def test_token_follows_current_theme(manager):
    assert token("bg") == "#0b131e"
    manager.set_theme("light")
    assert token("bg") == "#c5d0dc"
    with pytest.raises(KeyError):
        token("inexistant")


def test_set_theme_is_persisted(manager, prefs):
    """Sombre/Clair est enregistré et repris au lancement suivant, comme la langue."""
    got: list[str] = []
    manager.changed.connect(got.append)
    manager.set_theme("light")
    manager.set_theme("light")                    # sans effet : pas de second signal
    assert got == ["light"]
    assert manager.appearance() == "light" and manager.theme() == "light"
    assert prefs.get("theme") == "light"
    assert ThemeManager(Preferences(prefs.path)).appearance() == "light"


def test_toggle_is_persisted(manager, prefs):
    manager.toggle()
    assert prefs.get("theme") == "light"


def test_toggle(manager):
    manager.toggle()
    assert manager.theme() == "light"
    manager.toggle()
    assert manager.theme() == "dark"


def test_invalid_theme_rejected(manager):
    with pytest.raises(ValueError):
        manager.set_theme("sepia")
    assert manager.theme() == "dark"


def test_set_zoom_is_clamped(manager, prefs):
    manager.set_zoom(3.0)
    assert manager.zoom() == 1.6
    assert prefs.get("zoom") == 1.6
    manager.set_zoom(0.1)
    assert manager.zoom() == 0.8


def test_apply_sets_the_font_before_and_after_the_stylesheet(manager, qt_app, monkeypatch):
    """La police encadre la feuille de style : avant, puis de nouveau après.

    Avant, parce que la feuille de style re-polit les widgets et fige leur police :
    appliquée avant la nouvelle police, elle leur laissait le zoom précédent (consigne des
    outils, boutons « Ouvrir », onglets).

    Après aussi, parce qu'elle fait repartir de la police *par défaut* les widgets créés
    ensuite : une fenêtre construite après l'application affichait presque tout son texte
    à 100 % (13 pt sous macOS) alors que le zoom valait 80 % (AZ-C12).
    """
    order: list[str] = []
    real_font, real_sheet = qt_app.setFont, qt_app.setStyleSheet
    monkeypatch.setattr(qt_app, "setFont", lambda f: (order.append("font"), real_font(f))[1])
    monkeypatch.setattr(qt_app, "setStyleSheet", lambda s: (order.append("sheet"), real_sheet(s))[1])

    manager.set_zoom(1.25)                            # sans application encore : rien n'est posé
    manager.apply(qt_app)

    assert order == ["font", "sheet", "font"], order
    assert qt_app.font().pointSizeF() == pytest.approx(manager.base_point_size() * 1.25, abs=0.01)


def test_apply_requests_no_hinting_on_windows(manager, qt_app, monkeypatch):
    """La feuille complète ne perd pas la préférence sans hinting sous Windows."""
    monkeypatch.setattr("azimut.ui.fonts._IS_WINDOWS", True)
    manager.apply(qt_app)
    assert qt_app.font().hintingPreference() == QFont.HintingPreference.PreferNoHinting
    label = QLabel("Titre")
    label.setProperty("role", "title")
    label.show()
    try:
        qt_app.processEvents()
        assert int(label.font().weight()) == 600
        assert label.font().hintingPreference() == QFont.HintingPreference.PreferNoHinting
        assert label.font().families()[0] == "Azimut Sans"
    finally:
        label.close()
        label.deleteLater()
        qt_app.processEvents()


def test_widget_created_after_apply_follows_the_zoom(manager, qt_app):
    """Une fenêtre construite après l'application garde le zoom, pas la taille système.

    Mesuré au relancement à 80 % : la consigne des outils, les descriptions des cartes et
    le sous-titre de l'en-tête restaient à 13 pt (100 %) alors que la police applicative
    valait 10,4 pt (AZ-C12).
    """
    manager.set_zoom(0.8)
    manager.apply(qt_app)
    host = QWidget()
    layout = QVBoxLayout(host)
    label = QLabel("Ouvrez un module, ou déposez-y des fichiers ou des dossiers.")
    layout.addWidget(label)
    host.show()
    from azimut.ui.theme import point_size_floor

    base = manager.base_point_size()
    expected = max(point_size_floor(base), base * 0.8)      # même plancher que apply()
    assert label.font().pointSizeF() == pytest.approx(expected, abs=0.01)
    host.close()


def test_zoom_change_updates_labels_buttons_and_tabs_immediately(manager, qt_app):
    """Un seul changement de zoom suffit pour tous les textes de la fenêtre.

    Reproduit les éléments défectueux d'Atlas : consigne (« Ouvrez un module… »),
    boutons de carte (« Ouvrir ») et onglets. Aucun ne doit rester au zoom précédent.
    """
    manager.apply(qt_app)
    host = QWidget()
    layout = QVBoxLayout(host)
    label = QLabel("Ouvrez un module, ou déposez-y des fichiers ou des dossiers.")
    button = QPushButton("Ouvrir")
    tabs = QTabBar()
    tabs.addTab("Tous les outils")
    for widget in (label, button, tabs):
        layout.addWidget(widget)
    host.show()

    try:
        manager.set_zoom(0.8)
        qt_app.processEvents()
        base = manager.base_point_size()
        expected = max(point_size_floor(base), base * 0.8)
        assert [w.font().pointSizeF() for w in (label, button, tabs)] == pytest.approx(
            [expected, expected, expected], abs=0.01)

        manager.set_zoom(1.5)
        qt_app.processEvents()
        expected = base * 1.5
        assert [w.font().pointSizeF() for w in (label, button, tabs)] == pytest.approx(
            [expected, expected, expected], abs=0.01)

        manager.set_zoom(1.0)
        qt_app.processEvents()
        expected = base
        assert [w.font().pointSizeF() for w in (label, button, tabs)] == pytest.approx(
            [expected, expected, expected], abs=0.01)
    finally:
        # Cette fenêtre factice ne doit pas rester au-dessus des tests suivants :
        # elle intercepterait leurs déplacements de souris.
        host.close()
        host.deleteLater()
        qt_app.processEvents()


def test_calibrated_zoom_targets_a_body_of_about_two_millimetres():
    """Le zoom initial vise 2,3 mm de corps, d'après la densité logique de l'écran."""
    # 13" en 1440 × 900 : 128 ppi logiques, 13 px = 2,58 mm → demande 0,89 → cran 0,9.
    assert calibrated_zoom(13.0, 72.0, 127.9) == pytest.approx(0.9)
    # 27" 4K à 200 % : 82 ppi logiques, 13 px = 4,03 mm → demande 0,57 → borné à 0,85.
    assert calibrated_zoom(13.0, 72.0, 82.0) == pytest.approx(0.85)
    # Écran très dense : 13 px = 1,65 mm → demande 1,39 → borné à 1,25.
    assert calibrated_zoom(13.0, 72.0, 200.0) == pytest.approx(1.25)
    # Windows 15,6" à 125 % : 9 pt à 120 dpi = 15 px, 113 ppi → 3,36 mm → borné à 0,85.
    assert calibrated_zoom(9.0, 120.0, 113.5) == pytest.approx(0.85)
    # Entrées inexploitables : repli neutre.
    assert calibrated_zoom(0.0, 96.0, 100.0) == pytest.approx(1.0)


def test_first_launch_calibrates_once_then_keeps_the_saved_zoom(manager, prefs, monkeypatch):
    """Le calibrage n'a lieu qu'au premier lancement : la préférence fige le résultat."""
    monkeypatch.setattr(theme_module, "_screen_density", lambda *_args: 127.9)
    monkeypatch.setattr(theme_module, "calibrated_zoom", lambda *args, **kwargs: 1.1)
    first = ThemeManager(prefs)
    assert first.zoom() == pytest.approx(1.1)
    assert prefs.get("zoom") == pytest.approx(1.1)      # enregistré une fois pour toutes

    # L'écran change : la préférence enregistrée l'emporte, rien n'est recalculé.
    monkeypatch.setattr(theme_module, "_screen_density", lambda *_args: 60.0)
    monkeypatch.setattr(theme_module, "calibrated_zoom", lambda *args, **kwargs: 0.85)
    second = ThemeManager(prefs)
    assert second.zoom() == pytest.approx(1.1)
    assert prefs.get("zoom") == pytest.approx(1.1)


def test_no_calibration_when_the_screen_is_not_measurable(manager, prefs, monkeypatch):
    """Hors écran, ou taille physique inconnue : on ne fige aucun zoom."""
    monkeypatch.setattr(theme_module, "_screen_density", lambda *_args: None)
    tm = ThemeManager(prefs)
    assert tm.zoom() == pytest.approx(1.0)
    assert not prefs.contains("zoom")        # le prochain lancement sur un vrai écran calibrera


class _FakeScreen:
    """Écran factice : nom, facteur d'échelle et DPI logique suffisent à la mémorisation."""

    def __init__(self, name: str, dpr: float, dpi: float = 96.0) -> None:
        self._name, self._dpr, self._dpi = name, dpr, dpi

    def name(self) -> str:
        return self._name

    def devicePixelRatio(self) -> float:  # noqa: N802 - API Qt
        return self._dpr

    def logicalDotsPerInch(self) -> float:  # noqa: N802 - API Qt
        return self._dpi


def test_screen_key_keeps_the_scale_factor_apart():
    """Nom + facteur d'échelle : un même écran à 100 % et à 200 % a deux réglages."""
    assert theme_module.screen_key(_FakeScreen("Écran", 1.0)) == "Écran|1.00"
    assert (theme_module.screen_key(_FakeScreen("Écran", 2.0))
            != theme_module.screen_key(_FakeScreen("Écran", 1.0)))


def test_zoom_is_remembered_per_screen(manager, prefs, monkeypatch):
    """Chaque écran garde son zoom : passer de l'un à l'autre le retrouve tel quel."""
    monkeypatch.setattr(theme_module, "_screen_density", lambda *_args: None)
    portable, externe = _FakeScreen("Portable", 2.0), _FakeScreen("Externe", 1.0)
    tm = ThemeManager(prefs)

    tm.activate_screen(portable)
    tm.set_zoom(1.1)
    assert tm.zoom() == pytest.approx(1.1)

    tm.activate_screen(externe)              # jamais vu : repli 100 %, rien de mémorisé
    assert tm.zoom() == pytest.approx(1.0)
    tm.set_zoom(1.25)                        # réglage propre au second écran

    tm.activate_screen(portable)             # retour au portable : son réglage revient
    assert tm.zoom() == pytest.approx(1.1)
    tm.activate_screen(externe)
    assert tm.zoom() == pytest.approx(1.25)

    saved = prefs.get("zoom_by_screen")
    assert set(saved) == {"Portable|2.00", "Externe|1.00"}
    assert saved["Portable|2.00"] == pytest.approx(1.1)
    assert saved["Externe|1.00"] == pytest.approx(1.25)


def test_legacy_global_zoom_becomes_the_current_screen_value(manager, prefs, monkeypatch):
    """L'ancienne préférence unique est reprise une fois, pour l'écran du lancement."""
    monkeypatch.setattr(theme_module, "_screen_density", lambda *_args: None)
    prefs.set("zoom", 0.85)
    tm = ThemeManager(prefs)
    assert tm.zoom() == pytest.approx(0.85)
    assert prefs.get("zoom_by_screen") == {"écran|1.00": 0.85}


def test_apply_uses_the_embedded_noto_sans_and_keeps_the_system_point_size(manager, qt_app):
    """Toute l'interface passe sur Azimut Sans embarquée, sans changer la taille système."""
    system_size = qt_app.font().pointSizeF()
    manager.apply(qt_app)
    assert qt_app.font().family() == "Azimut Sans"
    assert "Azimut Sans Arabic" in qt_app.font().families()
    assert qt_app.font().pointSizeF() == pytest.approx(max(MIN_POINT_SIZE, system_size))


def test_apply_falls_back_to_the_system_font_when_bundled_fonts_are_missing(manager, qt_app, monkeypatch):
    """Sans fichiers embarqués, le thème s'applique quand même avec la police système."""
    from azimut.ui import fonts as fonts_module

    system_family = qt_app.font().family()
    fallback = fonts_module._LoadedFonts(None, None, None, ())
    with monkeypatch.context() as patch:
        patch.setattr(fonts_module, "_loaded", lambda: fallback)
        manager._base_font = None
        manager.apply(qt_app)
        assert qt_app.font().family() == system_family
        assert qt_app.font().pointSizeF() > 0


def test_apply_installs_stylesheet_and_zoom_changes_font(manager, qt_app):
    # La taille du système est reprise telle quelle : le plancher ne la relève plus à 10 pt.
    base = max(MIN_POINT_SIZE, qt_app.font().pointSizeF())
    manager.apply(qt_app)
    assert palette("dark")["bg"] in qt_app.styleSheet()
    assert qt_app.font().pointSizeF() == pytest.approx(base)
    assert manager.base_point_size() == pytest.approx(base)
    manager.set_zoom(1.5)
    assert qt_app.font().pointSizeF() == pytest.approx(max(point_size_floor(base), base * 1.5))
    manager.set_theme("light")
    assert palette("light")["bg"] in qt_app.styleSheet()


def test_zoom_below_100_really_shrinks_a_nine_point_system_font(manager, qt_app):
    """Sur un système à 9 pt (Windows), 90 % et 80 % doivent vraiment réduire le texte.

    Le plancher fixe de 10 pt renvoyait 10 pt à 100 %, 90 % et 80 % : le zoom ne changeait
    plus que les marges, et l'interface restait « grosse » en se tassant.
    """
    base = QFont(qt_app.font())
    base.setPointSizeF(9.0)
    manager._base_font = base                    # simule une police système de 9 pt
    manager.apply(qt_app)
    assert qt_app.font().pointSizeF() == pytest.approx(9.0)
    manager.set_zoom(0.9)
    assert qt_app.font().pointSizeF() == pytest.approx(8.1)
    manager.set_zoom(0.8)
    assert qt_app.font().pointSizeF() == pytest.approx(MIN_POINT_SIZE)


def test_external_zoom_change_is_followed(manager, prefs):
    """Le zoom est une préférence suivie : l'écrire ailleurs s'applique aussitôt."""
    got: list[str] = []
    manager.changed.connect(got.append)
    prefs.set("zoom", 1.25)
    assert manager.zoom() == 1.25
    assert got == ["dark"]


def test_external_theme_change_is_followed(manager, prefs):
    """L'apparence aussi : préférences et fenêtres restent sur le même thème."""
    got: list[str] = []
    manager.changed.connect(got.append)
    prefs.set("theme", "light")
    assert manager.appearance() == "light" and manager.theme() == "light"
    assert got == ["light"]


def test_system_accessibility_values_are_used_when_prefs_are_unset(qt_app, prefs, monkeypatch):
    monkeypatch.setattr(system_accessibility, "reduce_motion", lambda: True)
    monkeypatch.setattr(system_accessibility, "reduce_transparency", lambda: True)
    monkeypatch.setattr(system_accessibility, "high_contrast", lambda: True)
    manager = ThemeManager(prefs)
    assert manager.reduce_motion() and manager.reduce_transparency() and manager.high_contrast()
    assert not prefs.contains("reduce_motion")            # rien n'est figé sans action de l'utilisateur


def test_refresh_accessibility_follows_system_until_an_explicit_choice(qt_app, prefs, monkeypatch):
    system = {"motion": False, "transparency": False, "contrast": False}
    monkeypatch.setattr(system_accessibility, "reduce_motion", lambda: system["motion"])
    monkeypatch.setattr(system_accessibility, "reduce_transparency", lambda: system["transparency"])
    monkeypatch.setattr(system_accessibility, "high_contrast", lambda: system["contrast"])
    manager = ThemeManager(prefs)
    assert not manager.reduce_motion()
    system.update(motion=True, transparency=True, contrast=True)
    manager.refresh_accessibility(force=True)
    assert manager.reduce_motion() and manager.reduce_transparency() and manager.high_contrast()
    manager.set_reduce_motion(False)                         # choix explicite
    system["motion"] = True
    manager.refresh_accessibility(force=True)
    assert not manager.reduce_motion()                       # le choix explicite reste
    assert manager.reduce_transparency() and manager.high_contrast()


def test_explicit_accessibility_preferences_win_over_system(qt_app, prefs, monkeypatch):
    prefs.set("reduce_motion", False)
    prefs.set("reduce_transparency", False)
    prefs.set("high_contrast", False)
    monkeypatch.setattr(system_accessibility, "reduce_motion", lambda: True)
    monkeypatch.setattr(system_accessibility, "reduce_transparency", lambda: True)
    monkeypatch.setattr(system_accessibility, "high_contrast", lambda: True)
    manager = ThemeManager(prefs)
    assert not manager.reduce_motion()
    assert not manager.reduce_transparency()
    assert not manager.high_contrast()


@pytest.mark.parametrize(("raw", "expected"), [
    ("true", True), ("false", False), ("'true'", True), ("0", False),
    ("1", True), (1, True), (0, False), (True, True), (None, None), ("bruit", None),
])
def test_system_accessibility_bool_parser(raw, expected):
    assert system_accessibility._parse_bool(raw) is expected


def test_accessibility_flags_are_persisted_and_announced(manager, prefs):
    got: list[int] = []
    manager.accessibility_changed.connect(lambda: got.append(1))
    manager.set_reduce_transparency(True)
    manager.set_high_contrast(True)
    manager.set_reduce_motion(True)
    assert prefs.get("reduce_transparency") is True
    assert prefs.get("high_contrast") is True
    assert prefs.get("reduce_motion") is True
    assert got == [1, 1, 1]
    assert manager.reduce_transparency() and manager.high_contrast() and manager.reduce_motion()


def test_corrupt_preferences_fall_back_to_defaults(qt_app, tmp_path, monkeypatch):
    monkeypatch.setattr(system_accessibility, "color_scheme", lambda: None)
    prefs = Preferences(tmp_path / "p.json")
    prefs.set("zoom", "abc")
    prefs.set("language", "zz")
    tm = ThemeManager(prefs)
    assert tm.appearance() == "system" and tm.theme() == "dark" and tm.zoom() == 1.0


# ── app ──────────────────────────────────────────────────────────────────────
def test_create_app_is_idempotent(qt_app, manager, monkeypatch):
    calls = {"log": 0, "refresh": 0}
    monkeypatch.setattr(app_module, "setup_logging", lambda *a, **k: calls.__setitem__("log", calls["log"] + 1))
    monkeypatch.setattr(binaries, "refresh", lambda *a, **k: calls.__setitem__("refresh", calls["refresh"] + 1) or {})
    qt_app.setProperty("azimut.ready", False)
    try:
        a1 = app_module.create_app([])
        a2 = app_module.create_app([])
        assert a1 is a2 is qt_app
        assert calls == {"log": 1, "refresh": 1}
        assert qt_app.organizationName() == "Azimut"
        assert qt_app.applicationName() == "Azimut"
    finally:
        qt_app.setProperty("azimut.ready", False)


def test_create_app_does_not_probe_binaries_on_the_gui_thread(qt_app, manager, monkeypatch, tmp_path):
    """Le démarrage ne doit pas lancer les sondes de version sur le fil de l'interface (CORE-6)."""
    import threading
    import time

    caller = threading.get_ident()
    on_caller: list[str] = []
    probed: list[str] = []

    def slow_probe(name, path):
        if threading.get_ident() == caller:
            on_caller.append(name)                       # sonde sur le fil qui appelle create_app : défaut
        probed.append(name)
        time.sleep(0.2)
        return "9.9"

    leftover = getattr(binaries, "_refresh_thread", None)
    if leftover is not None:
        leftover.join(10)                                # ne pas mélanger avec une détection précédente
    monkeypatch.setattr(binaries, "app_root", lambda: tmp_path / "app-sans-embarque")
    sysbin = tmp_path / "bin-simule"
    sysbin.mkdir()
    for name in binaries.KNOWN_BINARIES:
        fake = sysbin / (f"{name}.exe" if os.name == "nt" else name)
        fake.write_bytes(b"fake")
        fake.chmod(0o755)
    monkeypatch.setenv("PATH", str(sysbin))      # binaires système simulés, POSIX et Windows
    monkeypatch.setattr(binaries, "probe_version", slow_probe)
    monkeypatch.setattr(app_module, "setup_logging", lambda *a, **k: None)
    binaries._cache.clear()
    qt_app.setProperty("azimut.ready", False)
    try:
        app_module.create_app([])
        assert on_caller == [], f"sondes exécutées sur le fil de l'interface : {on_caller}"
        thread = binaries._refresh_thread
        assert thread is not None, "aucune détection d'arrière-plan lancée"
        thread.join(10)
        assert set(probed) == set(binaries.KNOWN_BINARIES)
    finally:
        binaries._cache.clear()                  # ne pas laisser ces faux chemins aux tests suivants
        qt_app.setProperty("azimut.ready", False)


def test_run_module_passes_existing_paths(tmp_path, monkeypatch):
    class FakeWindow:
        instances: list["FakeWindow"] = []

        def __init__(self, spec):
            self.spec, self.shown, self.paths = spec, False, None
            FakeWindow.instances.append(self)

        def show(self):
            self.shown = True

        def open_paths(self, paths):
            self.paths = paths

        def close(self):
            pass

        def deleteLater(self):
            pass

    spec = ModuleSpec(id="fake", name="Azimut Fake", tagline="test", icon="🧪", entry="x:Y")
    monkeypatch.setattr(app_module, "create_app",
                        lambda argv=None: SimpleNamespace(exec=lambda: 7, processEvents=lambda: None))
    monkeypatch.setattr(app_module, "load_window_class", lambda s: FakeWindow)
    code = app_module.run_module(spec, ["prog", str(tmp_path), "/chemin/inexistant/xyz"])
    assert code == 7
    win = FakeWindow.instances[-1]
    assert win.shown and win.spec is spec
    assert win.paths == [os.path.abspath(str(tmp_path))]


def test_run_module_without_paths_does_not_call_open_paths(monkeypatch):
    class FakeWindow:
        def __init__(self, spec):
            self.called = False

        def show(self):
            pass

        def open_paths(self, paths):
            self.called = True

        def close(self):
            pass

        def deleteLater(self):
            pass

    created: list[FakeWindow] = []

    def factory(spec):
        w = FakeWindow(spec)
        created.append(w)
        return w

    spec = ModuleSpec(id="fake", name="Azimut Fake", tagline="test", icon="🧪", entry="x:Y")
    monkeypatch.setattr(app_module, "create_app",
                        lambda argv=None: SimpleNamespace(exec=lambda: 0, processEvents=lambda: None))
    monkeypatch.setattr(app_module, "load_window_class", lambda s: factory)
    assert app_module.run_module(spec, ["prog"]) == 0
    assert created and created[0].called is False


def test_connect_weak_adapts_signal_arguments_for_native_and_varargs_slots(qapp, manager):
    """Un signal à argument ne casse ni QWidget.update ni un slot qui accepte tout."""
    from azimut.ui.theme import _slot_limit, connect_weak

    widget = QWidget()
    assert _slot_limit(widget.update) == 0
    assert _slot_limit(lambda *_args: None) is None
    assert _slot_limit(lambda _theme: None) == 1

    calls: list[tuple[object, ...]] = []
    connect_weak(manager.changed, widget, lambda *args: calls.append(args))
    manager.changed.emit("dark")
    assert calls == [("dark",)]

    connect_weak(manager.changed, widget, widget.update)
    manager.changed.emit("light")                      # ne doit lever aucune TypeError
    widget.deleteLater()
    qapp.processEvents()
