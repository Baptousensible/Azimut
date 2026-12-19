"""Annulation Takeout : verrouillage des racines analysées avant toute restauration."""
from __future__ import annotations

import os

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from pathlib import Path

import pytest

from azimut.core.fsutil import folder_lock
from azimut.core.storage import LocalJsonStorage, get_storage, set_storage
from azimut.modules.tags import engine as tags
from azimut.modules.takeout import engine as eng
from azimut.modules.takeout import workers as tw


@pytest.fixture
def store(tmp_path):
    previous = get_storage()
    backend = LocalJsonStorage(tmp_path / "storage")
    set_storage(backend)
    try:
        yield backend
    finally:
        set_storage(previous)


def _run(worker):
    from PySide6.QtCore import QCoreApplication

    app = QCoreApplication.instance() or QCoreApplication([])
    out: dict = {}
    worker.completed.connect(lambda r: (out.setdefault("r", r), app.quit()))
    worker.failed.connect(lambda m: (out.setdefault("err", m), app.quit()))
    worker.start()
    app.exec()
    worker.wait()
    assert "err" not in out, out.get("err")
    return out["r"]


def test_takeout_undo_locks_recorded_roots_before_restoring(tmp_path, store, qapp, monkeypatch):
    """Le verrou porte sur les racines enregistrées ; sous verrou étranger, rien n'est restauré.

    Régression : ``TakeoutUndoWorker`` appelait ``takeout.engine.load_undo_record`` (inexistant) ;
    l'erreur avalée laissait ``roots`` vide, donc l'annulation s'exécutait sans verrou.
    """
    root = tmp_path / "photos"
    root.mkdir()
    media = root / "a.jpg"
    media.write_bytes(b"x")
    key = tags.new_undo_key()
    store.save(eng.UNDO_COLLECTION, key,
               {"files": [{"path": str(media), "index": 0}], "roots": [str(root)], "complete": True})
    delegated: list[bool] = []
    monkeypatch.setattr(tw.UndoWorker, "do_work",
                        lambda self: delegated.append(True) or {
                            "restored": [], "failed": 0, "failed_paths": [], "remaining": 0})

    with folder_lock(root):
        blocked = _run(tw.TakeoutUndoWorker(Path("/nonexistent/exiftool"), key))
    assert delegated == []                       # aucune restauration sous un verrou étranger
    assert blocked == {"restored": [], "failed": 1, "failed_paths": [str(media)], "remaining": 1}
    assert media.read_bytes() == b"x"

    # Verrou libéré : la restauration reprend son cours normal.
    allowed = _run(tw.TakeoutUndoWorker(Path("/nonexistent/exiftool"), key))
    assert delegated == [True] and allowed["failed"] == 0


def test_takeout_undo_accepts_legacy_record_without_roots(tmp_path, store, qapp, monkeypatch):
    """Ancien enregistrement sans « roots » : ancêtre commun des fichiers, puis verrouillage."""
    root = tmp_path / "photos"
    album = root / "Album"
    album.mkdir(parents=True)
    media = album / "a.jpg"
    media.write_bytes(b"x")
    key = tags.new_undo_key()
    store.save(eng.UNDO_COLLECTION, key,
               {"files": [{"path": str(media), "index": 0}], "complete": True})
    delegated: list[bool] = []
    monkeypatch.setattr(tw.UndoWorker, "do_work",
                        lambda self: delegated.append(True) or {
                            "restored": [], "failed": 0, "failed_paths": [], "remaining": 0})

    with folder_lock(album):
        blocked = _run(tw.TakeoutUndoWorker(Path("/nonexistent/exiftool"), key))
    assert delegated == [] and blocked["failed"] == 1 and blocked["failed_paths"] == [str(media)]

    allowed = _run(tw.TakeoutUndoWorker(Path("/nonexistent/exiftool"), key))
    assert delegated == [True] and allowed["failed"] == 0


def test_takeout_undo_multi_root_refusal_releases_the_first_lock(tmp_path, store, qapp, monkeypatch):
    """Lot multi-racines : la 2e racine verrouillée bloque tout, et la 1re est bien relâchée ensuite."""
    root_a = tmp_path / "a"
    root_b = tmp_path / "b"
    root_a.mkdir()
    root_b.mkdir()
    media = root_a / "photo.jpg"
    media.write_bytes(b"x")
    key = tags.new_undo_key()
    store.save(eng.UNDO_COLLECTION, key,
               {"files": [{"path": str(media), "index": 0}],
                "roots": [str(root_a), str(root_b)], "complete": True})
    delegated: list[bool] = []
    monkeypatch.setattr(tw.UndoWorker, "do_work",
                        lambda self: delegated.append(True) or {
                            "restored": [], "failed": 0, "failed_paths": [], "remaining": 0})

    with folder_lock(root_b):
        blocked = _run(tw.TakeoutUndoWorker(Path("/nonexistent/exiftool"), key))
    assert delegated == [] and blocked["failed"] == 1 and blocked["failed_paths"] == [str(media)]

    # Le verrou de root_a, pris avant l'échec sur root_b, ne doit pas rester détenu.
    allowed = _run(tw.TakeoutUndoWorker(Path("/nonexistent/exiftool"), key))
    assert delegated == [True] and allowed["failed"] == 0


def test_takeout_undo_lock_refusal_counts_malformed_entries(tmp_path, store, qapp, monkeypatch):
    """Même décompte que UndoWorker : entrées non dictionnaires comptées en échec."""
    root = tmp_path / "photos"
    root.mkdir()
    media = root / "a.jpg"
    media.write_bytes(b"x")
    key = tags.new_undo_key()
    store.save(eng.UNDO_COLLECTION, key,
               {"files": [{"path": str(media)}, "entrée invalide"],
                "roots": [str(root)], "complete": True})
    monkeypatch.setattr(tw.UndoWorker, "do_work", lambda self: pytest.fail("doit être bloqué"))

    with folder_lock(root):
        blocked = _run(tw.TakeoutUndoWorker(Path("/nonexistent/exiftool"), key))
    assert blocked == {"restored": [], "failed": 2, "failed_paths": [str(media)], "remaining": 1}


def test_takeout_undo_missing_record_reports_error_without_locking(tmp_path, store, qapp):
    """Clé inconnue : UndoWorker rend son résultat d'erreur habituel, sans exception."""
    result = _run(tw.TakeoutUndoWorker(Path("/nonexistent/exiftool"), "cle-absente"))
    assert result == {"restored": [], "failed": 0, "failed_paths": [], "remaining": 0}


def test_takeout_window_lists_and_undoes_orphan_parts(tmp_path, store, qapp, monkeypatch):
    """Un lot Takeout sans document principal reste visible et annulable par sa clé de partie."""
    from azimut.modules.takeout import window as win
    from azimut.modules.takeout.window import TakeoutWindow

    key = "20260102-030405-000001"
    item = {"path": str(tmp_path / "a.jpg"), "index": 1, "before": {"XMP-dc:Title": "A"}}
    store.save(tags.undo_parts_collection(eng.UNDO_COLLECTION), tags.undo_part_key(key, 1),
               {"file": item})
    monkeypatch.setattr(win.binaries, "require", lambda _name: Path("/usr/bin/exiftool"))
    w = TakeoutWindow()
    try:
        assert w._undo_btn.isEnabled()
        started: list[object] = []
        monkeypatch.setattr(w, "run_worker", lambda worker, **kwargs: started.append(worker))
        monkeypatch.setattr(w, "_confirm", lambda *args, **kwargs: True)
        w._undo_last()
        assert started and started[0]._key == key
    finally:
        w.close()
