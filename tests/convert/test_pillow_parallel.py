"""Limite de parallélisme des décodages Pillow (CVT-11)."""
from __future__ import annotations

import threading
import time
from pathlib import Path

from PIL import Image, ImageOps

from azimut.modules.convert import imaging


def _run_concurrently(fn, count=5):
    """Lance ``count`` appels simultanés après une barrière et renvoie les erreurs."""
    start = threading.Barrier(count)
    errors: list[BaseException] = []

    def worker(slot):
        try:
            start.wait(timeout=5)
            fn(slot)
        except BaseException as exc:  # noqa: BLE001 - remonté dans le test
            errors.append(exc)

    threads = [threading.Thread(target=worker, args=(i,)) for i in range(count)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=10)
    return errors


class _Peak:
    """Compteur d'appels simultanés dans une section lente."""

    def __init__(self):
        self.lock = threading.Lock()
        self.active = 0
        self.peak = 0

    def __enter__(self):
        with self.lock:
            self.active += 1
            self.peak = max(self.peak, self.active)

    def __exit__(self, *_exc):
        with self.lock:
            self.active -= 1


def test_prepare_png_limits_concurrent_pillow_decodes(tmp_path, monkeypatch):
    src = tmp_path / "tiny.png"
    Image.new("RGB", (16, 16), "red").save(src)
    original = ImageOps.exif_transpose
    produced: list[Path] = []
    peak = _Peak()

    def slow_decode(img):
        with peak:
            time.sleep(0.1)
            return original(img)

    monkeypatch.setattr(ImageOps, "exif_transpose", slow_decode)
    assert imaging.PILLOW_MAX_PARALLEL == 2

    def run_prepare(_slot):
        produced.append(imaging.prepare_png(src, tmp_path / "tmp"))

    errors = _run_concurrently(run_prepare, count=6)
    try:
        assert not errors
        assert len(produced) == 6
        assert peak.peak == imaging.PILLOW_MAX_PARALLEL
    finally:
        for path in produced:
            path.unlink(missing_ok=True)


def test_verify_image_uses_the_same_pillow_limit(tmp_path, monkeypatch):
    src = tmp_path / "one.png"
    Image.new("RGB", (16, 16), "blue").save(src)
    original_open = Image.open
    peak = _Peak()
    checked = 0

    def slow_open(*args, **kwargs):
        with peak:
            time.sleep(0.1)
            return original_open(*args, **kwargs)

    monkeypatch.setattr(Image, "open", slow_open)

    def run_verify(_slot):
        nonlocal checked
        imaging.verify_image(src)
        checked += 1

    errors = _run_concurrently(run_verify, count=6)
    assert not errors
    assert checked == 6
    assert peak.peak == imaging.PILLOW_MAX_PARALLEL
