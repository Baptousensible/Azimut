"""Dedup : inventaire — un lien physique n'est pas un doublon (même inode, même stockage)."""
from __future__ import annotations

import os
from pathlib import Path

import pytest

from azimut.modules.dedup import engine as dedup_engine
from azimut.modules.dedup.engine import (
    PHASE_QUICK,
    PHASE_VISUAL,
    Hooks,
    ScanOptions,
    ScanStats,
    _BKTree,
    find_similar_groups,
    phase_worker_count,
    scan,
    worker_count,
)
from azimut.modules.dedup.model import FileItem


def write(path: Path, data: bytes) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)
    return path


def test_hard_link_in_the_same_folder_is_not_a_duplicate(tmp_path):
    """Deux noms sur le même inode : supprimer l'un ne libère aucun octet, ce n'est pas une copie."""
    a = tmp_path / "A"
    first = write(a / "photo.bin", b"JPEG" * 1000)
    os.link(first, a / "photo_lien.bin")
    res = scan(ScanOptions(folder_a=a))
    assert res.groups == []
    assert res.stats.repeated == 1
    assert res.stats.reclaimable == 0


def test_hard_link_between_a_and_b_is_not_a_duplicate(tmp_path):
    """Sauvegarde par liens physiques (rsync --link-dest) : B n'est pas une copie à supprimer."""
    a, b = tmp_path / "A", tmp_path / "B"
    original = write(a / "photo.bin", b"JPEG" * 1000)
    b.mkdir(parents=True)
    os.link(original, b / "photo.bin")
    res = scan(ScanOptions(folder_a=a, folder_b=b))
    assert res.groups == []
    assert res.stats.repeated == 1
    assert res.stats.reclaimable == 0


def test_worker_count_adapts_to_the_size_of_the_files():
    """Petits fichiers : série ; photos : deux threads ; gros médias : quatre."""
    def files(size: int) -> list[FileItem]:
        return [FileItem(Path(f"/tmp/f{index}.bin"), "A", Path("/tmp"), size, 0.0)
                for index in range(10)]

    assert worker_count([]) == 1
    assert worker_count(files(1024)) == 1
    assert worker_count(files(1024 * 1024)) == 2
    assert worker_count(files(8 * 1024 * 1024)) == 4


def test_thousands_of_identical_hashes_form_one_group(tmp_path):
    """3 001 images au même dHash ne sont plus abandonnées : elles forment un seul groupe."""
    items = [FileItem(tmp_path / f"image_{index:04d}.jpg", "A", tmp_path, 100, 1.0)
             for index in range(3001)]
    same = 0x123456789ABCDEF0
    hooks = Hooks(map_parallel=lambda _fn, batch, _label: [(same, 10, 10) for _ in batch])
    stats = ScanStats()
    remaining, similar = find_similar_groups(
        [], items, ScanOptions(folder_a=tmp_path, similar=True), hooks, stats)
    assert remaining == []
    assert len(similar) == 1 and len(similar[0]) == 3001
    assert len({id(item) for item in similar[0]}) == 3001


def test_a_large_distinct_bucket_is_compared_not_abandoned(tmp_path, monkeypatch):
    """Au-dessus du seuil de signalement, le paquet reste comparé : aucun plafond ne l'écarte."""
    monkeypatch.setattr("azimut.modules.dedup.engine.LARGE_BUCKET", 1)
    base = 0xAAAA000000000000
    hashes = [base, base ^ 1, base ^ (1 << 48)]      # distinctes, même tranche basse
    items = [FileItem(tmp_path / f"photo_{index}.jpg", "A", tmp_path, 100, 1.0)
             for index in range(3)]
    logs: list[tuple[str, str]] = []

    def mapped(_fn, batch, _label):
        return [(hashes[index], 10, 10) for index, _ in enumerate(batch)]

    hooks = Hooks(map_parallel=mapped, log=lambda level, text: logs.append((level, text)))
    remaining, similar = find_similar_groups(
        [], items, ScanOptions(folder_a=tmp_path, similar=True, tolerance=3), hooks, ScanStats())
    assert remaining == []
    assert len(similar) == 1 and len(similar[0]) == 3
    assert any("comparaison complète" in text for _, text in logs)


def test_a_symlinked_root_does_not_recount_the_same_files(tmp_path):
    """Le même dossier choisi directement puis par un lien : l'inode suffit à le reconnaître."""
    a = write(tmp_path / "A" / "photo.bin", b"JPEG" * 1000)
    link = tmp_path / "lien"
    try:
        os.symlink(a.parent, link, target_is_directory=True)
    except (OSError, NotImplementedError):
        pytest.skip("liens symboliques indisponibles")
    res = scan(ScanOptions(folder_a=a.parent, folder_b=link))
    assert res.groups == []
    assert res.stats.repeated == 1


def test_cpu_bound_phases_use_cpu_threads_even_for_small_files(monkeypatch, tmp_path):
    items = [FileItem(tmp_path / f"f{index}.jpg", "A", tmp_path, 1024, 0.0) for index in range(10)]
    monkeypatch.setattr(dedup_engine.os, "cpu_count", lambda: 8)
    assert phase_worker_count(items, PHASE_VISUAL) == 4
    assert phase_worker_count(items, PHASE_QUICK) == 1       # médiane 1 Ko : série pour les lectures
    monkeypatch.setattr(dedup_engine.os, "cpu_count", lambda: 1)
    assert phase_worker_count(items, PHASE_VISUAL) == 1
    monkeypatch.setattr(dedup_engine.os, "cpu_count", lambda: None)
    assert phase_worker_count(items, PHASE_VISUAL) == 1
    assert phase_worker_count([], PHASE_VISUAL) == 1


def test_bk_tree_finds_a_key_after_a_misleading_edge():
    """Régression : l'arête d'un enfant est la distance entre le nœud parent et lui, pas
    entre la clé insérée et l'enfant (l'ancien critère perdait la clé 1 sous le nœud 3)."""
    tree = _BKTree()
    for index, key in enumerate([0, 3, 1]):
        tree.add(key, index)
    assert tree.query(1, 0) == [2]


def test_bk_tree_query_handles_duplicates_and_tolerance():
    tree = _BKTree()
    far = (1 << 64) - 1
    keys = [0, 0, 1, 3, far, far ^ 8]
    for index, key in enumerate(keys):
        tree.add(key, index)
    assert sorted(tree.query(0, 1)) == [0, 1, 2]
    assert tree.query(0, 0) == [0, 1]
    assert sorted(tree.query(far, 1)) == [4, 5]
    assert tree.query(far, 0) == [4]


def test_bk_tree_query_propagates_cancellation():
    def check() -> None:
        raise dedup_engine.ScanCancelled()

    tree = _BKTree(check)
    for index in range(600):
        tree.add((index * 0x9E3779B97F4A7C15) & ((1 << 64) - 1), index)
    with pytest.raises(dedup_engine.ScanCancelled):
        tree.query(0, 64)


def test_large_bucket_bk_tree_matches_pairwise_result(tmp_path, monkeypatch):
    base = 0x123456789ABCDEF0
    hashes = [base, base ^ 1, base ^ 2, base ^ 0x100, base ^ 0x101, base ^ 0xFFFF_0000_0000_0000]
    names = [f"img_{index}.jpg" for index in range(len(hashes))]
    by_name = dict(zip(names, hashes, strict=True))
    items = [FileItem(tmp_path / name, "A", tmp_path, 100, 1.0) for name in names]

    def mapped(_fn, batch, _label):
        return [(by_name[Path(it.path).name], 10, 10) for it in batch]

    def run(threshold: int) -> set[frozenset[str]]:
        monkeypatch.setattr(dedup_engine, "BKTREE_THRESHOLD", threshold)
        hooks = Hooks(map_parallel=mapped)
        _remaining, similar = find_similar_groups(
            [], items, ScanOptions(folder_a=tmp_path, similar=True, tolerance=1),
            hooks, ScanStats())
        return {frozenset(item.name for item in group) for group in similar}

    pairwise = run(10_000)
    assert pairwise
    assert run(1) == pairwise


def test_unreadable_directory_is_reported_and_counted(tmp_path, monkeypatch):
    a = tmp_path / "A"
    write(a / "ok.bin", b"ok")
    secret = a / "secret"
    write(secret / "hidden.bin", b"x")
    real_scandir = os.scandir

    def guarded(path):
        if str(path).endswith("secret"):
            raise PermissionError("accès refusé")
        return real_scandir(path)

    monkeypatch.setattr(dedup_engine.os, "scandir", guarded)
    logs: list[tuple[str, str]] = []
    res = scan(ScanOptions(folder_a=a, exact=False, similar=False, live=False, find_modified=False),
               Hooks(log=lambda lv, tx: logs.append((lv, tx))))
    assert res.stats.unreadable_dirs == 1
    assert any("Dossier illisible" in tx for _, tx in logs)


def test_unreadable_file_counted_once_across_phases(tmp_path, monkeypatch):
    a = tmp_path / "A"
    write(a / "bad.jpg", b"same-bytes")
    write(a / "good.jpg", b"same-bytes")
    real_quick = dedup_engine.quick_digest

    def fake_quick(path, size):
        if Path(path).name == "bad.jpg":
            raise OSError("lecture impossible")
        return real_quick(path, size)

    monkeypatch.setattr(dedup_engine, "quick_digest", fake_quick)
    monkeypatch.setattr(dedup_engine, "dhash_file", lambda _p: (0x123456789ABCDEF0, 10, 10))
    res = scan(ScanOptions(folder_a=a, exact=True, similar=True, live=False, find_modified=False,
                           tolerance=0))
    assert res.stats.unreadable == 1
