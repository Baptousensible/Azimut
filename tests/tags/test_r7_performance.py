"""Tags R7 : rafraîchissements ciblés, index existant, déduplication des tags en attente."""
from __future__ import annotations

import os

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from pathlib import Path

from PySide6.QtWidgets import QMessageBox

from azimut.core import binaries
from azimut.core.binaries import BinaryInfo
from azimut.modules.tags import MODULE
from azimut.modules.tags import engine as eng
from azimut.modules.tags import window as tw
from azimut.modules.tags.engine import FileTags, TagChange, TagEntry
from azimut.modules.tags.window import TagsWindow


def _window(monkeypatch):
    path = Path("/usr/bin/exiftool")
    monkeypatch.setattr(binaries, "resolve",
                        lambda name, prefs=None: BinaryInfo(name, path, "system", "12.0"))
    monkeypatch.setattr(binaries, "require", lambda name, prefs=None: path)
    return TagsWindow(MODULE)


def _select_all(w, files, qapp):
    w._files = files
    w._index = {eng.path_key(ft.path): i for i, ft in enumerate(files)}
    w._files_table.data_model.set_rows([{} for _ in files])
    w._files_table.selectAll()
    qapp.processEvents()


def test_preset_refresh_builds_targets_once(tmp_path, qapp, monkeypatch):
    w = _window(monkeypatch)
    try:
        files = [FileTags(tmp_path / f"f{i}.jpg", entries=[TagEntry("XMP-dc", "Title", "x")])
                 for i in range(5000)]
        _select_all(w, files, qapp)
        calls = {"refusal": 0}

        def refusal(path):
            calls["refusal"] += 1
            return None

        monkeypatch.setattr(eng, "write_refusal", refusal)
        w._refresh_preset_actions()
        assert calls["refusal"] == len(files)
        assert w._preset_btns[2].isEnabled() and w._preset_btns[3].isEnabled()
    finally:
        w.close()


def test_preset_refresh_matching_pending_uses_cached_target_keys(tmp_path, qapp, monkeypatch):
    w = _window(monkeypatch)
    try:
        files = [FileTags(tmp_path / f"f{i}.jpg", entries=[TagEntry("XMP-dc", "Title", "x")])
                 for i in range(5000)]
        _select_all(w, files, qapp)
        w._pending = [TagChange("set", "XMP-dc:Title", "y")]
        w._pending_targets = tuple(ft.path for ft in files)
        calls = {"refusal": 0, "key": 0}
        real_key = eng.path_key

        def refusal(path):
            calls["refusal"] += 1
            return None

        def counting_key(path, **kwargs):
            calls["key"] += 1
            return real_key(path, **kwargs)

        monkeypatch.setattr(eng, "write_refusal", refusal)
        monkeypatch.setattr(eng, "path_key", counting_key)
        w._refresh_preset_actions()
        assert calls["refusal"] == len(files)
        assert calls["key"] <= len(files)
        assert w._preset_btns[2].isEnabled()
    finally:
        w.close()


def test_refresh_run_state_uses_existing_index_and_stops_at_first_writable(tmp_path, qapp, monkeypatch):
    w = _window(monkeypatch)
    try:
        files = [FileTags(tmp_path / f"f{i}.jpg", entries=[TagEntry("XMP-dc", "Title", "x")])
                 for i in range(5000)]
        w._files = files
        w._index = {eng.path_key(ft.path): i for i, ft in enumerate(files)}
        w._pending = [TagChange("set", "XMP-dc:Title", "y")]
        w._pending_targets = (files[0].path,)
        calls = {"refusal": 0, "key": 0}
        real_key = eng.path_key

        def refusal(path):
            calls["refusal"] += 1
            return None

        def counting_key(path, **kwargs):
            calls["key"] += 1
            return real_key(path, **kwargs)

        monkeypatch.setattr(eng, "write_refusal", refusal)
        monkeypatch.setattr(eng, "path_key", counting_key)
        w._refresh_run_state()
        assert w.run_button.isEnabled()
        assert calls["key"] <= 1
        assert calls["refusal"] <= 1

        w._pending = []
        w._pending_targets = ()
        calls.update(key=0, refusal=0)
        w._refresh_run_state()
        assert not w.run_button.isEnabled()
        assert calls == {"refusal": 0, "key": 0}
    finally:
        w.close()


def test_render_meta_deduplicates_pending_tags(tmp_path, qapp, monkeypatch):
    w = _window(monkeypatch)
    try:
        entries = [TagEntry("XMP-dc", "Title", f"v{i}") for i in range(200)]
        w._files = [FileTags(tmp_path / "a.jpg", entries=entries)]
        w._index = {eng.path_key(w._files[0].path): 0}
        w._current_index = 0
        w._pending = [TagChange("set", "XMP-dc:Title", "nouveau") for _ in range(2000)]
        calls = {"matches": 0}
        real = eng.entry_matches

        def counting(entry, tag):
            calls["matches"] += 1
            return real(entry, tag)

        monkeypatch.setattr(eng, "entry_matches", counting)
        w._render_meta()
        assert calls["matches"] <= len(entries)
        rows = w._meta.data_model.rows()
        assert len(rows) == len(entries)
        assert all(row["state"] == "En attente" for row in rows)
    finally:
        w.close()


def test_write_and_undo_failed_callbacks_are_connected(tmp_path, qapp, monkeypatch):
    w = _window(monkeypatch)
    try:
        a = tmp_path / "a.jpg"
        w._files = [FileTags(a)]
        w._index = {eng.path_key(a): 0}
        w._pending = [TagChange("set", "XMP-dc:Title", "x")]
        w._pending_targets = (a,)
        monkeypatch.setattr(eng, "write_refusal", lambda path: None)
        w._ensure_exiftool = lambda: Path("/usr/bin/exiftool")
        monkeypatch.setattr(tw, "plain_message",
                            lambda *args, **kwargs: QMessageBox.StandardButton.Yes)
        started = []
        monkeypatch.setattr(w, "run_worker", lambda worker, **kwargs: started.append(kwargs))
        w.on_run()
        assert started and callable(started[0].get("on_failed"))

        started.clear()
        monkeypatch.setattr(eng, "next_undo_batch",
                            lambda *args: ("20260101-000000-000001",
                                           {"timestamp": "2026-01-01T00:00:00", "files": [{}]}))
        monkeypatch.setattr(w, "_refresh_undo_button", lambda: None)
        w._undo_last()
        assert started and callable(started[0].get("on_failed"))
        started[0]["on_failed"]("échec")
        assert w._undo_key is None
    finally:
        w.close()
