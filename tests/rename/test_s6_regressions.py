"""Régressions de l'audit S6 : Rename (F1, F2, F4, F7, F8, F9)."""
from __future__ import annotations

import os
from datetime import datetime
from pathlib import Path

import pytest

from azimut.modules.rename import engine as eng
from azimut.modules.rename.engine import Options, compute_names, make_row


def run_worker(worker):
    from PySide6.QtCore import QCoreApplication
    app = QCoreApplication.instance() or QCoreApplication([])
    out: dict = {}
    worker.completed.connect(lambda r: (out.setdefault("result", r), app.quit()))
    worker.failed.connect(lambda m: (out.setdefault("error", m), app.quit()))
    worker.cancelled.connect(lambda: (out.setdefault("cancelled", True), app.quit()))
    worker.finished.connect(app.quit)
    worker.start()
    app.exec()
    worker.wait()
    return out


def test_undo_restores_posix_name_with_forbidden_characters(tmp_path, qapp):
    from azimut.core.storage import get_storage
    from azimut.modules.rename import workers as wk

    if os.name != "posix":
        pytest.skip("test POSIX")
    old = tmp_path / "a ?:.jpg"
    new = tmp_path / "b.jpg"
    old.write_bytes(b"A")
    assert eng.filename_problem(old.name) is not None
    result = eng.execute_renames([(0, old, new)])
    assert result[0][0] is True
    assert new.exists() and not old.exists()
    key = f"s6-f1-{tmp_path.name}"
    storage = get_storage()
    record = eng.undo_record([(old, new)], "2026-01-01T00:00:00", after=True)
    storage.save(eng.UNDO_COLLECTION, key, record)
    try:
        plan, skipped = eng.plan_undo(record)
        assert skipped == [] and len(plan) == 1
        out = run_worker(wk.UndoWorker(key))
        assert out.get("result") == (1, 0) and "error" not in out
        assert old.exists() and not new.exists()
        assert storage.load(eng.UNDO_COLLECTION, key) is None
    finally:
        storage.delete(eng.UNDO_COLLECTION, key)


def test_case_change_failure_restores_original_and_leaves_no_temp(tmp_path, monkeypatch):
    old = tmp_path / "Photo.jpg"
    new = tmp_path / "photo.jpg"
    old.write_bytes(b"A")
    if new.exists():
        pytest.skip("système de fichiers insensible à la casse")
    real = eng.move_no_replace

    def failing_second(src, dst):
        if Path(src).name.startswith(eng.TEMP_PREFIX) and Path(dst).name == "photo.jpg":
            raise PermissionError("verrou")
        return real(src, dst)

    monkeypatch.setattr(eng, "move_no_replace", failing_second)
    result = eng.execute_renames([(0, old, new)])
    assert result[0][0] is False
    assert old.exists() and not new.exists()
    assert not [p for p in tmp_path.iterdir() if p.name.startswith(eng.TEMP_PREFIX)]


def test_cancel_after_first_swap_step_leaves_both_names(tmp_path):
    a, b = tmp_path / "a.jpg", tmp_path / "b.jpg"
    a.write_bytes(b"A")
    b.write_bytes(b"B")
    cancelled = {"value": False}

    def progress(done, total, name):
        if done >= 1:
            cancelled["value"] = True

    eng.execute_renames([(0, a, b), (1, b, a)],
                        cancel=lambda: cancelled["value"], progress=progress)
    assert a.exists() and b.exists()
    assert a.read_bytes() == b"B" and b.read_bytes() == b"A"
    assert not [p for p in tmp_path.iterdir() if p.name.startswith(eng.RECOVERY_PREFIX)]
    assert not [p for p in tmp_path.iterdir() if p.name.startswith(eng.TEMP_PREFIX)]


def test_plan_undo_ignores_swapped_journal_never_executed(tmp_path):
    a, b = tmp_path / "a.jpg", tmp_path / "b.jpg"
    a.write_bytes(b"AAAA")
    b.write_bytes(b"BBBBBBBB")
    record = eng.undo_record([(a, b), (b, a)], "2026-01-01T00:00:00")
    plan, skipped = eng.plan_undo(record)
    assert plan == [] and len(skipped) == 2


def test_compute_names_keeps_case_twin_immobile_in_taken(tmp_path):
    lower, upper = tmp_path / "photo.jpg", tmp_path / "Photo.jpg"
    lower.write_bytes(b"lower")
    if upper.exists():
        pytest.skip("système de fichiers insensible à la casse : pas deux fichiers jumeaux")
    upper.write_bytes(b"upper")
    row = make_row(upper, datetime(2026, 5, 1, 12, 0, 0))
    row.checked = True
    entries = eng.folder_entries([row])
    assert entries[str(tmp_path)]["photo.jpg"] == 2
    compute_names([row], entries, Options(template="photo", add_type=False))
    assert row.new_name == "photo_2.jpg"
    result = eng.execute_renames([(0, upper, tmp_path / row.new_name)])
    assert result[0][0] is True
    assert lower.read_bytes() == b"lower" and (tmp_path / "photo_2.jpg").read_bytes() == b"upper"


def test_scan_batch_aligns_dates_by_source_file(tmp_path, qapp):
    from azimut.modules.rename import workers as wk

    first, second = tmp_path / "a.jpg", tmp_path / "b.jpg"
    first.write_bytes(b"a")
    second.write_bytes(b"b")
    worker = wk.ScanWorker(tmp_path, False, Path("/usr/bin/exiftool"))
    records = [
        {"SourceFile": str(second), "DateTimeOriginal": "2011:02:03 04:05:06"},
        {"SourceFile": str(first), "DateTimeOriginal": "2010:01:02 03:04:05"},
    ]
    worker._run = lambda lines, timeout: (list(records), False)
    out = worker._read_batch([first, second])
    assert out == [datetime(2010, 1, 2, 3, 4, 5), datetime(2011, 2, 3, 4, 5, 6)]


def test_long_chain_rename_bounds_lexists_calls(tmp_path, monkeypatch):
    count = 1000
    files = []
    for i in range(count):
        path = tmp_path / f"f{i:04d}.jpg"
        path.write_bytes(f"{i}".encode())
        files.append(path)
    pairs = [(i, files[i], tmp_path / f"f{i + 1:04d}.jpg") for i in range(count)]
    calls = {"count": 0}
    real = eng.os.path.lexists

    def counted(path):
        calls["count"] += 1
        return real(path)

    monkeypatch.setattr(eng.os.path, "lexists", counted)
    results = eng.execute_renames(pairs)
    assert all(ok for ok, _ in results.values())
    assert calls["count"] < 10_000
    for i in range(count):
        assert (tmp_path / f"f{i + 1:04d}.jpg").read_bytes() == f"{i}".encode()


def test_cancel_while_file_in_temp_reports_result_and_restores(tmp_path, monkeypatch):
    a, b = tmp_path / "a.jpg", tmp_path / "b.jpg"
    a.write_bytes(b"A")
    b.write_bytes(b"B")
    cancelled = {"value": False}
    real = eng.move_no_replace

    def move_then_cancel(src, dst):
        result = real(src, dst)
        if Path(dst).name.startswith(eng.TEMP_PREFIX):
            cancelled["value"] = True
        return result

    monkeypatch.setattr(eng, "move_no_replace", move_then_cancel)
    results = eng.execute_renames([(0, a, b), (1, b, a)], cancel=lambda: cancelled["value"])
    assert results.get(0) == (False, "annulé")
    assert a.read_bytes() == b"A" and b.read_bytes() == b"B"
    assert not [p for p in tmp_path.iterdir() if p.name.startswith(eng.TEMP_PREFIX)]


def test_occupied_destination_is_refused_before_any_temp_move(tmp_path, monkeypatch):
    a, b = tmp_path / "a.jpg", tmp_path / "b.jpg"
    a.write_bytes(b"A")
    b.write_bytes(b"B")
    real = eng.move_no_replace
    temp_moves = {"count": 0}

    def counted(src, dst):
        if Path(dst).name.startswith(eng.TEMP_PREFIX):
            temp_moves["count"] += 1
        return real(src, dst)

    monkeypatch.setattr(eng, "move_no_replace", counted)
    result = eng.execute_renames([(0, a, b)])
    assert result[0][0] is False and "destination déjà occupée" in result[0][1]
    assert temp_moves["count"] == 0
    assert a.read_bytes() == b"A" and b.read_bytes() == b"B"
    assert sorted(p.name for p in tmp_path.iterdir()) == ["a.jpg", "b.jpg"]


def test_blocked_chain_is_refused_before_any_temp_move(tmp_path):
    """a→b→c avec c occupé hors lot : aucune récupération, aucun nom perdu."""
    a, b, c = tmp_path / "a.jpg", tmp_path / "b.jpg", tmp_path / "c.jpg"
    a.write_bytes(b"A")
    b.write_bytes(b"B")
    c.write_bytes(b"C")
    result = eng.execute_renames([(0, a, b), (1, b, c)])
    assert all(not ok for ok, _ in result.values())
    assert a.read_bytes() == b"A" and b.read_bytes() == b"B" and c.read_bytes() == b"C"
    assert sorted(p.name for p in tmp_path.iterdir()) == ["a.jpg", "b.jpg", "c.jpg"]


def test_undo_retry_uses_actual_recovery_location(tmp_path, qapp, monkeypatch):
    """Après un échec partiel, le journal pointe le vrai emplacement et la relance restaure tout."""
    from azimut.core.storage import LocalJsonStorage, get_storage, set_storage
    from azimut.modules.rename import workers as wk

    previous = get_storage()
    storage = LocalJsonStorage(tmp_path / "storage")
    set_storage(storage)
    try:
        a, b = tmp_path / "a.jpg", tmp_path / "b.jpg"
        a.write_bytes(b"A")
        b.write_bytes(b"B")
        same_mtime = 1_700_000_000_000_000_000
        os.utime(a, ns=(same_mtime, same_mtime))
        os.utime(b, ns=(same_mtime, same_mtime))
        assert all(ok for ok, _ in eng.execute_renames([(0, a, b), (1, b, a)]).values())
        record = eng.undo_record([(a, b), (b, a)], "2026-01-01T00:00:00", after=True)
        key = f"s6-n1-{tmp_path.name}"
        storage.save(eng.UNDO_COLLECTION, key, record)
        real = eng.move_no_replace

        def fail_temp_to_b(src, dst):
            if Path(src).name.startswith(eng.TEMP_PREFIX) and Path(dst).name == "b.jpg":
                raise PermissionError("verrou")
            return real(src, dst)

        monkeypatch.setattr(eng, "move_no_replace", fail_temp_to_b)
        try:
            first = run_worker(wk.UndoWorker(key))
        finally:
            monkeypatch.setattr(eng, "move_no_replace", real)
        assert first.get("result") == (1, 1)
        saved = storage.load(eng.UNDO_COLLECTION, key)
        assert saved is not None and len(saved["pairs"]) == 1
        actual = Path(saved["pairs"][0]["new"])
        assert actual.name.startswith(eng.RECOVERY_PREFIX) and actual.exists()
        assert a.read_bytes() == b"A" and not b.exists()

        second = run_worker(wk.UndoWorker(key))
        assert second.get("result") == (1, 0) and "error" not in second
        assert a.read_bytes() == b"A" and b.read_bytes() == b"B"
        assert not [p for p in tmp_path.iterdir()
                    if p.name.startswith((eng.RECOVERY_PREFIX, eng.TEMP_PREFIX))]
        assert storage.load(eng.UNDO_COLLECTION, key) is None
    finally:
        set_storage(previous)


def test_undo_reloads_record_after_lock_acquisition(tmp_path, qapp, monkeypatch):
    """Un plan d'annulation périmé ne doit pas être exécuté après le verrou."""
    from azimut.core.storage import LocalJsonStorage, get_storage, set_storage
    from azimut.modules.rename import workers as wk

    previous = get_storage()
    storage = LocalJsonStorage(tmp_path / "storage")
    set_storage(storage)
    try:
        old, new = tmp_path / "old.jpg", tmp_path / "new.jpg"
        new.write_bytes(b"N")
        key = f"s6-n3-{tmp_path.name}"
        storage.save(eng.UNDO_COLLECTION, key,
                     eng.undo_record([(old, new)], "2026-01-01T00:00:00"))
        real_lock = wk.folder_lock

        def lock_after_other_undo(folder):
            storage.delete(eng.UNDO_COLLECTION, key)
            return real_lock(folder)

        monkeypatch.setattr(wk, "folder_lock", lock_after_other_undo)
        out = run_worker(wk.UndoWorker(key))
        assert out.get("result") == (0, 0) and "error" not in out
        assert new.read_bytes() == b"N" and not old.exists()
    finally:
        set_storage(previous)


def test_undo_retry_saves_recovery_location_when_nothing_restored(tmp_path, qapp, monkeypatch):
    """Annulation à zéro succès avec fichier déplacé en récupération : le journal suit et la relance restaure."""
    from azimut.core.storage import LocalJsonStorage, get_storage, set_storage
    from azimut.modules.rename import workers as wk

    previous = get_storage()
    storage = LocalJsonStorage(tmp_path / "storage")
    set_storage(storage)
    try:
        a, b, c = tmp_path / "a.jpg", tmp_path / "b.jpg", tmp_path / "c.jpg"
        a.write_bytes(b"A")
        b.write_bytes(b"B")
        assert all(ok for ok, _ in eng.execute_renames([(0, a, b), (1, b, c)]).values())
        record = eng.undo_record([(a, b), (b, c)], "2026-01-01T00:00:00", after=True)
        key = f"s6-n1-zero-{tmp_path.name}"
        storage.save(eng.UNDO_COLLECTION, key, record)
        real = eng.move_no_replace

        def fail_undo_moves(src, dst):
            if Path(src).name == "b.jpg" and Path(dst).name == "a.jpg":
                raise OSError("destination a verrouillée")
            if Path(src).name.startswith(eng.TEMP_PREFIX) and Path(dst).name == "c.jpg":
                raise OSError("retour c verrouillé")
            return real(src, dst)

        monkeypatch.setattr(eng, "move_no_replace", fail_undo_moves)
        try:
            first = run_worker(wk.UndoWorker(key))
        finally:
            monkeypatch.setattr(eng, "move_no_replace", real)
        assert first.get("result") == (0, 2)
        saved = storage.load(eng.UNDO_COLLECTION, key)
        assert saved is not None and len(saved["pairs"]) == 2
        recovered = [Path(e["new"]) for e in saved["pairs"]
                     if Path(e["new"]).name.startswith(eng.RECOVERY_PREFIX)]
        assert len(recovered) == 1 and recovered[0].read_bytes() == b"B"
        assert b.read_bytes() == b"A"

        second = run_worker(wk.UndoWorker(key))
        assert second.get("result") == (2, 0) and "error" not in second
        assert a.read_bytes() == b"A" and b.read_bytes() == b"B"
        assert not recovered[0].exists()
        assert not [p for p in tmp_path.iterdir()
                    if p.name.startswith((eng.RECOVERY_PREFIX, eng.TEMP_PREFIX))]
        assert storage.load(eng.UNDO_COLLECTION, key) is None
    finally:
        set_storage(previous)


def test_plan_undo_recovers_hidden_temp_file(tmp_path):
    old = tmp_path / "a.jpg"
    new = tmp_path / "b.jpg"
    old.write_bytes(b"A")
    record = eng.undo_record([(old, new)], "2026-01-01T00:00:00")
    temp = tmp_path / f"{eng.TEMP_PREFIX}abc.jpg"
    old.rename(temp)
    plan, skipped = eng.plan_undo(record)
    assert skipped == [] and len(plan) == 1
    assert plan[0][1] == temp.resolve() and plan[0][2] == old
    results = eng.execute_renames(plan, restore=True)
    assert results[0][0] is True
    assert old.read_bytes() == b"A"
    assert not [p for p in tmp_path.iterdir() if p.name.startswith(eng.TEMP_PREFIX)]
