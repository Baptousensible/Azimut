"""Rename : la reconstruction du tableau garde sélection, aperçu et défilement ; préférences différées."""
from __future__ import annotations

import os

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from datetime import datetime
from pathlib import Path

from azimut.core.prefs import Preferences
from azimut.modules.rename import MODULE
from azimut.modules.rename import engine as eng
from azimut.modules.rename.window import RenameWindow


def _row(path: Path, date: datetime | None = datetime(2008, 6, 15, 14, 30, 0)):
    r = eng.make_row(path, date)
    r.checked = date is not None
    return r


def _populate(w: RenameWindow, tmp_path: Path, names: list[str]) -> list[eng.RenameRow]:
    rows = []
    for name in names:
        (tmp_path / name).write_bytes(b"x")
        rows.append(_row(tmp_path / name))
    w._rows, w._entries, w._base_dir = rows, eng.folder_entries(rows), tmp_path
    w._recompute()
    return rows


def test_render_preserves_selection_preview_and_scroll(tmp_path, qapp, monkeypatch):
    from azimut.modules.rename import window as rename_window
    from azimut.ui.controls import HoldConfirmButton
    monkeypatch.setattr(rename_window, "plain_message", lambda *_args, **_kwargs: None)
    w = RenameWindow(MODULE)
    try:
        assert isinstance(w._undo_btn, HoldConfirmButton)
        assert "Maintenez" in w._undo_btn.toolTip()
        from azimut.ui import icons
        assert icons.icon_name(w._undo_btn.icon()) == "arrow-left"
        hits: list[bool] = []
        w._undo_btn.setEnabled(True)
        w._undo_btn.clicked.connect(lambda _checked=False: hits.append(True))
        w._undo_btn._hold_ms = 120
        w.resize(300, 700)                                   # fenêtre étroite : le tableau défile aussi horizontalement
        w.show()
        qapp.processEvents()
        from PySide6.QtCore import Qt
        from PySide6.QtTest import QTest
        centre = w._undo_btn.rect().center()
        QTest.mouseClick(w._undo_btn, Qt.MouseButton.LeftButton, pos=centre)
        QTest.qWait(40)
        qapp.processEvents()
        assert hits == []
        QTest.mousePress(w._undo_btn, Qt.MouseButton.LeftButton, pos=centre)
        QTest.qWait(260)
        QTest.mouseRelease(w._undo_btn, Qt.MouseButton.LeftButton, pos=centre)
        qapp.processEvents()
        assert hits == [True]
        rows = _populate(w, tmp_path, [f"photo_{i:03d}.jpg" for i in range(60)])
        w.cmb_filter.setCurrentIndex(1)                      # « Tout »
        qapp.processEvents()

        calls: list[Path | None] = []
        original_set = w.preview.set_path

        def spy_set(path):
            calls.append(Path(path) if path is not None else None)
            return original_set(path)

        monkeypatch.setattr(w.preview, "set_path", spy_set)
        w.table.selectRow(10)
        w.table.verticalScrollBar().setValue(w.table.verticalScrollBar().maximum() // 2)
        scroll = w.table.verticalScrollBar().value()
        w.table.horizontalScrollBar().setValue(w.table.horizontalScrollBar().maximum() // 2)
        hscroll = w.table.horizontalScrollBar().value()
        assert scroll > 0 and hscroll > 0
        calls.clear()

        # Décocher une autre ligne reconstruit le modèle sans toucher au fichier affiché.
        w._set_checked([0], False)
        assert w.table.selected_rows() == [10]
        assert calls == []                                   # aperçu non rechargé
        assert w.table.verticalScrollBar().value() == scroll
        assert w.table.horizontalScrollBar().value() == hscroll
        assert w.lbl_info.text().startswith("Avant : photo_010.jpg")

        # Changer une option recalcule tous les noms : même sélection, même aperçu, même position.
        w.chk_type.setChecked(False)
        assert w.table.selected_rows() == [10]
        assert calls == []
        assert w.table.verticalScrollBar().value() == scroll
        assert w.table.horizontalScrollBar().value() == hscroll
        assert rows[10].new_name == "photo_010_2008-06-15_14-30-00.jpg"

        # Choisir un autre fichier recharge l'aperçu une seule fois.
        w.table.selectRow(11)
        qapp.processEvents()
        assert calls == [rows[11].path]
    finally:
        w.close()


def test_filter_hiding_selected_file_clears_preview_and_works_again(tmp_path, qapp):
    w = RenameWindow(MODULE)
    try:
        rows = _populate(w, tmp_path, ["a.jpg", "b.jpg", "c.jpg"])
        w.cmb_filter.setCurrentIndex(0)                      # « À renommer »
        w.table.selectRow(0)
        assert w._selected() == [rows[0]]
        assert w._preview_path == rows[0].path

        # La ligne décochée sort du filtre : sélection et aperçu sont abandonnés proprement.
        w._set_checked([0], False)
        assert w.table.selected_rows() == []
        assert w._selected() == []
        assert w._preview_path is None
        assert w.lbl_info.text() == ""

        # Elle réapparaît avec « Tout », sans erreur ni sélection fantôme.
        w.cmb_filter.setCurrentIndex(1)
        assert w.table.data_model.rowCount() == 3
        assert w._selected() == []
        w.table.selectRow(0)
        assert w._selected() == [rows[0]]
    finally:
        w.close()


def test_clearing_and_new_rows_do_not_keep_stale_selection(tmp_path, qapp):
    w = RenameWindow(MODULE)
    try:
        _populate(w, tmp_path, ["a.jpg", "b.jpg"])
        w.cmb_filter.setCurrentIndex(1)
        w.table.selectRow(0)
        # Nouvelles lignes (nouvelle analyse) : aucune sélection ne doit être réappliquée par index.
        w._rows = [_row(tmp_path / "a.jpg", datetime(2011, 1, 1))]
        w._visible = []
        w._recompute()
        assert w.table.selected_rows() == []
        w.table.selectRow(0)
        w._rows = []
        w._visible = []
        w._recompute()
        assert w.table.selected_rows() == [] and w._preview_path is None
    finally:
        w.close()


def test_prefs_writes_are_debounced_and_flushed_on_close(tmp_path, qapp):
    w = RenameWindow(MODULE)
    w.show()
    qapp.processEvents()
    w.edit_template.setText("{date}_{prefix}")
    w.edit_template.setText("{date}_{type}_{prefix}")
    pattern = "%d-%m-%Y"                           # différent du format par défaut
    w.edit_date_format.setText(pattern)
    # Valeur visible tout de suite pour le calcul, mais pas encore écrite sur le disque.
    assert w._options().date_pattern == pattern
    assert "modules.rename.date_pattern" not in Preferences.instance()._load()
    assert w._prefs_timer.isActive()
    # Une fermeture rapprochée enregistre ce qui attend sans attendre le minuteur.
    w.close()
    assert not w._prefs_timer.isActive()
    reloaded = Preferences.instance()._load()
    assert reloaded["modules.rename.date_pattern"] == pattern
    assert reloaded["modules.rename.template"] == "{date}_{type}_{prefix}"


def test_prefs_timer_flushes_once_after_delay(tmp_path, qapp):
    from PySide6.QtTest import QTest

    w = RenameWindow(MODULE)
    try:
        w.edit_template.setText("a")
        w.edit_template.setText("b")
        w.edit_template.setText("c")
        assert w._prefs_timer.isActive()
        QTest.qWait(400)
        assert not w._prefs_timer.isActive()
        assert w.prefs.get("template") == "c"
    finally:
        w.close()
