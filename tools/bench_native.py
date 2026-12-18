#!/usr/bin/env python3
"""Compare l'accélérateur Rust (azimut._native) au repli Python.

Usage : python tools/bench_native.py [--size-mb 256] [--hashes 10000] [--tolerance 3]

Mesure :
  - BLAKE2b-256 d'un fichier temporaire (hachage par blocs de 1 Mio) ;
  - regroupement de dHash 64 bits (composantes proches + grappes en étoile) ;
  - appariement visuel global de 400 × 400 images proches (Scope).
Rien n'est écrit hors du dossier temporaire système, et le fichier de mesure est supprimé.
"""
from __future__ import annotations

import argparse
import hashlib
import os
import random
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
    return 0


if __name__ == "__main__":
    sys.exit(main())
