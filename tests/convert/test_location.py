"""Position GPS des vidéos : recopie ExifTool avant publication (CVT-14)."""
from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path

import pytest

from azimut.modules.convert import engine, profiles
from azimut.modules.convert.engine import SourceItem
from azimut.modules.convert.workers import ConvertOptions, ConvertWorker


def _tools() -> tuple[str, str, str] | None:
    ffmpeg, ffprobe, exiftool = (shutil.which(name) for name in ("ffmpeg", "ffprobe", "exiftool"))
    if not all((ffmpeg, ffprobe, exiftool)):
        return None
    encoders = engine.parse_encoders(subprocess.run(
        [ffmpeg, "-hide_banner", "-encoders"], capture_output=True, text=True).stdout) or frozenset()
    if not {"libx264", "aac"} <= set(encoders):
        return None
    return ffmpeg, ffprobe, exiftool


def _make_clip(path: Path, ffmpeg: str) -> None:
    # Source volontairement plus grosse que la sortie H.264 (CRF 23) : le garde anti-grossissement
    # ne doit pas conserver la source à la place du fichier converti.
    subprocess.run([ffmpeg, "-y", "-hide_banner", "-loglevel", "error",
                    "-f", "lavfi", "-i", "testsrc2=s=160x120:d=1.0:r=10",
                    "-f", "lavfi", "-i", "sine=frequency=440:duration=1.0",
                    "-c:v", "libx264", "-preset", "ultrafast", "-crf", "10", "-pix_fmt", "yuv420p",
                    "-c:a", "aac", "-b:a", "128k", "-shortest", str(path)], check=True)


def _add_gps(path: Path, exiftool: str) -> None:
    subprocess.run([exiftool, "-overwrite_original", "-q",
                    "-QuickTime:GPSCoordinates=+48.8584+002.2945/", str(path)], check=True)


def _gps(path: Path, exiftool: str) -> str:
    res = subprocess.run([exiftool, "-q", "-j", "-QuickTime:GPSCoordinates", str(path)],
                         capture_output=True, text=True)
    if res.returncode != 0 or not res.stdout.strip():
        return ""
    data = json.loads(res.stdout)
    return str(data[0].get("GPSCoordinates", "")) if data else ""


def test_copy_location_copies_gps_and_ignores_missing_source(tmp_path):
    tools = _tools()
    if tools is None:
        pytest.skip("ffmpeg (libx264/aac) et exiftool requis")
    ffmpeg, ffprobe, exiftool = tools
    source = tmp_path / "source.mp4"
    clean = tmp_path / "clean.mp4"
    _make_clip(source, ffmpeg)
    _add_gps(source, exiftool)
    shutil.copyfile(source, clean)
    subprocess.run([exiftool, "-overwrite_original", "-q", "-GPSCoordinates=", str(clean)], check=True)
    assert _gps(clean, exiftool) == ""
    assert _gps(source, exiftool)

    target = tmp_path / "target.mp4"
    shutil.copyfile(clean, target)
    worker = ConvertWorker([], {}, None, Path(ffmpeg), Path(ffprobe), frozenset(),
                           exiftool=Path(exiftool))
    logs: list[tuple[str, str]] = []
    worker.log.connect(lambda level, text: logs.append((level, text)))
    worker._copy_location(source, target)
    assert _gps(target, exiftool) == _gps(source, exiftool)
    assert worker._metadata_copied == 1 and worker._metadata_skipped == 0
    assert not any(level == "WARN" for level, _text in logs)

    # Source sans GPS : ExifTool répond « 0 image files updated » ; aucun avertissement.
    target2 = tmp_path / "target2.mp4"
    shutil.copyfile(clean, target2)
    worker._copy_location(clean, target2)
    assert worker._metadata_copied == 1 and worker._metadata_skipped == 0
    assert _gps(target2, exiftool) == ""
    assert not any(level == "WARN" for level, _text in logs)


def test_copy_metadata_uses_neutral_alias_and_cleans_it(tmp_path, monkeypatch):
    """Un dossier source « 100%f » ne doit pas faire interpréter -TagsFromFile par ExifTool."""
    exiftool = shutil.which("exiftool")
    if not exiftool:
        pytest.skip("ExifTool requis")
    Image = pytest.importorskip("PIL.Image")
    folder = tmp_path / "100%f"
    folder.mkdir()
    source = folder / "100%fun.jpg"
    Image.new("RGB", (32, 24), (120, 80, 40)).save(source, "JPEG")
    subprocess.run([exiftool, "-overwrite_original", "-q", "-DateTimeOriginal=2020:01:02 03:04:05",
                    str(source)], check=True)
    target = tmp_path / "target.jpg"
    Image.new("RGB", (32, 24), (10, 20, 30)).save(target, "JPEG")
    worker = ConvertWorker([], {}, None, Path("ffmpeg"), Path("ffprobe"), frozenset(),
                           exiftool=Path(exiftool))
    scratches: list[Path | None] = []
    real_neutral = engine.neutral_input

    def spy(src, **kwargs):
        alias, scratch = real_neutral(src, **kwargs)
        scratches.append(scratch)
        return alias, scratch

    monkeypatch.setattr(engine, "neutral_input", spy)
    worker._copy_metadata(source, target)
    assert worker._metadata_copied == 1 and worker._metadata_skipped == 0
    assert scratches and scratches[0] is not None and not scratches[0].exists()
    res = subprocess.run([exiftool, "-s3", "-DateTimeOriginal", str(target)],
                         capture_output=True, text=True)
    assert "2020:01:02 03:04:05" in res.stdout


def test_copy_location_uses_neutral_alias_and_cleans_it(tmp_path, monkeypatch):
    tools = _tools()
    if tools is None:
        pytest.skip("ffmpeg (libx264/aac) et exiftool requis")
    ffmpeg, ffprobe, exiftool = tools
    base = tmp_path / "base.mp4"
    _make_clip(base, ffmpeg)
    _add_gps(base, exiftool)
    folder = tmp_path / "100%f"
    folder.mkdir()
    source = folder / "100%fun.mp4"
    base.rename(source)
    target = tmp_path / "target.mp4"
    shutil.copyfile(source, target)
    subprocess.run([exiftool, "-overwrite_original", "-q", "-GPSCoordinates=", str(target)], check=True)
    assert _gps(target, exiftool) == ""
    worker = ConvertWorker([], {}, None, Path(ffmpeg), Path(ffprobe), frozenset(),
                           exiftool=Path(exiftool))
    scratches: list[Path | None] = []
    real_neutral = engine.neutral_input

    def spy(src, **kwargs):
        alias, scratch = real_neutral(src, **kwargs)
        scratches.append(scratch)
        return alias, scratch

    monkeypatch.setattr(engine, "neutral_input", spy)
    worker._copy_location(source, target)
    assert worker._metadata_copied == 1 and worker._metadata_skipped == 0
    assert scratches and scratches[0] is not None and not scratches[0].exists()
    assert _gps(target, exiftool) == _gps(source, exiftool)


def test_worker_conversion_keeps_video_gps_unless_stripped(tmp_path):
    tools = _tools()
    if tools is None:
        pytest.skip("ffmpeg (libx264/aac) et exiftool requis")
    ffmpeg, ffprobe, exiftool = tools
    encoders = engine.parse_encoders(subprocess.run(
        [ffmpeg, "-hide_banner", "-encoders"], capture_output=True, text=True).stdout) or frozenset()
    source = tmp_path / "clip.mp4"
    _make_clip(source, ffmpeg)
    _add_gps(source, exiftool)
    gps = _gps(source, exiftool)
    assert gps
    by_kind = {kind: profiles.default_profile(kind) for kind in profiles.KINDS}
    by_kind["video"] = profiles.get_profile("video_mp4_h264")

    def convert(out_name: str, **options) -> tuple[Path, list[tuple[str, str]], ConvertWorker]:
        out = tmp_path / out_name
        item = SourceItem(source, tmp_path, "video", source.stat().st_size)
        worker = ConvertWorker([item], by_kind, out, Path(ffmpeg), Path(ffprobe),
                               frozenset(encoders), options=ConvertOptions(memory_guard=False,
                                                                           deinterlace=False, **options),
                               exiftool=Path(exiftool))
        logs: list[tuple[str, str]] = []
        worker.log.connect(lambda level, text: logs.append((level, text)))
        worker.do_work()
        produced = list(out.glob("*.mp4"))
        assert len(produced) == 1, logs
        return produced[0], logs, worker

    kept, logs, worker = convert("with_gps")
    assert _gps(kept, exiftool) == gps
    assert worker._metadata_copied >= 1
    assert any("métadonnées d'origine recopiées" in text for _level, text in logs)
    assert not any("source conservée" in text for _level, text in logs)

    stripped, logs2, worker2 = convert("stripped", strip_metadata=True)
    assert _gps(stripped, exiftool) == ""
    assert worker2._metadata_copied == 0
    assert not any(level == "WARN" for level, _text in logs2)
    assert not any("source conservée" in text for _level, text in logs2)


def test_copy_location_failure_is_non_blocking(tmp_path):
    tools = _tools()
    if tools is None:
        pytest.skip("ffmpeg (libx264/aac) et exiftool requis")
    ffmpeg, ffprobe, exiftool = tools
    source = tmp_path / "source.mp4"
    _make_clip(source, ffmpeg)
    _add_gps(source, exiftool)
    target = tmp_path / "target.mp4"
    shutil.copyfile(source, target)
    subprocess.run([exiftool, "-overwrite_original", "-q", "-GPSCoordinates=", str(target)], check=True)
    worker = ConvertWorker([], {}, None, Path(ffmpeg), Path(ffprobe), frozenset(),
                           exiftool=tmp_path / "exiftool-absent")
    logs: list[tuple[str, str]] = []
    worker.log.connect(lambda level, text: logs.append((level, text)))
    worker._copy_location(source, target)
    assert worker._metadata_skipped == 1
    assert any(level == "WARN" and "position GPS" in text for level, text in logs)
    assert _gps(target, exiftool) == ""            # cible intacte, conversion non bloquée
