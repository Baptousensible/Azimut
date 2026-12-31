"""Fiabilité de Tags : GPS complet, empreintes, annulation incrémentale, cibles en attente."""
from __future__ import annotations

import json
import os
import shutil
import stat
import subprocess
from pathlib import Path

import pytest
from PySide6.QtWidgets import QMessageBox

from azimut.core.storage import LocalJsonStorage, get_storage, set_storage
from azimut.core.workers import CancelledError, ProcessResult
from azimut.modules.tags import engine as eng
from azimut.modules.tags import workers as wk
from azimut.modules.tags.engine import TagChange, TagEntry

EXIFTOOL = shutil.which("exiftool")
FFMPEG = shutil.which("ffmpeg")
needs_tools = pytest.mark.skipif(not (EXIFTOOL and FFMPEG), reason="ExifTool et FFmpeg requis")


@pytest.fixture
def store(tmp_path):
    previous = get_storage()
    backend = LocalJsonStorage(tmp_path / "storage")
    set_storage(backend)
    try:
        yield backend
    finally:
        set_storage(previous)


def make_jpeg(path: Path, *, tags: list[str] | None = None) -> Path:
    subprocess.run([FFMPEG, "-y", "-loglevel", "error", "-f", "lavfi", "-i",
                    "color=c=red:s=32x32:d=1", "-frames:v", "1", str(path)], check=True)
    if tags:
        subprocess.run([EXIFTOOL, "-overwrite_original", *tags, str(path)], check=True,
                       capture_output=True)
    return path


def exif(path: Path) -> dict:
    res = subprocess.run([EXIFTOOL, "-json", "-G1", "-a", "-s", "-n", str(path)],
                         capture_output=True, text=True, check=True)
    return json.loads(res.stdout)[0]


def gps_keys(path: Path) -> list[str]:
    return [key for key in exif(path)
            if "gps" in key.lower() and not key.startswith("Composite:")]


def run_sync(worker):
    try:
        return worker.do_work()
    finally:
        worker._cleanup()


# ── Moteur ───────────────────────────────────────────────────────────────────
def test_resolve_changes_gps_covers_exif_xmp_and_quicktime():
    entries = [
        TagEntry("GPS", "GPSLatitude", "48.85"),
        TagEntry("XMP-exif", "GPSLatitude", "48.85"),
        TagEntry("XMP-exif", "GPSLongitude", "2.35"),
        TagEntry("Composite", "GPSPosition", "48.85 N, 2.35 E"),
    ]
    resolved = eng.resolve_changes(".jpg", [TagChange("delete", "GPS:All")], entries=entries)
    tags = [c.tag for c in resolved]
    assert tags[0] == "GPS:All"
    assert "XMP-exif:GPSLatitude" in tags and "XMP-exif:GPSLongitude" in tags
    assert not any(t.startswith("Composite:") for t in tags)
    assert len(tags) == len(set(t.lower() for t in tags))

    qt_entries = [
        TagEntry("ItemList", "GPSCoordinates", "48.85 2.35 35"),
        TagEntry("Keys", "GPSCoordinates", "48.85 2.35 35"),
        TagEntry("UserData", "LocationInformation", "+48.85+2.35+/"),
        TagEntry("XMP-exif", "GPSLatitude", "48.85"),
    ]
    resolved = eng.resolve_changes(".mp4", [TagChange("delete", "GPS:All")], entries=qt_entries)
    tags = [c.tag for c in resolved]
    assert tags == ["GPSCoordinates", "LocationInformation", "XMP-exif:GPSLatitude"]
    resolved = eng.resolve_changes(
        ".mp4", [TagChange("set", "GPSCoordinates", "48.85, 2.35, 35")], entries=qt_entries)
    assert [(c.op, c.tag) for c in resolved] == [
        ("delete", "LocationInformation"), ("delete", "XMP-exif:GPSLatitude"),
        ("set", "GPSCoordinates"),
    ]
    # Sans `entries`, le comportement historique est conservé.
    assert eng.build_tag_args(".jpg", eng.preset_delete_gps()) == ["-GPS:All="]


def test_change_args_exact_preserves_multiline_and_spaces(tmp_path):
    temp_files: list[Path] = []
    try:
        args = eng.change_args_exact([
            TagChange("set", "XMP-dc:Description", "ligne 1\nligne 2\n"),
            TagChange("set", "XMP-dc:Title", "  bords  "),
            TagChange("set", "IFD0:Artist", "Normal"),
            TagChange("delete", "XMP-dc:Subject"),
        ], temp_files)
    finally:
        contents = [p.read_text(encoding="utf-8") for p in temp_files]
        for p in temp_files:
            p.unlink()
    assert len(temp_files) == 2
    assert contents == ["ligne 1\nligne 2\n", "  bords  "]
    assert args[0].startswith("-XMP-dc:Description<=")
    assert args[1].startswith("-XMP-dc:Title<=")
    assert args[2:] == ["-IFD0:Artist=Normal", "-XMP-dc:Subject="]


def test_record_error_detects_text_renamed_jpeg_and_accepts_mislabelled_jpeg(tmp_path):
    assert eng.write_refusal("notes.txt") and "non pris en charge" in eng.write_refusal("notes.txt")
    assert "incohérent" in (eng.record_error("bad.jpg", {
        "File:FileType": "TXT", "File:FileTypeExtension": "txt"}) or "")
    assert eng.record_error("a.jpg", {"File:FileType": "JPEG", "File:FileTypeExtension": "jpg"}) is None
    mislabelled = tmp_path / "photo.heic"
    mislabelled.write_bytes(b"\xff\xd8\xff\xe0" + b"\x00" * 12)
    rec = {"File:FileType": "JPEG", "File:FileTypeExtension": "jpg"}
    assert eng.record_error(mislabelled, rec) is None
    assert eng.record_error("a.txt", {"File:FileType": "TXT", "File:FileTypeExtension": "txt"})
    assert "incohérent" in (eng.record_error("video.jpg", {
        "File:FileType": "MP4", "File:FileTypeExtension": "mp4"}) or "")
    assert eng.record_error("clip.mts", {"File:FileType": "M2T", "File:FileTypeExtension": "m2t"}) is None


def test_record_error_accepts_non_image_mislabelled_and_refuses_matroska(tmp_path):
    mp4_named_heic = tmp_path / "clip.heic"
    mp4_named_heic.write_bytes(b"\x00\x00\x00\x18ftypmp42" + b"\x00" * 12)
    assert eng.record_error(mp4_named_heic, {
        "File:FileType": "MP4", "File:FileTypeExtension": "mp4"}) is None
    mkv_named_mp4 = tmp_path / "clip.mp4"
    mkv_named_mp4.write_bytes(b"\x1a\x45\xdf\xa3" + b"\x00" * 16 + b"matroska")
    message = eng.record_error(mkv_named_mp4, {
        "File:FileType": "Matroska", "File:FileTypeExtension": "mkv"})
    assert "non modifiable" in (message or "")


def test_write_mislabelled_uses_sniffed_extension_and_refuses_matroska(tmp_path, qapp):
    class FakeWorker(wk._ExifToolWorker):
        def __init__(self):
            super().__init__(Path("/usr/bin/exiftool"))
            self.seen: list[Path] = []

        def _write_once(self, path, tag_args, *, numeric, backup):
            self.seen.append(Path(path))
            Path(path).write_bytes(b"written")
            return True, ""

    worker = FakeWorker()
    try:
        path = tmp_path / "photo.mp4"
        path.write_bytes(b"\xff\xd8\xff\xe0" + b"\x00" * 12)
        ok, msg = worker._write_mislabelled(
            path, [], "Error: Not a valid MP4 (looks more like a JPEG)", numeric=False, backup=False)
        assert ok and worker.seen and worker.seen[0].suffix == ".jpg"
        assert "extension .mp4 incohérente" in msg and path.read_bytes() == b"written"

        mkv = tmp_path / "video.mp4"
        original = b"\x1a\x45\xdf\xa3" + b"\x00" * 16 + b"matroska"
        mkv.write_bytes(original)
        ok, msg = worker._write_mislabelled(
            mkv, [], "Error: Not a valid MP4 (looks more like a Matroska)", numeric=False, backup=False)
        assert not ok and "format non modifiable" in msg and mkv.read_bytes() == original
    finally:
        worker._cleanup()


def test_load_undo_record_merges_parts_when_batch_incomplete(tmp_path):
    storage = LocalJsonStorage(tmp_path / "storage")
    key = "20260101-000000-000001"
    storage.save(eng.UNDO_COLLECTION, key, eng.undo_record([], [], complete=False))
    first = {"path": "/x/a.jpg", "index": 1, "before": {"XMP-dc:Title": "A"}}
    second = {"path": "/x/b.jpg", "index": 2, "before": {"XMP-dc:Title": "B"}}
    storage.save(eng.UNDO_PARTS_COLLECTION, eng.undo_part_key(key, 1), {"file": first})
    storage.save(eng.UNDO_PARTS_COLLECTION, eng.undo_part_key(key, 2), {"file": second})
    loaded = eng.load_undo_record(storage, eng.UNDO_COLLECTION, key)
    assert loaded and [f["path"] for f in loaded["files"]] == ["/x/a.jpg", "/x/b.jpg"]
    eng.delete_undo_batch(storage, eng.UNDO_COLLECTION, key)
    assert storage.list_keys(eng.UNDO_COLLECTION) == []
    assert storage.list_keys(eng.UNDO_PARTS_COLLECTION) == []


def test_exec_completed_result_is_kept_when_cancel_arrives_after_completion():
    class MiniWorker(wk._ExifToolWorker):
        def do_work(self):
            return None

    worker = MiniWorker(Path("/usr/bin/exiftool"))
    try:
        def fake_execute(lines, timeout):
            worker._cancel_flag.set()                 # annulation arrivée juste après la commande
            return ProcessResult(0, "ok", "")

        worker._session.execute = fake_execute
        result = worker._exec(["-ver"], 1.0)
        assert result.returncode == 0 and result.stdout == "ok"
        with pytest.raises(CancelledError):
            worker._exec(["-ver"], 1.0)
    finally:
        worker._cleanup()


# ── Workers réels ────────────────────────────────────────────────────────────
@needs_tools
def test_gps_delete_multiline_and_undo_roundtrip(tmp_path, store, qapp):
    exiftool = Path(EXIFTOOL)
    jpg = make_jpeg(tmp_path / "a.jpg", tags=[
        "-GPSLatitude=48.85", "-GPSLatitudeRef=N", "-GPSLongitude=2.35", "-GPSLongitudeRef=E",
        "-XMP-exif:GPSLatitude=48.85", "-XMP-exif:GPSLongitude=2.35",
        "-XMP-dc:Description=old line1\nold line2",
    ])
    assert "XMP-exif:GPSLatitude" in gps_keys(jpg)

    res = run_sync(wk.WriteWorker(exiftool, [jpg], [TagChange("delete", "GPS:All")]))
    assert res["written"] == [jpg] and res["key"]
    assert gps_keys(jpg) == []
    assert store.list_keys(eng.UNDO_COLLECTION) == [res["key"]]
    assert store.list_keys(eng.UNDO_PARTS_COLLECTION) == []       # parties nettoyées après finalisation

    undo1 = run_sync(wk.UndoWorker(exiftool, res["key"]))
    assert undo1["restored"] == [jpg] and undo1["failed"] == 0
    keys = gps_keys(jpg)
    assert "GPS:GPSLatitude" in keys and "XMP-exif:GPSLatitude" in keys

    value = "ligne1\nligne2\nligne3"
    res2 = run_sync(wk.WriteWorker(exiftool, [jpg], [TagChange("set", "XMP-dc:Description", value)]))
    assert res2["written"] == [jpg]
    assert exif(jpg)["XMP-dc:Description"] == value

    undo2 = run_sync(wk.UndoWorker(exiftool, res2["key"]))
    assert undo2["restored"] == [jpg] and undo2["failed"] == 0
    assert exif(jpg)["XMP-dc:Description"] == "old line1\nold line2"


@needs_tools
def test_undo_refuses_file_replaced_since_write(tmp_path, store, qapp):
    exiftool = Path(EXIFTOOL)
    jpg = make_jpeg(tmp_path / "a.jpg")
    res = run_sync(wk.WriteWorker(exiftool, [jpg], [TagChange("set", "XMP-dc:Title", "Nouveau")]))
    assert res["key"]
    replacement = tmp_path / "replacement.jpg"
    shutil.copy2(jpg, replacement)
    os.replace(replacement, jpg)                       # même contenu, nouvelle identité
    undo = run_sync(wk.UndoWorker(exiftool, res["key"]))
    assert undo["restored"] == [] and undo["failed"] == 1 and undo["remaining"] == 1
    assert exif(jpg).get("XMP-dc:Title") == "Nouveau"
    # Un fichier remplacé ne peut pas être restauré sans risque, mais l'instantané est conservé
    # (l'utilisateur peut abandonner explicitement ce lot).
    rec = eng.load_undo_record(store, eng.UNDO_COLLECTION, res["key"])
    assert rec and [f["path"] for f in rec["files"]] == [str(jpg)]
    eng.delete_undo_batch(store, eng.UNDO_COLLECTION, res["key"])
    assert store.list_keys(eng.UNDO_COLLECTION) == []
    assert store.list_keys(eng.UNDO_PARTS_COLLECTION) == []


@needs_tools
def test_undo_recovers_incomplete_batch_from_parts(tmp_path, store, qapp):
    exiftool = Path(EXIFTOOL)
    jpg = make_jpeg(tmp_path / "a.jpg", tags=["-XMP-dc:Title=ancien"])
    st = jpg.stat()
    # Simule un plantage après écriture du fichier mais avant la finalisation du lot.
    subprocess.run([EXIFTOOL, "-overwrite_original", "-XMP-dc:Title=nouveau", str(jpg)],
                   check=True, capture_output=True)
    item = eng.snapshot_record(jpg, st.st_mtime, {"XMP-dc:Title": "ancien"}, [],
                               atime=st.st_atime, post=eng.file_fingerprint(jpg))
    item["index"] = 1
    key = eng.new_undo_key()
    store.save(eng.UNDO_COLLECTION, key, eng.undo_record([], [], complete=False))
    store.save(eng.UNDO_PARTS_COLLECTION, eng.undo_part_key(key, 1), {"file": item})

    undo = run_sync(wk.UndoWorker(exiftool, key))
    assert undo["restored"] == [jpg] and undo["failed"] == 0
    assert exif(jpg).get("XMP-dc:Title") == "ancien"
    assert store.list_keys(eng.UNDO_COLLECTION) == []
    assert store.list_keys(eng.UNDO_PARTS_COLLECTION) == []


@needs_tools
def test_undo_recovers_orphan_parts_without_main_document(tmp_path, store, qapp):
    """Un lot réduit à ses parties (document principal perdu) se restaure et se nettoie."""
    exiftool = Path(EXIFTOOL)
    jpg = make_jpeg(tmp_path / "a.jpg", tags=["-XMP-dc:Title=ancien"])
    st = jpg.stat()
    subprocess.run([EXIFTOOL, "-overwrite_original", "-XMP-dc:Title=nouveau", str(jpg)],
                   check=True, capture_output=True)
    item = eng.snapshot_record(jpg, st.st_mtime, {"XMP-dc:Title": "ancien"}, [],
                               atime=st.st_atime, post=eng.file_fingerprint(jpg))
    item["index"] = 1
    key = eng.new_undo_key()
    store.save(eng.UNDO_PARTS_COLLECTION, eng.undo_part_key(key, 1), {"file": item})
    assert store.list_keys(eng.UNDO_COLLECTION) == []

    undo = run_sync(wk.UndoWorker(exiftool, key))
    assert undo["restored"] == [jpg] and undo["failed"] == 0
    assert exif(jpg).get("XMP-dc:Title") == "ancien"
    assert store.list_keys(eng.UNDO_COLLECTION) == []
    assert store.list_keys(eng.UNDO_PARTS_COLLECTION) == []


@needs_tools
def test_partial_failure_keeps_undo_and_only_writes_valid_file(tmp_path, store, qapp):
    exiftool = Path(EXIFTOOL)
    good = make_jpeg(tmp_path / "good.jpg")
    locked = make_jpeg(tmp_path / "locked.jpg")
    os.chmod(locked, stat.S_IRUSR | stat.S_IRGRP | stat.S_IROTH)
    try:
        res = run_sync(wk.WriteWorker(exiftool, [good, locked],
                                      [TagChange("set", "XMP-dc:Title", "Lot")]))
    finally:
        os.chmod(locked, 0o644)
    assert res["written"] == [good] and res["key"]
    assert exif(good).get("XMP-dc:Title") == "Lot"
    assert exif(locked).get("XMP-dc:Title") is None
    undo = run_sync(wk.UndoWorker(exiftool, res["key"]))
    assert undo["restored"] == [good] and undo["failed"] == 0
    assert exif(good).get("XMP-dc:Title") is None


@needs_tools
def test_write_worker_refuses_when_folder_is_locked(tmp_path, store, qapp, monkeypatch):
    exiftool = Path(EXIFTOOL)
    jpg = make_jpeg(tmp_path / "a.jpg")

    def busy(_folder):
        raise wk.FolderLockError("Le dossier est déjà en cours de traitement.")

    monkeypatch.setattr(wk, "folder_lock", busy)
    res = run_sync(wk.WriteWorker(exiftool, [jpg], [TagChange("set", "XMP-dc:Title", "x")]))
    assert res["written"] == [] and res["key"] is None
    assert exif(jpg).get("XMP-dc:Title") is None


@pytest.mark.skipif(not EXIFTOOL, reason="ExifTool requis")
def test_read_worker_marks_corrupt_jpg_as_error(tmp_path, store, qapp):
    bad = tmp_path / "bad.jpg"
    bad.write_text("ceci n'est pas une image", encoding="utf-8")
    results = run_sync(wk.ReadWorker(Path(EXIFTOOL), [bad], recursive=False))
    assert len(results) == 1 and results[0].path == bad
    assert results[0].error
    assert results[0].entries                 # les tags bruts restent consultables


@needs_tools
def test_delete_all_undo_restores_itemlist_gps_on_mp4(tmp_path, store, qapp):
    exiftool = Path(EXIFTOOL)
    mp4 = tmp_path / "v.mp4"
    subprocess.run([FFMPEG, "-y", "-loglevel", "error", "-f", "lavfi", "-i",
                    "color=c=blue:s=32x32:d=1", "-frames:v", "1", "-c:v", "libx264",
                    "-pix_fmt", "yuv420p", str(mp4)], check=True)
    subprocess.run([EXIFTOOL, "-overwrite_original", "-GPSCoordinates=48.85, 2.35, 35",
                    "-XMP-dc:Title=Bonjour", str(mp4)], check=True, capture_output=True)
    res = run_sync(wk.WriteWorker(exiftool, [mp4], [TagChange("delete", "All")]))
    assert res["written"] == [mp4] and res["key"]
    assert not any("gps" in key.lower() for key in exif(mp4) if not key.startswith("Composite:"))
    undo = run_sync(wk.UndoWorker(exiftool, res["key"]))
    assert undo["restored"] == [mp4] and undo["failed"] == 0
    restored = exif(mp4)
    assert restored.get("ItemList:GPSCoordinates") == "48.85 2.35 35"
    assert restored.get("XMP-dc:Title") == "Bonjour"


@needs_tools
def test_cancelled_undo_can_be_resumed_without_identity_false_positive(tmp_path, store, qapp):
    exiftool = Path(EXIFTOOL)
    jpg = make_jpeg(tmp_path / "a.jpg")
    res = run_sync(wk.WriteWorker(exiftool, [jpg], [TagChange("set", "XMP-dc:Title", "Nouveau")]))
    key = res["key"]
    assert key and exif(jpg).get("XMP-dc:Title") == "Nouveau"

    class CancelDuringUndo(wk.UndoWorker):
        def write_tags(self, path, tag_args, **kwargs):
            super().write_tags(path, tag_args, **kwargs)   # la restauration a bien eu lieu
            raise CancelledError()                         # puis l'utilisateur annule

    first = CancelDuringUndo(exiftool, key)
    try:
        with pytest.raises(CancelledError):
            first.do_work()
    finally:
        first._cleanup()
    assert exif(jpg).get("XMP-dc:Title") is None
    remaining = eng.load_undo_record(store, eng.UNDO_COLLECTION, key)
    assert remaining and remaining["files"] and isinstance(remaining["files"][0].get("post"), dict)
    undo = run_sync(wk.UndoWorker(exiftool, key))
    assert undo["restored"] == [jpg] and undo["failed"] == 0
    assert exif(jpg).get("XMP-dc:Title") is None
    assert store.list_keys(eng.UNDO_COLLECTION) == []


@needs_tools
def test_cancel_after_completed_file_keeps_written_file_and_undo(tmp_path, store, qapp):
    exiftool = Path(EXIFTOOL)
    first = make_jpeg(tmp_path / "f000.jpg")
    second = make_jpeg(tmp_path / "f001.jpg")
    worker = wk.WriteWorker(exiftool, [first, second], [TagChange("set", "XMP-dc:Title", "Annulé")])
    original_execute = worker._session.execute
    fired = {"done": False}

    def execute_then_cancel(lines, timeout=120.0):
        result = original_execute(lines, timeout)
        if not fired["done"] and lines and lines[0] == "-charset":
            fired["done"] = True
            worker.cancel()                       # arrive après la fin réelle de la commande
        return result

    worker._session.execute = execute_then_cancel
    try:
        with pytest.raises(CancelledError):
            worker.do_work()
    finally:
        worker._cleanup()
    res = worker.result
    assert res and res["cancelled"] and res["written"] == [first] and res["key"]
    assert exif(first).get("XMP-dc:Title") == "Annulé"
    assert exif(second).get("XMP-dc:Title") is None
    undo = run_sync(wk.UndoWorker(exiftool, res["key"]))
    assert undo["restored"] == [first] and undo["failed"] == 0
    assert exif(first).get("XMP-dc:Title") is None


# ── Interface : cibles en attente ─────────────────────────────────────────────
def _window(monkeypatch):
    from azimut.core import binaries
    from azimut.core.binaries import BinaryInfo
    from azimut.modules.tags import MODULE
    from azimut.modules.tags.window import TagsWindow

    path = Path("/usr/bin/exiftool")
    monkeypatch.setattr(binaries, "resolve",
                        lambda name, prefs=None: BinaryInfo(name, path, "system", "12.0"))
    monkeypatch.setattr(binaries, "require", lambda name, prefs=None: path)
    return TagsWindow(MODULE)


def _select(window, row: int, qapp) -> None:
    window._files_table.clearSelection()
    window._files_table.selectRow(row)
    qapp.processEvents()


def test_pending_changes_are_scoped_to_their_files_and_survive_partial_write(tmp_path, qapp, monkeypatch):
    import azimut.modules.tags.window as tw

    w = _window(monkeypatch)
    messages: list[str] = []
    monkeypatch.setattr(tw, "plain_message",
                        lambda *args, **kwargs: (messages.append(args[3]), QMessageBox.StandardButton.Ok)[1])
    reloaded: list[Path] = []
    try:
        a, b = tmp_path / "a.jpg", tmp_path / "b.jpg"
        w._on_files_read([
            eng.FileTags(a, entries=[TagEntry("XMP-dc", "Title", "A")]),
            eng.FileTags(b, entries=[TagEntry("XMP-dc", "Title", "B")]),
        ])
        _select(w, 0, qapp)
        w._add_pending([TagChange("set", "XMP-dc:Title", "X")])
        assert w._pending_targets == (a,)
        assert w.run_button.isEnabled()

        _select(w, 1, qapp)
        assert not w._preset_btns[2].isEnabled()       # autre sélection : préréglages bloqués
        w._add_pending([TagChange("set", "EXIF:Make", "Canon")])
        assert [c.tag for c in w._pending] == ["XMP-dc:Title"]
        assert messages and "en attente" in messages[-1]

        w._on_write_done({"written": [], "key": None, "cancelled": True, "targets": [str(a)]})
        assert w._pending and w._pending_targets == (a,)

        monkeypatch.setattr(w, "_reload", lambda paths: reloaded.extend(paths))
        w._on_write_done({"written": [a], "key": "k", "targets": [str(a)]})
        assert w._pending == [] and w._pending_targets == ()
        assert reloaded == [a]
        assert not w.run_button.isEnabled()
    finally:
        w.close()


def test_apply_uses_pending_targets_not_current_selection(tmp_path, qapp, monkeypatch):
    import azimut.modules.tags.window as tw

    w = _window(monkeypatch)
    messages: list[str] = []
    monkeypatch.setattr(tw, "plain_message",
                        lambda *args, **kwargs: (messages.append(args[3]), QMessageBox.StandardButton.Yes)[1])
    try:
        a, b = tmp_path / "a.jpg", tmp_path / "b.jpg"
        w._on_files_read([eng.FileTags(a), eng.FileTags(b)])
        _select(w, 0, qapp)
        w._add_pending([TagChange("set", "XMP-dc:Title", "X")])
        _select(w, 1, qapp)
        captured = []
        monkeypatch.setattr(w, "_ensure_exiftool", lambda: Path("/usr/bin/exiftool"))
        monkeypatch.setattr(w, "run_worker", lambda worker, *args, **kwargs: captured.append(worker))
        w.on_run()
        assert captured and captured[0]._files == [a]
        assert "a.jpg" in messages[-1] and "b.jpg" not in messages[-1]
    finally:
        w.close()


def test_partial_write_keeps_only_remaining_targets(tmp_path, qapp, monkeypatch):
    w = _window(monkeypatch)
    try:
        a, b = tmp_path / "a.jpg", tmp_path / "b.jpg"
        w._on_files_read([eng.FileTags(a), eng.FileTags(b)])
        w._pending = [TagChange("set", "XMP-dc:Title", "X")]
        w._pending_targets = (a, b)
        w._refresh_pending()
        monkeypatch.setattr(w, "_reload", lambda paths: None)
        w._on_write_done({"written": [a], "key": "k", "cancelled": True,
                          "targets": [str(a), str(b)]})
        assert w._pending and w._pending_targets == (b,)
        assert w.run_button.isEnabled()
        w._on_write_done({"written": [b], "key": "k", "targets": [str(b)]})
        assert w._pending == [] and w._pending_targets == ()
    finally:
        w.close()


def test_clearing_files_also_clears_pending_and_targets(tmp_path, qapp, monkeypatch):
    w = _window(monkeypatch)
    try:
        a = tmp_path / "a.jpg"
        w._on_files_read([eng.FileTags(a)])
        _select(w, 0, qapp)
        w._add_pending([TagChange("set", "XMP-dc:Title", "X")])
        assert w._pending and w._pending_targets == (a,)
        w._clear_files()
        assert w._pending == [] and w._pending_targets == ()
        assert w._pending_table.data_model.rowCount() == 0
    finally:
        w.close()


def test_pending_changes_on_ignored_file_are_dropped_after_write(tmp_path, qapp, monkeypatch):
    """Un fichier non modifiable écarté avant écriture ne reste pas ciblé pour toujours."""
    w = _window(monkeypatch)
    try:
        a, b = tmp_path / "a.jpg", tmp_path / "b.jpg"
        w._on_files_read([eng.FileTags(a), eng.FileTags(b)])
        _select(w, 0, qapp)
        w._add_pending([TagChange("set", "XMP-dc:Title", "X")])
        w._pending_targets = (a, b)
        w._refresh_pending()
        monkeypatch.setattr(w, "_reload", lambda paths: None)
        # Le worker n'a reçu que a : b était devenu illisible et a été ignoré.
        w._on_write_done({"written": [a], "key": "k", "targets": [str(a)]})
        assert w._pending == [] and w._pending_targets == ()
    finally:
        w.close()


def test_edit_tag_multiline_scalar_preserves_text_and_spaces(tmp_path, qapp, monkeypatch):
    import azimut.modules.tags.window as tw

    w = _window(monkeypatch)
    try:
        a = tmp_path / "a.jpg"
        w._on_files_read([eng.FileTags(a, entries=[TagEntry("XMP-dc", "Description", "ancien")])])
        _select(w, 0, qapp)
        seen: list[tuple] = []

        def fake(*args):
            seen.append(args)
            return "ligne 1\n  ligne 2  ", True

        monkeypatch.setattr(tw.QInputDialog, "getMultiLineText", fake)
        w._edit_tag(0)
        assert seen and seen[0][2] == "XMP-dc:Description :" and seen[0][3] == "ancien"
        assert w._pending == [TagChange("set", "XMP-dc:Description", "ligne 1\n  ligne 2  ")]
    finally:
        w.close()


def test_edit_tag_list_uses_one_item_per_line_and_keeps_commas(tmp_path, qapp, monkeypatch):
    import azimut.modules.tags.window as tw

    w = _window(monkeypatch)
    try:
        a = tmp_path / "a.jpg"
        entry = TagEntry("XMP-dc", "Subject", "Doe, John, Jane", items=("Doe, John", "Jane"))
        w._on_files_read([eng.FileTags(a, entries=[entry])])
        _select(w, 0, qapp)
        prefilled: list[str] = []
        labels: list[str] = []
        answer = {"text": "Doe, John\nJane"}

        def fake(_parent, _title, label, text):
            prefilled.append(text)
            labels.append(label)
            return answer["text"], True

        monkeypatch.setattr(tw.QInputDialog, "getMultiLineText", fake)
        w._edit_tag(0)
        assert prefilled == ["Doe, John\nJane"] and w._pending == []
        assert labels == ["XMP-dc:Subject :\nUn élément par ligne (les virgules sont conservées)."]
        answer["text"] = "Doe, John\nJane, Jr.\nNouveau"
        w._edit_tag(0)
        assert w._pending == [
            TagChange("set", "XMP-dc:Subject", "Doe, John"),
            TagChange("set", "XMP-dc:Subject", "Jane, Jr."),
            TagChange("set", "XMP-dc:Subject", "Nouveau"),
        ]
    finally:
        w.close()


def test_edit_tag_empty_deletes_and_cancel_changes_nothing(tmp_path, qapp, monkeypatch):
    import azimut.modules.tags.window as tw

    w = _window(monkeypatch)
    try:
        a = tmp_path / "a.jpg"
        w._on_files_read([eng.FileTags(a, entries=[
            TagEntry("XMP-dc", "Title", "T"),
            TagEntry("XMP-dc", "Subject", "a, b", items=("a", "b")),
        ])])
        _select(w, 0, qapp)
        names = [e.full_name for e in w._current_entries]
        i_title, i_subject = names.index("XMP-dc:Title"), names.index("XMP-dc:Subject")
        result = {"value": "T", "ok": False}
        monkeypatch.setattr(tw.QInputDialog, "getMultiLineText",
                            lambda *args: (result["value"], result["ok"]))
        w._edit_tag(i_title)                # annulé
        assert w._pending == []
        result.update(value="   ", ok=True)
        w._edit_tag(i_title)                # vide -> suppression
        assert w._pending == [TagChange("delete", "XMP-dc:Title")]
        w._pending = []
        result.update(value="\n \n", ok=True)
        w._edit_tag(i_subject)              # liste vidée -> suppression
        assert w._pending == [TagChange("delete", "XMP-dc:Subject")]
    finally:
        w.close()


def test_undo_button_lists_orphan_parts_and_undo_uses_orphan_key(tmp_path, store, qapp, monkeypatch):
    """Un lot réduit à ses parties (document principal perdu) reste annulable depuis l'interface."""
    import azimut.modules.tags.window as tw

    key = "20260102-030405-000001"
    item = {"path": str(tmp_path / "a.jpg"), "index": 1, "before": {"XMP-dc:Title": "ancien"}}
    store.save(eng.UNDO_PARTS_COLLECTION, eng.undo_part_key(key, 1), {"file": item})
    w = _window(monkeypatch)
    try:
        assert w._undo_btn.isEnabled()
        messages: list[str] = []
        monkeypatch.setattr(tw, "plain_message",
                            lambda *args, **kwargs: (messages.append(args[3]), QMessageBox.StandardButton.Yes)[1])
        started: list[object] = []
        monkeypatch.setattr(w, "run_worker", lambda worker, **kwargs: started.append(worker))
        w._undo_last()
        assert started and started[0]._key == key and started[0]._collection == eng.UNDO_COLLECTION
        assert messages and "2026-01-02 03:04:05" in messages[0] and "1 fichier" in messages[0]
    finally:
        w.close()


def _fail_undo_for(monkeypatch, target: Path) -> dict[str, bool]:
    """Simule un échec réessayable (disque plein) sur un seul fichier, sans changer son empreinte."""
    real = wk.undo_target_problem
    state = {"fail": True}

    def problem(path: Path, *, need_space: bool) -> str | None:
        if state["fail"] and Path(path) == target:
            return "Espace disque insuffisant pour réécrire le fichier."
        return real(path, need_space=need_space)

    monkeypatch.setattr(wk, "undo_target_problem", problem)
    return state


@needs_tools
def test_partial_undo_keeps_backup_and_can_resume(tmp_path, store, qapp, monkeypatch):
    """L'échec d'annulation sur un fichier ne perd pas sa sauvegarde ; un second essai la restaure."""
    exiftool = Path(EXIFTOOL)
    first = make_jpeg(tmp_path / "a.jpg", tags=["-XMP-dc:Title=avant A"])
    second = make_jpeg(tmp_path / "b.jpg", tags=["-XMP-dc:Title=avant B"])
    res = run_sync(wk.WriteWorker(exiftool, [first, second],
                                  [TagChange("set", "XMP-dc:Title", "après")]))
    key = res["key"]
    assert key and exif(first)["XMP-dc:Title"] == "après" and exif(second)["XMP-dc:Title"] == "après"
    state = _fail_undo_for(monkeypatch, second)
    undo1 = run_sync(wk.UndoWorker(exiftool, key))
    assert undo1["restored"] == [first] and undo1["failed"] == 1 and undo1["remaining"] == 1
    assert exif(first)["XMP-dc:Title"] == "avant A"
    assert exif(second)["XMP-dc:Title"] == "après"
    rec = eng.load_undo_record(store, eng.UNDO_COLLECTION, key)
    assert rec and [f["path"] for f in rec["files"]] == [str(second)]
    assert rec["files"][0]["before"].get("XMP-dc:Title") == "avant B"
    assert store.list_keys(eng.UNDO_PARTS_COLLECTION) == []

    state["fail"] = False
    undo2 = run_sync(wk.UndoWorker(exiftool, key))
    assert undo2["restored"] == [second] and undo2["failed"] == 0 and undo2["remaining"] == 0
    assert exif(second)["XMP-dc:Title"] == "avant B"
    assert store.list_keys(eng.UNDO_COLLECTION) == []
    assert store.list_keys(eng.UNDO_PARTS_COLLECTION) == []


@needs_tools
def test_partial_undo_of_incomplete_batch_keeps_remaining_backup(tmp_path, store, qapp, monkeypatch):
    """Lot interrompu (parties) : l'échec partiel conserve la partie restante dans le document principal."""
    exiftool = Path(EXIFTOOL)
    first = make_jpeg(tmp_path / "a.jpg", tags=["-XMP-dc:Title=avant A"])
    second = make_jpeg(tmp_path / "b.jpg", tags=["-XMP-dc:Title=avant B"])
    records = []
    for index, path, old in ((1, first, "avant A"), (2, second, "avant B")):
        st = path.stat()
        subprocess.run([EXIFTOOL, "-overwrite_original", "-XMP-dc:Title=apres", str(path)],
                       check=True, capture_output=True)
        item = eng.snapshot_record(path, st.st_mtime, {"XMP-dc:Title": old}, [],
                                   atime=st.st_atime, post=eng.file_fingerprint(path))
        item["index"] = index
        records.append(item)
    key = eng.new_undo_key()
    store.save(eng.UNDO_COLLECTION, key, eng.undo_record([], [], complete=False))
    for index, item in enumerate(records, 1):
        store.save(eng.UNDO_PARTS_COLLECTION, eng.undo_part_key(key, index), {"file": item})
    state = _fail_undo_for(monkeypatch, second)
    undo1 = run_sync(wk.UndoWorker(exiftool, key))
    assert undo1["restored"] == [first] and undo1["failed"] == 1 and undo1["remaining"] == 1
    assert exif(first)["XMP-dc:Title"] == "avant A"
    assert exif(second)["XMP-dc:Title"] == "apres"
    rec = eng.load_undo_record(store, eng.UNDO_COLLECTION, key)
    assert rec and rec.get("complete") is True
    assert [f["path"] for f in rec["files"]] == [str(second)]
    assert rec["files"][0]["before"].get("XMP-dc:Title") == "avant B"
    assert store.list_keys(eng.UNDO_PARTS_COLLECTION) == []
    state["fail"] = False
    undo2 = run_sync(wk.UndoWorker(exiftool, key))
    assert undo2["restored"] == [second] and undo2["failed"] == 0
    assert exif(second)["XMP-dc:Title"] == "avant B"
    assert store.list_keys(eng.UNDO_COLLECTION) == []


def test_load_undo_record_recovers_parts_without_main(tmp_path):
    """Un document principal perdu ne rend pas orphelines les parties déjà écrites."""
    storage = LocalJsonStorage(tmp_path / "storage")
    key = "20260101-000000-000001"
    item = {"path": "/x/a.jpg", "index": 1, "before": {"XMP-dc:Title": "A"}}
    storage.save(eng.UNDO_PARTS_COLLECTION, eng.undo_part_key(key, 1), {"file": item})
    loaded = eng.load_undo_record(storage, eng.UNDO_COLLECTION, key)
    assert loaded and [f["path"] for f in loaded["files"]] == ["/x/a.jpg"]
    assert eng.load_undo_record(storage, eng.UNDO_COLLECTION, "absent") is None


def test_delete_undo_batch_keeps_main_when_part_survives(tmp_path):
    """Si une partie résiste à la suppression, le document principal reste lisible."""
    class StubbornStorage(LocalJsonStorage):
        def delete(self, collection, key):
            if collection == eng.UNDO_PARTS_COLLECTION:
                return                                    # simule une suppression impossible
            super().delete(collection, key)

    storage = StubbornStorage(tmp_path / "storage")
    key = "20260101-000000-000002"
    item = {"path": "/x/a.jpg", "index": 1, "before": {"XMP-dc:Title": "A"}}
    storage.save(eng.UNDO_COLLECTION, key, eng.undo_record([item], []))
    storage.save(eng.UNDO_PARTS_COLLECTION, eng.undo_part_key(key, 1), {"file": item})
    eng.delete_undo_batch(storage, eng.UNDO_COLLECTION, key)
    assert storage.load(eng.UNDO_COLLECTION, key) is not None
    assert eng.load_undo_record(storage, eng.UNDO_COLLECTION, key)["files"] == [item]


def test_session_pump_signals_oversized_line_and_stops_queue():
    import io
    import queue
    import threading

    lines: queue.Queue = queue.Queue()
    wk._ExifToolSession._pump(io.BytesIO(b"x" * 64 + b"\n"), lines, max_line=16)
    assert lines.get_nowait() is wk._SESSION_LINE_OVERFLOW

    truncated: queue.Queue = queue.Queue()
    wk._ExifToolSession._pump(io.BytesIO(b"y" * 64 + b"\n"), truncated, max_line=16,
                              truncate=True)
    assert truncated.get_nowait() == "y" * 16

    full: queue.Queue = queue.Queue(maxsize=1)
    assert wk._ExifToolSession._put(full, "a", threading.Event()) is True
    stop = threading.Event()
    stop.set()
    assert wk._ExifToolSession._put(full, "b", stop) is False


def test_failed_write_that_changed_file_keeps_undo_record(tmp_path, store, qapp, monkeypatch):
    target = tmp_path / "a.jpg"
    target.write_bytes(b"contenu initial")
    writes: list[Path] = []

    def read(self, paths, *, numeric=False):
        return [{"SourceFile": str(paths[0]), "File:FileType": "JPEG",
                 "File:FileTypeExtension": "jpg", "XMP-dc:Title": "ancien"}]

    def write(self, path, tag_args, *, numeric=False, backup=False):
        writes.append(Path(path))
        Path(path).write_bytes(Path(path).read_bytes() + b"mutation")
        return False, "échec simulé après mutation"

    monkeypatch.setattr(wk.WriteWorker, "read_records", read)
    monkeypatch.setattr(wk.WriteWorker, "write_tags", write)
    res = run_sync(wk.WriteWorker(Path("/usr/bin/exiftool"), [target],
                                  [TagChange("set", "XMP-dc:Title", "nouveau")]))
    assert writes == [target] and res["key"]
    assert store.list_keys(eng.UNDO_COLLECTION) == [res["key"]]
    assert store.list_keys(eng.UNDO_PARTS_COLLECTION) == []
    record = eng.load_undo_record(store, eng.UNDO_COLLECTION, res["key"])
    assert record and record["files"][0].get("uncertain") is True
    assert record["files"][0].get("post") is not None


def test_failed_write_that_left_file_intact_drops_undo(tmp_path, store, qapp, monkeypatch):
    target = tmp_path / "b.jpg"
    target.write_bytes(b"contenu initial")

    def read(self, paths, *, numeric=False):
        return [{"SourceFile": str(paths[0]), "File:FileType": "JPEG",
                 "File:FileTypeExtension": "jpg", "XMP-dc:Title": "ancien"}]

    def write(self, path, tag_args, *, numeric=False, backup=False):
        return False, "refus sans mutation"

    monkeypatch.setattr(wk.WriteWorker, "read_records", read)
    monkeypatch.setattr(wk.WriteWorker, "write_tags", write)
    res = run_sync(wk.WriteWorker(Path("/usr/bin/exiftool"), [target],
                                  [TagChange("set", "XMP-dc:Title", "nouveau")]))
    assert res["written"] == [] and res["key"] is None
    assert store.list_keys(eng.UNDO_COLLECTION) == []
    assert store.list_keys(eng.UNDO_PARTS_COLLECTION) == []


def test_failed_undo_write_that_mutated_file_can_resume(tmp_path, store, qapp, monkeypatch):
    target = tmp_path / "a.jpg"
    target.write_bytes(b"contenu initial")
    st = target.stat()
    key = eng.new_undo_key()
    item = eng.snapshot_record(target, st.st_mtime, {"XMP-dc:Title": "ancien"}, [],
                               atime=st.st_atime, post=eng.file_fingerprint(target))
    item["index"] = 1
    store.save(eng.UNDO_COLLECTION, key, eng.undo_record([item], [], complete=True))
    state = {"fail": True}

    def write(self, path, tag_args, *, numeric=False, backup=False):
        if state["fail"]:
            Path(path).write_bytes(Path(path).read_bytes() + b"mutation")
            return False, "échec simulé après mutation"
        return True, ""

    monkeypatch.setattr(wk.UndoWorker, "write_tags", write)

    def read(self, paths, *, numeric=False):
        return [{"XMP-dc:Title": "ancien"} for _p in paths]

    monkeypatch.setattr(wk.UndoWorker, "read_records", read)
    first = run_sync(wk.UndoWorker(Path("/usr/bin/exiftool"), key))
    assert first["restored"] == [] and first["failed"] == 1 and first["remaining"] == 1
    saved = eng.load_undo_record(store, eng.UNDO_COLLECTION, key)
    assert saved and eng.fingerprint_matches(saved["files"][0].get("post"),
                                              eng.file_fingerprint(target))
    state["fail"] = False
    second = run_sync(wk.UndoWorker(Path("/usr/bin/exiftool"), key))
    assert second["restored"] == [target] and second["failed"] == 0 and second["remaining"] == 0
    assert store.list_keys(eng.UNDO_COLLECTION) == []


def test_next_undo_batch_cleans_unreadable_orphan_parts(tmp_path):
    """Des parties orphelines illisibles ne doivent pas bloquer le bouton « Annuler »."""
    storage = LocalJsonStorage(tmp_path / "storage")
    key = "20260103-040506-000001"
    part = storage.path_for(eng.UNDO_PARTS_COLLECTION, eng.undo_part_key(key, 1))
    part.parent.mkdir(parents=True, exist_ok=True)
    part.write_text("[1, 2, 3]", encoding="utf-8")
    assert eng.list_undo_keys(storage, eng.UNDO_COLLECTION) == [key]
    assert eng.next_undo_batch(storage, eng.UNDO_COLLECTION) is None
    assert not part.exists()
    assert eng.list_undo_keys(storage, eng.UNDO_COLLECTION) == []


def test_next_undo_batch_cleans_incomplete_main_with_unreadable_parts(tmp_path):
    """Un lot incomplet sans fichier exploitable est nettoyé, sans boucler sur « Rien à annuler »."""
    storage = LocalJsonStorage(tmp_path / "storage")
    key = "20260103-040506-000003"
    storage.save(eng.UNDO_COLLECTION, key, eng.undo_record([], [], complete=False))
    part = storage.path_for(eng.UNDO_PARTS_COLLECTION, eng.undo_part_key(key, 1))
    part.parent.mkdir(parents=True, exist_ok=True)
    part.write_text("pas du json", encoding="utf-8")
    assert eng.next_undo_batch(storage, eng.UNDO_COLLECTION) is None
    assert storage.list_keys(eng.UNDO_COLLECTION) == []
    assert not part.exists()
    assert eng.list_undo_keys(storage, eng.UNDO_COLLECTION) == []


def test_undo_last_cleans_unreadable_orphan_and_disables_button(tmp_path, store, qapp, monkeypatch):
    import azimut.modules.tags.window as tw

    key = "20260103-040506-000002"
    part = store.path_for(eng.UNDO_PARTS_COLLECTION, eng.undo_part_key(key, 1))
    part.parent.mkdir(parents=True, exist_ok=True)
    part.write_text("[1, 2, 3]", encoding="utf-8")
    w = _window(monkeypatch)
    try:
        calls: list[tuple[str, str]] = []

        class FakeMessageBox:
            @staticmethod
            def information(_parent, title, text):
                calls.append((title, text))

        monkeypatch.setattr(tw, "QMessageBox", FakeMessageBox)
        assert w._undo_btn.isEnabled()
        w._undo_last()
        assert calls and calls[0][0] == "Rien à annuler"
        assert not part.exists()
        assert not w._undo_btn.isEnabled()
    finally:
        w.close()


@needs_tools
def test_write_worker_preset_gps_on_mislabelled_files_and_undo(tmp_path, store, qapp):
    """GPS virtuel écrit selon le contenu réel (image ou vidéo) puis annulable."""
    exiftool = Path(EXIFTOOL)
    photo = make_jpeg(tmp_path / "photo.jpg")
    mislabeled_image = tmp_path / "photo.mp4"
    os.replace(photo, mislabeled_image)
    mp4 = tmp_path / "clip.mp4"
    subprocess.run([FFMPEG, "-y", "-loglevel", "error", "-f", "lavfi", "-i",
                    "color=c=blue:s=32x32:d=1", "-frames:v", "1", "-c:v", "libx264",
                    "-pix_fmt", "yuv420p", str(mp4)], check=True)
    mislabeled_video = tmp_path / "clip.heic"
    os.replace(mp4, mislabeled_video)

    res = run_sync(wk.WriteWorker(exiftool, [mislabeled_image, mislabeled_video],
                                  eng.preset_set_gps(48.85, 2.35, 35)))
    assert res["written"] == [mislabeled_image, mislabeled_video] and res["key"], res
    assert any("GPSLatitude" in key and not key.startswith("Composite:")
               for key in exif(mislabeled_image))
    assert any("GPSCoordinates" in key for key in exif(mislabeled_video))

    undo = run_sync(wk.UndoWorker(exiftool, res["key"]))
    assert undo["restored"] == [mislabeled_image, mislabeled_video] and undo["failed"] == 0, undo
    assert gps_keys(mislabeled_image) == []
    assert gps_keys(mislabeled_video) == []


@needs_tools
def test_write_worker_refuses_unchanged_exiftool_result(tmp_path, store, qapp):
    """« 1 image files unchanged » n'est pas un succès : une vidéo mal étiquetée reste intacte."""
    exiftool = Path(EXIFTOOL)
    mp4 = tmp_path / "clip.mp4"
    subprocess.run([FFMPEG, "-y", "-loglevel", "error", "-f", "lavfi", "-i",
                    "color=c=blue:s=32x32:d=1", "-frames:v", "1", "-c:v", "libx264",
                    "-pix_fmt", "yuv420p", str(mp4)], check=True)
    mislabeled = tmp_path / "clip.heic"
    os.replace(mp4, mislabeled)
    before = mislabeled.read_bytes()
    worker = wk.ExifToolWorker(exiftool)
    try:
        ok, msg = worker.write_tags(mislabeled, ["-GPS:All=", "-GPS:GPSLatitude=48.85"])
    finally:
        worker._cleanup()
    assert not ok and "aucune écriture" in msg
    assert mislabeled.read_bytes() == before


# ── Lot S5 : annulations multiples, restauration vérifiée, sauvegarde ─────────
@needs_tools
def test_two_successive_applications_can_be_undone_in_order(tmp_path, store, qapp):
    exiftool = Path(EXIFTOOL)
    jpg = make_jpeg(tmp_path / "a.jpg", tags=["-XMP-dc:Title=initial"])
    first = run_sync(wk.WriteWorker(exiftool, [jpg], [TagChange("set", "XMP-dc:Title", "A")]))
    second = run_sync(wk.WriteWorker(exiftool, [jpg], [TagChange("set", "XMP-dc:Title", "B")]))
    assert first["written"] == [jpg] and second["written"] == [jpg]
    assert first["key"] and second["key"] and first["key"] != second["key"]
    undo_second = run_sync(wk.UndoWorker(exiftool, second["key"]))
    assert undo_second["restored"] == [jpg] and undo_second["remaining"] == 0, undo_second
    assert exif(jpg).get("XMP-dc:Title") == "A"
    undo_first = run_sync(wk.UndoWorker(exiftool, first["key"]))
    assert undo_first["restored"] == [jpg] and undo_first["remaining"] == 0, undo_first
    assert exif(jpg).get("XMP-dc:Title") == "initial"


@needs_tools
def test_undo_refusal_after_chmod_keeps_undo_record(tmp_path, store, qapp):
    exiftool = Path(EXIFTOOL)
    jpg = make_jpeg(tmp_path / "a.jpg", tags=["-XMP-dc:Title=initial"])
    res = run_sync(wk.WriteWorker(exiftool, [jpg], [TagChange("set", "XMP-dc:Title", "Nouveau")]))
    assert res["written"] == [jpg]
    os.chmod(jpg, 0o600)
    try:
        undo = run_sync(wk.UndoWorker(exiftool, res["key"]))
        assert undo["restored"] == [] and undo["failed"] == 1 and undo["remaining"] == 1
        saved = eng.load_undo_record(store, eng.UNDO_COLLECTION, res["key"])
        assert saved and [item["path"] for item in saved["files"]] == [str(jpg)]
    finally:
        os.chmod(jpg, 0o644)


@needs_tools
def test_partial_restore_is_kept_and_warning_logged(tmp_path, store, qapp, monkeypatch):
    exiftool = Path(EXIFTOOL)
    jpg = make_jpeg(tmp_path / "a.jpg", tags=["-XMP-dc:Title=ancien"])
    res = run_sync(wk.WriteWorker(exiftool, [jpg], [TagChange("set", "XMP-dc:Title", "nouveau")]))
    assert res["written"] == [jpg]

    def partial(self, path, tag_args, *, numeric=False, backup=False):
        return True, "Warning: Sorry, XMP.test is not writable"

    original = wk.UndoWorker.write_tags
    monkeypatch.setattr(wk.UndoWorker, "write_tags", partial)
    worker = wk.UndoWorker(exiftool, res["key"])
    logs: list[tuple[str, str]] = []
    worker.log.connect(lambda level, text: logs.append((level, text)))
    try:
        undo = worker.do_work()
    finally:
        worker._cleanup()
    assert undo["restored"] == [] and undo["failed"] == 1 and undo["remaining"] == 1
    assert any("Warning:" in text for _level, text in logs)
    saved = eng.load_undo_record(store, eng.UNDO_COLLECTION, res["key"])
    assert saved and saved["files"]
    monkeypatch.setattr(wk.UndoWorker, "write_tags", original)
    second = run_sync(wk.UndoWorker(exiftool, res["key"]))
    assert second["restored"] == [jpg] and second["remaining"] == 0
    assert exif(jpg).get("XMP-dc:Title") == "ancien"


@needs_tools
def test_delete_all_forces_original_backup(tmp_path, store, qapp):
    exiftool = Path(EXIFTOOL)
    jpg = make_jpeg(tmp_path / "a.jpg", tags=["-XMP-dc:Title=Bonjour", "-IFD0:Artist=Moi"])
    res = run_sync(wk.WriteWorker(exiftool, [jpg], [TagChange("delete", "All")], backup=False))
    assert res["written"] == [jpg], res
    assert Path(f"{jpg}_original").is_file()


def test_write_timeout_scales_with_size_and_cleans_temp(tmp_path, monkeypatch):
    assert wk.write_timeout_for_size(10 * 1024**3) > 120.0
    source = tmp_path / "big.jpg"
    source.write_bytes(b"x")
    real_stat = Path.stat

    def fake_stat(path, *args, **kwargs):
        st = real_stat(path, *args, **kwargs)
        if path == source:
            return os.stat_result((*st[:6], 10 * 1024**3, *st[7:10]))
        return st

    monkeypatch.setattr(Path, "stat", fake_stat)
    temp = Path(f"{source}_exiftool_tmp")

    class TimeoutWorker(wk.ExifToolWorker):
        def __init__(self, exiftool):
            super().__init__(exiftool)
            self.timeouts: list[float] = []

        def _exec(self, lines, timeout):
            self.timeouts.append(timeout)
            temp.write_bytes(b"reste")
            return ProcessResult(-1, "", "", timed_out=True)

    worker = TimeoutWorker(Path("/usr/bin/exiftool"))
    try:
        ok, msg = worker._write_once(source, ["-XMP-dc:Title=x"], numeric=True, backup=False)
        assert not ok and "délai" in msg
        assert worker.timeouts and worker.timeouts[0] > 120.0
        assert not temp.exists()
    finally:
        worker._cleanup()


@pytest.mark.skipif(os.name == "nt", reason="script exécutable POSIX")
def test_session_drains_heavy_stderr_without_timeout(tmp_path, qapp):
    import sys
    script = tmp_path / "fake_exiftool.py"
    script.write_text(
        f"#!{sys.executable}\nimport sys\n"
        "for line in sys.stdin:\n"
        "    if line.strip() == '-execute':\n"
        "        sys.stderr.write(''.join(f'Warning: ligne {i}\\n' for i in range(10000)))\n"
        "        sys.stderr.flush()\n"
        "        sys.stdout.write('{ready}\\n')\n"
        "        sys.stdout.flush()\n", encoding="utf-8")
    script.chmod(0o755)
    worker = wk.ExifToolWorker(script)
    try:
        res = worker._session.execute(["-ver"], timeout=8.0)
        assert not res.timed_out and res.returncode == 0
    finally:
        worker._cleanup()


def test_mislabelled_write_refuses_symlink_backup_and_keeps_original(tmp_path, qapp):
    class FakeWorker(wk.ExifToolWorker):
        def _write_once(self, path, tag_args, *, numeric, backup):
            Path(path).write_bytes(b"written")
            return True, ""

    worker = FakeWorker(Path("/usr/bin/exiftool"))
    try:
        path = tmp_path / "photo.heic"
        content = b"\xff\xd8\xff\xe0" + b"\x00" * 64
        path.write_bytes(content)
        victim = tmp_path / "victim.bin"
        victim.write_bytes(b"intact")
        original = Path(f"{path}_original")
        try:
            original.symlink_to(victim)
        except OSError:
            pytest.skip("liens symboliques indisponibles")
        ok, msg = worker._write_mislabelled(path, [], "Error: File format error", numeric=False, backup=True)
        assert ok is False
        assert "non ordinaire" in msg and "non sauvegardé" in msg
        assert path.read_bytes() == content and victim.read_bytes() == b"intact"
        assert not list(tmp_path.glob(".azimut-tmp-*"))
    finally:
        worker._cleanup()


@needs_tools
def test_undo_chain_updates_older_takeout_batch_across_collections(tmp_path, store, qapp):
    """Une annulation Tags doit reporter sa nouvelle empreinte sur un lot Takeout antérieur."""
    from azimut.modules.takeout import engine as takeout_eng
    from azimut.modules.takeout import workers as takeout_wk

    exiftool = Path(EXIFTOOL)
    jpg = make_jpeg(tmp_path / "a.jpg", tags=["-XMP-dc:Title=initial"])
    (tmp_path / "a.jpg.json").write_text(json.dumps({
        "title": "a.jpg", "photoTakenTime": {"timestamp": "1600000000"}}), encoding="utf-8")
    items = takeout_eng.analyze(tmp_path).items
    assert len(items) == 1 and items[0].state == takeout_eng.STATE_READY
    applied = run_sync(takeout_wk.ApplyWorker(
        exiftool, items, takeout_eng.Options(write_gps=False, align_mtime=False, backup=False)))
    assert applied["states"][0][0] == takeout_eng.STATE_DONE and applied["key"], applied
    assert "ExifIFD:DateTimeOriginal" in exif(jpg)

    tagged = run_sync(wk.WriteWorker(exiftool, [jpg], [TagChange("set", "XMP-dc:Title", "modifié")]))
    assert tagged["written"] == [jpg] and tagged["key"]
    assert store.list_keys(takeout_eng.UNDO_COLLECTION) == [applied["key"]]
    assert store.list_keys(eng.UNDO_COLLECTION) == [tagged["key"]]

    undo_tags = run_sync(wk.UndoWorker(exiftool, tagged["key"]))
    assert undo_tags["restored"] == [jpg] and undo_tags["failed"] == 0, undo_tags
    assert exif(jpg).get("XMP-dc:Title") == "initial"
    updated = eng.load_undo_record(store, takeout_eng.UNDO_COLLECTION, applied["key"])
    assert updated and eng.fingerprint_matches(updated["files"][0].get("post"), eng.file_fingerprint(jpg))

    undo_takeout = run_sync(takeout_wk.TakeoutUndoWorker(exiftool, applied["key"]))
    assert undo_takeout["restored"] == [jpg] and undo_takeout["failed"] == 0, undo_takeout
    assert "ExifIFD:DateTimeOriginal" not in exif(jpg)
    assert exif(jpg).get("XMP-dc:Title") == "initial"


def _region_info(path: Path) -> dict | None:
    res = subprocess.run([EXIFTOOL, "-json", "-G1", "-a", "-s", "-n", "-struct", str(path)],
                         capture_output=True, text=True, check=True)
    return json.loads(res.stdout)[0].get("XMP-mwg-rs:RegionInfo")


def _make_two_regions_jpeg(path: Path) -> dict:
    jpg = make_jpeg(path)
    subprocess.run([
        EXIFTOOL, "-overwrite_original",
        "-XMP-mwg-rs:RegionInfo={AppliedToDimensions={W=32,H=32,Unit=pixel},"
        "RegionList=[{Type=Face,Area={X=0.2,Y=0.3,W=0.1,H=0.1,Unit=normalized}},"
        "{Name=Bob,Type=Face,Area={X=0.7,Y=0.8,W=0.1,H=0.1,Unit=normalized}}]}",
        str(jpg)], check=True, capture_output=True)
    info = _region_info(jpg)
    assert info and "Name" not in info["RegionList"][0] and info["RegionList"][1]["Name"] == "Bob"
    return info


@needs_tools
def test_delete_all_undo_preserves_xmp_structure_fields_exactly(tmp_path, store, qapp):
    """Deux zones dont la première sans nom : l'annulation ne déplace pas « Bob » dans la première."""
    exiftool = Path(EXIFTOOL)
    jpg = make_jpeg(tmp_path / "faces.jpg")
    before = _make_two_regions_jpeg(jpg)
    res = run_sync(wk.WriteWorker(exiftool, [jpg], eng.preset_delete_all(), backup=False))
    assert res["written"] == [jpg], res
    assert Path(f"{jpg}_original").is_file()
    undo = run_sync(wk.UndoWorker(exiftool, res["key"]))
    assert undo["restored"] == [jpg] and undo["failed"] == 0, undo
    assert _region_info(jpg) == before


@needs_tools
def test_set_flat_field_in_xmp_structure_then_undo_restores_structure(tmp_path, store, qapp):
    """Un set sur un champ plat d'une structure XMP ne doit pas la corrompre après annulation."""
    exiftool = Path(EXIFTOOL)
    jpg = make_jpeg(tmp_path / "faces.jpg")
    before = _make_two_regions_jpeg(jpg)
    res = run_sync(wk.WriteWorker(exiftool, [jpg],
                                  [TagChange("set", "XMP-mwg-rs:RegionAreaX", "0.5")]))
    assert res["written"] == [jpg], res
    undo = run_sync(wk.UndoWorker(exiftool, res["key"]))
    assert undo["restored"] == [jpg] and undo["failed"] == 0, undo
    assert _region_info(jpg) == before


@needs_tools
def test_delete_xmp_all_undo_restores_every_xmp_group(tmp_path, store, qapp):
    """« XMP:All » efface toute la famille XMP : l'annulation doit tout rétablir."""
    exiftool = Path(EXIFTOOL)
    jpg = make_jpeg(tmp_path / "faces.jpg")
    before_struct = _make_two_regions_jpeg(jpg)
    subprocess.run([EXIFTOOL, "-overwrite_original", "-XMP-dc:Title=MonTitre", "-XMP-xmp:Rating=3",
                    str(jpg)], check=True, capture_output=True)
    assert exif(jpg).get("XMP-dc:Title") == "MonTitre" and str(exif(jpg).get("XMP-xmp:Rating")) == "3"
    res = run_sync(wk.WriteWorker(exiftool, [jpg], [TagChange("delete", "XMP:All")], backup=False))
    assert res["written"] == [jpg], res
    assert Path(f"{jpg}_original").is_file()
    assert not any(key.startswith("XMP-") for key in exif(jpg))
    undo = run_sync(wk.UndoWorker(exiftool, res["key"]))
    assert undo["restored"] == [jpg] and undo["failed"] == 0, undo
    assert _region_info(jpg) == before_struct
    assert exif(jpg).get("XMP-dc:Title") == "MonTitre" and str(exif(jpg).get("XMP-xmp:Rating")) == "3"


@needs_tools
def test_delete_touching_xmp_structure_forces_original_backup_and_undo(tmp_path, store, qapp):
    """Supprimer un champ d'une structure XMP garde une copie « _original » et s'annule fidèlement."""
    exiftool = Path(EXIFTOOL)
    jpg = make_jpeg(tmp_path / "faces.jpg")
    before = _make_two_regions_jpeg(jpg)
    res = run_sync(wk.WriteWorker(exiftool, [jpg],
                                  [TagChange("delete", "XMP-mwg-rs:RegionName")], backup=False))
    assert res["written"] == [jpg], res
    assert Path(f"{jpg}_original").is_file()
    assert "Name" not in _region_info(jpg)["RegionList"][1]
    undo = run_sync(wk.UndoWorker(exiftool, res["key"]))
    assert undo["restored"] == [jpg] and undo["failed"] == 0, undo
    assert _region_info(jpg) == before


@needs_tools
def test_write_then_undo_removes_exif_created_from_unqualified_date(tmp_path, store, qapp):
    """ExifTool crée ExifIFD:CreateDate lors d'une écriture sans groupe : l'annulation doit le retirer."""
    exiftool = Path(EXIFTOOL)
    jpg = make_jpeg(tmp_path / "date.jpg", tags=["-XMP-xmp:CreateDate=2020:01:01 00:00:00"])
    res = run_sync(wk.WriteWorker(exiftool, [jpg], eng.preset_set_date("2021:02:03 04:05:06")))
    assert res["written"] == [jpg], res
    assert exif(jpg).get("ExifIFD:CreateDate") is not None
    undo = run_sync(wk.UndoWorker(exiftool, res["key"]))
    assert undo["restored"] == [jpg] and undo["failed"] == 0, undo
    restored = exif(jpg)
    assert "ExifIFD:CreateDate" not in restored
    assert restored.get("XMP-xmp:CreateDate") == "2020:01:01 00:00:00"


def test_mislabelled_copy_failure_removes_partial_temp(tmp_path, qapp, monkeypatch):
    class FakeWorker(wk.ExifToolWorker):
        pass

    worker = FakeWorker(Path("/usr/bin/exiftool"))
    try:
        path = tmp_path / "photo.heic"
        content = b"\xff\xd8\xff\xe0" + b"\x00" * 64
        path.write_bytes(content)

        def fail(_src, _dst):
            raise OSError("disque plein")

        monkeypatch.setattr(wk.shutil, "copyfileobj", fail)
        ok, msg = worker._write_mislabelled(path, [], "Error: File format error",
                                            numeric=False, backup=False)
        assert ok is False and "copie temporaire impossible" in msg
        assert path.read_bytes() == content
        assert not list(tmp_path.glob(".azimut-tmp-*"))
    finally:
        worker._cleanup()


def test_tags_window_offers_explicit_abandon_of_blocked_batch(tmp_path, store, qapp, monkeypatch):
    import azimut.modules.tags.window as tw

    key = "20260104-060708-000001"
    item = {"path": str(tmp_path / "a.jpg"), "index": 1, "before": {"XMP-dc:Title": "A"}}
    store.save(eng.UNDO_COLLECTION, key, eng.undo_record([item], [], complete=True))
    w = _window(monkeypatch)
    try:
        monkeypatch.setattr(tw, "plain_message", lambda *args, **kwargs: QMessageBox.StandardButton.Yes)
        w._undo_key = key
        w._on_undo_done({"restored": [], "failed": 1, "failed_paths": [str(tmp_path / "a.jpg")],
                         "remaining": 1})
        assert eng.load_undo_record(store, eng.UNDO_COLLECTION, key) is None
        assert store.list_keys(eng.UNDO_COLLECTION) == []
    finally:
        w.close()


def test_tags_file_row_clears_error_tag_after_successful_reload(tmp_path, qapp, monkeypatch):
    w = _window(monkeypatch)
    try:
        path = tmp_path / "photo.jpg"
        row = w._file_row(eng.FileTags(path, error="boom"))
        assert row["_tag"] == "err"
        row = w._file_row(eng.FileTags(path))
        assert row["_tag"] is None
    finally:
        w.close()
