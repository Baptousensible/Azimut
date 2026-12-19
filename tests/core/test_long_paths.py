"""Chemins de plus de 260 caractères (AZ-C07, Takeout).

Sous Windows, la création réussit seulement si ``LongPathsEnabled`` est actif et si le
processus n'est pas bridé par un manifeste sans ``longPathAware`` (les binaires PyInstaller
>= 6.6 le déclarent par défaut). Le test est ignoré proprement si la machine refuse ce chemin.
"""

from __future__ import annotations

import os
import sys

import pytest

from azimut.core import fsutil


def _deep_root(base):
    """Construit une arborescence dont le chemin dépasse 300 caractères."""
    parts = [f"dossier-{i:02d}-" + "x" * 34 for i in range(6)]
    root = base.joinpath(*parts)
    assert len(str(root)) > 300 or len(str(root / "photo.jpg")) > 300
    try:
        root.mkdir(parents=True)
    except OSError as exc:
        if sys.platform == "win32":
            pytest.skip(f"chemins longs Windows indisponibles (LongPathsEnabled ?) : {exc}")
        raise
    return root


def test_long_path_inventory_and_rename(tmp_path):
    root = _deep_root(tmp_path)
    source = root / ("photo-" + "y" * 40 + ".jpg")
    assert len(str(source)) > 320
    source.write_bytes(b"contenu")
    target = root / ("renomme-" + "z" * 40 + ".jpg")

    files = list(fsutil.iter_files(tmp_path, extensions={".jpg"}))
    assert source in files
    assert fsutil.path_key(source) == fsutil.path_key(str(source))

    os.replace(source, target)
    assert target.exists()
    assert not source.exists()
    assert [p.name for p in fsutil.iter_files(tmp_path, extensions={".jpg"})] == [target.name]


def test_requirements_build_keeps_long_path_aware_pyinstaller():
    root = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
    with open(os.path.join(root, "requirements-build.txt"), encoding="utf-8") as handle:
        text = handle.read()
    assert "pyinstaller>=6.6" in text.replace(" ", "").lower()
