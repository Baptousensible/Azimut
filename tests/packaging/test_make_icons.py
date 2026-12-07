"""Tests : icônes de l'application aux tailles standard de chaque système."""
from __future__ import annotations

import importlib.util
import io
import struct
from pathlib import Path

from PIL import Image

ROOT = Path(__file__).resolve().parents[2]


def _load(name: str):
    spec = importlib.util.spec_from_file_location(name, ROOT / "packaging" / f"{name}.py")
    module = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(module)
    return module


make = _load("make_icons")


def _source(tmp_path: Path) -> Path:
    """Logo de test 1024, opaque jusqu'aux bords (comme le vrai, marge comprise)."""
    path = tmp_path / "source.png"
    Image.new("RGBA", (1024, 1024), (12, 40, 78, 255)).save(path)
    return path


def test_windows_icon_has_every_shell_size(tmp_path):
    make.build_icons(source=_source(tmp_path), out_dir=tmp_path)
    with Image.open(tmp_path / "azimut.ico") as ico:
        assert sorted(ico.ico.sizes()) == sorted((size, size) for size in make.WINDOWS_ICO_SIZES)


def test_macos_icon_declares_every_standard_slot(tmp_path):
    make.build_icons(source=_source(tmp_path), out_dir=tmp_path)
    data = (tmp_path / "azimut.icns").read_bytes()
    assert data[:4] == b"icns"
    assert struct.unpack(">I", data[4:8])[0] == len(data)

    entries: dict[str, tuple[int, int]] = {}
    offset = 8
    while offset < len(data):
        kind = data[offset:offset + 4].decode("ascii")
        length = struct.unpack(">I", data[offset + 4:offset + 8])[0]
        payload = data[offset + 8:offset + length]
        assert payload[:8] == b"\x89PNG\r\n\x1a\n", kind
        entries[kind] = struct.unpack(">II", payload[16:24])
        offset += length

    assert entries == {kind: (size, size) for kind, size in make.MACOS_ICNS_TYPES}


def test_macos_icon_keeps_the_apple_grid_margin(tmp_path):
    make.build_icons(source=_source(tmp_path), out_dir=tmp_path)
    data = (tmp_path / "azimut.icns").read_bytes()
    offset = 8
    png = b""
    while offset < len(data):
        length = struct.unpack(">I", data[offset + 4:offset + 8])[0]
        if data[offset:offset + 4] == b"ic10":
            png = data[offset + 8:offset + length]
            break
        offset += length
    with Image.open(io.BytesIO(png)) as large:
        assert large.size == (1024, 1024)
        alpha = large.convert("RGBA").getchannel("A")
        x0, _y0, x1, _y1 = alpha.getbbox()
    assert abs((x1 - x0) - make.MACOS_CONTENT) <= 2
    margin = (make.MACOS_CANVAS - make.MACOS_CONTENT) // 2
    assert abs(x0 - margin) <= 1


def test_linux_icons_follow_the_hicolor_sizes(tmp_path):
    make.build_icons(source=_source(tmp_path), out_dir=tmp_path)
    for size in make.LINUX_ICON_SIZES:
        path = tmp_path / "icons" / "hicolor" / f"{size}x{size}" / "apps" / "azimut.png"
        with Image.open(path) as icon:
            assert icon.size == (size, size)
