"""Dedup : replier et déplier tous les groupes depuis la barre de résultats."""
from __future__ import annotations

import threading
import time
from pathlib import Path

from PySide6.QtCore import QEvent, QItemSelectionModel, QModelIndex, QObject, QPoint, QPointF, QRect, Qt, Signal
from PySide6.QtGui import QColor, QKeyEvent, QPalette, QWheelEvent
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication

from azimut.core.workers import BaseWorker
from azimut.modules.dedup import MODULE
from azimut.modules.dedup.actions import MODE_DELETE, MODE_QUARANTINE, MODE_TRASH
from azimut.modules.dedup.model import (
    ACTION_DELETE,
    ACTION_KEEP,
    KIND_EXACT,
    FileItem,
    Group,
    Strategy,
)
from azimut.modules.dedup.window import (
    COL_ACTION,
    COL_DIMENSIONS,
    COL_DATE,
    COL_SIDE,
    COL_SIZE,
    QUICK_KEYS,
    QUICK_KEY_FALLBACKS,
    ROLE,
    SEARCH_DEBOUNCE_MS,
    DedupWindow,
)
from azimut.ui.flow_layout import FlowLayout
from azimut.ui.theme import ThemeManager, selection_color, token


def _group(number: int, root: Path, count: int = 2) -> Group:
    items = [FileItem(path=root / f"g{number}-{index}.jpg", side="A", root=root,
                      size=100, mtime=0.0) for index in range(count)]
    items[-1].action = ACTION_DELETE
    return Group(number, KIND_EXACT, items)


def _window(qapp, groups: list[Group]) -> DedupWindow:
    win = DedupWindow(MODULE)
    win._groups = groups
    win._populate()
    return win


def _wait_until(qapp, predicate, timeout: float = 4.0) -> bool:
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        qapp.processEvents()
        if predicate():
            return True
        QTest.qWait(10)
    return predicate()


class _BlockingApplyWorker(BaseWorker):
    """Faux worker d'application : attend l'annulation pour observer la capsule."""

    def __init__(self, groups, options, parent=None):
        super().__init__(parent)
        self.groups, self.options = groups, options
        self.report = None
        self.started = threading.Event()
        self.release = threading.Event()

    def do_work(self):
        self.started.set()
        while not self.release.wait(0.02):
            self.check_cancelled()
        return None


def test_dedup_subtabs_change_with_wheel(qapp, tmp_path):
    win = _window(qapp, [])
    try:
        assert win._subtab_strip.currentIndex() == 0
        down = QWheelEvent(QPointF(5, 5), QPointF(5, 5), QPoint(0, 0), QPoint(0, -120),
                           Qt.MouseButton.NoButton, Qt.KeyboardModifier.NoModifier,
                           Qt.ScrollPhase.NoScrollPhase, False)
        QApplication.sendEvent(win._subtab_strip, down)
        assert win._subtab_strip.currentIndex() == 1
        assert win.subtabs.currentIndex() == 1
        assert down.isAccepted()
        up = QWheelEvent(QPointF(5, 5), QPointF(5, 5), QPoint(0, 0), QPoint(0, 120),
                         Qt.MouseButton.NoButton, Qt.KeyboardModifier.NoModifier,
                         Qt.ScrollPhase.NoScrollPhase, False)
        QApplication.sendEvent(win._subtab_strip, up)
        assert win._subtab_strip.currentIndex() == 0
        assert win.subtabs.currentIndex() == 0
    finally:
        win.close()


def test_collapse_then_expand_all_groups(qapp, tmp_path):
    win = _window(qapp, [_group(1, tmp_path), _group(2, tmp_path)])
    try:
        bar = next(lay for lay in win.findChildren(FlowLayout)
                   if lay.indexOf(win.cmb_filter) >= 0)
        assert (bar.indexOf(win.cmb_filter) < bar.indexOf(win.btn_expand)
                < bar.indexOf(win.btn_collapse))          # à droite du filtre, dans cet ordre
        first = win._tree_model.index(0, 0)
        assert win.tree.isExpanded(first)                 # petit arbre : déplié d'office
        win.btn_collapse.click()
        assert not win.tree.isExpanded(first)
        win.btn_expand.click()
        assert win.tree.isExpanded(first)
    finally:
        win.close()


def test_more_than_500_groups_start_collapsed_and_one_click_expands_them(qapp, tmp_path):
    """C'est le cas signalé : une longue liste démarre repliée, sans geste global."""
    win = _window(qapp, [_group(number, tmp_path, 1) for number in range(1, 502)])
    try:
        first = win._tree_model.index(0, 0)
        assert not win.tree.isExpanded(first)
        assert win.btn_expand.isEnabled() and win.btn_collapse.isEnabled()
        win.btn_expand.click()
        assert win.tree.isExpanded(first)
        win.btn_collapse.click()
        assert not win.tree.isExpanded(first)
    finally:
        win.close()


def test_a_large_result_builds_a_group_only_when_it_opens(qapp, tmp_path, monkeypatch):
    """Au-delà du seuil de fichiers, les lignes ne sont créées qu'à l'ouverture du groupe.

    Deux groupes seulement, mais six fichiers : c'est le nombre de fichiers qui décide,
    pas le nombre de groupes.
    """
    monkeypatch.setattr("azimut.modules.dedup.window.EAGER_FILE_LIMIT", 3)
    win = _window(qapp, [_group(1, tmp_path, 3), _group(2, tmp_path, 3)])
    try:
        first = win._tree_model.index(0, 0)
        assert win._tree_model.rowCount(first) == 1            # une seule ligne de repère
        assert win._tree_model.index(0, 0, first).data(ROLE) is None
        assert win._item_rows == {}
        win.tree.expand(first)
        qapp.processEvents()
        assert win._tree_model.rowCount(first) == 3
        assert isinstance(win._tree_model.index(0, 0, first).data(ROLE), FileItem)
    finally:
        win.close()


def test_results_bar_wraps_without_crushing_controls_in_a_narrow_window(qapp, tmp_path):
    win = _window(qapp, [_group(1, tmp_path)])
    win.lbl_stats.setText(
        "12 345 fichier(s) analysé(s) · 678 groupe(s) · 1 234 fichier(s) concerné(s)"
        " · gain libérable : 12,3 Go")
    win.subtabs.setCurrentIndex(1)          # la page Résultats doit être visible pour être mise en page
    win.resize(960, 700)
    win.show()
    qapp.processEvents()
    try:
        for control in (win.cmb_filter, win.btn_expand, win.btn_collapse):
            assert control.width() >= control.sizeHint().width()
        assert win.lbl_stats.height() >= win.lbl_stats.heightForWidth(win.lbl_stats.width())
        places = [QRect(widget.mapTo(win, QPoint(0, 0)), widget.size()) for widget in
                  (win.cmb_filter, win.btn_expand, win.btn_collapse, win.lbl_stats)]
        for index, first in enumerate(places):
            for second in places[index + 1:]:
                assert not first.intersects(second)
    finally:
        win.close()


def test_a_group_with_hundreds_of_files_loads_in_slices(qapp, tmp_path, monkeypatch):
    """Un groupe de 400 fichiers s'ouvre par tranches : la fenêtre ne fige pas."""
    monkeypatch.setattr("azimut.modules.dedup.window.EAGER_FILE_LIMIT", 10)
    monkeypatch.setattr("azimut.modules.dedup.window.ROW_SLICE_FILES", 30)
    win = _window(qapp, [_group(1, tmp_path, 400)])
    try:
        parent = win._tree_model.index(0, 0)
        assert win._tree_model.rowCount(parent) == 1
        win.tree.expand(parent)
        loaded = win._tree_model.rowCount(parent)
        assert 0 < loaded < 400
        QTest.qWait(1200)
        assert win._tree_model.rowCount(parent) == 400
        assert isinstance(win._tree_model.index(399, 0, parent).data(ROLE), FileItem)
    finally:
        win.close()


def test_expand_all_builds_the_tree_in_slices(qapp, tmp_path, monkeypatch):
    """« Tout déplier » rend la main entre deux tranches au lieu de figer la fenêtre."""
    monkeypatch.setattr("azimut.modules.dedup.window.EXPAND_SLICE_GROUPS", 2)
    win = _window(qapp, [_group(number, tmp_path, 1) for number in range(1, 7)])
    try:
        win.btn_collapse.click()
        win.btn_expand.click()
        states = [win.tree.isExpanded(win._tree_model.index(row, 0)) for row in range(6)]
        assert states[:2] == [True, True]
        assert not any(states[2:])
        QTest.qWait(100)
        states = [win.tree.isExpanded(win._tree_model.index(row, 0)) for row in range(6)]
        assert all(states)
    finally:
        win.close()


def test_search_waits_before_filtering_a_large_tree(qapp, tmp_path):
    """Au-delà de 500 groupes, la frappe est filtrée après une pause, pas à chaque lettre."""
    win = _window(qapp, [_group(number, tmp_path, 1) for number in range(1, 502)])
    try:
        win.edit_search.setText("introuvable")
        qapp.processEvents()
        assert not win.tree.isRowHidden(0, QModelIndex())
        QTest.qWait(SEARCH_DEBOUNCE_MS + 100)
        assert win.tree.isRowHidden(0, QModelIndex())
        win.edit_search.clear()
        QTest.qWait(SEARCH_DEBOUNCE_MS + 100)
        assert not win.tree.isRowHidden(0, QModelIndex())
    finally:
        win.close()


def test_search_filters_by_name_or_folder_and_clear_restores(qapp, tmp_path):
    win = _window(qapp, [_group(1, tmp_path), _group(2, tmp_path)])
    try:
        win.edit_search.setText("g2-")
        qapp.processEvents()
        assert win.tree.isRowHidden(0, QModelIndex())
        assert not win.tree.isRowHidden(1, QModelIndex())
        win.edit_search.clear()
        qapp.processEvents()
        assert not win.tree.isRowHidden(0, QModelIndex())
        assert not win.tree.isRowHidden(1, QModelIndex())
    finally:
        win.close()


def test_dedup_search_expands_then_collapses_empty(qapp, tmp_path):
    from azimut.ui.controls import SearchField

    win = _window(qapp, [_group(1, tmp_path)])
    try:
        win.show()
        qapp.processEvents()
        win.cmb_filter.setFocus()
        search = win.edit_search
        assert isinstance(search, SearchField)
        search.clearFocus()
        search.collapse(animate=False)
        qapp.processEvents()
        assert not search.is_expanded()
        search.setFocus()
        qapp.processEvents()
        assert search.is_expanded() and search.hasFocus()
        QTest.qWait(SearchField.EXPAND_MS + 60)
        qapp.processEvents()
        assert search.width() == search.expanded_width()
        QTest.keyClicks(search, "g1-")
        assert search.text() == "g1-"
        QTest.keyClick(search, Qt.Key.Key_Escape)
        qapp.processEvents()
        QTest.qWait(SearchField.EXPAND_MS + 60)
        assert search.text() == "" and not search.is_expanded()
        assert search.width() == search.collapsed_width()
    finally:
        win.close()


def _children(win: DedupWindow, row: int) -> list[FileItem]:
    group = win._tree_model.item(row)
    return [group.child(index).data(ROLE) for index in range(group.rowCount())]


def test_clicking_size_header_sorts_groups_and_files(qapp, tmp_path):
    """Le tri s'applique au groupe (taille totale) et aux fichiers visibles."""
    small = Group(1, KIND_EXACT, [
        FileItem(tmp_path / "small-a.jpg", "A", tmp_path, 100, 1.0),
        FileItem(tmp_path / "small-b.jpg", "A", tmp_path, 50, 2.0),
    ])
    big = Group(2, KIND_EXACT, [
        FileItem(tmp_path / "big-a.jpg", "A", tmp_path, 500, 3.0),
        FileItem(tmp_path / "big-b.jpg", "A", tmp_path, 200, 4.0),
    ])
    win = _window(qapp, [small, big])
    try:
        assert not hasattr(win, "cmb_sort")       # plus de liste « Trier : »
        header = win.tree.header()
        header.sectionClicked.emit(COL_SIZE)
        assert header.sortIndicatorSection() == COL_SIZE
        assert win._tree_model.item(0).data(ROLE) is big
        assert [item.size for item in _children(win, 0)] == [500, 200]

        header.sectionClicked.emit(COL_SIZE)      # second clic : ordre inverse
        assert header.sortIndicatorOrder() == Qt.SortOrder.AscendingOrder
        assert win._tree_model.item(0).data(ROLE) is small
        assert [item.size for item in _children(win, 0)] == [50, 100]
        assert [item.size for item in _children(win, 1)] == [200, 500]
    finally:
        win.close()


def test_side_and_action_headers_sort_the_files_inside_a_group(qapp, tmp_path):
    group = Group(1, KIND_EXACT, [
        FileItem(tmp_path / "b.jpg", "B", tmp_path, 200, 1.0, action=ACTION_DELETE),
        FileItem(tmp_path / "a1.jpg", "A", tmp_path, 100, 2.0, action=ACTION_KEEP),
        FileItem(tmp_path / "a2.jpg", "A", tmp_path, 100, 3.0, action=ACTION_DELETE),
    ])
    win = _window(qapp, [group])
    try:
        header = win.tree.header()
        header.sectionClicked.emit(COL_SIDE)
        assert [item.side for item in _children(win, 0)] == ["A", "A", "B"]

        header.sectionClicked.emit(COL_ACTION)    # première activation : Supprimer d'abord
        actions = [item.action for item in _children(win, 0)]
        assert actions[:2] == [ACTION_DELETE, ACTION_DELETE]
        assert actions[-1] == ACTION_KEEP
    finally:
        win.close()


def test_date_header_sorts_the_most_recent_first(qapp, tmp_path):
    older = Group(1, KIND_EXACT, [
        FileItem(tmp_path / "older-a.jpg", "A", tmp_path, 100, 1.0),
        FileItem(tmp_path / "older-b.jpg", "A", tmp_path, 100, 2.0),
    ])
    newer = Group(2, KIND_EXACT, [
        FileItem(tmp_path / "newer-a.jpg", "A", tmp_path, 100, 10.0),
        FileItem(tmp_path / "newer-b.jpg", "A", tmp_path, 100, 5.0),
    ])
    win = _window(qapp, [older, newer])
    try:
        header = win.tree.header()
        header.sectionClicked.emit(COL_DATE)
        assert win._tree_model.item(0).data(ROLE) is newer
        assert [item.mtime for item in _children(win, 0)] == [10.0, 5.0]
    finally:
        win.close()


def test_dimensions_header_keeps_unknown_dimensions_last(qapp, tmp_path):
    group = Group(1, KIND_EXACT, [
        FileItem(tmp_path / "known-small.jpg", "A", tmp_path, 100, 1.0, width=10, height=10),
        FileItem(tmp_path / "unknown.jpg", "A", tmp_path, 100, 2.0),
        FileItem(tmp_path / "known-large.jpg", "A", tmp_path, 100, 3.0, width=20, height=10),
    ])
    win = _window(qapp, [group])
    try:
        header = win.tree.header()
        header.sectionClicked.emit(COL_DIMENSIONS)
        assert [item.name for item in _children(win, 0)] == [
            "known-large.jpg", "known-small.jpg", "unknown.jpg"]

        header.sectionClicked.emit(COL_DIMENSIONS)
        assert [item.name for item in _children(win, 0)] == [
            "known-small.jpg", "known-large.jpg", "unknown.jpg"]
    finally:
        win.close()


def test_scan_progress_uses_the_import_bar_scale_without_the_90_percent_cap(qapp, tmp_path, monkeypatch):
    """La barre du bas doit finir à 100 % comme celle des zones d'import."""
    win = DedupWindow(MODULE)
    try:
        win.field_a.set_path(str(tmp_path))
        captured: dict[str, object] = {}
        monkeypatch.setattr(win, "run_worker", lambda _worker, **kwargs: captured.update(kwargs))
        win.on_run()
        assert captured["progress_cap"] is None
        assert captured["min_progress_ms"] == 1000
    finally:
        win.close()


def test_buttons_are_disabled_without_groups(qapp):
    win = DedupWindow(MODULE)
    try:
        assert not win.btn_expand.isEnabled()
        assert not win.btn_collapse.isEnabled()
    finally:
        win.close()


# ── Raccourcis de la main gauche ────────────────────────────────────────────

def _select_group(win: DedupWindow, qapp) -> None:
    """Sélectionne la ligne du premier groupe, comme un clic, et laisse Qt traiter."""
    win.show()
    qapp.processEvents()
    win._show_subtab(1)                # la page Résultats porte l'arbre et ses raccourcis
    qapp.processEvents()
    win.tree.setFocus()
    win.tree.setCurrentIndex(win._tree_model.index(0, 0))
    qapp.processEvents()


def test_correction_buttons_show_their_left_hand_shortcut(qapp, tmp_path):
    """Chaque correction annonce sa touche dans son libellé et son infobulle."""
    win = _window(qapp, [_group(1, tmp_path)])
    try:
        expected = {
            "Garder": "G",
            "Supprimer": "S",
            "Tout supprimer": "T",
            "Garder uniquement celui-ci": "C",
            "Proposition auto pour la sélection": "A",
        }
        assert list(QUICK_KEYS.values()) == list(expected.values())
        by_label = {button.text().split(" · ")[0]: button for button in win._correction_buttons}
        assert set(by_label) == set(expected)
        for label, quick in expected.items():
            button = by_label[label]
            assert button.text().endswith(f" · {quick}")
            assert button.toolTip().endswith(f" · {quick}")
    finally:
        win.close()


def test_left_hand_letters_mark_the_selected_group(qapp, tmp_path):
    """G, S et T agissent comme les boutons, sans quitter le clavier."""
    group = _group(1, tmp_path)
    win = _window(qapp, [group])
    try:
        _select_group(win, qapp)
        QTest.keyClick(win.tree, Qt.Key.Key_S)
        assert [item.action for item in group.items] == [ACTION_DELETE, ACTION_DELETE]
        QTest.keyClick(win.tree, Qt.Key.Key_G)
        assert [item.action for item in group.items] == [ACTION_KEEP, ACTION_KEEP]
        QTest.keyClick(win.tree, Qt.Key.Key_T)
        assert [item.action for item in group.items] == [ACTION_DELETE, ACTION_DELETE]
    finally:
        win.close()


def test_keep_only_and_auto_shortcuts_work_on_a_file(qapp, tmp_path):
    group = _group(1, tmp_path, 3)
    win = _window(qapp, [group])
    try:
        win.show()
        qapp.processEvents()
        win._show_subtab(1)
        qapp.processEvents()
        win.tree.setFocus()
        group_index = win._tree_model.index(0, 0)
        win.tree.setCurrentIndex(win._tree_model.index(1, 0, group_index))
        qapp.processEvents()
        QTest.keyClick(win.tree, Qt.Key.Key_C)          # Garder uniquement celui-ci
        assert [item.action for item in group.items] == [ACTION_DELETE, ACTION_KEEP, ACTION_DELETE]
        QTest.keyClick(win.tree, Qt.Key.Key_A)          # Proposition auto pour la sélection
        assert sum(item.action == ACTION_KEEP for item in group.items) >= 1
        assert sum(item.action == ACTION_DELETE for item in group.items) >= 1
    finally:
        win.close()


def test_typing_in_the_search_field_does_not_trigger_the_shortcuts(qapp, tmp_path):
    """Les lettres restent des lettres dans la recherche, même avec une sélection."""
    group = _group(1, tmp_path)
    win = _window(qapp, [group])
    try:
        _select_group(win, qapp)
        win.edit_search.setFocus(Qt.FocusReason.ShortcutFocusReason)
        qapp.processEvents()
        QTest.keyClicks(win.edit_search, "s")
        assert win.edit_search.text() == "s"
        assert group.items[0].action == ACTION_KEEP        # « s » n'a pas supprimé
    finally:
        win.close()


def test_non_latin_layout_keys_act_on_the_same_physical_key(qapp, tmp_path):
    """En cyrillique, la touche de G produit « п » : le geste reste un raccourci."""
    group = _group(1, tmp_path)
    win = _window(qapp, [group])
    try:
        _select_group(win, qapp)
        cyrillic_g = next(char for char, quick in QUICK_KEY_FALLBACKS.items() if quick == "G")
        event = QKeyEvent(QEvent.Type.KeyPress, Qt.Key.Key_unknown,
                          Qt.KeyboardModifier.NoModifier, cyrillic_g)
        QApplication.sendEvent(win.tree, event)
        assert event.isAccepted()
        assert [item.action for item in group.items] == [ACTION_KEEP, ACTION_KEEP]
    finally:
        win.close()


def test_clicking_a_correction_returns_focus_to_the_list(qapp, tmp_path):
    """Après un clic, la lettre affichée sur le bouton doit continuer d'agir."""
    group = _group(1, tmp_path)
    win = _window(qapp, [group])
    try:
        _select_group(win, qapp)
        delete_button = next(b for b in win._correction_buttons
                             if b.text().startswith("Supprimer"))
        QTest.mouseClick(delete_button, Qt.MouseButton.LeftButton)
        assert [item.action for item in group.items] == [ACTION_DELETE, ACTION_DELETE]
        focused = QApplication.focusWidget()
        assert focused is win.tree
        QTest.keyClick(focused, Qt.Key.Key_G)
        assert [item.action for item in group.items] == [ACTION_KEEP, ACTION_KEEP]
    finally:
        win.close()


def test_space_and_delete_still_work_after_the_letter_shortcuts(qapp, tmp_path):
    """Les nouvelles lettres ne prennent pas la place d'Espace ni de Suppr."""
    group = _group(1, tmp_path)
    win = _window(qapp, [group])
    try:
        _select_group(win, qapp)
        QTest.keyClick(win.tree, Qt.Key.Key_Space)
        assert [item.action for item in group.items] == [ACTION_DELETE, ACTION_DELETE]
        QTest.keyClick(win.tree, Qt.Key.Key_G)
        assert [item.action for item in group.items] == [ACTION_KEEP, ACTION_KEEP]
        QTest.keyClick(win.tree, Qt.Key.Key_Delete)
        assert [item.action for item in group.items] == [ACTION_DELETE, ACTION_DELETE]
    finally:
        win.close()


def test_keep_only_is_offered_only_for_one_file(qapp, tmp_path):
    """Sur une ligne de groupe, « garder uniquement celui-ci » s'éteint au lieu de refuser."""
    group = _group(1, tmp_path, 3)
    win = _window(qapp, [group])
    try:
        _select_group(win, qapp)
        keep_only = next(b for b in win._correction_buttons
                         if b.text().startswith("Garder uniquement"))
        assert not keep_only.isEnabled()
        QTest.keyClick(win.tree, Qt.Key.Key_C)          # bouton éteint : rien ne change
        assert [item.action for item in group.items] == [ACTION_KEEP, ACTION_KEEP, ACTION_DELETE]
        assert QApplication.focusWidget() is win.tree
        win.tree.setCurrentIndex(win._tree_model.index(1, 0, win._tree_model.index(0, 0)))
        qapp.processEvents()
        assert keep_only.isEnabled()
    finally:
        win.close()


def test_delete_all_is_offered_only_with_an_unprotected_file(qapp, tmp_path):
    """Un groupe entièrement protégé n'allume pas « Tout supprimer »."""
    group = Group(1, KIND_EXACT, [
        FileItem(tmp_path / "p1.jpg", "A", tmp_path, 100, 1.0, protected=True),
        FileItem(tmp_path / "p2.jpg", "A", tmp_path, 100, 2.0, protected=True),
    ])
    win = _window(qapp, [group])
    try:
        _select_group(win, qapp)
        delete_all = next(b for b in win._correction_buttons
                          if b.text().startswith("Tout supprimer"))
        assert not delete_all.isEnabled()
        QTest.keyClick(win.tree, Qt.Key.Key_T)
        assert all(item.action == ACTION_KEEP for item in group.items)
        assert QApplication.focusWidget() is win.tree
    finally:
        win.close()


def test_letters_are_left_to_the_options_lists(qapp, tmp_path):
    """Hors de l'arbre, A et S restent des lettres : les listes gardent leur frappe."""
    group = _group(1, tmp_path)
    win = _window(qapp, [group])
    try:
        _select_group(win, qapp)
        before = [item.action for item in group.items]
        win._show_subtab(0)
        qapp.processEvents()

        win.cmb_strategy.setCurrentIndex(win.cmb_strategy.findData(Strategy.B_FIRST.value))
        win.cmb_strategy.setFocus()
        QTest.keyClick(win.cmb_strategy, Qt.Key.Key_A)
        assert win.cmb_strategy.currentData() == Strategy.A_FIRST.value

        win.cmb_mode.setCurrentIndex(win.cmb_mode.findData(MODE_QUARANTINE))
        win.cmb_mode.setFocus()
        QTest.keyClick(win.cmb_mode, Qt.Key.Key_S)
        assert win.cmb_mode.currentData() == MODE_DELETE
        assert [item.action for item in group.items] == before
    finally:
        win.close()


def test_every_correction_shortcut_has_a_non_latin_equivalent():
    """Les cinq gestes sont couverts par les claviers non latins d'Azimut."""
    assert set(QUICK_KEY_FALLBACKS.values()) == set(QUICK_KEYS.values())


def _same_colour(image, x: int, y: int, name: str, tolerance: int = 4) -> bool:
    if not (0 <= x < image.width() and 0 <= y < image.height()):
        return False
    pixel, wanted = image.pixelColor(x, y), QColor(name)
    return (abs(pixel.red() - wanted.red()) <= tolerance
            and abs(pixel.green() - wanted.green()) <= tolerance
            and abs(pixel.blue() - wanted.blue()) <= tolerance)


def _colour_window(qapp, tmp_path) -> DedupWindow:
    group = Group(1, KIND_EXACT, [
        FileItem(tmp_path / "keep.jpg", "A", tmp_path, 100, 1.0, action=ACTION_KEEP),
        FileItem(tmp_path / "drop.jpg", "A", tmp_path, 100, 2.0, action=ACTION_DELETE),
    ])
    win = _window(qapp, [group])
    win.resize(1300, 860)
    win.show()
    win._show_subtab(1)
    qapp.processEvents()
    return win


def test_selected_file_keeps_its_green_or_red_and_gets_an_orange_start_bar(qapp, tmp_path):
    """La sélection ne recouvre plus la couleur d'action ; une barre orange la signale."""
    win = _colour_window(qapp, tmp_path)
    try:
        parent = win._tree_model.index(0, 0)
        keep = win._tree_model.index(0, 0, parent)
        drop = win._tree_model.index(1, 0, parent)
        win.tree.setCurrentIndex(drop)
        qapp.processEvents()
        image = win.tree.viewport().grab().toImage()
        drop_rect, keep_rect = win.tree.visualRect(drop), win.tree.visualRect(keep)
        y = drop_rect.center().y()
        side_x = (win.tree.columnViewportPosition(COL_SIDE)
                  + win.tree.columnWidth(COL_SIDE) - 12)
        red, green = token("err_bg"), token("ok_bg")
        bar_red, bar_green = selection_color(red), selection_color(green)
        assert _same_colour(image, 1, y, bar_red)                 # barre de sélection de 4 px
        assert _same_colour(image, 20, y, red)                   # indentation comprise
        assert _same_colour(image, side_x, y, red)               # le rouge reste entier
        assert _same_colour(image, side_x, keep_rect.center().y(), green)
        assert not _same_colour(image, 8, y, bar_red)             # pas de fond orange

        win.tree.setCurrentIndex(keep)                           # la barre suit la sélection
        qapp.processEvents()
        image = win.tree.viewport().grab().toImage()
        assert not _same_colour(image, 1, y, bar_red)
        assert _same_colour(image, 1, keep_rect.center().y(), bar_green)
        assert _same_colour(image, side_x, y, red)

        win.tree.setCurrentIndex(drop)                # G : le rouge passe au vert partout
        qapp.processEvents()
        QTest.keyClick(win.tree, Qt.Key.Key_G)
        qapp.processEvents()
        image = win.tree.viewport().grab().toImage()
        assert _same_colour(image, 20, y, green)
        assert _same_colour(image, side_x, y, green)
    finally:
        win.close()


def test_hover_does_not_cover_the_row_colour(qapp, tmp_path):
    win = _colour_window(qapp, tmp_path)
    try:
        parent = win._tree_model.index(0, 0)
        keep_rect = win.tree.visualRect(win._tree_model.index(0, 0, parent))
        side_x = (win.tree.columnViewportPosition(COL_SIDE)
                  + win.tree.columnWidth(COL_SIDE) - 12)
        QTest.mouseMove(win.tree.viewport(), QPoint(side_x, keep_rect.center().y()))
        qapp.processEvents()
        assert win.tree.viewport().underMouse()          # le survol a bien été reçu
        image = win.tree.viewport().grab().toImage()
        assert _same_colour(image, side_x, keep_rect.center().y(), token("ok_bg"))
    finally:
        win.close()


def test_selecting_another_row_repaints_only_the_changed_rows(qapp, tmp_path):
    """La bande de gauche suit la sélection sans repeindre toute la vue."""
    win = _colour_window(qapp, tmp_path)
    try:
        parent = win._tree_model.index(0, 0)
        keep = win._tree_model.index(0, 0, parent)
        drop = win._tree_model.index(1, 0, parent)
        win.tree.setCurrentIndex(drop)
        qapp.processEvents()
        keep_y = win.tree.visualRect(keep).y()
        drop_y = win.tree.visualRect(drop).y()
        viewport = win.tree.viewport()
        original = viewport.update
        calls: list[QRect] = []

        def record(*args: object) -> None:
            calls.extend(arg for arg in args if isinstance(arg, QRect))
            original(*args)

        viewport.update = record
        win.tree.setCurrentIndex(keep)
        qapp.processEvents()
        rows = {rect.y() for rect in calls if rect.width() == viewport.width()}
        assert {keep_y, drop_y} <= rows
    finally:
        win.close()


def test_each_selected_file_gets_its_own_bar_and_colour(qapp, tmp_path):
    """Deux lignes choisies gardent chacune sa couleur et sa barre."""
    win = _colour_window(qapp, tmp_path)
    try:
        parent = win._tree_model.index(0, 0)
        keep = win._tree_model.index(0, 0, parent)
        drop = win._tree_model.index(1, 0, parent)
        flags = (QItemSelectionModel.SelectionFlag.Select
                 | QItemSelectionModel.SelectionFlag.Rows)
        win.tree.selectionModel().select(keep, flags)
        win.tree.selectionModel().select(drop, flags)
        qapp.processEvents()
        image = win.tree.viewport().grab().toImage()
        side_x = (win.tree.columnViewportPosition(COL_SIDE)
                  + win.tree.columnWidth(COL_SIDE) - 12)
        for index, colour in ((keep, "ok_bg"), (drop, "err_bg")):
            y = win.tree.visualRect(index).center().y()
            assert _same_colour(image, 1, y, selection_color(token(colour)))
            assert _same_colour(image, side_x, y, token(colour))
    finally:
        win.close()


def test_outline_style_frames_the_selected_row_and_updates_live(qapp, tmp_path):
    """Le second marquage entoure la ligne au lieu de poser une barre au début."""
    manager = ThemeManager.instance()
    manager.set_selection_style("outline")
    win = _colour_window(qapp, tmp_path)
    # Sans feuille de style, la marge d'indentation prend la couleur de surbrillance de la palette ;
    # un thème laissé par un test précédent peut la rendre orange comme le marqueur.
    palette = win.tree.palette()
    palette.setColor(QPalette.ColorRole.Highlight, QColor("#123456"))
    win.tree.setPalette(palette)
    try:
        drop = win._tree_model.index(1, 0, win._tree_model.index(0, 0))
        win.tree.setCurrentIndex(drop)
        qapp.processEvents()
        image = win.tree.viewport().grab().toImage()
        rect = win.tree.visualRect(drop)
        marker = selection_color(token("err_bg"))
        middle = rect.center().y()
        assert _same_colour(image, rect.center().x(), rect.top(), marker)
        assert _same_colour(image, rect.center().x(), rect.bottom(), marker)
        assert _same_colour(image, image.width() - 1, middle, marker)
        # Cadre fin (1 px logique, 2 px au plus selon le rendu) : pas la barre de 4 px au début.
        assert not _same_colour(image, 3, middle, marker)
        side_x = (win.tree.columnViewportPosition(COL_SIDE)
                  + win.tree.columnWidth(COL_SIDE) - 12)
        assert _same_colour(image, side_x, middle, token("err_bg"))

        manager.set_selection_style("bar")                     # changement à chaud
        qapp.processEvents()
        image = win.tree.viewport().grab().toImage()
        assert _same_colour(image, 1, middle, marker)
        assert not _same_colour(image, rect.center().x(), rect.top(), marker)
    finally:
        manager.set_selection_style("bar")
        win.close()


def test_selected_group_row_gets_the_bar_without_an_orange_band(qapp, tmp_path):
    win = _colour_window(qapp, tmp_path)
    try:
        group = win._tree_model.index(0, 0)
        win.tree.setCurrentIndex(group)
        qapp.processEvents()
        image = win.tree.viewport().grab().toImage()
        rect = win.tree.visualRect(group)
        assert _same_colour(image, 1, rect.center().y(), token("accent"))
        # Pas de bande orange : le fond de l'en-tête reste celui de l'arbre.
        assert not _same_colour(image, 200, rect.top() + 2, token("accent"))
    finally:
        win.close()


def test_selection_bar_is_on_the_start_side_in_rtl(qapp, tmp_path):
    """En arabe ou en hébreu, la barre passe à droite et la ligne garde son rouge."""
    win = _colour_window(qapp, tmp_path)
    try:
        win.setLayoutDirection(Qt.LayoutDirection.RightToLeft)
        drop = win._tree_model.index(1, 0, win._tree_model.index(0, 0))
        win.tree.setCurrentIndex(drop)
        qapp.processEvents()
        image = win.tree.viewport().grab().toImage()
        y = win.tree.visualRect(drop).center().y()
        marker = selection_color(token("err_bg"))
        assert _same_colour(image, image.width() - 1, y, marker)
        assert _same_colour(image, image.width() - 20, y, token("err_bg"))
        assert not _same_colour(image, 1, y, marker)
    finally:
        win.close()


# ── Plein écran ─────────────────────────────────────────────────────────────

def test_fullscreen_folds_the_setup_and_escape_restores_it(qapp, tmp_path):
    """Le mode plein écran de Scope, adapté à Dedup : le bouton replie la préparation."""
    win = _window(qapp, [_group(1, tmp_path, 3)])
    try:
        win.resize(1200, 800)
        win.show()
        win._show_subtab(1)
        qapp.processEvents()
        win.log_dock.show()
        qapp.processEvents()
        assert win.btn_focus.isEnabled()
        assert win.btn_focus.text() == "Plein écran"

        win.btn_focus.click()
        qapp.processEvents()
        QTest.qWait(30)
        assert win._focus_mode and win.isFullScreen()
        assert win.header.isHidden()
        assert win._folders_card.isHidden()
        assert win._nav_row.isHidden()
        assert win.log_dock.isHidden()
        assert win.action_bar.isVisible() and win.tree.isVisible()
        assert win.side_dock is not None and win.side_dock.isVisible()
        assert win.btn_focus.text() == "Quitter le plein écran"

        QTest.keyClick(win, Qt.Key.Key_Escape)
        qapp.processEvents()
        QTest.qWait(30)
        assert not win._focus_mode and not win.isFullScreen()
        assert not win.header.isHidden()
        assert not win._folders_card.isHidden()
        assert not win._nav_row.isHidden()
        assert not win.log_dock.isHidden()
        assert win.btn_focus.text() == "Plein écran"
    finally:
        win.close()


def test_f11_enters_and_the_button_leaves_fullscreen(qapp, tmp_path):
    win = _window(qapp, [_group(1, tmp_path)])
    try:
        win.show()
        win._show_subtab(1)
        qapp.processEvents()
        win.tree.setFocus()
        QTest.keyClick(win, Qt.Key.Key_F11)
        qapp.processEvents()
        QTest.qWait(30)
        assert win._focus_mode and win.isFullScreen()

        win.btn_focus.click()
        qapp.processEvents()
        QTest.qWait(30)
        assert not win._focus_mode and not win.isFullScreen()
        assert win.header.isVisible()
    finally:
        win.close()


def test_fullscreen_is_unavailable_without_results(qapp):
    win = DedupWindow(MODULE)
    try:
        assert not win.btn_focus.isEnabled()
        win._set_focus_mode(True)
        assert not win._focus_mode and not win.isFullScreen()
    finally:
        win.close()


def test_fullscreen_in_a_tab_does_not_change_the_host_window(qapp, tmp_path):
    """Dans Azimut, seule la place de l'onglet est donnée aux résultats."""
    from PySide6.QtWidgets import QMainWindow, QTabWidget

    host = QMainWindow()
    tabs = QTabWidget()
    host.setCentralWidget(tabs)
    win = DedupWindow(MODULE)
    win._groups = [_group(1, tmp_path)]
    win._populate()
    win.set_embedded(True)
    tabs.addTab(win, "Dedup")
    host.resize(1200, 800)
    host.show()
    qapp.processEvents()
    try:
        win._show_subtab(1)
        qapp.processEvents()
        size = host.size()
        win.btn_focus.click()
        qapp.processEvents()
        QTest.qWait(30)
        assert win._focus_mode
        assert not host.isFullScreen() and host.size() == size
        assert win.header.isHidden() and win.toolbar.isHidden() and win.menuBar().isHidden()
        assert win.action_bar.isVisible() and win.tree.isVisible()

        win.btn_focus.click()
        qapp.processEvents()
        QTest.qWait(30)
        assert not win._focus_mode and not host.isFullScreen()
        assert win.header.isVisible()
        assert win.toolbar.isHidden()          # l'onglet Azimut garde sa barre masquée

        win.btn_focus.click()                   # fermer pendant le mode ne touche pas l'hôte
        qapp.processEvents()
        QTest.qWait(30)
        assert win._focus_mode
        win.close()
        qapp.processEvents()
        assert not win._focus_mode and not host.isFullScreen()
    finally:
        host.close()
        win.close()


def test_leaving_fullscreen_with_the_window_manager_ends_the_mode(qapp, tmp_path):
    win = _window(qapp, [_group(1, tmp_path)])
    try:
        win._show_subtab(1)
        win.showFullScreen()
        qapp.processEvents()
        assert win.isFullScreen()
        win.btn_focus.click()                   # entrer depuis un plein écran déjà actif
        qapp.processEvents()
        QTest.qWait(30)
        assert win._focus_mode and win.isFullScreen()

        win.showNormal()                        # comme un raccourci du gestionnaire de fenêtres
        qapp.processEvents()
        QTest.qWait(30)
        assert not win._focus_mode and not win.isFullScreen()
        assert win.header.isVisible() and win.action_bar.isVisible()
    finally:
        win.close()


def test_explicit_exit_returns_a_normal_window(qapp, tmp_path):
    win = _window(qapp, [_group(1, tmp_path)])
    try:
        win._show_subtab(1)
        win.showFullScreen()
        qapp.processEvents()
        win.btn_focus.click()
        qapp.processEvents()
        QTest.qWait(30)
        assert win._focus_mode and win.isFullScreen()

        win.btn_focus.click()
        qapp.processEvents()
        QTest.qWait(30)
        assert not win._focus_mode and not win.isFullScreen()
        assert win.header.isVisible() and win.action_bar.isVisible()
    finally:
        win.close()


class _SlowWorker(QObject):
    """Worker minimal qui ne s'arrête pas, pour vérifier Échap et la fermeture."""

    progress = Signal(int, int, str)
    log = Signal(str, str)
    completed = Signal(object)
    cancelled = Signal()
    failed = Signal(str)
    finished = Signal()

    def __init__(self) -> None:
        super().__init__()
        self.cancel_called = False
        self.running = True

    def start(self) -> None:
        pass

    def cancel(self) -> None:
        self.cancel_called = True

    def isRunning(self) -> bool:  # noqa: N802 - nom attendu par la fenêtre
        return self.running

    def wait(self, _ms: int) -> bool:
        return not self.running


def test_escape_cancels_a_running_treatment_before_leaving(qapp, tmp_path):
    win = _window(qapp, [_group(1, tmp_path)])
    worker = _SlowWorker()
    try:
        win.show()
        win._show_subtab(1)
        qapp.processEvents()
        win.btn_focus.click()
        qapp.processEvents()
        QTest.qWait(30)
        win.run_worker(worker)
        qapp.processEvents()
        assert win.is_busy() and win._focus_mode

        QTest.keyClick(win, Qt.Key.Key_Escape)
        qapp.processEvents()
        assert worker.cancel_called
        assert win._focus_mode                  # le mode attend la fin de l'annulation

        worker.running = False
        worker.finished.emit()
        qapp.processEvents()
        QTest.qWait(30)
        QTest.keyClick(win, Qt.Key.Key_Escape)
        qapp.processEvents()
        QTest.qWait(30)
        assert not win._focus_mode
    finally:
        worker.running = False
        win.close()


def test_a_deferred_close_keeps_the_fullscreen_mode(qapp, tmp_path):
    win = _window(qapp, [_group(1, tmp_path)])
    worker = _SlowWorker()
    try:
        win.show()
        win._show_subtab(1)
        qapp.processEvents()
        win.btn_focus.click()
        qapp.processEvents()
        QTest.qWait(30)
        win.run_worker(worker)
        qapp.processEvents()

        win.close()
        qapp.processEvents()
        assert not win.isHidden()               # la fermeture est reportée
        assert win._focus_mode and win.isFullScreen()

        worker.running = False
        worker.finished.emit()
        qapp.processEvents()
        QTest.qWait(30)
    finally:
        worker.running = False
        win.close()


def test_f11_from_options_opens_the_results_and_returns_there(qapp, tmp_path):
    win = _window(qapp, [_group(1, tmp_path)])
    try:
        win.show()
        win._show_subtab(0)
        qapp.processEvents()
        assert win.subtabs.currentIndex() == 0

        QTest.keyClick(win, Qt.Key.Key_F11)
        qapp.processEvents()
        QTest.qWait(30)
        assert win._focus_mode
        assert win.subtabs.currentIndex() == 1
        assert win.tree.isVisible() and win.btn_focus.isVisible()

        QTest.keyClick(win, Qt.Key.Key_Escape)
        qapp.processEvents()
        QTest.qWait(30)
        assert not win._focus_mode
        assert win.subtabs.currentIndex() == 0   # la page Options retrouve sa place
    finally:
        win.close()


def test_escape_clears_the_search_before_leaving_fullscreen(qapp, tmp_path):
    win = _window(qapp, [_group(1, tmp_path)])
    try:
        win._show_subtab(1)
        win.show()
        qapp.processEvents()
        win.btn_focus.click()
        qapp.processEvents()
        QTest.qWait(30)
        win.edit_search.setText("g1-")
        win.edit_search.setFocus()
        qapp.processEvents()

        QTest.keyClick(win.edit_search, Qt.Key.Key_Escape)
        qapp.processEvents()
        assert win.edit_search.text() == ""
        assert win._focus_mode                 # le premier Échap vide seulement la recherche

        win.tree.setFocus()
        QTest.keyClick(win, Qt.Key.Key_Escape)
        qapp.processEvents()
        QTest.qWait(30)
        assert not win._focus_mode
    finally:
        win.close()


def test_help_lists_the_correction_shortcuts(qapp, tmp_path):
    win = _window(qapp, [_group(1, tmp_path)])
    try:
        entries = dict(win._help_shortcuts())
        assert entries["G"] == "Garder"
        assert entries["S"] == "Supprimer"
        assert entries["T"] == "Tout supprimer"
        assert entries["C"] == "Garder uniquement celui-ci"
        assert entries["A"] == "Proposition auto pour la sélection"
    finally:
        win.close()


# ── Robustesse interface ────────────────────────────────────────────────────

def test_options_change_marks_results_obsolete(qapp, tmp_path):
    from azimut.modules.dedup.engine import ScanOptions, ScanResult
    group = _group(1, tmp_path)
    win = DedupWindow(MODULE)
    try:
        win._groups = [group]
        win._result = ScanResult(groups=[group], options=ScanOptions(folder_a=tmp_path))
        win._scan_signature = win._options_signature()
        win._populate()
        assert "obsolètes" not in win.lbl_stats.text()
        win.chk_media.setChecked(True)
        assert "obsolètes" in win.lbl_stats.text()
        win.chk_media.setChecked(False)
        assert "obsolètes" not in win.lbl_stats.text()
    finally:
        win.close()


def test_min_size_spin_is_locked_and_swap_disabled_while_busy(qapp, tmp_path):
    win = DedupWindow(MODULE)
    worker = _SlowWorker()
    try:
        assert win.spin_min_size in win._lockable()
        assert not win.btn_swap.isEnabled() and win.btn_swap.property("kind") == "ghost"
        a, b = tmp_path / "A", tmp_path / "B"
        a.mkdir()
        b.mkdir()
        win.field_a.set_path(str(a))
        assert not win.btn_swap.isEnabled() and win.btn_swap.property("kind") == "ghost"
        win.field_b.set_path(str(b))
        assert win.btn_swap.isEnabled() and win.btn_swap.property("kind") == "secondary"
        win.field_b.set_path(str(a))                  # même dossier : rien à échanger
        assert not win.btn_swap.isEnabled() and win.btn_swap.property("kind") == "ghost"
        win.field_b.set_path(str(b))
        assert win.btn_swap.isEnabled() and win.btn_swap.property("kind") == "secondary"
        win.run_worker(worker, lock_widgets=win._lockable())
        qapp.processEvents()
        assert win.is_busy()
        assert not win.btn_swap.isEnabled() and win.btn_swap.property("kind") == "ghost"
        assert not win.spin_min_size.isEnabled()
        worker.running = False
        worker.finished.emit()
        qapp.processEvents()
        assert win.btn_swap.isEnabled() and win.btn_swap.property("kind") == "secondary"
        assert win.spin_min_size.isEnabled()
        win.field_b.clear()
        assert not win.btn_swap.isEnabled() and win.btn_swap.property("kind") == "ghost"
    finally:
        worker.running = False
        win.close()


def test_quarantine_preflight_refuses_file_and_warns_inside_scanned_folder(qapp, tmp_path, monkeypatch):
    from azimut.modules.dedup.engine import ScanOptions, ScanResult
    a = tmp_path / "A"
    a.mkdir()
    keep = a / "keep.jpg"
    drop = a / "drop.jpg"
    keep.write_bytes(b"K" * 20)
    drop.write_bytes(b"K" * 20)
    group = Group(1, KIND_EXACT, [
        FileItem(keep, "A", a, 20, keep.stat().st_mtime, action=ACTION_KEEP),
        FileItem(drop, "A", a, 20, drop.stat().st_mtime, action=ACTION_DELETE),
    ])
    win = DedupWindow(MODULE)
    logs: list[tuple[str, str]] = []
    asks: list[tuple[str, str, bool]] = []
    try:
        monkeypatch.setattr(win, "_say", lambda level, text: logs.append((level, text)))
        monkeypatch.setattr(win, "_ask",
                            lambda title, text, danger=False: asks.append((title, text, danger)) or False)
        win._groups = [group]
        win._result = ScanResult(groups=[group], options=ScanOptions(folder_a=a))
        win.field_a.set_path(str(a))
        win.field_quarantine.set_path(str(a))             # quarantaine dans le dossier analysé
        win.cmb_mode.setCurrentIndex(win.cmb_mode.findData(MODE_QUARANTINE))
        win._scan_signature = win._options_signature()
        win._on_apply()
        assert asks and "à l'intérieur du dossier analysé" in asks[0][1]
        bad = tmp_path / "pas_un_dossier"
        bad.write_text("x", encoding="utf-8")
        win.field_quarantine.set_path(str(bad))
        win._scan_signature = win._options_signature()
        asks.clear()
        win._on_apply()
        assert not asks
        assert any(level == "ERR" and "n'est pas un dossier" in text for level, text in logs)
    finally:
        win.close()


def test_apply_refuses_stale_results_without_asking(qapp, tmp_path, monkeypatch):
    from azimut.modules.dedup.engine import ScanOptions, ScanResult
    a = tmp_path / "A"
    a.mkdir()
    keep = a / "keep.jpg"
    drop = a / "drop.jpg"
    keep.write_bytes(b"K" * 20)
    drop.write_bytes(b"K" * 20)
    group = Group(1, KIND_EXACT, [
        FileItem(keep, "A", a, 20, keep.stat().st_mtime, action=ACTION_KEEP),
        FileItem(drop, "A", a, 20, drop.stat().st_mtime, action=ACTION_DELETE),
    ])
    win = DedupWindow(MODULE)
    logs: list[tuple[str, str]] = []
    asks: list[tuple[str, str, bool]] = []
    try:
        monkeypatch.setattr(win, "_say", lambda level, text: logs.append((level, text)))
        monkeypatch.setattr(win, "_ask",
                            lambda title, text, danger=False: asks.append((title, text, danger)) or False)
        win._groups = [group]
        win._result = ScanResult(groups=[group], options=ScanOptions(folder_a=a))
        win.field_a.set_path(str(a))
        win.cmb_mode.setCurrentIndex(win.cmb_mode.findData(MODE_DELETE))
        win._scan_signature = None                          # analyse sans signature : bloquée
        win._on_apply()
        assert not asks and drop.exists()
        assert any(level == "ERR" and "relancez l'analyse" in text for level, text in logs)
        logs.clear()
        win._scan_signature = win._options_signature()
        win.chk_media.setChecked(True)                     # option changée depuis l'analyse
        win._on_apply()
        assert not asks and drop.exists()
        assert any(level == "ERR" and "relancez l'analyse" in text for level, text in logs)
    finally:
        win.close()


def test_window_export_reports_value_errors(qapp, tmp_path, monkeypatch):
    import azimut.modules.dedup.window as window_module
    win = _window(qapp, [_group(1, tmp_path)])
    logs: list[tuple[str, str]] = []
    try:
        monkeypatch.setattr(win, "_say", lambda level, text: logs.append((level, text)))
        monkeypatch.setattr(window_module, "choose_save_file",
                            lambda *args, **kwargs: str(tmp_path / "out.csv"))

        def broken(*_args, **_kwargs):
            raise ValueError("nom invalide")

        monkeypatch.setattr(window_module, "export_report", broken)
        win._on_export()
        assert any(level == "ERR" and "Export impossible" in text for level, text in logs)
    finally:
        win.close()


def test_describe_handles_absurd_timestamp(qapp, tmp_path):
    win = DedupWindow(MODULE)
    try:
        item = FileItem(tmp_path / "x.jpg", "A", tmp_path, 10, float("inf"))
        text = win._describe(item)
        assert "Modifié :" in text and "Action : Garder" in text
    finally:
        win.close()


def test_dedup_does_not_reload_preview_for_same_file(qapp, tmp_path, monkeypatch):
    group = _group(1, tmp_path)
    win = _window(qapp, [group])
    try:
        first, other = group.items[0], group.items[1]
        monkeypatch.setattr(win, "_selected_objects", lambda: [first])
        win._on_selection_changed()
        assert win.preview_a.current_path() == first.path
        calls = []
        monkeypatch.setattr(win.preview_a, "show_file", lambda path: calls.append(path))
        win._on_selection_changed()
        assert calls == []                        # même fichier : aucun rechargement
        monkeypatch.setattr(win, "_selected_objects", lambda: [other])
        win._on_selection_changed()
        assert calls == [other.path]              # fichier différent : l'aperçu suit
    finally:
        win.close()


def test_dedup_caption_height_adapts_to_long_text(qapp, tmp_path):
    from azimut.ui.theme import scaled
    win = _window(qapp, [_group(1, tmp_path)])
    try:
        win.caption_a.setFixedWidth(120)
        win.caption_a.setText("chemin très long\n" * 20)
        win._fit_captions()
        needed = win.caption_a.fontMetrics().boundingRect(
            QRect(0, 0, 120, 100000),
            int(Qt.TextFlag.TextWordWrap | Qt.TextFlag.TextWrapAnywhere),
            win.caption_a.text()).height()
        assert win.caption_a.height() > scaled(90)
        assert win.caption_a.height() >= needed
    finally:
        win.close()


def test_action_bar_stays_visible_below_the_scrolling_content(qapp, tmp_path):
    from azimut.ui.controls import CountdownButton, HoldConfirmButton
    win = _window(qapp, [_group(1, tmp_path)])
    try:
        assert isinstance(win.btn_undo, HoldConfirmButton)
        assert "Maintenez" in win.btn_undo.toolTip()
        assert isinstance(win.run_button, CountdownButton)
        assert isinstance(win.btn_apply, CountdownButton)
        from azimut.ui import icons
        win.cmb_mode.setCurrentIndex(win.cmb_mode.findData(MODE_QUARANTINE))
        assert icons.icon_name(win.btn_apply.icon()) == "archive"
        trash_index = win.cmb_mode.findData(MODE_TRASH)
        if trash_index >= 0:
            win.cmb_mode.setCurrentIndex(trash_index)
            assert icons.icon_name(win.btn_apply.icon()) == "trash"
        win.cmb_mode.setCurrentIndex(win.cmb_mode.findData(MODE_DELETE))
        assert icons.icon_name(win.btn_apply.icon()) == "trash"
        win.cmb_mode.setCurrentIndex(win.cmb_mode.findData(MODE_QUARANTINE))
        assert icons.icon_name(win.btn_apply.icon()) == "archive"
        assert icons.icon_name(win.btn_undo.icon()) == "arrow-left"
        assert "10 secondes" in win.run_button.toolTip()
        assert not win.central_scroll.isAncestorOf(win.action_bar)
        win.resize(1250, 800)
        win.show()
        qapp.processEvents()
        QTest.qWait(50)
        assert win.action_bar.isVisible()
        assert win.action_bar.geometry().bottom() <= win.centralWidget().height()
        win.resize(960, 700)
        win._show_subtab(1)
        qapp.processEvents()
        QTest.qWait(80)
        assert win.action_bar.isVisible()
        assert win.action_bar.geometry().bottom() <= win.centralWidget().height()
        assert win.cancel_button.isHidden()
        for button in (win.run_button, win.btn_apply, win.btn_undo, win.btn_export):
            assert button.geometry().right() <= win.action_bar.width()
        win.btn_apply.setEnabled(True)
        qapp.processEvents()
        apply_before = win.btn_apply.geometry()
        export_before = win.btn_export.geometry()
        win.btn_apply.click()
        qapp.processEvents()
        assert win.btn_apply.is_counting_down()
        assert win.btn_apply.geometry() == apply_before
        assert win.btn_export.geometry() == export_before
        win.btn_apply.cancel_countdown()
        qapp.processEvents()
        assert not win.btn_apply.is_counting_down()
        assert win.btn_apply.geometry() == apply_before
    finally:
        win.close()


def test_dedup_apply_countdown_offers_the_animated_cancel_option(qapp, tmp_path):
    """Pendant le décompte de « Appliquer les modifications », Annuler fusionne avec le bouton."""
    from PySide6.QtWidgets import QGraphicsOpacityEffect

    win = _window(qapp, [_group(1, tmp_path)])
    try:
        win.resize(1250, 800)
        win.show()
        qapp.processEvents()
        morph = win._action_morph
        for name in ("DURATION_INTRO", "DURATION_UNMERGE", "FRAME_MS"):
            setattr(morph, name, 20)
        run, cancel, apply = win.run_button, win.cancel_button, win.btn_apply
        assert apply.isEnabled()
        idle_run = run.geometry()
        idle_apply = apply.geometry()
        idle_undo = win.btn_undo.geometry()
        win.btn_apply._countdown_ms = 5_000
        apply.click()
        qapp.processEvents()
        assert apply.is_counting_down()
        assert morph.state() == "countdown" and morph.isVisible()
        assert morph._source_color() == token("success")
        assert win.action_layout.indexOf(cancel) == win.action_layout.indexOf(apply) + 1
        local_run, local_cancel, combined = morph._local_rects()
        assert local_cancel.left() >= local_run.right()
        assert combined.left() <= local_run.left() and combined.right() >= local_cancel.right()
        assert morph._buttons_aligned()
        assert cancel.isEnabled()
        effect = apply.graphicsEffect()
        assert isinstance(effect, QGraphicsOpacityEffect) and effect.opacity() == 0.0

        # La capsule s'ouvre : Annuler pousse les actions suivantes sans déplacer le bouton.
        morph._anim.stop()
        morph._done_cb = None
        morph._progress = 1.0
        morph._on_anim(1.0)
        qapp.processEvents()
        assert apply.geometry() == idle_apply and run.geometry() == idle_run
        assert win.action_layout.reveal_progress(cancel) == 1.0
        assert win.btn_undo.geometry().x() == idle_undo.x() + cancel.width() + 8

        # Échap (actif pendant le décompte) referme la capsule avec l'animation inverse.
        assert win._countdown_cancel_shortcut.isEnabled()
        win._countdown_cancel_shortcut.activated.emit()
        assert not apply.is_counting_down()
        assert morph.state() == "unmerge"
        assert _wait_until(qapp, lambda: morph.state() == "idle")
        qapp.processEvents()
        assert not morph.isVisible()
        assert not win._countdown_cancel_shortcut.isEnabled()
        assert win.action_layout.indexOf(cancel) == win.action_layout.indexOf(run) + 1
        assert apply.geometry() == idle_apply and win.btn_undo.geometry() == idle_undo
        assert cancel.isHidden() and not cancel.isEnabled()
        assert cancel.property("kind") == "secondary"
        assert not (isinstance(apply.graphicsEffect(), QGraphicsOpacityEffect)
                    and apply.graphicsEffect().opacity() == 0.0)

        # Un clic sur la capsule annule aussi le décompte et rejoue la fermeture.
        apply.click()
        qapp.processEvents()
        assert apply.is_counting_down() and morph.state() == "countdown"
        assert win._countdown_cancel_shortcut.isEnabled()
        morph._anim.stop()
        morph._done_cb = None
        morph._progress = 1.0
        morph._on_anim(1.0)
        qapp.processEvents()
        QTest.mouseClick(morph, Qt.MouseButton.LeftButton, pos=morph.rect().center())
        assert not apply.is_counting_down()
        assert morph.state() == "unmerge"
        assert _wait_until(qapp, lambda: morph.state() == "idle")
        assert not win._countdown_cancel_shortcut.isEnabled()
        assert apply.geometry() == idle_apply and win.btn_undo.geometry() == idle_undo
    finally:
        win.close()


def test_dedup_apply_cancel_replays_the_cancelling_capsule(qapp, tmp_path, monkeypatch):
    """« Appliquer les modifications » annulé rejoue la même capsule que le bouton Annuler."""
    from azimut.modules.dedup import window as dedup_window

    win = _window(qapp, [_group(1, tmp_path)])
    worker = None
    try:
        win.resize(1250, 800)
        win.show()
        qapp.processEvents()
        win.cmb_mode.setCurrentIndex(win.cmb_mode.findData(MODE_TRASH))
        monkeypatch.setattr(win, "_ask", lambda *args, **kwargs: True)
        monkeypatch.setattr(dedup_window, "ApplyWorker", _BlockingApplyWorker)
        morph = win._action_morph
        for name in ("DURATION_INTRO", "DURATION_UNMERGE", "DURATION_SPLIT",
                     "DURATION_CANCEL_MERGE", "DURATION_CANCEL_EXIT", "DURATION_FADE", "FRAME_MS"):
            setattr(morph, name, 20)
        morph.CANCEL_MIN_MS = 120
        idle_width = win.run_button.idle_width()
        win.btn_apply._countdown_ms = 20
        win.btn_apply.click()
        assert _wait_until(qapp, lambda: isinstance(win._dd_worker, _BlockingApplyWorker))
        worker = win._dd_worker
        assert isinstance(worker, _BlockingApplyWorker) and worker.started.wait(5)
        qapp.processEvents()
        assert morph.state() == "idle" and not morph.isVisible()
        assert win.cancel_button.isVisible() and win.cancel_button.property("kind") == "danger"
        assert win.action_layout.indexOf(win.cancel_button) == win.action_layout.indexOf(win.btn_apply) + 1
        win.cancel_current()
        assert worker.is_cancelled()
        assert morph.state() in ("cancel_merge", "cancelling") and morph.isVisible()
        assert _wait_until(qapp, lambda: not win.is_busy() and morph.state() == "idle")
        qapp.processEvents()
        assert "Annulation demandée…" in win.log_panel.toPlainText()
        assert win.cancel_button.isHidden()
        assert win.cancel_button.property("kind") == "secondary"
        assert win.action_layout.indexOf(win.cancel_button) == win.action_layout.indexOf(win.run_button) + 1
        assert morph._run is win.run_button
        assert win.run_button.fit_width() is None and win.run_button.width() == idle_width
    finally:
        if worker is not None and worker.isRunning():
            worker.release.set()
            worker.wait(3000)
        win.close()


def test_results_columns_all_fit_at_default_size(qapp, tmp_path):
    from azimut.ui.theme import scaled
    win = _window(qapp, [_group(1, tmp_path, 3)])
    try:
        win.resize(1250, 800)
        win.show()
        win._show_subtab(1)
        qapp.processEvents()
        QTest.qWait(80)
        widths = [win.tree.columnWidth(col) for col in range(6)]
        assert sum(widths) <= win.tree.viewport().width()
        assert widths[COL_DATE] >= scaled(145)
        assert win.tree.horizontalScrollBar().maximum() == 0
    finally:
        win.close()


def test_results_columns_follow_zoom_and_restore(qapp, tmp_path):
    from azimut.ui.theme import ThemeManager, scaled
    manager = ThemeManager.instance()
    previous = manager.zoom()
    win = _window(qapp, [_group(1, tmp_path, 3)])
    try:
        win.resize(1250, 800)
        win.show()
        win._show_subtab(1)
        qapp.processEvents()
        QTest.qWait(80)
        initial = [win.tree.columnWidth(col) for col in range(6)]
        initial_min = win.tree.minimumHeight()
        manager.set_zoom(1.5)
        qapp.processEvents()
        QTest.qWait(80)
        zoomed = [win.tree.columnWidth(col) for col in range(6)]
        assert zoomed[COL_DATE] >= scaled(145) > initial[COL_DATE]
        assert win.tree.minimumHeight() > initial_min
        win._populate()
        manager.set_zoom(previous)
        qapp.processEvents()
        QTest.qWait(80)
        restored = [win.tree.columnWidth(col) for col in range(6)]
        assert restored == initial
        assert win.tree.horizontalScrollBar().maximum() == 0
    finally:
        manager.set_zoom(previous)
        qapp.processEvents()
        win.close()
