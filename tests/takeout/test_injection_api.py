"""API publique d'injection Takeout utilisée par Convert : arguments, date et refus."""
from __future__ import annotations

import os

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest

from azimut.modules.takeout import api
from azimut.modules.takeout.engine import Sidecar

TAKEN = datetime(2020, 9, 13, 12, 26, 40, tzinfo=timezone.utc)


def _sidecar(**overrides) -> Sidecar:
    values = {"path": Path("photo.jpg.json"), "title": "photo.jpg", "taken": TAKEN,
              "lat": 48.8584, "lon": 2.2945, "alt": 35.0}
    values.update(overrides)
    return Sidecar(**values)


def test_prepare_injection_without_sidecar_returns_none(qapp):
    assert api.prepare_injection("photo.jpg", None) is None


def test_prepare_injection_image_builds_dates_and_gps(qapp):
    injection = api.prepare_injection("photo.jpg", _sidecar())
    assert injection is not None
    assert injection.args == [
        "-DateTimeOriginal=2020:09:13 12:26:40",
        "-CreateDate=2020:09:13 12:26:40",
        "-ModifyDate=2020:09:13 12:26:40",
        "-OffsetTime=+00:00",
        "-OffsetTimeOriginal=+00:00",
        "-OffsetTimeDigitized=+00:00",
        "-GPS:All=",
        "-GPS:GPSLatitude=48.8584",
        "-GPS:GPSLatitudeRef=N",
        "-GPS:GPSLongitude=2.2945",
        "-GPS:GPSLongitudeRef=E",
        "-GPS:GPSAltitude=35",
        "-GPS:GPSAltitudeRef=0",
    ]
    assert injection.plan.mtime == TAKEN
    assert injection.plan.notes == []


def test_prepare_injection_video_uses_quicktime_fields(qapp):
    injection = api.prepare_injection("clip.mov", _sidecar())
    assert injection is not None
    assert "-CreateDate=2020:09:13 12:26:40" in injection.args
    assert "-GPSCoordinates=48.8584, 2.2945, 35" in injection.args
    assert not any(arg.startswith("-DateTimeOriginal=") or arg.startswith("-OffsetTime")
                   for arg in injection.args)


def test_prepare_injection_unwritable_format_keeps_mtime_only(qapp):
    injection = api.prepare_injection("clip.webm", _sidecar())
    assert injection is not None
    assert injection.args == []
    assert injection.plan.mtime == TAKEN
    assert injection.plan.notes           # explique que seule la date du fichier est alignée


def test_prepare_injection_without_data_is_empty(qapp):
    injection = api.prepare_injection("photo.jpg", Sidecar(path=Path("vide.json")))
    assert injection is not None
    assert injection.args == []
    assert injection.plan.is_empty


def test_prepare_injection_removes_stale_xmp_gps_with_entries(qapp):
    from azimut.modules.tags import api as tags_api
    entries = [
        tags_api.TagEntry("GPS", "GPSLatitude", "10"),
        tags_api.TagEntry("XMP-exif", "GPSLatitude", "1"),
        tags_api.TagEntry("XMP-exif", "GPSLongitude", "2"),
        tags_api.TagEntry("Composite", "GPSPosition", "1, 2"),
    ]
    injection = api.prepare_injection("photo.jpg", _sidecar(), entries=entries)
    assert injection is not None
    assert injection.args.index("-XMP-exif:GPSLatitude=") < injection.args.index("-GPS:GPSLatitude=48.8584")
    assert "-XMP-exif:GPSLongitude=" in injection.args
    assert not any(arg.startswith("-Composite:") for arg in injection.args)


def test_prepare_injection_rejects_invalid_gps(qapp):
    with pytest.raises(ValueError):
        api.prepare_injection("photo.jpg", _sidecar(alt=float("inf")))
    with pytest.raises(ValueError):
        api.prepare_injection("photo.jpg", _sidecar(lat=200.0))
    with pytest.raises(ValueError):
        api.prepare_injection("photo.jpg", _sidecar(lat=0.0, lon=0.0))


def _report(logs: list[tuple[str, str]]):
    return lambda level, text: logs.append((level, text))


def _result(returncode: int = 0, stdout: str = "1 image files updated\n", stderr: str = ""):
    return SimpleNamespace(returncode=returncode, stdout=stdout, stderr=stderr)


def test_inject_sidecar_writes_and_cleans_argfile(tmp_path, qapp):
    target = tmp_path / "photo.jpg"
    target.write_bytes(b"image")
    logs: list[tuple[str, str]] = []
    seen: list[Path] = []

    def run(cmd):
        argfile = Path(cmd[-1])
        assert argfile.exists()
        seen.append(argfile)
        content = argfile.read_text(encoding="utf-8")
        assert str(target.absolute()) in content
        assert "-GPS:GPSLatitude=48.8584" in content
        return _result()

    outcome = api.inject_sidecar(target, _sidecar(), exiftool=Path("exiftool"), run=run,
                                 log=_report(logs))
    assert outcome.written and not outcome.failed and not outcome.unavailable
    assert seen and not seen[0].exists()            # fichier d'arguments supprimé
    assert logs == []
    assert abs(target.stat().st_mtime - TAKEN.timestamp()) < 2


def test_inject_sidecar_missing_exiftool_still_aligns_mtime(tmp_path, qapp):
    target = tmp_path / "photo.jpg"
    target.write_bytes(b"image")
    logs: list[tuple[str, str]] = []
    calls: list[list[str]] = []
    outcome = api.inject_sidecar(target, _sidecar(), exiftool=None,
                                 run=lambda cmd: calls.append(cmd), log=_report(logs))
    assert outcome.missing_tool and not outcome.written
    assert calls == []
    assert any("ExifTool introuvable" in text for _level, text in logs)
    assert abs(target.stat().st_mtime - TAKEN.timestamp()) < 2


def test_inject_sidecar_exiftool_failure_is_reported(tmp_path, qapp):
    target = tmp_path / "photo.jpg"
    target.write_bytes(b"image")
    logs: list[tuple[str, str]] = []
    outcome = api.inject_sidecar(
        target, _sidecar(), exiftool=Path("exiftool"),
        run=lambda _cmd: _result(returncode=0, stdout="", stderr="Error: refus"),
        log=_report(logs))
    assert outcome.failed and not outcome.written
    assert any("ExifTool a échoué" in text for _level, text in logs)


def test_inject_sidecar_argfile_failure_is_reported(tmp_path, qapp, monkeypatch):
    from azimut.modules.tags import api as tags_api
    target = tmp_path / "photo.jpg"
    target.write_bytes(b"image")
    logs: list[tuple[str, str]] = []

    def fail(_lines):
        raise OSError("disque plein")

    monkeypatch.setattr(tags_api, "write_argfile", fail)
    outcome = api.inject_sidecar(target, _sidecar(), exiftool=Path("exiftool"),
                                 run=lambda _cmd: pytest.fail("ExifTool ne doit pas être lancé"),
                                 log=_report(logs))
    assert outcome.failed and not outcome.written
    assert any("métadonnées Takeout ignorées" in text for _level, text in logs)
    assert abs(target.stat().st_mtime - TAKEN.timestamp()) < 2


def test_inject_sidecar_unwritable_format_marks_unavailable(tmp_path, qapp):
    target = tmp_path / "clip.webm"
    target.write_bytes(b"video")
    logs: list[tuple[str, str]] = []
    outcome = api.inject_sidecar(target, _sidecar(), exiftool=Path("exiftool"),
                                 run=lambda _cmd: pytest.fail("aucune écriture attendue"),
                                 log=_report(logs))
    assert outcome.unavailable and not outcome.written and not outcome.failed
    assert any("métadonnées Takeout non inscriptibles" in text for _level, text in logs)
    assert abs(target.stat().st_mtime - TAKEN.timestamp()) < 2


def test_inject_sidecar_invalid_gps_warns_without_touching_mtime(tmp_path, qapp):
    target = tmp_path / "photo.jpg"
    target.write_bytes(b"image")
    before = target.stat().st_mtime
    logs: list[tuple[str, str]] = []
    outcome = api.inject_sidecar(target, _sidecar(lat=200.0), exiftool=Path("exiftool"),
                                 run=lambda _cmd: pytest.fail("aucune écriture attendue"),
                                 log=_report(logs))
    assert outcome.failed and not outcome.written
    assert any("métadonnées Takeout ignorées" in text for _level, text in logs)
    assert abs(target.stat().st_mtime - before) < 1


def test_inject_sidecar_without_data_does_nothing(tmp_path, qapp):
    target = tmp_path / "photo.jpg"
    target.write_bytes(b"image")
    logs: list[tuple[str, str]] = []
    outcome = api.inject_sidecar(target, Sidecar(path=Path("vide.json")), exiftool=Path("exiftool"),
                                 run=lambda _cmd: pytest.fail("aucune écriture attendue"),
                                 log=_report(logs))
    assert not outcome.written and not outcome.failed and outcome.injection is not None
    assert outcome.injection.plan.is_empty
    assert logs == []
