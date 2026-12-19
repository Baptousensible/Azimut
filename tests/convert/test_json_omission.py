"""Option « Ne pas recopier les JSON Takeout déjà réinjectés » : jamais de suppression, jamais de perte."""
from __future__ import annotations

import json
import os
import shutil
import sys
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest

from azimut.modules.convert import engine, profiles
from azimut.modules.convert.workers import ConvertOptions, ConvertWorker

needs_ffmpeg = pytest.mark.skipif(not (shutil.which("ffmpeg") and shutil.which("ffprobe")),
                                  reason="ffmpeg et ffprobe requis")

TAKEN = {"title": "clip.mp3", "photoTakenTime": {"timestamp": "1600000000"},
         "geoData": {"latitude": 48.58, "longitude": 7.75, "altitude": 140.0}}


def _make_tree(root: Path) -> None:
    import subprocess
    src = root / "in"
    src.mkdir()
    subprocess.run(["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i", "sine=duration=1", str(src / "clip.mp3")],
                   check=True)
    # JPEG : format réellement modifiable par ExifTool, contrairement à Opus/MP3.
    subprocess.run(["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i", "color=c=white:s=16x16:d=0.1",
                    "-frames:v", "1", str(src / "photo.jpg")], check=True)
    taken_photo = {**TAKEN, "title": "photo.jpg"}
    (src / "photo.jpg.json").write_text(json.dumps(taken_photo), encoding="utf-8")   # compagnon exploitable
    (src / "clip.mp3.json").write_text(json.dumps(TAKEN), encoding="utf-8")          # compagnon audio non inscriptible
    (src / "notes.json").write_text('{"a": 1}', encoding="utf-8")                      # document sans rapport
    (src / "orphan.jpg.json").write_text(json.dumps(TAKEN), encoding="utf-8")        # JSON sans média
    (src / "empty.mp3").write_bytes(b"")                                              # média inutilisable
    (src / "empty.mp3.json").write_text(json.dumps({"title": "empty.mp3"}), encoding="utf-8")   # sans date ni GPS


def _run(tmp_path: Path, *, skip: bool, exiftool: Path | None, strip: bool = False,
         takeout: bool = True, include_others: bool = True):
    out = tmp_path / "out"
    items = engine.scan_inputs([tmp_path / "in"], True, include_others=include_others).items
    by_kind = {k: profiles.default_profile(k) for k in profiles.KINDS}
    by_kind["audio"] = profiles.get_profile("audio_opus")
    by_kind["image"] = profiles.get_profile("image_jpeg")
    worker = ConvertWorker(items, by_kind, out, Path(shutil.which("ffmpeg")), Path(shutil.which("ffprobe")), None,
                           options=ConvertOptions(takeout=takeout, skip_takeout_json=skip, memory_guard=False,
                                                  strip_metadata=strip),
                           exiftool=exiftool)
    logs: list[tuple[str, str]] = []
    worker.log.connect(lambda level, text: logs.append((level, text)))
    worker.do_work() if os.environ.get("AZIMUT_SYNC_WORKER") else _run_qt(worker)
    return out, logs, tmp_path / "in"


def _run_qt(worker) -> None:
    from PySide6.QtCore import QCoreApplication
    app = QCoreApplication.instance() or QCoreApplication([])
    worker.finished.connect(app.quit)
    worker.start()
    app.exec()
    worker.wait()


@needs_ffmpeg
@needs_ffmpeg
def test_option_off_copies_every_json(tmp_path, qapp):
    _make_tree(tmp_path)
    out, _logs, _src = _run(tmp_path, skip=False, exiftool=Path(sys.executable))
    assert sorted(p.name for p in out.glob("*.json") if not p.name.startswith(".")) == [
        "clip.mp3.json", "empty.mp3.json", "notes.json", "orphan.jpg.json", "photo.jpg.json"]


@needs_ffmpeg
@pytest.mark.skipif(shutil.which("exiftool") is None, reason="exiftool requis")
def test_option_on_skips_only_the_consumed_companion(tmp_path, qapp):
    _make_tree(tmp_path)
    out, logs, src = _run(tmp_path, skip=True, exiftool=Path(shutil.which("exiftool")))
    copied = sorted(p.name for p in out.glob("*.json") if not p.name.startswith("."))
    assert "photo.jpg.json" not in copied                     # réinjecté dans le JPEG : inutile dans la sortie
    assert (out / "photo.jpg").exists()
    assert "clip.mp3.json" in copied                           # format non inscriptible : JSON conservé
    assert "notes.json" in copied                              # document sans rapport : conservé
    assert "orphan.jpg.json" in copied                         # sans média dans la file : conservé
    assert "empty.mp3.json" in copied                          # conversion échouée : rien n'a été réinjecté
    assert any("JSON Takeout non recopiés" in t for _l, t in logs)
    # jamais de suppression dans la source
    assert sorted(p.name for p in src.glob("*.json")) == [
        "clip.mp3.json", "empty.mp3.json", "notes.json", "orphan.jpg.json", "photo.jpg.json"]
    assert not any("absent" in t for lvl, t in logs if lvl == "ERR")   # le contrôle final ne crie pas à l'absence


@needs_ffmpeg
def test_unwritable_or_failed_injection_keeps_json(tmp_path, qapp):
    """ExifTool en échec ou strip_metadata : le JSON reste copié, aucune donnée n'est perdue."""
    _make_tree(tmp_path)
    out, logs, src = _run(tmp_path, skip=True, exiftool=Path(sys.executable))
    assert (out / "photo.jpg.json").exists() and (out / "clip.mp3.json").exists()
    assert not any("JSON Takeout non recopiés" in t for _l, t in logs)
    assert sorted(p.name for p in src.glob("*.json")) == [
        "clip.mp3.json", "empty.mp3.json", "notes.json", "orphan.jpg.json", "photo.jpg.json"]


@needs_ffmpeg
@pytest.mark.skipif(shutil.which("exiftool") is None, reason="exiftool requis")
def test_strip_metadata_keeps_every_json(tmp_path, qapp):
    _make_tree(tmp_path)
    out, _logs, _src = _run(tmp_path, skip=True, exiftool=Path(shutil.which("exiftool")), strip=True)
    assert (out / "photo.jpg.json").exists() and (out / "clip.mp3.json").exists()


@needs_ffmpeg
def test_without_exiftool_json_are_kept(tmp_path, qapp):
    """Sans ExifTool, rien n'est écrit dans les fichiers : le JSON est la seule trace des données."""
    _make_tree(tmp_path)
    out, logs, _src = _run(tmp_path, skip=True, exiftool=None)
    assert (out / "clip.mp3.json").exists() and (out / "photo.jpg.json").exists()
    assert any("ExifTool introuvable" in t and "recopiés" in t for _l, t in logs)


@needs_ffmpeg
@pytest.mark.skipif(shutil.which("exiftool") is None, reason="exiftool requis")
def test_invalid_gps_json_is_ignored_and_kept(tmp_path, qapp):
    """Un JSON aux coordonnées invalides ne fait pas échouer la conversion et reste copié."""
    _make_tree(tmp_path)
    src = tmp_path / "in"
    payload = {**TAKEN, "title": "photo.jpg",
               "geoData": {"latitude": 48.58, "longitude": 7.75, "altitude": "1e999"}}
    (src / "photo.jpg.json").write_text(json.dumps(payload), encoding="utf-8")
    out, logs, src = _run(tmp_path, skip=True, exiftool=Path(shutil.which("exiftool")))
    assert (out / "photo.jpg").exists()
    assert (out / "photo.jpg.json").exists()
    assert not any("JSON Takeout non recopiés" in t for _l, t in logs)
    assert any("métadonnées Takeout ignorées" in t for _l, t in logs)


@needs_ffmpeg
@pytest.mark.skipif(shutil.which("exiftool") is None, reason="exiftool requis")
def test_rerun_skipped_media_keeps_json_when_injection_was_not_proven(tmp_path, qapp):
    """Un média déjà converti (STATE_SKIPPED) n'est pas modifié : son JSON doit être recopié, pas omis."""
    _make_tree(tmp_path)
    exiftool = Path(shutil.which("exiftool"))
    # Premier passage sans Takeout ni autres fichiers : photo.jpg + manifeste seulement, aucun JSON en sortie.
    out, _logs1, _src = _run(tmp_path, skip=False, exiftool=None, takeout=False, include_others=False)
    assert (out / "photo.jpg").exists()
    assert not [p for p in out.glob("*.json") if not p.name.startswith(".")]
    # Second passage avec omission demandée : la photo est « Déjà converti », le JSON doit être copié.
    out, logs2, src = _run(tmp_path, skip=True, exiftool=exiftool)
    assert (out / "photo.jpg.json").exists()
    assert not any("JSON Takeout non recopiés" in t for _l, t in logs2)
    assert sorted(p.name for p in src.glob("*.json")) == [
        "clip.mp3.json", "empty.mp3.json", "notes.json", "orphan.jpg.json", "photo.jpg.json"]
