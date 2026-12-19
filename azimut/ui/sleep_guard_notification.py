"""Pastille de veille : icône ronde dépliable en capsule de progression."""
from __future__ import annotations

from PySide6.QtCore import QEasingCurve, QEvent, QPoint, QPointF, QRect, QRectF, Qt, QTimer, QVariantAnimation
from PySide6.QtGui import QColor, QFont, QFontMetrics, QPainter
from PySide6.QtWidgets import QWidget
from azimut.ui import icons
from azimut.ui.motion import clamp01, seg
from azimut.ui.theme import ThemeManager, accent_ink, connect_theme, token
from azimut.ui.notification_paint import INLINE_MIN_WIDTH, _ink, paint_pill


class SleepGuardNotification(QWidget):
    """Pastille de veille : icône ronde, dépliable en capsule.

    Au démarrage d'un traitement, elle s'ouvre en capsule compacte dans la zone libre
    de l'en-tête, puis se replie en un disque d'accent avec le croissant, juste à
    gauche de « Outils ». Un clic la déplie à nouveau. Le croissant reste posé à même
    la capsule, sans halo ni fond arrondi derrière lui. Elle est volontairement
    indépendante de :class:`PersistentNotification` : la carte personnelle attend un
    clic sur sa croix, alors que ce témoin doit rester discret tant que le garde-fou
    de veille est actif.
    """

    CARD_WIDTH = 360
    CARD_HEIGHT = 68
    INLINE_HEIGHT = 34
    INLINE_MAX_WIDTH = 380
    ICON = 34
    MARGIN = 18
    GAP = 8
    AUTO_COLLAPSE_MS = 3000
    ANIMATION_MS = 220
    ENTRY_MS = 600
    EXIT_MS = 680

    def __init__(self, parent: QWidget) -> None:
        super().__init__(parent)
        self.setObjectName("SleepGuardNotification")
        self.setAttribute(Qt.WidgetAttribute.WA_NoSystemBackground, True)
        self.setAutoFillBackground(False)
        self.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self._expanded = False
        self._progress = 0.0
        self._active = True
        self._hover = False
        self._entering = False
        self._inline = False
        self._exit = 0.0
        self._closing = False
        self._anchor: QWidget | None = None
        self._anchor_parent: QWidget | None = None
        self.auto_collapse_ms = self.AUTO_COLLAPSE_MS
        self._title = self.tr("Veille automatique suspendue")
        self._message = self.tr("Les traitements en cours empêchent la mise en veille.")
        self.setAccessibleName(self._title)
        self.setAccessibleDescription(self._message)
        self.setToolTip(f"{self._title}\n{self._message}")

        self._animation = QVariantAnimation(self)
        self._animation.setDuration(self.ANIMATION_MS)
        self._animation.setEasingCurve(QEasingCurve.Type.OutCubic)
        self._animation.valueChanged.connect(lambda value: self._set_progress(float(value)))
        self._animation.finished.connect(self._finish_entry)
        self._auto_timer = QTimer(self)
        self._auto_timer.setSingleShot(True)
        self._auto_timer.timeout.connect(self._auto_action)
        self._exit_animation = QVariantAnimation(self)
        self._exit_animation.setDuration(self.EXIT_MS)
        self._exit_animation.setStartValue(0.0)
        self._exit_animation.setEndValue(1.0)
        self._exit_animation.setEasingCurve(QEasingCurve.Type.Linear)
        self._exit_animation.valueChanged.connect(
            lambda value: self._set_exit(float(value)))
        self._exit_animation.finished.connect(self._finish_exit)

        parent.installEventFilter(self)
        connect_theme(self, self._restyle)
        connect_theme(self, self._restyle, "accessibility_changed")
        self._restyle()
        self.hide()

    # ── API ──────────────────────────────────────────────────────────────────
    def title(self) -> str:
        return self._title

    def message(self) -> str:
        return self._message

    def is_active(self) -> bool:
        return self._active

    def is_expanded(self) -> bool:
        return self._expanded

    def is_closing(self) -> bool:
        return self._closing

    def set_anchor(self, anchor: QWidget | None) -> None:
        """Ancre le témoin juste à gauche d'un widget (l'onglet « Outils »)."""
        if self._anchor is anchor:
            return
        if self._anchor is not None:
            self._anchor.removeEventFilter(self)
        if self._anchor_parent is not None:
            self._anchor_parent.removeEventFilter(self)
        self._anchor = anchor
        self._anchor_parent = anchor.parentWidget() if anchor is not None else None
        if anchor is not None:
            anchor.installEventFilter(self)
        if self._anchor_parent is not None:
            self._anchor_parent.installEventFilter(self)
        self._apply_geometry()

    def reposition(self) -> None:
        """Recale le témoin quand l'en-tête glisse ou change d'agencement."""
        self._apply_geometry()

    def show_active(self) -> None:
        """Affiche l'icône ronde seule ; un clic déplie la capsule de détail."""
        was_hidden = self.isHidden() or self._closing or not self._active
        self._exit_animation.stop()
        self._closing = False
        self._exit = 0.0
        self._active = True
        if was_hidden:
            self._auto_timer.stop()
            self._animation.stop()
            self._entering = False
            self._expanded = False
            self._set_progress(0.0)
        self.show()
        self.raise_()
        if was_hidden:
            # Elle se déplie d'abord pour annoncer le traitement, puis se replie.
            self.expand()
        elif self._expanded and not self._entering:
            self._auto_timer.start(max(1, int(self.auto_collapse_ms)))

    def show_inactive(self) -> None:
        """Le garde-fou est libéré : la capsule se referme puis disparaît."""
        self._auto_timer.stop()
        if self._closing:
            return
        if not self.isVisible():
            self._active = False
            return
        self._active = False
        self._animation.stop()
        self._exit = 0.0
        if ThemeManager.instance().reduce_motion():
            self.hide()
            return
        self._closing = True
        self._exit_animation.start()

    def expand(self) -> None:
        if not self._active:
            return
        self._expand()
        if not self._entering:
            self._auto_timer.start(max(1, int(self.auto_collapse_ms)))

    def collapse(self) -> None:
        if not self._active:
            return
        self._auto_timer.stop()
        self._expanded = False
        self._animate_to(0.0)

    # ── Animation et automatisme ─────────────────────────────────────────────
    def _expand(self) -> None:
        self._expanded = True
        self._animate_to(1.0)

    def _animate_to(self, target: float) -> None:
        self._animation.stop()
        opening = target > self._progress
        self._entering = opening
        if ThemeManager.instance().reduce_motion() or abs(target - self._progress) < 1e-6:
            self._entering = False
            self._set_progress(target)
            return
        if opening:
            # Même entrée que la capsule de fin de tâche : un ressort avec
            # dépassement, puis le contenu s'installe.
            self._animation.setDuration(self.ENTRY_MS)
            self._animation.setEasingCurve(QEasingCurve.Type.OutBack)
        else:
            self._animation.setDuration(self.ANIMATION_MS)
            self._animation.setEasingCurve(QEasingCurve.Type.OutCubic)
        self._animation.setStartValue(self._progress)
        self._animation.setEndValue(target)
        self._animation.start()

    def _set_progress(self, progress: float) -> None:
        # Le ressort d'ouverture dépasse brièvement sa cible ; la peinture borne
        # le contenu, pas la géométrie qui doit garder son rebond.
        self._progress = max(0.0, min(1.12, progress))
        self._apply_geometry()
        self.update()

    def _finish_entry(self) -> None:
        self._entering = False
        if self._active and self._expanded:
            self._auto_timer.start(max(1, int(self.auto_collapse_ms)))
        self.update()

    def _auto_action(self) -> None:
        if not self._active:
            return
        if self._expanded:
            self.collapse()

    def _set_exit(self, value: float) -> None:
        self._exit = clamp01(value)
        self.update()

    def _finish_exit(self) -> None:
        if not self._closing:
            return
        self._closing = False
        self._exit = 0.0
        self.hide()
        self.update()

    # ── Géométrie ────────────────────────────────────────────────────────────
    def _inline_rect(self, z: float) -> QRect | None:
        """Zone libre de l'en-tête, la même que les capsules de fin de tâche."""
        parent = self.parentWidget()
        anchor = self._anchor
        if parent is None or anchor is None or not anchor.isVisible():
            return None
        lane = getattr(parent.window(), "notification_lane", None)
        if not isinstance(lane, QWidget) or not lane.isVisible() or lane.width() <= 0:
            return None
        rect = QRect(lane.mapTo(parent, QPoint(0, 0)), lane.size())
        anchor_rect = anchor.rect().translated(anchor.mapTo(parent, QPoint(0, 0)))
        # Si l'ancre n'est pas dans l'en-tête, la capsule resterait trop loin :
        # on garde alors la carte flottante.
        if not (rect.top() - 8 <= anchor_rect.center().y() <= rect.bottom() + 8):
            return None
        if rect.width() < max(1, round(INLINE_MIN_WIDTH * z)):
            return None
        return rect

    def _inline_width(self, z: float, maximum: int) -> int:
        """Largeur ajustée au contenu, comme les notifications de fin de tâche."""
        title_font = QFont(self.font())
        title_font.setPixelSize(max(9, round(12.0 * z)))
        title_font.setWeight(QFont.Weight.DemiBold)
        metrics = QFontMetrics(title_font)
        padding = 52.0 * z
        desired = metrics.horizontalAdvance(self._title)
        if self._message:
            joined = f"{self._title} · {self._message}"
            if padding + metrics.horizontalAdvance(joined) <= maximum:
                desired = metrics.horizontalAdvance(joined)
        minimum = round(INLINE_MIN_WIDTH * z)
        return min(maximum, max(minimum, round(padding + desired)))

    def _apply_geometry(self) -> None:
        parent = self.parentWidget()
        if parent is None:
            return
        z = ThemeManager.instance().zoom()
        margin = max(8, round(self.MARGIN * z))
        icon = max(28, round(self.ICON * z))
        gap = max(4, round(self.GAP * z))
        anchor = self._anchor
        anchor_rect = None
        if anchor is not None and anchor.isVisible():
            candidate = anchor.rect().translated(anchor.mapTo(parent, QPoint(0, 0)))
            if candidate.left() - gap >= icon:
                anchor_rect = candidate

        lane_rect = self._inline_rect(z) if anchor_rect is not None else None
        inline = lane_rect is not None
        if lane_rect is not None:
            # La capsule s'ouvre vers la gauche depuis l'onglet, comme la
            # pastille : son bord droit reste à la même distance de « Outils ».
            maximum = min(round(self.INLINE_MAX_WIDTH * z),
                          lane_rect.width() - round(8 * z),
                          anchor_rect.left() - gap - lane_rect.left())
            expanded_w = self._inline_width(z, max(1, maximum))
            expanded_h = min(round(self.INLINE_HEIGHT * z),
                             max(round(18 * z), lane_rect.height() - round(4 * z)))
            expanded = QRect(anchor_rect.left() - gap - expanded_w,
                             lane_rect.center().y() - expanded_h // 2,
                             expanded_w, expanded_h)
        else:
            full_w = min(max(icon, round(self.CARD_WIDTH * z)),
                         max(icon, parent.width() - 2 * margin))
            full_h = max(icon, round(self.CARD_HEIGHT * z))
            if anchor_rect is not None:
                # Sur une fenêtre étroite, la carte se rétrécit plutôt que de déborder
                # à droite de l'onglet : elle reste toujours juste à sa gauche.
                full_w = min(full_w, max(icon, anchor_rect.left() - gap - margin))
                x = max(margin, anchor_rect.left() - gap - full_w)
                y = anchor_rect.center().y() - full_h // 2
                y = max(4, min(y, parent.height() - full_h - 4))
            else:
                top = margin
                header = getattr(parent.window(), "header_host", None)
                if (isinstance(header, QWidget) and header.parentWidget() is parent
                        and header.isVisible()):
                    top = header.geometry().bottom() + max(4, round(self.GAP * z))
                top = max(margin, min(top, parent.height() - full_h - margin))
                x = max(margin, parent.width() - full_w - margin)
                y = top
            expanded = QRect(x, y, full_w, full_h)

        if anchor_rect is not None:
            collapsed = QRect(anchor_rect.left() - gap - icon,
                              anchor_rect.center().y() - icon // 2, icon, icon)
        else:
            collapsed = QRect(expanded.right() - icon, expanded.top(), icon, icon)

        p = self._progress
        rect = QRect(round(collapsed.x() + (expanded.x() - collapsed.x()) * p),
                     round(collapsed.y() + (expanded.y() - collapsed.y()) * p),
                     round(collapsed.width() + (expanded.width() - collapsed.width()) * p),
                     round(collapsed.height() + (expanded.height() - collapsed.height()) * p))
        self._inline = inline
        self.setGeometry(rect)

    def _restyle(self, _name: str = "") -> None:
        self._apply_geometry()
        self.update()

    def eventFilter(self, watched: object, event: QEvent) -> bool:  # noqa: N802
        kind = event.type()
        if watched is self.parentWidget():
            if kind in (QEvent.Type.Resize, QEvent.Type.Show):
                self._apply_geometry()
            elif kind in (QEvent.Type.ChildAdded, QEvent.Type.ChildPolished):
                self.raise_()
        elif watched is self._anchor or watched is self._anchor_parent:
            if kind in (QEvent.Type.Move, QEvent.Type.Resize, QEvent.Type.Show,
                        QEvent.Type.ParentChange, QEvent.Type.LayoutRequest):
                self._apply_geometry()
        return super().eventFilter(watched, event)

    def showEvent(self, event) -> None:  # noqa: N802
        super().showEvent(event)
        self.raise_()

    # ── Interactions ─────────────────────────────────────────────────────────
    def mouseReleaseEvent(self, event) -> None:  # noqa: N802
        if (event.button() == Qt.MouseButton.LeftButton
                and self.rect().contains(event.position().toPoint())):
            if self._expanded:
                self.collapse()
            else:
                self.expand()
            event.accept()
            return
        super().mouseReleaseEvent(event)

    def keyPressEvent(self, event) -> None:  # noqa: N802
        if event.key() in (Qt.Key.Key_Return, Qt.Key.Key_Enter, Qt.Key.Key_Space):
            if self._expanded:
                self.collapse()
            else:
                self.expand()
            event.accept()
            return
        super().keyPressEvent(event)

    def enterEvent(self, event) -> None:  # noqa: N802
        self._hover = True
        self.update()
        super().enterEvent(event)

    def leaveEvent(self, event) -> None:  # noqa: N802
        self._hover = False
        self.update()
        super().leaveEvent(event)

    # ── Peinture ────────────────────────────────────────────────────────────
    def paintEvent(self, _event) -> None:  # noqa: N802
        z = ThemeManager.instance().zoom()
        base = QRectF(self.rect())
        # Même sortie que la capsule de fin de tâche : le contenu s'efface, puis
        # la capsule se rétracte vers son centre en montant légèrement.
        shrink = seg(self._exit, 0.22, 0.66)
        scale = 1.0 - shrink ** 3
        lift = 2.0 * z * shrink * shrink
        rect = QRectF(base.center().x() - base.width() * scale / 2.0,
                      base.center().y() - base.height() * scale / 2.0 - lift,
                      base.width() * scale, base.height() * scale)
        if rect.width() < 2 or rect.height() < 2:
            return
        content_alpha = 1.0 - seg(self._exit, 0.0, 0.265)
        progress = clamp01(self._progress)
        collapsed = 1.0 - progress
        if self._inline:
            radius = min(rect.height(), rect.width()) / 2.0
            glow = (0.26 if self._hover else 0.22) - 0.06 * collapsed
            glow_blur = (9.0 - 3.0 * collapsed) * z
        else:
            full_radius = 16.0 * z
            radius = min(rect.height(), rect.width()) / 2.0
            radius = radius + (full_radius - radius) * progress
            glow = (0.30 if self._hover else 0.24) - 0.07 * collapsed
            glow_blur = (12.0 - 5.0 * collapsed) * z
        start, end = QColor(token("accent")), QColor(token("accent_hover"))
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        painter.setRenderHint(QPainter.RenderHint.TextAntialiasing)
        painter.setOpacity(1.0 - seg(self._exit, 0.735, 1.0))
        # Repliée, la pastille est un disque inscrit dans sa case : un halo dépasserait
        # du cercle et se ferait couper net au carré par le widget. Il ne s'allume donc
        # qu'avec la capsule. Aucune ombre portée : en thème clair, sa plaque grise se
        # voyait derrière l'icône et la capsule.
        halo = None
        if not ThemeManager.instance().reduce_transparency():
            halo = (glow * progress, glow_blur)
        sweep = None
        if self._entering and 0.02 < progress < 0.9:
            # Un reflet traverse la capsule pendant son ouverture, comme sur
            # les notifications de fin de tâche.
            k = clamp01((progress - 0.02) / 0.7)
            band = max(24.0 * z, rect.width() * 0.22)
            sweep = (rect.left() - band + (rect.width() + 2.0 * band) * k, band)
        pill = paint_pill(painter, rect, radius, start, end, shine_alpha=58,
                          sweep=sweep, halo=halo)

        painter.save()
        painter.setOpacity(painter.opacity() * content_alpha)
        if self._inline:
            # Capsule compacte de l'en-tête, calquée sur les notifications de fin
            # de tâche : une icône, puis le titre et le message sur une seule ligne.
            icon_center = QPointF(rect.left() + min(rect.width() / 2.0,
                                                     rect.height() / 2.0, 24.0 * z),
                                  rect.center().y())
            # Le croissant est posé à même la capsule : aucun halo ni fond arrondi
            # ne doit apparaître derrière lui, même une fois la capsule ouverte.
            moon_side = 13.0 * z + 2.5 * z * (1.0 - progress)
            pixmap = icons.pixmap("moon", max(10, round(moon_side)), accent_ink())
            if not pixmap.isNull():
                target = QRectF(icon_center.x() - moon_side / 2.0,
                                icon_center.y() - moon_side / 2.0, moon_side, moon_side)
                painter.drawPixmap(target, pixmap, QRectF(pixmap.rect()))

            if progress > 0.12:
                title_font = QFont(self.font())
                title_font.setPixelSize(max(9, round(12.0 * z)))
                title_font.setWeight(QFont.Weight.DemiBold)
                metrics = QFontMetrics(title_font)
                text_left = rect.left() + 32.0 * z
                text_right = rect.right() - 12.0 * z
                available = max(1, round(text_right - text_left))
                title = metrics.elidedText(
                    self._title, Qt.TextElideMode.ElideRight, available)
                text = title
                if self._message:
                    joined = f"{title} · {self._message}"
                    if metrics.horizontalAdvance(joined) <= available:
                        text = joined
                baseline = rect.center().y() + (metrics.ascent() - metrics.descent()) / 2.0
                painter.save()
                painter.setClipPath(pill)
                painter.setOpacity(painter.opacity() * progress)
                painter.setFont(title_font)
                painter.setPen(_ink(255))
                painter.drawText(QPointF(text_left, baseline), text)
                painter.restore()
            elif self._active:
                painter.setPen(Qt.PenStyle.NoPen)
                painter.setBrush(_ink(235))
                dot = max(2.0, 2.4 * z)
                painter.drawEllipse(QPointF(rect.right() - 9.0 * z, rect.top() + 9.0 * z),
                                    dot, dot)
            painter.restore()
            painter.end()
            return

        icon_center = QPointF(rect.left() + min(rect.height() / 2.0, 24.0 * z), rect.center().y())
        # Même règle que dans la capsule compacte : pas de disque de fond derrière
        # le croissant, seulement le dégradé de la pastille.
        moon_side = 15.0 * z + 4.0 * z * progress
        pixmap = icons.pixmap("moon", max(10, round(moon_side)), accent_ink())
        if not pixmap.isNull():
            target = QRectF(icon_center.x() - moon_side / 2.0,
                            icon_center.y() - moon_side / 2.0, moon_side, moon_side)
            painter.drawPixmap(target, pixmap, QRectF(pixmap.rect()))

        if progress > 0.12:
            title_font = QFont(self.font())
            title_font.setPixelSize(max(9, round(13.0 * z)))
            title_font.setWeight(QFont.Weight.DemiBold)
            message_font = QFont(self.font())
            message_font.setPixelSize(max(8, round(11.0 * z)))
            text_left = rect.left() + 44.0 * z
            text_right = rect.right() - 16.0 * z
            available = max(1, round(text_right - text_left))
            title = QFontMetrics(title_font).elidedText(
                self._title, Qt.TextElideMode.ElideRight, available)
            message = QFontMetrics(message_font).elidedText(
                self._message, Qt.TextElideMode.ElideRight, available)
            painter.save()
            painter.setClipPath(pill)
            painter.setOpacity(painter.opacity() * progress)
            painter.setFont(title_font)
            painter.setPen(_ink(255))
            painter.drawText(QPointF(text_left, rect.center().y() - 3.0 * z), title)
            painter.setFont(message_font)
            painter.setPen(_ink(218))
            painter.drawText(QPointF(text_left, rect.center().y() + 15.0 * z), message)
            painter.restore()
        elif self._active:
            # Petit témoin lumineux : la pastille reste repérable même sans texte.
            painter.setPen(Qt.PenStyle.NoPen)
            painter.setBrush(_ink(235))
            dot = max(2.0, 2.4 * z)
            painter.drawEllipse(QPointF(rect.right() - 9.0 * z, rect.top() + 9.0 * z),
                                dot, dot)
        painter.restore()
        painter.end()
