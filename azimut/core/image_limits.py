"""Borne commune du nombre de pixels décodés (anti « decompression bomb »).

Partagée par Convert (Pillow, RAW) et les aperçus de l'interface (Pillow et Qt) :
une image piégée ne doit jamais faire allouer une matrice de pixels démesurée.
"""
from __future__ import annotations

MAX_IMAGE_PIXELS = 100_000_000


def pixels_exceed(width: object, height: object, limit: int = MAX_IMAGE_PIXELS) -> bool:
    """Vrai si ``width * height`` dépasse ``limit`` ; dimensions invalides ignorées."""
    try:
        w, h = int(width), int(height)  # type: ignore[arg-type]
    except (TypeError, ValueError, OverflowError):
        return False
    return w > 0 and h > 0 and w * h > limit
