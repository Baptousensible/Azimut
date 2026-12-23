"""Pastille de veille : icône ronde dépliable en capsule de progression."""
from __future__ import annotations

from PySide6.QtCore import QEasingCurve, QEvent, QPoint, QPointF, QRect, QRectF, Qt, QTimer, QVariantAnimation
from PySide6.QtGui import QColor, QFont, QFontMetrics, QPainter
from PySide6.QtWidgets import QWidget
from shiboken6 import isValid
from azimut.ui import icons
from azimut.ui.motion import clamp01, seg
from azimut.ui.theme import ThemeManager, accent_ink, connect_theme, token
from azimut.ui.notification_paint import INLINE_MIN_WIDTH, _ink, paint_pill


class SleepGuardNotification(QWidget):
    """Pastille de veille : icône ronde, dépliable en capsule.

    Au démarrage d'un traitement, elle s'ouvre en capsule compacte dans la zone libre
    de l'en-tête, puis se replie en un disque d'accent avec le croissant, du côté libre
    de « Outils » (à gauche en lecture gauche-droite, à droite en lecture droite-gauche).
    Un clic la déplie à nouveau. Le croissant reste posé à même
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
        """Ancre le témoin dans la zone libre à côté d'un widget (l'onglet « Outils »)."""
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
        if self._toast_blocks_expand():
            # Le toast occupe déjà le couloir : la pastille reste repliée.
            self._auto_timer.stop()
            self._animation.stop()
            self._entering = False
            self._expanded = False
            if self._progress > 0.0:
                self._set_progress(0.0)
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

    def make_room_for_toast(self) -> None:
        """Libère la place du toast : replie ou retire le témoin si nécessaire."""
        if not self.isVisible():
            return
        if self._closing:
            if self._expanded and self._toast_blocks_expand():
                self._finish_exit()
            return
        if self._expanded and self._toast_blocks_expand():
            self._auto_timer.stop()
            self._animation.stop()
            self._entering = False
            self._expanded = False
            self._set_progress(0.0)
            return
        self._apply_geometry()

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
    def _rtl(self) -> bool:
        return self.layoutDirection() == Qt.LayoutDirection.RightToLeft

    def _toast_widget(self) -> QWidget | None:
        """Toast intégré actif dans la même fenêtre, s'il y en a un."""
        toast = getattr(self.window(), "_azimut_notification", None)
        if (isinstance(toast, QWidget) and getattr(toast, "inline", False)
                and getattr(toast, "is_animating", lambda: False)()):
            return toast
        return None

    def _notify_toast_layout(self) -> None:
        """Le toast doit se recalculer quand le témoin bouge, apparaît ou disparaît."""
        toast = getattr(self.window(), "_azimut_notification", None)
        if isinstance(toast, QWidget) and isValid(toast):
            toast.update()

    def _toast_blocks_expand(self) -> bool:
        """La capsule dépliée laisserait-elle trop peu de place au toast ?"""
        if self._toast_widget() is None:
            return False
        parent = self.parentWidget()
        if parent is None:
            return False
        z = ThemeManager.instance().zoom()
        icon = max(28, round(self.ICON * z))
        gap = max(4, round(self.GAP * z))
        rects = self._inline_layout_rects(z, icon, gap)
        if rects is None:
            return False
        lane_rect, expanded, _collapsed = rects
        reserve = round((INLINE_MIN_WIDTH + 16.0) * z)
        max_with_toast = max(icon, lane_rect.width() - reserve)
        return expanded.width() > max_with_toast

    def _inline_layout_rects(self, z: float, icon: int, gap: int
                             ) -> tuple[QRect, QRect, QRect] | None:
        """Couloir, capsule dépliée et pastille, du côté libre de l'ancre."""
        parent = self.parentWidget()
        anchor = self._anchor
        if parent is None or anchor is None or not anchor.isVisible():
            return None
        lane = getattr(parent.window(), "notification_lane", None)
        if not isinstance(lane, QWidget) or not lane.isVisible() or lane.width() <= 0:
            return None
        lane_rect = QRect(lane.mapTo(parent, QPoint(0, 0)), lane.size())
        anchor_rect = anchor.rect().translated(anchor.mapTo(parent, QPoint(0, 0)))
        # Si l'ancre n'est pas dans l'en-tête, la capsule resterait trop loin :
        # on garde alors la carte flottante.
        if not (lane_rect.top() - 8 <= anchor_rect.center().y() <= lane_rect.bottom() + 8):
            return None
        if lane_rect.width() < max(1, round(INLINE_MIN_WIDTH * z)):
            return None
        rtl = self._rtl()
        lane_left = lane_rect.x()
        lane_right = lane_left + lane_rect.width()
        anchor_left = anchor_rect.x()
        anchor_right = anchor_left + anchor_rect.width()
        near = max(8, round(32 * z))
        if rtl:
            if not (lane_left - near <= anchor_right <= lane_left + near):
                return None
            edge = max(anchor_right + gap, lane_left)
            room = lane_right - edge
        else:
            if not (lane_right - near <= anchor_left <= lane_right + near):
                return None
            edge = min(anchor_left - gap, lane_right)
            room = edge - lane_left
        if room < icon:
            return None
        maximum = min(round(self.INLINE_MAX_WIDTH * z),
                      lane_rect.width() - round(8 * z),
                      room)
        expanded_w = self._inline_width(z, max(1, maximum))
        expanded_h = min(round(self.INLINE_HEIGHT * z),
                         max(round(18 * z), lane_rect.height() - round(4 * z)))
        if rtl:
            expanded = QRect(edge, lane_rect.center().y() - expanded_h // 2,
                             expanded_w, expanded_h)
            collapsed = QRect(edge, anchor_rect.center().y() - icon // 2, icon, icon)
        else:
            expanded = QRect(edge - expanded_w, lane_rect.center().y() - expanded_h // 2,
                             expanded_w, expanded_h)
            collapsed = QRect(edge - icon, anchor_rect.center().y() - icon // 2, icon, icon)
        return lane_rect, expanded, collapsed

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
        rtl = self._rtl()
        anchor = self._anchor
        anchor_rect = None
        if anchor is not None and anchor.isVisible():
            candidate = anchor.rect().translated(anchor.mapTo(parent, QPoint(0, 0)))
            if rtl:
                room = parent.width() - candidate.x() - candidate.width() - gap
                if room >= margin + icon:
                    anchor_rect = candidate
            elif candidate.left() - gap >= icon:
                anchor_rect = candidate

        rects = self._inline_layout_rects(z, icon, gap) if anchor_rect is not None else None
        lane_rect = None
        if rects is not None:
            lane_rect, expanded, collapsed = rects
            inline = True
        else:
            inline = False
            full_w = min(max(icon, round(self.CARD_WIDTH * z)),
                         max(icon, parent.width() - 2 * margin))
            full_h = max(icon, round(self.CARD_HEIGHT * z))
            header = getattr(parent.window(), "header_host", None)
            below_header = (isinstance(header, QWidget) and header.parentWidget() is parent
                            and header.isVisible())
            if anchor_rect is not None and below_header:
                # Couloir trop étroit : la carte s'affiche sous l'en-tête, du côté
                # de l'onglet, pour ne jamais recouvrir son titre ni ses boutons.
                y = header.geometry().y() + header.height() + max(4, round(self.GAP * z))
                if rtl:
                    x = anchor_rect.x() + anchor_rect.width() + gap
                else:
                    x = anchor_rect.left() - gap - full_w
                x = max(margin, min(x, parent.width() - margin - full_w))
                y = max(margin, min(y, parent.height() - full_h - 4))
            elif anchor_rect is not None:
                if rtl:
                    # La carte s'ouvre du côté libre de l'onglet, vers le couloir.
                    x = anchor_rect.x() + anchor_rect.width() + gap
                    room = parent.width() - margin - x
                    full_w = min(full_w, max(icon, room))
                    x = min(x, max(margin, parent.width() - margin - full_w))
                else:
                    # Sur une fenêtre étroite, la carte se rétrécit plutôt que de déborder
                    # à droite de l'onglet : elle reste toujours juste à sa gauche.
                    full_w = min(full_w, max(icon, anchor_rect.left() - gap - margin))
                    x = max(margin, anchor_rect.left() - gap - full_w)
                y = anchor_rect.center().y() - full_h // 2
                y = max(4, min(y, parent.height() - full_h - 4))
            else:
                top = margin
                if below_header:
                    top = header.geometry().bottom() + max(4, round(self.GAP * z))
                top = max(margin, min(top, parent.height() - full_h - margin))
                x = margin if rtl else max(margin, parent.width() - full_w - margin)
                y = top
            expanded = QRect(x, y, full_w, full_h)
            if anchor_rect is not None:
                if rtl:
                    collapsed = QRect(anchor_rect.x() + anchor_rect.width() + gap,
                                      anchor_rect.center().y() - icon // 2, icon, icon)
                else:
                    collapsed = QRect(anchor_rect.left() - gap - icon,
                                      anchor_rect.center().y() - icon // 2, icon, icon)
            else:
                collapsed = QRect(expanded.x() if rtl else expanded.right() + 1 - icon,
                                  expanded.top(), icon, icon)

        p = self._progress
        rect = QRect(round(collapsed.x() + (expanded.x() - collapsed.x()) * p),
                     round(collapsed.y() + (expanded.y() - collapsed.y()) * p),
                     round(collapsed.width() + (expanded.width() - collapsed.width()) * p),
                     round(collapsed.height() + (expanded.height() - collapsed.height()) * p))
        if lane_rect is not None:
            # Le rebond d'ouverture ne doit pas sortir du couloir de notification.
            x1 = max(rect.x(), lane_rect.x())
            y1 = max(rect.y(), lane_rect.y())
            x2 = min(rect.x() + rect.width(), lane_rect.x() + lane_rect.width())
            y2 = min(rect.y() + rect.height(), lane_rect.y() + lane_rect.height())
            if x2 - x1 >= 1 and y2 - y1 >= 1:
                rect = QRect(x1, y1, x2 - x1, y2 - y1)
        changed = rect != self.geometry()
        self._inline = inline
        self.setGeometry(rect)
        if changed:
            self._notify_toast_layout()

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
        # Même sans changement de géométrie (réactivation de la pastille déjà
        # repliée), un toast immobile en mouvement réduit doit se redessiner.
        self._notify_toast_layout()

    def hideEvent(self, event) -> None:  # noqa: N802
        super().hideEvent(event)
        self._notify_toast_layout()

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
        rtl = self._rtl()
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
            # de tâche : icône et texte du côté libre, miroir en lecture RTL.
            icon_side = min(rect.width() / 2.0, rect.height() / 2.0, 24.0 * z)
            icon_center = QPointF(rect.right() - icon_side if rtl else rect.left() + icon_side,
                                  rect.center().y())
            # Le croissant est posé à même la capsule : aucun halo ni fond arrondi
            # ne doit apparaître derrière lui, même une fois la capsule ouverte.
            moon_side = 13.0 * z + 2.5 * z * (1.0 - progress)
            pixmap = icons.pixmap("moon", max(10, round(moon_side)), accent_ink())
            if not pixmap.isNull():
                target = QRectF(icon_center.x() - moon_side / 2.0,
                                icon_center.y() - moon_side / 2.0, moon_side, moon_side)
                painter.drawPixmap(target, pixmap, QRectF(pixmap.rect()))
            dot_x = rect.left() + 9.0 * z if rtl else rect.right() - 9.0 * z

            if progress > 0.12:
                title_font = QFont(self.font())
                title_font.setPixelSize(max(9, round(12.0 * z)))
                title_font.setWeight(QFont.Weight.DemiBold)
                metrics = QFontMetrics(title_font)
                if rtl:
                    text_left = rect.left() + 12.0 * z
                    text_right = rect.right() - 32.0 * z
                else:
                    text_left = rect.left() + 32.0 * z
                    text_right = rect.right() - 12.0 * z
                available = max(1, round(text_right - text_left))
                mode = Qt.TextElideMode.ElideLeft if rtl else Qt.TextElideMode.ElideRight
                title = metrics.elidedText(self._title, mode, available)
                text = title
                if self._message:
                    joined = f"{title} · {self._message}"
                    if metrics.horizontalAdvance(joined) <= available:
                        text = joined
                painter.save()
                painter.setClipPath(pill)
                painter.setOpacity(painter.opacity() * progress)
                painter.setFont(title_font)
                painter.setPen(_ink(255))
                if rtl:
                    painter.drawText(
                        QRectF(text_left, rect.top(), max(1.0, text_right - text_left),
                               rect.height()),
                        Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter, text)
                else:
                    baseline = rect.center().y() + (metrics.ascent() - metrics.descent()) / 2.0
                    painter.drawText(QPointF(text_left, baseline), text)
                painter.restore()
            elif self._active:
                painter.setPen(Qt.PenStyle.NoPen)
                painter.setBrush(_ink(235))
                dot = max(2.0, 2.4 * z)
                painter.drawEllipse(QPointF(dot_x, rect.top() + 9.0 * z), dot, dot)
            painter.restore()
            painter.end()
            return

        icon_side = min(rect.height() / 2.0, 24.0 * z)
        icon_center = QPointF(rect.right() - icon_side if rtl else rect.left() + icon_side,
                              rect.center().y())
        # Même règle que dans la capsule compacte : pas de disque de fond derrière
        # le croissant, seulement le dégradé de la pastille.
        moon_side = 15.0 * z + 4.0 * z * progress
        pixmap = icons.pixmap("moon", max(10, round(moon_side)), accent_ink())
        if not pixmap.isNull():
            target = QRectF(icon_center.x() - moon_side / 2.0,
                            icon_center.y() - moon_side / 2.0, moon_side, moon_side)
            painter.drawPixmap(target, pixmap, QRectF(pixmap.rect()))
        dot_x = rect.left() + 9.0 * z if rtl else rect.right() - 9.0 * z

        if progress > 0.12:
            title_font = QFont(self.font())
            title_font.setPixelSize(max(9, round(13.0 * z)))
            title_font.setWeight(QFont.Weight.DemiBold)
            message_font = QFont(self.font())
            message_font.setPixelSize(max(8, round(11.0 * z)))
            if rtl:
                text_left = rect.left() + 16.0 * z
                text_right = rect.right() - 44.0 * z
            else:
                text_left = rect.left() + 44.0 * z
                text_right = rect.right() - 16.0 * z
            available = max(1, round(text_right - text_left))
            mode = Qt.TextElideMode.ElideLeft if rtl else Qt.TextElideMode.ElideRight
            title = QFontMetrics(title_font).elidedText(self._title, mode, available)
            message = QFontMetrics(message_font).elidedText(self._message, mode, available)
            painter.save()
            painter.setClipPath(pill)
            painter.setOpacity(painter.opacity() * progress)
            painter.setFont(title_font)
            painter.setPen(_ink(255))
            if rtl:
                width = max(1.0, text_right - text_left)
                align = Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter
                painter.drawText(QRectF(text_left, rect.center().y() - 16.0 * z, width,
                                        20.0 * z), align, title)
                painter.setFont(message_font)
                painter.setPen(_ink(218))
                painter.drawText(QRectF(text_left, rect.center().y() + 2.0 * z, width,
                                        18.0 * z), align, message)
            else:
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
            painter.drawEllipse(QPointF(dot_x, rect.top() + 9.0 * z), dot, dot)
        painter.restore()
        painter.end()
