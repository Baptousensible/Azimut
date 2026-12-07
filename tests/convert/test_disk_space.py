"""Convert : contrôle prudent de l'espace disque avant un lot."""
from __future__ import annotations

from types import SimpleNamespace

from azimut.modules.convert import engine


def _item(size: int) -> SimpleNamespace:
    return SimpleNamespace(root=None, size=size)


def test_shortfall_is_reported_with_margin(tmp_path, monkeypatch):
    monkeypatch.setattr(engine.shutil, "disk_usage",
                        lambda _path: SimpleNamespace(free=100))
    assert engine.disk_shortfalls([_item(10**9)], tmp_path) == [
        (tmp_path, 10**9 + engine.DISK_MARGIN, 100)]


def test_enough_space_returns_nothing(tmp_path, monkeypatch):
    monkeypatch.setattr(engine.shutil, "disk_usage",
                        lambda _path: SimpleNamespace(free=10**12))
    assert engine.disk_shortfalls([_item(10**9)], tmp_path) == []
