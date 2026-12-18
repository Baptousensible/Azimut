#!/usr/bin/env python3
"""Compare l'accélérateur Rust (azimut._native) au repli Python.

Usage : python tools/bench_native.py [--size-mb 256] [--hashes 10000] [--tolerance 3]

Mesure :
  - BLAKE2b-256 d'un fichier temporaire (hachage par blocs de 1 Mio) ;
  - regroupement de dHash 64 bits (composantes proches + grappes en étoile) ;
  - appariement visuel global de 400 × 400 images proches (Scope) ;
  - lecture des dimensions d'images (en-tête, unitaire et par lot) et de la durée d'un média ;
  - inventaire Dedup sur une arborescence de plusieurs milliers de fichiers.
Rien n'est écrit hors du dossier temporaire système, et le fichier de mesure est supprimé.
"""
from __future__ import annotations

import argparse
import hashlib
import os
import random
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from azimut.core import native  # noqa: E402 - ROOT doit être dans sys.path
from azimut.modules.dedup import engine as dedup_engine  # noqa: E402
from azimut.modules.scope import engine as scope_engine  # noqa: E402


def bench_hash(size_mb: int) -> None:
    size = size_mb * 1024 * 1024
    handle, name = tempfile.mkstemp(prefix="azimut-bench-", suffix=".bin")
    try:
        with os.fdopen(handle, "wb") as stream:
            block = os.urandom(1024 * 1024)
            for _ in range(size_mb):
                stream.write(block)
        started = time.perf_counter()
        digest = hashlib.blake2b(digest_size=32)
        with open(name, "rb") as stream:
            while True:
                data = stream.read(1024 * 1024)
                if not data:
                    break
                digest.update(data)
        python_seconds = time.perf_counter() - started
        reference = digest.hexdigest()

        started = time.perf_counter()
        with open(name, "rb") as stream:
            accelerated = native.load().blake2b_file(stream, None)
        rust_seconds = time.perf_counter() - started
        assert accelerated == reference, "empreinte Rust différente de hashlib"
    finally:
        Path(name).unlink(missing_ok=True)
    print(f"BLAKE2b-256, {size_mb} Mio — Python : {python_seconds:.3f} s "
          f"({size / python_seconds / 1e6:.0f} Mo/s) · Rust : {rust_seconds:.3f} s "
          f"({size / rust_seconds / 1e6:.0f} Mo/s) · gain ×{python_seconds / rust_seconds:.1f}")


def _hashes(count: int, seed: int = 1) -> list[int]:
    rng = random.Random(seed)
    result: list[int] = []
    base = rng.getrandbits(64)
    for index in range(count):
        if index % 4 == 0:
            base = rng.getrandbits(64)
        value = base ^ (rng.getrandbits(3) if rng.random() < 0.45 else 0)
        result.append(value)
    return result


def _normalize(result):
    clusters, singles, largest = result
    return ({frozenset(cluster) for cluster in clusters}, set(singles), largest)


def bench_similar(count: int, tolerance: int) -> None:
    hashes = _hashes(count)
    order = sorted(range(count), key=lambda index: (index * 7919) % count)
    hooks = dedup_engine.Hooks()
    started = time.perf_counter()
    reference = _normalize(dedup_engine._similar_clusters_python(hashes, tolerance, order, hooks))
    python_seconds = time.perf_counter() - started
    started = time.perf_counter()
    result = _normalize(native.load().similar_groups(hashes, tolerance, order, None))
    rust_seconds = time.perf_counter() - started
    assert result == reference, "regroupement Rust différent du repli Python"
    print(f"Regroupement similar, {count} empreintes (tolérance {tolerance}) — "
          f"Python : {python_seconds * 1000:.1f} ms · Rust : {rust_seconds * 1000:.1f} ms · "
          f"gain ×{python_seconds / rust_seconds:.1f} ({len(result[0])} grappes)")


def bench_visual_pairs(count: int = 400) -> None:
    names_a = [f"img_{index:04d}.jpg" for index in range(count)]
    names_b = [f"img_{index:04d}.jpg" for index in range(count)]
    base = 0x123456789ABCDEF0
    sigs_a = {name: scope_engine.ImageSignature(base ^ (index % 4), 1000 + index % 3, 700 + index % 2)
              for index, name in enumerate(names_a)}
    sigs_b = {name: scope_engine.ImageSignature(base ^ (index % 4), 1000 + index % 3, 700 + index % 2)
              for index, name in enumerate(names_b)}
    started = time.perf_counter()
    reference = scope_engine._visual_pairs_python(sigs_a, sigs_b)
    python_seconds = time.perf_counter() - started
    started = time.perf_counter()
    result = scope_engine._visual_pairs(sigs_a, sigs_b)
    rust_seconds = time.perf_counter() - started
    assert result == reference, "appariement visuel Rust différent du repli Python"
    print(f"Appariement visuel, {count} × {count} images proches — "
          f"Python : {python_seconds * 1000:.1f} ms · Rust : {rust_seconds * 1000:.1f} ms · "
          f"gain ×{python_seconds / max(rust_seconds, 1e-9):.1f} ({len(result)} couples)")



def bench_image_probe(count: int = 400) -> None:
    from PIL import Image

    folder = Path(tempfile.mkdtemp(prefix="azimut-bench-images-"))
    try:
        source = folder / "source.jpg"
        Image.new("RGB", (640, 480), "red").save(source, quality=80)
        payload = source.read_bytes()
        paths = []
        for index in range(count):
            target = folder / f"img_{index:04d}.jpg"
            target.write_bytes(payload)
            paths.append(target)
        module = native.load()
        started = time.perf_counter()
        for path in paths:
            with Image.open(path) as image:
                assert image.size == (640, 480)
        python_seconds = time.perf_counter() - started
        started = time.perf_counter()
        for path in paths:
            assert module.image_probe(str(path))[:2] == (640, 480)
        rust_seconds = time.perf_counter() - started
        started = time.perf_counter()
        batch = module.image_probe_many([str(path) for path in paths], 0)
        batch_seconds = time.perf_counter() - started
        assert len(batch) == count
        assert all(item is not None and item[:2] == (640, 480) for item in batch)
    finally:
        shutil.rmtree(folder, ignore_errors=True)
    print(f"Dimensions d'images, {count} JPEG 640×480 — Pillow : {python_seconds * 1000:.1f} ms · "
          f"Rust unitaire : {rust_seconds * 1000:.1f} ms · par lot : {batch_seconds * 1000:.1f} ms · "
          f"gain ×{python_seconds / max(batch_seconds, 1e-9):.1f}")


def bench_media_duration(iterations: int = 30) -> None:
    ffprobe = shutil.which("ffprobe")
    ffmpeg = shutil.which("ffmpeg")
    if not ffprobe or not ffmpeg:
        print("Durée des médias : ffmpeg/ffprobe absents, mesure ignorée.")
        return
    folder = Path(tempfile.mkdtemp(prefix="azimut-bench-media-"))
    try:
        clip = folder / "clip.mov"
        built = subprocess.run(
            [ffmpeg, "-v", "error", "-y", "-f", "lavfi", "-i", "color=c=blue:s=64x64:d=1.5:r=5",
             "-c:v", "mpeg4", str(clip)], capture_output=True, check=False)
        if built.returncode != 0 or not clip.is_file():
            print("Durée des médias : création du clip impossible, mesure ignorée.")
            return
        module = native.load()
        command = [ffprobe, "-v", "error", "-show_entries", "format=duration",
                   "-of", "default=noprint_wrappers=1:nokey=1", str(clip)]
        started = time.perf_counter()
        reference = None
        for _ in range(iterations):
            result = subprocess.run(command, capture_output=True, text=True, check=False)
            reference = float(result.stdout.strip())
        python_seconds = time.perf_counter() - started
        started = time.perf_counter()
        value = None
        for _ in range(iterations * 100):
            value = module.media_duration(str(clip))
        rust_seconds = (time.perf_counter() - started) / (iterations * 100)
        assert value is not None and abs(value - reference) < 0.01
        batch_paths = [str(clip)] * (iterations * 100)
        started = time.perf_counter()
        values = module.media_duration_many(batch_paths, 0)
        batch_seconds = (time.perf_counter() - started) / (iterations * 100)
        assert len(values) == len(batch_paths)
        assert all(item is not None and abs(item - reference) < 0.01 for item in values)
        print(f"Durée d'un MOV de {reference:.1f} s — ffprobe (lancement) : "
              f"{python_seconds / iterations * 1000:.1f} ms · Rust unitaire : "
              f"{rust_seconds * 1000:.3f} ms · par lot : {batch_seconds * 1000:.3f} ms · "
              f"gain ×{python_seconds / iterations / max(batch_seconds, 1e-9):.0f}")
    finally:
        shutil.rmtree(folder, ignore_errors=True)


def bench_inventory(count: int = 3000) -> None:
    folder = Path(tempfile.mkdtemp(prefix="azimut-bench-inventory-"))
    try:
        directories = 30
        for directory in range(directories):
            sub = folder / f"d{directory:02d}"
            sub.mkdir()
            for index in range(count // directories):
                (sub / f"f{index:04d}.bin").write_bytes(b"x" * 32)

        def run(use_native: bool):
            original = native.load
            if not use_native:
                native.load = lambda: None
            try:
                stats = dedup_engine.ScanStats()
                items = dedup_engine.build_inventory(
                    dedup_engine.ScanOptions(folder_a=folder), dedup_engine.Hooks(), stats)
                snapshot = sorted((str(item.path.relative_to(folder)), item.size) for item in items)
                counts = (stats.scanned, stats.empty, stats.small_skipped, stats.repeated,
                          stats.symlinks, stats.unreadable, stats.unreadable_dirs)
                return snapshot, counts
            finally:
                native.load = original

        # Échauffe les deux modes puis garde le meilleur de deux mesures (le premier passage
        # paie la création des entrées et le chargement des modules).
        run(True)
        run(False)
        native_times: list[float] = []
        fallback_times: list[float] = []
        native_result = fallback_result = None
        for _ in range(2):
            started = time.perf_counter()
            native_result = run(True)
            native_times.append(time.perf_counter() - started)
            started = time.perf_counter()
            fallback_result = run(False)
            fallback_times.append(time.perf_counter() - started)
        assert native_result == fallback_result
        rust_seconds = min(native_times)
        python_seconds = min(fallback_times)
        print(f"Inventaire Dedup, {count} fichiers — Python : {python_seconds * 1000:.1f} ms · "
              f"Rust : {rust_seconds * 1000:.1f} ms · gain ×{python_seconds / max(rust_seconds, 1e-9):.1f}")
    finally:
        shutil.rmtree(folder, ignore_errors=True)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--size-mb", type=int, default=256, help="taille du fichier de hachage (Mio)")
    parser.add_argument("--hashes", type=int, default=10_000,
                        help="nombre d'empreintes à regrouper")
    parser.add_argument("--tolerance", type=int, default=3, help="tolérance de Hamming (0 à 7)")
    args = parser.parse_args()
    if args.size_mb < 1 or args.hashes < 1 or not 0 <= args.tolerance <= 7:
        parser.error("valeurs hors bornes (--size-mb >= 1, --hashes >= 1, --tolerance entre 0 et 7)")
    if native.load() is None:
        print("Extension Rust absente : lancez d'abord « python native/build.py ».")
        return 1
    bench_hash(args.size_mb)
    bench_similar(args.hashes, args.tolerance)
    bench_visual_pairs()
    bench_image_probe()
    bench_media_duration()
    bench_inventory()
    return 0


if __name__ == "__main__":
    sys.exit(main())
