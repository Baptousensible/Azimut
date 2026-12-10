"""Dedup : inventaire — un lien physique n'est pas un doublon (même inode, même stockage)."""
from __future__ import annotations

import os
from pathlib import Path

import pytest

from azimut.modules.dedup.engine import (
    Hooks,
    ScanOptions,
    ScanStats,
    find_similar_groups,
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
