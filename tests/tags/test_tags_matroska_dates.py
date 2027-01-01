"""Tags : modification fiable des dates des vrais WebM/MKV (DateUTC), sans réécriture."""
from __future__ import annotations

import json
import shutil
import subprocess
import zlib
from pathlib import Path

import pytest

from azimut.core.storage import LocalJsonStorage, get_storage, set_storage
from azimut.core.workers import CancelledError
from azimut.modules.tags import engine as eng
from azimut.modules.tags import workers as wk
from azimut.modules.tags.engine import TagChange, TagEntry

EXIFTOOL = shutil.which("exiftool")
FFMPEG = shutil.which("ffmpeg")
FFPROBE = shutil.which("ffprobe")
MKVINFO = shutil.which("mkvinfo")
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


def make_webm(path: Path) -> Path:
    subprocess.run([FFMPEG, "-y", "-loglevel", "error", "-f", "lavfi", "-i",
                    "color=c=black:s=16x16:d=0.2", "-c:v", "libvpx-vp9", str(path)], check=True)
    return path


def make_mkv(path: Path) -> Path:
    subprocess.run([FFMPEG, "-y", "-loglevel", "error", "-f", "lavfi", "-i",
                    "color=c=black:s=16x16:d=0.2", "-c:v", "libvpx-vp9",
                    "-write_crc32", "1", str(path)], check=True)
    return path


def assert_parent_crc(fh, parent, children=None) -> None:
    kids = children if children is not None else eng._children(fh, parent)
    crcs = [child for child in kids if child.id == 0xBF]
    assert len(crcs) == 1
    crc = crcs[0]
    fh.seek(parent.payload_pos)
    payload = fh.read(parent.size)
    start = crc.header_pos - parent.payload_pos
    end = crc.end - parent.payload_pos
    expected = (zlib.crc32(payload[:start] + payload[end:]) & 0xFFFFFFFF).to_bytes(4, "little")
    fh.seek(crc.payload_pos)
    assert fh.read(4) == expected


def exif(path: Path) -> dict:
    res = subprocess.run([EXIFTOOL, "-json", "-G1", "-a", "-s", "-n", str(path)],
                         capture_output=True, text=True, check=True)
    return json.loads(res.stdout)[0]


def run_sync(worker):
    try:
        return worker.do_work()
    finally:
        worker._cleanup()


def _id_bytes(elem_id: int) -> bytes:
    return elem_id.to_bytes((elem_id.bit_length() + 7) // 8, "big")


def _size_bytes(size: int) -> bytes:
    if size < 0x7F:
        return bytes([0x80 | size])
    return (0x4000 | size).to_bytes(2, "big")


def _elem(elem_id: int, payload: bytes) -> bytes:
    return _id_bytes(elem_id) + _size_bytes(len(payload)) + payload


def minimal_webm(info_children: bytes = b"", after_info: bytes = b"") -> bytes:
    ebml = _elem(0x1A45DFA3, b"\x42\x86\x81\x01" + b"webm")
    info = _elem(0x1549A966, b"\x2a\xd7\xb1\x83\x0f\x42\x40" + info_children)
    return ebml + _elem(0x18538067, info + after_info)


# ── Moteur ───────────────────────────────────────────────────────────────────
def test_matroska_date_encoding_and_entry_support():
    expected = bytes.fromhex("091a4e50a47f8800")
    assert eng.encode_matroska_date("2021-10-14 16:46:44") == expected
    assert eng.encode_matroska_date("2021:10:14 16:46:44Z") == expected
    assert eng.matroska_date_to_ns("2003-12-25 12:00:00.123456789Z") % 1_000_000_000 == 123456789
    for bad in ("", "2021-02-30 00:00:00", "1600-01-01 00:00:00", "2999-01-01 00:00:00"):
        with pytest.raises(ValueError):
            eng.encode_matroska_date(bad)

    record = {
        "File:FileType": "WEBM", "File:FileTypeExtension": "webm",
        "Info:DateTimeOriginal": "2021:10:14 16:46:44Z", "Info:Title": "x",
        "XMP-dc:Title": "y", "ExifIFD:DateTimeOriginal": "2020:01:01 00:00:00",
    }
    entries = {entry.full_name: entry for entry in eng.parse_entries(record)}
    assert entries["Info:DateTimeOriginal"].writable
    assert not entries["Info:Title"].writable
    assert not entries["XMP-dc:Title"].writable
    assert not entries["ExifIFD:DateTimeOriginal"].writable     # EXIF n'existe pas en WebM
    assert eng.entry_refusal(entries["Info:DateTimeOriginal"]) is None
    assert eng.entry_refusal(entries["Info:Title"])
    assert eng.validate_changes([TagChange("set", "Info:DateTimeOriginal", "2020:01:02 03:04:05")]) == []
    assert eng.validate_changes([TagChange("set", "Info:Title", "x")])

    preset = eng.preset_set_date("2020-01-02 03:04:05")
    assert eng.resolve_changes(".webm", preset) == [
        TagChange("set", "Info:DateTimeOriginal", "2020:01:02 03:04:05")]
    assert eng.resolve_changes(".mkv", [TagChange("delete", "Info:DateTimeOriginal")]) == [
        TagChange("delete", "Info:DateTimeOriginal")]
    assert eng.resolve_changes(".webm", []) == []
    assert eng.resolve_changes(".mkv", []) == []
    with pytest.raises(ValueError):
        eng.resolve_changes(".webm", eng.preset_delete_gps())


def test_matroska_write_refusal_allows_only_dates_on_real_files(tmp_path):
    path = tmp_path / "clip.webm"
    path.write_bytes(b"\x1a\x45\xdf\xa3" + b"\x00" * 16 + b"webm")
    date_changes = eng.preset_set_date("2020-01-02 03:04:05")
    assert eng.can_edit_matroska_dates(path)
    assert eng.write_refusal(path, date_changes) is None
    assert eng.write_refusal(path, [TagChange("delete", "Info:DateTimeOriginal")]) is None
    assert "Seule la date" in (eng.write_refusal(path, eng.preset_delete_gps()) or "")
    assert "Seule la date" in (eng.write_refusal(path, [TagChange("set", "XMP-dc:Title", "x")]) or "")
    assert "Seule la date" in (eng.write_refusal(path, [TagChange("set", "CreateDate", "x")]) or "")
    assert "format non modifiable ici" in (eng.write_refusal(path) or "")

    wrong_name = tmp_path / "clip.jpg"
    wrong_name.write_bytes(path.read_bytes())
    assert not eng.can_edit_matroska_dates(wrong_name)
    assert "format non modifiable ici" in (eng.write_refusal(wrong_name, date_changes) or "")
    missing = tmp_path / "absent.webm"
    assert not eng.can_edit_matroska_dates(missing)
    assert "format non modifiable ici" in (eng.write_refusal(missing, date_changes) or "")


def test_synthetic_matroska_insert_uses_existing_void_without_resizing(tmp_path):
    date = eng.encode_matroska_date("2003-12-25 12:00:00")
    variants = {
        "following.webm": minimal_webm(after_info=_elem(0xEC, bytes(18))),
        "inside.webm": minimal_webm(info_children=_elem(0xEC, bytes(12))),
        "preceding.webm": (_elem(0x1A45DFA3, b"\x42\x86\x81\x01webm")
                           + _elem(0x18538067, _elem(0xEC, bytes(18))
                                   + _elem(0x1549A966, b"\x2a\xd7\xb1\x83\x0f\x42\x40")
                                   + _elem(0x1654AE6B, b""))),
    }
    for name, content in variants.items():
        path = tmp_path / name
        path.write_bytes(content)
        ok, message = eng.write_matroska_date(path, "2003-12-25 12:00:00")
        assert ok, (name, message)
        assert path.stat().st_size == len(content)
        assert eng.read_matroska_date_raw(path) == date
        ok, message = eng.write_matroska_date(path, None)
        assert ok, (name, message)
        assert eng.read_matroska_date_raw(path) is None
        assert path.stat().st_size == len(content)
        ok, message = eng.write_matroska_date(path, "2004-01-02 03:04:05")
        assert ok, (name, message)
        assert eng.read_matroska_date_raw(path) == eng.encode_matroska_date("2004-01-02 03:04:05")


def test_synthetic_matroska_info_crc_is_updated(tmp_path):
    date = eng.encode_matroska_date("2003-12-25 12:00:00")
    tc = b"\x2a\xd7\xb1\x83\x0f\x42\x40"
    rest = tc + _elem(0x4461, date)
    crc = _elem(0xBF, (zlib.crc32(rest) & 0xFFFFFFFF).to_bytes(4, "little"))
    ebml = _elem(0x1A45DFA3, b"\x42\x86\x81\x01webm")
    path = tmp_path / "crc.webm"
    path.write_bytes(ebml + _elem(0x18538067, _elem(0x1549A966, crc + rest)))

    ok, message = eng.write_matroska_date(path, "2004-01-02 03:04:05")
    assert ok, message
    with open(path, "rb") as fh:
        layout = eng._locate_info(fh, path.stat().st_size)
        assert_parent_crc(fh, layout.info)
    ok, message = eng.write_matroska_date(path, None)
    assert ok, message
    assert eng.read_matroska_date_raw(path) is None
    with open(path, "rb") as fh:
        layout = eng._locate_info(fh, path.stat().st_size)
        assert_parent_crc(fh, layout.info)


def test_synthetic_matroska_nonminimal_date_and_void_12(tmp_path):
    payload = eng.encode_matroska_date("2003-12-25 12:00:00")
    date12 = b"\x44\x61" + eng._encode_vint(8, 2) + payload
    path = tmp_path / "date12.webm"
    path.write_bytes(minimal_webm(info_children=date12))
    original = path.read_bytes()
    assert eng.read_matroska_date_raw(path) == payload
    ok, message = eng.write_matroska_date(path, None)
    assert ok, message and eng.read_matroska_date_raw(path) is None
    ok, message = eng.write_matroska_date(path, "2004-01-02 03:04:05", raw_bytes=payload)
    assert ok, message
    assert eng.read_matroska_date_raw(path) == payload
    assert path.read_bytes() == original

    following = tmp_path / "void12.webm"
    following.write_bytes(minimal_webm(after_info=_elem(0xEC, bytes(10))))
    size = following.stat().st_size
    ok, message = eng.write_matroska_date(following, "2004-01-02 03:04:05")
    assert ok, message
    assert following.stat().st_size == size
    assert eng.read_matroska_date_raw(following) == eng.encode_matroska_date("2004-01-02 03:04:05")


def test_matroska_without_free_space_or_malformed_is_refused_intact(tmp_path):
    no_room = tmp_path / "plein.webm"
    no_room.write_bytes(minimal_webm(after_info=_elem(0x1654AE6B, b"")))
    original = no_room.read_bytes()
    ok, message = eng.write_matroska_date(no_room, "2003-12-25 12:00:00")
    assert not ok and "aucune place libre" in message and no_room.read_bytes() == original

    bad = tmp_path / "invalide.webm"
    bad.write_bytes(b"\x1a\x45\xdf\xa3webm" + b"\x00" * 8)
    original = bad.read_bytes()
    ok, message = eng.write_matroska_date(bad, "2003-12-25 12:00:00")
    assert not ok and "structure" in message and bad.read_bytes() == original


def test_matroska_backup_exclusive_and_rollback(tmp_path, monkeypatch):
    path = tmp_path / "film.webm"
    payload = eng.encode_matroska_date("2001-02-03 04:05:06")
    path.write_bytes(minimal_webm(info_children=_elem(0x4461, payload)))
    original = path.read_bytes()
    ok, message = eng.write_matroska_date(path, "2003-12-25 12:00:00", backup=True)
    assert ok, message
    backup = Path(f"{path}_original")
    assert backup.read_bytes() == original
    assert eng.read_matroska_date_raw(path) == eng.encode_matroska_date("2003-12-25 12:00:00")
    ok, message = eng.write_matroska_date(path, "2004-01-02 03:04:05", backup=True)
    assert ok and "existante conservée" in message
    assert backup.read_bytes() == original                 # jamais écrasée

    victim = tmp_path / "victime.bin"
    victim.write_bytes(b"ne pas toucher")
    try:
        backup.unlink()
        backup.symlink_to(victim)
    except (OSError, NotImplementedError):
        pytest.skip("liens symboliques indisponibles")
    before = path.read_bytes()
    ok, message = eng.write_matroska_date(path, "2005-01-01 00:00:00", backup=True)
    assert not ok and path.read_bytes() == before and victim.read_bytes() == b"ne pas toucher"

    before = path.read_bytes()
    monkeypatch.setattr(eng, "_verify_matroska_date", lambda *args, **kwargs: False)
    ok, message = eng.write_matroska_date(path, "2006-01-01 00:00:00", backup=False)
    assert not ok and "modification annulée" in message and path.read_bytes() == before


def test_matroska_date_alias_is_normalized_and_snapshotted():
    record = {"File:FileType": "Matroska", "File:FileTypeExtension": "mkv",
              "Info:DateUTC": "2003:12:25 12:00:00Z"}
    entries = [entry for entry in eng.parse_entries(record) if entry.group == "Info"]
    assert len(entries) == 1
    assert entries[0].full_name == "Info:DateTimeOriginal" and entries[0].writable
    alias = [TagEntry("Info", "DateUTC", "1072353600", True)]
    before, _ = eng.snapshot_before(alias, [TagChange("delete", "Info:DateTimeOriginal")])
    assert before == {"Info:DateUTC": "1072353600"}
    before, _ = eng.snapshot_before(
        alias, [TagChange("set", "Info:DateTimeOriginal", "2004:01:02 03:04:05")])
    assert before == {"Info:DateUTC": "1072353600"}
    assert eng.restoration_changes(before) == [TagChange("set", "Info:DateUTC", "1072353600")]
    assert eng.restoration_mismatches(before, alias) == []


def test_matroska_cancel_before_write_leaves_file_intact(tmp_path):
    path = tmp_path / "film.webm"
    path.write_bytes(minimal_webm(
        info_children=_elem(0x4461, eng.encode_matroska_date("2001-02-03 04:05:06"))))
    original = path.read_bytes()

    def cancel():
        raise CancelledError()

    with pytest.raises(CancelledError):
        eng.write_matroska_date(path, "2003-12-25 12:00:00", check=cancel)
    assert path.read_bytes() == original


# ── ExifTool + FFmpeg réels ──────────────────────────────────────────────────
@needs_tools
def test_real_webm_set_overwrite_delete_keeps_structure_and_reads_date(tmp_path):
    path = make_webm(tmp_path / "film.webm")
    original = path.read_bytes()
    assert eng.read_matroska_date_raw(path) is None
    ok, message = eng.write_matroska_date(path, "2003-12-25 12:00:00")
    assert ok, message
    assert path.stat().st_size == len(original)
    assert exif(path)["Info:DateTimeOriginal"] == "2003:12:25 12:00:00Z"
    if FFPROBE:
        res = subprocess.run([FFPROBE, "-v", "error", "-show_entries", "format=duration",
                              "-of", "default=nw=1:nk=1", str(path)], capture_output=True, text=True)
        assert res.returncode == 0 and res.stdout.strip().startswith("0.2")

    before = path.read_bytes()
    ok, message = eng.write_matroska_date(path, "2004-01-02 03:04:05")
    assert ok, message
    after = path.read_bytes()
    assert len(after) == len(before)
    diff = [i for i, (a, b) in enumerate(zip(before, after, strict=True)) if a != b]
    assert diff and len(diff) <= 8 and max(diff) - min(diff) < 8
    assert exif(path)["Info:DateTimeOriginal"] == "2004:01:02 03:04:05Z"

    ok, message = eng.write_matroska_date(path, None)
    assert ok, message
    assert eng.read_matroska_date_raw(path) is None
    assert "Info:DateTimeOriginal" not in exif(path)
    if MKVINFO:
        assert subprocess.run([MKVINFO, str(path)], capture_output=True).returncode == 0
    ok, message = eng.write_matroska_date(path, "2005-02-03 04:05:06")
    assert ok, message
    assert exif(path)["Info:DateTimeOriginal"] == "2005:02:03 04:05:06Z"
    assert path.stat().st_size == len(original)


@needs_tools
def test_real_mkv_with_crc_set_overwrite_delete_and_seekhead_crc(tmp_path):
    path = make_mkv(tmp_path / "film.mkv")
    size_original = path.stat().st_size
    assert eng.read_matroska_date_raw(path) is None

    def check_crcs() -> None:
        with open(path, "rb") as fh:
            layout = eng._locate_info(fh, path.stat().st_size)
            info_children = eng._children(fh, layout.info)
            assert any(child.id == 0xBF for child in info_children)
            assert_parent_crc(fh, layout.info, info_children)
            entries = eng._seekhead_info_entries(fh, layout)
            assert entries
            for seekhead, crc, _positions in entries:
                assert crc is not None
                assert_parent_crc(fh, seekhead)

    check_crcs()
    for value in ("2003-12-25 12:00:00", "2004-01-02 03:04:05", None, "2005-02-03 04:05:06"):
        ok, message = eng.write_matroska_date(path, value)
        assert ok, (value, message)
        assert path.stat().st_size == size_original
        check_crcs()
        rec = exif(path)
        if value is None:
            assert "Info:DateTimeOriginal" not in rec
        else:
            assert rec["Info:DateTimeOriginal"] == f"{value[:10].replace('-', ':')}{value[10:]}Z"
        if MKVINFO:
            assert subprocess.run([MKVINFO, str(path)], capture_output=True).returncode == 0


@needs_tools
def test_record_error_and_worker_accept_cross_named_webm_mkv(tmp_path, store, qapp):
    source_webm = make_webm(tmp_path / "source.webm")
    source_mkv = make_mkv(tmp_path / "source.mkv")
    cases = ((source_webm, tmp_path / "webm_nomme.mkv"), (source_mkv, tmp_path / "mkv_nomme.webm"))
    for source, target in cases:
        shutil.copyfile(source, target)
        assert eng.record_error(target, exif(target)) is None
        assert eng.can_edit_matroska_dates(target)
        size = target.stat().st_size
        res = run_sync(wk.WriteWorker(Path(EXIFTOOL), [target],
                                      eng.preset_set_date("2003-12-25 12:00:00")))
        assert res["written"] == [target], (res, target.name)
        assert target.stat().st_size == size
        assert exif(target)["Info:DateTimeOriginal"] == "2003:12:25 12:00:00Z"


@needs_tools
def test_worker_matroska_date_set_delete_and_undo_restore_exact_raw(tmp_path, store, qapp):
    path = make_webm(tmp_path / "film.webm")
    raw_original = eng.encode_matroska_date("2003-12-25 12:00:00.123456789Z")
    ok, message = eng.write_matroska_date(
        path, "2003-12-25 12:00:00.123456789Z", raw_bytes=raw_original)
    assert ok, message
    display_original = exif(path)["Info:DateTimeOriginal"]
    size_original = path.stat().st_size

    res = run_sync(wk.WriteWorker(Path(EXIFTOOL), [path], eng.preset_set_date("2004-01-02 03:04:05")))
    assert res["written"] == [path] and res["key"]
    assert exif(path)["Info:DateTimeOriginal"] == "2004:01:02 03:04:05Z"
    saved = eng.load_undo_record(store, eng.UNDO_COLLECTION, res["key"])
    assert saved and saved["files"][0].get("matroska_date_raw") == raw_original.hex()
    undo = run_sync(wk.UndoWorker(Path(EXIFTOOL), res["key"]))
    assert undo["restored"] == [path] and undo["failed"] == 0
    assert eng.read_matroska_date_raw(path) == raw_original
    assert exif(path)["Info:DateTimeOriginal"] == display_original
    assert path.stat().st_size == size_original

    deleted = run_sync(wk.WriteWorker(Path(EXIFTOOL), [path],
                                      [TagChange("delete", "Info:DateTimeOriginal")]))
    assert deleted["written"] == [path] and deleted["key"]
    assert eng.read_matroska_date_raw(path) is None
    undo = run_sync(wk.UndoWorker(Path(EXIFTOOL), deleted["key"]))
    assert undo["restored"] == [path] and undo["failed"] == 0
    assert eng.read_matroska_date_raw(path) == raw_original
    assert exif(path)["Info:DateTimeOriginal"] == display_original


@needs_tools
def test_worker_matroska_set_then_undo_on_file_without_date(tmp_path, store, qapp):
    path = make_webm(tmp_path / "neuf.webm")
    size_original = path.stat().st_size
    assert eng.read_matroska_date_raw(path) is None
    res = run_sync(wk.WriteWorker(Path(EXIFTOOL), [path], eng.preset_set_date("2003-12-25 12:00:00")))
    assert res["written"] == [path] and res["key"]
    assert exif(path)["Info:DateTimeOriginal"] == "2003:12:25 12:00:00Z"
    assert path.stat().st_size == size_original
    undo = run_sync(wk.UndoWorker(Path(EXIFTOOL), res["key"]))
    assert undo["restored"] == [path] and undo["failed"] == 0
    assert eng.read_matroska_date_raw(path) is None
    assert "Info:DateTimeOriginal" not in exif(path)
    assert path.stat().st_size == size_original
    assert store.list_keys(eng.UNDO_COLLECTION) == []


@needs_tools
def test_worker_refuses_unsupported_matroska_changes_without_touching(tmp_path, store, qapp):
    path = make_webm(tmp_path / "film.webm")
    original = path.read_bytes()
    for changes in ([TagChange("set", "XMP-dc:Title", "x")], eng.preset_delete_gps(),
                    eng.preset_delete_all()):
        res = run_sync(wk.WriteWorker(Path(EXIFTOOL), [path], changes))
        assert res["written"] == [] and path.read_bytes() == original


# ── Interface ────────────────────────────────────────────────────────────────
def test_tags_window_webm_allows_date_preset_only(qapp, monkeypatch, tmp_path):
    from azimut.core import binaries
    from azimut.core.binaries import BinaryInfo
    from azimut.modules.tags import MODULE
    from azimut.modules.tags.window import TagsWindow

    exiftool = Path("/usr/bin/exiftool")
    monkeypatch.setattr(binaries, "resolve",
                        lambda name, prefs=None: BinaryInfo(name, exiftool, "system", "12.0"))
    monkeypatch.setattr(binaries, "require", lambda name, prefs=None: exiftool)
    path = tmp_path / "film.webm"
    path.write_bytes(b"\x1a\x45\xdf\xa3" + b"\x00" * 16 + b"webm")
    window = TagsWindow(MODULE)
    try:
        window._on_files_read([eng.FileTags(
            path, size=path.stat().st_size, entries=[
                TagEntry("Info", "DateTimeOriginal", "2021:10:14 16:46:44Z"),
                TagEntry("Info", "Title", "film"),
            ])])
        assert not window._preset_btns[0].isEnabled()      # GPS non modifiable
        assert not window._preset_btns[1].isEnabled()      # tout supprimer refusé
        assert window._preset_btns[2].isEnabled()          # date autorisée
        assert not window._preset_btns[3].isEnabled()      # GPS non modifiable
        window._add_pending(eng.preset_set_date("2003-12-25 12:00:00"))
        assert window.run_button.isEnabled()
        assert window._preset_targets([TagChange("set", "XMP-dc:Title", "x")]) == []
        assert window._preset_targets([TagChange("set", "Info:Title", "x")]) == []
    finally:
        window.close()
