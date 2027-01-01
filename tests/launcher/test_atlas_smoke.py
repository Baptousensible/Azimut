"""Tests de fumée d'Azimut, hors écran, avec de faux modules."""
from __future__ import annotations

import os

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import sys
import time
import types
from pathlib import Path

import pytest
from PySide6.QtCore import QAbstractAnimation, QEvent, QMimeData, QPoint, QPointF, QRect, QUrl, Qt, Signal
from PySide6.QtGui import (
    QColor, QDragEnterEvent, QDragLeaveEvent, QDragMoveEvent, QDropEvent, QFont, QKeySequence,
    QMouseEvent, QPainter, QPalette, QShortcut,
)
from PySide6.QtTest import QTest
from PySide6.QtWidgets import (
    QApplication, QMainWindow, QPushButton, QStyle, QStyleFactory, QTabBar, QWidget,
)

from azimut.core import binaries
from azimut.core.history import HistoryEntry, HistoryStore
from azimut.core.module_spec import ModuleSpec
from azimut.core.prefs import Preferences
from azimut.core.screenfit import fit_to_screen
from azimut.core.storage import LocalJsonStorage, get_storage, set_storage
from azimut.launcher import atlas_window, dashboard
from azimut.launcher import atlas_window as atlas_mod
from azimut.ui.controls import HoldConfirmButton
from azimut.ui.notification import notify_window


def _spec(module_id: str, order: int = 10, requires: tuple[str, ...] = (), icon: str = "🧪") -> ModuleSpec:
    return ModuleSpec(id=module_id, name=module_id.upper(), tagline="Module factice.",
                      icon=icon, entry=f"fake.{module_id}:Window", requires=requires, order=order)


def _missing(name: str, prefs=None) -> binaries.BinaryInfo:
    return binaries.BinaryInfo(name, None, "missing", "")


def _present(name: str, prefs=None) -> binaries.BinaryInfo:
    return binaries.BinaryInfo(name, Path("/x") / name, "system", "1.0")


def _rect_in(widget: QWidget, ancestor: QWidget) -> tuple[int, int, int, int]:
    point = widget.mapTo(ancestor, QPoint(0, 0))
    return (point.x(), point.y(), widget.width(), widget.height())


def _toast_pill_rect(toast, ancestor: QWidget) -> tuple[float, float, float, float]:
    """Rectangle cible de la capsule, dans les coordonnées de ``ancestor``."""
    z, width, height, center_y = toast._metrics()
    if toast.inline:
        left, span = toast._available_span(z)
        center_x = left + span / 2.0
    else:
        center_x = toast.width() / 2.0
    origin = toast.mapTo(ancestor, QPoint(0, 0))
    return (origin.x() + center_x - width / 2.0, origin.y() + center_y - height / 2.0,
            width, height)


def _overlaps(a: tuple[float, float, float, float],
              b: tuple[float, float, float, float]) -> bool:
    return (min(a[0] + a[2], b[0] + b[2]) - max(a[0], b[0]) > 0.5
            and min(a[1] + a[3], b[1] + b[3]) - max(a[1], b[1]) > 0.5)


class FakeWindow(QMainWindow):
    busyChanged = Signal(bool)

    def __init__(self, spec, parent=None):
        super().__init__(parent)
        self.spec = spec
        self.received: list[str] = []
        self.embedded = False

    def set_embedded(self, embedded):
        self.embedded = bool(embedded)

    def open_paths(self, paths):
        self.received.extend(paths)


@pytest.fixture(scope="module")
def qapp():
    return QApplication.instance() or QApplication([])


@pytest.fixture(autouse=True)
def _isolation(qapp, monkeypatch, tmp_path):
    for var in ("HOME", "USERPROFILE", "APPDATA", "LOCALAPPDATA", "XDG_DATA_HOME", "XDG_CONFIG_HOME"):
        monkeypatch.setenv(var, str(tmp_path / var.lower()))
    previous = get_storage()
    set_storage(LocalJsonStorage(tmp_path / "storage"))
    monkeypatch.setattr(binaries, "resolve", _missing)
    monkeypatch.setattr(binaries, "refresh",
                        lambda prefs=None: {n: _missing(n) for n in binaries.KNOWN_BINARIES})
    (tmp_path / "logs").mkdir()
    monkeypatch.setattr(dashboard, "user_log_dir", lambda: tmp_path / "logs")
    yield
    set_storage(previous)


@pytest.fixture
def make_atlas():
    created: list[atlas_window.AtlasWindow] = []

    def factory(specs, errors=None, **kwargs):
        window = atlas_window.AtlasWindow(specs, errors or {}, **kwargs)
        created.append(window)
        return window

    yield factory
    for window in created:
        window.close()
        window.deleteLater()
    # Les suppressions différées doivent être traitées avant le test suivant : sinon
    # elles s'accumulent et leurs callbacks différés ralentissent la boucle d'événements.
    QApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
    QApplication.processEvents()


@pytest.fixture
def themed_app(qapp):
    """Applique le thème à l'application, puis rend son état initial au test suivant.

    Le thème n'est pas installé globalement par défaut : les tests qui ont besoin d'une
    échelle précise l'appliquent ici (`themed_app.set_zoom(...)`), sans laisser derrière
    eux le zoom, la police, la palette ou la feuille de style du test.
    """
    from azimut.ui.theme import ThemeManager

    manager = ThemeManager.instance()
    previous_zoom = manager.zoom()
    previous_qss, previous_font, previous_palette = (
        qapp.styleSheet(), QFont(qapp.font()), QPalette(qapp.palette()))
    previous_app, previous_base_font = manager._app, manager._base_font
    manager.apply(qapp)
    yield manager
    manager.set_zoom(previous_zoom)
    manager._app, manager._base_font = previous_app, previous_base_font
    qapp.setStyleSheet(previous_qss)
    qapp.setFont(previous_font)
    qapp.setPalette(previous_palette)


def test_two_cards_sorted(make_atlas):
    win = make_atlas([_spec("fb", 20), _spec("fa", 10, ("ffmpeg",))])
    assert list(win.cards) == ["fa", "fb"]
    assert all(c.open_button.isEnabled() for c in win.cards.values())
    assert list(win.cards["fa"].chips) == ["ffmpeg"]
    assert win.windowTitle() == "Azimut"


def test_actual_atlas_order_puts_scope_before_rename(make_atlas, monkeypatch):
    """L'ordre réel des cartes et les raccourcis suivent l'ordre conseillé."""
    from azimut.launcher.registry import discover

    monkeypatch.setattr(atlas_window, "load_window_class", lambda spec: FakeWindow)
    specs = discover()
    win = make_atlas(specs)
    assert [spec.id for spec in specs] == [
        "dedup", "takeout", "convert", "scope", "rename", "tags"]
    assert list(win.cards) == [spec.id for spec in specs]

    ctrl4 = next(sc for sc in win.findChildren(QShortcut) if sc.key() == QKeySequence("Ctrl+4"))
    ctrl5 = next(sc for sc in win.findChildren(QShortcut) if sc.key() == QKeySequence("Ctrl+5"))
    ctrl4.activated.emit()
    QApplication.processEvents()
    assert "scope" in win._windows
    ctrl5.activated.emit()
    QApplication.processEvents()
    assert "rename" in win._windows

    win._on_module_closed("scope")
    win._on_module_closed("rename")
    ctrl_shift4 = next(sc for sc in win.findChildren(QShortcut)
                       if sc.key() == QKeySequence("Ctrl+Shift+4"))
    ctrl_shift5 = next(sc for sc in win.findChildren(QShortcut)
                       if sc.key() == QKeySequence("Ctrl+Shift+5"))
    ctrl_shift4.activated.emit()
    QApplication.processEvents()
    assert "scope" in win._windows
    ctrl_shift5.activated.emit()
    QApplication.processEvents()
    assert "rename" in win._windows


def test_header_uses_the_azimut_emblem_and_brand_font(make_atlas):
    win = make_atlas([_spec("fa")])
    assert win.title_label.text() == "Azimut"
    assert win.title_label.font().family() == "Azimut Brand"
    assert win.logo_label.width() == win.HEADER_WORDMARK
    pixmap = win.logo_label.pixmap()
    assert not pixmap.isNull()
    # L'emblème est plus large que haut : le lettrage sous le pictogramme a disparu.
    assert pixmap.width() > pixmap.height()


def test_header_emblem_and_title_keep_their_scale_on_retina_and_zoom(make_atlas, themed_app, monkeypatch):
    """Régression macOS : emblème à moitié taille et titre rogné à chaque cran de zoom."""
    from azimut.ui.theme import ZOOM_STEPS

    monkeypatch.setattr(atlas_window.icons, "_device_pixel_ratio", lambda: 2.0)
    atlas_window.icons.clear_cache()
    win = make_atlas([_spec("fa", icon="search")])
    win.resize(1000, 700)
    win.show()
    QApplication.processEvents()

    def check() -> None:
        # Le sizeHint de l'emblème mesure sa taille logique.
        assert win.logo_label.sizeHint().width() == pytest.approx(win.logo_label.width(), abs=1)
        assert win.title_label.width() >= win.title_label.sizeHint().width()

    for zoom in ZOOM_STEPS:
        themed_app.set_zoom(zoom)
        QApplication.processEvents()
        check()


def test_preferences_page_shows_the_size_changed_elsewhere(make_atlas, themed_app):
    """AZ-C11 : la page montre la taille appliquée, pas celle de sa construction.

    Mesuré en 1024 × 640 : après un passage à 150 %, ouvrir les Préférences affichait
    encore 85 % ; « Enregistrer » réappliquait donc l'ancienne taille.
    """
    win = make_atlas([_spec("fa", icon="search")])
    win.show()
    win.show_page(win.PAGE_PREFERENCES)
    QApplication.processEvents()
    page = win.preferences_page
    assert float(page.zoom_combo.currentData()) == pytest.approx(themed_app.zoom())

    themed_app.set_zoom(1.25)
    themed_app.set_theme("light")
    QApplication.processEvents()
    win.show_page(win.PAGE_TOOLS)
    QApplication.processEvents()
    win.show_page(win.PAGE_PREFERENCES)
    QApplication.processEvents()

    assert float(page.zoom_combo.currentData()) == pytest.approx(1.25)
    assert str(page.theme_combo.currentData()) == "light"
    assert not page.save_button.isEnabled()          # rien à enregistrer

    themed_app.set_zoom(1.5)
    QApplication.processEvents()
    win.show_page(win.PAGE_TOOLS)
    QApplication.processEvents()
    win.show_page(win.PAGE_PREFERENCES)
    QApplication.processEvents()
    assert float(page.zoom_combo.currentData()) == pytest.approx(1.5)


def test_header_title_releases_the_width_of_a_bigger_zoom(make_atlas, themed_app):
    """AZ-C10 : après une descente, le titre ne garde pas la largeur du plus grand cran.

    Mesuré sur Retina : 150 % puis retour à 80 % laissait le libellé à 127 px au lieu de
    69. Le minimum était relu depuis un ``sizeHint()`` déjà élargi par l'ancien minimum,
    si bien qu'il ne redescendait jamais et que l'en-tête réservait la place du cran
    supérieur pour toute la session.
    """
    from azimut.ui.theme import ZOOM_STEPS

    win = make_atlas([_spec("fa", icon="search")])
    win.resize(1000, 700)
    win.show()
    QApplication.processEvents()

    themed_app.set_zoom(0.80)
    QApplication.processEvents()
    reference = win.title_label.width()
    assert reference > 0

    for zoom in ZOOM_STEPS:
        themed_app.set_zoom(zoom)
        QApplication.processEvents()
    for zoom in reversed(ZOOM_STEPS):
        themed_app.set_zoom(zoom)
        QApplication.processEvents()

    assert win.title_label.width() == reference
    assert win.title_label.minimumWidth() == reference
    assert win.title_label.width() >= win.title_label.sizeHint().width()


def test_hidden_personal_note_opens_as_a_persistent_notification(make_atlas, monkeypatch):
    opened: list[tuple[object, str, str]] = []

    def fake_notify(origin, title, message="", *, anchor=None):
        opened.append((origin, title, message))

    monkeypatch.setattr(atlas_window, "notify_persistent", fake_notify)
    win = make_atlas([_spec("fa")])
    win.show()
    QApplication.processEvents()

    for widget in (win.title_label, win.logo_label):
        assert widget.toolTip() == ""
        assert widget.cursor().shape() == Qt.CursorShape.ArrowCursor
        assert widget.focusPolicy() == Qt.FocusPolicy.NoFocus
        QTest.mouseClick(widget, Qt.MouseButton.LeftButton)
        QTest.qWait(win.logo_label.TURN_MS + win.NOTE_LEAD_MS + 80)
        QApplication.processEvents()

    assert [origin for origin, _title, _text in opened] == [win, win]
    assert opened[0][1] == "Merci !"
    assert opened[0][2].startswith("Merci d'avoir téléchargé cette application")


def test_personal_note_toggles_from_the_logo(make_atlas):
    """Un second clic sur le titre referme la carte ouverte depuis le logo."""
    win = make_atlas([_spec("fa")])
    win.show()
    QApplication.processEvents()

    QTest.mouseClick(win.logo_label, Qt.MouseButton.LeftButton)
    assert win.logo_label.is_turning()
    assert getattr(win, "_azimut_persistent_notification", None) is None
    QTest.qWait(win.logo_label.TURN_MS + win.NOTE_LEAD_MS + 80)
    card = win._azimut_persistent_notification
    assert card is not None and card.is_open()
    assert card._anchor is win.logo_label
    assert abs(win.logo_label.angle() - win.logo_label.TURNED_ANGLE) < 0.5

    QTest.mouseClick(win.title_label, Qt.MouseButton.LeftButton)
    QApplication.processEvents()
    assert card._closing and not card.is_open()
    QTest.qWait(card.CLOSE_MS + 80)
    assert win._azimut_persistent_notification is None
    assert win.logo_label.is_turning()
    QTest.qWait(win.logo_label.TURN_MS + 80)
    assert abs(win.logo_label.angle()) < 0.5


def test_personal_note_stays_above_the_pages(make_atlas):
    """La carte « Merci ! » reste devant quand on change de page juste après l'ouverture."""
    win = make_atlas([_spec("fa")])
    win.show()
    QApplication.processEvents()
    win._show_personal_note()
    QTest.qWait(win.logo_label.TURN_MS + win.NOTE_LEAD_MS + 80)
    card = win._azimut_persistent_notification
    assert card is not None and card.isVisible()

    def assert_on_top(label: str) -> None:
        centre = card.mapTo(win, QPoint(card.width() // 2, card.height() // 2))
        found = win.childAt(centre)
        while found is not None and found is not card:
            found = found.parentWidget()
        assert found is card, f"{label} couvre la notification"
        assert card.isVisible()

    for label, index in (("Journaux", win.PAGE_ACTIVITY), ("Conseils", win.PAGE_TIPS),
                         ("Préférences", win.PAGE_PREFERENCES), ("Outils", win.PAGE_TOOLS)):
        win.show_page(index)
        QApplication.processEvents()
        assert_on_top(label)

    activity = win.pages.widget(win.PAGE_ACTIVITY)
    win.show_page(win.PAGE_ACTIVITY)
    for index in range(activity.count()):
        activity.setCurrentIndex(index)
        QApplication.processEvents()
        assert_on_top("l'onglet %s" % activity.tabText(index))


def test_tips_and_preferences_are_pages(make_atlas):
    """Les anciens dialogues s'ouvrent désormais dans la navigation principale."""
    win = make_atlas([_spec("fa")])
    assert win.pages.currentIndex() == win.PAGE_TOOLS
    assert not hasattr(win, "tips_button") and not hasattr(win, "prefs_button")

    win.page_buttons[win.PAGE_TIPS].click()
    assert win.pages.currentIndex() == win.PAGE_TIPS
    assert win.pages.currentWidget() is win.tips_page
    assert win.page_buttons[win.PAGE_TIPS].isChecked()
    assert [module_id for module_id, _name, _desc in win.tips_page.steps] == [
        "dedup", "takeout", "convert", "scope", "rename", "tags"]

    win.page_buttons[win.PAGE_PREFERENCES].click()
    assert win.pages.currentIndex() == win.PAGE_PREFERENCES
    assert win.pages.currentWidget() is win.preferences_page
    assert win.page_buttons[win.PAGE_PREFERENCES].isChecked()


def test_show_tips_opens_the_requested_section(make_atlas):
    """« show_tips » amène sur Conseils, onglet demandé compris (bouton d'aide de Convert)."""
    from azimut.launcher.tips_dialog import TipsPage

    win = make_atlas([_spec("fa")])
    win.show_tips(TipsPage.QUALITY)
    assert win.pages.currentIndex() == win.PAGE_TIPS
    assert win.pages.currentWidget() is win.tips_page
    assert win.tips_page.tab_switch.currentIndex() == TipsPage.QUALITY
    assert win.tips_page.content_stack.currentIndex() == TipsPage.QUALITY
    assert win.page_buttons[win.PAGE_TIPS].isChecked()


def test_convert_help_button_opens_quality_tips_in_atlas(make_atlas, monkeypatch):
    """Bouton de l'aide de Convert dans un vrai Atlas : Conseils s'ouvre sur l'onglet Qualité et CRF."""
    from azimut.launcher.tips_dialog import TipsPage
    from azimut.modules.convert import MODULE as CONVERT_MODULE
    from azimut.modules.convert.window import ConvertWindow

    monkeypatch.setattr(atlas_window, "load_window_class", lambda spec: ConvertWindow)
    win = make_atlas([CONVERT_MODULE])
    module = win.open_module("convert")
    assert isinstance(module, ConvertWindow)
    try:
        dlg = module._build_help_popover()
        button = dlg.findChild(QPushButton, "HelpTipsButton")
        assert button is not None and "Qualité et CRF" in button.text()
        button.click()
        QApplication.processEvents()
        assert win.pages.currentIndex() == win.PAGE_TIPS
        assert win.pages.currentWidget() is win.tips_page
        assert win.tips_page.tab_switch.currentIndex() == TipsPage.QUALITY
        assert win.tips_page.scroll.verticalScrollBar().value() == 0
        assert not dlg.isVisible()
        dlg.deleteLater()
    finally:
        module.close()
        QApplication.processEvents()


def test_preferences_cancel_restores_then_language_save_relaunches(make_atlas, monkeypatch):
    """« Annuler » revient au dernier état ; seul un changement de langue relance."""
    from azimut.core import i18n
    from azimut.ui.theme import ThemeManager

    manager = ThemeManager.instance()
    original_zoom = manager.zoom()
    prefs = Preferences.instance()
    previous_language = prefs.get("language", i18n.AUTO)
    spawned: list[bool] = []
    monkeypatch.setattr(atlas_window, "restart_application",
                        lambda: spawned.append(True) or True)
    win = make_atlas([_spec("fa")])
    page = win.preferences_page
    cancel = next(button for button in page.findChildren(QPushButton)
                  if button.text() == "Annuler" and button.property("kind") == "secondary")
    try:
        win.show()
        win.page_buttons[win.PAGE_PREFERENCES].click()
        QApplication.processEvents()
        assert win.pages.currentIndex() == win.PAGE_PREFERENCES
        assert page.isVisible()

        # Une modification annulée revient au dernier état validé.
        saved_index = (page.zoom_combo.currentIndex() + 1) % page.zoom_combo.count()
        saved_zoom = float(page.zoom_combo.itemData(saved_index))
        page.zoom_combo.setCurrentIndex(saved_index)
        cancel.click()
        QApplication.processEvents()
        assert page.zoom_combo.currentData() != saved_zoom
        assert manager.zoom() == pytest.approx(original_zoom)

        # Un réglage visuel s'enregistre sans relancer l'application.
        page.zoom_combo.setCurrentIndex(saved_index)
        assert page.save_button.text() == "Enregistrer"
        page.save_button.click()
        QApplication.processEvents()

        assert spawned == []
        assert win.isVisible()
        assert manager.zoom() == pytest.approx(saved_zoom)

        # La langue, elle, demande une instance neuve.
        page.language_combo.setCurrentIndex(page.language_combo.findData("en"))
        assert page.save_button.text() == "Enregistrer et relancer"
        page.save_button.click()
        QApplication.processEvents()

        assert spawned == [True]
        assert not win.isVisible()
    finally:
        prefs.set("language", previous_language)
        manager.set_zoom(original_zoom)


def test_scope_tab_shows_the_atlas_background_behind_the_cards(themed_app):
    """L'onglet Scope ne pose pas de plaque : les gaps laissent voir le fond d'Atlas."""
    from azimut.modules.scope import MODULE

    class ColorAtlas(atlas_window.AtlasWindow):
        def paintEvent(self, event):  # noqa: N802 - API Qt
            super().paintEvent(event)
            painter = QPainter(self)
            painter.fillRect(self.rect(), QColor("#ff00ff"))
            painter.end()

    win = ColorAtlas([MODULE], {})
    win.resize(1000, 800)
    win.show()
    QApplication.processEvents()
    try:
        scope = win.open_module("scope")
        QApplication.processEvents()
        card = scope._folders_card
        action = scope.action_bar
        points = (
            card.mapTo(win, QPoint(-6, 8)),
            card.mapTo(win, QPoint(8, card.height() + 4)),
            action.mapTo(win, QPoint(8, action.height() + 4)),
        )
        image = win.grab().toImage()
        assert all(image.pixelColor(point).name() == "#ff00ff" for point in points)
    finally:
        win.close()
        win.deleteLater()
        QApplication.processEvents()


def test_shutdown_ui_destroys_the_window(qapp):
    """La fenêtre doit être détruite avant la fin de Python (sinon SIGBUS à la sortie)."""
    import shiboken6

    from azimut.ui.app import shutdown_ui

    win = atlas_window.AtlasWindow([_spec("fa")], {})
    card = win.cards["fa"]
    shutdown_ui(qapp, win)
    assert not shiboken6.isValid(win)
    assert not shiboken6.isValid(card)


def test_busy_modules_are_named(make_atlas):
    win = make_atlas([_spec("fa"), _spec("fb", 20)])
    win._tab_busy.update({"fb", "fa"})
    assert win._busy_module_names() == ["FA", "FB"]


def test_close_asks_before_interrupting_a_treatment(make_atlas, monkeypatch):
    win = make_atlas([_spec("fa")])
    win.show()
    win._tab_busy.add("fa")
    asked: list[bool] = []
    monkeypatch.setattr(win, "_confirm_close_with_busy", lambda: asked.append(True) or False)
    assert not win.close()
    assert asked == [True]
    assert win.isVisible()
    assert not win._shutting_down
    win._tab_busy.clear()          # le nettoyage de fixture doit pouvoir fermer la fenêtre


def test_close_proceeds_after_confirmation(make_atlas, monkeypatch):
    win = make_atlas([_spec("fa")])
    win.show()
    win._tab_busy.add("fa")
    monkeypatch.setattr(win, "_confirm_close_with_busy", lambda: True)
    assert win.close()
    assert win._shutting_down
    assert not win.isVisible()


def test_close_without_busy_does_not_ask(make_atlas, monkeypatch):
    win = make_atlas([_spec("fa")])
    win.show()

    def unexpected():
        raise AssertionError("aucune confirmation attendue sans traitement")

    monkeypatch.setattr(win, "_confirm_close_with_busy", unexpected)
    assert win.close()


def test_close_installs_a_scheduled_update_before_quitting(make_atlas, monkeypatch):
    calls: list[bool] = []
    monkeypatch.setattr(atlas_window, "run_pending_update_on_close",
                        lambda _win, _service: calls.append(True) or True)
    win = make_atlas([_spec("fa")])
    win.show()
    assert win.close()
    assert calls == [True]
    assert win._shutting_down and not win.isVisible()


def test_close_stays_open_when_the_scheduled_update_fails(make_atlas, monkeypatch):
    calls: list[bool] = []
    monkeypatch.setattr(atlas_window, "run_pending_update_on_close",
                        lambda _win, _service: calls.append(True) or False)
    win = make_atlas([_spec("fa")])
    win.show()
    assert not win.close()
    assert calls == [True]
    assert not win._shutting_down and win.isVisible()
    # Le plan a été effacé après l'échec : la fermeture suivante aboutit.
    monkeypatch.setattr(atlas_window, "run_pending_update_on_close",
                        lambda _win, _service: True)
    assert win.close()
    assert not win.isVisible()


def test_close_keeps_module_windows_open_when_the_scheduled_update_fails(
        make_atlas, monkeypatch):
    class FakeModuleWindow:
        def __init__(self):
            self.close_calls = 0

        def close(self):
            self.close_calls += 1
            return True

    win = make_atlas([_spec("fa")])
    win.show()
    fake = FakeModuleWindow()
    win._windows["fa"] = fake
    monkeypatch.setattr(atlas_window, "run_pending_update_on_close",
                        lambda _win, _service: False)
    assert not win.close()
    assert fake.close_calls == 0
    assert win._windows.get("fa") is fake
    assert win.isVisible() and not win._shutting_down
    win._windows.clear()


def test_restart_does_not_run_the_scheduled_update_install(make_atlas, monkeypatch):
    spawned: list[bool] = []
    calls: list[bool] = []
    monkeypatch.setattr(atlas_window, "restart_application",
                        lambda: spawned.append(True) or True)
    monkeypatch.setattr(atlas_window, "run_pending_update_on_close",
                        lambda _win, _service: calls.append(True) or True)
    win = make_atlas([_spec("fa")])
    win.show()
    assert win.restart()
    assert spawned == [True] and calls == []
    assert win._shutting_down and not win.isVisible()


def test_restart_spawns_a_new_instance_and_closes(make_atlas, monkeypatch):
    spawned: list[bool] = []
    monkeypatch.setattr(atlas_window, "restart_application", lambda: spawned.append(True) or True)
    win = make_atlas([_spec("fa")])
    win.show()
    assert win.restart()
    assert spawned == [True]
    assert win._shutting_down and not win.isVisible()


def test_restart_is_cancelled_when_a_treatment_is_busy(make_atlas, monkeypatch):
    win = make_atlas([_spec("fa")])
    win.show()
    win._tab_busy.add("fa")
    monkeypatch.setattr(win, "_confirm_close_with_busy", lambda: False)
    spawned: list[bool] = []
    monkeypatch.setattr(atlas_window, "restart_application", lambda: spawned.append(True) or True)
    assert not win.restart()
    assert not spawned and win.isVisible()
    win._tab_busy.clear()


def test_tools_cards_are_inset_below_the_tab_bar(make_atlas):
    win = make_atlas([_spec("fa")])
    assert win.tools_home.widget().layout().contentsMargins().top() >= 8


def test_tools_cards_are_inset_like_embedded_modules(make_atlas):
    """La grille commence au même retrait gauche que le contenu d'un module ouvert."""
    win = make_atlas([_spec("fa")])
    margins = win.tools_home.widget().layout().contentsMargins()
    assert (margins.left(), margins.right()) == (16, 16)


def test_tools_cards_are_narrower_taller_and_centered(make_atlas):
    """Les cartes forment un bloc au nombre d'or, plus étroit que la page et centré."""
    win = make_atlas([_spec(f"m{i}", i) for i in range(6)])
    win.resize(1250, 900)
    win.show()
    QTest.qWait(100)

    page = win.tools_home.widget()
    center = win._cards_center
    card = next(iter(win.cards.values()))
    gap = win._cards_grid.horizontalSpacing()
    columns = win._card_columns
    assert gap == 28 and columns == 3
    # Le bloc se règle sur les cartes dorées, jamais au-delà des trois quarts de la page.
    assert abs(center.width() - (columns * card.width() + (columns - 1) * gap)) <= 1
    assert center.width() <= round(page.width() * 0.75)
    assert card.width() / card.height() == pytest.approx(atlas_window.ModuleCard.ASPECT, abs=0.03)
    right_gap = page.width() - (center.x() + center.width())
    assert abs(center.x() - right_gap) <= 1
    assert win.tools_hint.width() == center.width()
    assert win.tools_hint.alignment() & Qt.AlignmentFlag.AlignHCenter
    heights = {card.height() for card in win.cards.values()}
    assert len(heights) == 1
    height = heights.pop()
    assert 148 <= height <= 320
    assert win.tools_home.verticalScrollBar().maximum() == 0
    for card in win.cards.values():
        assert card.width() == round((center.width() - (columns - 1) * gap) / columns)


def test_tools_cards_adapt_to_the_window_height(make_atlas):
    """Les cartes se répartissent l'espace vertical et suivent les redimensionnements."""
    win = make_atlas([_spec(f"m{i}", i) for i in range(6)])
    win.resize(1250, win.DEFAULT_HEIGHT)
    win.show()
    QTest.qWait(150)
    compact = {card.height() for card in win.cards.values()}
    assert len(compact) == 1
    compact_height = compact.pop()
    assert compact_height > 148                        # l'ouverture garde des cartes hautes
    assert win.tools_home.verticalScrollBar().maximum() == 0
    viewport = win.tools_home.viewport()
    top = win._cards_center.mapTo(viewport, QPoint(0, 0)).y()
    bottom = viewport.height() - (top + win._cards_center.height())
    assert abs(top - bottom) <= 1                     # les rangées restent centrées

    win.resize(1250, 1100)
    QTest.qWait(150)
    tall = {card.height() for card in win.cards.values()}
    assert len(tall) == 1
    tall_height = tall.pop()
    assert tall_height > compact_height
    assert tall_height <= 320
    assert win.tools_home.verticalScrollBar().maximum() == 0


def test_tools_cards_do_not_overlap_on_a_short_wide_window(make_atlas):
    """Fenêtre large et basse : deux rangées nettes, cartes alignées, « Ouvrir » visible.

    La grille est un layout imbriqué : sa colonne pouvait recevoir une hauteur périmée et
    les rangées se chevauchaient, rognant le bas des cartes.
    """
    win = make_atlas([_spec(f"m{i}", i) for i in range(6)])
    win.resize(1600, 870)
    win.show()
    QTest.qWait(200)

    cards = list(win.cards.values())
    tops = sorted({card.y() for card in cards})
    assert len(tops) == 2                                  # une seule ordonnée par rangée
    assert tops[1] - tops[0] >= cards[0].height() + win._cards_grid.verticalSpacing()
    for card in cards:
        assert card.open_button.isVisible()
        assert card.open_button.geometry().bottom() <= card.height()
    assert win.tools_home.verticalScrollBar().maximum() == 0


def test_tools_cards_keep_the_golden_ratio_when_the_window_grows(make_atlas):
    """Agrandir la fenêtre agrandit les cartes, sans les aplatir."""
    win = make_atlas([_spec(f"m{i}", i) for i in range(6)])
    win.resize(1250, 900)
    win.show()
    QTest.qWait(120)
    compact = next(iter(win.cards.values())).size()

    win.resize(1250, 1100)
    QTest.qWait(120)
    tall = next(iter(win.cards.values())).size()

    for size in (compact, tall):
        assert size.width() / size.height() == pytest.approx(
            atlas_window.ModuleCard.ASPECT, abs=0.03)
    assert tall.height() > compact.height()
    assert tall.width() > compact.width()
    assert win.tools_home.verticalScrollBar().maximum() == 0


def test_tools_grid_uses_three_columns_on_a_wide_short_window(make_atlas):
    """Fenêtre large et basse : une troisième colonne plutôt que des cartes aplaties."""
    win = make_atlas([_spec(f"m{i}", i) for i in range(6)])
    win.resize(1800, 900)
    win.show()
    QTest.qWait(150)

    assert win._card_columns == 3
    grid = win._cards_grid
    positions = [grid.getItemPosition(grid.indexOf(card))[:2] for card in win.cards.values()]
    assert {row for row, _ in positions} == {0, 1}
    assert {column for _, column in positions} == {0, 1, 2}
    card = next(iter(win.cards.values()))
    assert card.width() / card.height() == pytest.approx(
        atlas_window.ModuleCard.ASPECT, abs=0.03)
    assert win.tools_home.verticalScrollBar().maximum() == 0


def test_narrow_window_keeps_the_golden_cards_in_one_column(make_atlas):
    """Deux modules sur une fenêtre étroite : une colonne, jamais une carte écrasée."""
    win = make_atlas([_spec("fa"), _spec("fb")])
    win.resize(640, 900)
    win.show()
    # La grille est posée par un minuteur différé qui relance une mise en page : sous charge
    # (suite complète), 120 ms ne suffisaient pas et un défilement de 32 px subsistait.
    QTest.qWait(300)

    assert win._card_columns == 1
    card = next(iter(win.cards.values()))
    assert card.width() / card.height() == pytest.approx(
        atlas_window.ModuleCard.ASPECT, abs=0.03)
    assert win.tools_home.verticalScrollBar().maximum() == 0


@pytest.mark.parametrize("zoom", [1.25, 1.5])
def test_golden_cards_follow_the_zoom(make_atlas, themed_app, zoom):
    """Le format doré se recalcule à chaque échelle : mêmes proportions, tailles en pixels."""
    from azimut.ui.theme import scaled

    themed_app.set_zoom(zoom)
    win = make_atlas([_spec(f"m{i}", i) for i in range(6)])
    win.resize(1250, 1100)
    win.show()
    QTest.qWait(150)

    card = next(iter(win.cards.values()))
    assert card.width() / card.height() == pytest.approx(
        atlas_window.ModuleCard.ASPECT, abs=0.03)
    assert card.height() >= scaled(atlas_window.ModuleCard.CARD_MIN_HEIGHT)


def test_cards_follow_the_zoom_below_100(make_atlas, themed_app):
    """Le zoom réduit aussi le bloc de cartes, pas seulement le texte.

    Avant, la hauteur venait de l'espace disponible sans le zoom : les cartes gardaient
    exactement la même taille à 80 % et à 100 %, et l'interface restait « grosse ».
    """
    mesures = {}
    for zoom in (1.0, 0.8):
        themed_app.set_zoom(zoom)
        win = make_atlas([_spec(f"m{i}", i) for i in range(6)])
        win.resize(1200, 900)
        win.show()
        QTest.qWait(200)
        card = next(iter(win.cards.values()))
        mesures[zoom] = (card.width(), card.height(), win._card_columns,
                         win.tools_home.verticalScrollBar().maximum(),
                         max(c.content_height(card.width()) for c in win._card_order))

    largeur_100, hauteur_100, colonnes_100 = mesures[1.0][:3]
    largeur_80, hauteur_80, colonnes_80, defilement_80, besoin_80 = mesures[0.8]
    assert colonnes_80 == colonnes_100          # la grille ne se réorganise pas
    assert largeur_80 < largeur_100
    assert hauteur_80 < hauteur_100
    # La hauteur ne descend pas sous ce que le contenu réclame : rien n'est rogné.
    assert hauteur_80 >= besoin_80
    assert defilement_80 == 0                   # et la page n'a pas besoin de défiler


def test_header_follows_the_zoom_below_100(make_atlas, themed_app):
    """L'en-tête rétrécit avec le zoom : sa hauteur était constante de 80 % à 100 %."""
    hauteurs = {}
    for zoom in (1.0, 0.8):
        themed_app.set_zoom(zoom)
        win = make_atlas([_spec("fa", icon="search")])
        win.show()
        QTest.qWait(150)
        hauteurs[zoom] = win.header_bar.height()
    assert hauteurs[0.8] < hauteurs[1.0]


def test_cards_never_clip_their_content(make_atlas):
    """Le bouton « Ouvrir » reste visible : aucune carte n'est plus courte que son contenu."""
    win = make_atlas([_spec(f"m{i}", i) for i in range(6)])
    win.show()
    for width, height in ((1600, 870), (1250, 900), (1800, 1200), (900, 700)):
        win.resize(width, height)
        QTest.qWait(150)
        for card in win.cards.values():
            # Aucune tolérance : une marge de 4 px coupait la dernière ligne des taglines.
            assert card.height() >= card.layout().totalHeightForWidth(card.width())


def test_a_card_grows_to_its_content_instead_of_clipping(make_atlas):
    """Une hauteur trop courte est relevée jusqu'au contenu, jamais rognée."""
    win = make_atlas([_spec("fa")])
    card = next(iter(win.cards.values()))
    needed = card.content_height(360)
    card.set_card_geometry(360, needed - 40)
    assert card.height() == needed


def test_big_tool_cards_give_more_room_to_their_text(make_atlas):
    """Sur grand écran, la carte ne laisse plus son texte tassé dans un coin."""
    long_tagline = "Convertir audio, vidéo et images en lots, format et qualité réglables"
    specs = [ModuleSpec(id=f"m{i}", name=f"Outil {i}", tagline=long_tagline,
                        icon="gallery", entry=f"x:y{i}", order=i) for i in range(6)]
    win = make_atlas(specs)
    win.resize(1250, 900)
    win.show()
    QTest.qWait(150)
    card = next(iter(win.cards.values()))
    small = (card.icon_slot.width(), card.name_label.font().pointSizeF(),
             card.tagline_label.font().pointSizeF(), card.tagline_label.maximumWidth())

    win.resize(1800, 900)
    QTest.qWait(200)
    big = (card.icon_slot.width(), card.name_label.font().pointSizeF(),
           card.tagline_label.font().pointSizeF(), card.tagline_label.maximumWidth())
    assert big[0] > small[0]
    assert big[1] > small[1]
    assert big[2] > small[2]
    # La mesure de lecture reste bornée : la tagline ne traverse pas toute la carte.
    assert big[3] > small[3]
    assert big[3] < card.width() - 2 * card.layout().contentsMargins().left()
    assert card.height() >= card.content_height(card.width())


def test_tool_card_icon_stands_alone_without_a_rounded_tile(make_atlas):
    """L'icône de carte n'est plus posée sur un carré arrondi teinté."""
    spec = ModuleSpec(id="convert", name="Convert", tagline="Module factice.",
                      icon="search", entry="x:y")
    win = make_atlas([spec])
    card = next(iter(win.cards.values()))
    assert card.icon_slot.styleSheet() == ""
    assert card.icon_slot.autoFillBackground() is False
    assert card.icon_label.parentWidget() is card.icon_slot
    assert card.icon_label.styleSheet() == "background: transparent;"
    assert not card.icon_label.pixmap().isNull()


def test_tool_card_footer_wraps_on_a_narrow_card_without_clipping(make_atlas, themed_app):
    """À 80 %, les deux binaires et l'action ne tiennent plus sur une ligne."""
    themed_app.set_zoom(0.8)
    specs = [ModuleSpec(id="convert", name="Convert",
                        tagline="Convertir audio, vidéo et images en lots, format et qualité réglables",
                        icon="gallery", entry="x:y", requires=("ffmpeg", "ffprobe"))]
    specs += [ModuleSpec(id=f"m{i}", name=f"Outil {i}", tagline="Module factice.",
                         icon="info", entry=f"x:y{i}", order=i + 1) for i in range(5)]
    win = make_atlas(specs)
    win.resize(1250, 900)
    win.show()
    QTest.qWait(250)
    card = win.cards["convert"]
    assert card._footer_wrapped is True
    assert card.height() >= card.content_height(card.width())
    assert card.tagline_label.height() >= card.tagline_label.heightForWidth(
        card.tagline_label.width())
    assert card.open_button.geometry().bottom() <= card.height()
    for chip in card.chips.values():
        assert chip.geometry().right() <= card.width()
        assert chip.geometry().bottom() <= card.height()

    themed_app.set_zoom(1.0)
    win.resize(1250, 900)
    QTest.qWait(250)
    assert card._footer_wrapped is False
    assert card.height() >= card.content_height(card.width())


def test_real_tool_cards_stay_in_three_columns_at_125_percent(make_atlas, themed_app):
    """À 125 % sur 1250×900, les vrais outils gardent trois colonnes sans rien rogner."""
    from azimut.launcher.registry import discover_with_errors

    themed_app.set_zoom(1.25)
    specs, errors = discover_with_errors()
    win = make_atlas(specs, errors)
    win.resize(1250, 900)
    win.show()
    QTest.qWait(300)
    assert win._card_columns == 3
    assert win.tools_home.verticalScrollBar().maximum() == 0
    for card in win.cards.values():
        assert card.height() >= card.content_height(card.width())
        assert 1.2 <= card.width() / card.height() <= 1.7
        assert card.open_button.geometry().bottom() <= card.height()
        for chip in card.chips.values():
            assert chip.geometry().right() <= card.width()
            assert chip.geometry().bottom() <= card.height()


def test_card_footer_and_height_depend_only_on_current_size(make_atlas, themed_app):
    """Le repli du pied suit la largeur courante, sans mémoire des tailles précédentes."""
    specs = [ModuleSpec(id="convert", name="Convert", tagline="Module factice.",
                        icon="info", entry="x:y", requires=("ffmpeg", "ffprobe"))]
    specs += [ModuleSpec(id=f"m{i}", name=f"OUTIL {i}", tagline="Module factice.",
                         icon="info", entry=f"x:y{i}", order=i + 1) for i in range(5)]
    win = make_atlas(specs)
    win.show()
    QTest.qWait(120)
    card = win.cards["convert"]
    themed_app.set_zoom(1.1)
    card.restyle()

    card.set_card_geometry(254, 5000)
    assert card._footer_wrapped is True
    card.set_card_geometry(282, 5000)
    assert card._footer_wrapped is False
    card.set_card_geometry(254, 5000)
    assert card._footer_wrapped is True

    # Mesurer une taille candidate ne doit pas modifier la carte affichée.
    before = (card._metrics, card._footer_wrapped, card.width(), card.height())
    card.content_height(220)
    card.content_height(400)
    assert (card._metrics, card._footer_wrapped, card.width(), card.height()) == before


def test_tool_cards_are_identical_whatever_the_previous_window_size(make_atlas):
    """Deux fenêtres arrivées à 1250×900 par des tailles différentes sont identiques."""
    specs = [ModuleSpec(id="convert", name="Convert",
                        tagline="Convertir audio, vidéo et images en lots, format et qualité réglables",
                        icon="gallery", entry="x:y", requires=("ffmpeg", "ffprobe"))]
    specs += [ModuleSpec(id=f"m{i}", name=f"Outil {i}", tagline="Module factice.",
                         icon="info", entry=f"x:y{i}", order=i + 1) for i in range(5)]

    win_a = make_atlas(specs)
    win_a.resize(700, 900)
    win_a.show()
    QTest.qWait(200)
    win_a.resize(1250, 900)
    QTest.qWait(250)

    win_b = make_atlas(specs)
    win_b.resize(1600, 1000)
    win_b.show()
    QTest.qWait(200)
    win_b.resize(1250, 900)
    QTest.qWait(250)

    def snapshot(window):
        return (window._card_columns, [
            (card.spec.id, card.width(), card.height(), card._footer_wrapped,
             card.layout().contentsMargins().left(), card.layout().contentsMargins().top(),
             card.name_label.font().pointSizeF())
            for card in window._card_order if card._card_size is not None])

    assert snapshot(win_a) == snapshot(win_b)


def test_hovered_icon_keeps_animating_when_the_window_is_resized(make_atlas, monkeypatch):
    """Le redimensionnement change la taille de l'icône sans couper son animation."""
    monkeypatch.setattr("azimut.ui.icons.motion_enabled", lambda: True)
    specs = [ModuleSpec(id="fa", name="FA", tagline="Module factice.",
                        icon="search", entry="x:y")]
    specs += [_spec(f"m{i}", i + 1) for i in range(5)]
    win = make_atlas(specs)
    win.resize(1250, 900)
    win.show()
    QTest.qWait(180)
    card = win.cards["fa"]
    card._start_icon_loop()
    QTest.qWait(60)
    assert card._icon_anim.state() == QAbstractAnimation.State.Running
    before_px = card._icon_px

    win.resize(1600, 1000)
    QTest.qWait(250)
    assert card._icon_px != before_px
    assert card._icon_anim.state() == QAbstractAnimation.State.Running


def test_a_stretched_hint_does_not_shrink_the_cards(make_atlas):
    """Seuls le texte et la largeur de la consigne comptent, pas son étirement."""
    win = make_atlas([_spec(f"m{i}", i) for i in range(6)])
    win.resize(1250, 900)
    win.show()
    QTest.qWait(150)
    card = next(iter(win.cards.values()))
    before = (card.width(), card.height())

    # L'étiquette s'étire dans la page tant que la grille n'a pas pris sa place.
    win.tools_hint.resize(win.tools_hint.width(), before[1] + 200)
    win._fitted_cards = None
    win._fit_tools_cards()
    QTest.qWait(120)
    assert (card.width(), card.height()) == before


def test_tools_page_shares_the_active_tab_surface(make_atlas):
    """La page des outils reprend la surface de l'onglet : plus de bande sombre sous celui-ci."""
    from PySide6.QtGui import QPalette

    from azimut.ui.theme import token

    win = make_atlas([_spec("fa")])
    for widget in (win.tools_home.viewport(), win.tools_home.widget()):
        assert widget.autoFillBackground()
        assert widget.palette().color(QPalette.ColorRole.Base).name() == token("surface")


def test_tool_cards_light_up_gently_on_hover(make_atlas, monkeypatch):
    """Les cartes reprennent le voile et le halo des boutons de page, sans suivi du curseur."""
    from azimut.ui.glass import GlassFrame

    win = make_atlas([_spec("fa")])
    # Le test simule Enter sans déplacer le curseur : le recalage automatique de la
    # grille (fit différé) éteindrait sinon le halo au premier passage de la boucle.
    monkeypatch.setattr(win, "_resync_card_hover", lambda: None)
    win.show()
    QTest.qWait(120)
    card = next(iter(win.cards.values()))
    assert isinstance(card, GlassFrame)
    assert card.property("glass") is True
    assert card.property("flat") is False
    assert card.property("interactive") is False
    assert card._glass_surface == "glass_card"
    assert card._glass_interactive is False
    # Le reflet guidé par le curseur reste coupé ; le halo fixe est actif.
    assert card._glass_hover_glow is True
    assert card._glass_pointer_set is False

    before = card.grab().toImage()
    QApplication.sendEvent(card, QEvent(QEvent.Type.Enter))
    QTest.qWait(260)
    assert card._hover.value > 0.9
    assert card.grab().toImage() != before

    # Le halo se recale quand on lui dit quel widget est sous le curseur (défilement).
    card.sync_hover(card.tagline_label)
    QTest.qWait(260)
    assert card._hover.value > 0.9
    card.sync_hover(win)
    QTest.qWait(260)
    assert card._hover.value < 0.1

    card.hide()
    assert card._hover.value == 0.0


def test_scrolling_the_tools_page_rechecks_every_card_hover(make_atlas, monkeypatch):
    """Le défilement de la grille recale le halo, même sans Enter ni Leave."""
    from azimut.ui.glass import GlassFrame

    win = make_atlas([_spec("fa")])
    cards = list(win.cards.values())
    checked: list[object] = []
    monkeypatch.setattr(GlassFrame, "sync_hover",
                        lambda self, under=None: checked.append((self, under)))
    win.tools_home.verticalScrollBar().valueChanged.emit(1)
    assert {self for self, _ in checked} == set(cards)


def test_tool_card_hover_stays_visible_with_reduced_transparency(make_atlas, monkeypatch):
    """Le repli opaque garde un voile de survol lisible, sans halo translucide."""
    from azimut.ui.theme import ThemeManager

    monkeypatch.setattr(ThemeManager.instance(), "reduce_transparency", lambda: True)
    win = make_atlas([_spec("fa")])
    card = next(iter(win.cards.values()))
    card._hover.value = 0.0
    card.update()
    QApplication.processEvents()
    before = card.grab().toImage()
    card._hover.value = 1.0
    card.update()
    QApplication.processEvents()
    assert card.grab().toImage() != before


def test_tools_tab_bar_follows_the_header(make_atlas):
    """Agencement unique : une rangée de navigation dans l'en-tête, puis les onglets."""
    win = make_atlas([_spec("fa")])
    win.show()
    QApplication.processEvents()
    assert win.page_switch.parentWidget() is win.header_nav_host
    bar = win.tools_page.tabBar()
    header_bottom = win.header_bar.mapTo(win, QPoint(0, win.header_bar.height())).y()
    bar_top = bar.mapTo(win, QPoint(0, 0)).y()
    assert 10 <= bar_top - header_bottom <= 14          # 12 px de respiration


def test_page_navigation_replaces_the_header_shortcuts(make_atlas):
    win = make_atlas([_spec("fa")])
    assert not hasattr(win, "tips_button") and not hasattr(win, "prefs_button")
    assert all(button.objectName() == "AtlasPageButton" for button in win.page_buttons.values())
    assert not hasattr(win, "theme_button")          # le thème se règle dans Préférences


def test_focus_ring_follows_the_focus_reason(make_atlas):
    """Tab allume l'anneau, un clic souris l'éteint (le focus reste pourtant sur la carte)."""
    from azimut.ui.theme import install_focus_ring_filter

    app = QApplication.instance()
    install_focus_ring_filter(app)
    win = make_atlas([_spec("fa")])
    win.show()
    win.activateWindow()
    app.processEvents()
    card = win.cards["fa"]

    card.setFocus(Qt.FocusReason.TabFocusReason)
    app.processEvents()
    assert card.hasFocus()
    assert card.property("keyboardFocus") is True

    card.clearFocus()
    app.processEvents()
    assert card.property("keyboardFocus") is False

    card.setFocus(Qt.FocusReason.MouseFocusReason)
    app.processEvents()
    assert card.hasFocus()
    assert card.property("keyboardFocus") is False


def test_clicking_a_keyboard_focused_card_clears_the_ring(make_atlas, monkeypatch):
    """Déjà focalisée au clavier, la carte ne reçoit pas de FocusIn : le clic doit éteindre l'anneau."""
    monkeypatch.setattr(atlas_window, "load_window_class", lambda spec: FakeWindow)
    win = make_atlas([_spec("fa")])
    win.show()
    win.activateWindow()
    QApplication.processEvents()
    card = win.cards["fa"]
    card.setFocus(Qt.FocusReason.TabFocusReason)
    QApplication.processEvents()
    assert card.property("keyboardFocus") is True

    QTest.mouseClick(card, Qt.MouseButton.LeftButton)
    QApplication.processEvents()
    assert card.property("keyboardFocus") is False
    assert win.tools_page.count() == 2          # le clic ouvre bien l'onglet


def test_opening_a_module_moves_focus_off_the_card(make_atlas, monkeypatch):
    monkeypatch.setattr(atlas_window, "load_window_class", lambda spec: FakeWindow)
    win = make_atlas([_spec("fa")])
    win.show()
    win.activateWindow()
    QApplication.processEvents()
    card = win.cards["fa"]
    card.setFocus(Qt.FocusReason.TabFocusReason)
    QApplication.processEvents()
    assert card.hasFocus()

    win.open_module("fa")
    QApplication.processEvents()
    assert win.tools_page.tabBar().hasFocus()
    assert card.property("keyboardFocus") is False


def test_header_compacts_when_a_module_tab_is_open(make_atlas, monkeypatch):
    monkeypatch.setattr(atlas_window, "load_window_class", lambda spec: FakeWindow)
    win = make_atlas([_spec("fa")])
    area = win.screen().availableGeometry()
    expected = fit_to_screen(win.DEFAULT_WIDTH, win.DEFAULT_HEIGHT, (area.width(), area.height()))
    assert (win.size().width(), win.size().height()) == expected
    win.show()
    QApplication.processEvents()
    assert win.title_label.text() == "Azimut"
    assert win.header_bar.width() == win.header_host.width()
    assert win.header_bar.height() == win.HEADER_WORDMARK + 2 * win.HEADER_VPAD
    assert win.page_switch.parentWidget() is win.header_nav_host

    win.open_module("fa")
    QTest.qWait(win.HEADER_ANIMATION_MS + 30)
    assert win._header_compact
    assert win.logo_label.width() == win.HEADER_COMPACT
    assert win.title_label.font().pixelSize() == win.HEADER_TITLE_COMPACT
    assert win.title_label.font().family() == "Azimut Brand"
    assert win.title_label.text() == "Azimut"
    assert win.title_label.graphicsEffect() is None
    assert win.header_bar.height() == win.HEADER_COMPACT + 2 * win.HEADER_VPAD_COMPACT
    # En agencement regroupé, la barre garde toute la largeur : la navigation y tient.
    assert win.header_bar.width() == win.header_host.width()
    assert win.subtitle_label.isHidden() and win.version_label.isHidden()
    assert win.page_switch.parentWidget() is win.header_nav_host

    # La largeur reste pleine quand la fenêtre est redimensionnée.
    win.resize(1200, 820)
    QApplication.processEvents()
    assert win.header_bar.width() == win.header_host.width()

    win._close_module_tab(1)
    QTest.qWait(win.HEADER_ANIMATION_MS + 30)
    assert not win._header_compact
    assert win.logo_label.width() == win.HEADER_WORDMARK
    assert win.title_label.font().pixelSize() == win.HEADER_TITLE
    assert win.title_label.font().family() == "Azimut Brand"
    assert win.title_label.text() == "Azimut"
    assert win.title_label.graphicsEffect() is None
    assert win.header_bar.width() == win.header_host.width()
    assert win.header_bar.height() == win.HEADER_WORDMARK + 2 * win.HEADER_VPAD
    assert win.page_switch.parentWidget() is win.header_nav_host
    # À 1200 px, le sous-titre et la version retrouvent leur place.
    assert not win.subtitle_label.isHidden() and not win.version_label.isHidden()


def test_page_selector_stays_anchored_in_the_header(make_atlas, monkeypatch):
    """Le sélecteur ne change jamais de parent : le compactage ne provoque pas de saut."""
    monkeypatch.setattr(atlas_window, "load_window_class", lambda spec: FakeWindow)
    win = make_atlas([_spec("fa")])
    win.show()
    QApplication.processEvents()
    win.open_module("fa")
    win._header_animation.stop()
    selector = win.page_switch
    x, width = selector.x(), selector.width()

    for progress in (0.0, 0.25, 0.5, 0.75, 0.9, 1.0):
        win._apply_header_progress(progress)
        QApplication.processEvents()
        assert selector.parentWidget() is win.header_nav_host
        assert selector.x() == x and selector.width() == width
        switch_rect = QRect(selector.mapTo(win, QPoint(0, 0)), selector.size())
        bar_rect = QRect(win.header_bar.mapTo(win, QPoint(0, 0)), win.header_bar.size())
        assert bar_rect.contains(switch_rect), progress


def test_notifications_use_the_free_center_of_the_header(make_atlas, monkeypatch):
    """Les capsules naissent entre le nom et la navigation, pas au-dessus de l'en-tête."""
    monkeypatch.setattr(atlas_window, "load_window_class", lambda spec: FakeWindow)
    win = make_atlas([_spec("fa")])
    win.resize(1200, 820)
    win.show()
    QApplication.processEvents()
    win.open_module("fa")
    QTest.qWait(win.HEADER_ANIMATION_MS + 30)

    lane = win.notification_lane
    lane_x = lane.mapTo(win, QPoint(0, 0)).x()
    title_right = win.title_label.mapTo(win, QPoint(win.title_label.width(), 0)).x()
    switch_x = win.page_switch.mapTo(win, QPoint(0, 0)).x()
    assert lane.width() > 300 and title_right <= lane_x < switch_x

    toast = notify_window(win._windows["fa"], "FA", "Traitement terminé.")
    QApplication.processEvents()
    assert toast.parentWidget() is lane and toast.inline and toast.is_animating()
    assert toast.geometry() == lane.rect()
    toast.dismiss()

    win.resize(851, 744)                      # encore assez de place pour la capsule
    QTest.qWait(100)
    narrow = notify_window(win._windows["fa"], "FA", "Traitement terminé.")
    QApplication.processEvents()
    assert narrow.parentWidget() is lane and narrow.inline
    narrow.dismiss()

    win.resize(776, 744)                      # le centre devient trop étroit : repli lisible
    QTest.qWait(100)
    fallback = notify_window(win._windows["fa"], "FA", "Traitement terminé.")
    QApplication.processEvents()
    assert fallback.parentWidget() is win.centralWidget() and not fallback.inline
    fallback.dismiss()


def test_sleep_guard_notification_follows_the_power_state(make_atlas, monkeypatch):
    state = {"active": False}
    monkeypatch.setattr(atlas_window.power, "is_active", lambda: state["active"])
    win = make_atlas([_spec("fa")])
    win.resize(1200, 900)
    win.show()
    QApplication.processEvents()
    win._sleep_guard_timer.stop()
    try:
        assert win.sleep_guard_notification is None
        # La capsule ne se place en ligne que si la voie de notification est déjà
        # disposée : sur Windows, un seul processEvents() ne suffit pas toujours.
        lane = win.notification_lane
        assert _wait_until(lambda: lane.isVisible() and lane.width() > 0)
        state["active"] = True
        win._sync_sleep_guard()
        QApplication.processEvents()
        notice = win.sleep_guard_notification
        assert notice is not None and notice.isVisibleTo(win.centralWidget())
        assert notice.is_expanded()
        assert _wait_until(lambda: not notice._entering and notice._progress >= 0.999)
        anchor = win.page_buttons[win.PAGE_TOOLS]
        notice_right = notice.mapTo(win.centralWidget(), QPoint(notice.width(), 0)).x()
        anchor_left = anchor.mapTo(win.centralWidget(), QPoint(0, 0)).x()
        assert notice_right < anchor_left
        assert anchor_left - notice_right <= 12
        # Selon les métriques de police, la capsule peut légitimement retomber sur la
        # carte flottante ; la voie n'est vérifiée que lorsqu'elle est en ligne.
        if notice._inline:
            lane_rect = lane.rect().translated(lane.mapTo(win.centralWidget(), QPoint(0, 0)))
            assert lane_rect.contains(notice.geometry())
        assert not notice.grab().isNull()

        state["active"] = False
        win._sync_sleep_guard()
        QApplication.processEvents()
        assert notice.is_closing() and notice.isVisible()
        assert _wait_until(lambda: not notice.isVisible())
        assert not notice.is_closing()
    finally:
        win.close()


@pytest.mark.parametrize(("width", "height", "zoom", "open_module", "sleep_stays_open"), [
    (1250, 900, 1.0, False, False),
    (1200, 900, 1.25, True, False),
    (1250, 900, 1.0, True, True),
])
def test_toast_and_sleep_guard_never_overlap(make_atlas, themed_app, monkeypatch,
                                              width, height, zoom, open_module,
                                              sleep_stays_open):
    """Le toast et le témoin de veille partagent le couloir sans jamais se recouvrir."""
    state = {"active": False}
    monkeypatch.setattr(atlas_window.power, "is_active", lambda: state["active"])
    monkeypatch.setattr(atlas_window, "load_window_class", lambda spec: FakeWindow)
    themed_app.set_zoom(zoom)
    win = make_atlas([_spec("fa")])
    win.resize(width, height)
    win.show()
    QApplication.processEvents()
    win._sleep_guard_timer.stop()
    try:
        if open_module:
            win.open_module("fa")
            QTest.qWait(win.HEADER_ANIMATION_MS + 30)
        lane = win.notification_lane
        assert _wait_until(lambda: lane.isVisible() and lane.width() > 0)
        state["active"] = True
        win._sync_sleep_guard()
        QApplication.processEvents()
        notice = win.sleep_guard_notification
        assert notice is not None
        notice.auto_collapse_ms = 60000
        assert _wait_until(lambda: not notice._entering and notice._progress >= 0.999)

        origin = win._windows["fa"] if open_module else win
        toast = notify_window(origin, "Traitement terminé",
                              "12 fichier(s) traité(s) · 0 erreur(s)")
        QApplication.processEvents()
        assert _wait_until(lambda: not notice._entering and (
            notice._progress >= 0.999 if sleep_stays_open else notice._progress == 0.0))
        assert notice.is_expanded() is sleep_stays_open

        central = win.centralWidget()
        lane_rect = _rect_in(lane, central)
        notice_rect = _rect_in(notice, central)
        pill = _toast_pill_rect(toast, central)
        for rect in (notice_rect, pill):
            assert rect[0] >= lane_rect[0] - 1
            assert rect[0] + rect[2] <= lane_rect[0] + lane_rect[2] + 1
            assert rect[1] >= lane_rect[1] - 1
            assert rect[1] + rect[3] <= lane_rect[1] + lane_rect[3] + 1
        assert not _overlaps(pill, notice_rect)
    finally:
        state["active"] = False
        win._sync_sleep_guard()
        toast = getattr(win, "_azimut_notification", None)
        if toast is not None:
            toast.dismiss()
        win.close()


def test_sleep_guard_uses_the_right_of_its_anchor_in_rtl(make_atlas, monkeypatch):
    """En lecture droite-gauche, le témoin et le toast passent de l'autre côté du bouton."""
    state = {"active": False}
    monkeypatch.setattr(atlas_window.power, "is_active", lambda: state["active"])
    win = make_atlas([_spec("fa")])
    win.resize(1250, 900)
    win.show()
    QApplication.processEvents()
    win._sleep_guard_timer.stop()
    try:
        win.setLayoutDirection(Qt.LayoutDirection.RightToLeft)
        QTest.qWait(120)
        lane = win.notification_lane
        assert _wait_until(lambda: lane.isVisible() and lane.width() > 0)
        state["active"] = True
        win._sync_sleep_guard()
        QApplication.processEvents()
        notice = win.sleep_guard_notification
        assert notice is not None
        notice.auto_collapse_ms = 60000
        assert _wait_until(lambda: not notice._entering and notice._progress >= 0.999)

        central = win.centralWidget()
        anchor_rect = _rect_in(win.page_buttons[win.PAGE_TOOLS], central)
        lane_rect = _rect_in(lane, central)
        notice_rect = _rect_in(notice, central)
        assert notice._inline
        assert anchor_rect[0] + anchor_rect[2] <= lane_rect[0]
        assert notice_rect[0] >= anchor_rect[0] + anchor_rect[2]
        assert notice_rect[0] <= anchor_rect[0] + anchor_rect[2] + 12
        assert notice_rect[0] + notice_rect[2] <= lane_rect[0] + lane_rect[2]
        assert lane_rect[0] <= notice_rect[0]

        toast = notify_window(win, "Traitement terminé",
                              "12 fichier(s) traité(s) · 0 erreur(s)")
        QApplication.processEvents()
        assert _wait_until(lambda: not notice._entering)
        notice_rect = _rect_in(notice, central)
        pill = _toast_pill_rect(toast, central)
        assert not _overlaps(pill, notice_rect)
        assert pill[0] >= lane_rect[0] - 1
        assert pill[0] + pill[2] <= lane_rect[0] + lane_rect[2] + 1
    finally:
        state["active"] = False
        win._sync_sleep_guard()
        toast = getattr(win, "_azimut_notification", None)
        if toast is not None:
            toast.dismiss()
        win.setLayoutDirection(Qt.LayoutDirection.LeftToRight)
        win.close()


def test_sleep_guard_bounce_stays_inside_the_lane(make_atlas, monkeypatch):
    """Le rebond d'ouverture du témoin ne déborde jamais du couloir de notification."""
    state = {"active": False}
    monkeypatch.setattr(atlas_window.power, "is_active", lambda: state["active"])
    win = make_atlas([_spec("fa")])
    win.resize(1250, 900)
    win.show()
    QApplication.processEvents()
    win._sleep_guard_timer.stop()
    try:
        lane = win.notification_lane
        assert _wait_until(lambda: lane.isVisible() and lane.width() > 0)
        state["active"] = True
        win._sync_sleep_guard()
        notice = win.sleep_guard_notification
        assert notice is not None
        central = win.centralWidget()
        lane_rect = _rect_in(lane, central)
        peak = 0.0
        deadline = time.monotonic() + 1.5
        while time.monotonic() < deadline:
            QApplication.processEvents()
            QTest.qWait(10)
            if notice.isVisible():
                peak = max(peak, notice._progress)
                rect = _rect_in(notice, central)
                assert rect[0] >= lane_rect[0] - 1
                assert rect[0] + rect[2] <= lane_rect[0] + lane_rect[2] + 1
                assert rect[1] >= lane_rect[1] - 1
                assert rect[1] + rect[3] <= lane_rect[1] + lane_rect[3] + 1
            if peak > 1.02 and not notice._entering:
                break
        assert peak > 1.02, "le ressort d'ouverture doit dépasser sa cible"
    finally:
        state["active"] = False
        win._sync_sleep_guard()
        win.close()


def test_narrow_module_stacks_sleep_card_and_free_toast_below_header(
        make_atlas, monkeypatch):
    """Sans place dans le couloir, la carte de veille et le toast libérés passent sous l'en-tête."""
    state = {"active": False}
    monkeypatch.setattr(atlas_window.power, "is_active", lambda: state["active"])
    monkeypatch.setattr(atlas_window, "load_window_class", lambda spec: FakeWindow)
    win = make_atlas([_spec("fa")])
    win.resize(776, 744)
    win.show()
    QApplication.processEvents()
    win._sleep_guard_timer.stop()
    try:
        win.open_module("fa")
        QTest.qWait(win.HEADER_ANIMATION_MS + 30)
        assert _wait_until(lambda: win.notification_lane.isVisible())
        assert win.notification_lane.width() < 120
        state["active"] = True
        win._sync_sleep_guard()
        QApplication.processEvents()
        notice = win.sleep_guard_notification
        assert notice is not None
        notice.auto_collapse_ms = 60000
        assert _wait_until(lambda: not notice._entering and notice._progress >= 0.999)

        central = win.centralWidget()
        header_bottom = win.header_bar.mapTo(central, QPoint(0, win.header_bar.height())).y()
        assert not notice._inline and notice.is_expanded()
        notice_rect = _rect_in(notice, central)
        assert notice_rect[1] >= header_bottom + 8

        toast = notify_window(win._windows["fa"], "Convert",
                              "3 fichier(s) traité(s) · 0 erreur(s)")
        QApplication.processEvents()
        assert toast.parentWidget() is central and not toast.inline
        pill = _toast_pill_rect(toast, central)
        z = toast._metrics()[0]
        assert pill[1] - toast.SPOUT * z >= notice_rect[1] + notice_rect[3] + 12 - 0.5
        assert not _overlaps(pill, notice_rect)
        assert win.grab() is not None
    finally:
        state["active"] = False
        win._sync_sleep_guard()
        toast = getattr(win, "_azimut_notification", None)
        if toast is not None:
            toast.dismiss()
        win.close()


def test_page_navigation_is_always_in_the_header(make_atlas, themed_app):
    """L'option a disparu : le sélecteur reste dans l'en-tête, même étroit et zoomé."""
    themed_app.set_zoom(1.5)
    win = make_atlas([_spec("fa")])
    win.resize(850, 800)
    win.show()
    QTest.qWait(120)

    labels: list[str] = []
    for top_action in win.menuBar().actions():
        menu = top_action.menu()
        if menu is not None:
            labels += [action.text() for action in menu.actions()]
    assert "Navigation dans l'en-tête" not in labels
    assert not hasattr(win, "top_layout_action")
    assert not hasattr(win, "page_bar_host")
    assert win.page_switch.parentWidget() is win.header_nav_host
    assert win.header_nav_host.isVisible()
    cell = QRect(win.page_switch.mapTo(win, QPoint(0, 0)), win.page_switch.size())
    header = QRect(win.header_bar.mapTo(win, QPoint(0, 0)), win.header_bar.size())
    assert header.contains(cell), (cell, header)


def test_default_opening_at_100_percent_keeps_the_computed_width(make_atlas, themed_app, monkeypatch):
    """Ouverture par défaut, échelle 100 % : la fenêtre garde la taille calculée pour l'écran.

    Au démarrage, ``create_app()`` applique le zoom mémorisé dans les préférences — 100 %
    par défaut — avant de construire la fenêtre : aucun redimensionnement ne doit suivre.
    """
    monkeypatch.setattr(atlas_mod, "fit_to_screen", lambda w, h, avail: (w, h))
    assert Preferences.instance().get("zoom", 1.0) == pytest.approx(1.0)   # échelle par défaut
    themed_app.set_zoom(1.0)
    win = make_atlas([_spec("fa")])
    win.show()
    QTest.qWait(120)

    assert themed_app.zoom() == pytest.approx(1.0)
    assert win.width() == win.DEFAULT_WIDTH
    assert win.header_nav_host.isVisible()
    assert win.page_switch.parentWidget() is win.header_nav_host


def test_window_takes_the_zoom_remembered_for_the_screen_it_is_on(make_atlas, themed_app, monkeypatch):
    """Déplacer la fenêtre sur un autre écran reprend le zoom mémorisé pour cet écran."""
    monkeypatch.setattr("azimut.ui.theme._screen_density", lambda *_args: None)
    manager = themed_app
    portable = types.SimpleNamespace(name=lambda: "Portable", devicePixelRatio=lambda: 2.0)
    externe = types.SimpleNamespace(name=lambda: "Externe", devicePixelRatio=lambda: 1.0)
    manager.activate_screen(portable)
    manager.set_zoom(1.1)
    win = make_atlas([_spec("fa")])
    win.show()
    QTest.qWait(60)                          # l'affichage bascule sur l'écran de la fenêtre

    manager.activate_screen(externe)          # écran jamais vu : repli 100 %
    manager.set_zoom(1.25)                    # réglage propre à cet écran
    font_before = QApplication.instance().font().pointSizeF()

    win._follow_screen(portable)              # la fenêtre revient sur le portable
    assert manager.zoom() == pytest.approx(1.1)
    assert QApplication.instance().font().pointSizeF() < font_before   # elle a bien suivi

    # L'événement Qt de changement d'écran réévalue bien le zoom (écran inconnu : 100 %).
    QApplication.sendEvent(win, QEvent(QEvent.Type.ScreenChangeInternal))
    assert manager.zoom() == pytest.approx(1.0)


def test_page_navigation_stays_in_the_header_with_a_wide_module(make_atlas, themed_app, monkeypatch):
    """Un module large ne pousse pas le sélecteur hors de l'en-tête à 90 %.

    Mesuré sur un MacBook en plein écran : 150 %, ouverture d'un outil, puis 90 %
    plaçait « Outils / Conseils / Préférences » en bas à gauche, hors de la barre
    Azimut. Le minimum de la fenêtre comptait la largeur du module ouvert (≈ 1 470 px).
    L'en-tête doit rester le seul propriétaire du sélecteur.
    """

    class WideWindow(FakeWindow):
        def __init__(self, spec, parent=None):
            super().__init__(spec, parent)
            self.setMinimumSize(1800, 700)

    monkeypatch.setattr(atlas_window, "load_window_class", lambda spec: WideWindow)
    themed_app.set_zoom(1.5)
    win = make_atlas([_spec("fa")])
    win.resize(1400, 860)
    # Plein écran : la fenêtre garde la largeur de l'écran, même si le module ouvert
    # réclame davantage. Sans ce plafond, Qt élargirait la fenêtre à 1 852 px et le
    # test ne reproduirait plus le cas mesuré (1 440 px, minimum du module 1 470 px).
    win.setFixedWidth(1400)
    win.show()
    QTest.qWait(80)
    win.open_module("fa")
    QTest.qWait(win.HEADER_ANIMATION_MS + 60)

    themed_app.set_zoom(0.9)
    QTest.qWait(120)

    assert win.width() == 1400
    assert win.page_switch.parentWidget() is win.header_nav_host
    assert win.header_nav_host.isVisible()
    cell = QRect(win.page_switch.mapTo(win, QPoint(0, 0)), win.page_switch.size())
    header = QRect(win.header_bar.mapTo(win, QPoint(0, 0)), win.header_bar.size())
    assert header.contains(cell), (cell, header)


def test_saved_classic_layout_is_ignored_at_startup(make_atlas):
    """Une ancienne préférence « classic » ne remet plus la barre sous l'en-tête."""
    Preferences.instance().set("top_layout", "classic")
    try:
        win = make_atlas([_spec("fa")])
        win.show()
        QApplication.processEvents()
        assert win.page_switch.parentWidget() is win.header_nav_host
        assert win.header_nav_host.isVisible()
    finally:
        Preferences.instance().set("top_layout", "merged")


def test_header_details_hide_when_width_is_missing(make_atlas):
    win = make_atlas([_spec("fa")])
    win.resize(1200, 820)
    win.show()
    QApplication.processEvents()
    assert not win.subtitle_label.isHidden()
    win.resize(1000, 820)
    QApplication.processEvents()
    assert win.subtitle_label.isHidden() and win.version_label.isHidden()
    win.resize(1200, 820)
    QApplication.processEvents()
    assert not win.subtitle_label.isHidden()


def test_header_subtitle_is_never_clipped(make_atlas):
    """Le sous-titre occupe sa largeur naturelle, ou disparaît : jamais coupé en plein mot."""
    win = make_atlas([_spec("fa")])
    win.resize(1200, 820)
    win.show()
    QApplication.processEvents()
    label = win.subtitle_label
    assert not label.isHidden()
    assert label.width() >= label.sizeHint().width()

    win.resize(1000, 820)
    QApplication.processEvents()
    assert label.isHidden()

    win.resize(1200, 820)
    QApplication.processEvents()
    assert not label.isHidden()
    assert label.width() >= label.sizeHint().width()


def test_header_and_tab_animations_share_the_same_timeline(make_atlas):
    """L'en-tête et la capsule d'onglet partent ensemble et se stabilisent ensemble."""
    win = make_atlas([_spec("fa")])
    bar = win.tools_page.tabBar()
    assert win.HEADER_ANIMATION_MS == bar.DURATION + bar.PAGE_SETTLE_MS
    assert win._header_animation.easingCurve().type() == bar._animation.easingCurve().type()


def test_header_title_stays_azimut_while_compacting(make_atlas):
    """Le titre ne change plus de mot pendant le compactage de l'en-tête."""
    win = make_atlas([_spec("fa")])
    for progress in (0.0, 0.25, 0.5, 0.75, 1.0):
        win._apply_header_progress(progress)
        assert win.title_label.text() == "Azimut"
        assert win.title_label.graphicsEffect() is None


def _wait_until(predicate, timeout_ms: int = 3000) -> bool:
    """Attend qu'une condition devienne vraie, avec une borne de temps.

    Les animations Qt suivent l'horloge murale : un ``QTest.qWait`` fixe suppose un
    runner rapide et échoue dès qu'il est chargé.
    """
    app = QApplication.instance()
    deadline = time.monotonic() + timeout_ms / 1000
    while time.monotonic() < deadline:
        if app is not None:
            app.processEvents()
        if predicate():
            return True
        QTest.qWait(10)
    return False


def _drag_tab(bar, start: QPoint, end: QPoint, steps: int = 16, on_step=None) -> None:
    """Simule un vrai glisser de souris sur la barre d'onglets (bouton maintenu)."""
    app = QApplication.instance()
    global_start = bar.mapToGlobal(start)
    app.sendEvent(bar, QMouseEvent(
        QEvent.Type.MouseButtonPress, QPointF(start), QPointF(global_start),
        Qt.MouseButton.LeftButton, Qt.MouseButton.LeftButton, Qt.KeyboardModifier.NoModifier))
    for step in range(1, steps + 1):
        point = start + (end - start) * step / steps
        app.sendEvent(bar, QMouseEvent(
            QEvent.Type.MouseMove, QPointF(point), QPointF(bar.mapToGlobal(point)),
            Qt.MouseButton.NoButton, Qt.MouseButton.LeftButton, Qt.KeyboardModifier.NoModifier))
        app.processEvents()
        if on_step is not None:
            on_step(step)
    app.sendEvent(bar, QMouseEvent(
        QEvent.Type.MouseButtonRelease, QPointF(end), QPointF(bar.mapToGlobal(end)),
        Qt.MouseButton.LeftButton, Qt.MouseButton.NoButton, Qt.KeyboardModifier.NoModifier))
    app.processEvents()


def test_tools_home_tab_stays_fixed_when_grabbed_or_pushed(make_atlas, monkeypatch):
    monkeypatch.setattr(atlas_window, "load_window_class", lambda spec: FakeWindow)
    win = make_atlas([_spec("fa"), _spec("fb", 20)])
    win.open_module("fa")
    win.open_module("fb")
    win.show()
    QApplication.processEvents()
    bar = win.tools_page.tabBar()
    before = [bar.tabText(index) for index in range(bar.count())]

    _drag_tab(bar, bar.tabRect(0).center(), bar.tabRect(2).center())
    assert [bar.tabText(index) for index in range(bar.count())] == before

    _drag_tab(bar, bar.tabRect(1).center(), bar.tabRect(0).center())
    assert bar.tabText(0) == "Tous les outils"
    assert [bar.tabText(index) for index in range(bar.count())] == before

    # Les modules, eux, restent réordonnables entre eux après l'onglet fixe.
    _drag_tab(bar, bar.tabRect(2).center(), bar.tabRect(1).center())
    assert bar.tabText(0) == "Tous les outils"
    assert [bar.tabText(index) for index in range(bar.count())] == [before[0], before[2], before[1]]


def _shift_click_tab(bar, index: int) -> None:
    """Maj+clic sur un onglet, sans changer l'onglet actif."""
    QTest.mouseClick(bar, Qt.MouseButton.LeftButton, Qt.KeyboardModifier.ShiftModifier,
                     bar.tabRect(index).center())
    QApplication.processEvents()


def test_shift_click_selects_a_range_without_switching_tabs(make_atlas, monkeypatch):
    monkeypatch.setattr(atlas_window, "load_window_class", lambda spec: FakeWindow)
    win = make_atlas([_spec("fa"), _spec("fb", 20), _spec("fc", 30), _spec("fd", 40)])
    for module_id in ("fa", "fb", "fc", "fd"):
        win.open_module(module_id)
    win.resize(1200, 820)
    win.show()
    QApplication.processEvents()
    bar = win.tools_page.tabBar()

    QTest.mouseClick(bar, Qt.MouseButton.LeftButton, pos=bar.tabRect(2).center())
    QApplication.processEvents()
    assert win.tools_page.currentIndex() == 2
    _shift_click_tab(bar, 3)

    assert win.tools_page.currentIndex() == 2
    assert bar.selected_ids() == ["fb", "fc"]
    assert bar.selection_count() == 2
    assert bar._selection_animating or bar._selection_progress == 1.0
    assert _wait_until(lambda: not bar._selection_animating)   # fin de l'animation de la plage
    assert bar._selection_rect.width() > bar._tab_rect(2).width()


def test_a_normal_click_collapses_the_multiple_selection(make_atlas, monkeypatch):
    monkeypatch.setattr(atlas_window, "load_window_class", lambda spec: FakeWindow)
    win = make_atlas([_spec("fa"), _spec("fb", 20), _spec("fc", 30)])
    for module_id in ("fa", "fb", "fc"):
        win.open_module(module_id)
    win.show()
    QApplication.processEvents()
    bar = win.tools_page.tabBar()
    _shift_click_tab(bar, 1)
    assert bar.selection_count() == 3

    QTest.mouseClick(bar, Qt.MouseButton.LeftButton, pos=bar.tabRect(2).center())
    QApplication.processEvents()
    assert bar.selection_count() == 0


def test_close_button_closes_the_selected_group(make_atlas, monkeypatch):
    monkeypatch.setattr(atlas_window, "load_window_class", lambda spec: FakeWindow)
    win = make_atlas([_spec("fa"), _spec("fb", 20), _spec("fc", 30), _spec("fd", 40)])
    for module_id in ("fa", "fb", "fc", "fd"):
        win.open_module(module_id)
    win.show()
    QApplication.processEvents()
    bar = win.tools_page.tabBar()
    QTest.mouseClick(bar, Qt.MouseButton.LeftButton, pos=bar.tabRect(2).center())
    _shift_click_tab(bar, 1)
    assert bar.selected_ids() == ["fa", "fb"]

    close = bar.tabButton(2, QTabBar.ButtonPosition.RightSide)
    assert close.is_active()
    assert "2 onglets" in close.toolTip()
    close.click()
    QApplication.processEvents()

    assert [bar.tabText(index) for index in range(bar.count())] == ["Tous les outils", "FC", "FD"]
    assert set(win._windows) == {"fc", "fd"}
    assert bar.selection_count() == 0


def test_delete_key_closes_the_selected_group(make_atlas, monkeypatch):
    monkeypatch.setattr(atlas_window, "load_window_class", lambda spec: FakeWindow)
    win = make_atlas([_spec("fa"), _spec("fb", 20), _spec("fc", 30)])
    for module_id in ("fa", "fb", "fc"):
        win.open_module(module_id)
    win.show()
    QApplication.processEvents()
    bar = win.tools_page.tabBar()
    _shift_click_tab(bar, 1)
    assert bar.selection_count() == 3
    bar.setFocus()

    QTest.keyClick(bar, Qt.Key.Key_Delete)
    QApplication.processEvents()
    assert win.tools_page.count() == 1 and win.tools_page.tabText(0) == "Tous les outils"
    assert not win._windows


def test_delete_key_closes_the_active_tab(make_atlas, monkeypatch):
    """Un clic sur un onglet donne le focus à la barre : Suppr ferme cet onglet."""
    monkeypatch.setattr(atlas_window, "load_window_class", lambda spec: FakeWindow)
    win = make_atlas([_spec("fa"), _spec("fb", 20), _spec("fc", 30)])
    for module_id in ("fa", "fb", "fc"):
        win.open_module(module_id)
    win.resize(1200, 820)
    win.show()
    QApplication.processEvents()
    bar = win.tools_page.tabBar()

    QTest.mouseClick(bar, Qt.MouseButton.LeftButton, pos=bar.tabRect(2).center())
    QApplication.processEvents()
    assert bar.currentIndex() == 2
    assert bar.hasFocus()

    QTest.keyClick(bar, Qt.Key.Key_Delete)
    QApplication.processEvents()
    assert [bar.tabText(index) for index in range(bar.count())] == ["Tous les outils", "FA", "FC"]
    assert set(win._windows) == {"fa", "fc"}


def test_shift_arrows_select_then_delete_several_tabs(make_atlas, monkeypatch):
    """Maj+flèches sélectionne une plage d'onglets, que Suppr ferme ensuite."""
    monkeypatch.setattr(atlas_window, "load_window_class", lambda spec: FakeWindow)
    win = make_atlas([_spec("fa"), _spec("fb", 20), _spec("fc", 30)])
    for module_id in ("fa", "fb", "fc"):
        win.open_module(module_id)
    win.resize(1200, 820)
    win.show()
    QApplication.processEvents()
    bar = win.tools_page.tabBar()

    QTest.mouseClick(bar, Qt.MouseButton.LeftButton, pos=bar.tabRect(1).center())
    QApplication.processEvents()
    QTest.keyClick(bar, Qt.Key.Key_Right, Qt.KeyboardModifier.ShiftModifier)
    QTest.keyClick(bar, Qt.Key.Key_Right, Qt.KeyboardModifier.ShiftModifier)
    QApplication.processEvents()
    assert bar.currentIndex() == 3
    assert bar.selected_ids() == ["fa", "fb", "fc"]

    QTest.keyClick(bar, Qt.Key.Key_Delete)
    QApplication.processEvents()
    assert [bar.tabText(index) for index in range(bar.count())] == ["Tous les outils"]
    assert not win._windows


def test_dragging_a_selected_tab_moves_the_whole_group(make_atlas, monkeypatch):
    monkeypatch.setattr(atlas_window, "load_window_class", lambda spec: FakeWindow)
    win = make_atlas([_spec("fa"), _spec("fb", 20), _spec("fc", 30), _spec("fd", 40)])
    for module_id in ("fa", "fb", "fc", "fd"):
        win.open_module(module_id)
    win.resize(1200, 820)
    win.show()
    QApplication.processEvents()
    bar = win.tools_page.tabBar()
    QTest.mouseClick(bar, Qt.MouseButton.LeftButton, pos=bar.tabRect(2).center())
    _shift_click_tab(bar, 1)
    assert bar.selected_ids() == ["fa", "fb"]

    _drag_tab(bar, bar.tabRect(2).center(), bar.tabRect(4).center())

    texts = [bar.tabText(index) for index in range(bar.count())]
    assert texts[0] == "Tous les outils"
    first = texts.index("FA")
    assert texts.index("FB") == first + 1
    assert first > 1
    assert [text for text in texts[1:] if text not in ("FA", "FB")] == ["FC", "FD"]
    assert bar.selected_ids() == ["fa", "fb"]
    assert bar.tabText(bar.currentIndex()) == "FB"

    # Le groupe revient vers la gauche d'un seul bloc, en conservant son ordre.
    first = texts.index("FA")
    _drag_tab(bar, bar.tabRect(first + 1).center(), bar.tabRect(1).center())
    assert [bar.tabText(index) for index in range(bar.count())] == [
        "Tous les outils", "FA", "FB", "FC", "FD"]
    assert bar.selected_ids() == ["fa", "fb"]
    assert bar.tabText(bar.currentIndex()) == "FB"


def test_moving_a_selected_group_animates_the_tabs(make_atlas, monkeypatch):
    """Le bloc sélectionné glisse vers sa nouvelle place au lieu de sauter d'un coup."""
    monkeypatch.setattr(atlas_window, "load_window_class", lambda spec: FakeWindow)
    win = make_atlas([_spec("fa"), _spec("fb", 20), _spec("fc", 30)])
    for module_id in ("fa", "fb", "fc"):
        win.open_module(module_id)
    win.resize(1200, 820)
    win.show()
    QApplication.processEvents()
    bar = win.tools_page.tabBar()
    QTest.mouseClick(bar, Qt.MouseButton.LeftButton, pos=bar.tabRect(2).center())
    _shift_click_tab(bar, 1)
    assert bar.selected_ids() == ["fa", "fb"]
    bar._group_order = bar.selected_ids()
    bar._group_drag_current_id = "fb"

    bar._move_group_to(2)
    assert bar._move_animating and bar._move_shots
    QTest.qWait(60)
    QApplication.processEvents()
    mid = {tab_id: rect.x() for tab_id, rect in bar._displayed_cells().items()}
    final = {tab_id: rect.x() for tab_id, rect in bar._tab_cells().items()}
    assert any(mid[tab_id] != final[tab_id] for tab_id in final)     # en plein trajet

    QTest.qWait(bar.MOVE_DURATION + 40)
    QApplication.processEvents()
    assert not bar._move_animating
    assert {tab_id: rect.x() for tab_id, rect in bar._displayed_cells().items()} == final
    assert [bar.tabText(index) for index in range(bar.count())] == [
        "Tous les outils", "FC", "FA", "FB"]


def test_selected_group_stays_together_during_drag(make_atlas, monkeypatch):
    """Pendant le geste, les onglets sélectionnés restent un bloc compact."""
    monkeypatch.setattr(atlas_window, "load_window_class", lambda spec: FakeWindow)
    win = make_atlas([_spec("fa"), _spec("fb", 20), _spec("fc", 30), _spec("fd", 40)])
    for module_id in ("fa", "fb", "fc", "fd"):
        win.open_module(module_id)
    win.resize(1200, 820)
    win.show()
    QApplication.processEvents()
    bar = win.tools_page.tabBar()
    QTest.mouseClick(bar, Qt.MouseButton.LeftButton, pos=bar.tabRect(2).center())
    _shift_click_tab(bar, 1)
    assert bar.selected_ids() == ["fa", "fb"]

    snapshots: list[tuple[list[str], str]] = []

    def snapshot(_step: int) -> None:
        if bar._group_drag_moved:
            snapshots.append(([bar.tabText(index) for index in range(bar.count())],
                              bar.tabText(bar.currentIndex())))

    _drag_tab(bar, bar.tabRect(2).center(), bar.tabRect(4).center(), on_step=snapshot)

    assert snapshots
    for texts, current in snapshots:
        assert abs(texts.index("FA") - texts.index("FB")) == 1
        assert current == "FB"
    assert bar.selected_ids() == ["fa", "fb"]


def test_four_pages_and_default_tools(make_atlas):
    win = make_atlas([_spec("fa")])
    assert win.pages.count() == 4
    assert win.pages.currentIndex() == win.PAGE_TOOLS
    assert win.pages.currentWidget() is win.tools_page
    assert win.tools_page.count() == 1 and win.tools_page.tabText(0) == "Tous les outils"
    assert win.page_buttons[win.PAGE_TOOLS].isChecked()
    assert win.page_buttons[win.PAGE_TOOLS].property("kind") == "primary"
    assert [win.page_buttons[i].text() for i in range(4)] == [
        "Outils", "Journaux et historique", "Conseils", "Préférences"]

    for index, page in ((win.PAGE_ACTIVITY, win.dashboard),
                        (win.PAGE_TIPS, win.tips_page),
                        (win.PAGE_PREFERENCES, win.preferences_page)):
        win.page_buttons[index].click()
        assert win.pages.currentIndex() == index
        assert win.pages.currentWidget() is page
        assert win.page_buttons[index].isChecked()

    win.page_buttons[win.PAGE_TOOLS].click()
    assert win.pages.currentIndex() == win.PAGE_TOOLS


def test_secondary_pages_are_built_on_first_visit(make_atlas):
    """Conseils, Préférences et Journaux ne coûtent rien tant qu'on ne les ouvre pas."""
    win = make_atlas([_spec("fa")])
    assert win.pages.count() == 4
    placeholder = win.pages.widget(win.PAGE_TIPS)
    assert type(placeholder) is QWidget and placeholder is not win.tips_page

    page = win.tips_page
    assert win.pages.widget(win.PAGE_TIPS) is page
    assert win.tips_page is page                       # pas de reconstruction à la 2e lecture

    win.show_page(win.PAGE_PREFERENCES)
    assert win.pages.currentWidget() is win.preferences_page
    assert win.pages.widget(win.PAGE_PREFERENCES) is win.preferences_page

    win.show_page(win.PAGE_ACTIVITY)
    assert win.pages.currentWidget() is win.dashboard
    win.show_page(win.PAGE_TIPS)
    assert win.pages.currentWidget() is page


def test_page_switch_slides_content_with_the_spring(make_atlas):
    """Le contenu des quatre pages glisse au lieu de changer instantanément."""
    win = make_atlas([_spec("fa")])
    win.resize(1200, 820)
    win.show()
    QApplication.processEvents()
    assert win.pages.currentIndex() == win.PAGE_TOOLS

    win.show_page(win.PAGE_ACTIVITY)
    # L'onglet et le bouton sont déjà synchronisés, même pendant le trajet.
    assert win.pages.currentIndex() == win.PAGE_ACTIVITY
    assert win.pages.currentWidget() is win.dashboard
    assert win.pages.is_animating()
    # Le premier tick du QTimer (33 ms) peut être retardé sur une machine chargée :
    # attendre qu'il ait eu lieu, au lieu de supposer qu'il tombe dans les 100 ms.
    deadline = time.monotonic() + 0.5
    while win.pages.position() == 0.0 and time.monotonic() < deadline:
        QTest.qWait(5)
    assert win.pages.position() > 0.0
    assert win.pages.is_animating()
    assert win.dashboard.x() != 0          # pas encore posée sur la page
    QTest.qWait(850)
    QApplication.processEvents()
    assert not win.pages.is_animating()
    assert win.pages.currentWidget() is win.dashboard
    assert win.dashboard.x() == 0 and win.dashboard.width() == win.pages.width()
    assert win.tools_page.isHidden()


def test_failed_module_card_disabled(make_atlas):
    win = make_atlas([_spec("fa")], {"bad": "ImportError : boom"})
    card = win.cards["bad"]
    assert card.is_failed() and not card.open_button.isEnabled()
    assert "boom" in card.error_label.text()
    assert not win.cards["fa"].is_failed()


def test_warning_banner(make_atlas, monkeypatch):
    win = make_atlas([_spec("fa", 10, ("ffmpeg",))])
    assert not win.warning_banner.isHidden()
    assert "ffmpeg" in win.warning_banner.text()
    monkeypatch.setattr(binaries, "resolve", _present)
    win._refresh_binary_state()
    assert win.warning_banner.isHidden()


def test_open_module_reuses_window_and_forwards_paths(make_atlas, monkeypatch):
    monkeypatch.setattr(atlas_window, "load_window_class", lambda spec: FakeWindow)
    win = make_atlas([_spec("fa")])
    first = win.open_module("fa", ["a", "b"])
    assert isinstance(first, FakeWindow) and first.received == ["a", "b"]
    assert first.embedded is True
    assert win.tools_page.count() == 2 and win.tools_page.currentWidget() is first
    assert win.open_module("fa") is first
    win.cards["fa"].pathsDropped.emit("fa", ["c"])
    assert first.received == ["a", "b", "c"]
    win._on_module_closed("fa")
    assert "fa" not in win._windows
    assert win.tools_page.count() == 1


def test_background_open_adds_the_tab_without_leaving_the_tools_page(make_atlas, monkeypatch):
    monkeypatch.setattr(atlas_window, "load_window_class", lambda spec: FakeWindow)
    win = make_atlas([_spec("fa")])
    tab = win.open_module("fa", background=True)

    assert isinstance(tab, FakeWindow) and tab.embedded is True
    assert win.tools_page.count() == 2
    assert win.tools_page.currentIndex() == 0
    assert win.tools_page.currentWidget() is win.tools_home
    assert win._windows["fa"] is tab


def test_background_shortcut_opens_a_tab_without_switching(make_atlas, monkeypatch):
    monkeypatch.setattr(atlas_window, "load_window_class", lambda spec: FakeWindow)
    win = make_atlas([_spec("fa"), _spec("fb", 20)])
    current = win.open_module("fa")
    target = QKeySequence("Ctrl+Shift+2")
    shortcut = next((sc for sc in win.findChildren(QShortcut) if sc.key() == target), None)
    assert shortcut is not None

    shortcut.activated.emit()
    QApplication.processEvents()
    assert win.tools_page.count() == 3
    assert win.tools_page.currentWidget() is current
    assert win._windows["fb"] is not current


def test_ctrl_click_opens_the_card_in_the_background(make_atlas, monkeypatch):
    monkeypatch.setattr(atlas_window, "load_window_class", lambda spec: FakeWindow)
    win = make_atlas([_spec("fa")])
    win.show()
    QApplication.processEvents()

    QTest.mouseClick(win.cards["fa"], Qt.MouseButton.LeftButton,
                     Qt.KeyboardModifier.ControlModifier)
    QApplication.processEvents()
    assert win.tools_page.count() == 2
    assert win.tools_page.currentWidget() is win.tools_home
    assert "fa" in win._windows


def test_ctrl_click_on_the_open_button_opens_in_the_background(make_atlas, monkeypatch):
    monkeypatch.setattr(atlas_window, "load_window_class", lambda spec: FakeWindow)
    win = make_atlas([_spec("fa"), _spec("fb", 20)])
    win.open_module("fa", background=True)
    win.show()
    QApplication.processEvents()

    QTest.mouseClick(win.cards["fb"].open_button, Qt.MouseButton.LeftButton,
                     Qt.KeyboardModifier.ControlModifier)
    QApplication.processEvents()
    assert win.tools_page.count() == 3
    assert win.tools_page.currentWidget() is win.tools_home
    assert "fb" in win._windows

    # Sans Ctrl, le même bouton active bien l'onglet.
    QTest.mouseClick(win.cards["fb"].open_button, Qt.MouseButton.LeftButton)
    QApplication.processEvents()
    assert win.tools_page.currentWidget() is win._windows["fb"]


def test_open_module_failure_disables_card(make_atlas, monkeypatch):
    def boom(spec):
        raise ImportError("introuvable")

    monkeypatch.setattr(atlas_window, "load_window_class", boom)
    monkeypatch.setattr(atlas_window, "QMessageBox", types.SimpleNamespace(warning=lambda *a, **k: None))
    win = make_atlas([_spec("fa")])
    assert win.open_module("fa") is None
    assert win.cards["fa"].is_failed() and not win.cards["fa"].open_button.isEnabled()
    assert "introuvable" in win.cards["fa"].error_label.text()


def test_module_tab_shows_tool_icon_and_zooms_while_busy(make_atlas, monkeypatch):
    monkeypatch.setattr(atlas_window, "load_window_class", lambda spec: FakeWindow)
    win = make_atlas([_spec("fa", icon="search")])
    tab = win.open_module("fa")
    assert tab is not None
    index = win.tools_page.indexOf(tab)
    assert index > 0 and win.tools_page.tabText(index) == "FA"
    assert not win.tools_page.tabIcon(index).isNull()

    tab.busyChanged.emit(True)
    assert "fa" in win._tab_busy and win._tab_icon_timer.isActive()
    QTest.qWait(win.TAB_ZOOM_INTERVAL_MS * 2 + 10)
    assert win._tab_icon_timer.isActive()
    tab.busyChanged.emit(False)
    assert "fa" not in win._tab_busy and not win._tab_icon_timer.isActive()


def test_module_tabs_can_be_closed(make_atlas, monkeypatch):
    monkeypatch.setattr(atlas_window, "load_window_class", lambda spec: FakeWindow)
    win = make_atlas([_spec("fa")])
    win.open_module("fa")
    assert win.tools_page.count() == 2
    win._close_module_tab(1)
    assert win.tools_page.count() == 1
    assert "fa" not in win._windows


def test_busy_module_names_can_be_limited_to_one_tab(make_atlas):
    win = make_atlas([_spec("fa"), _spec("fb", 20)])
    win._tab_busy.update({"fa", "fb"})
    assert win._busy_module_names({"fb"}) == ["FB"]


def test_closing_a_busy_tab_asks_before_interrupting(make_atlas, monkeypatch):
    monkeypatch.setattr(atlas_window, "load_window_class", lambda spec: FakeWindow)
    win = make_atlas([_spec("fa")])
    win.open_module("fa")
    win._tab_busy.add("fa")
    asked: list[tuple[set[str] | None, bool]] = []
    monkeypatch.setattr(win, "_confirm_close_with_busy",
                        lambda module_ids=None, closing_tab=False:
                        asked.append((module_ids, closing_tab)) or False)
    win._close_module_tab(1)
    assert asked == [({"fa"}, True)]
    assert win.tools_page.count() == 2 and "fa" in win._windows
    win._tab_busy.clear()


def test_closing_a_busy_tab_proceeds_after_confirmation(make_atlas, monkeypatch):
    monkeypatch.setattr(atlas_window, "load_window_class", lambda spec: FakeWindow)
    win = make_atlas([_spec("fa")])
    win.open_module("fa")
    win._tab_busy.add("fa")
    monkeypatch.setattr(win, "_confirm_close_with_busy", lambda *args, **kwargs: True)
    win._close_module_tab(1)
    assert win.tools_page.count() == 1 and "fa" not in win._windows
    assert "fa" not in win._tab_busy


def test_module_tab_close_button_is_revealed_on_hover(make_atlas, monkeypatch):
    monkeypatch.setattr(atlas_window, "load_window_class", lambda spec: FakeWindow)
    win = make_atlas([_spec("fa", icon="search")])
    tab = win.open_module("fa")
    assert tab is not None
    win.show()
    QApplication.processEvents()

    bar = win.tools_page.tabBar()
    index = win.tools_page.indexOf(tab)
    close = bar.tabButton(index, QTabBar.ButtonPosition.RightSide)
    assert isinstance(close, atlas_window._TabCloseButton)
    assert bar.tabButton(0, QTabBar.ButtonPosition.RightSide) is None
    assert not close.is_active()
    assert close.toolTip() == "Fermer l'onglet"
    assert not close.icon().isNull()
    width = bar.tabRect(index).width()

    # Éloigner d'abord le curseur : un test précédent a pu le laisser sur
    # l'onglet, auquel cas Qt n'émettrait pas de nouveau survol.
    QTest.mouseMove(bar, QPoint(2, 2))
    QTest.qWait(10)
    QTest.mouseMove(bar, bar.tabRect(index).center())
    QTest.qWait(20)
    assert win._hovered_tab == index and close.is_active()
    assert bar.tabRect(index).width() == width

    QTest.mouseMove(win, QPoint(10, 200))
    QTest.qWait(20)
    assert win._hovered_tab == -1 and not close.is_active()

    win._set_hovered_tab(index)
    close.click()
    assert win.tools_page.count() == 1 and "fa" not in win._windows


def test_tab_close_button_keeps_its_place_when_the_tab_is_clicked(make_atlas, monkeypatch):
    monkeypatch.setattr(atlas_window, "load_window_class", lambda spec: FakeWindow)
    win = make_atlas([_spec("fa", icon="search"), _spec("fb", 20, icon="search")])
    win.open_module("fa")
    win.open_module("fb")
    win.show()
    QApplication.processEvents()

    bar = win.tools_page.tabBar()
    edge = atlas_window.scaled(atlas_window._ToolsTabBar.EDGE)
    # Un clic fait recalculer les boutons de côté par Qt, sans tabLayoutChange :
    # la croix doit se replacer d'elle-même au même retrait et sur l'axe de la capsule.
    for clicked in (2, 1):
        QTest.mouseClick(bar, Qt.MouseButton.LeftButton, pos=bar.tabRect(clicked).center())
        QApplication.processEvents()
        for index in range(1, bar.count()):
            button = bar.tabButton(index, QTabBar.ButtonPosition.RightSide)
            cell = bar.tabRect(index)
            assert cell.right() + 1 - (button.x() + button.width()) == edge
            assert abs(button.y() + button.height() / 2
                       - bar._tab_rect(index).center().y()) <= 0.5


def test_module_card_animates_when_ready_for_drop(qapp, tmp_path):
    """Sur une carte d'outil, le survol d'un dépôt accepté déclenche l'animation et le lâcher ouvre le module."""
    f = tmp_path / "a.png"
    f.write_bytes(b"x")
    mime = QMimeData()
    mime.setUrls([QUrl.fromLocalFile(str(f))])
    remote = QMimeData()
    remote.setUrls([QUrl("https://example.invalid/a.png")])
    card = atlas_window.ModuleCard(_spec("fa", icon="search"))
    card.resize(420, 280)
    got: list[tuple[str, list[str]]] = []
    card.pathsDropped.connect(lambda module_id, paths: got.append((module_id, paths)))
    card.show()
    qapp.processEvents()
    try:
        refused = QDragEnterEvent(QPoint(5, 5), Qt.DropAction.CopyAction, remote,
                                  Qt.MouseButton.LeftButton, Qt.KeyboardModifier.NoModifier)
        card.dragEnterEvent(refused)
        assert not refused.isAccepted() and card.property("dragOver") is False

        enter = QDragEnterEvent(QPoint(5, 5), Qt.DropAction.CopyAction, mime,
                                Qt.MouseButton.LeftButton, Qt.KeyboardModifier.NoModifier)
        card.dragEnterEvent(enter)
        assert enter.isAccepted() and card.property("dragOver") is True
        anim = card._drop_anim
        assert anim is not None and anim.loopCount() == -1
        assert anim.state() == QAbstractAnimation.State.Running
        move = QDragMoveEvent(QPoint(6, 6), Qt.DropAction.CopyAction, mime,
                              Qt.MouseButton.LeftButton, Qt.KeyboardModifier.NoModifier)
        card.dragMoveEvent(move)
        assert move.isAccepted()
        card.dragLeaveEvent(QDragLeaveEvent())
        assert card.property("dragOver") is False
        assert anim.state() == QAbstractAnimation.State.Stopped
        assert card._drop_pulse == 0.0

        enter = QDragEnterEvent(QPoint(5, 5), Qt.DropAction.CopyAction, mime,
                                Qt.MouseButton.LeftButton, Qt.KeyboardModifier.NoModifier)
        card.dragEnterEvent(enter)
        drop = QDropEvent(QPointF(6, 6), Qt.DropAction.CopyAction, mime,
                          Qt.MouseButton.LeftButton, Qt.KeyboardModifier.NoModifier)
        card.dropEvent(drop)
        assert drop.isAccepted()
        # QUrl.toLocalFile() rend les chemins Windows avec des barres obliques.
        assert got == [("fa", [f.as_posix()])]
        assert card.property("dragOver") is False
        assert anim.state() == QAbstractAnimation.State.Stopped
    finally:
        card.close()
        card.deleteLater()
        qapp.processEvents()


def test_module_card_title_follows_the_reading_direction(qapp):
    """En RTL, le nom et la tagline d'une carte s'alignent vers l'icône, à droite."""
    card = atlas_window.ModuleCard(_spec("fa", icon="search"))
    card.resize(420, 280)
    card.setLayoutDirection(Qt.LayoutDirection.LeftToRight)
    qapp.processEvents()
    left = card.name_label.alignment()
    assert left & Qt.AlignmentFlag.AlignLeft and left & Qt.AlignmentFlag.AlignAbsolute
    ltr_arrow = card.open_button.icon().pixmap(16).toImage()
    card.setLayoutDirection(Qt.LayoutDirection.RightToLeft)
    qapp.processEvents()
    right = card.name_label.alignment()
    assert right & Qt.AlignmentFlag.AlignRight and right & Qt.AlignmentFlag.AlignAbsolute
    tagline = card.tagline_label.alignment()
    assert tagline & Qt.AlignmentFlag.AlignRight and tagline & Qt.AlignmentFlag.AlignAbsolute
    # La flèche d'action suit le sens de lecture.
    assert card.open_button.icon().pixmap(16).toImage() != ltr_arrow
    card.close()


def test_tool_tabs_put_close_buttons_on_the_left_in_rtl(make_atlas, monkeypatch):
    """En arabe/hébreu, la croix de fermeture passe à gauche de son onglet et reste cliquable."""
    monkeypatch.setattr(atlas_window, "load_window_class", lambda spec: FakeWindow)
    win = make_atlas([_spec("fa", icon="search"), _spec("fb", 20, icon="search")])
    win.setLayoutDirection(Qt.LayoutDirection.RightToLeft)
    win.open_module("fa")
    win.open_module("fb")
    win.show()
    QApplication.processEvents()

    bar = win.tools_page.tabBar()
    assert bar.layoutDirection() == Qt.LayoutDirection.RightToLeft
    edge = atlas_window.scaled(atlas_window._ToolsTabBar.EDGE)
    for index in range(1, bar.count()):
        close = bar.tabButton(index, QTabBar.ButtonPosition.RightSide)
        assert isinstance(close, atlas_window._TabCloseButton)
        cell = bar.tabRect(index)
        assert close.x() - cell.x() == edge
        assert close.x() + close.width() < cell.center().x()
    last = bar.count() - 1
    close = bar.tabButton(last, QTabBar.ButtonPosition.RightSide)
    win._set_hovered_tab(last)
    QTest.mouseClick(close, Qt.MouseButton.LeftButton, pos=close.rect().center())
    QApplication.processEvents()
    assert bar.count() == 2
    # Bascule à chaud vers LTR : la croix revient à droite sans changer de taille ni
    # rester à gauche de son onglet.
    win.setLayoutDirection(Qt.LayoutDirection.LeftToRight)
    QApplication.processEvents()
    for index in range(1, bar.count()):
        close = bar.tabButton(index, QTabBar.ButtonPosition.RightSide)
        cell = bar.tabRect(index)
        assert (cell.x() + cell.width()) - (close.x() + close.width()) == edge
        assert close.x() > cell.center().x()
    win.close()


@pytest.mark.skipif(sys.platform != "darwin", reason="le style natif macOS n'existe que sur macOS")
def test_tool_tabs_keep_close_buttons_on_the_right_with_the_native_macos_style(make_atlas, monkeypatch):
    """Garde-fou macOS : le style natif place les croix à gauche, la barre doit les remettre à droite.

    Les tests hors écran tournent avec Fusion, dont la disposition est déjà celle que la barre
    calcule : ils passaient donc sans voir la régression, qui n'apparaît qu'avec le style natif
    (``SH_TabBar_CloseButtonPosition`` = ``LeftSide``). On force ce style le temps du test pour
    vérifier ce que voit un utilisateur de Mac.
    """
    if "macOS" not in QStyleFactory.keys():
        pytest.skip("style natif macOS absent de cette installation Qt")
    monkeypatch.setattr(atlas_window, "load_window_class", lambda spec: FakeWindow)
    # ``setStyle`` prend une chaîne : Qt crée le style et en garde la propriété, ce qui évite
    # tout double effacement d'un objet Python. Le nom lu ici est « fusion » hors écran.
    previous = QApplication.style().name() or "Fusion"
    QApplication.setStyle("macOS")
    try:
        win = make_atlas([_spec("fa", icon="search"), _spec("fb", 20, icon="search")])
        win.open_module("fa")
        win.open_module("fb")
        win.show()
        QApplication.processEvents()

        bar = win.tools_page.tabBar()
        # La cause du défaut : la barre ne doit plus dépendre du style natif. PySide renvoie
        # tantôt un entier, tantôt l'énumération selon le style : on compare les valeurs.
        hint = bar.style().styleHint(QStyle.StyleHint.SH_TabBar_CloseButtonPosition)
        assert getattr(hint, "value", hint) == QTabBar.ButtonPosition.RightSide.value

        # « Tous les outils » ne se ferme pas : aucune croix, ni à droite ni à gauche.
        assert bar.tabButton(0, QTabBar.ButtonPosition.RightSide) is None
        assert bar.tabButton(0, QTabBar.ButtonPosition.LeftSide) is None

        edge = atlas_window.scaled(atlas_window._ToolsTabBar.EDGE)
        for index in range(1, bar.count()):
            close = bar.tabButton(index, QTabBar.ButtonPosition.RightSide)
            assert isinstance(close, atlas_window._TabCloseButton)
            assert bar.tabButton(index, QTabBar.ButtonPosition.LeftSide) is None
            cell = bar.tabRect(index)
            # Même retrait que le libellé, et franchement dans la moitié droite de l'onglet.
            assert cell.right() + 1 - (close.x() + close.width()) == edge
            assert close.x() > cell.center().x()
            # La largeur réserve la croix : le libellé n'est pas rogné pour lui faire place.
            assert cell.width() >= (bar.fontMetrics().horizontalAdvance(bar.tabText(index))
                                    + close.width() + 2 * edge)
    finally:
        QApplication.setStyle(previous)


def test_compact_header_centres_the_title_on_the_logo(make_atlas, monkeypatch):
    monkeypatch.setattr(atlas_window, "load_window_class", lambda spec: FakeWindow)
    win = make_atlas([_spec("fa", icon="search")])
    win.resize(1200, 820)
    win.show()
    QApplication.processEvents()
    assert not win.subtitle_label.isHidden()
    assert win._titles_layout.contentsMargins().top() == 0

    win.open_module("fa")
    win._header_animation.stop()             # état compact final, sans attendre l'animation
    win._apply_header_progress(1.0)
    QTest.qWait(50)                          # laisse la mise en page se stabiliser

    assert win.logo_label.height() == win.HEADER_COMPACT
    title = win.title_label.mapTo(win, win.title_label.rect().center()).y()
    logo = win.logo_label.mapTo(win, win.logo_label.rect().center()).y()
    assert abs(title - logo) <= 1
    # Le titre doit rester lisible au repos, et son encre optiquement centrée
    # dans la zone horizontale compacte.
    assert win.title_label.text() == "Azimut"
    assert win.title_label.graphicsEffect() is None
    image = win.title_label.grab().toImage()
    background = image.pixelColor(0, 0)
    ink = [(x, y) for y in range(image.height()) for x in range(image.width())
           if image.pixelColor(x, y) != background]
    assert ink
    top, bottom = min(y for _x, y in ink), max(y for _x, y in ink)
    assert abs((top + bottom) / 2 - (image.height() - 1) / 2) <= 1.5


def test_open_tool_tabs_keep_their_icon_static(make_atlas):
    """Un onglet d'outil ouvert n'anime pas son pictogramme au survol."""
    win = make_atlas([_spec("fa", icon="search")])
    assert win.tools_page.tabBar()._icon_hover is None


def test_selected_tab_icon_turns_accent(make_atlas, monkeypatch):
    monkeypatch.setattr(atlas_window, "load_window_class", lambda spec: FakeWindow)
    win = make_atlas([_spec("fa", icon="search"), _spec("fb", 20, icon="search")])
    win.open_module("fa")
    win.open_module("fb")
    win.show()
    QApplication.processEvents()

    bar = win.tools_page.tabBar()

    def warm(index):
        image = bar.tabIcon(index).pixmap(16, 16).toImage()
        return any(image.pixelColor(x, y).red() > image.pixelColor(x, y).blue() + 20
                   for x in range(image.width()) for y in range(image.height()))

    win.tools_page.setCurrentIndex(2)
    QApplication.processEvents()
    assert warm(2) and not warm(1)
    win.tools_page.setCurrentIndex(1)
    QApplication.processEvents()
    assert warm(1) and not warm(2)


def test_history_tab_filter_and_clear(make_atlas, tmp_path):
    store = HistoryStore(LocalJsonStorage(tmp_path / "hist"))
    store.add(HistoryEntry(module="fa", action="Test", summary="un", ok=2))
    store.add(HistoryEntry(module="fb", action="Test", summary="deux", ok=1, errors=1))
    win = make_atlas([_spec("fa"), _spec("fb", 20)], history_store=store)
    tab = win.dashboard.history_tab
    clear = tab.clear_button
    assert isinstance(clear, HoldConfirmButton)
    assert len(tab.table.data_model.rows()) == 2
    tab.filter_box.setCurrentIndex(tab.filter_box.findData("fa"))
    assert len(tab.table.data_model.rows()) == 1
    assert "FA" in clear.toolTip() and "module" in clear.toolTip()
    assert clear.accessibleDescription() == clear.toolTip()
    clear._hold_ms = 60
    centre = clear.rect().center()

    def hold() -> None:
        QTest.mousePress(clear, Qt.MouseButton.LeftButton, pos=centre)
        QTest.qWait(110)
        QTest.mouseRelease(clear, Qt.MouseButton.LeftButton, pos=centre)
        QTest.qWait(20)

    QTest.mouseClick(clear, Qt.MouseButton.LeftButton, pos=centre)
    assert len(store.recent()) == 2
    hold()
    assert [entry.module for entry in store.recent()] == ["fb"]
    tab.filter_box.setCurrentIndex(0)
    assert "tous les modules" in clear.toolTip()
    hold()
    assert store.recent() == [] and tab.table.data_model.rows() == []


def test_tail_lines_and_log_tab(make_atlas, tmp_path):
    log_file = tmp_path / "logs" / "azimut.log"
    log_file.write_text("\n".join(f"ligne {i}" for i in range(600)), encoding="utf-8")
    lines = dashboard.tail_lines(log_file)
    assert len(lines) == 500 and lines[-1] == "ligne 599"
    assert dashboard.tail_lines(tmp_path / "absent.log") == []
    win = make_atlas([_spec("fa")])
    text = win.dashboard.log_tab.view.toPlainText()
    assert "ligne 599" in text and "ligne 0\n" not in text


def test_binaries_tab_rows(make_atlas):
    win = make_atlas([_spec("fa")])
    rows = win.dashboard.binaries_tab.table.data_model.rows()
    assert [r["name"] for r in rows] == list(binaries.KNOWN_BINARIES)
    assert all(r["_tag"] == "err" for r in rows)


def test_binaries_shutdown_never_waits_on_the_gui_thread(make_atlas):
    win = make_atlas([])
    tab = win.dashboard.binaries_tab

    class BlockingThread:
        def wait(self, *_args):
            raise AssertionError("aucune attente bloquante à la fermeture")

    tab._thread = BlockingThread()
    win.dashboard.shutdown()
    assert tab._thread is None


def test_scrolling_after_pointer_leaves_cards_clears_the_halo(make_atlas):
    """Une position périmée ne doit pas rallumer une carte après défilement (AZ-C15)."""
    win = make_atlas([_spec("a", 10), _spec("b", 20), _spec("c", 30)])
    win.show()
    QApplication.processEvents()
    card = win.cards["a"]
    content = win.tools_home.widget()
    QTest.mouseMove(card, card.rect().center())
    QTest.qWait(20)
    assert card._hover._target == 1.0
    # Coin supérieur gauche de la page : hors des cartes centrées.
    empty = QPoint(2, 2)
    assert not card.rect().contains(card.mapFrom(content, empty))
    QTest.mouseMove(content, empty)
    QTest.qWait(20)
    win._resync_card_hover()
    assert all(c._hover._target == 0.0 for c in win.cards.values())


def test_wordmark_follows_the_theme_and_keeps_the_window_icon(make_atlas):
    from azimut.ui.theme import ThemeManager

    manager = ThemeManager.instance()
    previous = manager.appearance()
    try:
        win = make_atlas([_spec("a", 10)])
        manager.set_theme("dark")
        win._restyle()
        dark = bytes(win.logo_label.pixmap().toImage().constBits())
        manager.set_theme("light")
        win._restyle()
        light = bytes(win.logo_label.pixmap().toImage().constBits())
        assert dark != light
        assert not win.windowIcon().isNull()          # l'icône de fenêtre ne suit pas le logo
    finally:
        manager.set_theme(previous)
