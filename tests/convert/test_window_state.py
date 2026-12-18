"""Convert : sélection, états et préférences conservés à travers les rendus de la file."""
from __future__ import annotations

import os

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from pathlib import Path

import pytest
from PySide6.QtCore import QItemSelectionModel, Qt
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QMessageBox

from azimut.modules.convert import engine as eng
from azimut.modules.convert.engine import (
    STATE_CANCELLED, STATE_DONE, STATE_ERROR, STATE_PENDING, STATE_RUNNING, SourceItem, path_key,
)
from azimut.modules.convert.window import STATE_TEXT, ConvertWindow


@pytest.fixture
def window(qapp):
    w = ConvertWindow()
    w._probe_timer.stop()
    yield w
    w.close()
    w.deleteLater()
    qapp.processEvents()


def _items(tmp_path: Path, count: int = 6, *, mixed: bool = False) -> list[SourceItem]:
    items: list[SourceItem] = []
    for i in range(count):
        kind = "image" if (not mixed or i % 2 == 0) else "video"
        suffix = ".jpg" if kind == "image" else ".mp4"
        path = tmp_path / f"f{i:02d}{suffix}"
        path.write_bytes(b"x")
        items.append(SourceItem(path, None, kind, 1))
    return items


def _set_items(win: ConvertWindow, items: list[SourceItem]) -> None:
    win._items = list(items)
    win._keys = {path_key(it.path) for it in items}
    win._render_queue()


def _select(win: ConvertWindow, rows: list[int]) -> None:
    selection = win.table.selectionModel()
    model = win.table.model()
    selection.clearSelection()
    for row in rows:
        selection.select(model.index(row, 0),
                         QItemSelectionModel.SelectionFlag.Select
                         | QItemSelectionModel.SelectionFlag.Rows)
    if rows:
        selection.setCurrentIndex(model.index(rows[-1], 0),
                                  QItemSelectionModel.SelectionFlag.NoUpdate)
    else:
        selection.clearCurrentIndex()


# ── Sélection, ligne courante, défilement ────────────────────────────────────
def test_render_queue_preserves_selection_current_row_and_scroll(window, tmp_path, qapp):
    items = _items(tmp_path, 40, mixed=True)
    _set_items(window, items)
    window.resize(900, 360)
    window.show()
    qapp.processEvents()
    _select(window, [2, 4])
    bar = window.table.verticalScrollBar()
    assert bar.maximum() > 20
    bar.setValue(18)
    current_key = window._current_key
    assert current_key == path_key(items[4].path)
    assert window.table.selected_rows() == [2, 4]

    window._render_queue()

    assert window.table.selected_rows() == [2, 4]
    assert window._current_key == current_key
    assert bar.value() == 18


def test_filter_hiding_selected_rows_does_not_select_another_row(window, tmp_path):
    items = _items(tmp_path, 6, mixed=True)          # 0, 2, 4 images ; 1, 3, 5 vidéos
    _set_items(window, items)
    _select(window, [0, 2])

    window.cmb_filter.setCurrentIndex(2)             # Vidéos : les images sont masquées
    assert window.table.model().rowCount() == 3
    assert window.table.selected_rows() == []
    assert window._selection_keys == [path_key(items[0].path), path_key(items[2].path)]

    window.cmb_filter.setCurrentIndex(0)             # Tous : la sélection revient sur les mêmes fichiers
    assert window.table.selected_rows() == [0, 2]


def test_selection_survives_item_added_after_render(window, tmp_path):
    items = _items(tmp_path, 3)
    _set_items(window, items)
    _select(window, [1])
    extra = tmp_path / "extra.jpg"
    extra.write_bytes(b"x")
    window._on_scanned([SourceItem(extra, None, "image", 1)])
    assert window.table.selected_rows() == [1]
    assert window._selected_visible_keys() == [path_key(items[1].path)]


# ── États terminé / erreur / progression ─────────────────────────────────────
def test_states_and_progress_survive_setting_and_filter_changes(window, tmp_path):
    items = _items(tmp_path, 4, mixed=True)
    _set_items(window, items)
    window._on_job_updated(0, {"state": STATE_DONE, "progress": 100})
    window._on_job_updated(1, {"state": STATE_ERROR, "progress": None})

    window._render_queue()
    rows = window.table.data_model.rows()
    assert rows[0]["state"] == STATE_TEXT[STATE_DONE] and rows[0]["progress"] == "100 %"
    assert rows[1]["state"] == STATE_TEXT[STATE_ERROR] and rows[1]["progress"] == ""

    window.codec_tree.choose("image", "image_webp")  # change un réglage : la file est reconstruite
    rows = window.table.data_model.rows()
    assert rows[0]["state"] == STATE_TEXT[STATE_DONE]
    assert rows[1]["state"] == STATE_TEXT[STATE_ERROR]

    window.cmb_filter.setCurrentIndex(2)             # Vidéos : les images masquées
    assert window.table.model().rowCount() == 2
    window.cmb_filter.setCurrentIndex(0)
    rows = window.table.data_model.rows()
    assert rows[0]["state"] == STATE_TEXT[STATE_DONE] and rows[0]["progress"] == "100 %"
    assert rows[1]["state"] == STATE_TEXT[STATE_ERROR]


def test_updates_on_hidden_rows_are_kept_for_later_renders(window, tmp_path):
    items = _items(tmp_path, 4, mixed=True)
    _set_items(window, items)
    window.cmb_filter.setCurrentIndex(2)             # seules les vidéos sont visibles
    assert 0 not in {window._visible[i] for i in range(window.table.model().rowCount())}

    window._on_job_updated(0, {"state": STATE_DONE, "progress": 42})
    assert window._row_states[path_key(items[0].path)] == STATE_DONE
    assert window._row_progress[path_key(items[0].path)] == 42

    window.cmb_filter.setCurrentIndex(0)
    row = window.table.data_model.rows()[0]
    assert row["state"] == STATE_TEXT[STATE_DONE] and row["progress"] == "42 %"


def test_cancel_and_end_of_batch_leave_no_running_state(window, tmp_path):
    items = _items(tmp_path, 3)
    _set_items(window, items)
    window._on_job_updated(0, {"state": STATE_RUNNING, "progress": 30})
    window._on_job_updated(1, {"state": STATE_RUNNING, "progress": 70})

    window._on_cancelled()

    rows = window.table.data_model.rows()
    assert rows[0]["state"] == STATE_TEXT[STATE_CANCELLED] and rows[0]["progress"] == ""
    assert rows[1]["state"] == STATE_TEXT[STATE_CANCELLED] and rows[1]["progress"] == ""
    window._render_queue()
    rows = window.table.data_model.rows()
    assert rows[0]["state"] == STATE_TEXT[STATE_CANCELLED]
    assert STATE_RUNNING not in window._row_states.values()


def test_new_run_resets_states_from_the_previous_batch(window, tmp_path, monkeypatch):
    items = _items(tmp_path, 2)
    _set_items(window, items)
    window._on_job_updated(0, {"state": STATE_ERROR, "progress": None})
    window._on_job_updated(1, {"state": STATE_DONE, "progress": 100})
    window._out_dir = str(tmp_path)
    window._ffmpeg, window._ffprobe = Path("ffmpeg"), Path("ffprobe")
    window._bins_ok = True
    window._locate_binaries = lambda log=True: True
    monkeypatch.setattr(eng, "disk_shortfalls", lambda *args, **kwargs: [])
    started: list[object] = []
    monkeypatch.setattr(window, "run_worker", lambda worker, **kwargs: started.append(worker))

    window.on_run()

    assert started
    rows = window.table.data_model.rows()
    assert [r["state"] for r in rows] == [STATE_TEXT[STATE_PENDING]] * 2
    assert [r["progress"] for r in rows] == ["", ""]
    window._after_worker()


def test_removal_and_clear_forget_states_progress_and_selection(window, tmp_path, monkeypatch):
    items = _items(tmp_path, 3)
    _set_items(window, items)
    key0 = path_key(items[0].path)
    window._on_job_updated(0, {"state": STATE_DONE, "progress": 100})
    _select(window, [0])
    window._on_remove()
    assert key0 not in window._row_states
    assert key0 not in window._row_progress
    assert key0 not in window._selection_keys

    window._on_job_updated(0, {"state": STATE_ERROR, "progress": None})
    monkeypatch.setattr(window, "confirm_clear_list", lambda: True)
    window._on_clear()
    assert window._row_states == {} and window._row_progress == {}
    assert window._selection_keys == [] and window._current_key is None


# ── Écritures de préférences groupées ────────────────────────────────────────
def _spy_prefs(window):
    calls: list[dict] = []
    original = window.prefs.update

    def spy(values):
        calls.append(dict(values))
        original(values)

    window.prefs.update = spy
    return calls


def test_quality_slider_writes_preferences_once_after_pause(window):
    calls = _spy_prefs(window)
    row = window.codec_tree.rows("image_avif")["crf"]
    for value in (37, 36, 35, 34):
        row.slider.setValue(row._values.index(value))
    assert calls == []                               # aucun fsync pendant le glissement
    assert window._prefs_timer.isActive()
    assert window._overrides_store()["image_avif"]["crf"] == 34

    window._on_prefs_timer()

    assert len(calls) == 1
    assert calls[0]["advanced"]["image_avif"]["crf"] == 34
    assert window.prefs.get("advanced")["image_avif"]["crf"] == 34


def test_quality_debounce_fires_by_itself(window, qapp):
    calls = _spy_prefs(window)
    row = window.codec_tree.rows("image_avif")["crf"]
    row.slider.setValue(row._values.index(33))
    assert calls == []
    QTest.qWait(600)
    assert len(calls) == 1
    assert "advanced" in calls[0]


def test_performance_controls_are_written_in_one_update(window):
    calls = _spy_prefs(window)
    tree = window.codec_tree
    tree.slider_threads.slider.setValue(4)
    tree.slider_threads.slider.setValue(5)
    tree.chk_low_priority.setChecked(False)
    assert calls == []

    window._flush_pending_prefs()

    assert len(calls) == 1
    batch = calls[0]
    assert batch["threads"] == 5
    assert batch["low_priority"] is False
    assert {"parallel_mode", "parallel_copy", "parallel_image", "parallel_audio", "parallel_video",
            "memory_guard"} <= set(batch)
    assert window.prefs.get("threads") == 5
    assert window.prefs.get("low_priority") is False


def test_pending_preferences_flush_before_run_and_on_close(qapp):
    w = ConvertWindow()
    w._probe_timer.stop()
    calls = _spy_prefs(w)
    try:
        row = w.codec_tree.rows("image_avif")["crf"]
        row.slider.setValue(row._values.index(33))
        assert calls == []
        w.on_run()                                   # file vide : le flush précède le refus
        assert len(calls) == 1 and "advanced" in calls[0]

        row.slider.setValue(row._values.index(32))
        assert len(calls) == 1
        w.close()
        assert len(calls) == 2
        assert calls[1]["advanced"]["image_avif"]["crf"] == 32
    finally:
        w.deleteLater()
        qapp.processEvents()


def test_profile_test_helpers_keep_persisted_values_visible(window):
    calls = _spy_prefs(window)
    row = window.codec_tree.rows("video_webm_av1")["crf"]
    row.slider.setValue(row._values.index(28))
    # La fenêtre lit toujours le réglage en attente, avant même l'écriture disque.
    assert window._profile("video").crf == 28
    assert len(calls) == 1
    assert window.prefs.get("advanced")["video_webm_av1"]["crf"] == 28


# ── Messages dynamiques en texte brut ────────────────────────────────────────
def test_preview_message_is_plain_text_with_hostile_names(window, tmp_path, monkeypatch):
    hostile_name = "a&b.jpg" if os.name == "nt" else "<b>evil.jpg"
    hostile = tmp_path / hostile_name
    hostile.write_bytes(b"x")
    _set_items(window, [SourceItem(hostile, None, "image", 1)])
    window._out_dir = str(tmp_path)
    seen: list[tuple[Qt.TextFormat, str]] = []

    def fake_exec(box):
        seen.append((box.textFormat(), box.text()))
        return int(QMessageBox.StandardButton.Ok)

    monkeypatch.setattr(QMessageBox, "exec", fake_exec)
    window._on_preview()

    assert seen and seen[0][0] == Qt.TextFormat.PlainText
    assert hostile_name in seen[0][1]
