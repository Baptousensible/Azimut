"""Takeout : cas limites et parades (casse, noms hostiles, JSON géant, session, annulation)."""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import types
from datetime import datetime
from pathlib import Path

import pytest

from azimut.core.workers import CancelledError
from azimut.modules.tags import engine as tags
from azimut.modules.takeout import engine as eng
from azimut.modules.takeout import workers as tk

TAKEN = 1_600_000_000


def _json_payload(title: str, taken: int = TAKEN) -> str:
    return json.dumps({"title": title, "photoTakenTime": {"timestamp": str(taken)},
                       "geoData": {"latitude": 48.8584, "longitude": 2.2945}})


def _make_items(folder: Path, count: int) -> list[eng.TakeoutItem]:
    for i in range(count):
        name = f"f{i:03d}.jpg"
        (folder / name).write_bytes(b"x")
        (folder / f"{name}.json").write_text(_json_payload(name), encoding="utf-8")
    return eng.analyze(folder).items


def _fake_read(calls: list[list[Path]]):
    def read(self, paths, *, numeric: bool = False):
        calls.append([Path(p) for p in paths])
        return [{"SourceFile": str(p), "ExifIFD:DateTimeOriginal": "2019:01:01 00:00:00"} for p in paths]
    return read


def _fake_write(writes: list[Path], on_write=None):
    def write(self, path, tag_args, *, numeric: bool = False, backup: bool = False):
        writes.append(Path(path))
        if on_write is not None:
            on_write(Path(path))
        return True, ""
    return write


def _run_worker(worker) -> tuple[dict, list[tuple[str, str]]]:
    from PySide6.QtCore import QCoreApplication
    app = QCoreApplication.instance() or QCoreApplication([])
    out: dict = {}
    logs: list[tuple[str, str]] = []
    worker.log.connect(lambda level, text: logs.append((level, text)))
    worker.completed.connect(lambda result: (out.setdefault("result", result), app.quit()))
    worker.failed.connect(lambda msg: (out.setdefault("error", msg), app.quit()))
    worker.cancelled.connect(lambda: (out.setdefault("cancelled", True), app.quit()))
    worker.start()
    app.exec()
    worker.wait()
    return out, logs


class _OrderStorage:
    def __init__(self, events: list[object], fail: bool = False) -> None:
        self.events = events
        self.fail = fail
        self.docs: dict[str, dict] = {}
        self.parts: dict[str, dict] = {}

    def save(self, collection: str, key: str, data: dict) -> None:
        if self.fail:
            raise OSError("disque plein")
        if collection == tags.undo_parts_collection(eng.UNDO_COLLECTION):
            item = data.get("file") if isinstance(data.get("file"), dict) else data
            self.events.append(("save_part", 1 if item else 0))
            self.parts[key] = data
        else:
            self.events.append(("save", len(data.get("files", []))))
            self.docs[key] = data

    def list_keys(self, collection: str) -> list[str]:
        return sorted(self.parts if collection == tags.undo_parts_collection(eng.UNDO_COLLECTION) else self.docs)

    def delete(self, collection: str, key: str) -> None:
        (self.parts if collection == tags.undo_parts_collection(eng.UNDO_COLLECTION) else self.docs).pop(key, None)

    def load(self, collection: str, key: str) -> dict | None:
        return (self.parts if collection == tags.undo_parts_collection(eng.UNDO_COLLECTION) else self.docs).get(key)


# ── Appariement et analyse ────────────────────────────────────────────────────
def test_case_collision_never_shares_the_wrong_json(tmp_path):
    (tmp_path / "Photo.jpg").write_bytes(b"a")
    (tmp_path / "photo.jpg").write_bytes(b"b")
    if len([p for p in tmp_path.iterdir() if p.is_file()]) < 2:
        pytest.skip("système de fichiers insensible à la casse")
    js = tmp_path / "photo.jpg.json"
    js.write_text(_json_payload("photo.jpg"), encoding="utf-8")
    idx = eng.DirIndex(tmp_path)
    assert idx.find(tmp_path / "photo.jpg") == js
    assert idx.find(tmp_path / "Photo.jpg") is None


def test_case_fallback_still_matches_when_no_exact_sibling(tmp_path):
    (tmp_path / "Photo.jpg").write_bytes(b"a")
    js = tmp_path / "photo.jpg.json"
    js.write_text(_json_payload("photo.jpg"), encoding="utf-8")
    assert eng.DirIndex(tmp_path).find(tmp_path / "Photo.jpg") == js


def test_case_collision_applies_to_converted_edited_and_duplicate_names(tmp_path):
    if os.path.normcase("A") == os.path.normcase("a"):
        pytest.skip("système de fichiers insensible à la casse")
    scenarios = [
        ("converted", ("Photo.avif", "photo.avif"), "photo.jpg.json", "photo.avif"),
        ("edited", ("Photo-edited.jpg", "photo-edited.jpg"), "photo.jpg.json", "photo-edited.jpg"),
        ("dup", ("Photo(1).avif", "photo(1).avif"), "photo.jpg(1).json", "photo(1).avif"),
    ]
    for label, names, json_name, expected in scenarios:
        folder = tmp_path / label
        folder.mkdir()
        for name in names:
            (folder / name).write_bytes(b"x")
        if len(list(folder.iterdir())) < 2:
            pytest.skip("système de fichiers insensible à la casse")
        js = folder / json_name
        js.write_text(_json_payload(json_name[:-5]), encoding="utf-8")
        idx = eng.DirIndex(folder)
        assert idx.find(folder / names[0]) is None, label
        assert idx.find(folder / expected) == js, label


def test_uppercase_supplemental_metadata_suffix_matches(tmp_path):
    (tmp_path / "x.jpg").write_bytes(b"x")
    js = tmp_path / "x.jpg.SUPPLEMENTAL-METADATA.json"
    js.write_text(_json_payload("x.jpg"), encoding="utf-8")
    assert eng.DirIndex(tmp_path).find(tmp_path / "x.jpg") == js
    item = eng.analyze(tmp_path).items[0]
    assert item.state == eng.STATE_READY and item.sidecar.path == js


def test_oversized_json_is_illisible_and_limit_is_inclusive(tmp_path, monkeypatch):
    (tmp_path / "a.jpg").write_bytes(b"x")
    js = tmp_path / "a.jpg.json"
    raw = json.dumps({"title": "a.jpg", "photoTakenTime": {"timestamp": str(TAKEN)}})
    js.write_text(raw, encoding="utf-8")
    monkeypatch.setattr(eng, "MAX_SIDECAR_BYTES", len(raw.encode("utf-8")))
    assert eng.load_sidecar(js) is not None
    monkeypatch.setattr(eng, "MAX_SIDECAR_BYTES", len(raw.encode("utf-8")) - 1)
    item = eng.analyze(tmp_path).items[0]
    assert item.state == eng.STATE_ILLEGIBLE and "illisible" in item.message


def test_special_or_symlink_sidecar_is_illisible_without_blocking(tmp_path):
    (tmp_path / "fifo.jpg").write_bytes(b"x")
    if hasattr(os, "mkfifo"):
        os.mkfifo(tmp_path / "fifo.jpg.json")
        item = eng.analyze(tmp_path).items[0]
        assert item.state == eng.STATE_ILLEGIBLE
    else:
        (tmp_path / "fifo.jpg.json").write_text(_json_payload("fifo.jpg"), encoding="utf-8")
    if hasattr(os, "symlink"):
        (tmp_path / "linked.jpg").write_bytes(b"x")
        real = tmp_path / "real.json"
        real.write_text(_json_payload("linked.jpg"), encoding="utf-8")
        (tmp_path / "linked.jpg.json").symlink_to(real)
        items = {i.path.name: i for i in eng.analyze(tmp_path).items}
        assert items["linked.jpg"].state == eng.STATE_ILLEGIBLE


def test_analyze_selected_only_returns_chosen_media(tmp_path):
    (tmp_path / "a.jpg").write_bytes(b"x")
    (tmp_path / "b.jpg").write_bytes(b"x")
    (tmp_path / "notes.txt").write_text("x", encoding="utf-8")
    for name in ("a.jpg", "b.jpg"):
        (tmp_path / f"{name}.json").write_text(_json_payload(name), encoding="utf-8")
    chosen = tmp_path / "b.jpg"
    res = eng.analyze_selected([chosen, chosen, tmp_path / "notes.txt"])
    assert [i.path for i in res.items] == [chosen]
    assert res.items[0].state == eng.STATE_READY


def test_date_year_below_1000_and_four_digit_format():
    assert eng._timestamp({"timestamp": "-30641760000"}) is None
    assert eng.exif_date_text(datetime(5, 1, 2, 3, 4, 5)) == "0005:01:02 03:04:05"
    assert eng.exif_date_text(datetime(9999, 1, 2, 3, 4, 5)) == "9999:01:02 03:04:05"


def test_plan_3g2_uses_quicktime_video_tags():
    sc = eng.parse_sidecar({"title": "clip.3g2", "photoTakenTime": {"timestamp": str(TAKEN)}},
                           Path("clip.3g2.json"))
    plan = eng.build_plan(Path("clip.3g2"), sc, [], eng.Options(write_gps=False))
    names = {c.tag for c in plan.changes}
    assert "DateTimeOriginal" not in names and "MediaCreateDate" in names and "TrackCreateDate" in names
    assert ".3g2" in tags.QT_EXTENSIONS


def test_analyze_progress_reaches_total(tmp_path):
    _make_items(tmp_path, 2)
    seen: list[tuple[int, int]] = []
    eng.analyze(tmp_path, progress=lambda done, total, _label: seen.append((done, total)))
    assert seen[0] == (0, 2) and seen[-1] == (2, 2)


# ── Validation des arguments ExifTool ─────────────────────────────────────────
def test_path_problem_detects_hostile_names():
    assert tags.path_problem("relative.jpg") is not None
    assert tags.path_problem("/tmp/a\nb.jpg") is not None
    assert tags.path_problem("/tmp/bad\udcff.jpg") is not None
    assert tags.path_problem(str(Path("/tmp/a.jpg"))) is None


def test_argfile_validation_options_values_and_hostile_paths():
    assert tags.validate_arg_lines(["-charset", "exiftool=utf8", "/tmp/a.jpg"]) == [
        "-charset", "exiftool=utf8", "/tmp/a.jpg"]
    with pytest.raises(ValueError):
        tags.validate_arg_lines(["-charset"])
    with pytest.raises(ValueError):
        tags.validate_arg_lines(["relative.jpg"])
    with pytest.raises(ValueError):
        tags.validate_arg_lines(["/tmp/a\nb.jpg"])
    with pytest.raises(ValueError):
        tags.validate_arg_lines(["/tmp/bad\udcff.jpg"])


def test_session_lines_validation():
    assert tags.validate_session_lines(["-json", "-charset", "exiftool=utf8", "/tmp/a.jpg"]) == [
        "-json", "-charset", "exiftool=utf8", "/tmp/a.jpg"]
    with pytest.raises(ValueError):
        tags.validate_session_lines(["relative.jpg"])
    with pytest.raises(ValueError):
        tags.validate_session_lines(["/tmp/a\nb.jpg"])
    with pytest.raises(ValueError):
        tags.validate_session_lines(["/tmp/bad\udcff.jpg"])


def test_change_args_rejects_malicious_tag_names():
    with pytest.raises(ValueError):
        tags.change_args([tags.TagChange("set", "Exif:Bad\n-X", "v")])
    with pytest.raises(ValueError):
        tags.change_args([tags.TagChange("delete", "-config", "")])


# ── Application : cas limites ─────────────────────────────────────────────────
def test_hostile_newline_filename_fails_alone(tmp_path, qapp, monkeypatch):
    if sys.platform == "win32":
        pytest.skip("retour à la ligne interdit dans un nom Windows")
    bad = tmp_path / "bad\nname.jpg"
    good = tmp_path / "good.jpg"
    bad.write_bytes(b"x")
    good.write_bytes(b"x")
    for path in (bad, good):
        (tmp_path / f"{path.name}.json").write_text(_json_payload(path.name), encoding="utf-8")
    items = eng.analyze(tmp_path).items
    writes: list[Path] = []
    monkeypatch.setattr(tk.ApplyWorker, "read_records", _fake_read([]))
    monkeypatch.setattr(tk.ApplyWorker, "write_tags", _fake_write(writes))
    out, _logs = _run_worker(tk.ApplyWorker(Path("exiftool"), items, eng.Options(), roots=[tmp_path]))
    by_name = {items[idx].path.name: state for idx, (state, _msg) in out["result"]["states"].items()}
    assert by_name["bad\nname.jpg"] == eng.STATE_ERROR
    assert by_name["good.jpg"] == eng.STATE_DONE
    assert writes == [good]


def test_non_utf8_filename_fails_alone(tmp_path, qapp, monkeypatch):
    if sys.platform == "win32":
        pytest.skip("nom non UTF-8 impossible sous Windows")
    import errno
    raw_name = b"bad\xff.jpg"
    raw_path = os.path.join(os.fsencode(tmp_path), raw_name)
    try:
        with open(raw_path, "wb") as fh:
            fh.write(b"x")
    except OSError as exc:
        if exc.errno in (errno.EILSEQ, errno.EINVAL):
            pytest.skip("système de fichiers refusant les noms non UTF-8")
        raise
    with open(raw_path + b".json", "wb") as fh:
        fh.write(_json_payload(os.fsdecode(raw_name)).encode("utf-8"))
    good = tmp_path / "good.jpg"
    good.write_bytes(b"x")
    (tmp_path / "good.jpg.json").write_text(_json_payload("good.jpg"), encoding="utf-8")
    items = eng.analyze(tmp_path).items
    assert len(items) == 2
    writes: list[Path] = []
    monkeypatch.setattr(tk.ApplyWorker, "read_records", _fake_read([]))
    monkeypatch.setattr(tk.ApplyWorker, "write_tags", _fake_write(writes))
    out, _logs = _run_worker(tk.ApplyWorker(Path("exiftool"), items, eng.Options(), roots=[tmp_path]))
    states = list(out["result"]["states"].values())
    assert any(state == eng.STATE_ERROR and "UTF-8" in msg for state, msg in states)
    assert any(state == eng.STATE_DONE for state, _msg in states)
    assert writes == [good]


def test_symlink_planted_after_analysis_is_refused(tmp_path, qapp, monkeypatch):
    if sys.platform == "win32":
        pytest.skip("liens symboliques non pertinents ici")
    victim = tmp_path / "victim.jpg"
    target = tmp_path / "target.jpg"
    outside = tmp_path / "outside.jpg"
    victim.write_bytes(b"x")
    target.write_bytes(b"y")
    outside.write_bytes(b"z")
    for path in (victim, target):
        (tmp_path / f"{path.name}.json").write_text(_json_payload(path.name), encoding="utf-8")
    items = eng.analyze(tmp_path).items
    victim.unlink()
    victim.symlink_to(outside)
    writes: list[Path] = []
    monkeypatch.setattr(tk.ApplyWorker, "read_records", _fake_read([]))
    monkeypatch.setattr(tk.ApplyWorker, "write_tags", _fake_write(writes))
    out, _logs = _run_worker(tk.ApplyWorker(Path("exiftool"), items, eng.Options(), roots=[tmp_path]))
    by_name = {items[idx].path.name: (state, msg) for idx, (state, msg) in out["result"]["states"].items()}
    assert by_name["victim.jpg"][0] == eng.STATE_ERROR and "Lien symbolique" in by_name["victim.jpg"][1]
    assert by_name["target.jpg"][0] == eng.STATE_DONE
    assert writes == [target] and outside.read_bytes() == b"z"


def test_undo_snapshot_of_group_is_saved_before_any_write(tmp_path, qapp, monkeypatch):
    items = _make_items(tmp_path, 3)
    events: list[object] = []
    store = _OrderStorage(events)
    monkeypatch.setattr(tk, "get_storage", lambda: store)
    monkeypatch.setattr(tk.ApplyWorker, "read_records", _fake_read([]))
    monkeypatch.setattr(tk.ApplyWorker, "write_tags", _fake_write([], lambda _p: events.append("write")))
    out, _logs = _run_worker(tk.ApplyWorker(Path("exiftool"), items, eng.Options(), roots=[tmp_path]))
    # Instantané incrémental : le document principal incomplet et la partie du fichier sont
    # enregistrés avant chaque écriture ; le document complet (3 fichiers) est refermé après.
    assert out["result"]["key"] in store.docs
    assert events[0] == ("save", 0)
    assert events.index(("save", 0)) < events.index("write")
    assert events[-1] == ("save", 3)
    assert store.docs[out["result"]["key"]]["complete"] is True


def test_all_writes_failing_returns_no_undo_key(tmp_path, qapp, monkeypatch):
    items = _make_items(tmp_path, 2)
    events: list[object] = []
    store = _OrderStorage(events)
    monkeypatch.setattr(tk, "get_storage", lambda: store)
    monkeypatch.setattr(tk.ApplyWorker, "read_records", _fake_read([]))

    def refuse(self, path, tag_args, *, numeric=False, backup=False):
        return False, "refus simulé"

    monkeypatch.setattr(tk.ApplyWorker, "write_tags", refuse)
    out, _logs = _run_worker(tk.ApplyWorker(Path("exiftool"), items, eng.Options(), roots=[tmp_path]))
    assert {state for state, _msg in out["result"]["states"].values()} == {eng.STATE_ERROR}
    assert out["result"]["key"] is None
    assert store.docs == {} and store.parts == {}


def test_cancelling_during_write_keeps_an_undo_record(tmp_path, qapp, monkeypatch):
    items = _make_items(tmp_path, 30)
    events: list[object] = []
    store = _OrderStorage(events)
    monkeypatch.setattr(tk, "get_storage", lambda: store)
    monkeypatch.setattr(tk.ApplyWorker, "read_records", _fake_read([]))
    holder: dict[str, tk.ApplyWorker] = {}
    writes: list[Path] = []

    def write(self, path, tag_args, *, numeric=False, backup=False):
        writes.append(Path(path))
        if len(writes) == 3:
            holder["worker"].cancel()
            raise CancelledError()
        return True, ""

    monkeypatch.setattr(tk.ApplyWorker, "write_tags", write)
    worker = tk.ApplyWorker(Path("exiftool"), items, eng.Options(), roots=[tmp_path])
    holder["worker"] = worker
    out, _logs = _run_worker(worker)
    assert out.get("cancelled")
    assert len(writes) == 3
    key = worker.result["key"]
    assert key in store.docs
    saved = store.docs[key]["files"]
    assert len(saved) == 3
    assert saved[-1].get("uncertain") is True          # écriture interrompue : restauration sans empreinte


def test_apply_worker_uses_one_persistent_exiftool_session(tmp_path, qapp, monkeypatch):
    if not shutil.which("exiftool") or not shutil.which("ffmpeg"):
        pytest.skip("outils externes absents")
    for name in ("a.jpg", "b.jpg"):
        subprocess.run(["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i", "testsrc=size=32x24:duration=1",
                        "-frames:v", "1", str(tmp_path / name)], check=True)
        (tmp_path / f"{name}.json").write_text(_json_payload(name), encoding="utf-8")
    from azimut.modules.tags import workers as tw
    launches: list[list[str]] = []
    real_popen = subprocess.Popen

    def counting_popen(args, *a, **kw):
        if (isinstance(args, (list, tuple)) and args
                and Path(str(args[0])).stem.lower() == "exiftool"):
            launches.append([str(x) for x in args])
        return real_popen(args, *a, **kw)

    monkeypatch.setattr(tw.subprocess, "Popen", counting_popen)
    items = eng.analyze(tmp_path).items
    out, _logs = _run_worker(tk.ApplyWorker(Path(shutil.which("exiftool")), items, eng.Options(), roots=[tmp_path]))
    assert {state for state, _msg in out["result"]["states"].values()} == {eng.STATE_DONE}
    sessions = [line for line in launches if "-stay_open" in line]
    assert len(sessions) == 1                     # un seul processus persistant pour les écritures


def test_undo_guards_refuse_symlink_read_only_and_small_disk(tmp_path, monkeypatch):
    from azimut.modules.tags import workers as tw
    normal = tmp_path / "a.jpg"
    normal.write_bytes(b"x")
    assert tw.undo_target_problem(normal, need_space=False) is None
    link = tmp_path / "link.jpg"
    link.symlink_to(normal)
    assert "Lien symbolique" in tw.undo_target_problem(link, need_space=False)
    assert "introuvable" in tw.undo_target_problem(tmp_path / "missing.jpg", need_space=False)
    if os.name == "posix":
        os.chmod(normal, 0o444)
        try:
            assert "lecture seule" in tw.undo_target_problem(normal, need_space=False)
        finally:
            os.chmod(normal, 0o644)
    monkeypatch.setattr(tw.shutil, "disk_usage", lambda _p: types.SimpleNamespace(
        total=1, used=1, free=0))
    assert "Espace disque" in tw.undo_target_problem(normal, need_space=True)


# ── Fenêtre ──────────────────────────────────────────────────────────────────
def test_window_shows_relative_paths_detail_tooltips_and_filters(tmp_path, qapp):
    from azimut.modules.takeout.window import TakeoutWindow
    from azimut.ui import icons
    from azimut.ui.controls import HoldConfirmButton
    sub = tmp_path / "Album"
    sub.mkdir()
    (sub / "ok.jpg").write_bytes(b"x")
    (sub / "ok.jpg.json").write_text(_json_payload("ok.jpg"), encoding="utf-8")
    (sub / "bad.jpg").write_bytes(b"x")
    (sub / "bad.jpg.json").write_text("{oops", encoding="utf-8")
    (sub / "alone.jpg").write_bytes(b"x")
    w = TakeoutWindow()
    try:
        assert isinstance(w._undo_btn, HoldConfirmButton)
        assert "Maintenez" in w._undo_btn.toolTip()
        assert icons.icon_name(w._undo_btn.icon()) == "arrow-left"
        w._roots = [tmp_path]
        w._items = eng.analyze(tmp_path).items
        w._render()
        model = w.table.data_model
        rows = [[model.data(model.index(r, c)) for c in range(6)] for r in range(model.rowCount())]
        files = [row[0] for row in rows]
        assert set(files) == {str(Path("Album") / name) for name in ("ok.jpg", "bad.jpg", "alone.jpg")}
        # Info-bulle complète sur la colonne Fichier
        from PySide6.QtCore import Qt
        tip = model.data(model.index(0, 0), Qt.ItemDataRole.ToolTipRole)
        assert str(tmp_path) in tip
        # Le filtre « erreurs » contient le JSON illisible
        w.cmb_filter.setCurrentIndex(3)
        assert model.rowCount() == 1
        assert model.data(model.index(0, 4)) == "JSON illisible"
        assert "illisible" in model.data(model.index(0, 5))
        # Le résumé cite tous les états
        summary = w.lbl_summary.text()
        assert "sans JSON" in summary and "JSON illisible" in summary and "sans date ni position" in summary
    finally:
        w.close()


def test_window_removed_rows_survive_reanalysis_and_summary(tmp_path, qapp):
    from azimut.modules.takeout.window import TakeoutWindow
    for name in ("a.jpg", "b.jpg"):
        (tmp_path / name).write_bytes(b"x")
        (tmp_path / f"{name}.json").write_text(_json_payload(name), encoding="utf-8")
    w = TakeoutWindow()
    try:
        w._roots = [tmp_path]
        w._items = eng.analyze(tmp_path).items
        w._render()
        w.table.selectRow(0)
        w.btn_remove.click()
        assert [it.path.name for it in w._removed] == ["a.jpg"]
        # Nouvelle analyse (ajout d'un fichier) : la ligne retirée reste retirée.
        (tmp_path / "c.jpg").write_bytes(b"x")
        (tmp_path / "c.jpg.json").write_text(_json_payload("c.jpg"), encoding="utf-8")
        w._on_analyzed(eng.analyze(tmp_path))
        assert {it.path.name for it in w._items} == {"b.jpg", "c.jpg"}
        assert {it.path.name for it in w._removed} == {"a.jpg"}
        # Tout retirer : le résumé le dit au lieu d'affirmer qu'aucun dossier n'est analysé.
        for _ in range(2):
            w.table.selectRow(0)
            w._remove_selected()
        assert w._items == [] and len(w._removed) == 3
        assert "3 fichier(s) retiré(s)" in w.lbl_summary.text()
    finally:
        w.close()


def test_window_confirmation_warns_about_raw_without_backup(tmp_path, qapp, monkeypatch):
    from azimut.modules.takeout import window as win
    from azimut.modules.takeout.window import TakeoutWindow
    raw = tmp_path / "photo.CR2"
    raw.write_bytes(b"x")
    (tmp_path / "photo.CR2.json").write_text(_json_payload("photo.CR2"), encoding="utf-8")
    w = TakeoutWindow()
    seen: list[str] = []
    try:
        monkeypatch.setattr(win.binaries, "require", lambda _name: Path("exiftool"))
        w._roots = [tmp_path]
        w._items = eng.analyze(tmp_path).items
        w._render()

        def no_question(_parent, _icon, _title, text, *_args, **_kwargs):
            seen.append(text)
            from PySide6.QtWidgets import QMessageBox
            return QMessageBox.StandardButton.No

        monkeypatch.setattr(win, "plain_message", no_question)
        w.chk_backup.setChecked(False)
        w.on_run()
        assert seen and "RAW" in seen[0] and "1 fichier" in seen[0]
    finally:
        w.close()


def test_window_render_preserves_selection_and_filter_updates_it(tmp_path, qapp):
    """Un réaffichage ou une application ne doit pas perdre la ligne sélectionnée."""
    from azimut.modules.takeout.window import TakeoutWindow
    for name in ("a.jpg", "b.jpg", "c.jpg"):
        (tmp_path / name).write_bytes(b"x")
        (tmp_path / f"{name}.json").write_text(_json_payload(name), encoding="utf-8")
    w = TakeoutWindow()
    try:
        w._roots = [tmp_path]
        w._items = eng.analyze(tmp_path).items
        w._render()
        names = [w._items[w._visible[r]].path.name for r in range(len(w._visible))]
        target = names.index("b.jpg")
        w.table.selectRow(target)
        assert w.table.selected_rows() == [target]
        w._render()
        assert w.table.selected_rows() == [target]
        # Un changement d'état du même fichier conserve la sélection.
        w._items[w._visible[target]].state = eng.STATE_DONE
        w._render()
        assert w.table.selected_rows() == [target]
        # Un filtre qui masque le fichier sélectionné la retire proprement.
        w.cmb_filter.setCurrentIndex(1)          # « Fichiers prêts » : b.jpg terminé n'y est plus
        assert all(w._items[w._visible[r]].path.name != "b.jpg"
                   for r in range(len(w._visible)))
        assert w.table.selected_rows() == []
    finally:
        w.close()


def test_takeout_filters_wrap_and_sidebar_scrolls(qapp):
    from PySide6.QtWidgets import QScrollArea
    from azimut.modules.takeout.window import TakeoutWindow
    from azimut.ui.flow_layout import FlowLayout
    w = TakeoutWindow()
    try:
        bar = next((lay for lay in w.findChildren(FlowLayout) if lay.indexOf(w.cmb_filter) >= 0), None)
        assert bar is not None
        assert bar.indexOf(w.btn_remove) >= 0 and bar.indexOf(w.btn_clear) >= 0
        assert any(area.isAncestorOf(w.chk_backup) for area in w.findChildren(QScrollArea))
    finally:
        w.close()


def test_takeout_sidebar_and_columns_stay_readable_at_default_and_zoom(qapp):
    """À l'ouverture, les colonnes et le libellé du fuseau tiennent ; à 150 %, le panneau suit."""
    from PySide6.QtTest import QTest
    from azimut.modules.takeout.window import TakeoutWindow
    from azimut.ui.theme import ThemeManager
    w = TakeoutWindow()
    previous_zoom = ThemeManager.instance().zoom()
    try:
        w.resize(1180, 780)
        w.show()
        QTest.qWait(50)
        assert w._side_scroll.horizontalScrollBar().maximum() == 0
        combo = w.cmb_tz
        text = combo.fontMetrics().horizontalAdvance(combo.currentText())
        assert combo.width() >= text + 24
        assert w.table.horizontalScrollBar().maximum() == 0
        state_text = w.table.fontMetrics().horizontalAdvance("JSON sans date ni GPS")
        assert w.table.columnWidth(4) >= state_text

        ThemeManager.instance().set_zoom(1.5)
        w.resize(1440, 960)
        QTest.qWait(100)
        assert w._side_scroll.horizontalScrollBar().maximum() == 0
        assert w._side.width() >= w._side.minimumSizeHint().width()
        text = combo.fontMetrics().horizontalAdvance(combo.currentText())
        assert combo.width() >= text + 24
    finally:
        ThemeManager.instance().set_zoom(previous_zoom)
        w.close()


def test_failed_write_that_changed_file_keeps_undo_record(tmp_path, qapp, monkeypatch):
    """Un échec signalé après mutation partielle ne doit pas effacer l'instantané d'annulation."""
    items = _make_items(tmp_path, 1)
    events: list[object] = []
    store = _OrderStorage(events)
    monkeypatch.setattr(tk, "get_storage", lambda: store)
    monkeypatch.setattr(tk.ApplyWorker, "read_records", _fake_read([]))

    def fail_after_mutation(self, path, tag_args, *, numeric=False, backup=False):
        Path(path).write_bytes(Path(path).read_bytes() + b"mutation")
        return False, "échec simulé après mutation"

    monkeypatch.setattr(tk.ApplyWorker, "write_tags", fail_after_mutation)
    out, _logs = _run_worker(tk.ApplyWorker(Path("exiftool"), items, eng.Options(), roots=[tmp_path]))
    result = out["result"]
    assert result["states"][0][0] == eng.STATE_ERROR
    key = result["key"]
    assert key and key in store.docs
    record = store.docs[key]["files"][0]
    assert record.get("uncertain") is True and record.get("post") is not None
    assert store.parts == {}


@pytest.mark.skipif(sys.platform == "win32", reason="chmod de dossier non pertinent sous Windows")
def test_analyze_and_worker_report_unreadable_folder(tmp_path, qapp):
    (tmp_path / "ok.jpg").write_bytes(b"x")
    (tmp_path / "ok.jpg.json").write_text(_json_payload("ok.jpg"), encoding="utf-8")
    broken = tmp_path / "broken"
    broken.mkdir()
    (broken / "hidden.jpg").write_bytes(b"x")
    os.chmod(broken, 0)
    try:
        if os.access(broken, os.R_OK):
            pytest.skip("droits non applicables sur cette machine")
        seen: list[tuple[Path, OSError]] = []
        analysis = eng.analyze(tmp_path, on_error=lambda p, exc: seen.append((Path(p), exc)))
        assert len(analysis.items) == 1 and any(path == broken for path, _exc in seen)
        _out, logs = _run_worker(tk.AnalyzeWorker([tmp_path], True))
        assert any(level == "WARN" and "Dossier illisible" in text for level, text in logs)
    finally:
        os.chmod(broken, 0o755)


# ── Lot S5 : JSON hostiles, préfixes tronqués et erreurs de format ────────────
def test_sidecar_gps_huge_integer_and_aberrant_altitude_are_ignored():
    sc = eng.parse_sidecar({"geoData": {"latitude": 10**400, "longitude": 1}}, Path("a.json"))
    assert sc is not None and sc.has_gps is False
    sc = eng.parse_sidecar({"geoData": {"latitude": 48.0, "longitude": 2.0, "altitude": 10**400}},
                           Path("a.json"))
    assert sc.has_gps and sc.alt is None
    sc = eng.parse_sidecar({"geoData": {"latitude": 48.0, "longitude": 2.0, "altitude": 1e9}},
                           Path("a.json"))
    assert sc.has_gps and sc.alt is None


def test_year_9999_timestamp_is_ignored():
    assert eng._timestamp({"timestamp": "253402214400"}) is None


def test_longest_truncated_json_prefix_wins_and_unknown_title_is_uncertain(tmp_path):
    name = "PXL_20230101_123456789_longname_abcdefghijklmnopqrstuvwxyz.jpg"
    media = tmp_path / name
    media.write_bytes(b"x")
    short = tmp_path / (name[:31] + ".json")
    long = tmp_path / (name[:40] + ".json")
    short.write_text(json.dumps({"title": "ghost-short.jpg", "photoTakenTime": {"timestamp": str(TAKEN)}}),
                     encoding="utf-8")
    long.write_text(json.dumps({"title": "ghost-long.jpg", "photoTakenTime": {"timestamp": str(TAKEN)}}),
                    encoding="utf-8")
    index = eng.DirIndex(tmp_path)
    assert index.find(media) == long
    assert index.is_uncertain(long)
    item = eng.analyze(tmp_path).items[0]
    assert item.uncertain and "incertain" in item.message


@pytest.mark.skipif(os.name == "nt", reason="chemins POSIX distincts")
def test_common_roots_uses_parent_folders_not_filesystem_root():
    roots = tk._common_roots([Path("/home/alice/a.jpg"), Path("/media/bob/b.jpg")])
    assert Path("/") not in roots
    assert set(roots) == {Path("/home/alice"), Path("/media/bob")}
    assert tk._common_roots([]) == []


def test_oversized_sidecar_title_is_ignored():
    sc = eng.parse_sidecar({"title": "x" * 100000}, Path("a.json"))
    assert sc is not None and sc.title == ""
    sc = eng.parse_sidecar({"title": "x" * 1024}, Path("a.json"))
    assert sc is not None and sc.title == "x" * 1024


def test_apply_worker_refuses_record_error_without_writing(tmp_path, qapp, monkeypatch):
    items = _make_items(tmp_path, 1)
    writes: list[Path] = []

    def read(self, paths, *, numeric=False):
        return [{"SourceFile": str(paths[0]), "File:FileType": "TXT", "File:FileTypeExtension": "txt"}
                for _p in paths]

    monkeypatch.setattr(tk.ApplyWorker, "read_records", read)
    monkeypatch.setattr(tk.ApplyWorker, "write_tags", _fake_write(writes))
    out, _logs = _run_worker(tk.ApplyWorker(Path("exiftool"), items, eng.Options(), roots=[tmp_path]))
    assert out["result"]["states"][0][0] == eng.STATE_ERROR
    assert writes == []
