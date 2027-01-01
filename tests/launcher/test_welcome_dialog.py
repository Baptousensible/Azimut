"""Tests : accueil du premier lancement (réglages, aperçu, présentation des outils)."""
from __future__ import annotations

import os

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest
from PySide6.QtCore import QPoint, QPointF, Qt
from PySide6.QtGui import QColor, QWheelEvent
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication, QDialog

from azimut.core import i18n
from azimut.core.module_spec import ModuleSpec
from azimut.core.prefs import DEFAULTS, Preferences
from azimut.launcher import cli, welcome_dialog
from azimut.launcher.welcome_dialog import (
    WELCOME_KEY, WelcomeDialog, WelcomeOutcome, show_welcome_if_needed,
)
from azimut.ui.theme import ThemeManager, token

ORDER = ["dedup", "takeout", "convert", "scope", "rename", "tags"]


@pytest.fixture(scope="module")
def qt_app():
    return QApplication.instance() or QApplication([])


@pytest.fixture
def prefs(tmp_path):
    return Preferences(tmp_path / "preferences.json")


@pytest.fixture
def manager(qt_app, prefs, monkeypatch):
    """Gestionnaire de thème isolé, comme singleton, sans toucher à la feuille de style globale."""
    tm = ThemeManager(prefs)
    tm.set_zoom(1.0)
    monkeypatch.setattr(ThemeManager, "_instance", tm)
    return tm


def _spec(module_id: str, order: int) -> ModuleSpec:
    return ModuleSpec(id=module_id, name=module_id.capitalize(), tagline=f"Rôle de {module_id}.",
                      icon="info", entry=f"x:{module_id}", order=order)


@pytest.fixture
def specs():
    return [_spec(module_id, ORDER.index(module_id)) for module_id in reversed(ORDER)]


def test_welcome_is_needed_until_it_is_seen(qt_app, prefs):
    assert DEFAULTS[WELCOME_KEY] is False
    assert welcome_dialog.welcome_needed(prefs)
    assert prefs.get(WELCOME_KEY) is False

    prefs.set(WELCOME_KEY, True)
    assert not welcome_dialog.welcome_needed(prefs)
    assert Preferences(prefs.path).get(WELCOME_KEY) is True


def test_welcome_marker_is_normalized_as_a_boolean(qt_app, prefs):
    prefs.set(WELCOME_KEY, "oui")
    assert prefs.get(WELCOME_KEY) is True


def test_dialog_defaults_follow_the_stored_preferences(qt_app, prefs, manager, specs):
    dlg = WelcomeDialog(prefs=prefs, specs=specs)
    assert dlg.language_combo.currentData() == i18n.AUTO
    assert dlg.theme_control.currentData() == "system"
    assert dlg.selection_control.currentData() == "bar"
    assert dlg.selection_preview.style() == "bar"
    assert dlg.icons_control.currentData() == "papicons"
    assert dlg.reduce_motion.isChecked() == manager.reduce_motion()
    assert dlg.start_button.text() == "Suivant"
    assert dlg.step_label.text() == "1 / 4"
    assert dlg.step_dots.current() == 0
    assert dlg.step_stack.current_index() == 0
    assert not dlg.back_button.isVisibleTo(dlg)
    assert dlg.skip_button.text() == "Ignorer"


def test_theme_choice_applies_immediately_and_is_saved(qt_app, prefs, manager, specs):
    dlg = WelcomeDialog(prefs=prefs, specs=specs)
    dlg.theme_control.setCurrentIndex(dlg.theme_control.findData("light"))
    assert manager.appearance() == "light"
    assert prefs.get("theme") == "light"

    dlg.theme_control.setCurrentIndex(dlg.theme_control.findData("system"))
    assert manager.appearance() == "system"
    assert prefs.get("theme") == "system"


def test_selection_choice_applies_immediately_and_updates_the_preview(
        qt_app, prefs, manager, specs):
    """Le marquage de ligne se choisit comme le thème, avec un aperçu vivant."""
    dlg = WelcomeDialog(prefs=prefs, specs=specs)
    dlg.selection_control.setCurrentIndex(dlg.selection_control.findData("outline"))
    assert manager.selection_style() == "outline"
    assert prefs.get("selection_style") == "outline"
    assert dlg.selection_preview.style() == "outline"

    dlg.selection_control.setCurrentIndex(dlg.selection_control.findData("bar"))
    assert manager.selection_style() == "bar"
    assert dlg.selection_preview.style() == "bar"


def test_icon_choice_and_motion_apply_immediately(qt_app, prefs, manager, specs):
    dlg = WelcomeDialog(prefs=prefs, specs=specs)
    dlg.icons_control.setCurrentIndex(dlg.icons_control.findData("animated"))
    assert manager.icon_theme() == "animated"
    assert prefs.get("icon_theme") == "animated"
    assert "s'anime" in dlg.preview_hint.text()

    dlg.reduce_motion.setChecked(True)
    assert manager.reduce_motion() is True
    assert prefs.get("reduce_motion") is True
    assert "réduites" in dlg.preview_hint.text()


def test_welcome_offers_solar_and_vadivam_icon_packs(qt_app, prefs, manager, specs):
    """L'accueil propose les quatre packs ; Solar et Vadivam restent fixes et sont mémorisés."""
    dlg = WelcomeDialog(prefs=prefs, specs=specs)
    assert [dlg.icons_control.itemData(i) for i in range(dlg.icons_control.count())] == [
        "papicons", "solar", "vadivam", "animated"]
    assert [dlg.icons_control.itemText(i) for i in range(dlg.icons_control.count())] == [
        "Papicons", "Solar", "Vadivam", "Lucide Animées"]

    dlg.icons_control.setCurrentIndex(dlg.icons_control.findData("solar"))
    assert manager.icon_theme() == "solar"
    assert prefs.get("icon_theme") == "solar"
    assert "restent fixes" in dlg.preview_hint.text()
    assert not dlg.preview_icon.is_animating()

    dlg.icons_control.setCurrentIndex(dlg.icons_control.findData("vadivam"))
    assert manager.icon_theme() == "vadivam"
    assert prefs.get("icon_theme") == "vadivam"
    assert "restent fixes" in dlg.preview_hint.text()
    assert not dlg.preview_icon.is_animating()
    dlg.close()


def test_icon_buttons_stay_inside_their_card_at_large_zoom(qt_app, prefs, manager, specs):
    """À 160 %, le choix d'icônes se resserre dans sa carte au lieu de déborder."""
    from azimut.ui.controls import SegmentedControl

    previous = manager.zoom()
    try:
        manager.set_zoom(1.6)
        dlg = WelcomeDialog(prefs=prefs, specs=specs)
        assert isinstance(dlg.icons_control, SegmentedControl)
        dlg.show()
        qt_app.processEvents()
        dlg._go_to(2, animate=False)
        qt_app.processEvents()
        right = dlg.icons_control.mapTo(
            dlg.icons_card, dlg.icons_control.rect().topRight()).x()
        assert right <= dlg.icons_card.width() - 1
        dlg.close()
    finally:
        manager.set_zoom(previous)


def test_every_lucide_icon_of_the_welcome_animates(qt_app, prefs, manager, specs):
    """Toutes les icônes animées de l'accueil bouclent, pas seulement le grand aperçu."""
    dlg = WelcomeDialog(prefs=prefs, specs=specs)
    manager.set_icon_theme("animated")
    dlg._go_to(2, animate=False)
    dlg.show()
    qt_app.processEvents()

    assert dlg.header.icon_animating()
    assert dlg.preview_icon.is_animating()
    assert dlg._icon_samples
    assert all(icon.is_animating() for icon in dlg._icon_samples)

    dlg._go_to(3, animate=False)
    qt_app.processEvents()
    assert dlg._tool_icons and all(icon.is_animating() for icon in dlg._tool_icons)
    # Les icônes de la page quittée s'arrêtent : rien ne bouge hors écran.
    assert not any(icon.is_animating() for icon in dlg._icon_samples)
    dlg.close()


def test_welcome_icons_beat_on_one_shared_clock(qt_app, prefs, manager, specs):
    """Les icônes animées partagent l'horloge : même battement, donc même rythme."""
    dlg = WelcomeDialog(prefs=prefs, specs=specs)
    manager.set_icon_theme("animated")
    dlg._go_to(2, animate=False)
    dlg.show()
    qt_app.processEvents()

    loops = [dlg.preview_icon._loop, *(icon._loop for icon in dlg._icon_samples)]
    assert all(loop._timer.isActive() for loop in loops)
    remaining = [loop._timer.remainingTime() for loop in loops]
    assert max(remaining) - min(remaining) <= 30      # une seule horloge

    dlg._go_to(3, animate=False)
    qt_app.processEvents()
    tool_remaining = [icon._loop._timer.remainingTime() for icon in dlg._tool_icons]
    assert max(tool_remaining) - min(tool_remaining) <= 30
    dlg.close()


def test_reduce_motion_and_papicons_freeze_every_welcome_icon(qt_app, prefs, manager, specs):
    dlg = WelcomeDialog(prefs=prefs, specs=specs)
    dlg.icons_control.setCurrentIndex(dlg.icons_control.findData("animated"))
    dlg._go_to(2, animate=False)
    dlg.show()
    qt_app.processEvents()
    assert dlg.preview_icon.is_animating()

    dlg.reduce_motion.setChecked(True)
    qt_app.processEvents()
    assert not dlg.header.icon_animating()
    assert not dlg.preview_icon.is_animating()
    assert not any(icon.is_animating() for icon in dlg._icon_samples)

    dlg._go_to(3, animate=False)
    qt_app.processEvents()
    assert not any(icon.is_animating() for icon in dlg._tool_icons)

    dlg.reduce_motion.setChecked(False)
    qt_app.processEvents()
    assert all(icon.is_animating() for icon in dlg._tool_icons)

    dlg.icons_control.setCurrentIndex(dlg.icons_control.findData("papicons"))
    qt_app.processEvents()
    assert not any(icon.is_animating() for icon in dlg._tool_icons)
    assert not dlg.preview_icon.is_animating()
    dlg.close()


def test_reduce_motion_switch_shows_its_own_slide(qt_app, prefs, manager, specs):
    """L'interrupteur glisse dans les deux sens, même quand c'est lui qui coupe les animations."""
    dlg = WelcomeDialog(prefs=prefs, specs=specs)
    dlg._go_to(2, animate=False)
    dlg.show()
    qt_app.processEvents()
    switch = dlg.reduce_motion.switch

    switch.click()                                   # coupe les animations
    assert switch._timer.isActive() and switch._p == 0.0
    QTest.qWait(80)
    # Le ressort dépasse légèrement sa cible (environ 11 % avec cet amortissement).
    assert 0.0 < switch._p < 1.15
    QTest.qWait(700)

    switch.click()                                   # les rétablit
    assert switch._timer.isActive()                  # pas de saut, malgré « réduit »
    QTest.qWait(80)
    assert switch._p < 0.95
    dlg.close()


def test_preview_animation_stops_when_motion_is_reduced(qt_app, prefs, manager, specs):
    dlg = WelcomeDialog(prefs=prefs, specs=specs)
    dlg._go_to(2, animate=False)
    dlg.show()
    qt_app.processEvents()
    manager.set_icon_theme("animated")
    qt_app.processEvents()
    assert dlg.preview_icon.is_animating()

    manager.set_reduce_motion(True)
    qt_app.processEvents()
    assert not dlg.preview_icon.is_animating()
    dlg.close()


def test_tools_are_presented_in_atlas_order_with_their_taglines(qt_app, prefs, manager, specs):
    dlg = WelcomeDialog(prefs=prefs, specs=specs)
    assert [spec.id for spec in dlg.specs] == ORDER
    assert [label.text() for _spec, label in dlg._tool_taglines] == [
        f"Rôle de {module_id}." for module_id in ORDER]
    assert len(dlg._tool_tiles) == len(ORDER)
    assert dlg.preview_spec.id == "convert"


def test_tool_tiles_are_static_and_the_page_has_no_live_preview(qt_app, prefs, manager, specs):
    """Les tuiles montrent déjà nom et rôle : plus de carte d'aperçu ni de clic."""
    dlg = WelcomeDialog(prefs=prefs, specs=specs)
    assert not hasattr(dlg, "tools_hint")
    assert not hasattr(dlg, "tool_detail")
    assert not hasattr(dlg, "detail_spec")

    tags = next(tile for tile in dlg._tool_tiles if tile.spec.id == "tags")
    assert tags.focusPolicy() == Qt.FocusPolicy.NoFocus
    assert tags.cursor().shape() == Qt.CursorShape.ArrowCursor
    QTest.mouseClick(tags, Qt.MouseButton.LeftButton, pos=tags.rect().center())
    QTest.keyClick(tags, Qt.Key.Key_Return)
    assert dlg.preview_spec.id == "convert"       # l'aperçu des icônes ne bouge plus


def test_layout_stacks_and_reduces_tool_columns_on_narrow_windows(qt_app, prefs, manager, specs):
    dlg = WelcomeDialog(prefs=prefs, specs=specs)
    dlg.show()
    qt_app.processEvents()
    dlg.resize(1000, 800)
    qt_app.processEvents()
    assert not dlg._narrow_layout
    assert dlg._tool_columns == 3
    assert dlg.kit_combo.geometry().right() <= dlg.theme_card.contentsRect().right()

    # Cinq kits : sous 860 px, les colonnes s'empilent et le sélecteur reste entier.
    dlg.resize(820, 800)
    qt_app.processEvents()
    assert dlg._narrow_layout
    assert dlg.kit_combo.geometry().right() <= dlg.theme_card.contentsRect().right()

    dlg.resize(700, 800)
    qt_app.processEvents()
    assert dlg._narrow_layout
    assert dlg._tool_columns == 2
    dlg.close()


def test_mouse_wheel_over_the_language_selector_does_not_change_it(qt_app, prefs, manager, specs):
    """Défiler l'accueil ne doit pas changer la langue ni l'enregistrer par accident."""
    dlg = WelcomeDialog(prefs=prefs, specs=specs)
    before = dlg.language_combo.currentIndex()
    event = QWheelEvent(QPointF(10, 10), QPointF(10, 10), QPoint(0, 0), QPoint(0, 120),
                        Qt.MouseButton.NoButton, Qt.KeyboardModifier.NoModifier,
                        Qt.ScrollPhase.NoScrollPhase, False)
    QApplication.sendEvent(dlg.language_combo, event)
    assert dlg.language_combo.currentIndex() == before
    assert prefs.get("language") == i18n.AUTO


def test_language_change_applies_and_retranslates_the_dialog(qt_app, prefs, manager, specs):
    dlg = WelcomeDialog(prefs=prefs, specs=specs)
    index = dlg.language_combo.findData("en")
    assert index > 0
    dlg.language_combo.setCurrentIndex(index)
    qt_app.processEvents()

    assert prefs.get("language") == "en"
    assert i18n.active_language() == "en"
    assert dlg.windowTitle() == "Welcome to Azimut"
    assert dlg.next_button.text() == "Next"
    assert dlg.skip_button.text() == "Skip"
    assert dlg._page_titles[0].text() == "Choose your language"
    assert dlg.theme_control.itemText(0) == "System"
    assert dlg.sample_title.text() == "Welcome to Azimut"
    i18n.uninstall(qt_app)

def test_initial_keyboard_focus_lands_on_the_first_choice(qt_app, prefs, manager, specs):
    dlg = WelcomeDialog(prefs=prefs, specs=specs)
    dlg.show()
    QTest.qWait(20)
    assert dlg.focusWidget() is dlg.language_combo
    dlg.close()


def test_arabic_language_reflows_all_pages_without_scrollbar(qt_app, prefs, manager, specs):
    dlg = WelcomeDialog(prefs=prefs, specs=specs)
    dlg._available_screen = lambda: (1920, 1080)
    dlg._fit_welcome()
    dlg.show()
    qt_app.processEvents()
    index = dlg.language_combo.findData("ar")
    assert index > 0
    dlg.language_combo.setCurrentIndex(index)
    QTest.qWait(30)
    dlg._go_to(3, animate=False)
    qt_app.processEvents()
    page = dlg._pages[3]
    assert page.heightForWidth(page.width()) <= dlg.step_stack.height() + 1
    assert not dlg.scroll.verticalScrollBar().isVisible()
    i18n.uninstall(qt_app)
    dlg.close()


@pytest.mark.parametrize("theme", ("light", "dark"))
def test_appearance_tracks_keep_the_same_contrast_on_the_glass_card(
        qt_app, prefs, manager, specs, theme):
    """Le reflet de la carte ne doit pas éclaircir la piste du bas par rapport aux autres."""
    manager.set_theme(theme)
    manager.set_kit("azimut")
    manager.set_style("basic")
    dlg = WelcomeDialog(prefs=prefs, specs=specs)
    dlg._available_screen = lambda: (1600, 1000)
    dlg._fit_welcome()
    dlg.resize(1000, 800)
    dlg.show()
    qt_app.processEvents()
    dlg._go_to(1, animate=False)
    QTest.mouseMove(dlg, QPoint(5, 5))
    qt_app.processEvents()
    QTest.qWait(30)
    try:
        page = dlg.theme_page
        image = page.grab().toImage()
        tracks: list[str] = []
        around: list[QColor] = []
        for ctrl in (dlg.theme_control, dlg.kit_combo, dlg.selection_control):
            origin = ctrl.mapTo(page, QPoint(0, 0))
            grab = ctrl.grab().toImage()
            slot = ctrl.width() / ctrl.count()
            slot_index = 0 if ctrl.currentIndex() != 0 else ctrl.count() - 1
            track = grab.pixelColor(round(slot * (slot_index + 0.5)), ctrl.height() - 5)
            tracks.append(track.name())
            around.append(image.pixelColor(origin.x() - 4, origin.y() + ctrl.height() // 2))
        assert set(tracks) == {token("surface_sunken")}
        # Un écart infime du fond de carte est normal (verre) ; avant le correctif,
        # la piste du bas perdait plus de 10 niveaux et semblait d'une autre couleur.
        spans = [max(getattr(color, canal)() for color in around)
                 - min(getattr(color, canal)() for color in around)
                 for canal in ("red", "green", "blue")]
        assert max(spans) <= 8, ([color.name() for color in around], spans)
    finally:
        dlg.close()
        dlg.deleteLater()
        qt_app.processEvents()


def test_zoom_change_refits_a_visible_welcome(qt_app, prefs, manager, specs):
    dlg = WelcomeDialog(prefs=prefs, specs=specs)
    dlg._available_screen = lambda: (1920, 1080)
    dlg._fit_welcome()
    dlg.show()
    qt_app.processEvents()
    before = dlg.height()
    manager.set_zoom(1.5)
    QTest.qWait(40)
    qt_app.processEvents()
    assert dlg.height() > before
    assert not dlg.scroll.verticalScrollBar().isVisible()
    manager.set_zoom(1.0)
    dlg.close()


def test_steps_advance_go_back_and_show_progress(qt_app, prefs, manager, specs):
    manager.set_reduce_motion(True)
    dlg = WelcomeDialog(prefs=prefs, specs=specs)
    dlg.show()
    qt_app.processEvents()

    assert dlg._current_step == 0
    assert dlg.next_button.text() == "Suivant"
    assert not dlg.back_button.isVisible()
    dlg.next_button.click()
    qt_app.processEvents()
    assert dlg._current_step == 1
    assert dlg.step_label.text() == "2 / 4"
    assert dlg.step_dots.current() == 1
    assert dlg.back_button.isVisible()

    dlg.next_button.click()
    dlg.next_button.click()
    qt_app.processEvents()
    assert dlg._current_step == 3
    assert dlg.next_button.text() == "Commencer"
    dlg.back_button.click()
    qt_app.processEvents()
    assert dlg._current_step == 2
    assert dlg.next_button.text() == "Suivant"
    dlg.close()


def test_step_dots_follow_the_reading_direction(qt_app, prefs, manager, specs):
    dlg = WelcomeDialog(prefs=prefs, specs=specs)
    dlg.show()
    qt_app.processEvents()

    def accent_columns():
        image = dlg.step_dots.grab().toImage()
        active = QColor(token("focus"))
        return [x for x in range(image.width()) for y in range(image.height())
                if image.pixelColor(x, y) == active]

    dlg.step_dots.setLayoutDirection(Qt.LayoutDirection.LeftToRight)
    left = accent_columns()
    assert left and min(left) < dlg.step_dots.width() // 2
    dlg.step_dots.setLayoutDirection(Qt.LayoutDirection.RightToLeft)
    right = accent_columns()
    assert right and min(right) > dlg.step_dots.width() // 2
    dlg.close()


def test_theme_preview_mirrors_its_mockup_in_rtl(qt_app, prefs, manager):
    preview = welcome_dialog._ThemePreview()
    preview.resize(320, 148)
    preview.show()
    qt_app.processEvents()
    focus = QColor(token("focus"))

    def focus_columns() -> list[int]:
        image = preview.grab().toImage()
        return [x for x in range(image.width()) for y in range(image.height())
                if image.pixelColor(x, y) == focus]

    preview.setLayoutDirection(Qt.LayoutDirection.LeftToRight)
    qt_app.processEvents()
    left = focus_columns()
    assert left and sum(left) / len(left) < preview.width() / 2
    preview.setLayoutDirection(Qt.LayoutDirection.RightToLeft)
    qt_app.processEvents()
    right = focus_columns()
    assert right and sum(right) / len(right) > preview.width() / 2
    preview.close()


def test_transition_slides_from_the_reading_direction(qt_app, prefs, manager, specs):
    dlg = WelcomeDialog(prefs=prefs, specs=specs)
    dlg.show()
    qt_app.processEvents()
    dlg.next_button.click()
    assert dlg.step_stack.page_at(1).pos().x() > 0
    QTest.qWait(350)

    dlg._go_to(0, animate=False)
    qt_app.processEvents()
    dlg.setLayoutDirection(Qt.LayoutDirection.RightToLeft)
    dlg.next_button.click()
    assert dlg.step_stack.page_at(1).pos().x() < 0
    QTest.qWait(350)
    dlg.close()


def test_welcome_fits_a_common_laptop_screen_without_scrollbar(qt_app, prefs, manager, specs):
    dlg = WelcomeDialog(prefs=prefs, specs=specs)
    dlg._available_screen = lambda: (1366, 768)
    dlg._fit_welcome()
    dlg.show()
    qt_app.processEvents()
    assert dlg.height() < 768
    assert not dlg.scroll.verticalScrollBar().isVisible()
    dlg._go_to(3, animate=False)
    qt_app.processEvents()
    assert not dlg.scroll.verticalScrollBar().isVisible()
    dlg.close()


def test_transition_animates_and_locks_navigation(qt_app, prefs, manager, specs):
    dlg = WelcomeDialog(prefs=prefs, specs=specs)
    dlg.show()
    qt_app.processEvents()
    dlg.next_button.click()
    assert dlg.step_stack.is_animating()
    assert not dlg.next_button.isEnabled()
    QTest.qWait(420)
    assert not dlg.step_stack.is_animating()
    assert dlg.step_stack.current_index() == 1
    assert dlg.next_button.isEnabled()
    dlg.close()


def test_starting_marks_the_welcome_as_seen(qt_app, prefs, manager, specs):
    manager.set_reduce_motion(True)
    dlg = WelcomeDialog(prefs=prefs, specs=specs)
    for _ in range(3):
        dlg.next_button.click()
    assert dlg.next_button.text() == "Commencer"
    dlg.start_button.click()
    assert prefs.get(WELCOME_KEY) is True
    assert dlg.result() == QDialog.DialogCode.Accepted


def test_skipping_also_marks_the_welcome_as_seen(qt_app, prefs, manager, specs):
    dlg = WelcomeDialog(prefs=prefs, specs=specs)
    dlg.skip_button.click()
    assert prefs.get(WELCOME_KEY) is True
    assert dlg.result() == QDialog.DialogCode.Rejected


def test_escape_skips_the_welcome_and_marks_it_seen(qt_app, prefs, manager, specs):
    escaping = WelcomeDialog(prefs=prefs, specs=specs)
    QTest.keyClick(escaping, Qt.Key.Key_Escape)
    assert prefs.get(WELCOME_KEY) is True
    assert not escaping.quit_requested()


def test_the_window_button_quits_instead_of_starting_azimut(qt_app, prefs, manager, specs):
    """La croix de la fenêtre quitte Azimut ; l'accueil n'est pas consommé pour autant."""
    closed = WelcomeDialog(prefs=prefs, specs=specs)
    closed.show()
    qt_app.processEvents()
    closed.close()
    qt_app.processEvents()

    assert closed.quit_requested()
    assert closed.result() == QDialog.DialogCode.Rejected
    assert prefs.get(WELCOME_KEY) is False        # rien n'a été parcouru : il reviendra


def test_settings_controls_are_labelled_for_accessibility(qt_app, prefs, manager, specs):
    dlg = WelcomeDialog(prefs=prefs, specs=specs)
    assert dlg.language_label.buddy() is dlg.language_combo
    assert dlg.language_combo.accessibleName() == dlg.language_label.text()
    assert dlg.theme_control.accessibleName() == dlg.theme_card.title_label.text()
    assert dlg.icons_control.accessibleName() == dlg.icons_card.title_label.text()
    assert dlg.theme_preview.accessibleName() == dlg.theme_preview_card.title_label.text()


def test_show_welcome_if_needed_only_once(qt_app, prefs, monkeypatch):
    calls: list[object] = []

    class FakeDialog:
        def __init__(self, prefs=None):
            calls.append(prefs)

        def exec(self):
            return QDialog.DialogCode.Accepted

        def quit_requested(self):
            return False

        def deleteLater(self):
            calls.append("deleted")

    monkeypatch.setattr(welcome_dialog, "WelcomeDialog", FakeDialog)
    assert show_welcome_if_needed(prefs) is WelcomeOutcome.START
    assert calls[0] is prefs and calls[-1] == "deleted"

    prefs.set(WELCOME_KEY, True)
    calls.clear()
    assert show_welcome_if_needed(prefs) is WelcomeOutcome.START
    assert calls == []

    # « --welcome » doit pouvoir le rouvrir sans effacer le marqueur.
    assert show_welcome_if_needed(prefs, force=True) is WelcomeOutcome.START
    assert calls[0] is prefs
    assert prefs.get(WELCOME_KEY) is True


def test_show_welcome_reports_a_window_close_as_quit(qt_app, prefs, monkeypatch):
    class QuittingDialog:
        def __init__(self, prefs=None):
            pass

        def exec(self):
            return QDialog.DialogCode.Rejected

        def quit_requested(self):
            return True

        def deleteLater(self):
            pass

    monkeypatch.setattr(welcome_dialog, "WelcomeDialog", QuittingDialog)
    assert show_welcome_if_needed(prefs) is WelcomeOutcome.QUIT


def test_welcome_cli_flag_forces_the_welcome(monkeypatch):
    calls: list[bool] = []
    monkeypatch.setattr(
        cli, "_run_atlas",
        lambda *, force_welcome=False: calls.append(force_welcome) or 0)
    assert cli.main(["--welcome"]) == 0
    assert calls == [True]


def test_run_atlas_shows_welcome_before_the_main_window(qt_app, prefs, monkeypatch):
    from azimut.launcher import atlas_window
    from azimut.ui import app as app_module

    events: list[str] = []

    class FakeApp:
        def exec(self):
            return 0

    class FakeWindow:
        def show(self):
            events.append("window")

    monkeypatch.setattr(app_module, "create_app", lambda argv: FakeApp())
    monkeypatch.setattr(app_module, "shutdown_ui", lambda *args: None)
    def fake_welcome(_prefs, *, force=False):
        events.append(f"welcome:{force}")

    monkeypatch.setattr(welcome_dialog, "show_welcome_if_needed", fake_welcome)
    monkeypatch.setattr(atlas_window, "AtlasWindow", FakeWindow)

    assert cli._run_atlas() == 0
    assert events == ["welcome:False", "window"]

    events.clear()
    assert cli._run_atlas(force_welcome=True) == 0
    assert events == ["welcome:True", "window"]


def test_run_atlas_stops_when_the_welcome_is_closed(qt_app, prefs, monkeypatch):
    """Croix sur l'accueil : la fenêtre principale ne s'ouvre jamais."""
    from azimut.launcher import atlas_window
    from azimut.ui import app as app_module

    events: list[str] = []

    class FakeApp:
        def exec(self):
            return 0

    class FakeWindow:
        def show(self):
            events.append("window")

    monkeypatch.setattr(app_module, "create_app", lambda argv: FakeApp())
    monkeypatch.setattr(app_module, "shutdown_ui", lambda *args: None)
    monkeypatch.setattr(welcome_dialog, "show_welcome_if_needed",
                        lambda _prefs, *, force=False: WelcomeOutcome.QUIT)
    monkeypatch.setattr(atlas_window, "AtlasWindow", FakeWindow)

    assert cli._run_atlas() == 0
    assert events == []


def test_run_atlas_ignores_a_second_instance(qt_app, monkeypatch):
    """Un deuxième lancement ne crée ni application ni fenêtre."""
    from PySide6.QtCore import QLockFile

    from azimut.core.paths import user_cache_dir
    from azimut.ui import app as app_module

    lock = QLockFile(str(user_cache_dir() / "azimut.lock"))
    assert lock.tryLock(100)
    try:
        def fail_create_app(argv):
            raise AssertionError("create_app ne doit pas être appelé")

        monkeypatch.setattr(app_module, "create_app", fail_create_app)
        assert cli._run_atlas() == 0
    finally:
        lock.unlock()
