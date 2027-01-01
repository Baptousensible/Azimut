from __future__ import annotations

import os

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import sys
import threading
import time
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace

import pytest
from PySide6.QtCore import QMimeData, QPoint, QPointF, QRectF, QUrl, Qt, qInstallMessageHandler
from PySide6.QtGui import QAction, QCloseEvent, QColor, QFontMetricsF, QKeySequence, QPainter, QPixmap, QWheelEvent
from PySide6.QtTest import QTest
from PySide6.QtWidgets import (
    QApplication, QDialog, QGraphicsOpacityEffect, QLabel, QMainWindow, QPushButton, QScrollArea,
    QVBoxLayout, QWidget,
)

from azimut import __version__
from azimut.core import binaries
from azimut.core.binaries import BinaryInfo
from azimut.core.history import HistoryStore
from azimut.core.module_spec import ModuleSpec
from azimut.core.prefs import Preferences
from azimut.core.storage import LocalJsonStorage
from azimut.core import workers as workers_mod
from azimut.core.workers import BaseWorker
from azimut.ui import module_window as mw
from azimut.ui import preferences_dialog as preferences_ui
from azimut.ui.controls import CountdownButton, HoldConfirmButton
from azimut.ui.flow_layout import FlowLayout
from azimut.ui.module_window import ModuleWindow
from azimut.ui.preferences_dialog import PreferencesDialog, PreferencesPage, describe_binary
from azimut.ui.theme import ThemeManager, scaled, token
from azimut.ui.widgets import Card, Column, DataTable, ImportProgress

SPEC = ModuleSpec(id="fake", name="Azimut Fake", tagline="Module de test.", icon="🧪",
                  entry="x:Y", requires=("ffmpeg",), optional=("exiftool",))


# ── Doubles de test ──────────────────────────────────────────────────────────
class QuickWorker(BaseWorker):
    def __init__(self, steps: int = 3, fail: bool = False) -> None:
        super().__init__()
        self.steps, self.fail = steps, fail

    def do_work(self):
        for i in range(self.steps):
            self.check_cancelled()
            self.emit_log("INFO", f"étape {i + 1}")
            self.emit_progress(i + 1, self.steps, f"fichier{i + 1}.jpg")
        if self.fail:
            raise RuntimeError("boum")
        self.ok_count, self.error_count = self.steps, 1
        self.summary = f"{self.steps} fichiers traités"
        return {"steps": self.steps}


class BlockingWorker(BaseWorker):
    def __init__(self) -> None:
        super().__init__()
        self.started = threading.Event()
        self.release = threading.Event()

    def do_work(self):
        self.emit_log("INFO", "démarré")
        self.started.set()
        while not self.release.wait(0.02):
            self.check_cancelled()
        self.ok_count, self.summary = 1, "terminé"
        return "fini"


class ProgressBlockingWorker(BaseWorker):
    """Émet une progression puis attend : permet de vérifier quelle barre la reçoit."""

    def __init__(self) -> None:
        super().__init__()
        self.started = threading.Event()
        self.release = threading.Event()

    def do_work(self):
        self.emit_progress(1, 2, "a.jpg")
        self.started.set()
        while not self.release.wait(0.02):
            self.check_cancelled()
        self.summary = "2 fichiers traités"
        return None


class StubbornWorker(BaseWorker):
    """Ignore l'annulation : simule un traitement qui ne peut pas s'interrompre tout de suite."""

    def __init__(self) -> None:
        super().__init__()
        self.started = threading.Event()

    def do_work(self):
        self.started.set()
        time.sleep(1.5)                              # ni check_cancelled() ni run_process() : le drapeau est ignoré
        self.summary = "fini"
        return "fini"


class ProbeWindow(ModuleWindow):
    def __init__(self, spec, parent=None):
        super().__init__(spec, parent)
        self.calls: list[str] = []
        self.opened: list[list[str]] = []

    def on_open(self):
        self.calls.append("open")

    def on_open_folder(self):
        self.calls.append("folder")

    def on_run(self):
        self.calls.append("run")

    def open_paths(self, paths):
        self.opened.append(paths)


# ── Fixtures ─────────────────────────────────────────────────────────────────
def wait_until(qt_app, predicate, timeout: float = 5.0) -> bool:
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        qt_app.processEvents()
        if predicate():
            return True
        QTest.qWait(10)
    return predicate()


def _fake_resolve(name, prefs=None):
    if name == "ffmpeg":
        return BinaryInfo("ffmpeg", Path("/opt/ffmpeg"), "bundled", "7.1")
    return BinaryInfo(name, None, "missing", "")


@pytest.fixture(scope="module")
def qt_app():
    return QApplication.instance() or QApplication([])


@pytest.fixture(autouse=True)
def env(qt_app, tmp_path, monkeypatch):
    """Préférences, thème, historique et détection des binaires isolés."""
    prefs = Preferences(tmp_path / "prefs.json")
    monkeypatch.setattr(Preferences, "instance", classmethod(lambda cls: prefs))
    theme = ThemeManager(prefs)
    monkeypatch.setattr(ThemeManager, "_instance", theme)
    store = HistoryStore(LocalJsonStorage(tmp_path / "storage"))
    monkeypatch.setattr(mw, "HistoryStore", lambda *a, **k: store)
    monkeypatch.setattr(binaries, "resolve", _fake_resolve)
    monkeypatch.setattr(binaries, "refresh_in_progress", lambda: False)
    return SimpleNamespace(prefs=prefs, theme=theme, store=store)


@pytest.fixture
def make_window(qt_app):
    created: list[ModuleWindow] = []

    def factory(cls=ProbeWindow, spec=SPEC):
        w = cls(spec)
        created.append(w)
        return w

    yield factory
    for w in created:
        w.close()
        w.deleteLater()
    qt_app.processEvents()


# ── Structure, boutons, raccourcis ───────────────────────────────────────────
def test_tool_header_icon_stays_static(make_window):
    """L'icône de l'outil, dans son onglet ouvert, ne s'anime pas au survol."""
    win = make_window()
    assert not hasattr(win, "_header_icon_hover")


def test_basic_focus_shortcut_is_disabled_when_the_module_is_embedded(make_window):
    """Dans Atlas, F11 doit rester le plein écran de la fenêtre principale."""
    win = make_window()
    win._install_basic_focus_shortcut()
    shortcut = win._basic_focus_shortcut
    assert shortcut.isEnabled()
    win.set_embedded(True)
    assert not shortcut.isEnabled()
    win.set_embedded(False)
    assert shortcut.isEnabled()


def test_standard_toolbar_buttons_and_shortcuts(make_window):
    win = make_window()
    toolbar_buttons = {win.prefs_button: ("Préférences…", "Ctrl+,")}
    assert not hasattr(win, "theme_button")           # le thème se règle dans Préférences
    for btn, (text, shortcut) in toolbar_buttons.items():
        assert win.toolbar.isAncestorOf(btn)
        assert btn.shortcut() == QKeySequence(shortcut)
        if text:
            assert btn.text() == text

    header_buttons = {win.log_button: ("Journal", "Ctrl+L"),
                      win.help_button: ("Aide", "F1")}
    for btn, (text, shortcut) in header_buttons.items():
        assert win.header.isAncestorOf(btn)
        assert btn.shortcut() == QKeySequence(shortcut)
        assert btn.text() == text

    action_buttons = {win.run_button: ("Démarrer", "Ctrl+Return"),
                      win.cancel_button: ("Annuler", "Esc")}
    assert isinstance(win.run_button, CountdownButton)
    assert "10 secondes" in win.run_button.toolTip() and "maintenez" in win.run_button.toolTip()
    assert win.run_button.accessibleDescription() == win.run_button.toolTip()
    for btn, (text, shortcut) in action_buttons.items():
        assert win.action_layout.indexOf(btn) >= 0
        assert not win.toolbar.isAncestorOf(btn)
        assert btn.shortcut() == QKeySequence(shortcut)
        assert btn.text() == text


def test_standalone_module_may_check_before_the_welcome(make_window, qt_app):
    win = make_window()
    try:
        win.set_embedded(False)
        controller = win._ensure_update_controller()
        assert controller._require_welcome is False
        # Une seconde demande réutilise exactement le même contrôleur.
        assert win._ensure_update_controller() is controller
    finally:
        win.deleteLater()


def test_embedded_mode_hides_global_toolbar_controls(make_window, qt_app):
    win = make_window()
    win.show()
    qt_app.processEvents()
    win.set_embedded(True)
    assert win.toolbar.isHidden()
    assert win.header.property("embedded") is True
    assert win._outer_layout.contentsMargins().top() == 0
    assert win.prefs_button.isHidden()
    assert not win._prefs_action.isVisible()
    assert win.prefs_button.shortcut().isEmpty()
    assert not hasattr(win, "theme_button") and not hasattr(win, "_theme_action")
    assert (not win.log_button.isHidden() and not win.help_button.isHidden()
            and win.header.isAncestorOf(win.log_button) and win.header.isAncestorOf(win.help_button))

    win.set_embedded(False)
    qt_app.processEvents()
    assert not win.toolbar.isHidden()
    assert win.header.property("embedded") is False
    assert win._outer_layout.contentsMargins().top() == 12
    assert not win.prefs_button.isHidden()
    assert win._prefs_action.isVisible()
    assert win.prefs_button.shortcut() == QKeySequence("Ctrl+,")


def test_default_state_and_run_controls(make_window):
    win = make_window()
    assert not win.is_busy()
    assert win.run_button.isEnabled()
    assert win.cancel_button.isHidden()                     # masqué au repos
    assert not win.cancel_button.isEnabled()                 # actif seulement pendant un traitement
    win.set_run_label("Convertir")
    assert win.run_button.text() == "Convertir"
    win.set_run_enabled(False)
    assert not win.run_button.isEnabled()
    win.set_run_enabled(True)
    assert win.run_button.isEnabled()
    assert win.prefs is not None and win.spec is SPEC
    assert win.windowTitle() == "Azimut Fake"


def test_buttons_call_hooks(make_window, qt_app):
    win = make_window()
    win.run_button._countdown_ms = 100
    win.run_button.click()
    assert win.calls == [] and win.run_button.is_counting_down()
    assert wait_until(qt_app, lambda: win.calls == ["run"])
    assert not win.run_button.is_counting_down()
    win.set_run_enabled(False)
    win.run_button.click()
    assert not win.run_button.is_counting_down()
    QTest.qWait(30)
    assert win.calls == ["run"]


def test_run_button_shortcut_and_menu_wait_for_the_countdown(make_window, qt_app):
    win = make_window()
    win.run_button._countdown_ms = 100
    win.show()
    win.activateWindow()
    qt_app.processEvents()
    win._run_action.trigger()
    assert win.calls == [] and win.run_button.is_counting_down()
    assert wait_until(qt_app, lambda: win.calls == ["run"])
    QTest.keyClick(win, Qt.Key.Key_Return, Qt.KeyboardModifier.ControlModifier)
    assert win.calls == ["run"] and win.run_button.is_counting_down()
    assert wait_until(qt_app, lambda: win.calls == ["run", "run"])
    assert not win.run_button.is_counting_down()


def test_clear_list_confirmation_is_safe_by_default(make_window, monkeypatch):
    """Le dialogue de vidage propose Oui/Non et choisit « Non » par défaut."""
    win = make_window()
    calls = []

    def question(*args):
        calls.append(args)
        return mw.QMessageBox.StandardButton.No

    monkeypatch.setattr(mw, "QMessageBox", SimpleNamespace(
        question=question, StandardButton=mw.QMessageBox.StandardButton))
    assert win.confirm_clear_list() is False
    _parent, title, text, _buttons, default = calls[0]
    assert title == "Vider la liste"
    assert "Les fichiers ne seront pas modifiés" in text
    assert default == mw.QMessageBox.StandardButton.No


def test_import_buttons_removed(make_window):
    win = make_window()
    assert not hasattr(win, "open_button") and not hasattr(win, "folder_button")
    assert all("Importer" not in text for _key, text in win._help_shortcuts())


def test_default_hooks_do_nothing(make_window):
    win = make_window(ModuleWindow)
    assert win.on_run() is None and win.on_open() is None and win.on_open_folder() is None
    assert win.open_paths(["/x"]) is None


def test_header_shows_papicons_icon_instead_of_its_name(make_window):
    win = make_window(spec=ModuleSpec(id="gallery", name="Azimut Galerie", tagline="t",
                                      icon="gallery", entry="x:Y"))
    assert not win.header_icon.pixmap().isNull()
    assert "gallery" not in win.title_label.text()
    assert "Azimut Galerie" in win.title_label.text()
    fallback = make_window(spec=ModuleSpec(id="fallback", name="Azimut Test", tagline="t",
                                           icon="🧪", entry="x:Y"))
    assert fallback.header_icon.text() == "🧪"
    assert fallback.header_icon.pixmap().isNull()


def test_header_and_binary_chips(make_window):
    win = make_window()
    assert [c.text() for c in win.binary_chips] == ["ffmpeg", "exiftool"]
    assert [c.property("level") for c in win.binary_chips] == ["ok", "warn"]   # exiftool : facultatif
    assert "7.1" in win.binary_chips[0].toolTip()
    win.show_binary_status(["ffmpeg", "ffprobe"])
    assert [c.property("level") for c in win.binary_chips] == ["ok", "warn"]
    assert len(win.binary_chips) == 2
    win2 = make_window(spec=ModuleSpec(id="f2", name="Azimut F2", tagline="t", icon="x", entry="a:B",
                                       requires=("exiftool",)))
    assert win2.binary_chips[0].property("level") == "err"   # obligatoire et absent
    assert win.tagline_label.text() == "Module de test."


def test_set_content_and_side_panel(make_window):
    win = make_window()
    first, second = QLabel("un"), QLabel("deux")
    win.set_content(first)
    assert win.centralWidget().isAncestorOf(first)
    win.set_content(second)
    assert win.centralWidget().isAncestorOf(second) and first.parent() is None

    panel = QWidget()
    assert win.side_dock is None
    win.set_side_panel(panel, "Options")
    assert win.side_dock.widget() is panel and win.side_dock.windowTitle() == "Options"
    title = win.side_dock.titleBarWidget().findChild(QLabel, "SideDockTitle")
    assert title is not None and title.text() == "Options"
    assert not win.side_dock.isHidden() and not win.side_dock.isFloating()
    win.set_side_panel(None)
    assert win.side_dock.isHidden()


def test_main_scroll_content_stays_transparent(make_window):
    """QScrollArea active l'auto-remplissage de son contenu : la page du module doit
    le désactiver, sinon une plaque opaque masque le fond d'Azimut autour des cartes."""
    win = make_window()
    assert not win._scroll_body.autoFillBackground()
    assert not win.central_scroll.autoFillBackground()
    assert not win.central_scroll.viewport().autoFillBackground()


def test_embedded_module_shows_the_host_background(make_window, qt_app):
    """Une page embarquée ne peint pas son propre environnement : le fond de l'hôte
    doit traverser le vide autour des cartes, comme dans Azimut."""
    class ColorHost(QWidget):
        def paintEvent(self, _event):  # noqa: N802 - API Qt
            painter = QPainter(self)
            painter.fillRect(self.rect(), QColor("#ff00ff"))
            painter.end()

    host = ColorHost()
    host.resize(900, 700)
    host.show()
    win = make_window()
    win.set_embedded(True)
    win.setParent(host)
    win.resize(host.size())
    win.show()
    qt_app.processEvents()
    try:
        point = win.central_scroll.viewport().mapTo(
            host, win.central_scroll.viewport().rect().center())
        assert host.grab().toImage().pixelColor(point).name() == "#ff00ff"
    finally:
        host.close()
        host.deleteLater()
        qt_app.processEvents()


def test_side_panel_scroll_content_stays_transparent(make_window):
    """QScrollArea active l'auto-remplissage de son contenu : le panneau doit le désactiver,
    sinon un grand rectangle opaque remplace le fond en verre (Convert, Rename)."""
    win = make_window()
    inner = QWidget()
    scroll = QScrollArea()
    scroll.setWidgetResizable(True)
    scroll.setWidget(inner)
    assert inner.autoFillBackground()                   # comportement de QScrollArea
    win.set_side_panel(scroll, "Réglages")
    assert win.side_dock.widget() is scroll
    assert not inner.autoFillBackground()


def test_side_panel_keeps_its_type_width_and_grows_only_for_content(make_window):
    """La largeur du panneau ne suit pas la largeur *préférée* de son contenu.

    Une phrase longue (repliable) préfère une grande largeur mais tient dans la largeur
    type : le panneau ne doit pas s'élargir pour elle. Un contenu dont le minimum ne
    tient pas, lui, étend le panneau — et le recontrôle suit.
    """
    win = make_window()
    inner = QWidget()
    lay = QVBoxLayout(inner)
    label = QLabel("Une phrase longue qui préfère une grande largeur. " * 6)
    label.setWordWrap(True)
    lay.addWidget(label)
    scroll = QScrollArea()
    scroll.setWidgetResizable(True)
    scroll.setWidget(inner)
    win.set_side_panel(scroll, "Réglages")

    assert win.side_dock.minimumWidth() == scaled(win.SIDE_PANEL_WIDTH)
    assert win.side_dock.maximumWidth() == scaled(win.SIDE_PANEL_WIDTH)

    wide = QWidget()
    wide.setMinimumWidth(scaled(500))     # un aperçu Dedup, par exemple
    lay.addWidget(wide)
    QTest.qWait(20)
    chrome = scroll.verticalScrollBar().sizeHint().width() + 2
    expected = max(scaled(win.SIDE_PANEL_WIDTH), inner.minimumSizeHint().width() + chrome)
    assert win.side_dock.minimumWidth() == expected
    assert win.side_dock.minimumWidth() > scaled(win.SIDE_PANEL_WIDTH)   # le contenu a bien étendu
    assert win.side_dock.maximumWidth() == win.side_dock.minimumWidth()


def test_module_content_does_not_force_horizontal_page_scroll(make_window, env, qt_app):
    """À 150 %, le tableau se resserre dans le panneau au lieu de déborder de la page."""
    win = make_window()
    table = DataTable([Column(f"c{i}", f"Colonne {i}", width=320) for i in range(4)])
    win.set_content(table)
    win.set_side_panel(QWidget(), "Réglages")
    win.resize(1200, 800)
    win.show()
    try:
        env.theme.set_zoom(1.5)
        QTest.qWait(50)
        assert win.central_scroll.horizontalScrollBar().maximum() == 0
        assert table.width() <= win.central_scroll.viewport().width()
    finally:
        win.close()


def test_run_button_icon_takes_the_ink_of_its_filled_label(make_window, env):
    """Sur le bouton plein orange, l'icône suit l'encre du libellé (blanche en clair)."""
    win = make_window()

    def inks() -> set[str]:
        image = win.run_button.icon().pixmap(18).toImage()
        return {QColor.fromRgba(image.pixel(x, y)).name()
                for y in range(image.height()) for x in range(image.width())
                if QColor.fromRgba(image.pixel(x, y)).alpha() == 255}

    env.theme.set_theme("light")
    assert "#ffffff" in inks()
    env.theme.set_theme("dark")
    assert "#10171a" in inks()


def test_run_icon_can_be_chosen_and_keeps_after_theme_and_zoom(make_window, env):
    """Un module peut choisir l'icône de son bouton de lancement ; thème et zoom la gardent."""
    from azimut.ui import icons

    win = make_window()
    assert icons.icon_name(win.run_button.icon()) == "play"
    win.set_run_icon("check")
    assert icons.icon_name(win.run_button.icon()) == "check"
    assert win._action_morph._run_icon_name() == "check"
    env.theme.set_theme("light")
    env.theme.set_zoom(1.5)
    assert icons.icon_name(win.run_button.icon()) == "check"
    assert win.run_button.iconSize().width() == scaled(CountdownButton.ICON_SIZE)


def test_add_action_button(make_window):
    win = make_window()
    hits: list[int] = []
    btn = win.add_action_button("Extra", lambda: hits.append(1), kind="primary", shortcut="Ctrl+E",
                                tooltip="Un bouton")
    assert win.action_layout.indexOf(btn) >= 0 and btn.property("kind") == "primary"
    assert win.action_layout.indexOf(win.run_button) < win.action_layout.indexOf(btn)
    assert btn.shortcut() == QKeySequence("Ctrl+E") and "Un bouton" in btn.toolTip()
    btn.click()
    assert hits == [1]
    assert win.add_action_button("X", lambda: None, kind="inconnu").property("kind") == "secondary"


def test_flow_layout_wraps_long_buttons(qt_app):
    """Une barre étroite place les boutons sur plusieurs lignes, sans rogner leur texte."""
    host = QWidget()
    host.setFixedSize(520, 160)
    flow = FlowLayout(h_spacing=8, v_spacing=6)
    host.setLayout(flow)
    buttons = []
    for i in range(4):
        button = QPushButton(f"Une action assez longue {i}")
        flow.addWidget(button)
        buttons.append(button)
    host.show()
    qt_app.processEvents()
    assert all(button.width() >= button.sizeHint().width() for button in buttons)
    assert len({button.y() for button in buttons}) > 1


def test_flow_layout_flows_from_right_to_left_in_rtl(qt_app):
    """En RTL, la première action part de droite et les lignes suivantes aussi."""
    from PySide6.QtCore import Qt
    from PySide6.QtWidgets import QPushButton

    host = QWidget()
    host.setFixedSize(200, 120)
    host.setLayoutDirection(Qt.LayoutDirection.RightToLeft)
    flow = FlowLayout(h_spacing=8, v_spacing=6)
    host.setLayout(flow)
    buttons = [QPushButton(f"Bouton {i}") for i in range(3)]
    for button in buttons:
        button.setFixedSize(80, 30)
        flow.addWidget(button)
    host.show()
    qt_app.processEvents()
    # Deux boutons sur la première ligne, de droite à gauche, puis retour au bord droit.
    assert buttons[0].x() > buttons[1].x()
    assert buttons[0].y() == buttons[1].y()
    assert buttons[0].geometry().right() == host.width() - 1
    assert buttons[2].y() > buttons[0].y()
    assert buttons[2].geometry().right() == host.width() - 1


def test_flow_layout_centres_a_short_widget_in_its_line(qt_app):
    """Une case plus courte qu'une liste reste sur le même axe vertical qu'elle."""
    from PySide6.QtWidgets import QCheckBox, QComboBox

    host = QWidget()
    host.setFixedSize(400, 120)
    flow = FlowLayout(h_spacing=18, v_spacing=6)
    host.setLayout(flow)
    check = QCheckBox("Une option")
    combo = QComboBox()
    combo.addItem("Une valeur")
    flow.addWidget(check)
    flow.addWidget(combo)
    host.show()
    qt_app.processEvents()
    assert abs(check.geometry().center().y() - combo.geometry().center().y()) <= 1


def test_action_bar_uses_the_wrapping_layout(make_window):
    assert isinstance(make_window().action_layout, FlowLayout)


def test_side_panel_keeps_room_for_its_widest_content(make_window):
    """Le panneau s'élargit pour son contenu au lieu de couper les libellés longs."""
    win = make_window()
    panel = QWidget()
    lay = QVBoxLayout(panel)
    label = QLabel("Réglage très long " * 8)
    lay.addWidget(label)
    win.set_side_panel(panel, "Options")
    assert win.side_dock.minimumWidth() >= label.minimumSizeHint().width()


def test_toggle_log_dock(make_window, qt_app):
    win = make_window()
    win.show()
    qt_app.processEvents()
    assert win.log_dock.isHidden()                            # replié à l'ouverture
    assert win.log_button.isCheckable() and not win.log_button.isChecked()
    win.log_button.click()
    assert not win.log_dock.isHidden()
    assert win.log_button.isChecked()                         # l'état du bouton suit le panneau
    win.log_button.click()
    assert win.log_dock.isHidden()
    assert not win.log_button.isChecked()
    win.log_dock.setVisible(True)                             # autre chemin (menu, Ctrl+L)
    assert win.log_button.isChecked()
    win.log_dock.hide()
    assert not win.log_button.isChecked()
    assert win.bottom_tabs.tabText(0) == "Journal" and win.bottom_tabs.tabText(1) == "Historique"


def test_theme_menu_action_toggles_theme(make_window, env):
    win = make_window()
    view_menu = next(action.menu() for action in win.menuBar().actions()
                     if action.text() == "Présentation")
    theme_action = next(action for action in view_menu.actions()
                        if action.text() == "Basculer entre thème sombre et clair")
    assert theme_action.shortcut() == QKeySequence("Ctrl+T")
    theme_action.trigger()
    assert env.theme.theme() == "light"


def test_menu_bar_exposes_core_commands(make_window):
    win = make_window()
    titles = [action.text() for action in win.menuBar().actions()]
    for title in ("Azimut", "Fichier", "Édition", "Présentation", "Fenêtre", "Aide"):
        assert title in titles, titles
    app_menu = win.menuBar().actions()[0].menu()
    labels = [action.text() for action in app_menu.actions()]
    assert "Préférences…" in labels and "Quitter" in labels


def test_about_describes_azimut_not_the_open_module(make_window, monkeypatch):
    """« À propos d'Azimut » décrit Azimut, jamais l'outil actuellement ouvert."""
    shown: dict[str, str] = {}
    monkeypatch.setattr(mw.QMessageBox, "about",
                        lambda _parent, title, text: shown.update(title=title, text=text))
    win = make_window()
    app_menu = win.menuBar().actions()[0].menu()
    about_action = next(action for action in app_menu.actions()
                        if action.menuRole() == QAction.MenuRole.AboutRole)
    about_action.trigger()
    assert shown["title"] == "À propos d'Azimut"
    assert shown["text"] == (f"<b>Azimut</b> {__version__}<br>"
                             "Le couteau suisse de vos médias.")
    assert SPEC.tagline not in shown["text"]


def test_about_dialog_follows_the_selected_language(make_window, qt_app, monkeypatch):
    """Le contenu partagé reste traduit : la description ne retombe pas en français."""
    from azimut.core import i18n

    shown: dict[str, str] = {}
    monkeypatch.setattr(mw.QMessageBox, "about",
                        lambda _parent, title, text: shown.update(title=title, text=text))
    win = make_window()
    app_menu = win.menuBar().actions()[0].menu()
    about_action = next(action for action in app_menu.actions()
                        if action.menuRole() == QAction.MenuRole.AboutRole)
    i18n.install(qt_app, "en")
    try:
        about_action.trigger()
    finally:
        i18n.uninstall(qt_app)
    assert shown["title"] == "About Azimut"
    assert shown["text"] == (f"<b>Azimut</b> {__version__}<br>"
                             "The Swiss army knife of your media")
    assert SPEC.tagline not in shown["text"]


def test_edit_menu_exposes_the_module_undo_command(make_window):
    win = make_window()
    edit_menu = next(action.menu() for action in win.menuBar().actions() if action.text() == "Édition")
    labels = [action.text() for action in edit_menu.actions()]
    assert "Annuler le dernier renommage" in labels
    assert "Copier" in labels and "Tout sélectionner" in labels


def test_progress_bar_lives_in_the_action_bar_not_above_the_drop_zone(make_window):
    win = make_window()
    assert win.progress_bar.parent() is win.action_bar
    assert win.progress_bar.isHidden()                    # au repos, aucune piste vide
    assert not win.header.findChildren(type(win.progress_bar))


def _shortcut_label(sequence: str) -> str:
    """Libellé d'un raccourci tel que Qt le rend sur cette plateforme (⌘↩ sur macOS).

    Hors macOS, la fenêtre traduit les touches en français ; on reproduit ce rendu au lieu
    de figer « Ctrl+Entrée ».
    """
    label = QKeySequence(sequence).toString(QKeySequence.SequenceFormat.NativeText)
    if sys.platform != "darwin":
        label = label.replace("Return", "Entrée").replace("Enter", "Entrée").replace("Esc", "Échap")
    return label


def test_help_popover_content(make_window):
    win = make_window()
    dlg = win._build_help_popover()
    text = " ".join(lbl.text() for lbl in dlg.findChildren(QLabel))
    for needle in ("Azimut Fake", "Module de test.", __version__, _shortcut_label("Ctrl+Return"),
                   _shortcut_label("F1"), _shortcut_label("Esc")):
        assert needle in text, needle
    assert dlg.findChild(QPushButton, "HelpTipsButton") is None     # aucun bouton Conseils par défaut


def test_help_tips_button_closes_help_popover_and_opens_the_section(make_window, qt_app):
    """Un module qui déclare une section de Conseils obtient un bouton dans son aide."""
    class TipsWindow(ProbeWindow):
        def _help_tips_target(self):
            return 3, "Qualité et CRF"

    win = make_window(TipsWindow)
    win.show()
    qt_app.processEvents()
    calls: list[int] = []
    win._open_tips_section = calls.append
    dlg = win._build_help_popover()
    button = dlg.findChild(QPushButton, "HelpTipsButton")
    assert button is not None and button.text() == "Ouvrir les conseils : Qualité et CRF"
    assert button.property("kind") == "secondary"
    dlg.show()
    qt_app.processEvents()
    QTest.mouseClick(button, Qt.MouseButton.LeftButton)
    qt_app.processEvents()
    assert calls == [3] and not dlg.isVisible()
    dlg.deleteLater()
    win.close()


def test_help_button_toggles_inline_popover_without_dialog(make_window, qt_app):
    """Le bouton Aide ouvre une carte dans la fenêtre, jamais une boîte séparée."""
    from azimut.ui.help_popover import HelpPopover

    win = make_window()
    win.show()
    qt_app.processEvents()
    win.help_button.click()
    qt_app.processEvents()
    popover = getattr(win, "_help_popover", None)
    assert isinstance(popover, HelpPopover)
    assert popover.parentWidget() is win.centralWidget()
    assert popover.window() is win and popover.isVisible()
    assert win.help_button.isChecked()
    assert not any(isinstance(w, QDialog) and w.isVisible()
                   for w in QApplication.topLevelWidgets())

    win.help_button.click()                       # second clic : fermeture animée
    QTest.qWait(300)
    qt_app.processEvents()
    assert getattr(win, "_help_popover", None) is None
    assert not win.help_button.isChecked()

    win.help_button.click()
    qt_app.processEvents()
    popover = win._help_popover
    popover.close_button.click()                  # la croix referme et décoche
    QTest.qWait(300)
    qt_app.processEvents()
    assert getattr(win, "_help_popover", None) is None
    assert not win.help_button.isChecked()

    win.help_button.click()
    qt_app.processEvents()
    first = win._help_popover
    win.help_button.click()                       # lance la fermeture animée
    win.help_button.click()                       # clic rapide : rouvre aussitôt
    qt_app.processEvents()
    second = win._help_popover
    assert second is not None and second is not first
    assert win.help_button.isChecked()
    QTest.qWait(300)
    qt_app.processEvents()
    assert win._help_popover is second and second.isVisible()
    assert win.help_button.isChecked()

    win.hide()                                    # quitter l'onglet referme l'aide
    qt_app.processEvents()
    assert getattr(win, "_help_popover", None) is None
    assert not win.help_button.isChecked()


def test_open_tips_section_prefers_atlas_and_falls_back_to_dialog(monkeypatch, qt_app):
    """Le bouton navigue dans Azimut quand le module y est intégré, sinon ouvre la boîte Conseils."""
    class Host(QWidget):
        def __init__(self):
            super().__init__()
            self.sections: list[int] = []

        def show_tips(self, section):
            self.sections.append(section)

    host = Host()
    embedded = ProbeWindow(SPEC)
    embedded.setParent(host)                       # enfant d'un hôte : window() renvoie l'hôte
    try:
        embedded._open_tips_section(3)
        assert host.sections == [3]
    finally:
        embedded.setParent(None)
        embedded.deleteLater()
        host.deleteLater()

    from azimut.launcher import tips_dialog as tips_mod
    opened: list[object] = []

    class FakePage:
        def __init__(self):
            self.sections: list[int] = []

        def show_section(self, section):
            self.sections.append(section)

    class FakeTipsDialog:
        def __init__(self, specs, parent=None):
            self.page, self.parent, self.executed, self.deleted = FakePage(), parent, False, False
            opened.append(self)

        def exec(self):
            self.executed = True
            return 0

        def deleteLater(self):
            self.deleted = True

    monkeypatch.setattr(tips_mod, "TipsDialog", FakeTipsDialog)
    standalone = ProbeWindow(SPEC)
    try:
        standalone._open_tips_section(3)
        assert len(opened) == 1
        fake = opened[0]
        assert fake.page.sections == [3] and fake.executed and fake.deleted
        assert fake.parent is standalone
    finally:
        standalone.close()
        standalone.deleteLater()
        qt_app.processEvents()


def test_drop_forwards_paths_unless_busy(make_window, qt_app, tmp_path):
    win = make_window()
    f = tmp_path / "a.png"
    f.write_bytes(b"x")
    mime = QMimeData()
    mime.setUrls([QUrl.fromLocalFile(str(f))])
    assert win.handle_drop(mime) == [os.path.abspath(str(f))]
    assert win.opened == [[os.path.abspath(str(f))]]
    assert win.handle_drop(QMimeData()) == []
    w = BlockingWorker()
    win.run_worker(w)
    assert w.started.wait(5)
    assert win.handle_drop(mime) == [] and len(win.opened) == 1
    w.release.set()
    assert wait_until(qt_app, lambda: not win.is_busy())


# ── run_worker ───────────────────────────────────────────────────────────────
def test_run_worker_success_progress_log_history(make_window, qt_app, env):
    win = make_window()
    results: list[object] = []
    win.run_worker(QuickWorker(3), on_completed=results.append, history_action="Conversion")
    assert wait_until(qt_app, lambda: not win.is_busy() and bool(results))
    assert results == [{"steps": 3}]
    assert win.progress_bar.isHidden()            # aucune info d'import ne reste affichée
    text = win.log_panel.toPlainText()
    assert "étape 1" in text and "3 fichiers traités" in text
    entries = env.store.recent(module="fake")
    assert len(entries) == 1
    e = entries[0]
    assert (e.module, e.action, e.summary, e.ok, e.errors) == ("fake", "Conversion", "3 fichiers traités", 3, 1)
    rows = win.history_table.data_model.rows()
    assert len(rows) == 1 and rows[0]["summary"] == "3 fichiers traités" and rows[0]["action"] == "Conversion"
    win.run_worker(QuickWorker(1))                           # sans history_action : pas de nouvelle entrée
    assert wait_until(qt_app, lambda: not win.is_busy())
    assert len(env.store.recent(module="fake")) == 1


def test_progress_with_known_total_starts_with_the_animated_band_by_default(make_window):
    """Hors Convert, un total connu conserve le départ en bande liquide historique."""
    win = make_window()
    win._on_worker_progress(0, 100)
    assert win.progress_bar.minimum() == win.progress_bar.maximum()
    assert not win.progress_bar.isHidden()


def test_unknown_total_shows_the_animated_band(make_window):
    """Inventaire sans total connu : une barre active, pas un silence visuel."""
    win = make_window()
    win._on_worker_progress(0, 0, "Inventaire")
    assert win.progress_bar.minimum() == win.progress_bar.maximum() == 0
    assert not win.progress_bar.isHidden()


def test_determinate_start_shows_a_fixed_zero_for_convert(make_window, qt_app):
    """Convert demande explicitement un 0 % fixe pour laisser voir ses segments."""
    win = make_window()
    worker = BlockingWorker()
    win.run_worker(worker, determinate_start=True)
    assert worker.started.wait(5)
    win._on_worker_progress(0, 100)
    assert (win.progress_bar.minimum(), win.progress_bar.maximum(), win.progress_bar.value()) == (0, 100, 0)
    worker.release.set()
    assert wait_until(qt_app, lambda: not win.is_busy())


def test_run_worker_keeps_the_liquid_bar_visible_for_a_minimum_time(make_window, qt_app):
    """Une application instantanée laisse quand même le temps de voir la barre s'animer."""
    win = make_window()
    started = time.monotonic()
    win.run_worker(QuickWorker(1), min_progress_ms=250)
    assert not win.progress_bar.isHidden()          # visible dès le départ, même sans progression
    assert wait_until(qt_app, lambda: not win.is_busy(), timeout=2)
    assert time.monotonic() - started >= 0.18       # le worker a fini bien avant, la barre est restée
    assert win.progress_bar.isHidden()


def test_dedup_progress_can_follow_the_worker_without_the_90_percent_cap(make_window, qt_app):
    win = make_window()
    worker = BlockingWorker()
    win.run_worker(worker, min_progress_ms=500, progress_cap=None)
    assert worker.started.wait(5)
    win._on_worker_progress(35, 100)
    assert win.progress_bar.value() == 35        # pas de plafond à 90 : la valeur est réelle
    win._on_worker_progress(100, 100)
    assert win.progress_bar.value() == 100       # la barre rejoint la zone d'import
    worker.release.set()
    assert wait_until(qt_app, lambda: not win.is_busy())


def test_import_zone_keeps_its_own_animation_after_a_run(make_window, qt_app):
    """Le mode instantané imposé pendant un scan ne doit pas rester pour l'import suivant."""
    win = make_window()
    progress = ImportProgress()
    progress.completion_ms = 20
    progress.min_progress_ms = 0
    progress.value_ms = 260
    win.run_worker(QuickWorker(2), import_progress=progress)
    assert progress.value_ms == 0
    assert wait_until(qt_app, lambda: not win.is_busy())
    assert progress.value_ms == 260


def test_import_zone_and_bottom_bar_show_the_same_percentage(make_window, qt_app):
    """Les deux barres consomment le même signal : leurs pourcentages doivent coïncider."""
    win = make_window()
    progress = ImportProgress()
    progress.completion_ms = 20
    progress.min_progress_ms = 0
    worker = BlockingWorker()
    win.run_worker(worker, import_progress=progress)
    assert worker.started.wait(5)
    worker.progress.emit(50, 100, "moitié")
    assert progress.bar.value() == win.progress_bar.value() == 50
    assert progress.bar.text() == win.progress_bar.text() == "50 %"
    worker.release.set()
    assert wait_until(qt_app, lambda: not win.is_busy())


def test_run_worker_import_progress_is_temporary(make_window, qt_app):
    win = make_window()
    progress = ImportProgress()
    progress.completion_ms = 20
    progress.min_progress_ms = 0
    progress.value_ms = 0
    win.run_worker(QuickWorker(2), import_progress=progress)
    assert progress.is_importing()
    assert wait_until(qt_app, lambda: not win.is_busy())
    assert not progress.is_importing()
    assert wait_until(qt_app, lambda: progress.isHidden(), timeout=2)


def test_run_worker_can_leave_progress_to_the_import_zone(make_window, qt_app):
    win = make_window()
    progress = ImportProgress()
    progress.completion_ms = 20
    progress.min_progress_ms = 0
    progress.value_ms = 0
    worker = ProgressBlockingWorker()
    win.run_worker(worker, import_progress=progress, show_progress=False)
    assert worker.started.wait(5)
    QTest.qWait(50)                              # laisse passer la progression du worker
    assert progress.is_importing()
    assert win.progress_bar.isHidden()           # aucune barre dans la barre d'actions
    worker.release.set()
    assert wait_until(qt_app, lambda: not win.is_busy())
    assert not progress.is_importing()


def test_a_finished_treatment_shows_a_liquid_notification(make_window, qt_app):
    win = make_window()
    win.run_worker(QuickWorker(1), history_action="Traitement")
    assert wait_until(qt_app, lambda: not win.is_busy())
    toast = getattr(win, "_azimut_notification", None)
    assert toast is not None
    assert toast.title() == SPEC.name and toast.message() == "1 fichiers traités"
    assert toast.kind() == "success"
    toast.dismiss()


def test_a_finished_treatment_prefers_its_short_notification_summary(make_window, qt_app):
    win = make_window()
    worker = QuickWorker(1)
    worker.notification_summary = "1 fichier(s) traité(s) · 0 erreur(s)"
    win.run_worker(worker, history_action="Conversion")
    assert wait_until(qt_app, lambda: not win.is_busy())
    toast = getattr(win, "_azimut_notification", None)
    assert toast is not None and toast.message() == worker.notification_summary
    toast.dismiss()


def test_an_import_without_history_does_not_show_a_notification(make_window, qt_app):
    win = make_window()
    win.run_worker(QuickWorker(1))
    assert wait_until(qt_app, lambda: not win.is_busy())
    assert getattr(win, "_azimut_notification", None) is None


def test_run_worker_can_animate_several_import_zones(make_window, qt_app):
    win = make_window()
    first, second = ImportProgress(), ImportProgress()
    for progress in (first, second):
        progress.completion_ms = 20
        progress.min_progress_ms = 0
        progress.value_ms = 0
    win.run_worker(QuickWorker(2), import_progress=[first, second])
    assert first.is_importing() and second.is_importing()
    assert wait_until(qt_app, lambda: not win.is_busy())
    assert not first.is_importing() and not second.is_importing()
    assert wait_until(qt_app, lambda: first.isHidden() and second.isHidden(), timeout=2)


def test_busy_changed_signal_tracks_worker_lifecycle(make_window, qt_app):
    win = make_window()
    states: list[bool] = []
    win.busyChanged.connect(states.append)
    w = BlockingWorker()
    win.run_worker(w)
    assert w.started.wait(5)
    assert states == [True]
    w.release.set()
    assert wait_until(qt_app, lambda: not win.is_busy())
    assert states == [True, False]


def test_quiet_worker_does_not_announce_busy_or_hold_sleep(make_window, qt_app, monkeypatch):
    """Une sonde interne ne doit ni animer l'onglet ni afficher « Veille suspendue »."""
    held: list[bool] = []

    @contextmanager
    def spy_keep_awake():
        held.append(True)
        yield

    monkeypatch.setattr(workers_mod, "keep_awake", spy_keep_awake)

    class QuietWorker(BlockingWorker):
        keeps_awake = False
        announces_busy = False

    win = make_window()
    states: list[bool] = []
    win.busyChanged.connect(states.append)
    w = QuietWorker()
    win.run_worker(w)
    assert w.started.wait(5)
    assert win.is_busy() and states == [] and held == []
    w.release.set()
    assert wait_until(qt_app, lambda: not win.is_busy())
    assert states == [] and held == []


def test_lock_widgets_disabled_then_reenabled_and_second_worker_refused(make_window, qt_app):
    win = make_window()
    locked, already_off = QPushButton("verrouillé"), QPushButton("déjà inactif")
    already_off.setEnabled(False)
    w = BlockingWorker()
    win.run_worker(w, lock_widgets=[locked, already_off])
    assert w.started.wait(5)
    assert win.is_busy() and not locked.isEnabled()
    assert not win.run_button.isEnabled() and win.cancel_button.isEnabled()

    second = QuickWorker()
    win.run_worker(second)
    assert not second.isRunning() and not second.isFinished()
    assert "déjà en cours" in win.log_panel.toPlainText()

    w.release.set()
    assert wait_until(qt_app, lambda: not win.is_busy())
    assert locked.isEnabled() and not already_off.isEnabled()   # l'état d'origine est restauré
    assert win.run_button.isEnabled() and not win.cancel_button.isEnabled()


def test_cancel_current(make_window, qt_app, env):
    win = make_window()
    cancelled: list[bool] = []
    completed: list[object] = []
    w = BlockingWorker()
    win.run_worker(w, on_cancelled=lambda: cancelled.append(True), on_completed=completed.append,
                   history_action="Analyse")
    assert w.started.wait(5)
    win.cancel_button.click()
    assert not win.cancel_button.isEnabled()                 # une seule demande d'annulation
    assert wait_until(qt_app, lambda: not win.is_busy() and bool(cancelled))
    assert w.is_cancelled() and cancelled == [True] and completed == []
    assert win.progress_bar.isHidden()
    assert "annulé" in win.log_panel.toPlainText().lower()
    assert [e.action for e in env.store.recent(module="fake")] == ["Analyse"]


def test_cancel_button_requires_a_full_hold(make_window, qt_app):
    win = make_window()
    win.show()
    qt_app.processEvents()
    w = BlockingWorker()
    win.run_worker(w)
    try:
        assert w.started.wait(5)
        assert isinstance(win.cancel_button, HoldConfirmButton)
        tip = win.cancel_button.toolTip()
        assert "Annuler le traitement en cours" in tip and "Maintenez" in tip
        assert win.cancel_button.accessibleDescription() == tip
        win.cancel_button._hold_ms = 120
        centre = win.cancel_button.rect().center()

        QTest.mouseClick(win.cancel_button, Qt.MouseButton.LeftButton, pos=centre)
        QTest.qWait(50)
        qt_app.processEvents()
        assert w.isRunning() and not w.is_cancelled()

        QTest.mousePress(win.cancel_button, Qt.MouseButton.LeftButton, pos=centre)
        QTest.qWait(260)
        QTest.mouseRelease(win.cancel_button, Qt.MouseButton.LeftButton, pos=centre)
        assert wait_until(qt_app, lambda: not win.is_busy())
        assert w.is_cancelled()
        assert not win.cancel_button.isEnabled()
    finally:
        if w.isRunning():
            w.release.set()
            w.wait(3000)


def test_preferences_cancel_button_remains_immediate(env):
    dlg = PreferencesDialog()
    try:
        cancels = [button for button in dlg.findChildren(QPushButton)
                   if button.text() == "Annuler"]
        assert len(cancels) == 1
        assert not isinstance(cancels[0], HoldConfirmButton)
    finally:
        dlg.close()


class MorphProbeWindow(ProbeWindow):
    """Fenêtre sonde qui place la barre d'actions dans la page, comme les vrais modules."""

    def __init__(self, spec, parent=None):
        super().__init__(spec, parent)
        self._content_layout.addWidget(self.action_bar)
        self._content_layout.addStretch(1)


class MorphWorkerWindow(MorphProbeWindow):
    """Fenêtre de test qui lance un worker bloquant à la fin du décompte."""

    def __init__(self, spec, parent=None):
        super().__init__(spec, parent)
        self.worker: BlockingWorker | None = None

    def on_run(self):
        self.calls.append("run")
        self.worker = BlockingWorker()
        self.run_worker(self.worker)


class MorphPauseWindow(MorphProbeWindow):
    """Fenêtre de test avec un bouton Pause entre le traitement et Annuler."""

    def __init__(self, spec, parent=None):
        super().__init__(spec, parent)
        self.worker: BlockingWorker | None = None
        self.pause_button = self._make_button("Pause", lambda: None, "pause")
        self.pause_button.setProperty("keep_with_next", True)
        self.pause_button.hide()
        self.action_layout.insertWidget(1, self.pause_button)
        self._action_morph.set_pause_button(self.pause_button)

    def on_run(self):
        self.calls.append("run")
        self.pause_button.show()
        self.action_layout.activate()
        self.worker = BlockingWorker()
        hide_pause = lambda _value=None: self.pause_button.hide()
        self.run_worker(self.worker, on_completed=hide_pause, on_failed=hide_pause,
                        on_cancelled=hide_pause)


class MorphActionsWindow(MorphWorkerWindow):
    """Fenêtre de test avec une action métier placée après Annuler."""

    def __init__(self, spec, parent=None):
        super().__init__(spec, parent)
        self.extra_button = self.add_action_button("Exporter", lambda: None)


class VetoWindow(MorphProbeWindow):
    def before_run(self) -> bool:
        return False


def _speed_up_morph(win: ModuleWindow) -> None:
    morph = win._action_morph
    for name in ("DURATION_INTRO", "DURATION_UNMERGE", "DURATION_SPLIT",
                 "DURATION_CANCEL_MERGE", "DURATION_CANCEL_EXIT", "DURATION_FADE",
                 "FRAME_MS"):
        setattr(morph, name, 20)
    morph.CANCEL_MIN_MS = 150


def _hidden_by_morph(button: QPushButton) -> bool:
    effect = button.graphicsEffect()
    return isinstance(effect, QGraphicsOpacityEffect) and effect.opacity() == 0.0


def test_action_morph_merges_the_capsule_and_cancels_the_countdown(make_window, qt_app):
    """Le clic fusionne Démarrer et Annuler en une capsule ; un clic sur la capsule annule le décompte."""
    win = make_window(MorphWorkerWindow)
    _speed_up_morph(win)
    win.resize(1200, 700)
    win.show()
    qt_app.processEvents()
    morph = win._action_morph
    assert morph._buttons_aligned()
    assert morph._running_text == "Traitement en cours…"
    win.run_button._countdown_ms = 5_000

    win.run_button.click()
    qt_app.processEvents()
    assert win.calls == [] and win.run_button.is_counting_down()
    assert morph.isVisible() and morph.state() == "countdown"
    assert _hidden_by_morph(win.run_button) and _hidden_by_morph(win.cancel_button)
    assert win.cancel_button.isEnabled()
    assert morph.geometry().width() >= win.run_button.width() + win.cancel_button.width()
    assert not morph.testAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents)

    QTest.mouseClick(morph, Qt.MouseButton.LeftButton, pos=morph.rect().center())
    assert not win.run_button.is_counting_down()
    assert morph.state() in ("unmerge", "idle")
    assert wait_until(qt_app, lambda: morph.state() == "idle")
    assert win.calls == []
    assert win.run_button.isEnabled() and not win.cancel_button.isEnabled()
    assert not _hidden_by_morph(win.run_button) and not _hidden_by_morph(win.cancel_button)
    assert not morph.isVisible()

    # Échap / Annuler pendant le décompte passe par le même garde-fou.
    win.run_button.click()
    assert wait_until(qt_app, lambda: morph.state() == "countdown")
    win.cancel_current()
    assert not win.run_button.is_counting_down()
    assert wait_until(qt_app, lambda: morph.state() == "idle")
    assert win.calls == []


def test_action_morph_splits_into_running_and_animates_cancellation(make_window, qt_app):
    """À la fin du décompte, la capsule se sépare en deux boutons ; l'annulation rejoue la fusion."""
    win = make_window(MorphWorkerWindow)
    _speed_up_morph(win)
    win.resize(1200, 700)
    win.show()
    qt_app.processEvents()
    morph = win._action_morph
    idle_description = win.run_button.accessibleDescription()
    worker = None
    try:
        win.run_button._countdown_ms = 40
        win.run_button.click()
        assert wait_until(qt_app, lambda: bool(win.worker))
        worker = win.worker
        assert worker is not None and worker.started.wait(5)
        assert morph.state() in ("split", "running")
        assert wait_until(qt_app, lambda: morph.state() == "running")
        assert win.is_busy()
        assert not win.run_button.isEnabled() and win.cancel_button.isEnabled()
        assert win.cancel_button.property("kind") == "danger"
        assert _hidden_by_morph(win.run_button) and not _hidden_by_morph(win.cancel_button)
        assert morph.testAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents)
        assert morph.geometry().width() == win.run_button.width()
        assert win.run_button.accessibleName() == "Traitement en cours…"
        assert win.run_button.accessibleDescription() == "Traitement en cours…"

        # Le bouton Annuler réel reste cliquable au-dessus de la superposition (maintien demandé).
        win.cancel_button._hold_ms = 60
        centre = win.cancel_button.rect().center()
        QTest.mousePress(win.cancel_button, Qt.MouseButton.LeftButton, pos=centre)
        QTest.qWait(140)
        QTest.mouseRelease(win.cancel_button, Qt.MouseButton.LeftButton, pos=centre)
        assert worker.is_cancelled()
        assert morph.state() in ("cancel_merge", "cancelling")
        assert wait_until(qt_app, lambda: morph.state() == "cancelling")
        assert wait_until(qt_app, lambda: not win.is_busy())
        assert wait_until(qt_app, lambda: morph.state() == "idle", timeout=3)
        assert win.run_button.isEnabled() and not win.cancel_button.isEnabled()
        assert win.cancel_button.property("kind") == "secondary"
        assert not _hidden_by_morph(win.run_button) and not _hidden_by_morph(win.cancel_button)
        assert not morph.isVisible()
        assert win.run_button.accessibleName() == ""
        assert win.run_button.accessibleDescription() == idle_description
        assert "annulé" in win.log_panel.toPlainText().lower()
    finally:
        if worker is not None and worker.isRunning():
            worker.release.set()
            worker.wait(3000)


def test_action_morph_widens_run_button_to_fit_the_running_label(make_window, qt_app):
    """Le bouton s'élargit pendant la séparation pour montrer tout « Traitement en cours… »."""
    win = make_window(MorphActionsWindow)
    _speed_up_morph(win)
    win._action_morph.DURATION_SPLIT = 800
    win.resize(1200, 700)
    win.show()
    qt_app.processEvents()
    morph = win._action_morph
    run, cancel, extra = win.run_button, win.cancel_button, win.extra_button
    idle_width = run.width()
    idle_extra_x = extra.geometry().x()
    worker = None
    try:
        assert run.text() == "Démarrer" and morph._running_text == "Traitement en cours…"
        run._countdown_ms = 30
        run.click()
        assert wait_until(qt_app, lambda: morph.state() == "split")
        worker = win.worker
        assert worker is not None
        morph._anim.stop()
        morph._done_cb = None
        morph._progress = 0.0
        morph._on_anim(0.0)
        qt_app.processEvents()
        assert run.width() == idle_width and run.fit_width() is None

        morph._progress = 0.13
        morph._on_anim(0.13)
        qt_app.processEvents()
        growing = run.width()
        assert idle_width < growing

        # À mi-parcours, le libellé est déjà peint et la largeur cible est installée.
        morph._progress = 0.5
        morph._on_anim(0.5)
        qt_app.processEvents()
        half_width = run.width()
        assert half_width > growing
        _icon_x, _text_x, label, _tw = morph._running_layout(
            QRectF(0, 0, run.width(), run.height()))
        assert label == "Traitement en cours…"

        morph._finish_split()
        qt_app.processEvents()
        assert morph.state() == "running"
        running_width = run.width()
        assert half_width == running_width
        assert run.fit_width() == running_width
        assert morph.geometry().width() == run.width()
        assert cancel.geometry().left() > run.geometry().right()
        assert extra.geometry().x() > idle_extra_x

        # Pendant la disparition, le libellé reste entier tant qu'il est peint.
        morph._anim.stop()
        morph._done_cb = None
        morph._start_fade()
        morph._anim.stop()
        morph._done_cb = None
        morph._progress = 0.15
        morph._on_anim(0.15)
        qt_app.processEvents()
        assert run.width() == running_width
        _icon_x, _text_x, label, _tw = morph._running_layout(
            QRectF(0, 0, run.width(), run.height()))
        assert label == "Traitement en cours…"
        morph._progress = 1.0
        morph._on_anim(1.0)
        morph._reset_to_idle()
        qt_app.processEvents()
        assert run.width() == idle_width
        assert run.fit_width() is None
        assert extra.geometry().x() == idle_extra_x

        worker.release.set()
        assert wait_until(qt_app, lambda: not win.is_busy(), timeout=3)
        assert morph.state() == "idle"
        assert run.width() == idle_width and run.fit_width() is None
        assert extra.geometry().x() == idle_extra_x
    finally:
        if worker is not None and worker.isRunning():
            worker.release.set()
            worker.wait(3000)


def test_action_morph_widens_capsule_to_fit_the_cancelling_label(
        make_window, qt_app, monkeypatch):
    """Un libellé d'annulation long élargit la capsule avant de s'afficher, puis elle se replie."""
    win = make_window(MorphActionsWindow)
    _speed_up_morph(win)
    win.resize(1200, 700)
    win.show()
    qt_app.processEvents()
    morph = win._action_morph
    run = win.run_button
    idle_width = run.width()
    worker = None
    try:
        run._countdown_ms = 30
        run.click()
        assert wait_until(qt_app, lambda: morph.state() == "split")
        worker = win.worker
        assert worker is not None
        morph._anim.stop()
        morph._done_cb = None
        morph._progress = 0.5
        morph._on_anim(0.5)
        morph._finish_split()
        qt_app.processEvents()
        running_width = run.width()
        long_label = "Annulation demandée par l'utilisateur, merci de patienter…"
        monkeypatch.setattr(morph, "_cancelling_text", lambda: long_label)
        morph.on_cancel_requested()
        morph._anim.stop()
        morph._done_cb = None
        assert morph.state() == "cancel_merge"
        target = morph._run_cancel_width
        assert target > running_width

        # La largeur finale est atteinte avant l'apparition du groupe d'annulation.
        morph._progress = 0.0
        morph._on_anim(0.0)
        assert run.width() == running_width
        morph._progress = morph.CANCEL_GROW_END * 0.5
        morph._on_anim(morph._progress)
        qt_app.processEvents()
        assert running_width < run.width() < target
        morph._progress = 1.0
        morph._on_anim(1.0)
        morph._finish_cancel_merge()
        qt_app.processEvents()
        assert morph.state() == "cancelling"
        assert run.width() == target
        _run, _cancel, combined = morph._local_rects()
        _spinner_x, text_x = morph._cancel_group_layout(combined)
        advance = QFontMetricsF(morph._font()).horizontalAdvance(long_label)
        assert text_x + advance <= combined.left() + combined.width() - 2
        assert morph._cancel_group_width(run.height()) <= combined.width()

        # La capsule garde sa largeur tant que le libellé d'annulation est peint.
        morph._start_cancel_exit()
        morph._anim.stop()
        morph._done_cb = None
        assert morph.state() == "cancel_exit"
        morph._progress = morph.CANCEL_FADE_END * 0.5
        morph._on_anim(morph._progress)
        qt_app.processEvents()
        assert run.width() == target
        morph._progress = 1.0
        morph._on_anim(1.0)
        morph._reset_to_idle()
        qt_app.processEvents()
        assert morph.state() == "idle"
        assert run.width() == idle_width and run.fit_width() is None
        worker.release.set()
        assert wait_until(qt_app, lambda: not win.is_busy(), timeout=3)
    finally:
        if worker is not None and worker.isRunning():
            worker.release.set()
            worker.wait(3000)


def test_action_morph_paints_every_state_without_painter_warning(make_window, qt_app):
    """Chaque état peint sans laisser de sauvegarde QPainter ouverte (avertissement Qt)."""
    win = make_window(MorphWorkerWindow)
    _speed_up_morph(win)
    win.resize(1200, 700)
    win.show()
    qt_app.processEvents()
    morph = win._action_morph
    warnings: list[str] = []
    previous = qInstallMessageHandler(
        lambda _mode, _context, message: warnings.append(message))
    try:
        morph.show()
        morph._sync_geometry()
        pixmap = QPixmap(max(1, morph.width()), max(1, morph.height()))
        for state in ("countdown", "unmerge", "split", "running", "fade",
                      "cancel_merge", "cancelling", "cancel_exit"):
            morph._state = state
            morph._progress = 0.5
            morph._cancel_done = True
            pixmap.fill(Qt.GlobalColor.transparent)
            morph.render(pixmap)
        qt_app.processEvents()
    finally:
        qInstallMessageHandler(previous)
        morph.stop()
        win.close()
    assert not [message for message in warnings if "QPainter" in message]


def test_action_morph_reveals_pause_between_running_and_cancel(make_window, qt_app, env):
    """La séparation de la capsule fait éclore Pause entre « en cours » et Annuler."""
    env.theme.set_theme("light")
    env.theme.set_kit("azimut")
    win = make_window(MorphPauseWindow)
    _speed_up_morph(win)
    win.resize(1200, 700)
    win.show()
    qt_app.processEvents()
    morph = win._action_morph
    morph.DURATION_SPLIT = 800
    pause, run, cancel = win.pause_button, win.run_button, win.cancel_button
    assert pause.isHidden()
    worker = None
    try:
        win.run_button._countdown_ms = 30
        win.run_button.click()
        assert wait_until(qt_app, lambda: morph.state() == "split")
        worker = win.worker
        assert worker is not None
        assert (run.geometry().right() < pause.geometry().left()
                and pause.geometry().right() < cancel.geometry().left())
        assert morph._buttons_aligned()
        assert morph.geometry().left() <= run.geometry().left()
        assert morph.geometry().right() >= cancel.geometry().right()
        assert not pause.isHidden() and _hidden_by_morph(pause)
        assert _hidden_by_morph(run) and _hidden_by_morph(cancel)

        # À mi-parcours, la capsule peinte au centre porte déjà la couleur Pause.
        morph._anim.stop()
        morph._done_cb = None
        morph._progress = 0.62
        morph.update()
        qt_app.processEvents()
        image = morph.grab().toImage()
        slot = morph._local_pause_rect()
        sample = image.pixelColor(round(slot.left() + 10), round(slot.top() + 3))
        assert sample.name() == token("pause"), (sample.name(), token("pause"))

        morph._finish_split()
        assert morph.state() == "running"
        assert not pause.isHidden() and not _hidden_by_morph(pause)
        assert not _hidden_by_morph(cancel)
        assert morph.geometry().width() == run.width()
        assert morph.testAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents)

        worker.release.set()
        assert wait_until(qt_app, lambda: not win.is_busy() and morph.state() == "idle")
        assert pause.isHidden()
    finally:
        if worker is not None and worker.isRunning():
            worker.release.set()
            worker.wait(3000)


@pytest.mark.parametrize("interruption", ["cancel", "finish"])
def test_action_morph_pause_cleans_up_when_split_is_interrupted(make_window, qt_app, interruption):
    """Annuler ou finir pendant la séparation ne laisse ni effet d'opacité ni bouton Pause."""
    win = make_window(MorphPauseWindow)
    _speed_up_morph(win)
    win._action_morph.DURATION_SPLIT = 600
    win.resize(1200, 700)
    win.show()
    qt_app.processEvents()
    morph = win._action_morph
    worker = None
    try:
        win.run_button._countdown_ms = 30
        win.run_button.click()
        assert wait_until(qt_app, lambda: morph.state() == "split")
        worker = win.worker
        assert worker is not None and morph._pause_active
        if interruption == "cancel":
            win.cancel_current()
        else:
            worker.release.set()
        assert wait_until(qt_app, lambda: not win.is_busy() and morph.state() == "idle", timeout=4)
        assert win.pause_button.isHidden()
        assert win.pause_button.graphicsEffect() is None
        assert win.cancel_button.graphicsEffect() is None
        assert win.cancel_button.property("kind") == "secondary"
        assert win.run_button.isEnabled() and win.run_button.graphicsEffect() is None
        assert not morph.isVisible() and not morph._pause_active
    finally:
        if worker is not None and worker.isRunning():
            worker.release.set()
            worker.wait(3000)


def test_action_morph_closes_the_capsule_when_countdown_has_no_worker(make_window, qt_app):
    """Un décompte terminé sans traitement (fenêtre sonde) referme la capsule sans laisser de bouton masqué."""
    win = make_window(MorphProbeWindow)
    _speed_up_morph(win)
    win.resize(1200, 700)
    win.show()
    qt_app.processEvents()
    morph = win._action_morph
    win.run_button._countdown_ms = 40
    win.run_button.click()
    assert wait_until(qt_app, lambda: win.calls == ["run"])
    assert wait_until(qt_app, lambda: morph.state() == "idle")
    assert not win.is_busy()
    assert win.run_button.isEnabled() and not win.cancel_button.isEnabled()
    assert not _hidden_by_morph(win.run_button) and not _hidden_by_morph(win.cancel_button)
    assert not morph.isVisible()


def test_action_cancel_is_hidden_at_rest_and_pushes_following_actions(make_window, qt_app):
    """Au repos Annuler est masqué ; la capsule l'ouvre et pousse les actions suivantes, puis les ramène."""
    from PySide6.QtTest import QTest

    win = make_window(MorphActionsWindow)
    _speed_up_morph(win)
    win.resize(1200, 700)
    win.show()
    qt_app.processEvents()
    QTest.qWait(20)
    morph = win._action_morph
    run, cancel, extra = win.run_button, win.cancel_button, win.extra_button
    idle = extra.geometry()
    assert cancel.isHidden() and not cancel.isEnabled()
    assert (win.action_layout.indexOf(run) < win.action_layout.indexOf(cancel)
            < win.action_layout.indexOf(extra))
    assert morph._buttons_aligned()

    win.run_button._countdown_ms = 5_000
    win.run_button.click()
    qt_app.processEvents()
    assert morph.state() == "countdown"
    assert cancel.isHidden() and _hidden_by_morph(cancel)
    assert extra.geometry().x() == idle.x()
    assert cancel.geometry().left() > run.geometry().right()

    # La poussée suit l'ouverture de la capsule, puis les actions reviennent au repos.
    morph._anim.stop()
    morph._done_cb = None
    morph._progress = 0.45
    morph._on_anim(0.45)
    qt_app.processEvents()
    mid = extra.geometry()
    assert idle.x() < mid.x()
    morph._progress = 1.0
    morph._on_anim(1.0)
    qt_app.processEvents()
    final = extra.geometry()
    assert final.x() == idle.x() + cancel.width() + 8
    assert mid.x() < final.x()

    win.cancel_current()
    assert wait_until(qt_app, lambda: morph.state() == "idle")
    assert extra.geometry().x() == idle.x()
    assert cancel.isHidden() and not cancel.isEnabled()
    assert win.action_layout.reveal_progress(cancel) == 0.0


def test_action_morph_early_cancel_returns_actions(make_window, qt_app):
    """Annuler le décompte avant la fin de l'ouverture remet les actions à leur place."""
    from PySide6.QtTest import QTest

    win = make_window(MorphActionsWindow)
    _speed_up_morph(win)
    win.resize(1200, 700)
    win.show()
    qt_app.processEvents()
    QTest.qWait(20)
    morph = win._action_morph
    run, cancel, extra = win.run_button, win.cancel_button, win.extra_button
    idle = extra.geometry()
    run._countdown_ms = 5_000
    run.click()
    qt_app.processEvents()
    morph._anim.stop()
    morph._done_cb = None
    morph._progress = 0.45
    morph._on_anim(0.45)
    qt_app.processEvents()
    assert extra.geometry().x() > idle.x()
    run.cancel_countdown()
    assert wait_until(qt_app, lambda: morph.state() == "idle")
    assert extra.geometry().x() == idle.x()
    assert cancel.isHidden()
    assert win.action_layout.reveal_progress(cancel) == 0.0


@pytest.mark.parametrize("width", [500, 360])
def test_action_morph_push_is_safe_on_multiple_lines(make_window, qt_app, width):
    """En barre étroite, la poussée garde la hauteur, l'ordre et les bords de la barre."""
    from PySide6.QtTest import QTest

    win = make_window(MorphActionsWindow)
    _speed_up_morph(win)
    extra2 = win.add_action_button("Exporter le rapport…", lambda: None)
    extra3 = win.add_action_button("Copier", lambda: None)
    win.action_bar.setFixedWidth(width)
    win.resize(1100, 700)
    win.show()
    qt_app.processEvents()
    QTest.qWait(30)
    qt_app.processEvents()
    morph = win._action_morph
    run, cancel = win.run_button, win.cancel_button
    extras = (win.extra_button, extra2, extra3)
    rest = [extra.geometry() for extra in extras]
    rest_height = win.action_bar.height()
    assert cancel.isHidden() and morph._buttons_aligned()

    run._countdown_ms = 5_000
    run.click()
    qt_app.processEvents()
    morph._anim.stop()
    morph._done_cb = None
    for progress in (0.45, 0.62, 0.82, 1.0):
        morph._progress = progress
        morph._on_anim(progress)
        qt_app.processEvents()
        assert win.action_bar.height() == rest_height
        geometry = [extra.geometry() for extra in extras]
        for before, after, extra in zip(rest, geometry, extras, strict=True):
            assert extra.isVisible()
            assert after.y() == before.y()
            assert after.left() >= 0
            assert after.right() <= win.action_bar.width()
        for index, first in enumerate(geometry):
            for second in geometry[index + 1:]:
                assert not first.intersects(second)
    run.cancel_countdown()
    assert wait_until(qt_app, lambda: morph.state() == "idle")
    assert [extra.geometry() for extra in extras] == rest
    assert win.action_bar.height() == rest_height
    assert cancel.isHidden()


def test_action_morph_push_and_capsule_follow_right_to_left(make_window, qt_app):
    """En RTL, Annuler s'ouvre à gauche de Démarrer et pousse les actions vers la gauche."""
    from PySide6.QtTest import QTest

    win = make_window(MorphActionsWindow)
    _speed_up_morph(win)
    win.resize(1200, 700)
    win.action_bar.setLayoutDirection(Qt.LayoutDirection.RightToLeft)
    win.show()
    qt_app.processEvents()
    QTest.qWait(30)
    qt_app.processEvents()
    morph = win._action_morph
    run, cancel, extra = win.run_button, win.cancel_button, win.extra_button
    idle = extra.geometry()
    assert cancel.isHidden() and morph._buttons_aligned()
    assert cancel.geometry().left() < run.geometry().left()
    assert cancel.geometry().right() <= run.geometry().left()

    run._countdown_ms = 5_000
    run.click()
    qt_app.processEvents()
    morph._anim.stop()
    morph._done_cb = None
    morph._progress = 0.45
    morph._on_anim(0.45)
    qt_app.processEvents()
    assert idle.x() > extra.geometry().x()
    morph._progress = 1.0
    morph._on_anim(1.0)
    qt_app.processEvents()
    assert extra.geometry().x() == idle.x() - cancel.width() - 8
    local_run, local_cancel, combined = morph._local_rects()
    assert local_cancel.left() < local_run.left()
    assert combined.left() <= local_cancel.left()
    assert combined.right() >= local_run.right()
    assert combined.width() >= local_run.width() + local_cancel.width() + 8
    assert morph._buttons_aligned()
    run.cancel_countdown()
    assert wait_until(qt_app, lambda: morph.state() == "idle")
    assert extra.geometry() == idle
    assert cancel.isHidden()


def test_action_morph_reduced_motion_with_following_actions(make_window, qt_app, env):
    """Mouvement réduit : les actions atteignent directement leur place puis reviennent."""
    from PySide6.QtTest import QTest

    previous = env.theme.reduce_motion()
    env.theme.set_reduce_motion(True)
    win = make_window(MorphActionsWindow)
    win.resize(1200, 700)
    win.show()
    qt_app.processEvents()
    QTest.qWait(20)
    morph = win._action_morph
    run, cancel, extra = win.run_button, win.cancel_button, win.extra_button
    idle = extra.geometry()
    worker = None
    try:
        run._countdown_ms = 30
        run.click()
        assert wait_until(qt_app, lambda: morph.state() == "running")
        worker = win.worker
        assert worker is not None and worker.started.wait(5)
        grow = run.width() - run.idle_width()          # bouton élargi pour le libellé de traitement
        assert grow > 0
        assert extra.geometry().x() == idle.x() + cancel.width() + 8 + grow
        assert cancel.isVisible()
        worker.release.set()
        assert wait_until(qt_app, lambda: not win.is_busy() and morph.state() == "idle")
        assert extra.geometry().x() == idle.x()
        assert cancel.isHidden() and not cancel.isEnabled()
    finally:
        env.theme.set_reduce_motion(previous)
        if worker is not None and worker.isRunning():
            worker.release.set()
            worker.wait(3000)


def test_action_morph_stop_clears_following_actions(make_window, qt_app):
    """Arrêter la superposition en pleine poussée laisse la barre au repos."""
    from PySide6.QtTest import QTest

    win = make_window(MorphActionsWindow)
    _speed_up_morph(win)
    win.resize(1200, 700)
    win.show()
    qt_app.processEvents()
    QTest.qWait(20)
    morph = win._action_morph
    run, cancel, extra = win.run_button, win.cancel_button, win.extra_button
    idle = extra.geometry()
    run._countdown_ms = 5_000
    run.click()
    qt_app.processEvents()
    morph._anim.stop()
    morph._done_cb = None
    morph._progress = 0.45
    morph._on_anim(0.45)
    qt_app.processEvents()
    morph.stop()
    qt_app.processEvents()
    assert morph.state() == "idle"
    assert extra.geometry() == idle
    assert cancel.isHidden() and cancel.graphicsEffect() is None
    assert win.action_layout.reveal_progress(cancel) == 0.0
    run.cancel_countdown()


def test_action_morph_returns_actions_and_hides_cancel_after_work(make_window, qt_app):
    """Après le traitement, Annuler disparaît et les actions reprennent leur place collée à Démarrer."""
    from PySide6.QtTest import QTest

    win = make_window(MorphActionsWindow)
    _speed_up_morph(win)
    win.resize(1200, 700)
    win.show()
    qt_app.processEvents()
    QTest.qWait(20)
    morph = win._action_morph
    run, cancel, extra = win.run_button, win.cancel_button, win.extra_button
    idle = extra.geometry()
    worker = None
    try:
        run._countdown_ms = 40
        run.click()
        assert wait_until(qt_app, lambda: morph.state() == "running")
        worker = win.worker
        assert worker is not None and worker.started.wait(5)
        assert cancel.isVisible() and not _hidden_by_morph(cancel)
        grow = run.width() - run.idle_width()          # bouton élargi pour le libellé de traitement
        assert grow > 0
        assert extra.geometry().x() == idle.x() + cancel.width() + 8 + grow
        worker.release.set()
        assert wait_until(qt_app, lambda: not win.is_busy() and morph.state() == "idle")
        assert extra.geometry().x() == idle.x()
        assert cancel.isHidden() and not cancel.isEnabled()
        assert cancel.graphicsEffect() is None
        assert win.action_layout.reveal_progress(cancel) == 0.0
    finally:
        if worker is not None and worker.isRunning():
            worker.release.set()
            worker.wait(3000)


def test_cancel_appears_only_while_an_external_worker_runs(make_window, qt_app):
    """Un traitement hors Démarrer montre Annuler pendant son exécution et pousse les actions."""
    win = make_window(MorphActionsWindow)
    win.resize(1200, 700)
    win.show()
    qt_app.processEvents()
    cancel = win.cancel_button
    extra = win.extra_button
    idle = extra.geometry()
    assert cancel.isHidden()
    worker = BlockingWorker()
    win.run_worker(worker)
    try:
        assert worker.started.wait(5)
        qt_app.processEvents()
        assert cancel.isVisible() and not cancel.isHidden() and cancel.isEnabled()
        assert cancel.property("kind") == "danger"
        assert cancel.geometry().left() > win.run_button.geometry().right()
        assert extra.geometry().x() == idle.x() + cancel.width() + 8
        worker.release.set()
        assert wait_until(qt_app, lambda: not win.is_busy())
        qt_app.processEvents()
        assert cancel.isHidden() and not cancel.isEnabled()
        assert cancel.property("kind") == "secondary"
        assert extra.geometry() == idle
        assert win.action_layout.reveal_progress(cancel) == 0.0
    finally:
        if worker.isRunning():
            worker.release.set()
            worker.wait(3000)


def test_external_cancel_replays_the_cancelling_capsule(make_window, qt_app, monkeypatch):
    """Annuler un traitement hors décompte (ex. « Appliquer les modifications ») rejoue la capsule."""
    win = make_window(MorphActionsWindow)
    _speed_up_morph(win)
    win.resize(1200, 700)
    win.show()
    qt_app.processEvents()
    morph = win._action_morph
    run, cancel, extra = win.run_button, win.cancel_button, win.extra_button
    idle_width = run.idle_width()
    idle_extra_x = extra.geometry().x()
    worker = BlockingWorker()
    win.run_worker(worker)
    try:
        assert worker.started.wait(5)
        qt_app.processEvents()
        assert cancel.isVisible() and cancel.isEnabled()
        assert cancel.property("kind") == "danger"
        assert not morph.isVisible() and morph.state() == "idle"
        long_label = "Annulation demandée par l'utilisateur, merci de patienter…"
        monkeypatch.setattr(morph, "_cancelling_text", lambda: long_label)
        win.cancel_current()
        assert worker.is_cancelled()
        assert morph.state() == "cancel_merge" and morph.isVisible()
        morph._anim.stop()
        morph._done_cb = None
        target = morph._run_cancel_width
        assert target > idle_width
        # La largeur part de celle du bouton au repos, sans saut, puis atteint la cible.
        morph._progress = 0.0
        morph._on_anim(0.0)
        qt_app.processEvents()
        assert run.width() == idle_width
        morph._progress = morph.CANCEL_GROW_END * 0.5
        morph._on_anim(morph._progress)
        qt_app.processEvents()
        assert idle_width < run.width() < target
        morph._progress = 1.0
        morph._on_anim(1.0)
        morph._finish_cancel_merge()
        qt_app.processEvents()
        assert morph.state() == "cancelling"
        assert run.width() == target
        _run, _cancel, combined = morph._local_rects()
        _spinner_x, text_x = morph._cancel_group_layout(combined)
        advance = QFontMetricsF(morph._font()).horizontalAdvance(long_label)
        assert text_x + advance <= combined.left() + combined.width() - 2
        assert morph._cancel_group_width(run.height()) <= combined.width()
        assert _hidden_by_morph(run) and _hidden_by_morph(cancel)
        worker.release.set()
        assert wait_until(qt_app, lambda: not win.is_busy() and morph.state() == "idle", timeout=3)
        qt_app.processEvents()
        assert run.width() == idle_width and run.fit_width() is None
        assert not _hidden_by_morph(run)
        assert cancel.isHidden() and not cancel.isEnabled()
        assert cancel.property("kind") == "secondary"
        assert extra.geometry().x() == idle_extra_x
        assert not morph.isVisible()
    finally:
        if worker.isRunning():
            worker.release.set()
            worker.wait(3000)


def test_external_restart_during_cancel_capsule_keeps_cancel_available(make_window, qt_app):
    """Un travail externe lancé pendant la capsule d'annulation garde Annuler actif."""
    win = make_window(MorphActionsWindow)
    _speed_up_morph(win)
    win.resize(1200, 700)
    win.show()
    qt_app.processEvents()
    morph = win._action_morph
    cancel = win.cancel_button
    first = BlockingWorker()
    win.run_worker(first)
    second = None
    try:
        assert first.started.wait(5)
        qt_app.processEvents()
        win.cancel_current()
        first.release.set()
        assert wait_until(qt_app, lambda: not win.is_busy())
        qt_app.processEvents()
        # Fige la capsule d'annulation du premier travail avant sa fin.
        morph._anim.stop()
        morph._done_cb = None
        morph._delay.stop()
        assert morph.state() in ("cancel_merge", "cancelling", "cancel_exit")
        second = BlockingWorker()
        win.run_worker(second)
        assert second.started.wait(5)
        qt_app.processEvents()
        assert morph.state() == "idle" and not morph.isVisible() and morph._external_work
        assert cancel.isVisible() and not cancel.isHidden() and cancel.isEnabled()
        assert cancel.property("kind") == "danger"
        assert not _hidden_by_morph(cancel)
        second.release.set()
        assert wait_until(qt_app, lambda: not win.is_busy() and morph.state() == "idle")
        qt_app.processEvents()
        assert cancel.isHidden() and cancel.property("kind") == "secondary"
        assert not morph._external_work
    finally:
        for worker in (first, second):
            if worker is not None and worker.isRunning():
                worker.release.set()
                worker.wait(3000)


def test_before_run_false_blocks_the_countdown(make_window):
    win = make_window(VetoWindow)
    win.run_button.click()
    assert win.calls == []
    assert not win.run_button.is_counting_down()
    assert win._action_morph.state() == "idle"
    assert not win._action_morph.isVisible()


def test_action_morph_honors_reduced_motion(make_window, qt_app, env):
    previous = env.theme.reduce_motion()
    env.theme.set_reduce_motion(True)
    win = make_window(MorphWorkerWindow)
    win.resize(1200, 700)
    win.show()
    qt_app.processEvents()
    morph = win._action_morph
    worker = None
    try:
        win.run_button._countdown_ms = 30
        win.run_button.click()
        assert morph.state() == "countdown"
        assert wait_until(qt_app, lambda: bool(win.worker))
        worker = win.worker
        assert worker is not None and worker.started.wait(5)
        assert morph.state() == "running"
        assert win.run_button.graphicsEffect() is not None
        worker.release.set()
        assert wait_until(qt_app, lambda: not win.is_busy() and morph.state() == "idle")
        assert win.run_button.isEnabled() and not win.cancel_button.isEnabled()
    finally:
        env.theme.set_reduce_motion(previous)
        if worker is not None and worker.isRunning():
            worker.release.set()
            worker.wait(3000)


def test_worker_failure(make_window, qt_app, env):
    win = make_window()
    failures: list[str] = []
    win.run_worker(QuickWorker(1, fail=True), on_failed=failures.append, history_action="Analyse")
    assert wait_until(qt_app, lambda: not win.is_busy() and bool(failures))
    assert "boum" in failures[0]
    assert "Échec" in win.log_panel.toPlainText()
    assert win.progress_bar.isHidden()
    assert win.run_button.isEnabled()
    assert env.store.recent(module="fake")[0].summary.startswith("Échec")


def test_failing_callback_does_not_break_window(make_window, qt_app):
    win = make_window()

    def bad(_result):
        raise ValueError("rappel défaillant")

    win.run_worker(QuickWorker(1), on_completed=bad)
    assert wait_until(qt_app, lambda: not win.is_busy())
    assert wait_until(qt_app, lambda: "rappel défaillant" in win.log_panel.toPlainText())
    win.run_worker(QuickWorker(1))                           # la fenêtre reste utilisable
    assert wait_until(qt_app, lambda: not win.is_busy())


def test_close_cancels_running_worker(make_window, qt_app):
    """La fermeture ne bloque pas le fil graphique : elle annule puis attend la fin réelle."""
    win = make_window()
    w = BlockingWorker()
    win.run_worker(w)
    assert w.started.wait(5)
    assert not win.close()
    assert win._close_pending and w.is_cancelled()
    assert wait_until(qt_app, lambda: not w.isRunning() and not win._close_pending)


class CloseCountingWindow(ProbeWindow):
    def __init__(self, spec, parent=None):
        super().__init__(spec, parent)
        self.close_events = 0

    def closeEvent(self, event):
        self.close_events += 1
        super().closeEvent(event)


def test_close_is_deferred_until_the_worker_really_stops(make_window, qt_app):
    """Un worker qui ignore l'annulation ne doit pas être détruit avec la fenêtre : la fermeture est
    refusée puis reportée à sa fin réelle (CORE-5)."""
    win = make_window(CloseCountingWindow)
    w = StubbornWorker()
    win.run_worker(w)
    assert w.started.wait(5)
    event = QCloseEvent()
    win.closeEvent(event)
    assert not event.isAccepted(), "la fenêtre a accepté sa fermeture alors que le worker tourne encore"
    assert win._close_pending and win.close_events == 1
    assert wait_until(qt_app, lambda: win.close_events == 2), "la fermeture reportée n'a pas eu lieu"
    assert not win._close_pending and not win.is_busy()


# ── Boîte de préférences ─────────────────────────────────────────────────────
def test_preferences_dialog_initial_state(env):
    env.theme.set_zoom(1.2)                                  # valeur hors liste : choix le plus proche (125 %)
    dlg = PreferencesDialog()
    assert dlg.theme_combo.currentData() == "system"
    assert dlg.zoom_combo.currentData() == 1.25 and dlg.zoom_combo.currentText() == "125 %"
    # Le sélecteur doit proposer les deux crans sous 90 %, seuls à atteindre le plancher du moteur.
    assert [dlg.zoom_combo.itemData(i) for i in range(dlg.zoom_combo.count())][:3] == [0.8, 0.85, 0.9]
    assert dlg.icon_combo.currentData() == "papicons"
    assert [dlg.icon_combo.itemData(i) for i in range(dlg.icon_combo.count())] == [
        "papicons", "solar", "vadivam", "animated"]
    assert dlg.selection_combo.currentData() == "bar"
    assert any(label.text() == "Sélection de ligne" for label in dlg.findChildren(QLabel))
    assert "tableaux et les arbres" in dlg.selection_combo.toolTip()
    assert dlg.appearance_preview.state()[3] == "bar"
    assert set(dlg.fields) == {"ffmpeg", "ffprobe", "exiftool"}
    assert dlg.chips["ffmpeg"].text() == "embarqué · 7.1"
    assert dlg.chips["exiftool"].text() == "introuvable"


def test_preferences_language_combo_ignores_wheel_events(env, qt_app):
    dlg = PreferencesDialog()
    try:
        combo = dlg.language_combo
        before = combo.currentIndex()
        event = QWheelEvent(QPointF(10, 10), QPointF(10, 10), QPoint(0, 0), QPoint(0, 120),
                            Qt.MouseButton.NoButton, Qt.KeyboardModifier.NoModifier,
                            Qt.ScrollPhase.NoScrollPhase, False)
        QApplication.sendEvent(combo, event)
        assert combo.currentIndex() == before
        assert not event.isAccepted()
    finally:
        dlg.deleteLater()


def test_preferences_sections_use_glass_tabs(env, qt_app):
    from azimut.ui.glass import GlassTabBar

    page = PreferencesPage()
    try:
        assert isinstance(page.tab_switch, GlassTabBar)
        assert page.tab_switch.objectName() == "PreferencesTabs"
        assert page.tab_switch.accessibleName() == "Sections des préférences"
        labels = [page.tab_switch.tabText(i) for i in range(page.tab_switch.count())]
        assert labels == ["Apparence", "Accessibilité", "Notifications", "Mises à jour",
                          "Langue", "Outils externes"]
        assert page.content_stack.count() == len(labels)
        assert page.tab_switch.currentIndex() == page.APPEARANCE == 0
        assert page.content_stack.currentIndex() == 0
        assert len(page.findChildren(Card)) == len(labels)
        sections = ((page.APPEARANCE, "Apparence"),
                    (page.ACCESSIBILITY, "Accessibilité"),
                    (page.NOTIFICATIONS, "Notifications"),
                    (page.UPDATES, "Mises à jour"),
                    (page.LANGUAGE, "Langue"),
                    (page.TOOLS, "Outils externes"))
        for index, expected in sections:
            page.tab_switch.setCurrentIndex(index)
            assert page.content_stack.currentIndex() == index
            assert page.content_stack.accessibleName() == expected
            card = page.content_stack.currentWidget().findChild(Card)
            assert card is not None and card.title_label.text() == expected
    finally:
        page.deleteLater()


def test_preferences_section_change_returns_to_the_top(env, qt_app):
    page = PreferencesPage()
    try:
        page.resize(760, 420)
        page.show()
        qt_app.processEvents()
        bar = page.scroll.verticalScrollBar()
        assert bar.maximum() > 0
        bar.setValue(bar.maximum())
        page.tab_switch.setCurrentIndex(page.ACCESSIBILITY)
        qt_app.processEvents()
        assert page.content_stack.currentIndex() == page.ACCESSIBILITY
        assert bar.value() == 0
    finally:
        page.close()
        page.deleteLater()


def test_preferences_tabs_reuse_the_glass_capsule(env, qt_app):
    from azimut.ui.glass import GlassTabBar

    dlg = PreferencesDialog()
    try:
        dlg.resize(900, 700)
        dlg.show()
        qt_app.processEvents()
        bar = dlg.page.tab_switch
        assert isinstance(bar, GlassTabBar) and bar.isVisible()
        bar.setCurrentIndex(dlg.page.NOTIFICATIONS)
        assert bar._animating
        deadline = time.monotonic() + 2.0
        while bar._animating and time.monotonic() < deadline:
            QTest.qWait(20)
        qt_app.processEvents()
        assert not bar._animating
        assert bar.currentIndex() == dlg.page.NOTIFICATIONS
    finally:
        dlg.close()


def test_preferences_tabs_compact_when_narrow(env, qt_app):
    font, sheet, pal = qt_app.font(), qt_app.styleSheet(), qt_app.palette()
    page = None
    try:
        env.theme.apply(qt_app)
        page = PreferencesPage()
        page.resize(520, 700)
        page.show()
        qt_app.processEvents()
        bar = page.tab_switch
        assert bar.property("compact") is True
        width = sum(bar.tabSizeHint(i).width() for i in range(bar.count()))
        assert width <= bar.width()
        assert bar.tabRect(bar.count() - 1).right() < bar.width()
    finally:
        if page is not None:
            page.close()
            page.deleteLater()
        qt_app.setFont(font)
        qt_app.setPalette(pal)
        qt_app.setStyleSheet(sheet)


def test_preferences_tabs_cycle_between_compact_and_wide(env, qt_app):
    font, sheet, pal = qt_app.font(), qt_app.styleSheet(), qt_app.palette()
    page = None
    try:
        env.theme.set_zoom(1.5)
        env.theme.apply(qt_app)
        page = PreferencesPage()
        page.resize(760, 800)
        page.show()
        qt_app.processEvents()
        bar = page.tab_switch
        assert bar.property("compact") is True
        assert bar.tabRect(bar.count() - 1).right() < bar.width()
        page.resize(1024, 800)
        qt_app.processEvents()
        assert bar.property("compact") is False
        width = sum(bar.tabSizeHint(i).width() for i in range(bar.count()))
        assert bar.width() >= width
        assert bar.tabRect(bar.count() - 1).right() < bar.width()
        page.resize(760, 800)
        qt_app.processEvents()
        assert bar.property("compact") is True
        assert bar.tabRect(bar.count() - 1).right() < bar.width()
    finally:
        if page is not None:
            page.close()
            page.deleteLater()
        qt_app.setFont(font)
        qt_app.setPalette(pal)
        qt_app.setStyleSheet(sheet)


def test_preferences_tabs_fit_at_minimum_width_150(env, qt_app):
    font, sheet, pal = qt_app.font(), qt_app.styleSheet(), qt_app.palette()
    page = None
    try:
        env.theme.set_zoom(1.5)
        env.theme.apply(qt_app)
        page = PreferencesPage()
        page.resize(680, 800)
        page.show()
        qt_app.processEvents()
        bar = page.tab_switch
        assert bar.property("dense") is True
        assert bar.tabRect(bar.count() - 1).right() < bar.width()
    finally:
        if page is not None:
            page.close()
            page.deleteLater()
        qt_app.setFont(font)
        qt_app.setPalette(pal)
        qt_app.setStyleSheet(sheet)


def test_preferences_cards_and_language_field_stay_compact(env, qt_app):
    """Les cartes gardent une largeur de lecture et le champ de langue reste court."""
    dlg = PreferencesDialog()
    dlg.resize(1400, 900)
    dlg.show()
    qt_app.processEvents()
    cards = dlg.page.findChildren(Card)
    assert len(cards) >= 3
    assert all(card.width() <= dlg.page.CONTENT_MAX_WIDTH for card in cards)
    assert dlg.language_combo.width() <= 320
    dlg.close()


def test_preferences_dialog_saves_on_accept(env, monkeypatch, tmp_path):
    refreshed: list[int] = []
    monkeypatch.setattr(binaries, "refresh", lambda *a, **k: refreshed.append(1) or {})
    custom = tmp_path / "mon_ffmpeg"
    dlg = PreferencesDialog()
    dlg.theme_combo.setCurrentIndex(dlg.theme_combo.findData("light"))
    dlg.zoom_combo.setCurrentIndex(dlg.zoom_combo.findData(1.25))
    dlg.icon_combo.setCurrentIndex(dlg.icon_combo.findData("animated"))
    dlg.fields["ffmpeg"].set_path(str(custom))
    assert env.theme.theme() == "dark"                       # rien n'est écrit avant la validation
    dlg.accept()
    assert env.theme.theme() == "light" and env.theme.zoom() == 1.25
    assert env.theme.icon_theme() == "animated"
    assert env.prefs.get("zoom") == 1.25 and env.prefs.get("icon_theme") == "animated"
    assert env.prefs.get("theme") == "light"                 # le thème est mémorisé
    assert env.prefs.get("binaries.ffmpeg") == str(custom)
    assert refreshed == [1]


def test_preferences_appearance_preview_follows_each_display_choice(env):
    """Thème, taille, icônes et sélection changent l'aperçu avant « Enregistrer »."""
    dlg = PreferencesDialog()
    zoom = float(dlg.zoom_combo.currentData())
    assert dlg.appearance_preview.state() == (
        "system", zoom, "papicons", "bar", dlg.high_contrast.isChecked())
    assert env.theme.appearance() == "system"
    dlg.theme_combo.setCurrentIndex(dlg.theme_combo.findData("light"))
    dlg.zoom_combo.setCurrentIndex(dlg.zoom_combo.findData(1.25))
    dlg.icon_combo.setCurrentIndex(dlg.icon_combo.findData("animated"))
    dlg.selection_combo.setCurrentIndex(dlg.selection_combo.findData("outline"))
    assert dlg.appearance_preview.state()[:4] == ("light", 1.25, "animated", "outline")
    assert env.theme.appearance() == "system"       # rien n'est appliqué avant la validation
    assert env.theme.selection_style() == "bar"
    dlg.accept()
    assert env.theme.appearance() == "light" and env.theme.zoom() == 1.25
    assert env.theme.icon_theme() == "animated"
    assert env.theme.selection_style() == "outline"
    assert env.prefs.get("selection_style") == "outline"


def test_preferences_offer_solar_and_vadivam_icon_packs(env):
    """Le sélecteur d'icônes propose Solar et Vadivam, avec leur aperçu avant validation."""
    dlg = PreferencesDialog()
    assert [dlg.icon_combo.itemText(i) for i in range(dlg.icon_combo.count())] == [
        "Papicons", "Solar", "Vadivam", "Lucide Animées"]
    assert "Solar :" in dlg.icon_combo.toolTip() and "Vadivam :" in dlg.icon_combo.toolTip()
    dlg.icon_combo.setCurrentIndex(dlg.icon_combo.findData("solar"))
    assert dlg.appearance_preview.state()[2] == "solar"
    assert env.theme.icon_theme() == "papicons"             # rien n'est appliqué avant la validation
    dlg.accept()
    assert env.theme.icon_theme() == "solar"
    assert env.prefs.get("icon_theme") == "solar"
    assert dlg.appearance_preview.state()[2] == "solar"


def test_preferences_appearance_preview_grows_with_the_chosen_text_size(env):
    """L'aperçu suit la taille choisie, sans attendre l'enregistrement."""
    dlg = PreferencesDialog()
    dlg.zoom_combo.setCurrentIndex(dlg.zoom_combo.findData(0.8))
    small = dlg.appearance_preview.height()
    dlg.zoom_combo.setCurrentIndex(dlg.zoom_combo.findData(1.5))
    assert dlg.appearance_preview.height() > small


def test_preferences_dialog_reject_writes_nothing(env):
    dlg = PreferencesDialog()
    dlg.theme_combo.setCurrentIndex(dlg.theme_combo.findData("light"))
    dlg.fields["ffmpeg"].set_path("/quelque/part")
    dlg.reject()
    assert env.theme.theme() == "dark" and not env.prefs.get("binaries.ffmpeg")


def test_preferences_appearance_preview_fits_at_150_percent(env, qt_app):
    """À 150 %, l'aperçu reste dans la carte, sans défilement horizontal."""
    env.theme.set_zoom(1.5)
    dlg = PreferencesDialog()
    try:
        dlg.resize(760, 900)
        dlg.show()
        qt_app.processEvents()
        page = dlg.page
        assert page.scroll.horizontalScrollBar().maximum() == 0
        right = dlg.appearance_preview.mapTo(
            page.scroll.viewport(), dlg.appearance_preview.rect().bottomRight()).x()
        assert right <= page.scroll.viewport().width()
    finally:
        dlg.close()


def test_preferences_icon_buttons_use_segments_and_fit_a_narrow_window(env, qt_app):
    """Le thème d'icônes se choisit en boutons segmentés, sans défilement à 680 px."""
    from azimut.ui.controls import SegmentedControl

    env.theme.set_zoom(1.5)
    dlg = PreferencesDialog()
    try:
        assert isinstance(dlg.icon_combo, SegmentedControl)
        dlg.resize(680, 900)
        dlg.show()
        qt_app.processEvents()
        assert dlg.page.scroll.horizontalScrollBar().maximum() == 0
    finally:
        dlg.close()


def test_preferences_text_size_uses_segments_and_fits_a_narrow_window(env, qt_app):
    """La taille du texte se choisit en boutons segmentés, sans défilement à 680 px."""
    from azimut.ui.controls import SegmentedControl

    for zoom in (1.5, 1.6):
        env.theme.set_zoom(zoom)
        dlg = PreferencesDialog()
        try:
            assert isinstance(dlg.zoom_combo, SegmentedControl)
            assert [dlg.zoom_combo.itemText(i) for i in range(dlg.zoom_combo.count())] == [
                "80 %", "85 %", "90 %", "100 %", "110 %", "125 %", "150 %"]
            dlg.resize(680, 900)
            dlg.show()
            qt_app.processEvents()
            assert dlg.page.scroll.horizontalScrollBar().maximum() == 0
        finally:
            dlg.close()


def test_preferences_appearance_selectors_share_the_same_left_edge(env, qt_app):
    """Thème, kit, style, taille, icônes et sélection commencent au même bord gauche."""
    for zoom, width in ((1.0, 760), (1.5, 680), (1.6, 680)):
        env.theme.set_zoom(zoom)
        dlg = PreferencesDialog()
        try:
            dlg.resize(width, 900)
            dlg.show()
            qt_app.processEvents()
            page = dlg.page
            controls = (page.theme_combo, page.kit_combo, page.style_combo, page.zoom_combo,
                        page.icon_combo, page.selection_combo)
            lefts = {control.mapTo(page, control.rect().topLeft()).x() for control in controls}
            assert len(lefts) == 1
        finally:
            dlg.close()


def test_preferences_reject_keeps_the_selection_style(env):
    """Annuler ne change ni la préférence ni l'aperçu enregistré."""
    dlg = PreferencesDialog()
    dlg.selection_combo.setCurrentIndex(dlg.selection_combo.findData("outline"))
    dlg.reject()
    assert env.theme.selection_style() == "bar"
    assert env.prefs.get("selection_style") == "bar"


def test_preferences_dialog_saves_accessibility_flags(env):
    dlg = PreferencesDialog()
    dlg.reduce_motion.setChecked(True)
    dlg.reduce_transparency.setChecked(True)
    dlg.high_contrast.setChecked(True)
    dlg.accept()
    assert env.prefs.get("reduce_motion") is True
    assert env.prefs.get("reduce_transparency") is True
    assert env.prefs.get("high_contrast") is True
    assert env.theme.reduce_motion() and env.theme.reduce_transparency() and env.theme.high_contrast()


def test_preferences_dialog_has_a_single_detect_button(env):
    """Un seul bouton relance les trois outils : chaque ligne n'en porte plus un."""
    dlg = PreferencesDialog()
    assert dlg.detect_button.text() == "Détecter"
    labels = [button.text() for button in dlg.findChildren(QPushButton)]
    assert labels.count("Détecter") == 1


def test_preferences_dialog_detect_button(env, monkeypatch):
    calls: list[int] = []
    infos = {"ffmpeg": BinaryInfo("ffmpeg", Path("/usr/bin/ffmpeg"), "system", "7.0"),
             "ffprobe": BinaryInfo("ffprobe", None, "missing", ""),
             "exiftool": BinaryInfo("exiftool", Path("/x/exiftool"), "custom", "12.76")}
    monkeypatch.setattr(binaries, "refresh", lambda *a, **k: calls.append(1) or infos)
    dlg = PreferencesDialog()
    dlg.detect_button.click()
    assert calls == [1]
    assert dlg.chips["ffmpeg"].text() == "système · 7.0"
    assert dlg.chips["ffprobe"].text() == "introuvable" and dlg.chips["ffprobe"].property("level") == "err"
    assert dlg.chips["exiftool"].text() == "personnalisé · 12.76"
    assert dlg.detect_button.isEnabled()


def test_describe_binary_warns_about_outdated_version():
    info = BinaryInfo("exiftool", Path("/usr/bin/exiftool"), "system", "12.20", outdated=True)
    text, level, tip = describe_binary(info)
    assert text == "⚠ système · 12.20" and level == "warn"
    # Chemin rendu par pathlib : les séparateurs suivent la plateforme.
    assert "12.24" in tip and str(Path("/usr/bin/exiftool")) in tip


def test_preferences_dialog_detect_shows_outdated_version(env, monkeypatch):
    infos = {"ffmpeg": BinaryInfo("ffmpeg", Path("/usr/bin/ffmpeg"), "system", "5.1"),
             "ffprobe": BinaryInfo("ffprobe", None, "missing", ""),
             "exiftool": BinaryInfo("exiftool", Path("/x/exiftool"), "system", "12.20", outdated=True)}
    monkeypatch.setattr(binaries, "refresh", lambda *a, **k: infos)
    dlg = PreferencesDialog()
    dlg.detect_button.click()
    chip = dlg.chips["exiftool"]
    assert chip.text() == "système · 12.20" and chip.property("level") == "warn"
    assert "minimum recommandé (12.24)" in chip.toolTip()


def test_preferences_dialog_detect_failure_is_reported(env, monkeypatch):
    def boom(*_args, **_kwargs):
        raise OSError("lecture impossible")
    monkeypatch.setattr(binaries, "refresh", boom)
    dlg = PreferencesDialog()
    dlg.detect_button.click()
    assert all(chip.property("level") == "err" for chip in dlg.chips.values())
    assert "détection impossible" in dlg.chips["ffmpeg"].text()
    assert dlg.detect_button.isEnabled()
    assert dlg.detect_button.text() == "Détecter"


def test_preferences_dialog_typed_chip_resets_when_the_field_changes(env, monkeypatch):
    infos = {"ffmpeg": BinaryInfo("ffmpeg", Path("/usr/bin/ffmpeg"), "system", "7.0"),
             "ffprobe": BinaryInfo("ffprobe", None, "missing", ""),
             "exiftool": BinaryInfo("exiftool", Path("/x/exiftool"), "custom", "12.76")}
    monkeypatch.setattr(binaries, "refresh", lambda *a, **k: infos)
    dlg = PreferencesDialog()
    dlg.fields["ffmpeg"].set_path("/opt/mon-ffmpeg")       # validé : vérifié tout de suite, absent
    assert dlg.chips["ffmpeg"].text() == "chemin saisi inutilisable"
    assert dlg.chips["ffmpeg"].property("level") == "warn"
    dlg.fields["ffmpeg"].set_path("")                      # retour au chemin enregistré (vide)
    assert dlg.chips["ffmpeg"].text() == "embarqué · 7.1"


def test_preferences_dialog_keeps_typed_chip_of_other_rows(env, monkeypatch):
    infos = {"ffmpeg": BinaryInfo("ffmpeg", Path("/usr/bin/ffmpeg"), "system", "7.0"),
             "ffprobe": BinaryInfo("ffprobe", None, "missing", ""),
             "exiftool": BinaryInfo("exiftool", Path("/x/exiftool"), "custom", "12.76")}
    monkeypatch.setattr(binaries, "refresh", lambda *a, **k: infos)
    dlg = PreferencesDialog()
    dlg.fields["exiftool"].set_path("/opt/exiftool")       # absent : inutilisable
    assert dlg.chips["exiftool"].text() == "chemin saisi inutilisable"
    dlg.detect_button.click()                              # relance globale
    assert dlg.chips["ffmpeg"].text() == "système · 7.0"
    assert dlg.chips["exiftool"].text() == "chemin saisi inutilisable"


def test_preferences_dialog_detect_typed_path_follows_resolver_rules(env, monkeypatch, tmp_path, qt_app):
    """Le chemin saisi est vérifié comme le résolveur : ~ développé, relatif refusé."""
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("USERPROFILE", str(tmp_path))
    exe = tmp_path / "mon-ffmpeg"
    exe.write_text("#!/bin/sh\necho 'ffmpeg version 8.0'\n", encoding="utf-8")
    exe.chmod(0o755)
    infos = {"ffmpeg": BinaryInfo("ffmpeg", None, "missing", ""),
             "ffprobe": BinaryInfo("ffprobe", None, "missing", ""),
             "exiftool": BinaryInfo("exiftool", None, "missing", "")}
    monkeypatch.setattr(binaries, "refresh", lambda *a, **k: infos)
    monkeypatch.setattr(binaries, "probe_version", lambda name, path: "8.0")

    dlg = PreferencesDialog()
    dlg.fields["ffmpeg"].set_path("~/mon-ffmpeg")         # validé : vérification automatique
    assert wait_until(qt_app, lambda: dlg.chips["ffmpeg"].text() == "saisi · 8.0")
    assert dlg.chips["ffmpeg"].property("level") == "info"

    dlg.fields["ffmpeg"].set_path("mon-ffmpeg")          # relatif : dépendrait du dossier courant
    assert dlg.chips["ffmpeg"].text() == "chemin saisi inutilisable"
    assert dlg.chips["ffmpeg"].property("level") == "warn"


def test_preferences_dialog_bouton_occupe_pendant_la_detection(env, monkeypatch, qt_app):
    """Le bouton unique signale l'attente par son texte et ignore un second clic."""
    infos = {"ffmpeg": BinaryInfo("ffmpeg", Path("/usr/bin/ffmpeg"), "system", "7.0"),
             "ffprobe": BinaryInfo("ffprobe", None, "missing", ""),
             "exiftool": BinaryInfo("exiftool", Path("/x/exiftool"), "custom", "12.76")}
    state = {"running": True, "calls": 0}

    def fake_refresh(*_args, **_kwargs):
        state["calls"] += 1
        return infos

    monkeypatch.setattr(binaries, "refresh", fake_refresh)
    monkeypatch.setattr(binaries, "refresh_in_progress", lambda: state["running"])

    dlg = PreferencesDialog()
    dlg.detect_button.click()
    assert dlg.detect_button.isEnabled()          # pas de focus volé au champ ffmpeg
    assert dlg.detect_button.text() == "Détection en cours…"
    dlg.detect_button.click()                     # second clic ignoré pendant la détection
    assert state["calls"] == 1
    state["running"] = False
    assert wait_until(qt_app, lambda: dlg.detect_button.text() == "Détecter")
    assert dlg.detect_button.isEnabled()


def test_preferences_dialog_detect_keeps_focus_off_the_fields(env, monkeypatch, qt_app):
    """Cliquer « Détecter » ne doit pas déplacer le focus dans le champ ffmpeg."""
    infos = {"ffmpeg": BinaryInfo("ffmpeg", None, "missing", ""),
             "ffprobe": BinaryInfo("ffprobe", None, "missing", ""),
             "exiftool": BinaryInfo("exiftool", None, "missing", "")}
    state = {"running": True}
    monkeypatch.setattr(binaries, "refresh", lambda *a, **k: infos)
    monkeypatch.setattr(binaries, "refresh_in_progress", lambda: state["running"])

    dlg = PreferencesDialog()
    try:
        dlg.show()
        dlg.page.tab_switch.setCurrentIndex(dlg.page.TOOLS)
        qt_app.processEvents()
        QTest.mouseClick(dlg.detect_button, Qt.MouseButton.LeftButton)
        qt_app.processEvents()
        # macOS ne donne pas toujours le focus au bouton cliqué : l'essentiel est
        # qu'aucun champ de chemin ne le reçoive (ancien comportement fautif).
        edits = {field.edit for field in dlg.fields.values()}
        assert qt_app.focusWidget() not in edits
        assert all(not field.edit.hasFocus() for field in dlg.fields.values())
        assert dlg.detect_button.text() == "Détection en cours…"
        state["running"] = False
        assert wait_until(qt_app, lambda: dlg.detect_button.text() == "Détecter")
        assert not dlg.fields["ffmpeg"].edit.hasFocus()
    finally:
        dlg.close()


def test_preferences_dialog_single_button_rechecks_a_typed_path(env, monkeypatch, tmp_path, qt_app):
    """Le bouton unique revérifie aussi un chemin saisi valide (nouvelle version lue)."""
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("USERPROFILE", str(tmp_path))
    exe = tmp_path / "mon-ffmpeg"
    exe.write_text("#!/bin/sh\necho 'ffmpeg version 8.0'\n", encoding="utf-8")
    exe.chmod(0o755)
    infos = {"ffmpeg": BinaryInfo("ffmpeg", None, "missing", ""),
             "ffprobe": BinaryInfo("ffprobe", None, "missing", ""),
             "exiftool": BinaryInfo("exiftool", None, "missing", "")}
    versions = iter(("8.0", "9.0"))
    monkeypatch.setattr(binaries, "refresh", lambda *a, **k: infos)
    monkeypatch.setattr(binaries, "probe_version", lambda name, path: next(versions, "9.0"))

    dlg = PreferencesDialog()
    dlg.fields["ffmpeg"].set_path("~/mon-ffmpeg")
    assert wait_until(qt_app, lambda: dlg.chips["ffmpeg"].text() == "saisi · 8.0")
    dlg.detect_button.click()
    assert wait_until(qt_app, lambda: dlg.chips["ffmpeg"].text() == "saisi · 9.0")


def test_preferences_dialog_checks_two_typed_paths_independently(env, monkeypatch, tmp_path, qt_app):
    """Deux champs saisis sont sondés chacun dans leur fil, sans attendre l'autre."""
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("USERPROFILE", str(tmp_path))
    for name in ("mon-ffmpeg", "mon-exiftool"):
        exe = tmp_path / name
        exe.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
        exe.chmod(0o755)
    infos = {"ffmpeg": BinaryInfo("ffmpeg", None, "missing", ""),
             "ffprobe": BinaryInfo("ffprobe", None, "missing", ""),
             "exiftool": BinaryInfo("exiftool", None, "missing", "")}
    seen: list[str] = []
    lock = threading.Lock()

    def fake_probe(name, path):
        with lock:
            seen.append(name)
        return {"ffmpeg": "8.0", "exiftool": "13.1"}[name]

    monkeypatch.setattr(binaries, "refresh", lambda *a, **k: infos)
    monkeypatch.setattr(binaries, "probe_version", fake_probe)

    dlg = PreferencesDialog()
    dlg.fields["ffmpeg"].set_path("~/mon-ffmpeg")
    dlg.fields["exiftool"].set_path("~/mon-exiftool")
    assert wait_until(qt_app, lambda: dlg.chips["ffmpeg"].text() == "saisi · 8.0")
    assert wait_until(qt_app, lambda: dlg.chips["exiftool"].text() == "saisi · 13.1")
    assert set(seen) == {"ffmpeg", "exiftool"}


def test_preferences_dialog_typing_neutralises_the_chip_before_validation(env, monkeypatch, tmp_path, qt_app):
    """Un texte non validé n'affiche plus le résultat de l'ancien chemin."""
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("USERPROFILE", str(tmp_path))
    exe = tmp_path / "mon-ffmpeg"
    exe.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    exe.chmod(0o755)
    infos = {"ffmpeg": BinaryInfo("ffmpeg", None, "missing", ""),
             "ffprobe": BinaryInfo("ffprobe", None, "missing", ""),
             "exiftool": BinaryInfo("exiftool", None, "missing", "")}
    monkeypatch.setattr(binaries, "refresh", lambda *a, **k: infos)
    monkeypatch.setattr(binaries, "probe_version", lambda name, path: "8.0")

    dlg = PreferencesDialog()
    dlg.fields["ffmpeg"].set_path("~/mon-ffmpeg")
    assert wait_until(qt_app, lambda: dlg.chips["ffmpeg"].text() == "saisi · 8.0")
    dlg.fields["ffmpeg"].edit.setText("~/autre-ffmpeg")       # pas encore validé
    assert dlg.chips["ffmpeg"].text() == "… non vérifié"
    assert dlg.chips["ffmpeg"].property("level") == "neutre"
    dlg.fields["ffmpeg"].set_path("")                        # retour au chemin enregistré (vide)
    assert dlg.chips["ffmpeg"].text() == "embarqué · 7.1"


def test_preferences_dialog_expire_une_verification_trop_longue(env, monkeypatch, tmp_path, qt_app):
    """Une sonde bloquée ne laisse pas la pastille sur « vérification »."""
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("USERPROFILE", str(tmp_path))
    exe = tmp_path / "mon-ffmpeg"
    exe.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    exe.chmod(0o755)
    infos = {"ffmpeg": BinaryInfo("ffmpeg", None, "missing", ""),
             "ffprobe": BinaryInfo("ffprobe", None, "missing", ""),
             "exiftool": BinaryInfo("exiftool", None, "missing", "")}
    release = threading.Event()

    def slow_probe(name, path):
        release.wait(5)
        return "8.0"

    monkeypatch.setattr(binaries, "refresh", lambda *a, **k: infos)
    monkeypatch.setattr(binaries, "probe_version", slow_probe)
    monkeypatch.setattr(preferences_ui, "_TYPED_PROBE_TIMEOUT", 0.05)
    dlg = PreferencesDialog()
    try:
        dlg.fields["ffmpeg"].set_path("~/mon-ffmpeg")
        assert dlg.chips["ffmpeg"].text() == "… vérification"
        assert wait_until(qt_app, lambda: dlg.chips["ffmpeg"].text() == "chemin saisi inutilisable")
    finally:
        release.set()


def test_preferences_dialog_saving_a_path_clears_the_typed_chip(env, monkeypatch, tmp_path, qt_app):
    """Après « Enregistrer », la pastille ne dit plus « saisi » : le chemin est enregistré."""
    exe = tmp_path / "mon-ffmpeg"
    exe.write_text("#!/bin/sh\necho 'ffmpeg version 8.0'\n", encoding="utf-8")
    exe.chmod(0o755)
    infos = {"ffmpeg": BinaryInfo("ffmpeg", Path("/usr/bin/ffmpeg"), "system", "7.0"),
             "ffprobe": BinaryInfo("ffprobe", None, "missing", ""),
             "exiftool": BinaryInfo("exiftool", Path("/x/exiftool"), "custom", "12.76")}
    monkeypatch.setattr(binaries, "refresh", lambda *a, **k: infos)
    monkeypatch.setattr(binaries, "probe_version", lambda name, path: "8.0")

    dlg = PreferencesDialog()
    dlg.fields["ffmpeg"].set_path(str(exe))
    assert wait_until(qt_app, lambda: dlg.chips["ffmpeg"].text() == "saisi · 8.0")
    dlg.accept()
    assert "saisi" not in dlg.chips["ffmpeg"].text()


# ── Langue ──────────────────────────────────────────────────────────────────
def test_preferences_dialog_language_list(env):
    dlg = PreferencesDialog()
    labels = [dlg.language_combo.itemText(i) for i in range(dlg.language_combo.count())]
    assert dlg.language_combo.currentData() == "auto"               # automatique par défaut
    assert labels[0].startswith("Automatique")
    assert len(labels) > 20                                         # plus de vingt langues offertes
    assert "English" in labels                                      # catalogue présent : pas de mention
    assert not any("traduction à venir" in label for label in labels)  # toutes les langues sont livrées


def test_preferences_dialog_flags_languages_without_catalog(env, monkeypatch):
    from azimut.core import i18n
    from azimut.ui import preferences_dialog

    monkeypatch.setattr(i18n, "is_available", lambda code: code != "ja")
    dlg = PreferencesDialog()
    label = dlg.language_combo.itemText(dlg.language_combo.findData("ja"))
    assert label == "日本語" + preferences_dialog.pending_suffix()


def test_preferences_dialog_language_is_saved(env):
    dlg = PreferencesDialog()
    index = dlg.language_combo.findData("de")
    assert index > 0
    dlg.language_combo.setCurrentIndex(index)
    dlg.accept()
    assert env.prefs.get("language") == "de"
    assert PreferencesDialog().language_combo.currentData() == "de"  # sélection relue


def test_preferences_dialog_save_button_announces_restart_for_language_only(env):
    """La relance n'est annoncée que si la langue change."""
    dlg = PreferencesDialog(allow_restart=True)
    assert dlg.save_button.text() == "Enregistrer"

    dlg.zoom_combo.setCurrentIndex((dlg.zoom_combo.currentIndex() + 1) % dlg.zoom_combo.count())
    assert dlg.save_button.text() == "Enregistrer"

    original = dlg.language_combo.currentIndex()
    dlg.language_combo.setCurrentIndex(dlg.language_combo.findData("en"))
    assert dlg.save_button.text() == "Enregistrer et relancer"
    dlg.language_combo.setCurrentIndex(original)
    assert dlg.save_button.text() == "Enregistrer"
    assert PreferencesDialog().save_button.text() == "Enregistrer"  # relance non permise


def test_preferences_dialog_save_and_restart(env):
    dlg = PreferencesDialog(allow_restart=True)
    dlg.language_combo.setCurrentIndex(dlg.language_combo.findData("en"))
    dlg.save_button.click()
    assert dlg.restart_requested and not dlg.isVisible()
    assert env.prefs.get("language") == "en"


def test_preferences_dialog_save_without_language_change_does_not_restart(env):
    dlg = PreferencesDialog(allow_restart=True)
    dlg.zoom_combo.setCurrentIndex((dlg.zoom_combo.currentIndex() + 1) % dlg.zoom_combo.count())
    dlg.save_button.click()
    assert not dlg.restart_requested and not dlg.isVisible()


def test_preferences_dialog_save_button_requires_a_change(env):
    """« Enregistrer » reste inactif tant qu'aucun réglage ne diffère de l'état enregistré."""
    dlg = PreferencesDialog(allow_restart=True)
    assert not dlg.save_button.isEnabled()
    dlg.reduce_motion.setChecked(True)
    assert dlg.save_button.isEnabled() and dlg.save_button.text() == "Enregistrer"
    dlg.reduce_motion.setChecked(False)                      # retour à l'état enregistré
    assert not dlg.save_button.isEnabled()
    dlg.zoom_combo.setCurrentIndex((dlg.zoom_combo.currentIndex() + 1) % dlg.zoom_combo.count())
    assert dlg.save_button.isEnabled()
    dlg.icon_combo.setCurrentIndex(dlg.icon_combo.findData("animated"))
    assert dlg.save_button.isEnabled()
    dlg.icon_combo.setCurrentIndex(dlg.icon_combo.findData("papicons"))  # retour au thème d'icônes
    assert dlg.save_button.isEnabled()                       # le zoom a quand même changé
    dlg.save_button.click()                                  # l'enregistrement remet l'état à zéro
    assert not dlg.save_button.isEnabled()


def test_preferences_dialog_save_button_follows_a_typed_path(env):
    """Un chemin tapé active « Enregistrer » avant même la validation du champ."""
    dlg = PreferencesDialog()
    dlg.fields["ffmpeg"].edit.setText("/opt/autre-ffmpeg")
    assert dlg.save_button.isEnabled()
    dlg.fields["ffmpeg"].edit.clear()
    assert not dlg.save_button.isEnabled()


def test_preferences_page_leaves_the_window_background_visible(env):
    """Comme « Journaux et historique » : aucun fond propre, seules les cartes sont des zones."""
    page = PreferencesPage()                                 # page de l'onglet, pas l'enveloppe
    assert not page.autoFillBackground()
    assert not page.scroll.autoFillBackground()
    assert not page.scroll.viewport().autoFillBackground()
    assert not page.scroll.widget().autoFillBackground()
    assert not page.content_stack.autoFillBackground()
    env.theme.set_theme("light")                             # la bascule ne pose pas de fond
    assert not page.autoFillBackground()
    assert not page.scroll.viewport().autoFillBackground()
    assert not PreferencesDialog().page.autoFillBackground()  # la boîte de dialogue garde son verre


def test_preferences_dialog_saves_with_a_visible_parent(env):
    """La feuille de verre mémorise son thème dans `_sheet_theme` : avec un parent visible,
    elle ne doit pas écraser le gestionnaire de thème du dialogue (« Enregistrer » muet)."""
    parent = QMainWindow()
    parent.setCentralWidget(QWidget())
    parent.resize(900, 700)
    parent.show()
    try:
        dlg = PreferencesDialog(parent, allow_restart=True)
        dlg.show()
        QApplication.processEvents()
        dlg.language_combo.setCurrentIndex(dlg.language_combo.findData("de"))
        dlg.save_button.click()
        assert not dlg.isVisible()
        assert env.prefs.get("language") == "de"
    finally:
        parent.close()


def test_module_chrome_and_tagline_follow_language(env, qt_app):
    from azimut.core import i18n
    spec = ModuleSpec(id="fake2", name="Azimut Fake",
                      tagline="Inscrire la date de prise de vue dans le nom de vos fichiers",
                      icon="🧪", entry="x:Y")
    assert i18n.install(qt_app, "en").active == "en"
    try:
        window = ProbeWindow(spec)
        assert window.run_button.text() == "Start"
        assert window.tagline_label.text() == "Write the capture date into your file names"
    finally:
        i18n.uninstall(qt_app)
    assert ProbeWindow(spec).run_button.text() == "Démarrer"        # retour à la langue source


class _ReentrantRunWindow(MorphProbeWindow):
    """Démarre un worker après avoir laissé tourner la boucle d'événements."""

    def __init__(self, spec, parent=None):
        super().__init__(spec, parent)
        self.worker: BlockingWorker | None = None

    def on_run(self):
        self.calls.append("run")
        with mw.busy_cursor():
            QApplication.processEvents()
        self.worker = BlockingWorker()
        self.run_worker(self.worker)


def test_primary_capsule_survives_a_reentrant_action_before_worker(make_window, qt_app):
    """Un démarrage qui traite des événements avant le worker ne referme pas la capsule."""
    win = make_window(_ReentrantRunWindow)
    _speed_up_morph(win)
    win.resize(1200, 700)
    win.show()
    qt_app.processEvents()
    morph = win._action_morph
    worker = None
    try:
        win.run_button._countdown_ms = 20
        win.run_button.click()
        assert wait_until(qt_app, lambda: win.worker is not None)
        worker = win.worker
        assert worker is not None and worker.started.wait(5)
        assert wait_until(qt_app, lambda: morph.state() == "running")
        assert win.cancel_button.isVisible()
        assert win.action_layout.indexOf(win.cancel_button) == win.action_layout.indexOf(win.run_button) + 1
    finally:
        if worker is not None and worker.isRunning():
            worker.release.set()
            worker.wait(3000)
