"""Robustesse de Convert : empreinte stable, manifeste, noms, reprise, passthrough, verrous, UI."""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import threading
import time
import tracemalloc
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


def test_disk_shortfalls_reads_each_image_once_and_honors_cancel(tmp_path, monkeypatch):
    calls: list[Path] = []
    monkeypatch.setattr(engine.imaging, "image_info",
                        lambda path: calls.append(path) or ((1000, 1000), False))
    monkeypatch.setattr(engine.shutil, "disk_usage", lambda _path: SimpleNamespace(free=10**15))
    png = profiles.get_profile("image_png")
    items = [SourceItem(tmp_path / f"a{i}.tif", None, "image", 1000) for i in range(3)]
    out = tmp_path / "out"
    assert engine.disk_shortfalls(items, out, profiles={"image": png}) == []
    assert len(calls) == 3
    calls.clear()
    seen = 0

    def cancel():
        nonlocal seen
        seen += 1
        return seen > 2

    assert engine.disk_shortfalls(items, out, profiles={"image": png}, cancel=cancel) == []
    assert len(calls) == 2


def test_disk_shortfalls_reads_a_jpeg_once_for_a_lossless_output(tmp_path, monkeypatch):
    """Un JPEG vers PNG ne doit pas être ouvert deux fois (dimensions puis orientation EXIF)."""
    Image = pytest.importorskip("PIL.Image")
    src = tmp_path / "a.jpg"
    Image.new("RGB", (64, 48), (120, 80, 40)).save(src)
    calls: list[Path] = []
    real = engine.imaging.image_info

    def counting(path: Path):
        calls.append(path)
        return real(path)

    monkeypatch.setattr(engine.imaging, "image_info", counting)
    monkeypatch.setattr(engine.shutil, "disk_usage", lambda _path: SimpleNamespace(free=10**15))
    item = SourceItem(src, None, "image", src.stat().st_size)
    png = profiles.get_profile("image_png")
    assert engine.disk_shortfalls([item], tmp_path / "out", profiles={"image": png}) == []
    assert calls == [src]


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


def test_webm_passthrough_vp9_is_reencoded_to_av1_opus(tmp_path, qapp):
    from azimut.modules.convert.workers import ConvertOptions, ConvertWorker

    ffmpeg_bin, ffprobe_bin = shutil.which("ffmpeg"), shutil.which("ffprobe")
    if not ffmpeg_bin or not ffprobe_bin:
        pytest.skip("ffmpeg et ffprobe requis")
    ffmpeg, ffprobe = Path(ffmpeg_bin), Path(ffprobe_bin)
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


def test_output_inside_source_detects_default_output_inside_source(tmp_path, monkeypatch):
    root = tmp_path / "Album"
    root.mkdir()
    item = SourceItem(root / "a.jpg", root, "image", 1)
    assert engine.output_inside_source(None, [item]) is None       # « Album_Converted » voisin
    monkeypatch.setattr(engine, "default_output_dir", lambda r: r / "_Converted")
    assert engine.output_inside_source(None, [item]) == root


def test_output_symlink_cannot_escape_output_folder(tmp_path, qapp):
    src = tmp_path / "src"
    (src / "sub").mkdir(parents=True)
    (src / "sub" / "x.png").write_bytes(b"data")
    out = tmp_path / "out"
    out.mkdir()
    outside = tmp_path / "outside"
    outside.mkdir()
    try:
        (out / "sub").symlink_to(outside, target_is_directory=True)
    except OSError:
        pytest.skip("liens symboliques indisponibles")
    item = engine.scan_inputs([str(src)]).items[0]
    job = engine.plan_jobs([item], _by_kind(), out, ALL_ENC)[0]
    assert job.state == engine.STATE_ERROR and job.dest is None
    assert list(outside.iterdir()) == []

    # Le lien peut apparaître après la planification : le worker refuse avant toute écriture.
    from azimut.modules.convert.workers import ConvertOptions, ConvertWorker
    out2 = tmp_path / "out2"
    out2.mkdir()
    job2 = engine.plan_jobs([item], _by_kind(), out2, ALL_ENC)[0]
    assert job2.dest is not None and job2.output_base == out2
    (out2 / "sub").symlink_to(outside, target_is_directory=True)
    worker = ConvertWorker([], _by_kind(), out2, Path("ffmpeg"), Path("ffprobe"), ALL_ENC,
                           options=ConvertOptions(takeout=False, memory_guard=False))
    assert worker._convert_one(job2) == "error" and job2.state == engine.STATE_ERROR
    assert list(outside.iterdir()) == []
    part = tmp_path / "part.avif"
    part.write_bytes(b"new")
    with pytest.raises(OSError):
        worker._publish(job2, part, out2 / "sub" / "x.avif")
    assert list(outside.iterdir()) == [] and part.exists()

    # Chaque porte d'entrée d'écriture refuse un lien apparu après la planification.
    def linked_job(profile):
        suffix = getattr(profile, "out_ext", "") or ".bin"
        return engine.Job(0, SourceItem(src / "sub" / "x.png", src, "image", 3), profile,
                          dest=out2 / "sub" / f"x{suffix}", output_base=out2)

    entries = (
        (profiles.get_profile("image_avif"), lambda j: worker._convert_image(j, None)),
        (profiles.get_profile("image_heic"), lambda j: worker._convert_heic(j)),
        (profiles.get_profile("video_mp4_h264"), lambda j: worker._convert_stream(j, None)),
        (profiles.get_profile("image_avif"), lambda j: worker._copy(j, j.dest, "test")),
        (profiles.get_profile("image_avif"), lambda j: worker._keep_source(j)),
    )
    for profile, call in entries:
        j = linked_job(profile)
        assert call(j) == "error" and j.state == engine.STATE_ERROR
        assert list(outside.iterdir()) == []
    j = linked_job(profiles.get_profile("image_avif"))
    tmp_file = tmp_path / "tmp.bin"
    tmp_file.write_bytes(b"x")
    assert worker._finish(j, tmp_file, 0.0) == "error" and j.state == engine.STATE_ERROR
    assert not tmp_file.exists() and list(outside.iterdir()) == []

    # ExifTool ne doit pas écrire dans un dossier temporaire devenu hors périmètre.
    worker._exiftool = Path("exiftool")
    j = linked_job(profiles.get_profile("image_avif"))
    before = worker._metadata_skipped
    worker._copy_metadata(j.item.path, j.dest, job=j)
    assert worker._metadata_skipped == before + 1 and list(outside.iterdir()) == []
    jv = linked_job(profiles.get_profile("video_mp4_h264"))
    before = worker._metadata_skipped
    worker._copy_location(jv.item.path, jv.dest, job=jv)
    assert worker._metadata_skipped == before + 1 and list(outside.iterdir()) == []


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


# ── Lot S4b : annulation, durée, sonde en cache, manifeste, liste des problèmes ──
def test_copy_metadata_propagates_cancellation(tmp_path):
    from azimut.modules.convert.workers import ConvertWorker

    class Fake(ConvertWorker):
        def __init__(self):
            super().__init__([], {}, None, Path("ffmpeg"), Path("ffprobe"), ALL_ENC,
                             exiftool=Path("exiftool"))

        def run_process(self, cmd, **kwargs):
            return ProcessResult(-1, "", "", cancelled=True)

    source = tmp_path / "a.jpg"
    source.write_bytes(b"source")
    target = tmp_path / "b.png"
    target.write_bytes(b"target")
    with pytest.raises(CancelledError):
        Fake()._copy_metadata(source, target)
    assert target.read_bytes() == b"target"


def test_inject_treats_cancelled_exiftool_as_cancelled(tmp_path, monkeypatch):
    from types import SimpleNamespace
    from azimut.modules.convert import workers as workers_module

    out = tmp_path / "out"
    out.mkdir()
    source = tmp_path / "a.jpg"
    source.write_bytes(b"source")
    final = out / "a.jpg"
    final.write_bytes(b"new")
    job = Job(0, SourceItem(source, tmp_path, "image", 6), profiles.get_profile("image_jpeg"),
              dest=final, final=final, output_base=out)
    sidecar = SimpleNamespace(has_gps=False)

    def fake_inject(path, sidecar, *, tz, entries, exiftool, run, log):
        run(["exiftool"])
        return SimpleNamespace(written=False, unavailable=False)

    monkeypatch.setattr(workers_module.tk, "inject_sidecar", fake_inject)

    class Fake(workers_module.ConvertWorker):
        def __init__(self):
            super().__init__([], {}, out, Path("ffmpeg"), Path("ffprobe"), ALL_ENC,
                             options=workers_module.ConvertOptions(takeout=True, memory_guard=False),
                             exiftool=Path("exiftool"))

        def run_process(self, cmd, **kwargs):
            return ProcessResult(-1, "", "", cancelled=True)

    with pytest.raises(CancelledError):
        Fake()._inject(job, sidecar)


def test_inject_propagates_cancellation_when_exiftool_returns_normally(tmp_path, monkeypatch):
    from azimut.modules.convert import workers as workers_module

    out = tmp_path / "out"
    out.mkdir()
    source = tmp_path / "a.jpg"
    source.write_bytes(b"source")
    final = out / "a.jpg"
    final.write_bytes(b"new")
    job = Job(0, SourceItem(source, tmp_path, "image", 6), profiles.get_profile("image_jpeg"),
              dest=final, final=final, output_base=out)
    sidecar = SimpleNamespace(has_gps=False)

    class Fake(workers_module.ConvertWorker):
        def __init__(self):
            super().__init__([], {}, out, Path("ffmpeg"), Path("ffprobe"), ALL_ENC,
                             options=workers_module.ConvertOptions(takeout=True, memory_guard=False),
                             exiftool=Path("exiftool"))

        def run_process(self, cmd, **kwargs):
            return ProcessResult(0, "", "")

    worker = Fake()

    def fake_inject(path, sidecar, *, tz, entries, exiftool, run, log):
        worker.cancel()
        return SimpleNamespace(written=True, unavailable=False)

    monkeypatch.setattr(workers_module.tk, "inject_sidecar", fake_inject)
    with pytest.raises(CancelledError):
        worker._inject(job, sidecar)
    assert final.exists()


def test_cancel_during_inject_removes_output_even_when_inject_returns_true(tmp_path):
    from azimut.modules.convert.workers import ConvertOptions, ConvertWorker

    src = tmp_path / "in"
    src.mkdir()
    source = src / "a.jpg"
    source.write_bytes(b"source")
    out = tmp_path / "out"
    out.mkdir()
    profile = profiles.get_profile("image_jpeg")
    item = SourceItem(source, src, "image", source.stat().st_size)
    job = Job(0, item, profile, dest=out / "a.jpg", output_base=out)

    class Fake(ConvertWorker):
        def __init__(self):
            super().__init__([item], {"image": profile}, out, Path("ffmpeg"), Path("ffprobe"), ALL_ENC,
                             options=ConvertOptions(takeout=True, memory_guard=False),
                             exiftool=Path("exiftool"))

        def _sidecar_for(self, item):
            return object()

        def _convert_image(self, job, sidecar):
            job.dest.write_bytes(b"converted")
            job.final = job.dest
            self._set_state(job, engine.STATE_DONE, 100)
            return "ok"

        def _inject(self, job, sidecar):
            self.cancel()
            return True

    worker = Fake()
    with pytest.raises(CancelledError):
        worker._convert_one(job)
    assert job.final is None and job.state == engine.STATE_CANCELLED
    assert not job.dest.exists()
    manifests: dict[Path, dict] = {out: {}}
    worker._save_manifests([job], manifests)
    assert engine.load_manifest(out) == {} and manifests[out] == {}


def test_cancel_during_inject_removes_output_and_next_pass_is_pending(tmp_path, qapp):
    from azimut.modules.convert.workers import ConvertOptions, ConvertWorker

    src = tmp_path / "in"
    src.mkdir()
    source = src / "a.jpg"
    source.write_bytes(b"source")
    out = tmp_path / "out"
    out.mkdir()
    profile = profiles.get_profile("image_jpeg")
    item = SourceItem(source, src, "image", source.stat().st_size)
    job = Job(0, item, profile, dest=out / "a.jpg", output_base=out)

    class Fake(ConvertWorker):
        def __init__(self):
            super().__init__([item], {"image": profile}, out, Path("ffmpeg"), Path("ffprobe"), ALL_ENC,
                             options=ConvertOptions(takeout=True, memory_guard=False),
                             exiftool=Path("exiftool"))

        def _sidecar_for(self, item):
            return object()

        def _convert_image(self, job, sidecar):
            job.dest.write_bytes(b"converted")
            job.final = job.dest
            self._set_state(job, engine.STATE_DONE, 100)
            return "ok"

        def _inject(self, job, sidecar):
            raise CancelledError()

    worker = Fake()
    with pytest.raises(CancelledError):
        worker._convert_one(job)
    assert job.final is None and job.state == engine.STATE_CANCELLED
    assert not job.dest.exists()
    manifests: dict[Path, dict] = {out: {}}
    worker._save_manifests([job], manifests)
    assert engine.load_manifest(out) == {} and manifests[out] == {}
    planned = engine.plan_jobs([item], {"image": profile}, out, ALL_ENC, check_disk=False,
                               manifests={out: engine.load_manifest(out)})
    assert planned[0].state == engine.STATE_PENDING


def test_check_output_flags_short_duration_as_problem(tmp_path):
    from azimut.modules.convert.workers import ConvertWorker

    class Fake(ConvertWorker):
        def __init__(self, result):
            super().__init__([], {}, None, Path("ffmpeg"), Path("ffprobe"), ALL_ENC)
            self.result = result

        def run_process(self, cmd, **kwargs):
            return self.result

    item = SourceItem(tmp_path / "film.mkv", tmp_path, "video", 10)
    job = Job(0, item, profiles.get_profile("video_mp4_h264"))
    tmp = tmp_path / "x.part.mp4"
    warning = Fake(ProcessResult(0, "60\n", ""))
    assert warning._check_output("film.mkv", tmp, 100.0, job=job) is None
    assert warning._problems == [("DUREE_COURTE", "film.mkv")]
    close = Fake(ProcessResult(0, "99.5\n", ""))
    assert close._check_output("film.mkv", tmp, 100.0, job=job) is None
    assert close._problems == []
    unknown = Fake(ProcessResult(0, "N/A\n", ""))
    assert unknown._check_output("film.mkv", tmp, 100.0, job=job) is None
    assert unknown._problems == [("DUREE_INCONNUE", "film.mkv")]


def test_passthrough_probe_verdict_is_cached_by_size_and_mtime(tmp_path):
    from azimut.modules.convert.workers import ConvertWorker

    src = tmp_path / "a.webm"
    src.write_bytes(b"one")
    item = SourceItem(src, None, "video", src.stat().st_size)
    profile = profiles.get_profile("video_webm_av1")
    job = Job(0, item, profile)
    job.passthrough = True

    class Fake(ConvertWorker):
        def __init__(self):
            super().__init__([], {}, None, Path("ffmpeg"), Path("ffprobe"), ALL_ENC)
            self.probes = 0
            self.statuses: list[str] = []
            self.status.connect(self.statuses.append)

        def _media_probe(self, source):
            self.probes += 1
            return MediaProbe(video_codec="av1", format_name="matroska,webm",
                              audio=[{"codec_name": "opus", "channels": 2}], audio_total=1)

    worker = Fake()
    worker._verify_passthrough_jobs([job])
    assert worker.probes == 1 and job.passthrough and worker.statuses
    assert worker._passthrough_problem(job) is None
    assert worker.probes == 1
    src.write_bytes(b"two-longer")
    assert worker._passthrough_problem(job) is None
    assert worker.probes == 2


def test_probe_failure_warns_records_problem_and_refuses_stream_copy(tmp_path):
    from azimut.modules.convert.workers import ConvertOptions, ConvertWorker

    out = tmp_path / "out"
    out.mkdir()
    src = tmp_path / "film.mkv"
    src.write_bytes(b"video")
    item = SourceItem(src, tmp_path, "video", src.stat().st_size)
    video_copy = profiles.get_profile("video_mkv_original")
    audio_copy = replace(profiles.get_profile("audio_mp3"), audio_copy=True)

    class Fake(ConvertWorker):
        def __init__(self):
            super().__init__([], {}, out, Path("ffmpeg"), Path("ffprobe"), ALL_ENC,
                             options=ConvertOptions(memory_guard=False))
            self.calls: list[list[str]] = []
            self.logs: list[tuple[str, str]] = []
            self.log.connect(lambda level, text: self.logs.append((level, text)))

        def _media_probe(self, source):
            return None

        def run_process(self, cmd, **kwargs):
            self.calls.append([str(part) for part in cmd])
            return ProcessResult(0, "", "")

    for profile in (video_copy, audio_copy):
        job = Job(0, item, profile, dest=out / f"film{profile.out_ext or '.mkv'}", output_base=out)
        worker = Fake()
        assert worker._convert_stream(job, None) == "error"
        assert job.state == engine.STATE_ERROR
        assert worker._problems == [("SONDE", "film.mkv")]
        assert worker.calls == []
        assert any(level == "WARN" and "sonde FFprobe en échec" in text for level, text in worker.logs)
        assert any(level == "ERR" and "copie de flux refusée" in text for level, text in worker.logs)

    job = Job(0, item, profiles.get_profile("video_mp4_h264"), dest=out / "film.mp4", output_base=out)

    class Continue(Fake):
        def _probe_duration(self, source):
            return 10.0

        def run_process(self, cmd, **kwargs):
            self.calls.append([str(part) for part in cmd])
            return ProcessResult(1, "", "Invalid data found when processing input")

    worker = Continue()
    assert worker._convert_stream(job, None) != "ok"
    assert worker._problems == [("SONDE", "film.mkv")]
    assert any(level == "WARN" and "sonde FFprobe en échec" in text for level, text in worker.logs)
    assert worker.calls and any(Path(cmd[0]).name.startswith("ffmpeg") for cmd in worker.calls)


def test_probe_failure_copy_refusal_records_one_problem_without_ffmpeg(qapp, tmp_path, monkeypatch):
    from azimut.modules.convert.workers import ConvertOptions, ConvertWorker

    out = tmp_path / "out"
    out.mkdir()
    src = tmp_path / "in"
    src.mkdir()
    source = src / "film.mkv"
    source.write_bytes(b"video")
    profile = profiles.get_profile("video_mp4_original")
    item = SourceItem(source, src, "video", source.stat().st_size)
    job = Job(0, item, profile, dest=out / "film.mp4", output_base=out)

    class Fake(ConvertWorker):
        def _media_probe(self, source):
            return None

        def run_process(self, cmd, **kwargs):
            raise AssertionError("aucun sous-processus ne doit être lancé")

    monkeypatch.setattr(engine, "plan_jobs", lambda *a, **k: [job])
    worker = Fake([item], {"video": profile}, out, Path("ffmpeg"), Path("ffprobe"), ALL_ENC,
                  options=ConvertOptions(memory_guard=False, deinterlace=False))
    worker.do_work()
    assert worker.error_count == 1 and job.state == engine.STATE_ERROR
    problems = next(out.glob("*problemes.txt")).read_text(encoding="utf-8")
    assert problems.count("film.mkv") == 1
    assert "SONDE\tfilm.mkv" in problems and "ERREUR\t" not in problems


def test_video_stops_retrying_after_two_short_output_verdicts(tmp_path):
    from azimut.modules.convert.workers import ConvertOptions, ConvertWorker

    out = tmp_path / "out"
    out.mkdir()
    src = tmp_path / "film.mkv"
    src.write_bytes(b"video")
    profile = profiles.get_profile("video_mp4_h264")
    item = SourceItem(src, tmp_path, "video", src.stat().st_size)
    job = Job(0, item, profile, dest=out / "film.mp4", output_base=out)

    class Fake(ConvertWorker):
        def __init__(self):
            super().__init__([], {}, out, Path("ffmpeg"), Path("ffprobe"), ALL_ENC,
                             options=ConvertOptions(memory_guard=False))
            self.encodings = 0
            self.logs: list[tuple[str, str]] = []
            self.log.connect(lambda level, text: self.logs.append((level, text)))

        def _media_probe(self, source):
            return MediaProbe(duration=1000.0, width=640, height=480, video_codec="h264",
                              format_name="matroska,webm")

        def run_process(self, cmd, **kwargs):
            if Path(str(cmd[0])).name.startswith("ffprobe"):
                return ProcessResult(0, "100\n", "")
            self.encodings += 1
            return ProcessResult(0, "", "")

    worker = Fake()
    assert worker._convert_stream(job, None) == "error"
    assert job.state == engine.STATE_ERROR
    assert worker.encodings == 2
    assert any(level == "ERR" and "sortie trop courte à deux reprises" in text
               for level, text in worker.logs)


def test_manifest_periodic_flush_writes_all_pending_jobs(qapp, tmp_path, monkeypatch):
    from azimut.modules.convert.workers import ConvertOptions, ConvertWorker

    out = tmp_path / "out"
    out.mkdir()
    src = tmp_path / "in"
    src.mkdir()
    profile = profiles.get_profile("image_jpeg")
    jobs: list[Job] = []
    for index in range(25):
        source = src / f"img{index}.jpg"
        source.write_bytes(b"x")
        jobs.append(Job(index, SourceItem(source, src, "image", 1), profile,
                        dest=out / f"img{index}.jpg", output_base=out))
    snapshots: list[int] = []

    class Fake(ConvertWorker):
        def _convert_one(self, job):
            job.dest.write_bytes(b"out")
            job.final = job.dest
            self._set_state(job, engine.STATE_DONE, 100)
            return "ok"

        def _save_manifests(self, jobs, manifests, *, only_job=None):
            if only_job is not None:
                count = 1 if isinstance(only_job, Job) else len(list(only_job))
                snapshots.append(count)
            return ConvertWorker._save_manifests(self, jobs, manifests, only_job=only_job)

    monkeypatch.setattr(engine, "plan_jobs", lambda *a, **k: jobs)
    worker = Fake([j.item for j in jobs], {"image": profile}, out, Path("ffmpeg"), Path("ffprobe"),
                  ALL_ENC, options=ConvertOptions(memory_guard=False))
    stats = worker.do_work()
    assert worker.error_count == 0 and stats["missing"] == 0
    assert snapshots[0] == 25
    assert len(engine.load_manifest(out)) == 25


def test_copy_file_keeps_dates_and_makes_readonly_source_writable(tmp_path):
    import stat
    from azimut.modules.convert.workers import ConvertWorker

    source = tmp_path / "source.bin"
    source.write_bytes(b"payload")
    try:
        os.chmod(source, 0o444)
    except OSError:
        pytest.skip("droits en lecture seule indisponibles")
    os.utime(source, (1_600_000_000, 1_600_000_000))
    target = tmp_path / "target.bin"
    worker = ConvertWorker([], {}, None, Path("ffmpeg"), Path("ffprobe"), ALL_ENC)
    try:
        worker._copy_file(source, target)
        mode = stat.S_IMODE(target.stat().st_mode)
        if os.name == "posix":
            assert mode & 0o777 == 0o644
        assert mode & stat.S_IWUSR and not mode & (stat.S_ISUID | stat.S_ISGID | stat.S_ISVTX)
        assert target.stat().st_mtime_ns == source.stat().st_mtime_ns == 1_600_000_000_000_000_000
        with open(target, "ab"):
            pass
        assert target.read_bytes() == b"payload"
    finally:
        os.chmod(source, 0o644)


def test_copy_file_strips_special_permission_bits(tmp_path):
    import stat
    from azimut.modules.convert.workers import ConvertWorker

    source = tmp_path / "source.bin"
    source.write_bytes(b"payload")
    try:
        os.chmod(source, 0o4755)
    except OSError:
        pytest.skip("bits spéciaux indisponibles")
    if not source.stat().st_mode & stat.S_ISUID:
        pytest.skip("setuid non appliqué")
    target = tmp_path / "target.bin"
    worker = ConvertWorker([], {}, None, Path("ffmpeg"), Path("ffprobe"), ALL_ENC)
    worker._copy_file(source, target)
    mode = stat.S_IMODE(target.stat().st_mode)
    assert mode & 0o777 == 0o755
    assert not mode & (stat.S_ISUID | stat.S_ISGID | stat.S_ISVTX)
    assert target.read_bytes() == b"payload"


def test_problems_file_is_private_sanitized_and_does_not_follow_symlink(tmp_path, monkeypatch):
    from datetime import datetime as real_datetime
    from azimut.modules.convert import workers as workers_module

    out = tmp_path / "out"
    out.mkdir()
    source = tmp_path / "in" / "a.jpg"
    source.parent.mkdir()
    source.write_bytes(b"x")
    profile = profiles.get_profile("image_jpeg")
    item = SourceItem(source, source.parent, "image", 1)
    job = Job(0, item, profile, dest=out / "a.jpg", output_base=out)

    class FixedDatetime(real_datetime):
        @classmethod
        def now(cls, tz=None):
            return cls(2026, 1, 2, 3, 4, 5)

    monkeypatch.setattr(workers_module, "datetime", FixedDatetime)
    outside = tmp_path / "outside.txt"
    outside.write_text("intact", encoding="utf-8")
    problem_path = out / "azimut_convert_2026-01-02_03-04-05_problemes.txt"
    try:
        problem_path.symlink_to(outside)
    except OSError:
        pytest.skip("liens symboliques indisponibles")
    worker = workers_module.ConvertWorker([], {}, out, Path("ffmpeg"), Path("ffprobe"), ALL_ENC)
    worker._problems = [("ERREUR", "a\tb\nc.jpg")]
    worker._write_problems([job])
    assert outside.read_text(encoding="utf-8") == "intact"
    assert not problem_path.is_symlink() and problem_path.is_file()
    if os.name == "posix":
        assert problem_path.stat().st_mode & 0o777 == 0o600      # Windows ne gère pas ce mode POSIX
    lines = problem_path.read_text(encoding="utf-8").splitlines()
    assert lines[0].startswith("TYPE\tFICHIER") and lines[1:] == ["ERREUR\ta b c.jpg"]


def test_save_manifest_refuses_oversized_without_touching_previous(tmp_path, monkeypatch):
    base = tmp_path / "out"
    base.mkdir()
    manifest = base / engine.MANIFEST_NAME
    manifest.write_text('{"old": {}}', encoding="utf-8")
    monkeypatch.setattr(engine, "MAX_MANIFEST_BYTES", 256)
    with pytest.raises(engine.ManifestTooLargeError) as exc:
        engine.save_manifest(base, {"k": "x" * 1000}, locked=True)
    assert isinstance(exc.value, OSError)
    assert json.loads(manifest.read_text(encoding="utf-8")) == {"old": {}}
    assert [p.name for p in base.iterdir()] == [engine.MANIFEST_NAME]


def test_convert_refuses_symlink_and_fifo_sources(tmp_path):
    from azimut.modules.convert.workers import ConvertOptions, ConvertWorker

    out = tmp_path / "out"
    out.mkdir()
    profs = _by_kind()
    worker = ConvertWorker([], profs, out, Path("ffmpeg"), Path("ffprobe"), ALL_ENC,
                           options=ConvertOptions(memory_guard=False))
    real = tmp_path / "real.pdf"
    real.write_bytes(b"%PDF-1.4 contenu")
    link = tmp_path / "doc.pdf"
    try:
        link.symlink_to(real)
    except OSError:
        pytest.skip("liens symboliques indisponibles")
    item = SourceItem(link, None, OTHER_KIND, real.stat().st_size)
    job = Job(0, item, profs[OTHER_KIND], dest=out / "doc.pdf")
    assert worker._convert_one(job) == "error"
    assert job.state == engine.STATE_ERROR and not (out / "doc.pdf").exists()
    with pytest.raises(OSError):
        worker._copy_file(link, out / "copie.pdf")

    if hasattr(os, "mkfifo"):
        fifo = tmp_path / "tube.pdf"
        os.mkfifo(fifo)
        item2 = SourceItem(fifo, None, OTHER_KIND, 0)
        job2 = Job(1, item2, profs[OTHER_KIND], dest=out / "tube.pdf")
        started = time.monotonic()
        assert worker._convert_one(job2) == "error"
        assert job2.state == engine.STATE_ERROR and not (out / "tube.pdf").exists()
        assert time.monotonic() - started < 1.0
        started = time.monotonic()
        with pytest.raises(OSError):
            worker._copy_file(fifo, out / "copie-tube.pdf")
        assert time.monotonic() - started < 1.0


# ── Performance disque, manifeste et capacité (R4) ───────────────────────────
def test_disk_shortfalls_skips_headers_for_lossy_output_with_ample_space(tmp_path, monkeypatch):
    calls: list[Path] = []
    monkeypatch.setattr(engine.imaging, "image_info",
                        lambda path: calls.append(path) or ((1000, 1000), False))
    monkeypatch.setattr(engine.shutil, "disk_usage", lambda _path: SimpleNamespace(free=10**12))
    avif = profiles.get_profile("image_avif")
    items = [SourceItem(tmp_path / f"a{i}.jpg", None, "image", 1000) for i in range(5)]
    assert engine.disk_shortfalls(items, tmp_path / "out", profiles={"image": avif}) == []
    assert calls == []


def test_disk_shortfalls_reads_headers_when_space_is_tight(tmp_path, monkeypatch):
    calls: list[Path] = []
    monkeypatch.setattr(engine.imaging, "image_info",
                        lambda path: calls.append(path) or ((100, 100), True))
    free = 10 * 1024 * 1024
    monkeypatch.setattr(engine.shutil, "disk_usage", lambda _path: SimpleNamespace(free=free))
    avif = profiles.get_profile("image_avif")
    items = [SourceItem(tmp_path / f"a{i}.jpg", None, "image", 1000) for i in range(2)]
    out = tmp_path / "out"
    shortfalls = engine.disk_shortfalls(items, out, profiles={"image": avif})
    assert calls == [items[0].path, items[1].path]
    expected_required = 2 * 65_536 + engine.DISK_MARGIN + 4 * (100 * 100 * 4)
    assert shortfalls == [(out, expected_required, free)]


def test_manifest_json_is_compact_and_roundtrips(tmp_path):
    data = {f"f{i:04d}.bin": {"dest_size": i} for i in range(1005)}
    data["caf\ud800"] = {"dest_size": 1}
    old = json.dumps(data, indent=2, sort_keys=True, ensure_ascii=True)
    new = engine._encode_manifest_json(data)
    assert json.loads(new) == json.loads(old)
    assert "\n" not in new and ": " not in new and ", " not in new
    base = tmp_path / "out"
    base.mkdir()
    engine.save_manifest(base, data, locked=True)
    raw = (base / engine.MANIFEST_NAME).read_text(encoding="utf-8")
    assert raw == new and json.loads(raw) == json.loads(old)


def test_load_manifest_does_not_preallocate_max_bytes(tmp_path):
    base = tmp_path / "out"
    base.mkdir()
    path = base / engine.MANIFEST_NAME
    data = {f"f{i}": {"dest_size": i} for i in range(500)}
    path.write_text(json.dumps(data), encoding="utf-8")
    engine.load_manifest(base)                                  # imports et warm-up
    tracemalloc.start()
    try:
        loaded = engine.load_manifest(base)
        _current, peak = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()
    assert loaded == data
    assert peak < 2 * 1024 * 1024


def test_worker_manifest_overflow_marks_base_full(qapp, tmp_path, monkeypatch):
    from azimut.modules.convert.workers import ConvertWorker

    out = tmp_path / "out"
    out.mkdir()
    source = tmp_path / "a.jpg"
    source.write_bytes(b"source")
    profile = profiles.get_profile("image_jpeg")
    item = SourceItem(source, None, "image", source.stat().st_size)
    dest = out / "a.jpg"
    dest.write_bytes(b"out")
    job = Job(0, item, profile, dest=dest, final=dest, state=engine.STATE_DONE, output_base=out)
    worker = ConvertWorker([], {"image": profile}, out, Path("ffmpeg"), Path("ffprobe"), ALL_ENC)
    logs: list[tuple[str, str]] = []
    worker.log.connect(lambda level, text: logs.append((level, text)))
    monkeypatch.setattr(engine, "MAX_MANIFEST_BYTES", 128)
    worker._save_manifests([job], {out: {}}, only_job=job)
    assert out in worker._manifest_full_bases
    assert not (out / engine.MANIFEST_NAME).exists()
    assert any(level == "ERR" and "saturé" in text for level, text in logs)


def test_worker_warns_on_manifest_capacity_and_stops_following_jobs(qapp, tmp_path, monkeypatch):
    from azimut.modules.convert.workers import ConvertOptions, ConvertWorker

    out = tmp_path / "out"
    out.mkdir()
    src = tmp_path / "in"
    src.mkdir()
    profile = profiles.get_profile("image_jpeg")
    jobs: list[Job] = []
    for i in range(30):
        source = src / f"img{i}.jpg"
        source.write_bytes(b"x")
        jobs.append(Job(i, SourceItem(source, src, "image", 1), profile,
                        dest=out / f"img{i}.jpg", output_base=out))
    converted: list[int] = []

    class Fake(ConvertWorker):
        def _convert_one(self, job):
            converted.append(job.index)
            job.dest.write_bytes(b"out")
            job.final = job.dest
            self._set_state(job, engine.STATE_DONE, 100)
            return "ok"

        def _verify(self, jobs):
            return 0

        def _write_problems(self, jobs):
            return None

    monkeypatch.setattr(engine, "plan_jobs", lambda *a, **k: jobs)
    monkeypatch.setattr(engine, "MAX_MANIFEST_BYTES", 1024)
    logs: list[tuple[str, str]] = []
    worker = Fake([j.item for j in jobs], {"image": profile}, out, Path("ffmpeg"), Path("ffprobe"),
                  ALL_ENC, options=ConvertOptions(memory_guard=False))
    worker.log.connect(lambda level, text: logs.append((level, text)))
    worker.do_work()
    assert any(level == "WARN" and "Manifeste de reprise volumineux" in text for level, text in logs)
    assert converted == list(range(25))                 # le lot périodique de 25 déclenche le refus
    assert any(level == "ERR" and "saturé" in text for level, text in logs)
    assert out in worker._manifest_full_bases
    assert all(job.state == engine.STATE_ERROR for job in jobs[25:])
    assert not (out / engine.MANIFEST_NAME).exists()
