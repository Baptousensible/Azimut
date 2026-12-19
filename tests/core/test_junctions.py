"""Une jonction NTFS ne doit pas être suivie par le parcours récursif (boucle possible)."""
from __future__ import annotations

import sys

from azimut.core import fsutil


class FakeEntry:
    def __init__(self, junction: bool | Exception | None) -> None:
        if junction is not None:
            self._j = junction
            self.is_junction = self._is_junction

    def _is_junction(self):
        if isinstance(self._j, Exception):
            raise self._j
        return self._j


def test_junction_is_detected_only_on_windows(monkeypatch):
    monkeypatch.setattr(sys, "platform", "win32")
    assert fsutil._is_junction(FakeEntry(True)) is True
    assert fsutil._is_junction(FakeEntry(False)) is False
    monkeypatch.setattr(sys, "platform", "linux")
    assert fsutil._is_junction(FakeEntry(True)) is False


def test_old_python_without_is_junction_and_errors_are_harmless(monkeypatch):
    monkeypatch.setattr(sys, "platform", "win32")
    assert fsutil._is_junction(FakeEntry(None)) is False
    assert fsutil._is_junction(FakeEntry(OSError("accès refusé"))) is False


def test_python_311_fallback_reads_reparse_attribute(monkeypatch):
    """Sans DirEntry.is_junction (Python 3.11), les attributs Windows prennent le relais (REV-R4)."""
    monkeypatch.setattr(sys, "platform", "win32")
    seen: list[str] = []

    def fake_reparse(path):
        seen.append(str(path))
        return path.endswith("Application Data")

    monkeypatch.setattr(fsutil, "_win_is_reparse_point", fake_reparse)

    class EntryNoJunction:
        path = r"C:\Users\demo\Application Data"

    assert fsutil._is_junction(EntryNoJunction()) is True
    assert seen == [EntryNoJunction.path]
    EntryNoJunction.path = r"C:\Users\demo\Documents"
    assert fsutil._is_junction(EntryNoJunction()) is False


def test_win_is_reparse_point_uses_get_file_attributes(monkeypatch):
    import ctypes

    monkeypatch.setattr(sys, "platform", "win32")
    attrs = {"junction": 0x400, "plain": 0x10, "missing": 0xFFFFFFFF}

    class FakeFunction:
        argtypes = None
        restype = None

        def __call__(self, path):
            return attrs[path]

    class FakeKernel32:
        GetFileAttributesW = FakeFunction()

    monkeypatch.setattr(ctypes, "WinDLL", lambda *a, **k: FakeKernel32(), raising=False)
    assert fsutil._win_is_reparse_point("junction") is True
    assert fsutil._win_is_reparse_point("plain") is False
    assert fsutil._win_is_reparse_point("missing") is False
    monkeypatch.setattr(sys, "platform", "linux")
    assert fsutil._win_is_reparse_point("junction") is False


def test_iter_files_still_finds_nested_files(tmp_path):
    (tmp_path / "a" / "b").mkdir(parents=True)
    (tmp_path / "a" / "b" / "x.txt").write_text("x", encoding="utf-8")
    (tmp_path / "y.txt").write_text("y", encoding="utf-8")
    assert sorted(p.name for p in fsutil.iter_files(tmp_path)) == ["x.txt", "y.txt"]
