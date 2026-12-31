"""Casse des chemins (AZ-C11) et fichiers cloud/hors ligne (AZ-C13)."""
from __future__ import annotations

import os
from pathlib import Path
from types import SimpleNamespace

from azimut.core import fsutil


def test_fold_path_case_follows_platform(monkeypatch):
    # macOS (APFS par défaut) ignore la casse, comme Windows ; os.path.normcase ne le fait pas.
    monkeypatch.setattr(fsutil, "sys", SimpleNamespace(platform="darwin"))
    assert fsutil.fold_path_case("Album/Photo.É.JPG") == "album/photo.é.jpg"
    assert fsutil.path_key("Album/Photo.JPG") == fsutil.path_key("album/photo.jpg")
    monkeypatch.setattr(fsutil, "sys", SimpleNamespace(platform="linux"))
    assert fsutil.fold_path_case("Album/Photo.JPG") == "Album/Photo.JPG"
    assert fsutil.path_key("Album/Photo.JPG") != fsutil.path_key("album/photo.jpg")


def test_path_key_resolves_links_without_failing(tmp_path):
    real = tmp_path / "Photo.JPG"
    real.write_bytes(b"x")
    link = tmp_path / "lien.jpg"
    if hasattr(os, "symlink"):
        try:
            link.symlink_to(real)
        except OSError:
            link = None
    if link is not None:
        assert fsutil.path_key(link, resolve=True) == fsutil.path_key(real, resolve=True)
    assert fsutil.path_key(tmp_path / "absent.jpg", resolve=True).endswith("absent.jpg")


def test_is_cloud_only_reads_windows_attributes():
    for attr in (fsutil.FILE_ATTRIBUTE_OFFLINE, fsutil.FILE_ATTRIBUTE_RECALL_ON_OPEN,
                 fsutil.FILE_ATTRIBUTE_RECALL_ON_DATA_ACCESS):
        assert fsutil.is_cloud_only(SimpleNamespace(st_file_attributes=attr | 0x80))
    assert not fsutil.is_cloud_only(SimpleNamespace(st_file_attributes=0x80))
    assert not fsutil.is_cloud_only(object())


def test_iter_files_skips_cloud_only_and_reports_them(tmp_path, monkeypatch):
    cloud = tmp_path / "cloud.jpg"
    local = tmp_path / "local.jpg"
    cloud.write_bytes(b"a" * 100)
    local.write_bytes(b"b" * 10)
    monkeypatch.setattr(fsutil, "is_cloud_only",
                        lambda st: getattr(st, "st_size", 0) == 100)
    # Le statut cloud n'est lu que sous Windows : simuler aussi la plateforme.
    monkeypatch.setattr(fsutil, "sys", SimpleNamespace(platform="win32"))
    reported: list[Path] = []
    got = list(fsutil.iter_files(tmp_path, extensions=[".jpg"], skip_cloud_only=True,
                                 on_cloud=reported.append))
    assert [p.name for p in got] == ["local.jpg"]
    assert [p.name for p in reported] == ["cloud.jpg"]
    # Par défaut, le parcours ne change rien pour les autres modules.
    assert len(list(fsutil.iter_files(tmp_path, extensions=[".jpg"]))) == 2
