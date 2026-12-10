"""Tests : icônes de l'application, déclinées aux variantes de taille de chaque OS."""
from __future__ import annotations

import importlib.util
import io
import random
import shutil
import struct
import subprocess
import sys
from pathlib import Path

import pytest
from PIL import Image

ROOT = Path(__file__).resolve().parents[2]


def _load(name: str):
    spec = importlib.util.spec_from_file_location(name, ROOT / "packaging" / f"{name}.py")
    module = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(module)
    return module


make = _load("make_icons")


def _source(tmp_path: Path, size: int = 1024) -> Path:
    """Logo de test, opaque jusqu'aux bords (comme le vrai, marge comprise)."""
    path = tmp_path / "source.png"
    Image.new("RGBA", (size, size), (12, 40, 78, 255)).save(path)
    return path


def _hicolor(tmp_path: Path, size: int) -> Path:
    return tmp_path / "icons" / "hicolor" / f"{size}x{size}" / "apps" / "azimut.png"


def _entries(tmp_path: Path) -> dict[str, bytes]:
    return make._icns_entries((tmp_path / "azimut.icns").read_bytes())


def _rle_decode(data: bytes, expected: int) -> tuple[bytes, int]:
    """Décodeur indépendant du PackBits ICNS (pour vérifier l'encodeur)."""
    out = bytearray()
    offset = 0
    while len(out) < expected:
        control = data[offset]
        offset += 1
        if control < 0x80:
            count = control + 1
            out += data[offset:offset + count]
            offset += count
        else:
            count = control - 0x80 + 3
            out += data[offset:offset + 1] * count
            offset += 1
    return bytes(out[:expected]), offset


def _argb_channels(payload: bytes, size: int) -> tuple[list[bytes], int]:
    assert payload[:4] == b"ARGB"
    channels: list[bytes] = []
    offset = 4
    for _ in range(4):
        channel, consumed = _rle_decode(payload[offset:], size * size)
        channels.append(channel)
        offset += consumed
    return channels, offset


def test_windows_icon_has_every_shell_size(tmp_path):
    make.build_icons(source=_source(tmp_path), out_dir=tmp_path)
    with Image.open(tmp_path / "azimut.ico") as ico:
        present = sorted(ico.ico.sizes())
        assert present == sorted((size, size) for size in make.WINDOWS_SHELL_SIZES)
        for size in make.WINDOWS_SHELL_SIZES:
            assert ico.ico.getimage((size, size)).size == (size, size)


def test_macos_icon_declares_every_standard_slot(tmp_path):
    make.build_icons(source=_source(tmp_path), out_dir=tmp_path)
    data = (tmp_path / "azimut.icns").read_bytes()
    assert data[:4] == b"icns"
    assert struct.unpack(">I", data[4:8])[0] == len(data)

    entries = make._icns_entries(data)
    assert set(entries) == {kind for kind, _size, _encoding in make.MACOS_ICNS_SLOTS}
    # Les types PNG 16/32 px (icp4/icp5/icp6) sont volontairement absents : AppKit
    # les rend mal ; Apple écrit ic04/ic05 en ARGB.
    assert not {"icp4", "icp5", "icp6"} & set(entries)

    for kind, size, encoding in make.MACOS_ICNS_SLOTS:
        payload = entries[kind]
        if encoding == "argb":
            assert payload[:4] == b"ARGB", kind
            assert make._argb_is_valid(payload, size), kind
        else:
            assert payload[:8] == make.PNG_MAGIC, kind
            assert make._png_size(payload) == (size, size), kind


def test_macos_slots_cover_both_scale_factors(tmp_path):
    """1× et 2× : ARGB pour 16/32 px, PNG pour 128 → 1024 px et les crans 2×."""
    make.build_icons(source=_source(tmp_path), out_dir=tmp_path)
    entries = _entries(tmp_path)
    assert make._argb_is_valid(entries["ic04"], 16)
    assert make._argb_is_valid(entries["ic05"], 32)
    for kind, size in (("ic07", 128), ("ic08", 256), ("ic09", 512), ("ic10", 1024),
                       ("ic11", 32), ("ic12", 64), ("ic13", 256), ("ic14", 512)):
        assert make._png_size(entries[kind]) == (size, size), kind
    # Même taille, deux encodages : 32 px en ARGB (1×) et en PNG (2× de 16 px).
    assert entries["ic05"] != entries["ic11"]


def test_macos_argb_slots_hold_the_exact_pixels(tmp_path):
    """Les canaux A, R, G, B doivent être ceux du dessin, droits (non prémultipliés)."""
    make.build_icons(source=_source(tmp_path), out_dir=tmp_path)
    entries = _entries(tmp_path)
    with Image.open(tmp_path / "azimut.png") as png:
        base = png.convert("RGBA")
        for kind, size in (("ic04", 16), ("ic05", 32)):
            channels, consumed = _argb_channels(entries[kind], size)
            assert consumed == len(entries[kind])
            rgba = make._macos_icon(base, size).tobytes()
            assert channels == [rgba[3::4], rgba[0::4], rgba[1::4], rgba[2::4]], kind


def test_macos_icon_keeps_the_apple_grid_margin(tmp_path):
    make.build_icons(source=_source(tmp_path), out_dir=tmp_path)
    payload = _entries(tmp_path)["ic10"]
    with Image.open(io.BytesIO(payload)) as large:
        assert large.size == (1024, 1024)
        alpha = large.convert("RGBA").getchannel("A")
        x0, _y0, x1, _y1 = alpha.getbbox()
    assert abs((x1 - x0) - make.MACOS_CONTENT) <= 2
    margin = (make.MACOS_CANVAS - make.MACOS_CONTENT) // 2
    assert abs(x0 - margin) <= 1


def test_linux_icons_follow_the_hicolor_sizes(tmp_path):
    make.build_icons(source=_source(tmp_path), out_dir=tmp_path)
    for size in make.LINUX_HICOLOR_SIZES:
        with Image.open(_hicolor(tmp_path, size)) as icon:
            assert icon.size == (size, size)


def test_linux_hicolor_has_every_freedesktop_size(tmp_path):
    """Les crans 36, 72, 96 et 192 manquaient : GNOME/KDE devaient réduire un voisin."""
    make.build_icons(source=_source(tmp_path), out_dir=tmp_path)
    assert set(make.LINUX_HICOLOR_SIZES) == {16, 22, 24, 32, 36, 48, 64, 72, 96, 128, 192, 256, 512}
    for size in make.LINUX_HICOLOR_SIZES:
        assert _hicolor(tmp_path, size).is_file()
    assert not _hicolor(tmp_path, 384).exists()


def test_verification_accepts_a_complete_set(tmp_path):
    make.build_icons(source=_source(tmp_path), out_dir=tmp_path)
    assert make.verify_icons(tmp_path) == []


def test_verification_names_a_missing_linux_size(tmp_path):
    make.build_icons(source=_source(tmp_path), out_dir=tmp_path)
    _hicolor(tmp_path, 72).unlink()
    problems = make.verify_icons(tmp_path)
    assert any("72x72" in problem for problem in problems)


def test_verification_detects_a_truncated_icns(tmp_path):
    make.build_icons(source=_source(tmp_path), out_dir=tmp_path)
    (tmp_path / "azimut.icns").write_bytes(b"icns" + struct.pack(">I", 32))
    problems = make.verify_icons(tmp_path)
    assert any("ICNS" in problem for problem in problems)


def test_verification_detects_a_corrupt_png(tmp_path):
    make.build_icons(source=_source(tmp_path), out_dir=tmp_path)
    _hicolor(tmp_path, 48).write_bytes(b"not a png")
    problems = make.verify_icons(tmp_path)
    assert any("48x48" in problem for problem in problems)


def test_verification_detects_a_broken_argb_slot(tmp_path):
    """Un bloc ARGB présent mais tronqué ne doit pas passer pour complet."""
    make.build_icons(source=_source(tmp_path), out_dir=tmp_path)
    assert not make._argb_is_valid(b"ARGB", 16)
    assert not make._argb_is_valid(b"ARGB" + b"\x02abc", 16)      # un canal seulement
    assert make._argb_is_valid(
        b"ARGB" + make._rle_encode(bytes(256)) * 4, 16)


def test_icns_rle_roundtrip_and_bounds():
    rng = random.Random(2026)
    channel = bytes(rng.choice((0, 0, 0, 0, 1, 2, 3, 200, 255)) for _ in range(512))
    encoded = make._rle_encode(channel)
    assert len(encoded) < len(channel)                     # les longs zéros se compressent
    decoded, consumed = _rle_decode(encoded, len(channel))
    assert consumed == len(encoded) and decoded == channel
    # 400 octets nuls = trois courses de 130 (0xFF) puis une de 10 (0x87).
    assert make._rle_encode(b"\x00" * 400) == b"\xff\x00" + b"\xff\x00" + b"\xff\x00" + b"\x87\x00"


@pytest.mark.skipif(sys.platform != "darwin" or shutil.which("iconutil") is None,
                    reason="iconutil (macOS) requis")
def test_macos_iconutil_accepts_the_generated_icns(tmp_path):
    """Apple doit relire le fichier : ic04/ic05 ARGB et PNG doivent être valides."""
    make.build_icons(source=_source(tmp_path), out_dir=tmp_path)
    iconset = tmp_path / "extrait.iconset"
    result = subprocess.run(
        ["iconutil", "-c", "iconset", str(tmp_path / "azimut.icns"), "-o", str(iconset)],
        capture_output=True, timeout=60, check=False)
    assert result.returncode == 0, result.stderr.decode(errors="replace")
    for name, size in (("icon_16x16.png", 16), ("icon_32x32.png", 32),
                       ("icon_128x128.png", 128), ("icon_512x512@2x.png", 1024)):
        with Image.open(iconset / name) as icon:
            assert icon.size == (size, size), name


def test_scalable_variant_is_written_with_a_vector_source(tmp_path):
    vector = tmp_path / "logo.svg"
    text = ('<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 10 10">'
            '<circle cx="5" cy="5" r="4"/></svg>')
    vector.write_text(text, encoding="utf-8")

    written = make.build_icons(source=_source(tmp_path), out_dir=tmp_path, vector=vector)
    scalable = tmp_path / "icons" / "hicolor" / "scalable" / "apps" / "azimut.svg"
    assert scalable in written
    assert scalable.read_text(encoding="utf-8") == text
    assert make.verify_icons(tmp_path) == []


def test_scalable_variant_is_absent_without_a_vector_source(tmp_path):
    make.build_icons(source=_source(tmp_path), out_dir=tmp_path)
    assert not (tmp_path / "icons" / "hicolor" / "scalable" / "apps" / "azimut.svg").exists()
    assert make.verify_icons(tmp_path) == []


def test_rebuild_without_vector_removes_an_old_scalable_variant(tmp_path):
    vector = tmp_path / "logo.svg"
    vector.write_text('<svg xmlns="http://www.w3.org/2000/svg"/>', encoding="utf-8")
    make.build_icons(source=_source(tmp_path), out_dir=tmp_path, vector=vector)
    scalable = tmp_path / "icons" / "hicolor" / "scalable" / "apps" / "azimut.svg"
    assert scalable.exists()

    with Image.open(tmp_path / "azimut.png") as base:
        make._write_linux_icons(tmp_path, base.convert("RGBA"), None)
    assert not scalable.exists()


def test_small_source_is_upscaled_to_the_reference_size(tmp_path):
    make.build_icons(source=_source(tmp_path, 128), out_dir=tmp_path)
    with Image.open(tmp_path / "azimut.png") as png:
        assert png.size == (make.SIZE, make.SIZE)
    assert make.verify_icons(tmp_path) == []


def test_generated_icons_are_reproducible(tmp_path):
    """Deux générations du même logo donnent les mêmes octets (pas de bruit en release)."""
    source = _source(tmp_path)
    first, second = tmp_path / "a", tmp_path / "b"
    make.build_icons(source=source, out_dir=first)
    make.build_icons(source=source, out_dir=second)
    for path in first.rglob("*"):
        if path.is_file():
            assert path.read_bytes() == (second / path.relative_to(first)).read_bytes(), path


def test_cli_check_accepts_and_rejects_a_set(tmp_path, capsys):
    make.build_icons(source=_source(tmp_path), out_dir=tmp_path)
    assert make.main(["--check", "--out", str(tmp_path)]) == 0
    assert not capsys.readouterr().err

    (tmp_path / "azimut.ico").unlink()
    assert make.main(["--check", "--out", str(tmp_path)]) == 1
    assert "azimut.ico" in capsys.readouterr().err


def test_packaging_and_runtime_share_one_size_table():
    """Les fichiers et le QIcon ne peuvent plus diverger : une seule source de tailles."""
    from azimut.core import icon_sizes

    assert make.WINDOWS_SHELL_SIZES == icon_sizes.WINDOWS_SHELL_SIZES
    assert make.MACOS_ICNS_SLOTS == icon_sizes.MACOS_ICNS_SLOTS
    assert make.LINUX_HICOLOR_SIZES == icon_sizes.LINUX_HICOLOR_SIZES
    assert icon_sizes.runtime_sizes("win32") == make.WINDOWS_SHELL_SIZES
    assert icon_sizes.runtime_sizes("linux") == make.LINUX_HICOLOR_SIZES
    macos_runtime = tuple(sorted({size for _kind, size, _encoding in make.MACOS_ICNS_SLOTS
                                  if size <= 512}))
    assert icon_sizes.runtime_sizes("darwin") == macos_runtime


def test_pyinstaller_spec_refuses_a_missing_platform_icon():
    """Sans .ico/.icns, le spec échoue au lieu de livrer l'icône générique de PyInstaller."""
    spec = (ROOT / "packaging" / "azimut.spec").read_text(encoding="utf-8")
    assert "python packaging/make_icons.py" in spec
    assert "ERREUR : packaging/" in spec


@pytest.mark.parametrize("size", [15, 512])
def test_unusual_square_sources_are_accepted(tmp_path, size):
    """Un logo non carré ou plus petit reste exploitable : marge transparente et mise à l'échelle."""
    path = tmp_path / "source.png"
    Image.new("RGBA", (size, size - 3 if size > 16 else size), (200, 10, 10, 255)).save(path)
    make.build_icons(source=path, out_dir=tmp_path)
    assert make.verify_icons(tmp_path) == []
