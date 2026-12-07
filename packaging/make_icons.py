#!/usr/bin/env python3
"""Prépare les icônes de l'application, aux tailles standard de chaque système.

- Windows : ``packaging/azimut.ico`` avec les tailles de la coquille (16, 20, 24, 32, 40,
  48, 64, 96, 128, 256 px) ; c'est aussi l'icône de l'installateur et de l'exécutable.
- macOS : ``packaging/azimut.icns`` avec tous les crans du gabarit Apple (16, 32, 64, 128,
  256, 512, 1024 px, doublés en @2x). Le dessin occupe 824 × 824 px du canevas 1024,
  comme les autres applications du Dock (marge de 100 px du gabarit macOS).
- Linux : ``packaging/icons/hicolor/<taille>x<taille>/apps/azimut.png`` de 16 à 512 px,
  pour que le menu, le dock et les bureaux HiDPI prennent le cran exact.

L'icône source est ``azimut/resources/azimut.png`` (1024×1024, fond transparent) ; à défaut,
``packaging/azimut.png`` sert de source. Elle est copiée dans packaging/ puis convertie.
Sans aucune source, une icône de substitution (boussole) est dessinée : de quoi publier
sans attendre un vrai logo.

Usage : python packaging/make_icons.py
Nécessite Pillow (déjà une dépendance d'Azimut).
"""
from __future__ import annotations

import io
import math
import struct
import sys
from pathlib import Path

from PIL import Image, ImageDraw

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
RUNTIME_ICON = ROOT / "azimut" / "resources" / "azimut.png"
SIZE = 1024

# Tailles demandées par la coquille Windows (mise à l'échelle 100 %, 125 %, 150 %, 200 %…).
WINDOWS_ICO_SIZES = (16, 20, 24, 32, 40, 48, 64, 96, 128, 256)
# Crans standard du format ICNS moderne : 16 → 512 en 1× et 16 → 512 en 2×.
MACOS_ICNS_TYPES = (
    ("icp4", 16),
    ("icp5", 32),
    ("icp6", 64),
    ("ic07", 128),
    ("ic08", 256),
    ("ic09", 512),
    ("ic10", 1024),
    ("ic11", 32),      # 16 @2x
    ("ic12", 64),      # 32 @2x
    ("ic13", 256),     # 128 @2x
    ("ic14", 512),     # 256 @2x
)
# Répertoires hicolor réellement lus par GNOME, KDE et les bureaux HiDPI.
LINUX_ICON_SIZES = (16, 22, 24, 32, 48, 64, 128, 256, 512)
# Gabarit Apple : 824 × 824 de dessin dans un canevas de 1024 (100 px de marge).
MACOS_CANVAS = 1024
MACOS_CONTENT = 824


def draw_default_icon() -> Image.Image:
    """Boussole : tuile bleu nuit, cercle clair, aiguille orientée (l'« azimut »)."""
    img = Image.new("RGBA", (SIZE, SIZE), (0, 0, 0, 0))
    draw = ImageDraw.Draw(img)
    margin = 64
    draw.rounded_rectangle((margin, margin, SIZE - margin, SIZE - margin), radius=210, fill=(18, 36, 66, 255))

    c = SIZE // 2
    ring = 330
    draw.ellipse((c - ring, c - ring, c + ring, c + ring), outline=(226, 234, 246, 255), width=34)
    for step in range(0, 360, 30):                               # graduations
        a = math.radians(step)
        long_tick = step % 90 == 0
        r1, r2 = ring - (70 if long_tick else 44), ring - 10
        draw.line((c + r1 * math.sin(a), c - r1 * math.cos(a), c + r2 * math.sin(a), c - r2 * math.cos(a)),
                  fill=(226, 234, 246, 255), width=22 if long_tick else 12)

    angle = math.radians(40)                                      # cap de l'aiguille
    ux, uy = math.sin(angle), -math.cos(angle)                    # direction (nord = haut)
    px, py = -uy, ux                                              # perpendiculaire
    tip, tail, half = 250, 250, 58
    north = [(c + ux * tip, c + uy * tip), (c + px * half, c + py * half), (c - px * half, c - py * half)]
    south = [(c - ux * tail, c - uy * tail), (c + px * half, c + py * half), (c - px * half, c - py * half)]
    draw.polygon(north, fill=(239, 83, 80, 255))
    draw.polygon(south, fill=(226, 234, 246, 255))
    draw.ellipse((c - 26, c - 26, c + 26, c + 26), fill=(18, 36, 66, 255))
    return img


def _square(image: Image.Image) -> Image.Image:
    """Complète une image presque carrée avec une marge transparente, sans la déformer."""
    side = max(image.size)
    if image.size == (side, side):
        return image
    canvas = Image.new("RGBA", (side, side), (0, 0, 0, 0))
    canvas.alpha_composite(image, ((side - image.width) // 2, (side - image.height) // 2))
    return canvas


def _load_source(source: Path | None, out_dir: Path) -> tuple[Image.Image, Path | None]:
    """Icône 1024 × 1024 RGBA et fichier d'origine (None si elle a été dessinée)."""
    if source is None:
        packaged = out_dir / "azimut.png"
        source = next((p for p in (RUNTIME_ICON, packaged) if p.is_file()), None)
    if source is None:
        return draw_default_icon(), None
    with Image.open(source) as im:
        base = _square(im.convert("RGBA"))
    return base.resize((SIZE, SIZE), Image.Resampling.LANCZOS), Path(source)


def _macos_icon(base: Image.Image, size: int) -> Image.Image:
    """Dessin ramené au gabarit Apple : 824/1024 du canevas, centré."""
    content = max(1, round(size * MACOS_CONTENT / MACOS_CANVAS))
    canvas = Image.new("RGBA", (size, size), (0, 0, 0, 0))
    drawn = base.resize((content, content), Image.Resampling.LANCZOS)
    offset = (size - content) // 2
    canvas.alpha_composite(drawn, (offset, offset))
    return canvas


def _png_bytes(image: Image.Image) -> bytes:
    buffer = io.BytesIO()
    image.save(buffer, format="PNG", optimize=True)
    return buffer.getvalue()


def _write_icns(path: Path, base: Image.Image) -> None:
    """Écrit tous les crans ICNS standard (PNG accepté depuis macOS 10.7)."""
    entries = bytearray()
    for kind, size in MACOS_ICNS_TYPES:
        payload = _png_bytes(_macos_icon(base, size))
        entries += kind.encode("ascii") + struct.pack(">I", len(payload) + 8) + payload
    path.write_bytes(b"icns" + struct.pack(">I", len(entries) + 8) + bytes(entries))


def _write_ico(path: Path, base: Image.Image) -> None:
    base.save(path, format="ICO", sizes=[(size, size) for size in WINDOWS_ICO_SIZES])


def _write_linux_icons(out_dir: Path, base: Image.Image) -> None:
    """Arborescence hicolor prête à copier dans /usr/share/icons."""
    for size in LINUX_ICON_SIZES:
        folder = out_dir / "icons" / "hicolor" / f"{size}x{size}" / "apps"
        folder.mkdir(parents=True, exist_ok=True)
        base.resize((size, size), Image.Resampling.LANCZOS).save(
            folder / "azimut.png", format="PNG", optimize=True)


def build_icons(source: Path | None = None, out_dir: Path = HERE) -> list[Path]:
    """Génère le PNG de référence puis les icônes de chaque OS ; renvoie les fichiers écrits."""
    out_dir = Path(out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    base, origin = _load_source(source, out_dir)

    png = out_dir / "azimut.png"
    base.save(png, format="PNG", optimize=True)
    if origin is not None and origin.resolve() != png.resolve():
        print(f"Icône source : {origin} ({base.width}×{base.height})")
    elif origin is None:
        print(f"Icône de substitution générée : {png}")

    ico = out_dir / "azimut.ico"
    _write_ico(ico, base)
    icns = out_dir / "azimut.icns"
    _write_icns(icns, base)
    _write_linux_icons(out_dir, base)

    written = [png, ico, icns]
    written += [out_dir / "icons" / "hicolor" / f"{size}x{size}" / "apps" / "azimut.png"
                for size in LINUX_ICON_SIZES]
    return written


def main() -> int:
    Image.init()                                      # charge les greffons ICO/ICNS
    written = build_icons()
    print(f"Windows : azimut.ico ({', '.join(str(n) for n in WINDOWS_ICO_SIZES)} px)")
    print(f"macOS   : azimut.icns ({', '.join(str(n) for n in sorted({s for _, s in MACOS_ICNS_TYPES}))} px, "
          f"marge {(MACOS_CANVAS - MACOS_CONTENT) // 2} px de chaque côté)")
    print(f"Linux   : icons/hicolor ({', '.join(str(n) for n in LINUX_ICON_SIZES)} px)")
    print(f"{len(written)} fichier(s) écrit(s) dans {HERE.relative_to(ROOT)}/.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
