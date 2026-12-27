"""Aperçu en direct des réglages d'apparence.

Le widget peint une petite fenêtre avec le thème, la taille du texte, le jeu
d'icônes et le marquage de ligne choisis. Il ne change aucun réglage : les
préférences restent appliquées par « Enregistrer ».
"""
from __future__ import annotations

from PySide6.QtCore import QEvent, QPointF, QRectF, QSize, Qt
from PySide6.QtGui import QColor, QFont, QGuiApplication, QPainter, QPen
from PySide6.QtWidgets import QSizePolicy, QWidget

from azimut.core.logs import get_logger
from azimut.ui import icons
from azimut.ui import neumorphism as neu
from azimut.ui.motion import mix_hex
from azimut.ui.theme import (ThemeManager, connect_weak, normalize_kit, normalize_style,
                             palette, point_size_floor, scaled)

log = get_logger(__name__)


class AppearancePreview(QWidget):
    """Mini fenêtre peinte avec les choix en cours, avant leur enregistrement."""

    BASE_HEIGHT = 190

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        manager = ThemeManager.instance()
        self._appearance = manager.appearance()
        self._zoom = manager.zoom()
        self._icon_theme = manager.icon_theme()
        self._selection_style = manager.selection_style()
        self._high_contrast = manager.high_contrast()
        self._kit = normalize_kit(manager.kit())
        self._style = normalize_style(manager.style())
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        self._refresh_metrics()
        connect_weak(manager.changed, self, self._on_manager_changed)
        connect_weak(manager.accessibility_changed, self, self._on_manager_changed)
        try:                       # le bureau peut changer avant l'application du choix « Système »
            QGuiApplication.styleHints().colorSchemeChanged.connect(self._on_system_scheme)
        except (AttributeError, RuntimeError) as exc:
            log.debug("Signal colorSchemeChanged indisponible : %s", exc)
        self.setAccessibleName(self.tr("Aperçu en direct des réglages d'apparence"))

    # ── API ──────────────────────────────────────────────────────────────────
    def state(self) -> tuple[str, float, str, str, bool]:
        """Choix affichés : apparence, zoom, icônes, sélection, contraste élevé."""
        return (self._appearance, self._zoom, self._icon_theme,
                self._selection_style, self._high_contrast)

    def kit(self) -> str:
        """Kit de couleurs montré par l'aperçu (séparé de ``state`` pour compatibilité)."""
        return self._kit

    def style(self) -> str:
        """Style d'interface montré par l'aperçu (« basic » ou « neumorphism »)."""
        return self._style

    def set_state(self, appearance: str, zoom: float, icon_theme: str,
                  selection_style: str, high_contrast: bool = False,
                  kit: str | None = None, style: str | None = None) -> None:
        """Montre ces choix sans les appliquer à l'application.

        ``kit`` et ``style`` valent le choix courant quand ils sont omis : les appelants
        historiques à quatre, cinq ou six arguments continuent de fonctionner sans changement.
        """
        resolved_kit = self._kit if kit is None else normalize_kit(kit)
        resolved_style = self._style if style is None else normalize_style(style)
        state = (str(appearance), float(zoom), str(icon_theme),
                 str(selection_style), bool(high_contrast))
        if state == self.state() and resolved_kit == self._kit and resolved_style == self._style:
            return
        (self._appearance, self._zoom, self._icon_theme,
         self._selection_style, self._high_contrast) = state
        self._kit = resolved_kit
        self._style = resolved_style
        self._refresh_metrics()

    # ── Mesures et peinture ──────────────────────────────────────────────────
    def _on_manager_changed(self, *_args: object) -> None:
        self._refresh_metrics()

    def _on_system_scheme(self, _scheme: object = None) -> None:
        """Rafraîchit un aperçu « Système » même si le thème appliqué est explicite."""
        if self._appearance == "system":
            self.update()

    def _factor(self) -> float:
        """Rapport exact entre le zoom choisi et celui déjà appliqué à la fenêtre."""
        current = max(0.01, ThemeManager.instance().zoom())
        return max(0.01, self._zoom / current)

    def _u(self, value: float) -> float:
        """Pixel de la maquette, à l'échelle du zoom choisi."""
        return scaled(value) * self._factor()

    def _refresh_metrics(self) -> None:
        self.setFixedHeight(max(120, round(self._u(self.BASE_HEIGHT))))
        self.updateGeometry()
        self.update()

    def changeEvent(self, event) -> None:  # noqa: N802 - API Qt
        super().changeEvent(event)
        if event.type() == QEvent.Type.LayoutDirectionChange:
            self.update()

    def sizeHint(self) -> QSize:  # noqa: N802 - API Qt
        return QSize(round(self._u(420)), self.height())

    def minimumSizeHint(self) -> QSize:  # noqa: N802 - API Qt
        return QSize(round(self._u(300)), self.height())

    def paintEvent(self, event) -> None:  # noqa: N802 - API Qt
        del event
        manager = ThemeManager.instance()
        theme = manager.resolved_theme(self._appearance)
        colors = palette(theme, self._high_contrast, kit=self._kit)
        u = self._u
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        painter.setRenderHint(QPainter.RenderHint.TextAntialiasing)

        pending_neu = self._style == "neumorphism"
        tok = neu.tokens_for(theme, self._kit, self._high_contrast) if pending_neu else None
        frame = QRectF(self.rect()).adjusted(u(0.5), u(0.5), -u(0.5), -u(0.5))
        if pending_neu:
            painter.setPen(Qt.PenStyle.NoPen)
            painter.setBrush(QColor(tok["neu_base"]))
            painter.drawRoundedRect(frame, u(10), u(10))
            painter.setBrush(Qt.BrushStyle.NoBrush)
            painter.setPen(neu.edge_pen(tok, frame.topLeft(), frame.bottomRight(), max(1.0, u(1))))
            painter.drawRoundedRect(frame, u(10), u(10))
        else:
            painter.setBrush(QColor(colors["bg"]))
            painter.setPen(QPen(QColor(colors["border"]), max(1.0, u(1))))
            painter.drawRoundedRect(frame, u(10), u(10))

        rtl = self.layoutDirection() == Qt.LayoutDirection.RightToLeft
        total_width = float(self.width())

        def mirror_rect(rect: QRectF) -> QRectF:
            return QRectF(total_width - rect.right(), rect.top(), rect.width(), rect.height())

        margin = u(12)
        bar = QRectF(frame.left() + margin, frame.top() + margin,
                     frame.width() - 2 * margin, u(28))
        painter.setPen(Qt.PenStyle.NoPen)
        if pending_neu:
            neu.paint_raised(painter, bar, u(5), t=tok, band=min(u(2.4), bar.height() * 0.22))
        else:
            painter.setBrush(QColor(colors["surface_sunken"]))
            painter.drawRoundedRect(bar, u(5), u(5))
        for index, color_name in enumerate(("primary", "success", "border")):
            dot = u(5)
            painter.setBrush(QColor(colors[color_name]))
            dot_x = bar.left() + u(10) + index * u(12)
            if rtl:
                dot_x = total_width - dot_x
            painter.drawEllipse(QPointF(dot_x, bar.center().y()), dot / 2, dot / 2)

        base = manager.base_point_size()
        title_font = QFont(self.font())
        title_font.setPointSizeF(max(point_size_floor(base), base * self._zoom))
        title_font.setBold(True)
        painter.setFont(title_font)
        painter.setPen(QColor(colors["text"]))
        title_rect = QRectF(bar.left() + u(48), bar.top(), bar.width() - u(56), bar.height())
        if rtl:
            title_rect = mirror_rect(title_rect)
        title_align = Qt.AlignmentFlag.AlignRight if rtl else Qt.AlignmentFlag.AlignLeft
        painter.drawText(title_rect,
                         int(title_align | Qt.AlignmentFlag.AlignVCenter | Qt.AlignmentFlag.AlignAbsolute),
                         "Azimut")

        body = QRectF(frame.left() + margin, bar.bottom() + u(8),
                      frame.width() - 2 * margin, frame.bottom() - bar.bottom() - u(20))
        if pending_neu:
            neu.paint_raised(painter, body, u(6), t=tok, band=min(u(3.0), body.height() * 0.10))
        else:
            painter.setPen(QPen(QColor(colors["border"]), max(1.0, u(1))))
            painter.setBrush(QColor(colors["surface"]))
            painter.drawRoundedRect(body, u(6), u(6))

        # Colonne des icônes : le jeu choisi est rendu sans changer l'application.
        icon_side = max(12, round(u(18)))
        left = body.left() + u(12)
        y = body.top() + u(11)
        muted = QColor(colors["muted"])
        accent = QColor(colors["accent"])
        for name in ("folder", "gallery"):
            pixmap = icons.preview_pixmap(name, icon_side, accent, self._icon_theme)
            if not pixmap.isNull():
                icon_x = total_width - left - icon_side if rtl else left
                painter.drawPixmap(QPointF(icon_x, y + (u(20) - icon_side) / 2), pixmap)
            painter.setPen(Qt.PenStyle.NoPen)
            painter.setBrush(muted)
            label_rect = QRectF(left + u(26), y + u(8), u(58), u(5))
            if rtl:
                label_rect = mirror_rect(label_rect)
            painter.drawRoundedRect(label_rect, u(2), u(2))
            y += u(27)

        # Liste : trois lignes, la deuxième sélectionnée avec le marquage choisi.
        list_rect = QRectF(body.left() + body.width() * 0.42, body.top() + u(10),
                           body.width() * 0.52, body.height() - u(20))
        if rtl:
            list_rect = mirror_rect(list_rect)
        row_height = list_rect.height() / 3
        for index in range(3):
            row = QRectF(list_rect.left(), list_rect.top() + index * row_height,
                         list_rect.width(), row_height)
            if index == 1:
                if pending_neu:
                    neu.paint_raised(
                        painter, row.adjusted(u(1), u(2), -u(1), -u(2)), u(3), t=tok,
                        band=min(u(2.0), row.height() * 0.16),
                        colors=(mix_hex(tok["neu_top"], colors["focus"], 0.06),
                                tok["neu_base"],
                                mix_hex(tok["neu_bottom"], colors["focus"], 0.14)))
                else:
                    painter.setPen(Qt.PenStyle.NoPen)
                    painter.setBrush(QColor(colors["surface_alt"]))
                    painter.drawRoundedRect(row.adjusted(u(1), u(2), -u(1), -u(2)),
                                            u(3), u(3))
            painter.setPen(Qt.PenStyle.NoPen)
            painter.setBrush(QColor(colors["text"] if index == 1 else colors["muted"]))
            line_width = row.width() * 0.42
            line_x = row.right() - u(9) - line_width if rtl else row.left() + u(9)
            painter.drawRoundedRect(
                QRectF(line_x, row.center().y() - u(2), line_width, u(4)), u(2), u(2))

        selected = QRectF(list_rect.left(), list_rect.top() + row_height,
                          list_rect.width(), row_height)
        if self._selection_style == "outline":
            painter.setBrush(Qt.BrushStyle.NoBrush)
            painter.setPen(QPen(accent, max(1.0, u(1))))
            painter.drawRoundedRect(selected.adjusted(u(0.5), u(0.5), -u(0.5), -u(0.5)),
                                    u(3), u(3))
        else:
            painter.setPen(Qt.PenStyle.NoPen)
            painter.setBrush(accent)
            bar_width = max(2.0, u(3))
            bar_x = selected.right() - bar_width if rtl else selected.left()
            painter.fillRect(QRectF(bar_x, selected.top(), bar_width,
                                    selected.height()), accent)
        painter.end()
