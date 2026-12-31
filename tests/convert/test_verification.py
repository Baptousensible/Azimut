"""Vérification de la sortie après un arrêt forcé : temporaires, tailles, médias illisibles."""
from __future__ import annotations

import os

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import shutil
from pathlib import Path

import pytest

from azimut.core.fsutil import folder_lock
from azimut.modules.convert import engine


def test_partial_file_detection_follows_part_path(tmp_path):
    dest = tmp_path / "out" / "photo.avif"
    part = engine.part_path(dest)
    assert engine.is_partial_file(part)
    assert not engine.is_partial_file(dest)
    assert not engine.is_partial_file(dest.with_name(".photo.avif"))


def test_find_incomplete_files_does_not_follow_windows_junctions(tmp_path, monkeypatch):
    base = tmp_path / "S_Converted"
    base.mkdir()
    seen: list[Path] = []

    class FakeJunction:
        name = "jonction"
        path = str(base / "jonction")

        def is_dir(self, follow_symlinks=True):
            return True

        def is_file(self, follow_symlinks=True):
            return False

        def is_junction(self):
            return True

    class FakeScan:
        def __enter__(self):
            return iter([FakeJunction()])

        def __exit__(self, *exc):
            return False

    def fake_scandir(path):
        seen.append(Path(path))
        if Path(path) == base:
            return FakeScan()
        raise AssertionError("jonction parcourue")

    monkeypatch.setattr(engine.os, "scandir", fake_scandir)
    monkeypatch.setattr(engine, "_is_junction", lambda entry: True)
    assert engine.find_incomplete_files(base) == []
    assert seen == [base]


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


def test_verify_worker_passes_its_cancel_check_to_manifest_analysis(qapp, tmp_path, monkeypatch):
    from azimut.modules.convert.workers import VerifyWorker

    base = tmp_path / "S_Converted"
    base.mkdir()
    engine.save_manifest(base, {"photo.avif": {"dest_size": 10}})
    worker = VerifyWorker([base], None)
    captured: list[object] = []
    real = engine.manifest_size_problems

    def wrapped(path, manifest=None, cancel=None):
        captured.append(cancel)
        assert callable(cancel)
        worker.cancel()
        assert cancel() is True
        return real(path, manifest, cancel=cancel)

    monkeypatch.setattr(engine, "manifest_size_problems", wrapped)
    worker.do_work()
    assert len(captured) == 1


def test_incomplete_files_and_manifest_write_respect_the_folder_lock(tmp_path):
    """Pendant qu'une instance convertit (verrou pris), le nettoyage et le manifeste attendent."""
    base = tmp_path / "S_Converted"
    base.mkdir()
    part = engine.part_path(base / "video.webm")
    part.write_bytes(b"en cours")
    with folder_lock(base):
        assert engine.find_incomplete_files(base) == []
        engine.save_manifest(base, {"video.webm": {"dest_size": 1}})
        assert not (base / engine.MANIFEST_NAME).exists()
    assert engine.find_incomplete_files(base) == [part]
    engine.save_manifest(base, {"video.webm": {"dest_size": 1}})
    assert (base / engine.MANIFEST_NAME).exists()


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


def test_manifest_ignores_null_dot_and_directory_keys(tmp_path):
    base = tmp_path / "S_Converted"
    base.mkdir()
    (base / "dossier").mkdir()
    problems = engine.manifest_size_problems(base, {
        "a\x00b": {"dest_size": 1},
        ".": {"dest_size": 1},
        "dossier": {"dest_size": 1},
        "absente": {"dest_size": 1},
    })
    assert problems == []


def test_manifest_size_problems_resolves_base_once_and_honors_cancel(tmp_path, monkeypatch):
    base = tmp_path / "S_Converted"
    base.mkdir()
    manifest = {}
    for i in range(100):
        name = f"f{i}.bin"
        (base / name).write_bytes(b"abc")
        manifest[name] = {"dest_size": 2}
    calls: list[Path] = []
    real_resolve = Path.resolve

    def counting(self, *args, **kwargs):
        calls.append(self)
        return real_resolve(self, *args, **kwargs)

    monkeypatch.setattr(Path, "resolve", counting)
    assert len(engine.manifest_size_problems(base, manifest)) == 100
    assert sum(1 for path in calls if path == base) == 1
    seen = 0

    def cancel():
        nonlocal seen
        seen += 1
        return seen > 5

    partial = engine.manifest_size_problems(base, manifest, cancel=cancel)
    assert 0 < len(partial) < 100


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

        w._report_verification(VerifyResult([tmp_path], 0, [], unverified=1, unverified_media=1))
        assert "Aucun fichier n'a pu être contrôlé." in messages[-1][1]
        assert "1 média(s) non contrôlé(s)" in messages[-1][1]
        assert "image(s) non contrôlée(s)" not in messages[-1][1]
    finally:
        w.close()
        w.deleteLater()
        qapp.processEvents()


# ── Lot S4b : sonde indisponible et liste des problèmes après contrôle final ──
@pytest.mark.parametrize("result", [
    "unlaunchable", "timeout",
])
def test_verify_worker_counts_unverified_media_instead_of_damaged(qapp, tmp_path, result):
    from azimut.core.workers import ProcessResult
    from azimut.modules.convert.workers import VerifyWorker

    base = tmp_path / "S_Converted"
    base.mkdir()
    (base / "film.mp4").write_bytes(b"media")
    if result == "unlaunchable":
        process_result = ProcessResult(-1, "", "Impossible de lancer « ffprobe » : fichier introuvable")
    else:
        process_result = ProcessResult(-1, "", "", timed_out=True)

    class Fake(VerifyWorker):
        def run_process(self, cmd, **kwargs):
            return process_result

    worker = Fake([base], Path("ffprobe"))
    logs: list[tuple[str, str]] = []
    worker.log.connect(lambda level, text: logs.append((level, text)))
    checked = worker.do_work()
    assert checked.damaged == [] and checked.checked == 0
    assert checked.unverified == 1 and checked.unverified_media == 1
    assert worker.error_count == 0 and worker.ok_count == 0
    assert any(level == "WARN" and "non contrôlé" in text for level, text in logs)


def test_absent_output_is_written_in_problems_after_final_verify(qapp, tmp_path, monkeypatch):
    from azimut.modules.convert import profiles
    from azimut.modules.convert.engine import Job, SourceItem
    from azimut.modules.convert.workers import ConvertOptions, ConvertWorker

    out = tmp_path / "out"
    out.mkdir()
    src = tmp_path / "in"
    src.mkdir()
    source = src / "a.jpg"
    source.write_bytes(b"source")
    profile = profiles.get_profile("image_jpeg")
    item = SourceItem(source, src, "image", source.stat().st_size)
    job = Job(0, item, profile, dest=out / "a.jpg", output_base=out)

    class Noop(ConvertWorker):
        """Le fichier est déclaré produit mais a disparu avant le contrôle final."""

        def _convert_one(self, job):
            job.final = job.dest
            self._set_state(job, engine.STATE_DONE, 100)
            return "ok"

    monkeypatch.setattr(engine, "plan_jobs", lambda *a, **k: [job])
    worker = Noop([item], {"image": profile}, out, Path("ffmpeg"), Path("ffprobe"),
                  frozenset(), options=ConvertOptions(memory_guard=False))
    stats = worker.do_work()
    assert stats["missing"] == 1
    problems = next(out.glob("*problemes.txt")).read_text(encoding="utf-8")
    assert "ABSENT\ta.jpg" in problems


def test_verify_worker_without_ffprobe_counts_media_as_unverified(qapp, tmp_path):
    from azimut.modules.convert.workers import VerifyWorker

    base = tmp_path / "S_Converted"
    base.mkdir()
    (base / "film.mp4").write_bytes(b"media")
    worker = VerifyWorker([base], None)
    result = worker.do_work()
    assert result.checked == 0 and result.damaged == []
    assert result.unverified == 1 and result.unverified_media == 1


# ── Performance et clés hostiles du manifeste (R4) ───────────────────────────
def test_manifest_size_problems_does_not_resolve_healthy_entries(tmp_path, monkeypatch):
    base = tmp_path / "S_Converted"
    base.mkdir()
    manifest = {}
    for i in range(10_000):
        name = f"f{i}.bin"
        (base / name).write_bytes(b"abc")
        manifest[name] = {"dest_size": 3}
    calls: list[Path] = []
    real_resolve = Path.resolve

    def counting(self, *args, **kwargs):
        calls.append(self)
        return real_resolve(self, *args, **kwargs)

    monkeypatch.setattr(Path, "resolve", counting)
    assert engine.manifest_size_problems(base, manifest) == []
    assert calls == [base]


def test_manifest_size_problems_handles_hostile_keys_without_raising(tmp_path):
    base = tmp_path / "S_Converted"
    base.mkdir()
    manifest = {
        "\ud800": {"dest_size": 1},
        "a\x00b": {"dest_size": 1},
        "../x": {"dest_size": 1},
    }
    assert engine.manifest_size_problems(base, manifest) == []


def test_manifest_size_problems_ignores_linked_outside_folder(tmp_path):
    base = tmp_path / "S_Converted"
    base.mkdir()
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "secret.bin").write_bytes(b"x")
    try:
        (base / "lien").symlink_to(outside, target_is_directory=True)
    except OSError:
        pytest.skip("liens symboliques indisponibles")
    assert engine.manifest_size_problems(base, {"lien/secret.bin": {"dest_size": 99}}) == []
