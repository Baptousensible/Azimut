"""Dedup : seuil de taille minimale appliqué dès l'inventaire."""
from __future__ import annotations

from azimut.modules.dedup.engine import Hooks, ScanOptions, ScanStats, build_inventory


def _files(tmp_path):
    (tmp_path / "petit.bin").write_bytes(b"x" * 10)
    (tmp_path / "grand.bin").write_bytes(b"x" * 2048)
    return tmp_path


def test_files_below_the_threshold_are_skipped(tmp_path):
    root = _files(tmp_path)
    stats = ScanStats()
    items = build_inventory(ScanOptions(folder_a=root, min_size=1024), Hooks(), stats)
    assert [item.name for item in items] == ["grand.bin"]
    assert stats.small_skipped == 1
    assert stats.scanned == 1


def test_zero_threshold_keeps_every_file(tmp_path):
    root = _files(tmp_path)
    stats = ScanStats()
    items = build_inventory(ScanOptions(folder_a=root), Hooks(), stats)
    assert {item.name for item in items} == {"petit.bin", "grand.bin"}
    assert stats.small_skipped == 0
