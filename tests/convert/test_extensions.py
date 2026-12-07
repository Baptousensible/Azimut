"""Extensions reconnues par Convert : une sonnerie .m4r est de l'audio, pas un « autre fichier » copié tel quel."""
from __future__ import annotations

from azimut.modules.convert import engine
from azimut.modules.convert.profiles import (
    ALL_EXTS, AUDIO_EXTS, IMAGE_EXTS, INTERLACED_PRONE_EXTS, RAW_EXTS, VIDEO_EXTS,
)


def test_families_do_not_overlap():
    families = [IMAGE_EXTS, RAW_EXTS, VIDEO_EXTS, AUDIO_EXTS]
    for i, a in enumerate(families):
        for b in families[i + 1:]:
            assert not (a & b), a & b
    assert ALL_EXTS == IMAGE_EXTS | RAW_EXTS | VIDEO_EXTS | AUDIO_EXTS


def test_every_extension_is_lowercase_with_a_dot():
    for ext in ALL_EXTS:
        assert ext.startswith(".") and ext == ext.lower() and len(ext) > 1, ext


def test_iphone_ringtone_and_audiobook_are_audio():
    for ext in (".m4r", ".m4b", ".oga", ".caf"):
        assert ext in AUDIO_EXTS, ext


def test_camcorder_recordings_are_videos():
    """VRO (DVD) et MOD/TOD (JVC Everio) sont des vidéos MPEG-2 entrelacées : convertibles, pas ignorées."""
    for name in ("clip.VRO", "clip.MOD", "clip.TOD"):
        assert engine.classify(name) == "video", name
    assert {".vro", ".mod", ".tod"} <= VIDEO_EXTS
    # Ces formats sont aussi annoncés comme entrelacés par nature (voir engine.fingerprint_for).
    assert {".vro", ".mod", ".tod"} <= INTERLACED_PRONE_EXTS


def test_scan_keeps_uppercase_camcorder_files_and_ignores_the_ifo(tmp_path):
    """Dossier réel de camescope : « 5.1.VRO » en majuscules, et son index « 5.1.IFO » qui n'est pas un média."""
    (tmp_path / "5.1.VRO").write_bytes(b"x" * 64)
    (tmp_path / "5.1.IFO").write_bytes(b"x" * 64)
    assert {i.path.name: i.kind for i in engine.scan_inputs([tmp_path], True).items} == {"5.1.VRO": "video"}
    with_others = engine.scan_inputs([tmp_path], True, include_others=True)
    assert {i.path.name: i.kind for i in with_others.items}["5.1.IFO"] == "other"


def test_scan_classifies_a_ringtone_as_audio(tmp_path):
    (tmp_path / "Sonnerie.m4r").write_bytes(b"x" * 64)
    (tmp_path / "photo.jfif").write_bytes(b"x" * 64)
    (tmp_path / "notes.txt").write_bytes(b"x" * 64)
    scan = engine.scan_inputs([tmp_path], True)
    kinds = {i.path.name: i.kind for i in scan.items}
    assert kinds == {"Sonnerie.m4r": "audio", "photo.jfif": "image"}          # .txt ignoré sans « autres fichiers »
    scan_all = engine.scan_inputs([tmp_path], True, include_others=True)
    assert {i.path.name: i.kind for i in scan_all.items}["notes.txt"] == "other"
