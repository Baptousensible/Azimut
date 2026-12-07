"""dHash partagé par Dedup et Scope (Pillow, sans Qt).

Le dHash est une empreinte perceptuelle de 64 bits : deux encodages de la même
image (JPEG, AVIF, WebP…) donnent des empreintes proches, alors qu'un recadrage
ou une autre photo donnent des empreintes éloignées. Il ne remplace pas
l'empreinte exacte : il sert uniquement à reconnaître une image réencodée.
"""
from __future__ import annotations

from pathlib import Path
from typing import Any


def oriented_size(im: Any) -> tuple[int, int]:
    """Dimensions d'une image Pillow, orientation EXIF appliquée."""
    width, height = im.size
    try:
        orientation = im.getexif().get(0x0112, 1)
    except Exception:  # noqa: BLE001
        orientation = 1
    return (height, width) if orientation in (5, 6, 7, 8) else (width, height)


def read_dimensions(path: Path | str) -> tuple[int, int]:
    """Dimensions d'une image, orientation EXIF appliquée."""
    from PIL import Image

    with Image.open(path) as im:
        return oriented_size(im)


def dhash_file(path: Path | str) -> tuple[int, int, int]:
    """(dHash 64 bits, largeur, hauteur). Niveaux de gris, 9×8 LANCZOS, bit = gauche > droite."""
    from PIL import Image, ImageOps

    resample = getattr(Image, "Resampling", Image).LANCZOS
    with Image.open(path) as im:
        width, height = oriented_size(im)
        if im.format == "JPEG":
            im.draft("L", (128, 128))
        small = ImageOps.exif_transpose(im).convert("L").resize((9, 8), resample)
    data = small.tobytes()
    bits = 0
    for row in range(8):
        base = row * 9
        for col in range(8):
            bits = (bits << 1) | (1 if data[base + col] > data[base + col + 1] else 0)
    return bits, width, height
