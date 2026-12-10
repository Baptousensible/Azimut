#!/usr/bin/env python3
"""Prépare les icônes de l'application, aux variantes de taille de chaque système.

- Windows : ``packaging/azimut.ico`` avec les quinze crans cibles de la coquille (16,
  20, 24, 30, 32, 36, 40, 48, 60, 64, 72, 80, 96, 128, 256 px) ; c'est aussi l'icône de
  l'installateur et de l'exécutable.
- macOS : ``packaging/azimut.icns`` avec la disposition d'``iconutil`` : 16 et 32 px en
  plans ARGB compressés (``ic04``/``ic05``), 128, 256, 512 et 1024 px en PNG (``ic07`` →
  ``ic10``), plus les crans 2× (``ic11`` → ``ic14``). Le dessin occupe 824 × 824 px du
  canevas 1024, comme les autres applications du Dock (marge de 100 px du gabarit macOS).
- Linux : ``packaging/icons/hicolor/<taille>x<taille>/apps/azimut.png`` pour les treize
  crans du thème freedesktop (16, 22, 24, 32, 36, 48, 64, 72, 96, 128, 192, 256, 512 px),
  pour que le menu, le dock et les bureaux HiDPI prennent le cran exact. Si un logo
  vectoriel ``azimut/resources/azimut.svg`` existe, il est aussi installé dans
  ``hicolor/scalable/apps/azimut.svg`` ; tous les paquets le reprennent tels quels.

Les listes de tailles sont partagées avec l'icône de fenêtre (``azimut/core/icon_sizes.py``).

L'icône source est ``azimut/resources/azimut.png`` (1024×1024, fond transparent) ; à défaut,
``packaging/azimut.png`` sert de source. Elle est copiée dans packaging/ puis convertie.
Sans aucune source, une icône de substitution (boussole) est dessinée : de quoi publier
sans attendre un vrai logo.

Usage :
    python packaging/make_icons.py
    python packaging/make_icons.py --check          # vérifie sans rien écrire
    python packaging/make_icons.py --source logo.png --out build/icons
Nécessite Pillow (déjà une dépendance d'Azimut).
"""
from __future__ import annotations

import argparse
import io
import math
import shutil
import struct
import sys
from pathlib import Path

from PIL import Image, ImageDraw

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
sys.path.insert(0, str(ROOT))

from azimut.core.icon_sizes import (  # noqa: E402 — ROOT doit être dans sys.path avant l'import
    LINUX_HICOLOR_SIZES,
    MACOS_ICNS_SLOTS,
    WINDOWS_SHELL_SIZES,
)

RUNTIME_ICON = ROOT / "azimut" / "resources" / "azimut.png"
VECTOR_ICON = ROOT / "azimut" / "resources" / "azimut.svg"
SIZE = 1024

# Gabarit Apple : 824 × 824 de dessin dans un canevas de 1024 (100 px de marge).
MACOS_CANVAS = 1024
MACOS_CONTENT = 824

PNG_MAGIC = b"\x89PNG\r\n\x1a\n"
ARGB_MAGIC = b"ARGB"
# Blocs informatifs qu'un outil Apple peut ajouter : ils ne sont pas des dessins.
ICNS_METADATA_KINDS = frozenset({"info", "TOC ", "name"})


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


def _rle_encode(channel: bytes) -> bytes:
    """Compression PackBits d'Apple (blocs ICNS), sur un canal de 8 bits.

    Contrôle < 0x80 : ``contrôle + 1`` octets littéraux. Contrôle ≥ 0x80 : l'octet
    suivant répété ``contrôle - 0x80 + 3`` fois (3 à 130). C'est la variante utilisée
    par ``ic04``/``ic05``, et non le PackBits signé de TIFF.
    """
    out = bytearray()
    i = 0
    length = len(channel)
    while i < length:
        run = 1
        while run < 130 and i + run < length and channel[i + run] == channel[i]:
            run += 1
        if run >= 3:
            out.append(0x80 + run - 3)
            out.append(channel[i])
            i += run
            continue
        start = i
        while i < length and i - start < 128:
            ahead = 1
            while ahead < 3 and i + ahead < length and channel[i + ahead] == channel[i]:
                ahead += 1
            if ahead >= 3:
                break
            i += 1
        out.append(i - start - 1)
        out += channel[start:i]
    return bytes(out)


def _argb_payload(image: Image.Image) -> bytes:
    """Bloc ARGB d'Apple : magie « ARGB », puis A, R, G, B, chaque canal compressé.

    Les couleurs restent droites (non prémultipliées par l'alpha), comme le fait
    ``iconutil`` : c'est la convention que macOS utilise pour composer l'icône.
    """
    rgba = image.convert("RGBA").tobytes()
    return ARGB_MAGIC + b"".join(_rle_encode(rgba[offset::4]) for offset in (3, 0, 1, 2))


def _write_icns(path: Path, base: Image.Image) -> None:
    """Écrit la disposition ICNS d'Apple : ARGB pour 16/32 px, PNG au-delà."""
    entries = bytearray()
    for kind, size, encoding in MACOS_ICNS_SLOTS:
        image = _macos_icon(base, size)
        payload = _argb_payload(image) if encoding == "argb" else _png_bytes(image)
        # « ic10 » vaut 1024 px : un entier 32 bits suffit pour tous les blocs.
        entries += kind.encode("ascii") + struct.pack(">I", len(payload) + 8) + payload
    path.write_bytes(b"icns" + struct.pack(">I", len(entries) + 8) + bytes(entries))


def _write_ico(path: Path, base: Image.Image) -> None:
    base.save(path, format="ICO", sizes=[(size, size) for size in WINDOWS_SHELL_SIZES])


def _write_linux_icons(out_dir: Path, base: Image.Image, vector: Path | None = None) -> list[Path]:
    """Arborescence hicolor prête à copier dans /usr/share/icons (+ SVG si fourni)."""
    written: list[Path] = []
    for size in LINUX_HICOLOR_SIZES:
        folder = out_dir / "icons" / "hicolor" / f"{size}x{size}" / "apps"
        folder.mkdir(parents=True, exist_ok=True)
        path = folder / "azimut.png"
        base.resize((size, size), Image.Resampling.LANCZOS).save(path, format="PNG", optimize=True)
        written.append(path)

    scalable = out_dir / "icons" / "hicolor" / "scalable" / "apps" / "azimut.svg"
    if vector is not None:
        scalable.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(vector, scalable)
        written.append(scalable)
    elif scalable.exists():
        # Le logo vectoriel a été retiré : ne laisse pas un ancien SVG dans le paquet.
        scalable.unlink()
    return written


def build_icons(source: Path | None = None, out_dir: Path = HERE,
                vector: Path | None = None) -> list[Path]:
    """Génère le PNG de référence puis les icônes de chaque OS ; renvoie les fichiers écrits.

    ``vector`` remplace le SVG installé dans hicolor/scalable ; par défaut, c'est
    ``azimut/resources/azimut.svg`` s'il existe. Le SVG n'est pas rastérisé : il sert
    seulement aux bureaux qui préfèrent un dessin vectoriel.
    """
    Image.init()                                      # charge les greffons ICO/ICNS
    out_dir = Path(out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    base, origin = _load_source(source, out_dir)
    if vector is None and VECTOR_ICON.is_file():
        vector = VECTOR_ICON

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
    written = [png, ico, icns]
    written += _write_linux_icons(out_dir, base, vector)
    return written


def _png_size(payload: bytes) -> tuple[int, int] | None:
    """Dimensions déclarées par un PNG, None si ce n'est pas un PNG."""
    if len(payload) < 24 or not payload.startswith(PNG_MAGIC):
        return None
    return struct.unpack(">II", payload[16:24])


def _icns_entries(data: bytes) -> dict[str, bytes]:
    """Blocs d'un fichier ICNS : identifiant → charge utile brute (PNG ou ARGB)."""
    if data[:4] != b"icns" or len(data) < 8:
        raise ValueError("en-tête ICNS absent")
    if struct.unpack(">I", data[4:8])[0] != len(data):
        raise ValueError("taille déclarée différente de la taille du fichier")
    entries: dict[str, bytes] = {}
    offset = 8
    while offset < len(data):
        if offset + 8 > len(data):
            raise ValueError("bloc ICNS tronqué")
        kind = data[offset:offset + 4].decode("ascii", "replace")
        length = struct.unpack(">I", data[offset + 4:offset + 8])[0]
        if length < 8 or offset + length > len(data):
            raise ValueError(f"bloc ICNS invalide : {kind}")
        entries[kind] = data[offset + 8:offset + length]
        offset += length
    return entries


def _argb_is_valid(payload: bytes, size: int) -> bool:
    """Vrai si les quatre canaux A, R, G, B se décodent en exactement size × size octets."""
    if not payload.startswith(ARGB_MAGIC):
        return False
    expected = size * size
    offset = 4
    for _channel in range(4):
        decoded = 0
        while decoded < expected:
            if offset >= len(payload):
                return False
            control = payload[offset]
            offset += 1
            if control < 0x80:
                count = control + 1
                if offset + count > len(payload):
                    return False
                offset += count
            else:
                count = control - 0x80 + 3
                if offset >= len(payload):
                    return False
                offset += 1
            decoded += count
        if decoded != expected:
            return False
    return offset == len(payload)


def verify_icons(out_dir: Path | str = HERE) -> list[str]:
    """Liste les variantes manquantes ou abîmées ; une liste vide veut dire « complet ».

    Relit chaque fichier produit et contrôle aussi la structure et l'encodage de chaque
    emplacement ICNS (PNG pour ic07…ic14, quatre plans ARGB valides pour ic04/ic05) :
    un fichier présent mais mal encodé est signalé.
    """
    out_dir = Path(out_dir)
    problems: list[str] = []

    png = out_dir / "azimut.png"
    try:
        with Image.open(png) as image:
            if image.size != (SIZE, SIZE):
                problems.append(f"{png.name} : PNG de référence {SIZE}×{SIZE} attendu")
    except (OSError, ValueError):
        problems.append(f"{png.name} : PNG de référence {SIZE}×{SIZE} manquant ou invalide")

    ico = out_dir / "azimut.ico"
    try:
        with Image.open(ico) as image:
            present = {width for width, _height in image.ico.sizes()}
            for size in WINDOWS_SHELL_SIZES:
                if size not in present:
                    problems.append(f"{ico.name} : cran {size}×{size} absent")
                    continue
                if image.ico.getimage((size, size)).size != (size, size):
                    problems.append(f"{ico.name} : cran {size}×{size} illisible")
    except (OSError, ValueError, AttributeError) as exc:
        problems.append(f"{ico.name} : fichier ICO illisible ({exc})")

    icns = out_dir / "azimut.icns"
    try:
        entries = _icns_entries(icns.read_bytes())
    except (OSError, ValueError, struct.error) as exc:
        problems.append(f"{icns.name} : fichier ICNS illisible ({exc})")
    else:
        for kind, size, encoding in MACOS_ICNS_SLOTS:
            payload = entries.get(kind)
            if payload is None:
                problems.append(f"{icns.name} : emplacement {kind} ({size} px) absent")
            elif encoding == "argb" and not _argb_is_valid(payload, size):
                problems.append(f"{icns.name} : emplacement {kind} ARGB invalide "
                                f"(attendu {size}×{size} en quatre canaux)")
            elif encoding == "png" and _png_size(payload) != (size, size):
                problems.append(f"{icns.name} : emplacement {kind} PNG "
                                f"{size}×{size} absent ou invalide")
        expected = {kind for kind, _size, _encoding in MACOS_ICNS_SLOTS} | ICNS_METADATA_KINDS
        for kind in entries.keys() - expected:
            problems.append(f"{icns.name} : emplacement inconnu {kind}")

    for size in LINUX_HICOLOR_SIZES:
        icon = out_dir / "icons" / "hicolor" / f"{size}x{size}" / "apps" / "azimut.png"
        try:
            with Image.open(icon) as image:
                if image.size != (size, size):
                    problems.append(f"{icon.parent.parent.name} : PNG {size}×{size} invalide")
        except (OSError, ValueError):
            problems.append(f"{icon.parent.parent.name} : PNG {size}×{size} manquant ou invalide")

    scalable = out_dir / "icons" / "hicolor" / "scalable" / "apps" / "azimut.svg"
    if scalable.exists():
        try:
            text = scalable.read_text(encoding="utf-8", errors="replace")
        except OSError as exc:
            problems.append(f"{scalable.name} : lecture impossible ({exc})")
        else:
            if "<svg" not in text:
                problems.append(f"{scalable.name} : SVG invalide")
    if out_dir.resolve() == HERE.resolve():
        # Dans l'arbre de packaging, le SVG doit suivre exactement la source vectorielle.
        if VECTOR_ICON.is_file():
            if not scalable.is_file():
                problems.append(f"{scalable.name} : source vectorielle présente mais SVG non installé")
            elif scalable.read_bytes() != VECTOR_ICON.read_bytes():
                problems.append(f"{scalable.name} : différent de {VECTOR_ICON.name} (à régénérer)")
        elif scalable.exists():
            problems.append(f"{scalable.name} : SVG présent sans azimut/resources/azimut.svg")
    return problems


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Génère ou vérifie les icônes d'Azimut.")
    parser.add_argument("--check", action="store_true",
                        help="vérifie les icônes existantes sans les régénérer")
    parser.add_argument("--source", type=Path, default=None,
                        help="logo PNG source (défaut : azimut/resources/azimut.png)")
    parser.add_argument("--out", type=Path, default=HERE,
                        help="dossier de sortie (défaut : packaging/)")
    args = parser.parse_args(argv)

    if not args.check:
        build_icons(source=args.source, out_dir=args.out)
    problems = verify_icons(args.out)
    if problems:
        print("Icônes incomplètes :", file=sys.stderr)
        for problem in problems:
            print(f"  - {problem}", file=sys.stderr)
        return 1

    print(f"Windows : azimut.ico ({len(WINDOWS_SHELL_SIZES)} crans : "
          f"{', '.join(str(n) for n in WINDOWS_SHELL_SIZES)} px)")
    print(f"macOS   : azimut.icns ({len(MACOS_ICNS_SLOTS)} emplacements : ARGB 16/32 px, "
          f"PNG 128 → 1024 px et crans 2×, marge {(MACOS_CANVAS - MACOS_CONTENT) // 2} px)")
    print(f"Linux   : icons/hicolor ({len(LINUX_HICOLOR_SIZES)} crans : "
          f"{', '.join(str(n) for n in LINUX_HICOLOR_SIZES)} px)")
    vector = args.out / "icons" / "hicolor" / "scalable" / "apps" / "azimut.svg"
    print(f"Linux   : {'scalable/apps/azimut.svg fourni' if vector.exists() else 'pas de source vectorielle (scalable absent)'}")
    print(f"Jeu d'icônes complet dans {args.out}.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
