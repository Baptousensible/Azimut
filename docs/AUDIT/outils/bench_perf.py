"""Mesures de performance reproductibles de l'audit PERFORMANCE.md (moteurs uniquement).

Usage :
    python docs/AUDIT/outils/bench_perf.py dedup 12000 3000
    python docs/AUDIT/outils/bench_perf.py takeout 3000
    python docs/AUDIT/outils/bench_perf.py rename 8000
    python docs/AUDIT/outils/bench_perf.py scope 12000

Les fichiers sont créés dans un dossier temporaire (affiché à la fin) ; les mesures
n'écrivent rien dans le dépôt. Les nombres entre crochets sont les tailles par défaut.
"""
from __future__ import annotations

import json
import os
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(ROOT))
BASE = Path(tempfile.mkdtemp(prefix="azimut-bench-"))


def timed(label: str, fn):
    start = time.perf_counter()
    result = fn()
    print(f"{label}: {time.perf_counter() - start:.3f} s")
    return result


def make_tree(count: int, duplicates: int = 0) -> Path:
    root = BASE / f"tree_{count}_{duplicates}"
    root.mkdir(parents=True)
    payloads = [os.urandom(900 + i % 200) for i in range(max(1, count - duplicates))]
    for i in range(count):
        folder = root / f"d{i // 100:03d}" / f"s{i // 1000:02d}"
        folder.mkdir(parents=True, exist_ok=True)
        if duplicates and i >= count - duplicates:
            data = payloads[(i - (count - duplicates)) % len(payloads)]
        else:
            data = payloads[i % len(payloads)]
        (folder / f"f{i:06d}.bin").write_bytes(data)
    return root


def section_dedup(count: int = 12000, duplicates: int = 3000) -> None:
    from azimut.modules.dedup import engine

    root = make_tree(count, duplicates)
    stats = engine.ScanStats()
    timed("Dedup inventaire", lambda: engine.build_inventory(
        engine.ScanOptions(folder_a=root), engine.Hooks(), stats))
    print(f"  fichiers retenus : {stats.scanned}")
    result = timed("Dedup analyse exacte", lambda: engine.scan(
        engine.ScanOptions(folder_a=root, exact=True, similar=False, find_modified=False)))
    print(f"  groupes : {result.stats.exact_groups}")


def section_takeout(pairs: int = 3000) -> None:
    from azimut.modules.takeout import engine

    root = BASE / f"takeout_{pairs}"
    root.mkdir(parents=True)
    for i in range(pairs):
        long = f"Vacances_été_2024_photo_numéro_{i:05d}_avec_un_nom_très_long_pour_google"
        (root / f"{long}.jpg").write_bytes(b"x")
        (root / f"{long[:46]}.json").write_text(json.dumps(
            {"title": f"{long}.jpg", "photoTakenTime": {"timestamp": "1700000000"}}), encoding="utf-8")
    result = timed(f"Takeout analyse ({pairs} paires)", lambda: engine.analyze(root))
    print(f"  médias : {len(result.items)}, JSON sans média : {result.orphan_json}")


def section_rename(rows: int = 8000) -> None:
    from datetime import datetime

    from azimut.modules.rename import engine

    base = BASE / "rename"
    base.mkdir()
    data = [engine.RenameRow(path=base / f"IMG_{i:05d}.jpg", old_name=f"IMG_{i:05d}.jpg",
                             date_meta=datetime(2024, 1, 1, 12, 0, i % 60), prefix="Vacances")
            for i in range(rows)]
    entries = {str(base): {r.old_name.lower() for r in data}}
    timed(f"Rename noms ({rows} lignes)",
          lambda: engine.compute_names(data, entries, engine.Options()))
    print(f"  noms distincts : {len({r.new_name.lower() for r in data})}")


def section_scope(files: int = 12000) -> None:
    from azimut.modules.scope import engine

    root = BASE / f"scope_{files}"
    root.mkdir(parents=True)
    for i in range(files):
        folder = root / f"d{i // 200:03d}"
        folder.mkdir(exist_ok=True)
        (folder / f"f{i:06d}.jpg").write_bytes(os.urandom(64))
    structure = timed("Scope parcours", lambda: engine.scan_structure(root))
    print(f"  dossiers : {structure.folders}, fichiers : {structure.files}")


SECTIONS = {"dedup": section_dedup, "takeout": section_takeout,
            "rename": section_rename, "scope": section_scope}


def main(argv: list[str]) -> int:
    if len(argv) < 2 or argv[1] not in SECTIONS:
        print(__doc__)
        return 2
    section = SECTIONS[argv[1]]
    args = [int(value) for value in argv[2:]]
    section(*args)
    print(f"données : {BASE}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
