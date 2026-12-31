"""Dedup ignore les fichiers uniquement dans le cloud (OneDrive à la demande, AZ-C13)."""
from __future__ import annotations

from types import SimpleNamespace

from azimut.core import fsutil
from azimut.modules.dedup import engine as dedup_engine
from azimut.modules.dedup.engine import Hooks, ScanOptions, ScanStats, build_inventory, scan


def test_dedup_skips_cloud_only_files_and_warns(tmp_path, monkeypatch):
    cloud = tmp_path / "cloud.jpg"
    local = tmp_path / "local.jpg"
    cloud.write_bytes(b"a" * 100)
    local.write_bytes(b"b" * 10)
    # Force le parcours Python (pas l'extension native) et simule l'attribut Windows.
    monkeypatch.setattr(dedup_engine, "_OS_SCANDIR", None)
    monkeypatch.setattr(fsutil, "is_cloud_only", lambda st: getattr(st, "st_size", 0) == 100)
    # Le statut cloud n'est lu que sous Windows : simuler aussi la plateforme.
    monkeypatch.setattr(fsutil, "sys", SimpleNamespace(platform="win32"))
    logs: list[tuple[str, str]] = []
    stats = ScanStats()
    items = build_inventory(ScanOptions(folder_a=tmp_path),
                            Hooks(log=lambda level, text: logs.append((level, text))), stats)
    assert [item.path.name for item in items] == ["local.jpg"]
    assert stats.scanned == 1
    assert stats.cloud_skipped == 1

    logs.clear()
    result = scan(ScanOptions(folder_a=tmp_path, exact=False, similar=False,
                              find_modified=False, live=False),
                  Hooks(log=lambda level, text: logs.append((level, text))))
    assert result.stats.cloud_skipped == 1 and result.stats.scanned == 1
    assert any(level == "WARN" and "cloud" in text for level, text in logs)
    assert any(level == "INFO" and "1 fichier(s) uniquement dans le cloud" in text
               for level, text in logs)
