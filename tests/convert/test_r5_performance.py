"""Régressions R5 : performance et contrats des chemins chauds de Convert."""
from __future__ import annotations

import json
import os
import struct
import subprocess
import sys
import threading
import time
import types
import weakref
import zlib
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest

from azimut.core.workers import CancelledError, ProcessResult
from azimut.modules.convert import engine, imaging, profiles
from azimut.modules.convert import workers as workers_module
from azimut.modules.convert.engine import Job, SourceItem
from azimut.modules.convert.profiles import OTHER_KIND

ALL_ENC = frozenset({"libsvtav1", "libaom-av1", "libx264", "mjpeg", "libwebp",
                     "libmp3lame", "aac", "libopus"})


def _worker(tmp_path=None, **kwargs):
    by_kind = {k: profiles.default_profile(k) for k in profiles.KINDS}
    by_kind[OTHER_KIND] = profiles.COPY_PROFILE
    out = tmp_path / "out" if tmp_path is not None else None
    return workers_module.ConvertWorker(
        [], by_kind, out, Path("ffmpeg"), Path("ffprobe"), ALL_ENC,
        options=workers_module.ConvertOptions(memory_guard=False, deinterlace=False,
                                              **kwargs.pop("options", {})),
        **kwargs)


def _make_chunk(kind: bytes, payload: bytes) -> bytes:
    return (struct.pack(">I", len(payload)) + kind + payload
            + struct.pack(">I", zlib.crc32(kind + payload) & 0xFFFFFFFF))


def _png_with_text(path: Path, key: bytes, value: bytes, *, after_idat: bool = False) -> None:
    from PIL import Image
    Image.new("RGB", (40, 20), "red").save(path)
    data = path.read_bytes()
    pos = 8
    chunks = []
    while pos < len(data):
        size = struct.unpack(">I", data[pos:pos + 4])[0]
        chunks.append((data[pos + 4:pos + 8], data[pos:pos + 12 + size]))
        pos += 12 + size
    out = bytearray(data[:8])
    for kind, raw in chunks:
        if kind == b"IEND":
            out += _make_chunk(b"tEXt", key + b"\0" + value)
        out += raw
    if after_idat:
        # Place le texte juste avant IEND, donc après IDAT.
        out = bytearray(data[:8])
        for kind, raw in chunks:
            if kind == b"IEND":
                out += _make_chunk(b"tEXt", key + b"\0" + value)
            out += raw
    path.write_bytes(out)


def _tiff_orientation(orientation: int) -> bytes:
    return (b"II*\0" + struct.pack("<I", 8) + struct.pack("<H", 1)
            + struct.pack("<HHII", 0x0112, 3, 1, orientation) + struct.pack("<I", 0))


# ── P1 : HEIC sans PNG intermédiaire ────────────────────────────────────────
def test_save_heic_image_keeps_only_png_transmitted_info(tmp_path, monkeypatch):
    from PIL import Image
    seen = {}

    def fake_save(self, target, *, format=None, quality=None, **kwargs):
        seen["format"], seen["quality"] = format, quality
        seen["info"] = dict(self.info)
        Path(target).write_bytes(b"heic")

    monkeypatch.setattr(Image.Image, "save", fake_save)
    im = Image.new("RGB", (8, 8), (1, 2, 3))
    im.info.update({"icc_profile": b"icc", "exif": b"exif", "dpi": (72, 72),
                    "xmp": b"xmp", "comment": b"comment"})
    target = tmp_path / "a.heic"
    imaging.save_heic_image(im, target, 77)
    assert seen["format"] == "HEIF" and seen["quality"] == 77
    assert seen["info"] == {"icc_profile": b"icc", "exif": b"exif", "dpi": (72, 72)}


def test_develop_image_heic_path_covers_orientation_modes_and_metadata(tmp_path):
    from PIL import Image
    for orientation in range(2, 9):
        src = tmp_path / f"o{orientation}.jpg"
        exif = Image.Exif()
        exif[0x0112] = orientation
        Image.new("RGB", (6, 4), "red").save(src, exif=exif)
        im = imaging.develop_image(src, for_png=False)
        expected = (4, 6) if orientation in (5, 6, 7, 8) else (6, 4)
        assert im.size == expected and im.mode == "RGB"
        im.close()
    rgba = tmp_path / "rgba.png"
    Image.new("RGBA", (5, 3), (1, 2, 3, 4)).save(rgba)
    assert imaging.develop_image(rgba, for_png=False).mode == "RGBA"
    palette = tmp_path / "palette.png"
    pal = Image.new("P", (5, 3))
    pal.putpalette([255, 0, 0, 0, 255, 0] + [0] * 762)
    pal.save(palette, transparency=0)
    assert imaging.develop_image(palette, for_png=False).mode == "RGBA"
    gray16 = tmp_path / "gray16.png"
    Image.new("I;16", (5, 3), 500).save(gray16)
    assert imaging.develop_image(gray16, for_png=False).mode == "L"
    cmyk = tmp_path / "cmyk.jpg"
    Image.new("CMYK", (5, 3), (0, 255, 255, 0)).save(cmyk)
    assert imaging.develop_image(cmyk, for_png=False).mode == "RGB"
    meta = tmp_path / "meta.jpg"
    exif = Image.Exif()
    exif[0x0112] = 1
    exif[0x010F] = "Appareil"
    Image.new("RGB", (5, 3), "blue").save(meta, exif=exif)
    kept = imaging.develop_image(meta, for_png=False)
    assert "exif" in kept.info and dict(kept.getexif())
    stripped = imaging.develop_image(meta, strip_metadata=True, for_png=False)
    assert "exif" not in stripped.info and not dict(stripped.getexif())
    kept.close()
    stripped.close()


@pytest.mark.skipif(not imaging.heif_available(), reason="pillow-heif requis")
def test_convert_heic_real_jpeg_creates_no_png(tmp_path, monkeypatch):
    from PIL import Image
    src = tmp_path / "a.jpg"
    Image.new("RGB", (40, 20), (10, 20, 30)).save(src, quality=95)
    out = tmp_path / "out"
    out.mkdir()
    profile = profiles.get_profile("image_heic")
    item = SourceItem(src, tmp_path, "image", src.stat().st_size)
    job = Job(0, item, profile, dest=out / "a.heic", output_base=out)
    worker = _worker(tmp_path, options={"strip_metadata": False})
    monkeypatch.setattr(imaging, "verify_image", lambda *a, **k: None)
    assert worker._convert_heic(job) == "ok"
    assert job.final is not None and job.final.exists()
    assert not list(out.glob("*.part.png")) and not list(out.glob(".azimut-png-*"))


# ── P2 / N2 : sessions ExifTool et délai proportionnel ─────────────────────
@pytest.mark.skipif(not __import__("shutil").which("exiftool"), reason="exiftool requis")
def test_exiftool_session_is_reused_per_thread_and_counts_tags(tmp_path, monkeypatch):
    from PIL import Image
    from azimut.modules.tags import api as tags

    exiftool = Path(__import__("shutil").which("exiftool"))
    source = tmp_path / "src.jpg"
    Image.new("RGB", (24, 16), "red").save(source)
    subprocess.run([str(exiftool), "-overwrite_original", "-q",
                    "-DateTimeOriginal=2020:01:02 03:04:05", str(source)], check=True)
    worker = _worker(tmp_path, exiftool=exiftool)
    worker._exiftool_batch = True
    created = []
    real_session = tags._ExifToolSession

    def factory(owner):
        session = real_session(owner)
        created.append(session)
        return session

    monkeypatch.setattr(tags, "_ExifToolSession", factory)
    targets = []
    for index in range(6):
        target = tmp_path / f"out{index}.jpg"
        Image.new("RGB", (24, 16), "blue").save(target)
        targets.append(target)
    try:
        for target in targets:
            worker._copy_metadata(source, target)
        assert len(created) == 1
        assert worker._metadata_copied == len(targets) and worker._metadata_skipped == 0
        for target in targets:
            res = subprocess.run([str(exiftool), "-s3", "-DateTimeOriginal", str(target)],
                                 capture_output=True, text=True)
            assert res.stdout.strip() == "2020:01:02 03:04:05"
    finally:
        worker._close_exiftool_sessions()
    assert not worker._exiftool_sessions
    assert all(session._proc is None for session in created)


def test_exiftool_timeout_scales_with_target_size(tmp_path, monkeypatch):
    from PIL import Image
    from azimut.modules.tags import api as tags
    from types import SimpleNamespace

    sparse = tmp_path / "big.mp4"
    sparse.write_bytes(b"")
    assert tags.write_timeout_for_size(20 * 1024 ** 3) >= 4000
    worker = _worker(tmp_path, exiftool=Path("exiftool"))
    fake_target = SimpleNamespace(stat=lambda: SimpleNamespace(st_size=20 * 1024 ** 3))
    assert worker._write_timeout(fake_target) >= 4000

    source = tmp_path / "src.jpg"
    target = tmp_path / "dst.jpg"
    Image.new("RGB", (8, 8), "red").save(source)
    Image.new("RGB", (8, 8), "blue").save(target)
    seen = {}

    def fake_write(tgt, args, timeout):
        seen["timeout"] = timeout
        return ProcessResult(0, "1 image files updated", "")

    monkeypatch.setattr(worker, "_write_timeout", lambda _target: 4000.0)
    monkeypatch.setattr(worker, "_exiftool_write", fake_write)
    worker._copy_metadata(source, target)
    assert seen["timeout"] == 4000.0 and worker._metadata_copied == 1


def test_exiftool_cancellation_cleans_temp_and_drops_session(tmp_path, monkeypatch):
    worker = _worker(tmp_path, exiftool=Path("exiftool"))
    worker._exiftool_batch = True
    target = tmp_path / "a.jpg"
    target.write_bytes(b"image")
    temp = Path(f"{target}_exiftool_tmp")

    class FakeSession:
        closed = False

        def execute(self, lines, timeout):
            temp.write_bytes(b"temp")
            raise CancelledError()

        def close(self, *, force=False):
            self.closed = True
            return None

    session = FakeSession()
    monkeypatch.setattr(worker, "_session_for_thread", lambda: (1, session))
    with pytest.raises(CancelledError):
        worker._exiftool_execute_lines(["-json", str(target.absolute())], 120.0, target=target)
    assert not temp.exists()
    assert session.closed and not worker._exiftool_sessions


# ── P3 / P4 : en-têtes, parité orientation, sémaphores ─────────────────────
def test_image_info_uses_native_probe_and_one_pillow_open_without_native(tmp_path, monkeypatch):
    from PIL import Image
    src = tmp_path / "a.jpg"
    Image.new("RGB", (64, 32), (10, 20, 30)).save(src)
    opens = []
    real_open = Image.open

    def counting_open(*args, **kwargs):
        opens.append(args[0] if args else kwargs.get("fp"))
        return real_open(*args, **kwargs)

    monkeypatch.setattr(Image, "open", counting_open)
    assert imaging.image_info(src) == ((64, 32), False)
    assert opens == []
    monkeypatch.setattr(imaging.native, "image_probe", lambda _path: None)
    assert imaging.image_info(src) == ((64, 32), False)
    assert len(opens) == 1


def test_png_without_orientation_does_not_load_pixels_with_native(tmp_path, monkeypatch):
    from PIL import Image
    src = tmp_path / "a.png"
    Image.new("RGB", (64, 32), "red").save(src)
    loaded = []
    original_load = Image.Image.load

    def counting_load(self):
        loaded.append(1)
        return original_load(self)

    monkeypatch.setattr(Image.Image, "load", counting_load)
    assert imaging.image_info(src) == ((64, 32), False)
    assert imaging.needs_pillow(src) is False
    assert loaded == []


def test_image_info_keeps_size_when_getexif_fails(tmp_path, monkeypatch):
    from PIL import Image
    src = tmp_path / "a.jpg"
    Image.new("RGB", (64, 32), "red").save(src)
    monkeypatch.setattr(imaging.native, "image_probe", lambda _path: None)

    def fail(*_args, **_kwargs):
        raise RuntimeError("exif")

    monkeypatch.setattr(Image.Image, "getexif", fail)
    assert imaging.image_info(src) == ((64, 32), False)


def test_worker_reports_decompression_bomb_message(tmp_path, monkeypatch):
    from PIL import Image as PILImage
    src = tmp_path / "big.png"
    src.write_bytes(b"x")
    out = tmp_path / "out"
    out.mkdir()
    profile = profiles.get_profile("image_jpeg")
    item = SourceItem(src, tmp_path, "image", 1)
    job = Job(0, item, profile, dest=out / "big.jpg", output_base=out)
    worker = _worker(tmp_path)
    monkeypatch.setattr(imaging, "is_multiframe", lambda *a, **k: False)
    monkeypatch.setattr(imaging, "image_info", lambda *a, **k: (_ for _ in ()).throw(
        PILImage.DecompressionBombError("too many pixels")))
    logs = []
    worker.log.connect(lambda level, text: logs.append((level, text)))
    assert worker._convert_image(job, None) == "error"
    assert job.state == engine.STATE_ERROR
    assert any(level == "ERR" and "image trop grande pour être convertie" in text for level, text in logs)


def test_orientation_parity_native_and_pillow_on_xmp_late_exif_and_raw_profile(tmp_path):
    from PIL import Image

    exiftool = __import__("shutil").which("exiftool")
    if exiftool:
        for ext, fmt, orientation in (("jpg", "JPEG", 6), ("webp", "WEBP", 7)):
            path = tmp_path / f"xmp.{ext}"
            Image.new("RGB", (40, 20), "red").save(path, fmt)
            subprocess.run([exiftool, "-overwrite_original", "-q",
                            f"-XMP-tiff:Orientation#={orientation}", str(path)], check=True)
            with Image.open(path) as im:
                assert im.getexif().get(0x0112, 1) == orientation
            assert imaging.native.image_probe(path)[2] == orientation

    # PNG avec XMP seul (orientation 5) et eXIf placé après IDAT (orientation 6).
    xmp = b'<x:xmpmeta><rdf:Description xmlns:tiff="http://ns.adobe.com/tiff/1.0/" tiff:Orientation="5"/></rdf:xmpmeta>'
    xmp_png = tmp_path / "xmp.png"
    _png_with_text(xmp_png, b"XML:com.adobe.xmp", xmp)
    with Image.open(xmp_png) as im:
        assert im.getexif().get(0x0112, 1) == 5
    assert imaging.native.image_probe(xmp_png)[2] == 5

    late = tmp_path / "late.png"
    Image.new("RGB", (40, 20), "red").save(late)
    data = late.read_bytes()
    pos = 8
    chunks = []
    while pos < len(data):
        size = struct.unpack(">I", data[pos:pos + 4])[0]
        chunks.append((data[pos + 4:pos + 8], data[pos:pos + 12 + size]))
        pos += 12 + size
    out = bytearray(data[:8])
    for kind, raw in chunks:
        if kind == b"IEND":
            out += _make_chunk(b"eXIf", _tiff_orientation(6))
        out += raw
    late.write_bytes(out)
    with Image.open(late) as im:
        assert im.getexif().get(0x0112, 1) == 6
    assert imaging.native.image_probe(late)[2] == 6

    raw = tmp_path / "profile.png"
    raw_profile = b"exif\n  40\n  20\n" + _tiff_orientation(8).hex().encode()
    _png_with_text(raw, b"Raw profile type exif", raw_profile)
    with Image.open(raw) as im:
        assert im.getexif().get(0x0112, 1) == 8
    assert imaging.native.image_probe(raw)[2] == 8


def test_image_size_jpeg_header_does_not_wait_for_heavy_slots(tmp_path):
    from PIL import Image
    src = tmp_path / "a.jpg"
    Image.new("RGB", (64, 32), "red").save(src)
    imaging._PILLOW_SLOTS.acquire()
    imaging._PILLOW_SLOTS.acquire()
    try:
        result = {}

        def run():
            result["size"] = imaging.image_size(src)

        thread = threading.Thread(target=run)
        t0 = time.monotonic()
        thread.start()
        thread.join(timeout=1.0)
        assert not thread.is_alive() and time.monotonic() - t0 < 1.0
        assert result["size"] == (64, 32)
    finally:
        imaging._PILLOW_SLOTS.release()
        imaging._PILLOW_SLOTS.release()


def test_pillow_slot_wait_is_cancellable_and_worker_does_not_start_prepare(tmp_path, monkeypatch):
    from PIL import Image
    src = tmp_path / "a.tif"
    Image.new("RGB", (32, 16), "red").save(src)
    imaging._PILLOW_SLOTS.acquire()
    imaging._PILLOW_SLOTS.acquire()
    try:
        calls = []
        monkeypatch.setattr(imaging, "_prepare_png", lambda *a, **k: calls.append(1))
        flag = threading.Event()
        exceptions = []

        def wait():
            try:
                imaging.prepare_png(src, tmp_path, cancel=flag.is_set)
            except BaseException as exc:  # noqa: BLE001 - remonté au test
                exceptions.append(exc)

        thread = threading.Thread(target=wait)
        thread.start()
        time.sleep(0.1)
        assert thread.is_alive()
        flag.set()
        thread.join(timeout=2.0)
        assert not thread.is_alive()
        assert exceptions and isinstance(exceptions[0], InterruptedError)
        assert calls == []

        out = tmp_path / "out"
        out.mkdir()
        profile = profiles.get_profile("image_jpeg")
        item = SourceItem(src, tmp_path, "image", src.stat().st_size)
        job = Job(0, item, profile, dest=out / "a.jpg", output_base=out)
        worker = _worker(tmp_path)
        result = []

        def convert():
            try:
                result.append(worker._convert_image(job, None))
            except BaseException as exc:  # noqa: BLE001 - remonté au test
                result.append(exc)

        convert_thread = threading.Thread(target=convert)
        convert_thread.start()
        time.sleep(0.1)
        worker.cancel()
        convert_thread.join(timeout=2.0)
        assert not convert_thread.is_alive()
        assert result and isinstance(result[0], CancelledError)
        assert job.state != engine.STATE_ERROR
        assert calls == [] and not list(out.iterdir())
    finally:
        imaging._PILLOW_SLOTS.release()
        imaging._PILLOW_SLOTS.release()


# ── P5 : cache MediaProbe, parallèle et pause ───────────────────────────────
def test_media_probe_cache_reuses_success_and_retries_failure(tmp_path):
    src = tmp_path / "clip.webm"
    src.write_bytes(b"first")
    probe_json = json.dumps({"format": {"duration": "10", "format_name": "matroska,webm"},
                             "streams": [{"codec_type": "video", "codec_name": "av1"}]})
    calls = []

    class Fake(workers_module.ConvertWorker):
        def run_process(self, cmd, **kwargs):
            calls.append(cmd)
            return ProcessResult(0, probe_json, "")

    worker = Fake([], {}, None, Path("ffmpeg"), Path("ffprobe"), ALL_ENC)
    first = worker._media_probe(src)
    assert first is not None and len(calls) == 1
    assert worker._media_probe(src) is first and len(calls) == 1
    src.write_bytes(b"second-longer")
    assert worker._media_probe(src) is not None and len(calls) == 2

    class Failing(workers_module.ConvertWorker):
        def run_process(self, cmd, **kwargs):
            calls.append(cmd)
            return ProcessResult(1, "", "échec")

    bad = Failing([], {}, None, Path("ffmpeg"), Path("ffprobe"), ALL_ENC)
    before = len(calls)
    assert bad._media_probe(src) is None
    assert bad._media_probe(src) is None
    assert len(calls) == before + 2


def test_passthrough_verification_is_paused_and_does_not_probe_twice(tmp_path, qapp):
    src = tmp_path / "clip.webm"
    src.write_bytes(b"video")
    profile = profiles.get_profile("video_webm_av1")
    job = Job(0, SourceItem(src, None, "video", 10), profile, passthrough=True)
    probe_json = json.dumps({"format": {"duration": "10", "format_name": "matroska,webm"},
                             "streams": [{"codec_type": "video", "codec_name": "vp9"},
                                         {"codec_type": "audio", "codec_name": "opus", "channels": 2}]})

    class Fake(workers_module.ConvertWorker):
        def __init__(self):
            super().__init__([], {}, None, Path("ffmpeg"), Path("ffprobe"), ALL_ENC)
            self.probes = 0
            self.statuses = []
            self.status.connect(self.statuses.append)

        def run_process(self, cmd, **kwargs):
            self.probes += 1
            return ProcessResult(0, probe_json, "")

    worker = Fake()
    worker._verify_passthrough_jobs([job])
    assert worker.probes == 1 and not job.passthrough
    assert worker._media_probe(src) is not None and worker.probes == 1
    assert worker.statuses

    jobs = [Job(i, SourceItem(tmp_path / f"v{i}.webm", None, "video", 10), profile,
                passthrough=True) for i in range(4)]
    calls = []
    lock = threading.Lock()

    class Paused(Fake):
        def _passthrough_problem(self, job):
            with lock:
                calls.append(job.index)
            time.sleep(0.05)
            return None

    paused = Paused()
    paused.pause()
    done = threading.Event()

    def run():
        paused._verify_passthrough_jobs(jobs)
        done.set()

    thread = threading.Thread(target=run)
    thread.start()
    time.sleep(0.15)
    assert calls == []
    paused.resume()
    assert done.wait(3.0)
    thread.join(timeout=1.0)
    assert sorted(calls) == [0, 1, 2, 3]


def test_passthrough_probe_exception_forces_reencode_instead_of_copy(tmp_path, qapp, monkeypatch):
    src = tmp_path / "clip.webm"
    src.write_bytes(b"video")
    profile = profiles.get_profile("video_webm_av1")
    job = Job(0, SourceItem(src, None, "video", 10), profile, passthrough=True)
    worker = _worker(tmp_path)
    logs = []
    worker.log.connect(lambda level, text: logs.append((level, text)))

    def boom(_job):
        raise RuntimeError("sonde cassée")

    monkeypatch.setattr(worker, "_passthrough_problem", boom)
    worker._verify_passthrough_jobs([job])
    assert job.passthrough is False
    assert any("contrôle du contenu impossible" in text for _level, text in logs)


# ── P6 : manifeste, verrou court et rattrapage OSError ──────────────────────
def _manifest_job(out: Path, index: int, data: bytes = b"out") -> Job:
    profile = profiles.get_profile("image_jpeg")
    src = out.parent / f"src{index}.jpg"
    src.write_bytes(b"src")
    target = out / f"img{index}.jpg"
    target.write_bytes(data)
    item = SourceItem(src, out.parent, "image", 3)
    job = Job(index, item, profile, dest=target, output_base=out)
    job.final = target
    job.state = engine.STATE_DONE
    return job


def test_manifest_pending_lock_is_independent_from_blocked_write(tmp_path, qapp, monkeypatch):
    out = tmp_path / "out"
    out.mkdir()
    job = _manifest_job(out, 1)
    job2 = _manifest_job(out, 2)
    worker = _worker(tmp_path)
    entered = threading.Event()
    release = threading.Event()

    def blocked_save(base, data, *, locked=True):
        entered.set()
        release.wait(5)
        engine.save_manifest.__wrapped__(base, data, locked=locked)

    real_save = engine.save_manifest
    blocked_save.__wrapped__ = real_save
    monkeypatch.setattr(engine, "save_manifest", blocked_save)
    first = threading.Thread(target=worker._save_manifests, args=([job], {out: {}}),
                              kwargs={"only_job": job})
    first.start()
    assert entered.wait(2)
    finished = threading.Event()

    def other_job():
        with worker._pending_lock:
            worker._manifest_pending_jobs.append(job2)
            worker._manifest_pending += 1
        worker._finish_job(job2)
        finished.set()

    other = threading.Thread(target=other_job)
    other.start()
    assert finished.wait(1.0), "la file du manifeste ne doit pas attendre l'écriture en cours"
    other.join(timeout=1.0)
    release.set()
    first.join(timeout=3.0)
    assert not first.is_alive() and len(engine.load_manifest(out)) == 1


def test_manifest_requeues_after_oserror_and_only_processes_pending(tmp_path, monkeypatch):
    out = tmp_path / "out"
    out.mkdir()
    job1 = _manifest_job(out, 1)
    job2 = _manifest_job(out, 2)
    worker = _worker(tmp_path)
    manifests = {out: {}}
    real_save = engine.save_manifest
    calls = []

    def fail_once(base, data, *, locked=True):
        calls.append(base)
        if len(calls) == 1:
            raise OSError("disque plein")
        return real_save(base, data, locked=locked)

    monkeypatch.setattr(engine, "save_manifest", fail_once)
    worker._save_manifests([job1], manifests, only_job=job1)
    assert job1 in worker._manifest_pending_jobs and not manifests[out]
    worker._save_pending_manifests([job1], manifests)      # rattrapage des travaux en attente
    assert len(calls) == 2 and job1 not in worker._manifest_pending_jobs
    key1 = engine.manifest_key(job1.final, out)
    key2 = engine.manifest_key(job2.final, out)
    assert key1 in engine.load_manifest(out) and key2 not in engine.load_manifest(out)

    calls_before = len(calls)
    worker._save_pending_manifests([job1, job2], manifests)  # job2 pas en attente : pas de repasse
    assert len(calls) == calls_before and key2 not in engine.load_manifest(out)
    worker._save_manifests([job1, job2], manifests)          # contrat public : tous les travaux fournis
    assert key2 in engine.load_manifest(out) and len(calls) == calls_before + 1


# ── P7 / R9 : vérification parallèle, pause, ordre, parcours unique ─────────
def test_verify_worker_probes_media_in_parallel_preserves_order_and_pause(tmp_path, qapp):
    base = tmp_path / "out"
    base.mkdir()
    for name in ("a.mp4", "b.mp4", "c.mp4", "d.mp4"):
        (base / name).write_bytes(b"media")
    active = {"value": 0, "peak": 0}
    lock = threading.Lock()
    calls = []

    class Fake(workers_module.VerifyWorker):
        def run_process(self, cmd, **kwargs):
            name = Path(cmd[-1]).name
            with lock:
                calls.append(name)
                active["value"] += 1
                active["peak"] = max(active["peak"], active["value"])
            time.sleep(0.05)
            with lock:
                active["value"] -= 1
            return ProcessResult(1 if name in ("b.mp4", "d.mp4") else 0, "", "")

    worker = Fake([base], Path("ffprobe"))
    worker.pause()
    result = []

    def run():
        result.append(worker.do_work())

    thread = threading.Thread(target=run)
    thread.start()
    time.sleep(0.15)
    assert calls == []
    worker.resume()
    thread.join(timeout=5.0)
    assert not thread.is_alive() and result
    outcome = result[0]
    assert outcome.checked == 4 and active["peak"] >= 2
    assert [d.path.name for d in outcome.damaged] == ["b.mp4", "d.mp4"]


def test_verify_worker_images_use_two_slots_and_keep_order(tmp_path, qapp, monkeypatch):
    from PIL import Image
    base = tmp_path / "out"
    base.mkdir()
    for name in ("a.jpg", "b.jpg", "c.jpg", "d.jpg"):
        Image.new("RGB", (8, 8), "red").save(base / name)
    active = {"value": 0, "peak": 0}
    lock = threading.Lock()

    def fake_verify(path, *, deep=False, cancel=None):
        with lock:
            active["value"] += 1
            active["peak"] = max(active["peak"], active["value"])
        time.sleep(0.05)
        with lock:
            active["value"] -= 1
        return "corrompu" if path.name == "c.jpg" else None

    monkeypatch.setattr(imaging, "verify_image", fake_verify)
    outcome = workers_module.VerifyWorker([base], None).do_work()
    assert outcome.checked == 4 and active["peak"] == 2
    assert [(d.path.name, d.reason) for d in outcome.damaged] == [("c.jpg", "illisible")]


def test_verify_worker_emits_progress_before_last_probe_finishes(tmp_path, qapp):
    base = tmp_path / "out"
    base.mkdir()
    for name in ("a.mp4", "b.mp4"):
        (base / name).write_bytes(b"media")
    release = threading.Event()
    b_started = threading.Event()

    progress = []

    class Fake(workers_module.VerifyWorker):
        def run_process(self, cmd, **kwargs):
            if Path(cmd[-1]).name == "b.mp4":
                b_started.set()
                release.wait(3.0)
            return ProcessResult(0, "", "")

        def emit_progress(self, done, total, label):
            progress.append((done, total, label))
            super().emit_progress(done, total, label)

    worker = Fake([base], Path("ffprobe"))
    result = []
    thread = threading.Thread(target=lambda: result.append(worker.do_work()))
    thread.start()
    assert b_started.wait(1.0)
    deadline = time.monotonic() + 1.0
    while time.monotonic() < deadline and not any(label == "a.mp4" for _d, _t, label in progress):
        time.sleep(0.01)
    assert any(label == "a.mp4" for _d, _t, label in progress)
    release.set()
    thread.join(timeout=3.0)
    assert not thread.is_alive() and result and result[0].checked == 2


def test_verify_worker_traverses_each_base_only_once(tmp_path, qapp, monkeypatch):
    from PIL import Image
    base = tmp_path / "out"
    base.mkdir()
    Image.new("RGB", (8, 8), "red").save(base / "a.jpg")
    (base / "b.mp4").write_bytes(b"media")
    real_iter = workers_module.iter_files
    calls = []

    def counting_iter(path, **kwargs):
        calls.append(path)
        return real_iter(path, **kwargs)

    class Fake(workers_module.VerifyWorker):
        def run_process(self, cmd, **kwargs):
            return ProcessResult(0, "", "")

    monkeypatch.setattr(workers_module, "iter_files", counting_iter)
    monkeypatch.setattr(imaging, "verify_image", lambda path, **kwargs: None)
    outcome = Fake([base], Path("ffprobe")).do_work()
    assert outcome.checked == 2 and len(calls) == 1


def test_is_multiframe_registers_heif_opener_before_probe(tmp_path, monkeypatch):
    calls = []

    def fake_heif():
        calls.append("heif")
        return False

    monkeypatch.setattr(imaging, "heif_available", fake_heif)
    monkeypatch.setattr(imaging.native, "image_probe", lambda _path: (10, 10, 1, True))
    path = tmp_path / "anim.heic"
    path.write_bytes(b"x")
    assert imaging.is_multiframe(path) is True
    assert calls == ["heif"]


def test_channel_scan_analyzes_in_parallel_and_keeps_log_order(tmp_path, qapp):
    items = [SourceItem(tmp_path / f"v{i}.mkv", tmp_path, "video", 10) for i in range(4)]
    probe_json = json.dumps({"format": {"duration": "10"},
                             "streams": [{"codec_type": "video", "codec_name": "h264"}]})
    active = {"value": 0, "peak": 0}
    lock = threading.Lock()

    class Fake(workers_module.ChannelScanWorker):
        def run_process(self, cmd, **kwargs):
            with lock:
                active["value"] += 1
                active["peak"] = max(active["peak"], active["value"])
            time.sleep(0.05)
            with lock:
                active["value"] -= 1
            return ProcessResult(0, probe_json, "")

    worker = Fake(items, Path("ffmpeg"), Path("ffprobe"))
    logs = []
    worker.log.connect(lambda level, text: logs.append((level, text)))
    result = worker.do_work()
    assert result.skipped == 4 and result.checked == 0 and active["peak"] >= 2
    assert [text.split(" :", 1)[0] for _level, text in logs[:4]] == [f"v{i}.mkv" for i in range(4)]


# ── N1 / N3 / R2 / R3 / R4 / R6 / R7 / R8 ──────────────────────────────────
def test_initial_skip_loop_is_cancelled_periodically(tmp_path, qapp, monkeypatch):
    profile = profiles.get_profile("image_jpeg")
    jobs = []
    for index in range(1300):
        item = SourceItem(tmp_path / f"img{index}.jpg", tmp_path, "image", 10)
        job = Job(index, item, profile)
        job.state = engine.STATE_SKIPPED
        jobs.append(job)
    monkeypatch.setattr(engine, "plan_jobs", lambda *a, **k: jobs)
    worker = workers_module.ConvertWorker([], {}, tmp_path / "out", Path("ffmpeg"), Path("ffprobe"),
                                          frozenset(),
                                          options=workers_module.ConvertOptions(memory_guard=False,
                                                                                deinterlace=False))
    emitted = []
    worker.job_updated.connect(lambda index, values: emitted.append(index))
    original_cancel = worker.cancel

    def cancel_at_1000(index, values):
        if len(emitted) == 1000:
            original_cancel()

    worker.job_updated.connect(cancel_at_1000)
    with pytest.raises(CancelledError):
        worker.do_work()
    assert 1000 <= len(emitted) < 1256


def test_skipped_job_emits_one_signal_with_state_and_size(tmp_path, qapp, monkeypatch):
    out = tmp_path / "out"
    out.mkdir()
    final = out / "img.jpg"
    final.write_bytes(b"1234567")
    profile = profiles.get_profile("image_jpeg")
    item = SourceItem(tmp_path / "img.jpg", tmp_path, "image", 10)
    job = Job(0, item, profile, dest=final, output_base=out)
    job.final = final
    job.state = engine.STATE_SKIPPED
    job.dest = final
    monkeypatch.setattr(engine, "plan_jobs", lambda *a, **k: [job])
    worker = workers_module.ConvertWorker([], {}, out, Path("ffmpeg"), Path("ffprobe"), frozenset(),
                                          options=workers_module.ConvertOptions(memory_guard=False,
                                                                                deinterlace=False))
    seen = []
    worker.job_updated.connect(lambda index, values: seen.append(dict(values)))
    stats = worker.do_work()
    assert stats["skipped"] == 1
    assert seen == [{"state": engine.STATE_SKIPPED, "size_out": 7}]


def test_stall_seconds_caps_size_part_at_thirty_minutes():
    profile = profiles.get_profile("video_mp4_h264")
    profile = __import__("dataclasses").replace(profile, preset="5")
    item = SourceItem(Path("/tmp/big.mp4"), None, "video", 20 * 1024 ** 3)
    job = Job(0, item, profile)
    assert worker_stall(job) == 1800.0


def worker_stall(job):
    return _worker()._stall_seconds(job)


def test_publish_progress_emits_only_when_percentage_changes(qapp):
    profile = profiles.get_profile("image_jpeg")
    job = Job(0, SourceItem(Path("/x/a.jpg"), None, "image", 1000), profile)
    worker = _worker()
    worker._plan_steps([job])
    seen = []
    worker.progress.connect(lambda done, total, _label: seen.append(done) if total == 100 else None)
    for step in range(1, 51):
        worker._publish_progress(job, step * 0.0001)
    assert seen == []
    worker._publish_progress(job, 1.0)
    assert seen == [99]


def test_slow_directory_index_does_not_block_byte_counters(tmp_path, monkeypatch):
    started = threading.Event()
    release = threading.Event()
    folder = tmp_path

    class SlowIndex:
        def __init__(self, _folder):
            started.set()
            release.wait(3)

    monkeypatch.setattr(workers_module.tk, "DirIndex", SlowIndex)
    worker = _worker(tmp_path)
    thread = threading.Thread(target=worker._dir_index, args=(folder,))
    thread.start()
    assert started.wait(1)
    t0 = time.monotonic()
    worker._add_bytes(10, 20)
    assert time.monotonic() - t0 < 0.5
    release.set()
    thread.join(timeout=2)
    assert not thread.is_alive()


def test_json_sidecar_loaded_once_between_prepass_and_conversion(tmp_path, monkeypatch):
    (tmp_path / "photo.jpg").write_bytes(b"img")
    (tmp_path / "photo.jpg.json").write_text(json.dumps({
        "title": "photo.jpg", "photoTakenTime": {"timestamp": "1600000000"},
        "geoData": {"latitude": 48.8, "longitude": 2.3, "altitude": 35.0}}), encoding="utf-8")
    worker = _worker(tmp_path, options={"takeout": True, "skip_takeout_json": True},
                     exiftool=Path("exiftool"))
    image_profile = profiles.get_profile("image_jpeg")
    media_item = SourceItem(tmp_path / "photo.jpg", tmp_path, "image", 3)
    json_item = SourceItem(tmp_path / "photo.jpg.json", tmp_path, OTHER_KIND, 10)
    media_job = Job(0, media_item, image_profile)
    json_job = Job(1, json_item, profiles.COPY_PROFILE)
    calls = []
    real_load = workers_module.tk.load_sidecar

    def counting_load(path):
        calls.append(path)
        return real_load(path)

    monkeypatch.setattr(workers_module.tk, "load_sidecar", counting_load)
    companions = worker._json_companions([media_job, json_job])
    assert companions == {json_job.index: [media_job.index]}
    sidecar = worker._sidecar_for(media_item)
    assert sidecar is not None and len(calls) == 1


def test_enospc_stops_stream_retries_after_one_attempt(tmp_path):
    from azimut.modules.convert import probe as probing
    source = tmp_path / "film.mp4"
    source.write_bytes(b"video")
    out = tmp_path / "out"
    out.mkdir()
    profile = profiles.get_profile("video_mp4_h264")
    item = SourceItem(source, tmp_path, "video", source.stat().st_size)
    job = Job(0, item, profile, dest=out / "film.mp4", output_base=out)
    calls = []

    class Fake(workers_module.ConvertWorker):
        def _media_probe(self, path):
            return probing.MediaProbe(duration=10.0, width=640, height=480,
                                      video_codec="h264", format_name="mov,mp4")

        def run_process(self, cmd, **kwargs):
            calls.append(cmd)
            return ProcessResult(1, "", "No space left on device")

    worker = Fake([], {}, out, Path("ffmpeg"), Path("ffprobe"), ALL_ENC,
                  options=workers_module.ConvertOptions(memory_guard=False, deinterlace=False))
    assert worker._convert_stream(job, None) == "error"
    assert job.state == engine.STATE_ERROR and len(calls) == 1


def test_problem_lookup_uses_set_without_changing_list(tmp_path):
    worker = _worker(tmp_path)
    item = SourceItem(tmp_path / "a.jpg", tmp_path, "image", 1)
    worker._problem("ERREUR", item)
    assert worker._has_problem("ERREUR", item) is True
    assert worker._problems == [("ERREUR", "a.jpg")]


def test_resolve_json_companions_uses_map_parallel_when_copy_parallel(tmp_path, monkeypatch):
    worker = _worker(tmp_path, parallel_by_kind={"copy": 2})
    copy_jobs = []
    for index in range(2):
        item = SourceItem(tmp_path / f"j{index}.json", tmp_path, OTHER_KIND, 5)
        copy_jobs.append(Job(index, item, profiles.COPY_PROFILE))
    media = Job(2, SourceItem(tmp_path / "a.jpg", tmp_path, "image", 5),
                profiles.get_profile("image_jpeg"))
    jobs = [*copy_jobs, media]
    worker._plan_steps(jobs)
    processed = []
    calls = []

    def process(job):
        processed.append(job.index)
        job.state = engine.STATE_DONE

    real_map = worker.map_parallel

    def spy(fn, items, *, workers=1, **kwargs):
        items = list(items)
        calls.append((len(items), workers))
        return real_map(fn, items, workers=workers, **kwargs)

    monkeypatch.setattr(worker, "map_parallel", spy)
    companions = {copy_jobs[0].index: [media.index], copy_jobs[1].index: [media.index]}
    worker._resolve_json_companions(jobs, companions, process)
    assert sorted(processed) == [0, 1]
    assert calls == [(2, 2)]


def test_prepare_png_releases_raw_rgb_before_saving(tmp_path, monkeypatch):
    np = pytest.importorskip("numpy")
    from PIL import Image
    raw_file = tmp_path / "a.cr2"
    raw_file.write_bytes(b"x")
    produced = []

    class FakeRaw:
        class sizes:
            width = 24
            height = 16

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

        def postprocess(self, **kwargs):
            array = np.zeros((16, 24, 3), dtype=np.uint8)
            produced.append(weakref.ref(array))
            return array

    fake_rawpy = types.SimpleNamespace(
        imread=lambda _path: FakeRaw(),
        ColorSpace=types.SimpleNamespace(sRGB=1))
    monkeypatch.setitem(sys.modules, "rawpy", fake_rawpy)
    monkeypatch.setattr(imaging, "raw_available", lambda: True)
    seen = []
    original_save = Image.Image.save

    def checking_save(self, fp, *args, **kwargs):
        seen.append(produced[0]() is None)
        return original_save(self, fp, *args, **kwargs)

    monkeypatch.setattr(Image.Image, "save", checking_save)
    out = imaging.prepare_png(raw_file, tmp_path)
    try:
        assert seen == [True]
    finally:
        out.unlink(missing_ok=True)
