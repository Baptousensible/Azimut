"""Vérification de la sortie après un arrêt forcé : temporaires, tailles, médias illisibles."""
from __future__ import annotations

import os

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import shutil
from pathlib import Path

import pytest

from azimut.modules.convert import engine


def test_partial_file_detection_follows_part_path(tmp_path):
    dest = tmp_path / "out" / "photo.avif"
    part = engine.part_path(dest)
    assert engine.is_partial_file(part)
    assert not engine.is_partial_file(dest)
    assert not engine.is_partial_file(dest.with_name(".photo.avif"))


def test_find_incomplete_files_walks_subfolders_and_ignores_finished_outputs(tmp_path):
    base = tmp_path / "S_Converted"
    (base / "a" / "b").mkdir(parents=True)
    part = engine.part_path(base / "a" / "b" / "video.webm")
    part.write_bytes(b"coupe")
    manifest_tmp = base / f"{engine.MANIFEST_NAME}.abcd1234.tmp"
    manifest_tmp.write_text("{}")
    (base / "a" / "b" / "video.webm").write_bytes(b"complet")
    found = {p.name for p in engine.find_incomplete_files(base)}
    assert found == {part.name, manifest_tmp.name}
    assert engine.find_incomplete_files(base, cancel=lambda: True) == []


def test_manifest_size_problems_flags_truncated_outputs_only(tmp_path):
    base = tmp_path / "S_Converted"
    base.mkdir()
    dest = base / "photo.avif"
    dest.write_bytes(b"abc")
    engine.save_manifest(base, {"photo.avif": {"dest_size": 10}, "absente.avif": {"dest_size": 4}})
    problems = engine.manifest_size_problems(base)
    assert [(p.path, p.reason) for p in problems] == [(dest, "taille")]
    assert "3" in problems[0].detail and "10" in problems[0].detail
    engine.save_manifest(base, {"photo.avif": {"dest_size": 3}})
    assert engine.manifest_size_problems(base) == []


def test_manifest_cannot_point_outside_the_output_folder(tmp_path):
    """Une clé absolue ou « ../ » ne fait pas proposer un fichier hors de la sortie."""
    base = tmp_path / "S_Converted"
    base.mkdir()
    inside = base / "photo.avif"
    inside.write_bytes(b"abc")
    outside = tmp_path / "secret.bin"
    outside.write_bytes(b"x")
    problems = engine.manifest_size_problems(base, {
        "photo.avif": {"dest_size": 99},
        str(outside): {"dest_size": 99},
        "../secret.bin": {"dest_size": 99},
    })
    assert [p.path for p in problems] == [inside]


def test_manifest_read_is_bounded_and_survives_deep_nesting(tmp_path):
    path = tmp_path / engine.MANIFEST_NAME
    path.write_text("[" * 60_000, encoding="utf-8")          # imbrication pathologique
    assert engine.load_manifest(tmp_path) == {}
    path.write_text("{" + "x" * engine.MAX_MANIFEST_BYTES, encoding="utf-8")
    assert engine.load_manifest(tmp_path) == {}


def test_verify_worker_reports_interrupted_temporary_and_counts_suspects(qapp, tmp_path):
    from azimut.modules.convert.workers import VerifyWorker

    base = tmp_path / "S_Converted"
    base.mkdir()
    Image = pytest.importorskip("PIL.Image")
    Image.new("RGB", (4, 4), "white").save(base / "ok.jpg", format="JPEG")
    part = engine.part_path(base / "ok.avif")
    part.write_bytes(b"coupe")
    worker = VerifyWorker([base], None)
    result = worker.do_work()
    assert [d.path for d in result.damaged] == [part]
    assert result.damaged[0].reason == "partiel"
    # Les images sont désormais contrôlées même sans FFprobe (Pillow suffit).
    assert result.checked == 1 and worker.error_count == 1 and worker.ok_count == 1
    assert "1" in worker.summary


def test_verify_worker_reports_missing_output_folder(qapp, tmp_path):
    from azimut.modules.convert.workers import VerifyWorker

    worker = VerifyWorker([tmp_path / "absente"], None)
    result = worker.do_work()
    assert result.damaged == [] and result.checked == 0
    assert result.bases == [] and result.status == "missing" and worker.summary_level == "WARN"
    assert worker.summary


@pytest.mark.skipif(shutil.which("ffprobe") is None, reason="ffprobe absent")
def test_verify_worker_flags_unreadable_media_and_images(qapp, tmp_path):
    from azimut.modules.convert.workers import VerifyWorker

    base = tmp_path / "S_Converted"
    base.mkdir()
    broken = base / "casse.mp4"
    broken.write_bytes(b"pas un media")
    image = base / "image.jpg"
    image.write_bytes(b"pas un media")
    worker = VerifyWorker([base], Path(shutil.which("ffprobe")))
    result = worker.do_work()
    assert result.checked == 2
    assert [(d.path, d.reason) for d in result.damaged] == [(broken, "illisible"), (image, "illisible")]


def test_verify_worker_counts_only_images_really_controlled(qapp, tmp_path):
    from azimut.modules.convert import imaging
    from azimut.modules.convert.workers import VerifyWorker

    Image = pytest.importorskip("PIL.Image")
    base = tmp_path / "S_Converted"
    base.mkdir()
    Image.new("RGB", (4, 4), "white").save(base / "ok.jpg", format="JPEG")
    Image.new("RGB", (4, 4), "white").save(base / "ok.bmp", format="BMP")
    unknown = base / "image.jxl"
    unknown.write_bytes(b"pas pris en charge sans plugin")
    if imaging.verifiable_image(unknown):
        pytest.skip("Pillow sait lire JPEG XL dans cet environnement")
    logs: list[tuple[str, str]] = []
    worker = VerifyWorker([base], None)
    worker.log.connect(lambda level, text: logs.append((level, text)))
    result = worker.do_work()
    assert result.checked == 2 and result.damaged == [] and result.unverified == 1
    assert any("non contrôlable" in text for _level, text in logs)


def test_verification_report_distinguishes_missing_folder_empty_folder_and_unverified_images(
        qapp, tmp_path, monkeypatch):
    from azimut.modules.convert import window as window_module
    from azimut.modules.convert.window import ConvertWindow
    from azimut.modules.convert.workers import VerifyResult

    messages: list[tuple[str, str]] = []
    monkeypatch.setattr(window_module, "plain_message",
                        lambda _parent, _icon, title, text, *a, **k: messages.append((title, text)))
    w = ConvertWindow()
    try:
        w._probe_timer.stop()
        w._report_verification(VerifyResult([], 0, [], status="missing"))
        assert messages[-1][1] == "Aucun dossier de sortie à vérifier."
        assert "Aucun fichier incomplet" not in messages[-1][1]

        w._report_verification(VerifyResult([tmp_path], 0, []))
        assert "Aucun fichier à vérifier." in messages[-1][1]

        w._report_verification(VerifyResult([tmp_path], 0, [], unverified=1))
        assert "Aucun fichier n'a pu être contrôlé." in messages[-1][1]
        assert "Aucun fichier incomplet" not in messages[-1][1]

        w._report_verification(VerifyResult([tmp_path], 2, [], unverified=1))
        assert "2 fichier(s) contrôlé(s)" in messages[-1][1]
        assert "1 image(s) non contrôlée(s)" in messages[-1][1]
    finally:
        w.close()
        w.deleteLater()
        qapp.processEvents()
