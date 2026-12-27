"""Peinture commune des notifications : encre, halo, ombre et reflet de capsule."""
from __future__ import annotations

from PySide6.QtCore import QRectF, Qt
from PySide6.QtGui import QBrush, QColor, QLinearGradient, QPainter, QPainterPath, QPen

from azimut.ui import neumorphism as neu
from azimut.ui.motion import gradient_glow, rounded_path, soft_rrect
from azimut.ui.theme import accent_ink

INLINE_MIN_WIDTH = 120.0


def _ink(alpha: int = 255) -> QColor:
    """Couleur de l'encre sur accent (blanche pour Azimut, calculée pour les kits)."""
    color = QColor(accent_ink())
    color.setAlpha(alpha)
    return color


def paint_pill(painter: QPainter, rect: QRectF, radius: float, start: QColor, end: QColor, *,
               gradient: QLinearGradient | None = None, shine_alpha: int = 58,
               sweep: tuple[float, float] | None = None,
               halo: tuple[float, float] | None = None,
               shadow: tuple[int, float, float] | None = None,
               border_alpha: int = 95) -> QPainterPath:
    """Peint une capsule arrondie et renvoie son chemin (pour le texte et les reflets).

    ``halo`` vaut (force, flou), ``shadow`` (alpha, flou, décalage vertical), ``sweep``
    (abscisse, largeur) pour le reflet qui traverse la capsule à l'ouverture.
    """
    if gradient is None:
        gradient = QLinearGradient(rect.topLeft(), rect.bottomRight())
        gradient.setColorAt(0.0, start)
        gradient.setColorAt(1.0, end)
    if halo is not None or shadow is not None:
        if neu.is_active():
            # Neuromorphism : double ombre douce (ombre bas-droite, lumière haut-gauche).
            neu.paint_shadows(painter, rect, radius,
                              strength=0.95 if halo is not None else 0.65)
        else:
            if halo is not None:
                gradient_glow(painter, rect.x(), rect.y(), rect.width(), rect.height(), radius,
                              start.name(), end.name(), halo[0], halo[1])
            if shadow is not None:
                soft_rrect(painter, rect.x(), rect.y(), rect.width(), rect.height(), radius,
                           QColor(0, 0, 0, shadow[0]), shadow[1], dy=shadow[2])
    pill = rounded_path(rect, radius)
    painter.fillPath(pill, QBrush(gradient))
    painter.save()
    painter.setClipPath(pill)
    shine = QLinearGradient(rect.topLeft(), rect.bottomLeft())
    shine.setColorAt(0.0, QColor(255, 255, 255, shine_alpha))
    shine.setColorAt(0.55, QColor(255, 255, 255, 0))
    painter.fillRect(rect, shine)
    if sweep is not None:
        sweep_x, band = sweep
        band_gradient = QLinearGradient(sweep_x, rect.top(), sweep_x + band, rect.bottom())
        band_gradient.setColorAt(0.0, QColor(255, 255, 255, 0))
        band_gradient.setColorAt(0.5, QColor(255, 255, 255, 52))
        band_gradient.setColorAt(1.0, QColor(255, 255, 255, 0))
        painter.fillRect(rect, band_gradient)
    painter.restore()
    painter.setBrush(Qt.BrushStyle.NoBrush)
    painter.setPen(QPen(_ink(border_alpha), 1.0))
    painter.drawPath(pill)
    return pill
