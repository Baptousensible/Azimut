"""dHash partagé par Dedup et Scope (Pillow, sans Qt).

Le dHash est une empreinte perceptuelle de 64 bits : deux encodages de la même
image (JPEG, AVIF, WebP…) donnent des empreintes proches, alors qu'un recadrage
ou une autre photo donnent des empreintes éloignées. Il ne remplace pas
l'empreinte exacte : il sert uniquement à reconnaître une image réencodée.
"""
from __future__ import annotations

from collections.abc import Sequence
from pathlib import Path
from typing import Any, BinaryIO

from azimut.core import native

# Plafond par défaut des images décodées pour une empreinte visuelle (dHash et dimensions).
# Au-delà, seule l'empreinte exacte fait foi ; cela évite qu'une image piégée ou géante
# ne fasse exploser la mémoire de l'application.
MAX_VISUAL_PIXELS = 100_000_000
_NATIVE_MAX_PIXELS = MAX_VISUAL_PIXELS


def oriented_size(im: Any) -> tuple[int, int]:
    """Dimensions d'une image Pillow, orientation EXIF appliquée.

    Pillow applique déjà l'orientation des TIFF au chargement (``im.size`` est la taille
    affichée) : ne pas la retourner une seconde fois. Pour les autres formats, l'orientation
    EXIF est appliquée ici.
    """
    width, height = im.size
    if getattr(im, "format", None) == "TIFF":
        return (width, height)
    try:
        orientation = im.getexif().get(0x0112, 1)
    except Exception:  # noqa: BLE001
        orientation = 1
    return (height, width) if orientation in (5, 6, 7, 8) else (width, height)


def read_dimensions(path: Path | str) -> tuple[int, int]:
    """Dimensions d'une image, orientation EXIF appliquée.

    L'en-tête est lu en Rust quand le format est simple (JPEG, PNG, GIF, BMP, WebP,
    TIFF) ; Pillow reste le repli pour les autres formats et les cas douteux.
    """
    probe = native.image_probe(path)
    if probe is not None:
        width, height, orientation, _multiframe = probe
        if width > 0 and height > 0 and width * height <= _NATIVE_MAX_PIXELS:
            return (height, width) if orientation in (5, 6, 7, 8) else (width, height)
    from PIL import Image

    with Image.open(path) as im:
        return oriented_size(im)


def native_dimensions_many(paths: Sequence[Path | str], *,
                           workers: int = 0, cancel: Any = None
                           ) -> list[tuple[int, int] | None] | None:
    """Dimensions d'un lot d'images par la sonde Rust ; None si le lot natif manque.

    Chaque case vaut ``(largeur, hauteur)`` avec l'orientation EXIF appliquée, ou None
    pour laisser ``read_dimensions`` (Pillow) trancher fichier par fichier. Une image
    au-dessus de la limite de pixels reste aussi au repli, comme pour la sonde unitaire.
    ``cancel`` interrompt le lot entre deux paquets de fichiers et lève
    ``native.BatchCancelled``.
    """
    probes = native.image_probe_many(paths, workers=workers, cancel=cancel)
    if probes is None:
        return None
    dimensions: list[tuple[int, int] | None] = []
    for probe in probes:
        if probe is None:
            dimensions.append(None)
            continue
        width, height, orientation, _multiframe = probe
        if width <= 0 or height <= 0 or width * height > _NATIVE_MAX_PIXELS:
            dimensions.append(None)
            continue
        dimensions.append((height, width) if orientation in (5, 6, 7, 8) else (width, height))
    return dimensions


def dhash_file(path: Path | str | BinaryIO,
               *, max_pixels: int | None = MAX_VISUAL_PIXELS) -> tuple[int, int, int]:
    """(dHash 64 bits, largeur, hauteur). Niveaux de gris, 9×8 LANCZOS, bit = gauche > droite.

    ``path`` peut être un chemin ou un fichier binaire déjà ouvert (Scope ouvre le
    sien avec O_NOFOLLOW). ``max_pixels`` plafonne la taille réellement décodée
    (après le décodage réduit ``draft`` des JPEG) : au-delà, l'image est refusée
    avant d'occuper la mémoire. Le plafond par défaut est ``MAX_VISUAL_PIXELS`` ;
    ``None`` le désactive explicitement.
    """
    from PIL import Image, ImageOps

    resample = getattr(Image, "Resampling", Image).LANCZOS
    with Image.open(path) as im:
        width, height = oriented_size(im)
        if im.format == "JPEG":
            im.draft("L", (128, 128))
        if max_pixels is not None:
            decoded_width, decoded_height = im.size
            if (decoded_width <= 0 or decoded_height <= 0
                    or decoded_width * decoded_height > max_pixels):
                raise ValueError(
                    f"image trop grande pour l'empreinte visuelle "
                    f"({decoded_width}×{decoded_height} > {max_pixels} pixels)")
        small = ImageOps.exif_transpose(im).convert("L").resize((9, 8), resample)
    data = small.tobytes()
    bits = 0
    for row in range(8):
        base = row * 9
        for col in range(8):
            bits = (bits << 1) | (1 if data[base + col] > data[base + col + 1] else 0)
    return bits, width, height
