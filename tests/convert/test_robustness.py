"""Robustesse de Convert : empreinte stable, manifeste, noms, reprise, passthrough, verrous, UI."""
from __future__ import annotations

import json
import os
import subprocess
import sys
import threading
import time
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest

from azimut.core.fsutil import folder_lock, numbered_name, unique_path
from azimut.core.workers import BaseWorker, CancelledError, ProcessResult
from azimut.modules.convert import advanced, engine, imaging, profiles
from azimut.modules.convert.engine import Job, SourceItem
from azimut.modules.convert.probe import MediaProbe
from azimut.modules.convert.profiles import OTHER_KIND

ALL_ENC = frozenset({"libsvtav1", "libaom-av1", "libx264", "mjpeg", "libwebp", "png", "libopus",
                     "aac", "libmp3lame", "flac", "pcm_s16le"})


def _by_kind(**overrides):
    out = {k: profiles.default_profile(k) for k in profiles.KINDS}
    out[OTHER_KIND] = profiles.COPY_PROFILE
    out.update(overrides)
    return out


# ── Empreinte stable et complète ─────────────────────────────────────────────
def test_profile_fingerprint_is_stable_across_python_hash_seeds(tmp_path):
    script = ("from azimut.modules.convert import engine, profiles; "
              "p=profiles.get_profile('video_webm_av1'); "
              "print(engine.profile_fingerprint(p))")
    results = []
    for seed in ("1", "2", "random"):
        env = dict(os.environ, PYTHONHASHSEED=seed)
        res = subprocess.run([sys.executable, "-c", script], cwd=Path(__file__).resolve().parents[2],
                             env=env, capture_output=True, text=True, check=True)
        results.append(res.stdout.strip())
    assert len(set(results)) == 1 and results[0]


def test_fingerprint_changes_with_audio_preset_and_guard_growth():
    p = profiles.get_profile("video_webm_av1")
    assert engine.profile_fingerprint(p) != engine.profile_fingerprint(replace(p, audio_preset="8"))
    assert engine.profile_fingerprint(p) != engine.profile_fingerprint(replace(p, guard_growth=False))


def test_describe_translates_with_real_ui_label_keys():
    mapping = {"Niveau": "Level", "Qualité": "Quality", "Distance": "Distance",
               "Preset": "Preset", "Profil": "Profile", "Threads": "Threads"}
    tr = lambda text: mapping.get(text, text)  # noqa: E731
    assert advanced.describe(profiles.get_profile("audio_flac"), translate=tr) == "Level 5"
    assert advanced.describe(profiles.get_profile("image_jpeg"), translate=tr) == "Quality 3"
    p = advanced.apply_overrides(profiles.get_profile("video_webm_av1"), advanced.Overrides(crf=30, preset="6"))
    assert advanced.summarize(p, profiles.get_profile("video_webm_av1"), translate=tr) == "CRF 30, Preset 6"
    from azimut.modules.convert.window import _format_text
    assert _format_text(profiles.get_profile("audio_flac"), translate=tr).endswith("— Level 5")


# ── Manifeste et fichiers spéciaux ────────────────────────────────────────────
def test_load_manifest_rejects_fifo_directory_symlinks_and_oversized(tmp_path):
    base = tmp_path / "out"
    base.mkdir()
    manifest = base / engine.MANIFEST_NAME
    manifest.write_text('{"ok": {}}', encoding="utf-8")
    assert engine.load_manifest(base) == {"ok": {}}

    # Dossier à la place du manifeste
    manifest.unlink()
    manifest.mkdir()
    assert engine.load_manifest(base) == {}
    manifest.rmdir()

    # Fichier trop gros (creux, sans écrire 8 Mo)
    with open(manifest, "wb") as fh:
        fh.truncate(engine.MAX_MANIFEST_BYTES + 1)
    assert engine.load_manifest(base) == {}
    manifest.unlink()

    # Lien symbolique vers un fichier valide hors du dossier : jamais suivi
    outside = tmp_path / "outside.json"
    outside.write_text('{"secret": {}}', encoding="utf-8")
    try:
        manifest.symlink_to(outside)
    except OSError:
        pytest.skip("liens symboliques indisponibles")
    assert engine.load_manifest(base) == {}
    manifest.unlink()

    # FIFO : ne doit jamais bloquer la lecture
    if hasattr(os, "mkfifo"):
        os.mkfifo(manifest)
        started = time.monotonic()
        assert engine.load_manifest(base) == {}
        assert time.monotonic() - started < 1.0
        manifest.unlink()


# ── Noms UTF-8 bornés ────────────────────────────────────────────────────────
def test_long_utf8_names_are_bounded_and_unique(tmp_path):
    stem = "é" * 300
    profile = profiles.get_profile("image_avif")
    item = SourceItem(Path("/src") / f"{stem}.jpg", Path("/src"), "image", 10)
    name = engine.output_name(item, profile, name_ext=False, passthrough=False)
    assert len(name.name.encode("utf-8")) <= engine.MAX_NAME_BYTES and name.suffix == ".avif"
    numbered = engine.numbered_path(tmp_path / name.name, 12)
    assert len(numbered.name.encode("utf-8")) <= engine.MAX_NAME_BYTES
    # Même schéma borné que unique_path / numbered_name.
    # Un nom qui tient déjà tout juste : le suffixe de collision doit être tronqué sans casser l'UTF-8.
    existing = tmp_path / f"{'é' * 124}.avif"
    existing.write_bytes(b"x")
    unique = unique_path(existing)
    assert unique != existing and len(unique.name.encode("utf-8")) <= 255
    assert unique.name.endswith(".avif")
    assert len(numbered_name(Path(f"{stem}.avif"), 1).encode("utf-8")) <= 255

    long_ext = "." + "é" * 200
    part = engine.part_path(tmp_path / f"{stem}{long_ext}")
    assert len(part.name.encode("utf-8")) <= engine.MAX_NAME_BYTES
    assert engine.is_partial_file(part)


def test_disk_shortfalls_uses_output_profiles(tmp_path, monkeypatch):
    free = 100 * 1024 * 1024
    monkeypatch.setattr(engine.shutil, "disk_usage", lambda _path: SimpleNamespace(free=free))
    item = SourceItem(Path("/src") / "a.flac", Path("/src"), "audio", 10 * 1024 * 1024)
    out = tmp_path / "out"
    legacy = engine.disk_shortfalls([item], out)
    assert legacy == []                                   # 10 Mio + marge 64 Mio < 100 Mio
    flac = profiles.get_profile("audio_flac")
    with_profiles = engine.disk_shortfalls([item], out, profiles={"audio": flac})
    assert len(with_profiles) == 1 and with_profiles[0][1] > free


# ── Passthrough vérifié sur le contenu réel ──────────────────────────────────
class _ProbeWorker:
    """Construit un ConvertWorker dont la sonde renvoie un résultat imposé."""

    @staticmethod
    def make(info):
        from azimut.modules.convert.workers import ConvertWorker

        class Fake(ConvertWorker):
            def _media_probe(self, _source):
                return info

        return Fake([], {}, None, Path("ffmpeg"), Path("ffprobe"), ALL_ENC)


def test_passthrough_checks_real_content_not_extension():
    workers = _ProbeWorker()
    webm = profiles.get_profile("video_webm_av1")
    video_item = SourceItem(Path("/tmp/a.webm"), None, "video", 10)
    ok = workers.make(MediaProbe(video_codec="av1", format_name="matroska,webm",
                                 audio=[{"codec_name": "opus", "channels": 2}], audio_total=1))
    job = Job(0, video_item, webm)
    assert ok._passthrough_problem(job) is None
    for info, needle in (
        (MediaProbe(video_codec="vp9", format_name="matroska,webm",
                    audio=[{"codec_name": "opus", "channels": 2}], audio_total=1), "vp9"),
        (MediaProbe(video_codec="av1", format_name="mov,mp4,m4a", audio_total=0), "conteneur"),
        (MediaProbe(video_codec="av1", format_name="matroska,webm",
                    audio=[{"codec_name": "opus", "channels": 1}], audio_total=1), "mono"),
        (MediaProbe(video_codec="av1", format_name="matroska,webm",
                    audio=[{"codec_name": "vorbis", "channels": 2}], audio_total=2), "illisible"),
    ):
        problem = workers.make(info)._passthrough_problem(Job(0, video_item, webm))
        assert problem is not None and needle in problem.lower()

    avif = profiles.get_profile("image_avif")
    image_item = SourceItem(Path("/tmp/a.avif"), None, "image", 10)
    assert workers.make(MediaProbe(video_codec="av1", format_name="avif"))._passthrough_problem(
        Job(0, image_item, avif)) is None
    assert "avif" in workers.make(MediaProbe(video_codec="av1", format_name="mov,mp4"))._passthrough_problem(
        Job(0, image_item, avif)).lower()
    assert "audio" in workers.make(MediaProbe(video_codec="av1", format_name="avif", audio_total=1))._passthrough_problem(
        Job(0, image_item, avif))

    heic = profiles.get_profile("image_heic")
    heic_item = SourceItem(Path("/tmp/fake.heic"), None, "image", 10)
    assert "HEIC" in workers.make(None)._passthrough_problem(Job(0, heic_item, heic))


def test_heif_magic_distinguishes_heic_from_avif(tmp_path):
    def makes(brand: bytes, compat: bytes) -> Path:
        path = tmp_path / f"{brand.decode()}.bin"
        head = (20).to_bytes(4, "big") + b"ftyp" + brand + b"\0\0\0\0" + compat + b"\0" * 8
        path.write_bytes(head)
        return path

    assert imaging.looks_like_heif(makes(b"heic", b"mif1"))
    assert not imaging.looks_like_heif(makes(b"avif", b"mif1"))
    assert not imaging.looks_like_heif(makes(b"isom", b"mp41"))


@pytest.mark.skipif(not (subprocess.run(["which", "ffmpeg"], capture_output=True).returncode == 0
                        and subprocess.run(["which", "ffprobe"], capture_output=True).returncode == 0),
                    reason="ffmpeg et ffprobe requis")
def test_webm_passthrough_vp9_is_reencoded_to_av1_opus(tmp_path, qapp):
    from azimut.modules.convert.workers import ConvertOptions, ConvertWorker

    ffmpeg, ffprobe = Path(subprocess.check_output(["which", "ffmpeg"], text=True).strip()), \
        Path(subprocess.check_output(["which", "ffprobe"], text=True).strip())
    encoders = engine.parse_encoders(subprocess.run([str(ffmpeg), "-hide_banner", "-encoders"],
                                                     capture_output=True, text=True).stdout) or frozenset()
    if not {"libsvtav1", "libaom-av1", "libopus"} <= set(encoders):
        pytest.skip("encodeurs AV1/Opus absents")
    src = tmp_path / "clip.webm"
    subprocess.run([str(ffmpeg), "-y", "-v", "error", "-f", "lavfi", "-i",
                    "testsrc2=s=160x120:d=0.4:r=10", "-f", "lavfi", "-i", "sine=frequency=440:duration=0.4",
                    "-c:v", "libvpx-vp9", "-b:v", "100k", "-c:a", "libopus", "-ac", "2", str(src)], check=True)
    out = tmp_path / "out"
    item = SourceItem(src, tmp_path, "video", src.stat().st_size)
    by_kind = _by_kind(video=profiles.get_profile("video_webm_av1"))
    worker = ConvertWorker([item], by_kind, out, ffmpeg, ffprobe, frozenset(encoders),
                           options=ConvertOptions(memory_guard=False), exiftool=None)
    logs: list[tuple[str, str]] = []
    worker.log.connect(lambda level, text: logs.append((level, text)))
    worker.do_work()
    produced = list(out.glob("*.webm"))
    assert len(produced) == 1, logs
    assert any("réencodage au lieu de la copie" in text for _level, text in logs)
    probe = subprocess.run([str(ffprobe), "-v", "error", "-show_entries", "stream=codec_name",
                            "-of", "json", str(produced[0])], capture_output=True, text=True, check=True)
    names = {s["codec_name"] for s in json.loads(probe.stdout)["streams"]}
    assert names == {"av1", "opus"}
    assert src.read_bytes() != produced[0].read_bytes()


# ── Reprise, verrous, sortie et progression ──────────────────────────────────
def test_convert_and_verify_workers_honor_folder_lock(tmp_path, qapp):
    from azimut.modules.convert.workers import ConvertWorker, VerifyWorker

    out = tmp_path / "out"
    out.mkdir()
    src = tmp_path / "photo.jpg"
    src.write_bytes(b"fake")
    item = SourceItem(src, None, "image", src.stat().st_size)
    by_kind = _by_kind()
    logs: list[tuple[str, str]] = []
    with folder_lock(out):
        worker = ConvertWorker([item], by_kind, out, Path("ffmpeg"), Path("ffprobe"), ALL_ENC,
                               options=None, exiftool=None)
        worker.log.connect(lambda level, text: logs.append((level, text)))
        stats = worker.do_work()
        assert isinstance(stats, dict) and stats.get("locked") is True
        assert worker.error_count >= 1 and "Conversion impossible" in worker.summary
        assert worker.notification_summary
        verifier = VerifyWorker([out], None)
        vlogs: list[tuple[str, str]] = []
        verifier.log.connect(lambda level, text: vlogs.append((level, text)))
        result = verifier.do_work()
        assert result.checked == 0 and result.damaged == []
        assert any("déjà en cours" in text for _level, text in vlogs)
        assert "vérifiable" in verifier.summary


def test_convert_stream_counts_ignored_subtitles(tmp_path):
    from azimut.modules.convert.workers import ConvertWorker

    class Fake(ConvertWorker):
        def _media_probe(self, _source):
            return MediaProbe(duration=1.0, width=640, height=480, video_codec="h264",
                              format_name="matroska,webm",
                              audio=[{"index": 1, "codec_name": "opus", "channels": 2}],
                              audio_total=1, subs=[{"codec_name": "subrip"}], subs_total=2, bitmap_subs=1)

        def _available_filters(self):
            return frozenset({"bwdif", "zscale", "tonemap"})

        def run_process(self, cmd, **_kwargs):
            return ProcessResult(1, "", "Invalid data found when processing input")

    profile = replace(profiles.get_profile("video_webm_av1"), sub_codec="")
    item = SourceItem(tmp_path / "film.mkv", None, "video", 10)
    job = Job(0, item, profile)
    job.dest = tmp_path / "out" / "film.webm"
    job.dest.parent.mkdir()
    worker = Fake([], {}, tmp_path / "out", Path("ffmpeg"), Path("ffprobe"), ALL_ENC,
                  options=None)
    logs: list[tuple[str, str]] = []
    worker.log.connect(lambda level, text: logs.append((level, text)))
    worker._convert_stream(job, None)
    assert worker._ignored_sub_tracks == 2
    assert any(level == "WARN" and "2 sous-titre(s) ignoré(s)" in text for level, text in logs)


def test_hdr_native_only_for_software_av1(tmp_path):
    from azimut.modules.convert.workers import ConvertWorker

    class Fake(ConvertWorker):
        def _media_probe(self, _source):
            return MediaProbe(duration=1.0, width=640, height=480, video_codec="hevc", hdr_trc="smpte2084",
                              format_name="mov,mp4",
                              audio=[{"index": 1, "codec_name": "aac", "channels": 2}], audio_total=1)

        def _available_filters(self):
            return frozenset({"bwdif", "zscale", "tonemap"})

        def run_process(self, cmd, **_kwargs):
            return ProcessResult(1, "", "Invalid data found when processing input")

    logs: list[tuple[str, str]] = []
    for pid, expected in (("video_mp4_av1", "HDR natif"), ("video_mp4_av1_nvenc", "tone-mapping SDR")):
        profile = replace(profiles.get_profile(pid), hdr_mode="H")
        out = tmp_path / pid
        out.mkdir()
        job = Job(0, SourceItem(tmp_path / "hdr.mp4", None, "video", 10), profile)
        job.dest = out / "hdr.mp4"
        worker = Fake([], {}, out, Path("ffmpeg"), Path("ffprobe"), ALL_ENC, options=None)
        worker.log.connect(lambda level, text: logs.append((level, text)))
        worker._convert_stream(job, None)
        assert any(expected in text for _level, text in logs), (pid, logs)
        logs.clear()


def test_flac_video_track_uses_compression_level():
    video = profiles.get_profile("video_mp4_h264")
    audio = advanced.apply_overrides(profiles.get_profile("audio_flac"), advanced.Overrides(preset="8"))
    composed = profiles.compose_video(video, audio)
    assert composed.audio_preset == "8"
    cmd = engine.build_command(composed, Path("/in/a.mp4"), Path("/out/.a.part.mp4"), encoders=ALL_ENC)
    assert cmd[cmd.index("-c:a") + 1] == "flac"
    assert cmd[cmd.index("-compression_level") + 1] == "8"
    # Audio seul : le niveau reste porté par `preset`.
    flac = engine.build_command(audio, Path("/in/a.mp3"), Path("/out/.a.part.flac"), encoders=ALL_ENC)
    assert flac[flac.index("-compression_level") + 1] == "8"


def test_check_output_rejects_short_or_illisible_output(tmp_path):
    from azimut.modules.convert.workers import ConvertWorker

    class Fake(ConvertWorker):
        def __init__(self, result):
            super().__init__([], {}, None, Path("ffmpeg"), Path("ffprobe"), ALL_ENC)
            self.result = result

        def run_process(self, cmd, **_kwargs):
            return self.result

    tmp = tmp_path / "x.part.mp4"
    short = Fake(ProcessResult(0, "4.9\n", ""))
    assert "durée trop courte" in (short._check_output("x.mp4", tmp, 10.0) or "")
    assert short._check_output("x.mp4", tmp, 5.0) is None
    ill = Fake(ProcessResult(1, "", "bad"))
    assert ill._check_output("x.mp4", tmp, 10.0) == "fichier de sortie illisible"


def test_output_inside_source_resolves_symlinks(tmp_path):
    src = tmp_path / "Album"
    src.mkdir()
    link = tmp_path / "lien"
    try:
        link.symlink_to(src, target_is_directory=True)
    except OSError:
        pytest.skip("liens symboliques indisponibles")
    item = SourceItem(src / "a.jpg", src, "image", 1)
    assert engine.output_inside_source(link / "out", [item]) == src
    assert engine.output_inside_source(tmp_path / "ailleurs", [item]) is None


# ── Fenêtre : sonde, options, confirmation, date ─────────────────────────────
class _BlockingProbe(BaseWorker):
    def __init__(self, _ffmpeg, parent=None):
        super().__init__(parent)
        self.started = threading.Event()

    def do_work(self):
        self.started.set()
        while not self.is_cancelled():
            time.sleep(0.01)
        raise CancelledError()


def _drain_probes(qapp, window, timeout: float = 2.0) -> None:
    """Laisse finir les sondes annulées et traite les événements Qt associés."""
    end = time.monotonic() + timeout
    while time.monotonic() < end and window._probe_alive():
        qapp.processEvents()
        time.sleep(0.01)
    qapp.processEvents()
    assert not window._probe_alive()


def test_probe_timer_is_stopped_on_run_and_probe_defers_when_busy(qapp, tmp_path, monkeypatch):
    import azimut.modules.convert.window as window_module
    from azimut.modules.convert.window import ConvertWindow

    monkeypatch.setattr(window_module, "ProbeWorker", _BlockingProbe)
    w = ConvertWindow()
    try:
        w._bins_ok = True
        w._ffmpeg, w._ffprobe = Path("ffmpeg"), Path("ffprobe")
        w._locate_binaries = lambda log=True: True
        w._probe_timer.start(5000)            # sonde encore en attente au moment du lancement
        assert w._probe_timer.isActive()
        w._items = [SourceItem(Path("notes.txt"), None, OTHER_KIND, 1)]
        w._out_dir = str(tmp_path / "out")
        monkeypatch.setattr(engine, "disk_shortfalls", lambda *a, **k: [])
        started: list[object] = []
        monkeypatch.setattr(w, "run_worker", lambda worker, **_k: started.append(worker))
        w.on_run()
        assert started and not w._probe_timer.isActive() and w._probe_worker is None
        w._worker = object()                  # un traitement tourne : la sonde diffère
        w._probe_encoders()
        assert w._probe_worker is None and w._probe_timer.isActive()
        w._worker = None
        w._probe_timer.stop()
    finally:
        w.close()
        _drain_probes(qapp, w)
        w.close()
        w.deleteLater()
        qapp.processEvents()


def test_encoder_probe_runs_without_blocking_and_is_cancelled_on_close(qapp, monkeypatch):
    import azimut.modules.convert.window as window_module
    from azimut.modules.convert.window import ConvertWindow

    monkeypatch.setattr(window_module, "ProbeWorker", _BlockingProbe)
    w = ConvertWindow()
    try:
        w._probe_timer.stop()
        w._bins_ok = True
        w._ffmpeg = Path("ffmpeg")
        w._probe_encoders()
        assert w._probe_worker is not None
        assert w._probe_worker.started.wait(2)
        assert not w.is_busy()                # la sonde ne bloque ni la file ni les boutons
        first = w._probe_worker
        w._probe_encoders()                   # relance pendant une sonde : différée
        assert w._probe_worker is first and w._probe_pending
    finally:
        w.close()
        _drain_probes(qapp, w)
        w.close()
        w.deleteLater()
        qapp.processEvents()
    assert w._probe_worker is None and not w._retired_probes


def test_convert_close_defers_without_blocking_while_probe_cancels(qapp, monkeypatch):
    import azimut.modules.convert.window as window_module
    from azimut.modules.convert.window import ConvertWindow

    monkeypatch.setattr(window_module, "ProbeWorker", _BlockingProbe)
    w = ConvertWindow()
    try:
        w._probe_timer.stop()
        w._bins_ok = True
        w._ffmpeg, w._ffprobe = Path("ffmpeg"), Path("ffprobe")
        w._probe_encoders()
        assert w._probe_worker is not None and w._probe_worker.started.wait(2)
        first = w._probe_worker
        started = time.monotonic()
        assert w.close() is False
        assert time.monotonic() - started < 0.5
        assert w._probe_worker is None and first in w._retired_probes
        _drain_probes(qapp, w)
        assert w.close() is True
    finally:
        _drain_probes(qapp, w)
        w.close()
        w.deleteLater()
        qapp.processEvents()


def test_probe_result_is_deferred_during_another_worker(qapp):
    from azimut.modules.convert.window import ConvertWindow
    from azimut.modules.convert.workers import EncoderProbe

    w = ConvertWindow()
    try:
        w._probe_timer.stop()
        w._ffmpeg = Path("ffmpeg")
        w._probe_for = w._ffmpeg
        w._worker = object()                  # un autre traitement tourne
        w._on_probe_completed(EncoderProbe(frozenset({"libx264", "aac"}), frozenset()))
        assert w._encoders is None and w._probe_result is not None
        w._worker = None
        w._apply_deferred_probe()
        assert w._encoders == frozenset({"libx264", "aac"})
        assert w._encoders_for == w._ffmpeg and w._probe_result is None
    finally:
        w._closing = True
        w._probe_timer.stop()
        w.close()
        _drain_probes(qapp, w)
        w.close()
        w.deleteLater()
        qapp.processEvents()


def test_on_run_cancels_running_probe_and_lets_worker_probe(qapp, tmp_path, monkeypatch):
    import azimut.modules.convert.window as window_module
    from azimut.modules.convert.window import ConvertWindow

    monkeypatch.setattr(window_module, "ProbeWorker", _BlockingProbe)
    w = ConvertWindow()
    try:
        w._probe_timer.stop()
        w._bins_ok = True
        w._ffmpeg, w._ffprobe = Path("ffmpeg"), Path("ffprobe")
        w._locate_binaries = lambda log=True: True
        w._probe_encoders()
        assert w._probe_worker is not None and w._probe_worker.started.wait(2)
        w._items = [SourceItem(Path("notes.txt"), None, OTHER_KIND, 1)]
        w._out_dir = str(tmp_path / "out")
        monkeypatch.setattr(engine, "disk_shortfalls", lambda *a, **k: [])
        captured: list[object] = []
        monkeypatch.setattr(w, "run_worker", lambda worker, **_k: captured.append(worker))
        w.on_run()
        assert w._probe_worker is None and captured
        assert captured[0]._encoders is None  # le worker refera sa propre détection
    finally:
        w.close()
        _drain_probes(qapp, w)
        w.close()
        w.deleteLater()
        qapp.processEvents()


def test_output_inside_source_asks_confirmation(qapp, tmp_path, monkeypatch):
    import azimut.modules.convert.window as window_module
    from PySide6.QtWidgets import QMessageBox
    from azimut.modules.convert.window import ConvertWindow

    w = ConvertWindow()
    try:
        w._probe_timer.stop()
        w._bins_ok = True
        w._ffmpeg, w._ffprobe = Path("ffmpeg"), Path("ffprobe")
        w._locate_binaries = lambda log=True: True
        src_dir = tmp_path / "Album"
        src_dir.mkdir()
        w._items = [SourceItem(src_dir / "photo.jpg", src_dir, "other", 10)]
        w._out_dir = str(src_dir / "out")
        answers = [QMessageBox.StandardButton.No, QMessageBox.StandardButton.Yes]
        monkeypatch.setattr(window_module, "plain_message", lambda *a, **k: answers.pop(0))
        monkeypatch.setattr(engine, "disk_shortfalls", lambda *a, **k: [])
        started: list[object] = []
        monkeypatch.setattr(w, "run_worker", lambda worker, **_k: started.append(worker))
        w.on_run()
        assert not started                    # refus : rien ne démarre
        w.on_run()
        assert started                        # accord : conversion lancée
    finally:
        w.close()
        w.deleteLater()
        qapp.processEvents()


def test_skip_json_is_disabled_with_strip_metadata(qapp):
    from azimut.modules.convert.window import ConvertWindow

    w = ConvertWindow()
    try:
        w._probe_timer.stop()
        w.chk_takeout.setChecked(True)
        w.chk_copy_others.setChecked(True)
        w.chk_skip_json.setChecked(True)
        assert w.chk_skip_json.isEnabled() and w._convert_options().skip_takeout_json
        w.chk_takeout.setChecked(False)
        assert not w.chk_skip_json.isEnabled() and w.chk_skip_json.isChecked()
        w.chk_takeout.setChecked(True)
        assert w.chk_skip_json.isEnabled() and w.chk_skip_json.isChecked()
        w.chk_strip_metadata.setChecked(True)
        assert not w.chk_skip_json.isEnabled()
        assert not w.chk_skip_json.isChecked()          # pas d'interrupteur allumé sans effet
        assert "Indisponible" in w.chk_skip_json.toolTip()
        assert not w._convert_options().skip_takeout_json
        w.chk_strip_metadata.setChecked(False)
        assert "Indisponible" not in w.chk_skip_json.toolTip()
        w.chk_skip_json.setChecked(True)
        assert w.chk_skip_json.isEnabled() and w._convert_options().skip_takeout_json
    finally:
        w.close()
        w.deleteLater()
        qapp.processEvents()


def test_invalid_file_date_is_displayed_safely():
    from azimut.modules.convert.window import _format_file_date

    assert _format_file_date(float("nan")) == "—"
    assert _format_file_date(float("inf")) == "—"
    assert _format_file_date(-5) == "—"
    assert _format_file_date(0) == "—"
