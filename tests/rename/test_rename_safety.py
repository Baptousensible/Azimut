"""Rename : correctifs de fiabilité, de sécurité et de performance (import, noms, annulation, verrous)."""
from __future__ import annotations

import os

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from datetime import datetime
from pathlib import Path

from azimut.modules.rename import engine as eng
from azimut.modules.rename.engine import Options

D = datetime(2008, 6, 15, 14, 30, 0)


def row(path: Path, date: datetime | None = D, prefix: str | None = None, checked: bool = True):
    r = eng.make_row(path, date)
    if prefix is not None:
        r.prefix = prefix
    r.checked = checked and date is not None
    return r


def run_worker(worker):
    """Exécute un worker et renvoie le dictionnaire des signaux reçus (completed/cancelled/failed)."""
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


# ── Inventaire et portée de l'import ──────────────────────────────────────────
def test_list_files_skips_hidden_files_and_hidden_dirs(tmp_path):
    (tmp_path / "visible.jpg").write_bytes(b"x")
    (tmp_path / ".hidden.jpg").write_bytes(b"x")
    (tmp_path / ".cache").mkdir()
    (tmp_path / ".cache" / "inside.jpg").write_bytes(b"x")
    sub = tmp_path / "sub"
    sub.mkdir()
    (sub / "ok.png").write_bytes(b"x")
    (sub / ".secret.mp4").write_bytes(b"x")
    inv = eng.list_files(tmp_path, recursive=True)
    assert [p.name for p in inv.files] == ["ok.png", "visible.jpg"]
    assert inv.missing == [] and inv.unreadable == []


def test_list_paths_selects_only_requested_files_and_dedups(tmp_path):
    a, b = tmp_path / "a.jpg", tmp_path / "b.jpg"
    a.write_bytes(b"x")
    b.write_bytes(b"x")
    txt = tmp_path / "c.txt"
    txt.write_bytes(b"x")
    sub = tmp_path / "sub"
    sub.mkdir()
    d = sub / "d.png"
    d.write_bytes(b"x")
    (sub / ".hidden.jpg").write_bytes(b"x")
    other = tmp_path / "other"
    other.mkdir()
    e = other / "e.mov"
    e.write_bytes(b"x")
    missing = tmp_path / "missing.jpg"
    inv = eng.list_paths([a, a, b, txt, sub, tmp_path, other, missing], recursive=True)
    assert inv.files == sorted([a, b, d, e])
    assert inv.ignored == {".txt": 1}
    assert inv.missing == [missing]
    assert eng.common_base([a, b]) == tmp_path
    assert eng.common_base([sub, other]) == tmp_path
    # Un fichier caché ou un lien choisi explicitement garde le même sort qu'un dossier choisi :
    # un caché explicite est admis, un lien symbolique est ignoré (le moteur ne renomme pas les liens).
    hidden = tmp_path / ".choisi.jpg"
    hidden.write_bytes(b"x")
    link = tmp_path / "lien.jpg"
    link.symlink_to(a)
    inv2 = eng.list_paths([tmp_path, hidden, link], recursive=True)
    assert hidden in inv2.files and link not in inv2.files and a in inv2.files
    # Un sous-dossier caché choisi avec son parent n'est pas éliminé par le dédoublonnage.
    cache = tmp_path / ".cache"
    cache.mkdir()
    inside = cache / "inside.jpg"
    inside.write_bytes(b"x")
    inv3 = eng.list_paths([tmp_path, cache], recursive=True)
    assert inside in inv3.files


def test_scan_worker_paths_limits_scan_to_selected_file(tmp_path, qapp):
    from azimut.modules.rename.workers import ScanWorker
    a, b = tmp_path / "a.jpg", tmp_path / "b.jpg"
    a.write_bytes(b"x")
    b.write_bytes(b"x")
    result = ScanWorker(tmp_path, True, None, paths=[a]).do_work()
    assert [r.old_name for r in result.rows] == ["a.jpg"]
    assert result.base_dir == tmp_path


def test_scan_worker_isolates_unusable_filename_from_batch(tmp_path, qapp, monkeypatch):
    from azimut.modules.rename.workers import ScanWorker
    good = tmp_path / "ok.jpg"
    good.write_bytes(b"x")
    bad = tmp_path / "a\nb.jpg"              # nom invalide même sans fichier créé (Windows)
    worker = ScanWorker(tmp_path, False, Path("/fake/exiftool"))
    calls: list[tuple[list[str], float]] = []

    def fake_run(lines, timeout):
        calls.append((list(lines), timeout))
        return [{"DateTimeOriginal": "2008:06:15 14:30:00"} for _ in lines], True

    monkeypatch.setattr(worker, "_run", fake_run)
    dates = worker._read_batch([good, bad])
    assert dates == [D, None]
    assert len(calls) == 1 and calls[0][0] == [str(good)]      # le nom à retour à la ligne n'est pas transmis


def test_scan_worker_handles_argfile_failure_without_raising(tmp_path, qapp, monkeypatch):
    from azimut.modules.rename import workers as wk
    worker = wk.ScanWorker(tmp_path, False, Path("/fake/exiftool"))
    logs: list[tuple[str, str]] = []
    worker.log.connect(lambda level, text: logs.append((level, text)))

    def broken_argfile(_lines):
        raise ValueError("Fichier d'arguments ExifTool : séparateur de ligne interdit.")

    monkeypatch.setattr(wk.tags, "write_argfile", broken_argfile)
    assert worker._run(["/tmp/a.jpg"], 10.0) == (None, False)
    assert any(level == "WARN" for level, _text in logs)


def test_scan_worker_does_not_retry_file_by_file_after_a_global_failure(tmp_path, qapp, monkeypatch):
    from azimut.modules.rename.workers import ScanWorker
    a, b = tmp_path / "a.jpg", tmp_path / "b.jpg"
    a.write_bytes(b"x")
    b.write_bytes(b"x")
    worker = ScanWorker(tmp_path, False, Path("/fake/exiftool"))
    calls: list[list[str]] = []

    def timed_out(lines, _timeout):
        calls.append(list(lines))
        return None, False

    monkeypatch.setattr(worker, "_run", timed_out)
    assert worker._read_batch([a, b]) == [None, None]
    assert len(calls) == 1                                      # pas de relance fichier par fichier


# ── Modèles, dates et validation des noms ────────────────────────────────────
def test_date_pattern_rejects_unknown_or_nonportable_directives():
    assert not eng.is_valid_date_pattern("%Q")
    assert not eng.is_valid_date_pattern("%-d")
    assert not eng.is_valid_date_pattern("%")
    assert not eng.is_valid_date_pattern("%%")
    assert eng.is_valid_date_pattern("%d.%m.%Y")
    assert eng.is_valid_date_pattern("%B %d %Y")
    assert eng.resolve_date_format("custom", "%Q") == eng.DATE_FORMATS[eng.DEFAULT_FORMAT][1]
    assert eng.format_date(D, "%d/%m/%Y") == "15_06_2008"


def test_render_template_replaces_tokens_once_and_collapses_extra_separators():
    assert eng.render_template("{type}_{prefix}_{date}", D, prefix="{type}_x", acronym="IMG",
                               fmt="%Y") == "IMG_{type}_x_2008"
    assert eng.render_template("{type}_{prefix}_{date}", D, prefix="", acronym="IMG", fmt="%Y") == "IMG_2008"
    assert eng.render_template(".", D, acronym="IMG", fmt="%d/%m/%Y") == "IMG_15_06_2008"


def test_invalid_names_are_flagged_and_never_renamed(tmp_path):
    (tmp_path / "x.jpg").write_bytes(b"x")
    reserved = row(tmp_path / "x.jpg", prefix="CON")
    eng.compute_names([reserved], {}, Options(template="{prefix}", add_type=False))
    assert reserved.status == eng.STATUS_INVALID and "réservé" in reserved.issue

    too_long = row(tmp_path / "x.jpg", prefix="图" * 100)
    eng.compute_names([too_long], {}, Options(template="{prefix}", add_type=False))
    assert too_long.status == eng.STATUS_INVALID and "trop long" in too_long.issue

    ok = row(tmp_path / "x.jpg", prefix="Vacances")
    eng.compute_names([ok], {}, Options(template="{prefix}", add_type=False))
    assert ok.status == eng.STATUS_RENAME and ok.new_name == "Vacances.jpg"
    assert eng.filename_problem("CON.jpg") is not None
    assert eng.filename_problem("COM1") is not None
    assert eng.filename_problem("photo.jpg") is None

    from azimut.modules.rename.window import STATUS_TEXT, _passes
    assert eng.STATUS_INVALID in STATUS_TEXT
    assert _passes(reserved, 6) and not _passes(reserved, 0)


# ── Exécution et reprise après échec ─────────────────────────────────────────
def test_execute_renames_recovery_name_when_original_cannot_be_restored(tmp_path, monkeypatch):
    a, b = tmp_path / "a.txt", tmp_path / "b.txt"
    a.write_text("A", encoding="utf-8")
    b.write_text("B", encoding="utf-8")
    real = eng.move_no_replace

    def failing_final(src, dst):
        if Path(src).name.startswith(eng.TEMP_PREFIX) and Path(dst).name == "b.txt":
            raise OSError("nom d'origine verrouillé")
        return real(src, dst)

    monkeypatch.setattr(eng, "move_no_replace", failing_final)
    logs: list[tuple[str, str]] = []
    result = eng.execute_renames([(0, a, b), (1, b, a)],
                                 log=lambda level, text: logs.append((level, text)))
    assert result[0][0] is False and "conservé sous" in result[0][1]
    recovered = [p for p in tmp_path.iterdir() if p.name.startswith(eng.RECOVERY_PREFIX)]
    assert len(recovered) == 1 and recovered[0].read_text(encoding="utf-8") == "A"
    assert a.read_text(encoding="utf-8") == "B"
    assert not b.exists()
    assert not [p for p in tmp_path.iterdir() if p.name.startswith(eng.TEMP_PREFIX)]
    assert any(level == "ERR" and "conservé sous" in text for level, text in logs)


# ── Annulation ────────────────────────────────────────────────────────────────
def test_plan_undo_and_remaining_entries_tolerate_malformed_records():
    assert eng.plan_undo({"pairs": "pas une liste"}) == ([], [])
    assert eng.plan_undo({"pairs": [None, {}, {"old": 1, "new": 2}, {"old": "", "new": "x"}]}) == ([], [])
    record = eng.undo_record([(Path("/a"), Path("/b")), (Path("/c"), Path("/d"))], "2026-01-01T00:00:00")
    assert [e["old"] for e in eng.undo_remaining_entries(record, {0})] == [str(Path("/a"))]
    assert [e["old"] for e in eng.undo_remaining_entries(record, set())] == [str(Path("/a")), str(Path("/c"))]


def test_plan_undo_refuses_directory_or_cross_folder_target(tmp_path):
    old = tmp_path / "old.jpg"
    folder = tmp_path / "dossier.jpg"
    folder.mkdir()
    plan, skipped = eng.plan_undo(eng.undo_record([(old, folder)], "2026-01-01T00:00:00"))
    assert plan == [] and skipped == ["dossier.jpg"]
    sub = tmp_path / "sub"
    sub.mkdir()
    moved = sub / "new.jpg"
    moved.write_bytes(b"x")
    plan, skipped = eng.plan_undo(eng.undo_record([(old, moved)], "2026-01-01T00:00:00"))
    assert plan == [] and skipped == ["new.jpg"]


def test_undo_worker_updates_record_after_partial_restore(tmp_path, qapp):
    from azimut.core.storage import get_storage
    from azimut.modules.rename import workers as wk
    old1, new1 = tmp_path / "old1.jpg", tmp_path / "new1.jpg"
    old2, new2 = tmp_path / "old2.jpg", tmp_path / "new2.jpg"
    new1.write_text("1", encoding="utf-8")                      # new2 absent : paire ignorée
    key = f"undo-partial-{tmp_path.name}"
    storage = get_storage()
    storage.save(eng.UNDO_COLLECTION, key,
                 eng.undo_record([(old1, new1), (old2, new2)], "2026-01-01T00:00:00"))
    try:
        out = run_worker(wk.UndoWorker(key))
        assert out.get("result") == (1, 0) and "error" not in out
        assert old1.read_text(encoding="utf-8") == "1" and not new1.exists()
        record = storage.load(eng.UNDO_COLLECTION, key)
        assert record is not None and len(record["pairs"]) == 1
        assert record["pairs"][0]["new"] == str(new2)          # seule la paire non restaurée reste
        assert run_worker(wk.UndoWorker(key)).get("result") == (0, 0)
        assert storage.load(eng.UNDO_COLLECTION, key) is not None
    finally:
        storage.delete(eng.UNDO_COLLECTION, key)


def test_undo_worker_cancellation_saves_what_was_already_restored(tmp_path, qapp, monkeypatch):
    from azimut.core.storage import get_storage
    from azimut.modules.rename import workers as wk
    old1, new1 = tmp_path / "old1.jpg", tmp_path / "new1.jpg"
    old2, new2 = tmp_path / "old2.jpg", tmp_path / "new2.jpg"
    new1.write_text("1", encoding="utf-8")
    new2.write_text("2", encoding="utf-8")
    key = f"undo-cancel-{tmp_path.name}"
    storage = get_storage()
    storage.save(eng.UNDO_COLLECTION, key,
                 eng.undo_record([(old1, new1), (old2, new2)], "2026-01-01T00:00:00"))
    worker = wk.UndoWorker(key)
    real_execute = eng.execute_renames

    def execute_one_then_cancel(pairs, *, cancel=lambda: False, log=None, progress=None,
                                restore=False, locations=None):
        # Le plan est inversé : la première paire est new2 → old2.
        results = real_execute([pairs[0]], log=log or (lambda *a: None),
                               progress=progress or (lambda *a: None))
        worker.cancel()
        return results

    monkeypatch.setattr(wk.eng, "execute_renames", execute_one_then_cancel)
    try:
        out = run_worker(worker)
        assert out.get("cancelled") is True and "error" not in out
        assert old2.read_text(encoding="utf-8") == "2" and not new2.exists()
        assert new1.exists() and not old1.exists()
        record = storage.load(eng.UNDO_COLLECTION, key)
        assert record is not None and len(record["pairs"]) == 1
        assert record["pairs"][0]["old"] == str(old1)
    finally:
        storage.delete(eng.UNDO_COLLECTION, key)


def test_apply_and_undo_refuse_locked_folder(tmp_path, qapp):
    from azimut.core.fsutil import folder_lock
    from azimut.core.storage import get_storage
    from azimut.modules.rename import workers as wk
    src, dst = tmp_path / "a.jpg", tmp_path / "b.jpg"
    src.write_bytes(b"A")
    storage = get_storage()
    key = f"undo-lock-{tmp_path.name}"
    with folder_lock(tmp_path):
        out = run_worker(wk.ApplyWorker([(0, src, dst)]))
        assert "error" in out and "déjà en cours" in out["error"] and "result" not in out
        assert src.read_bytes() == b"A" and not dst.exists()

        untouched = tmp_path / "new.jpg"
        untouched.write_bytes(b"N")
        storage.save(eng.UNDO_COLLECTION, key,
                     eng.undo_record([(tmp_path / "old.jpg", untouched)], "2026-01-01T00:00:00"))
        try:
            undo = run_worker(wk.UndoWorker(key))
            assert "error" in undo and "déjà en cours" in undo["error"] and "result" not in undo
            assert untouched.read_bytes() == b"N" and not (tmp_path / "old.jpg").exists()
            assert storage.load(eng.UNDO_COLLECTION, key) is not None
        finally:
            storage.delete(eng.UNDO_COLLECTION, key)


# ── Fenêtre ───────────────────────────────────────────────────────────────────
def test_window_import_uses_selected_files_and_rejects_missing(tmp_path, qapp, monkeypatch):
    from azimut.modules.rename import MODULE
    from azimut.modules.rename.window import RenameWindow
    a, b = tmp_path / "a.jpg", tmp_path / "b.jpg"
    a.write_bytes(b"x")
    b.write_bytes(b"x")
    w = RenameWindow(MODULE)
    try:
        assert w.drop._accept_files is True and w.drop._accept_dirs is True
        monkeypatch.setattr(w, "_ensure_exiftool", lambda quiet=True: None)
        captured: list = []
        monkeypatch.setattr(w, "run_worker", lambda worker, **kw: captured.append((worker, kw)))
        w.open_paths([str(a)])
        assert captured and captured[0][0]._paths == [a]
        assert b not in captured[0][0]._paths                 # le dossier n'est pas analysé en entier
        assert w.drop._accept_files is True and w.drop._accept_dirs is True

        captured.clear()
        w._scan_paths = []
        w._rows, w._entries, w._visible = [], {}, []
        w.open_paths([str(tmp_path / "missing.jpg")])
        assert captured == []                                     # aucun repli sur le dossier parent
        assert w._scan_paths == []
    finally:
        w.close()


def test_window_apply_releases_preview_and_locks_table(tmp_path, qapp, monkeypatch):
    from azimut.modules.rename import MODULE
    from azimut.modules.rename.workers import ApplyWorker
    from azimut.modules.rename.window import RenameWindow
    a = tmp_path / "a.jpg"
    a.write_bytes(b"x")
    w = RenameWindow(MODULE)
    try:
        rows = [row(a, prefix="Trip")]
        w._rows, w._entries, w._base_dir = rows, eng.folder_entries(rows), tmp_path
        w._recompute()
        assert w.table in w._lockables
        released: list[bool] = []
        monkeypatch.setattr(w.preview, "release", lambda: released.append(True))
        monkeypatch.setattr(w, "_confirm", lambda todo: True)
        captured: dict = {}
        monkeypatch.setattr(w, "run_worker", lambda worker, **kw: captured.update(worker=worker, **kw))
        w.on_run()
        assert released == [True] and isinstance(captured["worker"], ApplyWorker)
        assert callable(captured.get("on_failed"))
    finally:
        w.close()


def test_window_undo_skips_stale_records_and_handles_cancel(tmp_path, qapp, monkeypatch):
    from PySide6.QtWidgets import QMessageBox
    from azimut.core.storage import get_storage
    from azimut.modules.rename import MODULE
    from azimut.modules.rename.workers import UndoWorker
    from azimut.modules.rename.window import RenameWindow
    storage = get_storage()
    old, new = tmp_path / "a.jpg", tmp_path / "b.jpg"
    new.write_bytes(b"x")
    older = f"20260101-000000-000001-{tmp_path.name}"
    newer = f"20260102-000000-000002-{tmp_path.name}"
    storage.save(eng.UNDO_COLLECTION, older,
                 eng.undo_record([(old, new)], "2026-01-01T00:00:00"))
    storage.save(eng.UNDO_COLLECTION, newer, {"pairs": "corrompu", "timestamp": "2026-01-02T00:00:00"})
    w = RenameWindow(MODULE)
    try:
        released: list[bool] = []
        monkeypatch.setattr(w.preview, "release", lambda: released.append(True))
        monkeypatch.setattr("azimut.modules.rename.window.plain_message",
                            lambda *a, **k: QMessageBox.StandardButton.Yes)
        captured: dict = {}
        monkeypatch.setattr(w, "run_worker", lambda worker, **kw: captured.update(worker=worker, **kw))
        w._undo_last()
        assert released == [True]
        assert isinstance(captured["worker"], UndoWorker) and captured["worker"]._key == older
        assert callable(captured.get("on_cancelled")) and callable(captured.get("on_failed"))
    finally:
        w.close()
        storage.delete(eng.UNDO_COLLECTION, older)
        storage.delete(eng.UNDO_COLLECTION, newer)


def test_window_applied_failure_refreshes_folder_entries(tmp_path, qapp):
    from azimut.modules.rename import MODULE
    from azimut.modules.rename.window import RenameWindow
    a = tmp_path / "a.jpg"
    a.write_bytes(b"x")
    w = RenameWindow(MODULE)
    try:
        rows = [row(a)]
        w._rows, w._entries, w._base_dir = rows, eng.folder_entries(rows), tmp_path
        w._recompute()
        (tmp_path / "intrus.jpg").write_bytes(b"x")             # apparu après l'analyse
        assert "intrus.jpg" not in w._entries[str(tmp_path)]
        w._applied = {0: rows[0]}
        w._on_applied({"results": {0: (False, "destination déjà occupée")}, "key": None})
        assert "intrus.jpg" in w._entries[str(tmp_path)]
        assert w._applied == {}
    finally:
        w.close()


def test_window_pending_recalc_is_flushed_before_apply(tmp_path, qapp, monkeypatch):
    from azimut.modules.rename import MODULE
    from azimut.modules.rename.window import RenameWindow
    a = tmp_path / "a.jpg"
    a.write_bytes(b"x")
    w = RenameWindow(MODULE)
    try:
        rows = [row(a, prefix="Trip")]
        w._rows, w._entries, w._base_dir = rows, eng.folder_entries(rows), tmp_path
        w._recompute()
        w.edit_template.setText("{type}_{date}")
        assert w._recalc_timer.isActive()           # frappe encore reportée
        shown: list = []
        monkeypatch.setattr(w, "_confirm", lambda todo: shown.extend(todo) or False)
        w.on_run()
        assert not w._recalc_timer.isActive()
        assert shown and shown[0].new_name == "IMG_2008-06-15_14-30-00.jpg"
    finally:
        w.close()


def test_window_template_typing_is_debounced_for_large_lists(tmp_path, qapp):
    from PySide6.QtTest import QTest
    from azimut.modules.rename import MODULE
    from azimut.modules.rename.window import RenameWindow
    w = RenameWindow(MODULE)
    try:
        rows = []
        for i in range(200):
            p = tmp_path / f"p{i:03d}.jpg"
            p.write_bytes(b"x")
            rows.append(row(p))
        w._rows, w._entries, w._base_dir = rows, eng.folder_entries(rows), tmp_path
        w._recompute()
        before = rows[0].new_name
        w.edit_template.setText("{type}_{date}")
        w.edit_template.setText("{type}_{date}_{index}")
        # Le recalcul est reporté : le nom n'a pas encore changé juste après la frappe.
        assert w._recalc_timer.isActive()
        assert rows[0].new_name == before
        QTest.qWait(260)
        assert not w._recalc_timer.isActive()
        assert rows[0].new_name == "IMG_2008-06-15_14-30-00_001.jpg"
    finally:
        w.close()


def test_window_open_revalidates_symlink_targets(tmp_path, qapp, monkeypatch):
    import pytest
    from types import SimpleNamespace
    from azimut.modules.rename import MODULE
    from azimut.modules.rename.window import RenameWindow

    opened: list[Path] = []

    class Desktop:
        @staticmethod
        def openUrl(url) -> bool:
            opened.append(Path(url.toLocalFile()))
            return True

    monkeypatch.setattr("azimut.modules.rename.window.QDesktopServices", Desktop)
    evil = tmp_path / "evil.desktop"
    evil.write_text("[Desktop Entry]\nExec=x\n", encoding="utf-8")
    link = tmp_path / "photo.jpg"
    try:
        link.symlink_to(evil)
    except OSError:
        pytest.skip("liens symboliques indisponibles")
    w = RenameWindow(MODULE)
    try:
        monkeypatch.setattr(w, "_selected", lambda: [SimpleNamespace(path=link)])
        w._open_file()
        assert opened[-1].resolve() == tmp_path.resolve()
        real = tmp_path / "real.jpg"
        real.write_bytes(b"image")
        link.unlink()
        link.symlink_to(real)
        w._open_file()
        assert opened[-1].resolve() == real.resolve()
    finally:
        w.close()
