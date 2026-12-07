"""Dedup : replier et déplier tous les groupes depuis la barre de résultats."""
from __future__ import annotations

from pathlib import Path

from PySide6.QtCore import QModelIndex, QPoint, QRect, Qt

from azimut.modules.dedup import MODULE
from azimut.modules.dedup.model import ACTION_DELETE, ACTION_KEEP, KIND_EXACT, FileItem, Group
from azimut.modules.dedup.window import (
    COL_ACTION,
    COL_DIMENSIONS,
    COL_DATE,
    COL_SIDE,
    COL_SIZE,
    ROLE,
    DedupWindow,
)
from azimut.ui.flow_layout import FlowLayout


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
        for control in (win.cmb_filter, win.btn_expand, win.btn_collapse, win.btn_review):
            assert control.width() >= control.sizeHint().width()
        assert win.lbl_stats.height() >= win.lbl_stats.heightForWidth(win.lbl_stats.width())
        places = [QRect(widget.mapTo(win, QPoint(0, 0)), widget.size()) for widget in
                  (win.cmb_filter, win.btn_expand, win.btn_collapse, win.lbl_stats)]
        for index, first in enumerate(places):
            for second in places[index + 1:]:
                assert not first.intersects(second)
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


def test_guided_review_selects_groups_one_by_one(qapp, tmp_path):
    groups = [_group(1, tmp_path), _group(2, tmp_path)]
    win = _window(qapp, groups)
    try:
        win.btn_review.click()
        assert win._review_active
        assert not win.lbl_review.isHidden()
        assert "1/2" in win.lbl_review.text()
        first = win.tree.currentIndex().data(ROLE)
        assert isinstance(first, Group)
        win.btn_review.click()
        second = win.tree.currentIndex().data(ROLE)
        assert isinstance(second, Group) and second is not first
        assert "2/2" in win.lbl_review.text()
        win.btn_review.click()                 # fin de la revue
        assert not win._review_active
        assert win.btn_review.text() == "Revue guidée"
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
