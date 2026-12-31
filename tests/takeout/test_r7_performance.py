"""Takeout R7 : chemins résolus une fois, sélection groupée, cache de rendu, annulation."""
from __future__ import annotations

import os

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import json
from pathlib import Path

from azimut.modules.takeout import engine as eng
from azimut.modules.takeout import window as win
from azimut.modules.takeout.window import FILTER_READY, TakeoutWindow


def _items(count: int) -> eng.Analysis:
    return eng.Analysis(items=[
        eng.TakeoutItem(Path(f"/tmp/r7-takeout/f{i:05d}.jpg"), state=eng.STATE_READY)
        for i in range(count)
    ])


def test_on_analyzed_without_removal_never_resolves_path_keys(qapp, monkeypatch):
    w = TakeoutWindow()
    try:
        calls = []
        real = win.path_key

        def counting(path, resolve=False):
            calls.append(Path(path))
            return real(path, resolve=resolve)

        monkeypatch.setattr(win, "path_key", counting)
        w._on_analyzed(_items(1000))
        assert calls == []
        w.cmb_filter.setCurrentIndex(w.cmb_filter.findData(FILTER_READY))
        assert calls == []
    finally:
        w.close()


def test_open_paths_resolves_each_existing_and_new_path_once(tmp_path, qapp, monkeypatch):
    existing = tmp_path / "existing"
    existing.mkdir()
    new_dir = tmp_path / "new"
    new_dir.mkdir()
    media = tmp_path / "a.jpg"
    media.write_bytes(b"x")
    w = TakeoutWindow()
    try:
        w._roots = [existing]
        calls = []
        real = win.path_key

        def counting(path, resolve=False):
            calls.append(Path(path))
            return real(path, resolve=resolve)

        monkeypatch.setattr(win, "path_key", counting)
        captured = []
        monkeypatch.setattr(w, "run_worker", lambda *args, **kwargs: captured.append((args, kwargs)))
        w.open_paths([str(new_dir), str(media)])
        assert captured
        assert len(calls) == len({str(p) for p in calls})
    finally:
        w.close()


def test_restore_view_groups_selection_ranges_in_one_signal(qapp):
    w = TakeoutWindow()
    try:
        w._on_analyzed(_items(5000))
        w.table.selectAll()
        assert len(w.table.selected_rows()) == 5000
        signals = []
        w.table.selectionModel().selectionChanged.connect(lambda *args: signals.append(args))
        w._render()
        assert len(w.table.selected_rows()) == 5000
        assert len(signals) == 1
    finally:
        w.close()


def test_render_reuses_cached_rows_when_filter_changes(tmp_path, qapp, monkeypatch):
    for i in range(3):
        media = tmp_path / f"f{i}.jpg"
        media.write_bytes(b"x")
        (tmp_path / f"f{i}.jpg.json").write_text(
            json.dumps({"photoTakenTime": {"timestamp": "1600000000"}}), encoding="utf-8")
    w = TakeoutWindow()
    try:
        w._roots = [tmp_path]
        w._items = eng.analyze(tmp_path).items
        w._render()
        summary = w.lbl_summary.text()

        def forbidden(*args, **kwargs):
            raise AssertionError("eng.describe ne doit pas être rappelé sans changement")

        monkeypatch.setattr(eng, "describe", forbidden)
        w.cmb_filter.setCurrentIndex(w.cmb_filter.findData(FILTER_READY))
        assert w.lbl_summary.text() == summary
    finally:
        w.close()


def test_takeout_undo_cancel_and_failure_callbacks_reanalyze(tmp_path, qapp, monkeypatch):
    from PySide6.QtTest import QTest

    w = TakeoutWindow()
    try:
        w._roots = [tmp_path]
        started = []
        monkeypatch.setattr(w, "run_worker", lambda worker, **kwargs: started.append(kwargs))
        monkeypatch.setattr(w, "_ensure_exiftool", lambda quiet=False: Path("/usr/bin/exiftool"))
        monkeypatch.setattr(win.tags, "next_undo_batch", lambda *args: (
            "20260101-000000-000001", {"timestamp": "2026-01-01T00:00:00", "files": [{}]}))
        monkeypatch.setattr(w, "_confirm", lambda *args, **kwargs: True)
        reanalyzed = []
        monkeypatch.setattr(w, "_reanalyze", lambda: reanalyzed.append(True))
        monkeypatch.setattr(w, "_refresh_undo_button", lambda: None)
        w._undo_last()
        assert started and callable(started[0].get("on_cancelled"))
        assert callable(started[0].get("on_failed"))
        started[0]["on_cancelled"]()
        assert w._undo_key is None
        QTest.qWait(20)
        assert reanalyzed

        started.clear()
        w._undo_last()
        assert started and callable(started[0].get("on_failed"))
        started[0]["on_failed"]("échec")
        assert w._undo_key is None
        QTest.qWait(20)
        assert len(reanalyzed) >= 2
    finally:
        w.close()
