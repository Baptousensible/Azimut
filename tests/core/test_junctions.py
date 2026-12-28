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
    monkeypatch.setattr(fsutil.os.path, "isjunction", None, raising=False)
    assert fsutil._is_junction(FakeEntry(None)) is False
    assert fsutil._is_junction(FakeEntry(OSError("accès refusé"))) is False


def test_python_311_fallback_reads_reparse_tag_precisely(monkeypatch):
    """Sans DirEntry.is_junction (Python 3.11), seul le tag de jonction est retenu (REV-R4)."""
    monkeypatch.setattr(sys, "platform", "win32")
    monkeypatch.setattr(fsutil.os.path, "isjunction", None, raising=False)
    tags = {r"C:\Users\demo\Application Data": fsutil.IO_REPARSE_TAG_MOUNT_POINT}
    monkeypatch.setattr(fsutil, "_win_reparse_tag", lambda path: tags.get(str(path), 0))

    class EntryNoJunction:
        path = r"C:\Users\demo\Application Data"

    assert fsutil._is_junction(EntryNoJunction()) is True
    tags[EntryNoJunction.path] = 0x9000001A          # OneDrive/cloud : pas une jonction
    assert fsutil._is_junction(EntryNoJunction()) is False
    EntryNoJunction.path = r"C:\Users\demo\Documents"
    assert fsutil._is_junction(EntryNoJunction()) is False


def test_is_junction_accepts_mount_points_only_without_os_path_isjunction(monkeypatch, tmp_path):
    monkeypatch.setattr(sys, "platform", "win32")
    monkeypatch.setattr(fsutil.os.path, "isjunction", None, raising=False)
    monkeypatch.setattr(fsutil, "_win_reparse_tag", lambda _path: 0x9000001A)
    assert fsutil.is_junction(tmp_path) is False
    monkeypatch.setattr(fsutil, "_win_reparse_tag", lambda _path: fsutil.IO_REPARSE_TAG_MOUNT_POINT)
    assert fsutil.is_junction(tmp_path) is True
    monkeypatch.setattr(sys, "platform", "linux")
    assert fsutil.is_junction(tmp_path) is False


def test_win_reparse_tag_is_zero_when_absent_or_unreadable(monkeypatch, tmp_path):
    assert fsutil._win_reparse_tag(tmp_path) == 0
    monkeypatch.setattr(fsutil.os, "lstat",
                        lambda _path: (_ for _ in ()).throw(OSError("refusé")))
    assert fsutil._win_reparse_tag(tmp_path) == 0


def test_iter_files_still_finds_nested_files(tmp_path):
    (tmp_path / "a" / "b").mkdir(parents=True)
    (tmp_path / "a" / "b" / "x.txt").write_text("x", encoding="utf-8")
    (tmp_path / "y.txt").write_text("y", encoding="utf-8")
    assert sorted(p.name for p in fsutil.iter_files(tmp_path)) == ["x.txt", "y.txt"]
