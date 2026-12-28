from __future__ import annotations

import os

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import subprocess
import sys
from datetime import datetime
from pathlib import Path

import pytest
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QMessageBox

from azimut.modules.tags import engine as eng
from azimut.modules.tags.engine import TagChange

# Sortie réaliste d'ExifTool : -json -G1 -a -s
RECORD = {
    "SourceFile": "/photos/a.jpg",
    "System:FileName": "a.jpg",
    "File:FileType": "JPEG",
    "ExifTool:ExifToolVersion": 12.76,
    "IFD0:Make": "Canon",
    "IFD0:Model": "EOS 5D",
    "ExifIFD:DateTimeOriginal": "2019:04:12 15:13:42",
    "GPS:GPSLatitude": "48 deg 51' 0.00\" N",
    "XMP-dc:Subject": ["vacances", "été"],
    "XMP-dc:Title": "Tour Eiffel",
    "IPTC:Keywords": "paris",
    "IFD1:ThumbnailImage": "(Binary data 5120 bytes, use -b option to extract)",
    "MakerNotes:LensType": "EF 24-70mm",
    "ICC_Profile:ProfileDescription": "sRGB",
    "Composite:GPSPosition": "48.85 N, 2.35 E",
}


def test_backup_copy_creates_the_original(tmp_path):
    source = tmp_path / "photo.jpg"
    source.write_bytes(b"\xff\xd8\xffpayload")
    target = tmp_path / "photo.jpg_original"
    eng.copy_backup_exclusive(source, target)
    assert target.read_bytes() == source.read_bytes()


def test_backup_copy_never_follows_a_planted_symlink(tmp_path):
    """Une copie « _original » ne doit pas écrire à travers un lien planté (CWE-59)."""
    source = tmp_path / "photo.jpg"
    source.write_bytes(b"\xff\xd8\xffpayload")
    victim = tmp_path / "victim.bin"
    victim.write_bytes(b"do not touch")
    original = tmp_path / "photo.jpg_original"
    try:
        original.symlink_to(victim)
    except (OSError, NotImplementedError):
        pytest.skip("liens symboliques indisponibles sur ce système")
    with pytest.raises(FileExistsError):
        eng.copy_backup_exclusive(source, original)
    assert victim.read_bytes() == b"do not touch"
    assert original.is_symlink()


def test_parse_entries_groups_values_and_readonly():
    entries = {e.full_name: e for e in eng.parse_entries(RECORD)}
    assert "SourceFile" not in entries
    assert entries["IFD0:Make"].value == "Canon" and entries["IFD0:Make"].writable
    assert entries["ExifIFD:DateTimeOriginal"].writable
    assert entries["XMP-dc:Subject"].value == "vacances, été"
    assert entries["XMP-dc:Subject"].items == ("vacances", "été")
    assert entries["IPTC:Keywords"].writable
    for ro in ("System:FileName", "File:FileType", "ExifTool:ExifToolVersion", "Composite:GPSPosition",
               "MakerNotes:LensType", "ICC_Profile:ProfileDescription"):
        assert not entries[ro].writable, ro
    assert not entries["IFD1:ThumbnailImage"].writable          # binaire


def test_parse_entries_strips_duplicate_suffix():
    e = eng.parse_entries({"XMP-dc:Title (1)": "x"})[0]
    assert (e.group, e.name) == ("XMP-dc", "Title")


def test_read_command_options():
    cmd = eng.read_command("exiftool", "/tmp/a.args")
    assert cmd == ["exiftool", "-json", "-G1", "-a", "-s", "-charset", "exiftool=utf8",
                   "-charset", "filename=utf8", "-m", "-q", "-@", "/tmp/a.args"]
    assert "-n" not in cmd and "-n" in eng.read_command("exiftool", "x", numeric=True)
    assert eng.READ_CHUNK == 200
    assert [len(c) for c in eng.chunks(list(range(450)))] == [200, 200, 50]


def test_write_command_and_argfile(tmp_path):
    cmd = eng.write_command("exiftool", "/tmp/w.args")
    for opt in ("-m", "-overwrite_original", "-P"):
        assert opt in cmd
    assert cmd[-2:] == ["-@", "/tmp/w.args"]
    f = eng.write_argfile(["-XMP-dc:Title=Été à Paris", str(tmp_path / "é.jpg")])
    try:
        assert f.read_text(encoding="utf-8").splitlines() == ["-XMP-dc:Title=Été à Paris", str(tmp_path / "é.jpg")]
    finally:
        f.unlink()


def test_argfile_rejects_relative_and_dash_paths(tmp_path):
    """Un chemin relatif ne doit jamais être relu comme une option par ExifTool (AZ-012)."""
    with pytest.raises(ValueError):
        eng.write_argfile(["photo.jpg"])
    with pytest.raises(ValueError):
        eng.write_argfile(["-TAG=x\n-INJECTED"])
    assert not eng._TAG_RE.match("-x") and not eng._TAG_RE.match("#a.jpg")
    assert eng._TAG_RE.match("EXIF:Artist") and eng._TAG_RE.match("XMP-dc:Title")


def test_argfile_relative_path_with_equals_is_not_an_assignment(tmp_path):
    """SEC-001 : « = » dans un chemin relatif ne doit pas le faire passer pour une affectation de tag."""
    for line in ("a=b.jpg", "dir=x/p.jpg", "=x.jpg"):
        with pytest.raises(ValueError):
            eng.write_argfile([line])
    absolute = str(tmp_path / "a=b.jpg")             # un chemin absolu contenant « = » reste valide
    f = eng.write_argfile(["-XMP-dc:Title=x", absolute])
    try:
        assert f.read_text(encoding="utf-8").splitlines() == ["-XMP-dc:Title=x", absolute]
    finally:
        f.unlink()


def test_change_args_set_and_delete():
    args = eng.change_args([TagChange("set", "IFD0:Artist", "Léa"), TagChange("delete", "XMP-dc:Title")])
    assert args == ["-IFD0:Artist=Léa", "-XMP-dc:Title="]
    assert eng.change_args([TagChange("set", "IFD0:Artist", "a\nb")]) == ["-IFD0:Artist=a b"]
    with pytest.raises(ValueError):
        eng.change_args([TagChange("rename", "x")])


def test_preset_date_tags_and_validation():
    changes = eng.preset_set_date("2020-01-02 03:04:05")
    assert [c.tag for c in changes] == ["DateTimeOriginal", "CreateDate", "ModifyDate", "MediaCreateDate",
                                        "MediaModifyDate", "TrackCreateDate", "TrackModifyDate"]
    assert all(c.value == "2020:01:02 03:04:05" for c in changes)
    assert eng.change_args(changes)[0] == "-DateTimeOriginal=2020:01:02 03:04:05"
    for bad in ("", "2020-13-01 00:00:00", "2020-01-02", "1850-01-01 00:00:00", "2999-01-01 00:00:00"):
        with pytest.raises(ValueError):
            eng.preset_set_date(bad)
    assert eng.date_from_changes(changes) == datetime(2020, 1, 2, 3, 4, 5)


def test_gps_image_vs_quicktime_exact_tags():
    changes = eng.preset_set_gps(48.85, 2.35, 35)
    assert eng.build_tag_args("photo.jpg", changes) == [
        "-GPS:All=", "-GPS:GPSLatitude=48.85", "-GPS:GPSLatitudeRef=N",
        "-GPS:GPSLongitude=2.35", "-GPS:GPSLongitudeRef=E",
        "-GPS:GPSAltitude=35", "-GPS:GPSAltitudeRef=0"]
    for ext in (".mp4", ".MOV", "clip.m4v", ".3gp"):
        assert eng.build_tag_args(ext, changes) == ["-GPSCoordinates=48.85, 2.35, 35"]
    sud_ouest = eng.preset_set_gps(-33.9, -70.6, -12)
    args = eng.build_tag_args(".jpg", sud_ouest)
    assert "-GPS:GPSLatitude=33.9" in args and "-GPS:GPSLatitudeRef=S" in args
    assert "-GPS:GPSLongitudeRef=W" in args and "-GPS:GPSAltitude=12" in args and "-GPS:GPSAltitudeRef=1" in args
    assert eng.build_tag_args(".mp4", sud_ouest) == ["-GPSCoordinates=-33.9, -70.6, -12"]


def test_delete_gps_image_vs_quicktime():
    changes = eng.preset_delete_gps()
    assert eng.build_tag_args(".jpg", changes) == ["-GPS:All="]
    assert eng.build_tag_args(".avif", changes) == ["-GPS:All="]
    assert eng.build_tag_args(".mp4", changes) == ["-GPSCoordinates="]
    assert eng.build_tag_args(".jpg", eng.preset_delete_all()) == ["-All="]


def test_readonly_group_refused():
    for tag in ("File:FileName", "System:FileSize", "Composite:GPSPosition", "ExifTool:Foo",
                "ICC_Profile:Bar", "MakerNotes:LensType"):
        assert eng.validate_changes([TagChange("set", tag, "x")]), tag
    assert eng.validate_changes([TagChange("set", "IFD0:Make", "x"), TagChange("delete", "XMP-dc:Title"),
                                 TagChange("delete", "IPTC:Keywords"), TagChange("delete", "GPS:All"),
                                 TagChange("delete", "All")]) == []
    ro = next(e for e in eng.parse_entries(RECORD) if e.group == "System")
    assert "lecture seule" in eng.entry_refusal(ro)
    binary = next(e for e in eng.parse_entries(RECORD) if e.name == "ThumbnailImage")
    assert eng.entry_refusal(binary)
    assert eng.validate_changes([TagChange("set", "IFD0:Make=x", "y")])           # nom de tag invalide


def test_matroska_write_refused():
    for name in ("film.mkv", "clip.WEBM", ".mkv"):
        assert "format non modifiable ici" in (eng.write_refusal(name) or "")
    for name in ("a.jpg", "a.mp4", "a.avif"):
        assert eng.write_refusal(name) is None


def test_gps_validation():
    for lat, lon in ((91, 0), ("91", "0"), (-90.5, 10), (10, 181), (0, 0), ("0", "0"), ("abc", 1), (float("nan"), 1)):
        with pytest.raises(ValueError):
            eng.validate_gps(lat, lon)
    assert eng.validate_gps("48,85", "2,35") == (48.85, 2.35, 0.0)
    assert eng.validate_gps(90, 180, "") == (90.0, 180.0, 0.0)
    assert eng.validate_gps(0, 5.5, "12") == (0.0, 5.5, 12.0)
    with pytest.raises(ValueError):
        eng.parse_coordinates_text("91,0")
    with pytest.raises(ValueError):
        eng.parse_coordinates_text("0,0")
    assert eng.parse_coordinates_text("48.85, 2.35, 35") == (48.85, 2.35, 35.0)


def test_snapshot_then_restoration_absent_tag_is_deleted():
    entries = eng.parse_entries(RECORD)
    changes = eng.resolve_changes(".jpg", eng.preset_set_date("2020-01-02 03:04:05"))
    before, unrest = eng.snapshot_before(entries, changes)
    assert unrest == []
    assert before["ExifIFD:DateTimeOriginal"] == "2019:04:12 15:13:42"
    assert before["CreateDate"] is None and before["TrackModifyDate"] is None       # absents à l'origine
    restore = eng.restoration_changes(before)
    args = eng.change_args(restore)
    assert "-ExifIFD:DateTimeOriginal=2019:04:12 15:13:42" in args
    assert "-CreateDate=" in args and "-MediaCreateDate=" in args


def test_snapshot_lists_gps_and_binary():
    entries = eng.parse_entries(RECORD)
    before, _ = eng.snapshot_before(entries, eng.resolve_changes(".jpg", eng.preset_delete_gps()))
    assert before == {"GPS:GPSLatitude": "48 deg 51' 0.00\" N"}
    before, _ = eng.snapshot_before(entries, [TagChange("delete", "XMP-dc:Subject")])
    assert before == {"XMP-dc:Subject": ["vacances", "été"]}
    assert eng.change_args(eng.restoration_changes(before)) == ["-XMP-dc:Subject=vacances", "-XMP-dc:Subject=été"]
    before, unrest = eng.snapshot_before(entries, eng.preset_delete_all())
    assert "IFD0:Make" in before and "System:FileName" not in before and "ICC_Profile:ProfileDescription" not in before
    assert "IFD1:ThumbnailImage" in unrest
    assert "MakerNotes:LensType" in unrest and "ICC_Profile:ProfileDescription" in unrest


def test_snapshot_set_on_missing_explicit_tag():
    entries = eng.parse_entries({"IFD0:Make": "Canon"})
    before, _ = eng.snapshot_before(entries, [TagChange("set", "XMP-dc:Title", "Nouveau")])
    assert before == {"XMP-dc:Title": None}
    assert eng.restoration_changes(before) == [TagChange("delete", "XMP-dc:Title")]


def test_parse_write_result():
    assert eng.parse_write_result(0, "    1 image files updated\n", "") == (True, "")
    ok, msg = eng.parse_write_result(0, "    0 image files updated\n    1 image files unchanged\n", "")
    assert not ok and "aucune écriture" in msg
    assert eng.parse_write_result(0, "    1 image files unchanged\n", "")[0] is False
    assert eng.parse_write_result(0, "    1 image files unchanged\n", "", unchanged_ok=True)[0] is True
    ok, msg = eng.parse_write_result(0, "    1 image files updated\n", "Warning: Sorry, X is not writable\n")
    assert ok and "Sorry" in msg
    ok, msg = eng.parse_write_result(1, "", "Error: File format error - a.jpg\n")
    assert not ok and "File format error" in msg
    ok, _ = eng.parse_write_result(0, "    0 image files updated\n", "")
    assert not ok
    assert eng.parse_write_result(1, "    1 files weren't updated due to errors\n", "")[0] is False


def test_json_output_and_record_matching():
    assert eng.parse_json_output("pas du json") is None
    assert eng.parse_json_output('[{"SourceFile": "a.jpg"}]') == [{"SourceFile": "a.jpg"}]
    paths = [Path("/x/a.jpg"), Path("/x/b.jpg")]
    recs = [{"SourceFile": "/x/b.jpg", "k": 2}]
    out = eng.match_records(paths, recs)
    assert out[0] == {} and out[1]["k"] == 2


def test_merge_pending_replaces_same_tag_and_keeps_batches():
    p = [TagChange("set", "IFD0:Make", "A"), TagChange("delete", "GPS:All")]
    p = eng.merge_pending(p, [TagChange("set", "ifd0:make", "B")])
    assert p == [TagChange("delete", "GPS:All"), TagChange("set", "ifd0:make", "B")]
    p = eng.merge_pending(p, [TagChange("set", "XMP-dc:Subject", "a"), TagChange("set", "XMP-dc:Subject", "b")])
    assert sum(1 for c in p if c.tag == "XMP-dc:Subject") == 2


def test_undo_keys_and_record():
    keys = [eng.new_undo_key(datetime(2026, 1, i, 10, 0, 0)) for i in range(1, 6)]
    assert eng.latest_undo_key(keys) == keys[-1] and eng.latest_undo_key([]) is None
    assert eng.keys_to_prune(keys, 3) == keys[:2]
    rec = eng.undo_record([eng.snapshot_record(Path("/x/a.jpg"), 1.0, {"A:B": None}, [])],
                          [TagChange("delete", "All")], datetime(2026, 1, 1, 10, 0, 0))
    assert rec["timestamp"] == "2026-01-01T10:00:00" and rec["files"][0]["before"] == {"A:B": None}


def test_module_import_does_not_load_qtwidgets():
    root = Path(__file__).resolve().parents[2]
    code = ("import sys; from azimut.modules.tags import MODULE; "
            "assert MODULE.id == 'tags' and MODULE.requires == ('exiftool',); "
            "assert 'PySide6.QtWidgets' not in sys.modules")
    env = {**os.environ, "PYTHONPATH": str(root)}
    res = subprocess.run([sys.executable, "-c", code], env=env, capture_output=True, text=True, cwd=root)
    assert res.returncode == 0, res.stderr


def test_sniff_extension_from_magic_bytes(tmp_path):
    jpg = tmp_path / "photo.heic"
    jpg.write_bytes(b"\xff\xd8\xff\xe0\x00\x10JFIF")
    assert eng.sniff_extension(jpg) == ".jpg"
    png = tmp_path / "photo.heic"
    png.write_bytes(b"\x89PNG\r\n\x1a\n" + b"\x00" * 8)
    assert eng.sniff_extension(png) == ".png"
    heic = tmp_path / "photo.jpg"
    heic.write_bytes(b"\x00\x00\x00\x18ftypheic" + b"\x00" * 8)
    assert eng.sniff_extension(heic) == ".heic"
    txt = tmp_path / "photo.heic"
    txt.write_bytes(b"pas une image")
    assert eng.sniff_extension(txt) is None
    assert eng.sniff_extension(tmp_path / "absent.heic") is None


def test_sniff_extension_recognizes_media_containers(tmp_path):
    cases = {
        "clip.mp4": b"\x00\x00\x00\x18ftypmp42" + b"\x00" * 12,
        "clip.mov": b"\x00\x00\x00\x14ftypqt  " + b"\x00" * 8,
        "clip.m4a": b"\x00\x00\x00\x18ftypM4A " + b"\x00" * 12,
        "clip.m4v": b"\x00\x00\x00\x18ftypM4V " + b"\x00" * 12,
        "clip.3gp": b"\x00\x00\x00\x18ftyp3gp4" + b"\x00" * 12,
        "clip.cr3": b"\x00\x00\x00\x18ftypcrx " + b"\x00" * 12,
        "clip.avif": b"\x00\x00\x00\x18ftypmif1\x00\x00\x00\x00avif",
        "clip.mkv": b"\x1a\x45\xdf\xa3" + b"\x00" * 16 + b"matroska",
        "clip.webm": b"\x1a\x45\xdf\xa3" + b"\x00" * 16 + b"webm",
        "clip.mp3": b"ID3\x04\x00\x00\x00\x00\x00\x00",
        "clip2.mp3": b"\xff\xfb\x90\x64",
        "clip.aac": b"\xff\xf1\x50\x80",
        "clip.flac": b"fLaC" + b"\x00" * 12,
        "clip.wav": b"RIFF\x24\x00\x00\x00WAVEfmt ",
        "clip.avi": b"RIFF\x24\x00\x00\x00AVI LIST",
        "clip.aiff": b"FORM\x00\x00\x00\x24AIFF",
        "clip.ogg": b"OggS\x00\x02" + b"\x00" * 22,
        "clip.opus": b"OggS\x00\x02" + b"\x00" * 22 + b"OpusHead",
        "clip.pdf": b"%PDF-1.7\n",
        "clip.flv": b"FLV\x01" + b"\x00" * 12,
        "clip.mpg": b"\x00\x00\x01\xba" + b"\x00" * 12,
        "clip.wmv": eng._ASF_GUID + b"\x00" * 16 + eng._ASF_VIDEO,
        "clip.wma": eng._ASF_GUID + b"\x00" * 16 + eng._ASF_AUDIO,
        "clip.bmp": b"BM\x24\x00\x00\x00\x00\x00\x00\x00\x36\x00\x00\x00\x28\x00\x00\x00",
        "clip.mts": bytes(4) + b"\x47" + bytes(191) + b"\x47" + bytes(191) + b"\x47",
    }
    for name, payload in cases.items():
        path = tmp_path / name
        path.write_bytes(payload)
        expected = "." + name.rsplit(".", 1)[1]
        assert eng.sniff_extension(path) == expected, name
    text = tmp_path / "texte.jpg"
    text.write_bytes(b"BM pas une image")
    assert eng.sniff_extension(text) is None


def test_write_refusal_follows_content_for_matroska_names(tmp_path):
    jpeg_named_mkv = tmp_path / "photo.mkv"
    jpeg_named_mkv.write_bytes(b"\xff\xd8\xff\xe0" + b"\x00" * 12)
    assert eng.write_refusal(jpeg_named_mkv) is None
    real_mkv = tmp_path / "film.mkv"
    real_mkv.write_bytes(b"\x1a\x45\xdf\xa3" + b"\x00" * 16 + b"matroska")
    assert "format non modifiable ici" in (eng.write_refusal(real_mkv) or "")
    assert "format non modifiable ici" in (eng.write_refusal(tmp_path / "absent.mkv") or "")
    hidden_mkv = tmp_path / "cache.jpg"
    hidden_mkv.write_bytes(b"\x1a\x45\xdf\xa3" + b"\x00" * 16 + b"matroska")
    assert "format non modifiable ici" in (eng.write_refusal(hidden_mkv) or "")


def test_effective_extension_uses_content_before_suffix(tmp_path):
    jpg = tmp_path / "photo.mp4"
    jpg.write_bytes(b"\xff\xd8\xff\xe0" + b"\x00" * 12)
    assert eng.effective_extension(jpg) == ".jpg"
    mp4 = tmp_path / "clip.heic"
    mp4.write_bytes(b"\x00\x00\x00\x18ftypmp42" + b"\x00" * 12)
    assert eng.effective_extension(mp4) == ".mp4"
    assert eng.effective_extension(".MP4") == ".mp4"
    assert eng.effective_extension(tmp_path / "absent.jpg") == ".jpg"
    gps = eng.preset_set_gps(48.85, 2.35, 35)
    assert eng.resolve_changes(str(jpg), gps)[0].tag == "GPS:All"
    assert eng.resolve_changes(str(mp4), gps) == [TagChange("set", "GPSCoordinates", "48.85, 2.35, 35")]


def test_sniff_extension_cache_invalidates_and_special_files_do_not_block(tmp_path):
    path = tmp_path / "change.heic"
    path.write_bytes(b"\xff\xd8\xff\xe0" + b"\x00" * 12)
    assert eng.sniff_extension(path) == ".jpg"
    path.write_bytes(b"\x00\x00\x00\x18ftypmp42" + b"\x00" * 12)
    assert eng.sniff_extension(path) == ".mp4"
    if not hasattr(os, "mkfifo"):
        pytest.skip("mkfifo indisponible")
    fifo = tmp_path / "flux.heic"
    os.mkfifo(fifo)
    assert eng.sniff_extension(fifo) is None


def test_list_undo_keys_includes_orphan_parts_and_synthetic_timestamp(tmp_path):
    from azimut.core.storage import LocalJsonStorage

    storage = LocalJsonStorage(tmp_path / "storage")
    main = "20260101-100000-000001"
    orphan = "20260102-110000-000002"
    storage.save(eng.UNDO_COLLECTION, main, eng.undo_record([], []))
    item = {"path": "/x/a.jpg", "index": 1, "before": {"XMP-dc:Title": "A"}}
    storage.save(eng.UNDO_PARTS_COLLECTION, eng.undo_part_key(orphan, 1), {"file": item})
    storage.save(eng.UNDO_PARTS_COLLECTION, "partie-sans-lot", {"file": item})
    storage.save(eng.UNDO_PARTS_COLLECTION, "__part_00001", {"file": item})
    assert eng.list_undo_keys(storage, eng.UNDO_COLLECTION) == [main, orphan]
    loaded = eng.load_undo_record(storage, eng.UNDO_COLLECTION, orphan)
    assert loaded and loaded["timestamp"] == "2026-01-02T11:00:00"
    assert loaded["complete"] is False and [f["path"] for f in loaded["files"]] == ["/x/a.jpg"]
    assert eng.undo_key_timestamp("pas-une-cle") == ""
    assert eng.undo_key_timestamp("20261399-999999-000001") == ""


def test_type_mismatch_detection():
    assert eng.is_type_mismatch("Error: Not a valid HEIC (looks more like a JPEG)")
    assert not eng.is_type_mismatch("Error: File format error")
    assert not eng.is_type_mismatch("")


def test_tags_window_navigation_layout_and_labels(qapp, monkeypatch):
    """Les deux pages Tags utilisent le sélecteur à capsule des thèmes."""
    from azimut.core import binaries
    from azimut.core.binaries import BinaryInfo, BinaryNotFoundError
    from azimut.modules.tags import MODULE
    from azimut.modules.tags.window import TagsWindow
    from azimut.ui.controls import HoldConfirmButton, SegmentedControl

    monkeypatch.setattr(binaries, "resolve",
                        lambda name, prefs=None: BinaryInfo(name, None, "missing", ""))

    def missing(name, prefs=None):
        raise BinaryNotFoundError(f"{name} introuvable")

    monkeypatch.setattr(binaries, "require", missing)
    w = TagsWindow(MODULE)
    try:
        assert w._media.video.volume_slider is not None
        assert w.run_button.text() == "Appliquer les modifications"
        assert w.subtabs.count() == 2 and w.subtabs.currentIndex() == 0
        assert isinstance(w._subtab_strip, SegmentedControl)
        assert [w._subtab_strip.itemText(i) for i in range(2)] == [
            "Fichiers et métadonnées", "Modifications en attente"]
        assert w._subtab_strip.currentIndex() == 0
        assert w._meta_title.isHidden() and w._meta_title.text() == ""
        assert not w._clear_btn.isEnabled() and w._clear_btn.property("kind") == "ghost"
        assert isinstance(w._del_btn, HoldConfirmButton)
        assert "Maintenez" in w._del_btn.toolTip()
        assert isinstance(w._undo_btn, HoldConfirmButton)
        assert "Maintenez" in w._undo_btn.toolTip()
        from azimut.ui import icons
        assert icons.icon_name(w._undo_btn.icon()) == "arrow-left"
        assert icons.icon_name(w.run_button.icon()) == "check"
        assert not w._edit_btn.isEnabled() and not w._del_btn.isEnabled()
        assert not w._pend_remove.isEnabled() and not w._pend_clear.isEnabled()
        assert dict(w._help_shortcuts()).get("F11") == "Plein écran"

        w._pending = [eng.TagChange("delete", "EXIF:Make")]
        w._refresh_pending()
        assert w._subtab_strip.itemText(1) == "Modifications en attente (1)"
        assert w._pend_clear.isEnabled()
        assert not w._pend_remove.isEnabled()
        w._pending_table.selectRow(0)
        assert w._pend_remove.isEnabled()
        w._pend_clear.click()
        assert not w._pend_clear.isEnabled() and w._pending == []

        w._subtab_strip.setCurrentIndex(1)
        assert w.subtabs.currentIndex() == 1 and w._subtab_strip.currentIndex() == 1

        layout = w._content_widget.layout()
        assert layout.indexOf(w.action_bar) > layout.indexOf(w.subtabs)
    finally:
        w.close()


def test_preset_presence_helpers():
    with_gps = [eng.TagEntry("EXIF", "Make", "Canon"),
                eng.TagEntry("GPS", "GPSLatitude", "48.85")]
    without_gps = [eng.TagEntry("EXIF", "Make", "Canon")]
    assert eng.has_gps_data(with_gps)
    assert not eng.has_gps_data(without_gps)
    assert eng.has_editable_metadata(without_gps)
    assert not eng.has_editable_metadata([eng.TagEntry("File", "FileName", "a.jpg")])


def test_tags_navigation_wraps_its_actions_when_the_window_is_narrow(qapp, monkeypatch):
    """Le sélecteur garde sa largeur ; les deux actions passent dessous sans le chevaucher."""
    w = _tags_window_with_exiftool(monkeypatch)
    try:
        w.resize(1200, 760)
        w.show()
        qapp.processEvents()
        assert w._nav_wide is True
        assert w._recursive.parentWidget() is w._nav
        assert w._clear_btn.parentWidget() is w._nav
        strip_bottom = w._subtab_strip.mapTo(
            w._nav, w._subtab_strip.rect().topLeft()).y() + w._subtab_strip.height()
        assert w._recursive.mapTo(w._nav, w._recursive.rect().topLeft()).y() < strip_bottom

        w.resize(1000, 760)
        qapp.processEvents()
        assert w._nav_wide is False
        assert w._recursive.parentWidget() is w._nav_bottom
        assert w._clear_btn.parentWidget() is w._nav_bottom
        strip_bottom = w._subtab_strip.mapTo(
            w._nav, w._subtab_strip.rect().topLeft()).y() + w._subtab_strip.height()
        recursive_top = w._recursive.mapTo(w._nav, w._recursive.rect().topLeft()).y()
        clear_top = w._clear_btn.mapTo(w._nav, w._clear_btn.rect().topLeft()).y()
        assert recursive_top >= strip_bottom
        assert clear_top >= strip_bottom
        assert w._nav.height() >= max(recursive_top + w._recursive.height(),
                                      clear_top + w._clear_btn.height())
    finally:
        w.close()


def test_tags_keeps_its_two_tables_side_by_side_at_150(qapp, monkeypatch):
    """À 150 %, les tableaux restent côte à côte et défilent dans leur propre carte."""
    from PySide6.QtCore import Qt

    from azimut.ui.theme import ThemeManager

    theme = ThemeManager.instance()
    old_zoom = theme.zoom()
    w = _tags_window_with_exiftool(monkeypatch)
    try:
        w.resize(1200, 760)
        w.show()
        theme.set_zoom(1.5)
        qapp.processEvents()
        w._arrange_split()
        assert w._split.orientation() == Qt.Orientation.Horizontal

        theme.set_zoom(1.0)
        qapp.processEvents()
        w._arrange_split()
        assert w._split.orientation() == Qt.Orientation.Horizontal
    finally:
        theme.set_zoom(old_zoom)
        w.close()


def test_tags_filter_expands_and_collapses(qapp, monkeypatch):
    from PySide6.QtCore import QPoint, Qt
    from PySide6.QtTest import QTest

    from azimut.ui.controls import SearchField

    w = _tags_window_with_exiftool(monkeypatch)
    try:
        w._on_files_read([eng.FileTags(
            Path("photo.jpg"), entries=[eng.TagEntry("EXIF", "Make", "Canon")])])
        w.show()
        qapp.processEvents()
        field = w._filter
        assert isinstance(field, SearchField)
        w._files_table.setFocus()
        field.collapse(animate=False)
        qapp.processEvents()
        assert not field.is_expanded()
        field.setFocus()
        qapp.processEvents()
        assert field.is_expanded() and field.hasFocus()
        QTest.qWait(SearchField.EXPAND_MS + 60)
        qapp.processEvents()
        assert field.collapsed_width() < field.width() <= field.expanded_width()
        parent = field.parentWidget()
        assert field.mapTo(parent, QPoint(field.width(), 0)).x() <= parent.width()
        QTest.keyClicks(field, "Make")
        assert field.text() == "Make"
        QTest.keyClick(field, Qt.Key.Key_Escape)
        qapp.processEvents()
        QTest.qWait(SearchField.EXPAND_MS + 60)
        assert field.text() == "" and not field.is_expanded()
        assert field.width() == field.collapsed_width()
    finally:
        w.close()


def test_tags_escape_leaves_fullscreen_with_collapsed_empty_filter(qapp, monkeypatch):
    from PySide6.QtCore import Qt
    from PySide6.QtTest import QTest

    w = _tags_window_with_exiftool(monkeypatch)
    try:
        w._on_files_read([eng.FileTags(
            Path("photo.jpg"), entries=[eng.TagEntry("EXIF", "Make", "Canon")])])
        w.resize(1200, 800)
        w.show()
        qapp.processEvents()
        w.btn_focus.click()
        qapp.processEvents()
        QTest.qWait(30)
        assert w._focus_mode
        field = w._filter
        field.setFocus()
        qapp.processEvents()
        assert field.is_expanded()
        QTest.keyClick(field, Qt.Key.Key_Escape)
        qapp.processEvents()
        QTest.qWait(30)
        assert not field.is_expanded() and w._focus_mode
        QTest.keyClick(field, Qt.Key.Key_Escape)
        qapp.processEvents()
        QTest.qWait(30)
        assert not w._focus_mode
    finally:
        w.close()


def _tags_window_with_exiftool(monkeypatch):
    """Fenêtre Tags avec un faux ExifTool disponible pour tester les états d'action."""
    from azimut.core import binaries
    from azimut.core.binaries import BinaryInfo
    from azimut.modules.tags import MODULE
    from azimut.modules.tags.window import TagsWindow

    path = Path("/usr/bin/exiftool")
    monkeypatch.setattr(binaries, "resolve",
                        lambda name, prefs=None: BinaryInfo(name, path, "system", "12.0"))
    monkeypatch.setattr(binaries, "require", lambda name, prefs=None: path)
    return TagsWindow(MODULE)


def test_tags_fullscreen_folds_the_header_and_drop_zone(qapp, monkeypatch):
    """Le bouton « Plein écran » replie la préparation ; Échap la rend."""
    from PySide6.QtCore import Qt

    w = _tags_window_with_exiftool(monkeypatch)
    try:
        assert not w.btn_focus.isEnabled()
        w._set_focus_mode(True)
        assert not w._focus_mode
        w._on_files_read([eng.FileTags(Path("photo.jpg"))])
        w.resize(1200, 800)
        w.show()
        qapp.processEvents()
        assert w.btn_focus.isEnabled()

        w.btn_focus.click()
        qapp.processEvents()
        QTest.qWait(30)
        assert w._focus_mode and w.isFullScreen()
        assert w.header.isHidden() and w._drop.isHidden()
        assert w.btn_focus.text() == "Quitter le plein écran"

        QTest.keyClick(w, Qt.Key.Key_Escape)
        qapp.processEvents()
        QTest.qWait(30)
        assert not w._focus_mode and not w.isFullScreen()
        assert not w.header.isHidden() and not w._drop.isHidden()
        assert w.btn_focus.text() == "Plein écran"
    finally:
        w.close()


def test_tags_f11_enters_and_the_button_leaves_fullscreen(qapp, monkeypatch):
    from PySide6.QtCore import Qt

    w = _tags_window_with_exiftool(monkeypatch)
    try:
        w._on_files_read([eng.FileTags(Path("photo.jpg"))])
        w.resize(1200, 800)
        w.show()
        qapp.processEvents()
        w._files_table.setFocus()
        QTest.keyClick(w, Qt.Key.Key_F11)
        qapp.processEvents()
        QTest.qWait(30)
        assert w._focus_mode and w.isFullScreen()

        w.btn_focus.click()
        qapp.processEvents()
        QTest.qWait(30)
        assert not w._focus_mode and not w.isFullScreen()
        assert w.header.isVisible()
    finally:
        w.close()


def test_tags_fullscreen_in_a_tab_keeps_the_host_window(qapp, monkeypatch):
    """Dans Azimut, seule la place de l'onglet revient aux tableaux."""
    from PySide6.QtWidgets import QMainWindow, QTabWidget

    host = QMainWindow()
    tabs = QTabWidget()
    host.setCentralWidget(tabs)
    w = _tags_window_with_exiftool(monkeypatch)
    try:
        w._on_files_read([eng.FileTags(Path("photo.jpg"))])
        w.set_embedded(True)
        tabs.addTab(w, "Tags")
        host.resize(1200, 800)
        host.show()
        qapp.processEvents()
        before = host.windowState()

        w._set_focus_mode(True)
        qapp.processEvents()
        assert w._focus_mode and w.header.isHidden()
        assert host.windowState() == before and not host.isFullScreen()

        w._set_focus_mode(False)
        assert w.header.isVisible() and not w._focus_mode
    finally:
        w.close()
        host.close()


def test_tags_leaving_fullscreen_with_the_window_manager_ends_the_mode(qapp, monkeypatch):
    w = _tags_window_with_exiftool(monkeypatch)
    try:
        w._on_files_read([eng.FileTags(Path("photo.jpg"))])
        w.showFullScreen()
        qapp.processEvents()
        assert w.isFullScreen()
        w.btn_focus.click()                   # entrer depuis un plein écran déjà actif
        qapp.processEvents()
        QTest.qWait(30)
        assert w._focus_mode and w.isFullScreen()

        w.showNormal()                        # comme un raccourci du gestionnaire de fenêtres
        qapp.processEvents()
        QTest.qWait(30)
        assert not w._focus_mode and not w.isFullScreen()
        assert w.header.isVisible() and w.action_bar.isVisible()
    finally:
        w.close()


def test_tags_clearing_the_list_leaves_fullscreen(qapp, monkeypatch):
    w = _tags_window_with_exiftool(monkeypatch)
    try:
        w._on_files_read([eng.FileTags(Path("photo.jpg"))])
        w.show()
        qapp.processEvents()
        w._set_focus_mode(True)
        assert w._focus_mode
        w._clear_files()
        assert not w._focus_mode and not w.header.isHidden()
        assert not w.btn_focus.isEnabled()
    finally:
        w.close()


def test_tags_apply_reserves_time_for_the_progress_animation(qapp, monkeypatch):
    """Appliquer les modifications passe la durée minimale à la barre d'actions."""
    w = _tags_window_with_exiftool(monkeypatch)
    calls: dict[str, object] = {}
    try:
        w._pending = [eng.TagChange("set", "EXIF:Make", "Canon")]
        w._files = [eng.FileTags(Path("/photos/a.jpg"))]
        monkeypatch.setattr(w, "_ensure_exiftool", lambda: Path("/usr/bin/exiftool"))
        monkeypatch.setattr(w._files_table, "selected_rows", lambda: [0])
        monkeypatch.setattr("azimut.modules.tags.window.plain_message",
                            lambda *args, **kwargs: QMessageBox.StandardButton.Yes)
        monkeypatch.setattr(w, "run_worker", lambda *args, **kwargs: calls.update(kwargs))
        w.on_run()
        assert calls.get("min_progress_ms") == w.APPLY_MIN_PROGRESS_MS
    finally:
        w.close()


def test_tags_import_progress_stays_in_the_drop_zone(qapp, monkeypatch):
    """Importer ne doit pas allumer la barre de progression de la barre d'actions."""
    w = _tags_window_with_exiftool(monkeypatch)
    calls = []
    monkeypatch.setattr(w, "run_worker", lambda *args, **kwargs: calls.append(kwargs))
    try:
        w.open_paths(["photo.jpg"])
        assert calls
        assert calls[0]["import_progress"] is w._drop.import_progress
        assert calls[0]["show_progress"] is False
    finally:
        w.close()


def test_tags_presets_follow_the_selected_metadata(qapp, monkeypatch):
    w = _tags_window_with_exiftool(monkeypatch)
    try:
        assert len(w._preset_btns) == 4
        assert all(not button.isEnabled() for button in w._preset_btns)
        assert all(button.property("kind") == "ghost" for button in w._preset_btns)

        w._on_files_read([eng.FileTags(
            Path("photo.jpg"), size=10,
            entries=[eng.TagEntry("EXIF", "Make", "Canon"),
                     eng.TagEntry("GPS", "GPSLatitude", "48.85")])])
        assert all(button.isEnabled() for button in w._preset_btns)

        w._clear_files()
        assert all(not button.isEnabled() for button in w._preset_btns)
    finally:
        w.close()


def test_run_button_waits_for_pending_changes(qapp, monkeypatch):
    """« Appliquer les modifications » n'est actif qu'avec une cible et des changements valides."""
    w = _tags_window_with_exiftool(monkeypatch)
    try:
        assert not w.run_button.isEnabled()
        w._on_files_read([eng.FileTags(Path("photo.jpg"))])
        assert not w.run_button.isEnabled()          # aucun changement en attente
        w._add_pending([eng.TagChange("set", "EXIF:Make", "Canon")])
        assert w.run_button.isEnabled()
        w._clear_pending()
        assert not w.run_button.isEnabled()
        w._add_pending([eng.TagChange("set", "File:FileName", "x")])
        assert not w.run_button.isEnabled()          # changement invalide
    finally:
        w.close()


def test_tags_clear_list_asks_for_confirmation(qapp, monkeypatch):
    """« Vider la liste » attend la confirmation ; Annuler laisse les fichiers chargés."""
    w = _tags_window_with_exiftool(monkeypatch)
    try:
        w._on_files_read([eng.FileTags(Path("photo.jpg"))])
        assert w._files and w._clear_btn.isEnabled()
        monkeypatch.setattr(w, "confirm_clear_list", lambda: False)
        w._clear_btn.click()
        assert w._files
        monkeypatch.setattr(w, "confirm_clear_list", lambda: True)
        w._clear_btn.click()
        assert w._files == [] and w._index == {}
    finally:
        w.close()


def test_tags_presets_without_gps_or_metadata(qapp, monkeypatch):
    w = _tags_window_with_exiftool(monkeypatch)
    try:
        w._on_files_read([eng.FileTags(
            Path("photo.jpg"), entries=[eng.TagEntry("EXIF", "Make", "Canon")])])
        assert not w._preset_btns[0].isEnabled()       # aucun GPS
        assert w._preset_btns[1].isEnabled()           # métadonnées présentes
        assert w._preset_btns[2].isEnabled() and w._preset_btns[3].isEnabled()

        w._clear_files()
        w._on_files_read([eng.FileTags(Path("sans-tags.jpg"))])
        assert not w._preset_btns[0].isEnabled()
        assert w._preset_btns[1].property("kind") == "ghost"
        assert w._preset_btns[2].isEnabled() and w._preset_btns[3].isEnabled()
    finally:
        w.close()


def test_tags_presets_are_disabled_for_an_unwritable_file(qapp, monkeypatch):
    w = _tags_window_with_exiftool(monkeypatch)
    try:
        w._on_files_read([eng.FileTags(
            Path("video.mkv"), entries=[eng.TagEntry("EXIF", "Make", "Canon")])])
        assert all(not button.isEnabled() for button in w._preset_btns)
    finally:
        w.close()


def test_tags_subtabs_use_the_theme_spring_animation(qapp, monkeypatch):
    w = _tags_window_with_exiftool(monkeypatch)
    try:
        w.resize(1000, 760)
        w.show()
        qapp.processEvents()
        strip = w._subtab_strip
        assert strip.currentIndex() == 0

        strip.setCurrentIndex(1)
        assert strip.currentIndex() == 1
        assert strip._timer.isActive()
        QTest.qWait(1400)
        qapp.processEvents()
        assert not strip._timer.isActive()
        assert abs(strip._position - 1.0) < 0.002
        assert w.subtabs.currentIndex() == 1
    finally:
        w.close()


# ── Lot S5 : instantané, restauration et entrées hostiles ─────────────────────
def test_snapshot_delete_all_lists_groups_outside_snapshot_as_unrestorable():
    entries = [eng.TagEntry("IFD0", "Make", "Canon"), eng.TagEntry("Canon", "LensModel", "EF 24-70"),
               eng.TagEntry("ICC_Profile", "ProfileDescription", "sRGB")]
    before, unrest = eng.snapshot_before(entries, eng.preset_delete_all())
    assert "IFD0:Make" in before and "Canon:LensModel" not in before
    assert "Canon:LensModel" in unrest and "ICC_Profile:ProfileDescription" in unrest


def test_snapshot_unqualified_date_records_absent_exif_group():
    entries = [eng.TagEntry("XMP-xmp", "CreateDate", "2020:01:01 00:00:00")]
    before, _unrest = eng.snapshot_before(entries, [TagChange("set", "CreateDate", "2021:02:03 04:05:06")])
    assert before["XMP-xmp:CreateDate"] == "2020:01:01 00:00:00"
    assert before["ExifIFD:CreateDate"] is None
    before2, _ = eng.snapshot_before(entries, [TagChange("set", "ModifyDate", "2021:02:03 04:05:06")])
    assert before2["IFD0:ModifyDate"] is None


def test_parse_json_output_preserves_numeric_lexemes_and_booleans():
    records = eng.parse_json_output('[{"XMP-dc:Title": 1.50, "ExifIFD:Flag": true, "Other": false, "N": 12}]')
    assert records is not None
    values = {entry.full_name: entry.value for entry in eng.parse_entries(records[0])}
    assert values["XMP-dc:Title"] == "1.50"
    assert values["ExifIFD:Flag"] == "true" and values["Other"] == "false"
    assert values["N"] == "12"


def test_unqualified_file_pseudo_tags_are_refused():
    for tag in ("FileName", "Directory", "HardLink", "SymLink"):
        assert eng.validate_changes([TagChange("set", tag, "x")])
        with pytest.raises(ValueError):
            eng.change_args([TagChange("set", tag, "x")])
    assert eng.validate_changes([TagChange("set", "XMP-dc:Title", "x")]) == []
    assert eng.change_args([TagChange("set", "XMP-dc:FileName", "x")]) == ["-XMP-dc:FileName=x"]


def test_parse_entries_interns_repeated_group_and_name_objects():
    a = eng.parse_entries({"XMP-dc:Title": "a"})[0]
    b = eng.parse_entries({"XMP-dc:Title": "b"})[0]
    assert a.group is b.group and a.name is b.name


def test_backup_copy_failure_removes_partial_target(tmp_path, monkeypatch):
    source = tmp_path / "photo.jpg"
    source.write_bytes(b"payload")
    target = tmp_path / "photo.jpg_original"

    def fail(_src, _dst):
        raise OSError("disque plein")

    monkeypatch.setattr(eng.shutil, "copyfileobj", fail)
    with pytest.raises(OSError):
        eng.copy_backup_exclusive(source, target)
    assert not target.exists()


def test_structured_xmp_snapshot_roundtrip_serializes_nested_fields():
    record = {"XMP-mwg-rs:RegionInfo": {
        "AppliedToDimensions": {"W": 32, "H": 32, "Unit": "pixel"},
        "RegionList": [{"Type": "Face"}, {"Name": "Bob, Jr.", "Type": "Face"}],
    }}
    entries = eng.parse_entries(record)
    assert entries[0].structured == record["XMP-mwg-rs:RegionInfo"]
    before, unrest = eng.snapshot_before(entries, eng.preset_delete_all())
    assert before["XMP-mwg-rs:RegionInfo"] == record["XMP-mwg-rs:RegionInfo"]
    assert "XMP-mwg-rs:RegionInfo" not in unrest
    assert eng.restoration_mismatches(before, entries) == []
    changes = eng.restoration_changes(before)
    assert changes == [TagChange("set", "XMP-mwg-rs:RegionInfo",
                                 "{AppliedToDimensions={W=32,H=32,Unit=pixel},"
                                 "RegionList=[{Type=Face},{Name=Bob|, Jr.,Type=Face}]}")]


def test_xmp_family_wildcard_snapshots_all_xmp_groups():
    entries = [eng.TagEntry("XMP-dc", "Title", "T"), eng.TagEntry("XMP-xmp", "Rating", "3"),
               eng.TagEntry("XMP-mwg-rs", "RegionInfo", "{}", structured={"RegionList": []}),
               eng.TagEntry("IFD0", "Make", "Canon")]
    before, unrest = eng.snapshot_before(entries, [TagChange("delete", "XMP:All")])
    assert set(before) == {"XMP-dc:Title", "XMP-xmp:Rating", "XMP-mwg-rs:RegionInfo"}
    assert unrest == []
    assert eng.deletes_structured_xmp(entries, [TagChange("delete", "XMP:All")]) is True
    assert eng.changes_may_touch_xmp([TagChange("set", "XMP-mwg-rs:RegionAreaX", "0.5")]) is True
    assert eng.changes_may_touch_xmp([TagChange("set", "GPSLatitude", "48.85")]) is False


def test_set_flat_field_inside_structured_xmp_snapshots_only_structure():
    entries = eng.parse_entries({"XMP-mwg-rs:RegionInfo": {
        "RegionList": [{"Name": "Bob", "Type": "Face"}]}})
    changes = [TagChange("set", "XMP-mwg-rs:RegionAreaX", "0.5")]
    before, unrest = eng.snapshot_before(entries, changes)
    assert before == {"XMP-mwg-rs:RegionInfo": {"RegionList": [{"Name": "Bob", "Type": "Face"}]}}
    assert unrest == []


def test_delete_flat_field_inside_structured_xmp_snapshots_whole_structure():
    entries = eng.parse_entries({"XMP-mwg-rs:RegionInfo": {
        "RegionList": [{"Name": "Bob", "Type": "Face"}]}})
    changes = [TagChange("delete", "XMP-mwg-rs:RegionName")]
    assert eng.deletes_structured_xmp(entries, changes)
    before, unrest = eng.snapshot_before(entries, changes)
    assert before["XMP-mwg-rs:RegionInfo"] == {"RegionList": [{"Name": "Bob", "Type": "Face"}]}
    assert unrest == []
    assert eng.deletes_structured_xmp(entries, [TagChange("set", "XMP-mwg-rs:RegionName", "X")]) is False


def test_restoration_mismatches_detects_missing_and_different_tags():
    before = {"XMP-dc:Title": "A", "ExifIFD:CreateDate": None, "XMP-dc:Subject": ["x", "y"]}
    entries = [eng.TagEntry("XMP-dc", "Title", "A"), eng.TagEntry("XMP-dc", "Subject", "x, z", items=("x", "z")),
               eng.TagEntry("ExifIFD", "CreateDate", "2020:01:01 00:00:00")]
    assert set(eng.restoration_mismatches(before, entries)) == {"ExifIFD:CreateDate", "XMP-dc:Subject"}


def test_abandon_undo_batch_removes_parts_and_main(tmp_path):
    from azimut.core.storage import LocalJsonStorage

    storage = LocalJsonStorage(tmp_path / "storage")
    key = "20260104-050607-000001"
    item = {"path": "/x/a.jpg", "index": 1, "before": {"XMP-dc:Title": "A"}}
    storage.save(eng.UNDO_COLLECTION, key, eng.undo_record([item], []))
    storage.save(eng.UNDO_PARTS_COLLECTION, eng.undo_part_key(key, 1), {"file": item})
    eng.abandon_undo_batch(storage, key)
    assert storage.list_keys(eng.UNDO_COLLECTION) == []
    assert storage.list_keys(eng.UNDO_PARTS_COLLECTION) == []
