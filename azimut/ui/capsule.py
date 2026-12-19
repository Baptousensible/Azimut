"""Géométrie commune de la capsule glissante (barres segmentées, onglets, boutons)."""
from __future__ import annotations

import math

from PySide6.QtCore import QRectF


def lerp_rect(start: QRectF, end: QRectF, progress: float) -> QRectF:
    """Interpole un rectangle entre ``start`` et ``end`` ; ``progress`` peut dépasser 1 (ressort)."""
    return QRectF(
        start.x() + (end.x() - start.x()) * progress,
        start.y() + (end.y() - start.y()) * progress,
        start.width() + (end.width() - start.width()) * progress,
        start.height() + (end.height() - start.height()) * progress,
    )


def stretch_capsule(rect: QRectF, progress: float, *, max_stretch: float = 9.0,
                    ratio: float = 0.10, vertical: float = 0.0) -> QRectF:
    """Étire la capsule au milieu du trajet ; ``vertical`` l'épaissit légèrement."""
    stretch = math.sin(math.pi * progress) * min(max_stretch, rect.width() * ratio)
    return rect.adjusted(-stretch / 2.0, vertical, stretch / 2.0, -vertical)
