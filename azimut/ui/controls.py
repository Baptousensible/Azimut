"""Commandes animées d'Azimut : interrupteurs, cases à cocher, sélecteur segmenté, bulle de curseur.

Les formules de mouvement viennent des études de ``azimut.ui.motion`` (ressorts amortis,
écrasement aux extrémités, fusion des gouttes, pouce ressorti). Ici, les couleurs suivent
les jetons du thème et le réglage « Réduire les animations » coupe toute animation.
"""
from __future__ import annotations

from collections.abc import Callable
import math
import weakref

from PySide6.QtCore import (
    QAbstractAnimation,
    QCoreApplication,
    QElapsedTimer,
    QEvent,
    QObject,
    QPoint,
    QPointF,
    QRect,
    QRectF,
    QSize,
    Qt,
    QTimer,
    QVariantAnimation,
    QEasingCurve,
    Signal,
)
from PySide6.QtGui import (
    QAccessible, QAccessibleAnnouncementEvent,
    QBrush,
    QColor,
    QFont,
    QFontMetricsF,
    QIcon, QImage,
    QLinearGradient,
    QPainter,
    QPainterPath,
    QPen, QPixmap, QRadialGradient,
)
from PySide6.QtWidgets import (
    QAbstractButton,
    QCheckBox,
    QComboBox,
    QFrame,
    QGraphicsOpacityEffect,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QListView,
    QSizePolicy,
    QSlider,
    QSpinBox,
    QStyle,
    QStyleOptionButton,
    QStyleOptionSlider,
    QStyleOptionViewItem,
    QStylePainter,
    QStyledItemDelegate,
    QWidget,
)
from shiboken6 import isValid

from azimut.ui import icons
from azimut.ui import neumorphism as neu
from azimut.ui.capsule import lerp_rect
from azimut.ui.glass import LiquidButton
from azimut.ui.motion import (
    bump,
    clamp01,
    color,
    ease,
    mix,
    rounded_path,
    soft_ellipse,
    spring,
)
from azimut.ui.theme import (FILLED_BUTTON_KINDS, ThemeManager, accent_ink, action_color, connect_theme, connect_weak,
                             glass_style, ink_on, normalize_selection_style, scaled, selection_color, token)



def fit_combo_to_panel(combo: QComboBox, length: int = 10) -> QComboBox:
    """Liste déroulante dont la largeur au repos ne suit pas son item le plus long.

    Un libellé long (« AAAA-MM-JJ_HH-MM-SS   (2008-06-15_14-30-00) », « AV1 (WebM) »…)
    élargissait sinon le panneau latéral au-delà de sa largeur type. Le menu ouvert
    affiche toujours les textes entiers : seule la largeur au repos est bornée.
    """
    combo.setSizeAdjustPolicy(QComboBox.SizeAdjustPolicy.AdjustToMinimumContentsLengthWithIcon)
    combo.setMinimumContentsLength(length)
    return combo


class _ComboPopupDelegate(QStyledItemDelegate):
    """Peint chaque choix du menu déroulant en pastille, avec les jetons du thème."""

    def sizeHint(self, option: QStyleOptionViewItem, index) -> QSize:  # noqa: N802 - API Qt
        base = super().sizeHint(option, index)
        text = str(index.data(Qt.ItemDataRole.DisplayRole) or "")
        width = max(base.width(), option.fontMetrics.horizontalAdvance(text))
        height = max(base.height(), option.fontMetrics.height() + scaled(10), scaled(30))
        return QSize(width + scaled(30), height)

    def paint(self, painter: QPainter, option: QStyleOptionViewItem, index) -> None:  # noqa: N802 - API Qt
        painter.save()
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        painter.setFont(option.font)
        rect = option.rect.adjusted(scaled(5), scaled(1), -scaled(5), -scaled(1))
        selected = bool(option.state & QStyle.StateFlag.State_Selected)
        hovered = bool(option.state & QStyle.StateFlag.State_MouseOver)
        enabled = bool(option.state & QStyle.StateFlag.State_Enabled)
        if selected or hovered:
            if selected:
                fill = action_color()
            elif neu.is_active():
                fill = neu.tokens()["neu_top"]
            else:
                fill = token("secondary")
            painter.setPen(Qt.PenStyle.NoPen)
            painter.setBrush(QColor(fill))
            painter.drawRoundedRect(rect, scaled(6), scaled(6))
        if selected:
            ink = accent_ink()
        else:
            ink = token("text") if enabled else token("muted")
        painter.setPen(QColor(ink))
        text = str(index.data(Qt.ItemDataRole.DisplayRole) or "")
        inner = rect.adjusted(scaled(10), 0, -scaled(10), 0)
        text = option.fontMetrics.elidedText(text, Qt.TextElideMode.ElideRight, inner.width())
        align = (Qt.AlignmentFlag.AlignRight if option.direction == Qt.LayoutDirection.RightToLeft
                 else Qt.AlignmentFlag.AlignLeft)
        painter.drawText(inner, int(Qt.AlignmentFlag.AlignVCenter | align), text)
        painter.restore()


class _ComboPopupView(QListView):
    """Liste du menu déroulant : le fond arrondi est peint par la fenêtre qui la contient."""

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setObjectName("ComboPopupView")
        self.setFrameShape(QFrame.Shape.NoFrame)
        self.setMouseTracking(True)
        self.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.setItemDelegate(_ComboPopupDelegate(self))


class NoWheelComboBox(QComboBox):
    """Liste déroulante qui ignore la molette : la page peut défiler sans changer le choix."""
    _POPUP_NAME = "AzimutComboPopup"

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setView(_ComboPopupView())

    def wheelEvent(self, event) -> None:  # noqa: N802 - API Qt
        event.ignore()

    def showPopup(self) -> None:  # noqa: N802 - API Qt
        self._style_popup()
        super().showPopup()

    def _style_popup(self) -> None:
        """Prépare la fenêtre du menu : plaque de verre arrondie, enfants transparents."""
        manager = ThemeManager.instance()
        glass = glass_style(manager.theme(), manager.reduce_transparency(), manager.kit())
        popup = self.view().window()
        popup.setObjectName(self._POPUP_NAME)
        popup.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground, True)
        popup.setAutoFillBackground(False)
        if manager.style() == "neumorphism":
            tok = neu.tokens()
            popup.setStyleSheet(
                f"QFrame#{self._POPUP_NAME} {{ background-color: {tok['neu_base']}; "
                f"border-top: 1px solid {tok['neu_edge_light']}; "
                f"border-left: 1px solid {tok['neu_edge_light']}; "
                f"border-right: 1px solid {tok['neu_edge_dark']}; "
                f"border-bottom: 1px solid {tok['neu_edge_dark']}; "
                f"border-radius: {scaled(10)}px; }}\n"
                f"QFrame#{self._POPUP_NAME} QWidget {{ background: transparent; border: none; }}")
            return
        popup.setStyleSheet(
            f"QFrame#{self._POPUP_NAME} {{ background-color: {glass['glass_menu']}; "
            f"border: 1px solid {token('border')}; border-radius: {scaled(10)}px; }}\n"
            f"QFrame#{self._POPUP_NAME} QWidget {{ background: transparent; border: none; }}")


class NoWheelSpinBox(QSpinBox):
    """Champ numérique qui ignore la molette : seul un geste explicite change sa valeur."""

    def wheelEvent(self, event) -> None:  # noqa: N802 - API Qt
        event.ignore()


class NoWheelSlider(QSlider):
    """Curseur qui ignore la molette : la page peut défiler sans changer sa valeur."""

    def wheelEvent(self, event) -> None:  # noqa: N802 - API Qt
        event.ignore()


class SearchField(QLineEdit):
    """Champ de recherche replié en loupe qui s'élargit au clic ou au focus.

    Au repos, il n'occupe qu'un carré avec une loupe. Un clic, Tab ou Ctrl+F
    l'ouvre avec une animation courte et rend le texte modifiable. Échap vide
    le champ puis le replie ; un champ vide se replie aussi quand il perd le
    focus. Un texte présent garde le champ ouvert. « Réduire les animations »
    rend l'ouverture et la fermeture instantanées. En droite-gauche, la loupe
    passe à droite et le champ s'étend vers la gauche.
    """
    EXPAND_MS = 200
    COLLAPSED = 34
    EXPANDED = 300

    def __init__(self, parent: QWidget | None = None, *,
                 expanded_width: int | None = None,
                 available_width: Callable[[], int | None] | None = None) -> None:
        super().__init__(parent)
        self._expanded_logic = self.EXPANDED if expanded_width is None else int(expanded_width)
        self._available_width = available_width
        self._watched_parent: QWidget | None = None
        self._expanded = False
        self._placeholder = ""
        self._anim = QVariantAnimation(self)
        self._anim.setDuration(self.EXPAND_MS)
        self._anim.setEasingCurve(QEasingCurve.Type.OutCubic)
        self._anim.valueChanged.connect(self._on_width_frame)
        self.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        self.setSizePolicy(QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Fixed)
        self.setReadOnly(True)
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setTextMargins(0, 0, 0, 0)
        self.setFixedWidth(self._collapsed_width())
        self.textChanged.connect(self._sync_for_text)
        connect_theme(self, self._on_theme)
        connect_theme(self, self.update, "accessibility_changed")

    # ── API ─────────────────────────────────────────────────────────────────
    def is_expanded(self) -> bool:
        return self._expanded

    def expanded_width(self) -> int:
        return max(self._collapsed_width(), scaled(self._expanded_logic))

    def collapsed_width(self) -> int:
        return self._collapsed_width()

    def _collapsed_width(self) -> int:
        return max(scaled(30), int(QLineEdit.sizeHint(self).height()))

    def _limited_width(self) -> int:
        """Largeur dépliée, bornée par la place que le propriétaire accorde."""
        nominal = self.expanded_width()
        if self._available_width is None:
            return nominal
        try:
            room = self._available_width()
        except RuntimeError:
            room = None
        if room is None or room <= 0:
            return nominal
        return max(self._collapsed_width(), min(nominal, int(room)))

    def _target_width(self) -> int:
        return self._limited_width() if self._expanded else self._collapsed_width()

    def refresh_width(self, *, animate: bool = False) -> None:
        """Réajuste la largeur dépliée quand la place disponible change."""
        self._animate_to(self._target_width(), animate=animate)

    def expand(self, *, focus: bool = True, animate: bool = True,
               reason: Qt.FocusReason = Qt.FocusReason.OtherFocusReason) -> None:
        if not self._expanded:
            self._expanded = True
            self._apply_state()
        self._animate_to(self._limited_width(), animate=animate)
        if focus:
            super().setFocus(reason)

    def collapse(self, *, animate: bool = True) -> None:
        if self.text():
            return
        was_expanded = self._expanded
        if was_expanded:
            self._expanded = False
            self._apply_state()
        if was_expanded or self._anim.state() != QAbstractAnimation.State.Stopped:
            self._animate_to(self._collapsed_width(), animate=animate)

    def escape(self) -> None:
        """Vide le champ puis le replie, en gardant le focus pour rouvrir au clavier."""
        if self.text():
            self.clear()
        self.collapse(animate=True)

    def setFocus(self, reason: Qt.FocusReason = Qt.FocusReason.OtherFocusReason) -> None:  # noqa: N802
        if not self.isEnabled():
            return
        self.expand(focus=False, animate=True)
        super().setFocus(reason)

    # ── Compatibilité QLineEdit ─────────────────────────────────────────────
    def setPlaceholderText(self, text: str) -> None:  # noqa: N802
        self._placeholder = str(text)
        if text and not self.accessibleName():
            self.setAccessibleName(str(text).rstrip("… ").strip())
        if self._expanded:
            QLineEdit.setPlaceholderText(self, self._placeholder)

    def placeholderText(self) -> str:  # noqa: N802
        return self._placeholder

    def setText(self, text: str) -> None:  # noqa: N802
        super().setText(text)
        self._sync_for_text()

    def clear(self) -> None:  # noqa: N802
        super().clear()
        self._sync_for_text()

    def sizeHint(self) -> QSize:  # noqa: N802
        hint = QLineEdit.sizeHint(self)
        hint.setWidth(self.width())
        return hint

    def minimumSizeHint(self) -> QSize:  # noqa: N802
        hint = QLineEdit.minimumSizeHint(self)
        hint.setWidth(self.width())
        return hint

    # ── État et animation ───────────────────────────────────────────────────
    def _sync_for_text(self, _text: str = "") -> None:
        if self.text():
            if not self._expanded:
                self.expand(focus=False, animate=self.isVisible())
        elif not self.hasFocus() or not self.isEnabled():
            self.collapse(animate=self.isVisible())

    def _apply_state(self) -> None:
        if self._expanded:
            QLineEdit.setPlaceholderText(self, self._placeholder)
            self.setReadOnly(False)
            self.setCursor(Qt.CursorShape.IBeamCursor)
            margin = scaled(22)
            if self.layoutDirection() == Qt.LayoutDirection.RightToLeft:
                self.setTextMargins(0, 0, margin, 0)
            else:
                self.setTextMargins(margin, 0, 0, 0)
        else:
            QLineEdit.setPlaceholderText(self, "")
            self.setReadOnly(True)
            self.setCursor(Qt.CursorShape.PointingHandCursor)
            self.setTextMargins(0, 0, 0, 0)
        self.update()

    def _animate_to(self, target: int, *, animate: bool) -> None:
        self._anim.stop()
        if (not animate or not self.isVisible()
                or ThemeManager.instance().reduce_motion()):
            self.setFixedWidth(target)
            return
        start = self.width()
        if start == target:
            self.setFixedWidth(target)
            return
        self._anim.setStartValue(float(start))
        self._anim.setEndValue(float(target))
        self._anim.start()

    def _on_width_frame(self, value: object) -> None:
        try:
            width = int(round(float(value)))
        except (TypeError, ValueError):
            return
        self.setFixedWidth(max(1, width))
        self.update()

    def _sync_state(self) -> None:
        self._anim.stop()
        self._apply_state()
        self.setFixedWidth(self._target_width())
        self.updateGeometry()
        self.update()

    def _on_theme(self, _name: str = "") -> None:
        self._sync_state()

    # ── Événements Qt ───────────────────────────────────────────────────────
    def _detach_parent_filter(self) -> None:
        if self._watched_parent is not None and isValid(self._watched_parent):
            self._watched_parent.removeEventFilter(self)
        self._watched_parent = None

    def _attach_parent_filter(self) -> None:
        parent = self.parentWidget()
        if parent is None:
            self._detach_parent_filter()
            return
        if self._watched_parent is not parent:
            self._detach_parent_filter()
            self._watched_parent = parent
            parent.installEventFilter(self)

    def showEvent(self, event) -> None:  # noqa: N802
        super().showEvent(event)
        self._attach_parent_filter()
        watcher = _search_field_watcher()
        if watcher is not None:
            watcher.watch(self)
        self._sync_state()

    def eventFilter(self, watched, event) -> bool:  # noqa: N802 - API Qt
        if (watched is self._watched_parent and event.type() == QEvent.Type.Resize
                and self._anim.state() != QAbstractAnimation.State.Running):
            self.refresh_width()
        return super().eventFilter(watched, event)

    def hideEvent(self, event) -> None:  # noqa: N802
        super().hideEvent(event)
        self._detach_parent_filter()
        self._anim.stop()
        self.setFixedWidth(self._target_width())
        self.update()

    def changeEvent(self, event) -> None:  # noqa: N802
        super().changeEvent(event)
        if not hasattr(self, "_expanded"):
            return
        if event.type() == QEvent.Type.LayoutDirectionChange:
            self._apply_state()
        elif event.type() in (QEvent.Type.StyleChange, QEvent.Type.FontChange):
            if self._anim.state() != QAbstractAnimation.State.Running:
                self._sync_state()
        elif event.type() == QEvent.Type.ParentChange:
            self._detach_parent_filter()
            if self.isVisible():
                self._attach_parent_filter()
            if self._anim.state() != QAbstractAnimation.State.Running:
                self.refresh_width()
        elif event.type() == QEvent.Type.EnabledChange:
            if not self.isEnabled() and not self.text():
                self.collapse(animate=False)
            self.update()

    def focusInEvent(self, event) -> None:  # noqa: N802
        super().focusInEvent(event)
        if not self._expanded:
            self.expand(focus=False, animate=True)
        else:
            self.update()

    def focusOutEvent(self, event) -> None:  # noqa: N802
        super().focusOutEvent(event)
        if not self.text():
            self.collapse(animate=True)
        self.update()

    def mousePressEvent(self, event) -> None:  # noqa: N802
        if (self.isEnabled() and not self._expanded
                and event.button() == Qt.MouseButton.LeftButton):
            self.expand(focus=True, animate=True, reason=Qt.FocusReason.MouseFocusReason)
            event.accept()
            return
        super().mousePressEvent(event)

    def keyPressEvent(self, event) -> None:  # noqa: N802
        if not self.isEnabled():
            super().keyPressEvent(event)
            return
        if not self._expanded:
            key = event.key()
            if key in (Qt.Key.Key_Return, Qt.Key.Key_Enter, Qt.Key.Key_Space,
                       Qt.Key.Key_Down):
                self.expand(focus=True, animate=True)
                event.accept()
                return
            if key == Qt.Key.Key_Escape:
                super().keyPressEvent(event)
                return
            text = event.text()
            if text and text.isprintable() and not text.isspace():
                self.expand(focus=False, animate=True)
                super().keyPressEvent(event)
                event.accept()
                return
            super().keyPressEvent(event)
            return
        if event.key() == Qt.Key.Key_Escape:
            self.escape()
            event.accept()
            return
        super().keyPressEvent(event)

    # ── Peinture ────────────────────────────────────────────────────────────
    def paintEvent(self, event) -> None:  # noqa: N802
        super().paintEvent(event)
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        if not self.isEnabled():
            painter.setOpacity(0.45)
        ink = "text" if (self._expanded and self.hasFocus()) else "muted"
        side = scaled(16)
        pixmap = icons.pixmap("search", side, ink)
        if not pixmap.isNull():
            rtl = self.layoutDirection() == Qt.LayoutDirection.RightToLeft
            if self._expanded:
                x = (self.width() - scaled(10) - side) if rtl else scaled(10)
            else:
                x = (self.width() - side) / 2.0
            y = (self.height() - side) / 2.0
            painter.drawPixmap(QRectF(x, y, side, side), pixmap, QRectF(pixmap.rect()))
        painter.end()


class _SearchFieldWatcher(QObject):
    """Replie les champs de recherche vides quand on clique ailleurs dans l'application."""

    def __init__(self, app: QCoreApplication) -> None:
        super().__init__(app)
        self._fields: weakref.WeakSet = weakref.WeakSet()
        app.installEventFilter(self)

    def watch(self, field: SearchField) -> None:
        self._fields.add(field)

    def eventFilter(self, watched, event) -> bool:  # noqa: N802 - API Qt
        if event.type() != QEvent.Type.MouseButtonPress:
            return False
        for field in list(self._fields):
            if not isValid(field):
                self._fields.discard(field)
                continue
            try:
                inside = (isinstance(watched, QWidget)
                          and (watched is field or field.isAncestorOf(watched)))
                if (field.isVisible() and field._expanded and not field.text()
                        and not inside):
                    field.collapse(animate=True)
            except RuntimeError:
                self._fields.discard(field)
        return False


def _search_field_watcher() -> _SearchFieldWatcher | None:
    app = QCoreApplication.instance()
    if app is None:
        return None
    watcher = getattr(app, "_azimut_search_field_watcher", None)
    if watcher is None:
        watcher = _SearchFieldWatcher(app)
        app._azimut_search_field_watcher = watcher
    return watcher


FRAME_MS = 16
SETTLE_S = 1.2          # au-delà, le ressort est posé : on arrête l'horloge
# Écart entre la case et son libellé, puis entre deux réglages d'une même rangée.
# Le second doit rester nettement plus large : sinon la case suivante touche
# presque le libellé précédent et l'on ne voit plus à quel texte elle appartient.
CHECK_TEXT_GAP = 8
OPTION_GAP = 18
# Graisses des libellés du sélecteur segmenté : régulier au repos, médium pour le
# segment actif. Le pouce et la couleur portent déjà la sélection, le gras n'a pas
# à l'appuyer davantage.
SEGMENT_TEXT_WEIGHT = QFont.Weight.Normal
SEGMENT_ACTIVE_WEIGHT = QFont.Weight.Medium


def _radius(rect: QRectF, value: float) -> QPainterPath:
    return rounded_path(rect, value)


def set_action_available(button: QAbstractButton, available: bool, *,
                         active: str = "secondary") -> None:
    """Action contextuelle : discrète quand elle est inutile, nette quand elle agit.

    Le bouton reste en place pour ne pas faire sauter la barre d'outils ; il passe en
    « ghost » désactivé sans sélection ou sans contenu, puis reprend son style actif.
    """
    available = bool(available)
    button.setEnabled(available)
    kind = active if available else "ghost"
    if button.property("kind") != kind:
        button.setProperty("kind", kind)
        style = button.style()
        style.unpolish(button)
        style.polish(button)
        button.update()


class SelectionPreview(QWidget):
    """Aperçu d'une ligne sélectionnée avec le marquage choisi.

    La ligne du milieu est sélectionnée : une barre orange la borde au début, ou
    un fin encadrement orange l'entoure. L'aperçu suit le thème et le choix faits
    dans les préférences, sans attendre l'enregistrement.
    """

    ROWS = 3
    HEIGHT = 88

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        manager = ThemeManager.instance()
        self._style = manager.selection_style()
        self.setSizePolicy(QSizePolicy.Policy.Preferred, QSizePolicy.Policy.Fixed)
        self._refresh_metrics()
        connect_weak(manager.changed, self, self._refresh_metrics)
        connect_weak(manager.accessibility_changed, self, self._refresh_metrics)
        connect_weak(manager.selection_style_changed, self, self.set_style)
        self.setAccessibleName(self.tr("Aperçu de la ligne sélectionnée"))

    def _refresh_metrics(self, *_args: object) -> None:
        """Suit la taille du texte : l'aperçu garde ses proportions à chaque zoom."""
        self.setFixedHeight(scaled(self.HEIGHT))
        self.setMinimumWidth(scaled(180))
        self.updateGeometry()
        self.update()

    def style(self) -> str:
        return self._style

    def set_style(self, style: str) -> None:
        """Montre le marquage demandé sans changer le réglage enregistré."""
        style = normalize_selection_style(style)
        if style != self._style:
            self._style = style
            self.update()

    def sizeHint(self) -> QSize:  # noqa: N802 - API Qt
        return QSize(scaled(260), scaled(self.HEIGHT))

    def minimumSizeHint(self) -> QSize:  # noqa: N802 - API Qt
        return QSize(scaled(180), scaled(self.HEIGHT))

    def paintEvent(self, event) -> None:  # noqa: N802 - API Qt
        del event
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        frame = QRectF(self.rect()).adjusted(0.5, 0.5, -0.5, -0.5)
        neu_on = neu.is_active()
        tok = neu.tokens() if neu_on else None
        if neu_on:
            frame = QRectF(self.rect()).adjusted(1.0, 1.0, -1.0, -1.0)
            neu.paint_inset(painter, frame, scaled(8), t=tok)
        else:
            painter.setPen(QPen(QColor(token("border")), 1))
            painter.setBrush(QColor(token("surface")))
            painter.drawRoundedRect(frame, scaled(8), scaled(8))

        inset_x, inset_y = scaled(9), scaled(8)
        gap = scaled(4)
        width = frame.width() - 2 * inset_x
        height = (frame.height() - 2 * inset_y - gap * (self.ROWS - 1)) / self.ROWS
        rows = [QRectF(frame.left() + inset_x, frame.top() + inset_y + index * (height + gap),
                       width, height) for index in range(self.ROWS)]
        selected = 1
        rtl = self.layoutDirection() == Qt.LayoutDirection.RightToLeft
        for index, row in enumerate(rows):
            if index == selected:
                if neu_on:
                    ok = token("ok_bg")
                    neu.paint_raised(painter, row, scaled(3), t=tok,
                                     band=min(2.0, row.height() * 0.22),
                                     colors=(mix(ok, "#ffffff", 0.24), ok, mix(ok, "#000000", 0.06)))
                else:
                    painter.setPen(Qt.PenStyle.NoPen)
                    painter.setBrush(QColor(token("ok_bg")))
                    painter.drawRoundedRect(row, scaled(3), scaled(3))
            line = QColor(token("text" if index == selected else "muted"))
            line.setAlpha(110)
            painter.setPen(Qt.PenStyle.NoPen)
            painter.setBrush(line)
            top = row.top() + (row.height() - scaled(4)) / 2
            first = row.width() * 0.42
            second = row.width() * 0.22
            if rtl:
                first_x = row.right() - scaled(10) - first
                second_x = row.left() + row.width() * 0.26
            else:
                first_x = row.left() + scaled(10)
                second_x = row.left() + row.width() * 0.52
            painter.drawRoundedRect(QRectF(first_x, top, first, scaled(4)), scaled(2), scaled(2))
            painter.drawRoundedRect(QRectF(second_x, top, second, scaled(4)), scaled(2), scaled(2))

        row = rows[selected]
        accent = QColor(selection_color(token("ok_bg")))
        if self._style == "outline":
            painter.setBrush(Qt.BrushStyle.NoBrush)
            painter.setPen(QPen(accent, max(1.0, float(scaled(1)))))
            painter.drawRoundedRect(row.adjusted(0.5, 0.5, -0.5, -0.5),
                                    scaled(3), scaled(3))
        else:
            painter.setPen(Qt.PenStyle.NoPen)
            painter.setBrush(accent)
            bar = max(2.0, float(scaled(3)))
            x = row.right() - bar if self.layoutDirection() == Qt.LayoutDirection.RightToLeft else row.left()
            painter.drawRect(QRectF(x, row.top(), bar, row.height()))
        painter.end()


# ─────────────────────────────────────────────────────────────────────────────
# Curseur horizontal : le remplissage suit le sens de lecture
# ─────────────────────────────────────────────────────────────────────────────
class MirroredSlider(NoWheelSlider):
    """QSlider dont la piste remplie part du côté de départ en lecture RTL.

    Qt inverse déjà la poignée et le glissement en droite-gauche, mais la feuille de
    style peint ``sub-page`` à gauche quelle que soit la direction. La propriété
    dynamique ``rtlFill`` permet à la feuille de style de colorer ``add-page`` (la
    portion droite) à la place. La molette est ignorée pour ne pas changer la valeur
    pendant le défilement de la page.
    """

    def __init__(self, orientation: Qt.Orientation = Qt.Orientation.Horizontal,
                 parent: QWidget | None = None) -> None:
        super().__init__(orientation, parent)
        self._sync_rtl_fill()

    def _sync_rtl_fill(self) -> None:
        rtl = self.layoutDirection() == Qt.LayoutDirection.RightToLeft
        if self.property("rtlFill") is rtl:
            return
        self.setProperty("rtlFill", rtl)
        style = self.style()
        style.unpolish(self)
        style.polish(self)
        self.update()

    def changeEvent(self, event) -> None:  # noqa: N802 - API Qt
        super().changeEvent(event)
        if event.type() == QEvent.Type.LayoutDirectionChange:
            self._sync_rtl_fill()

    def showEvent(self, event) -> None:  # noqa: N802 - API Qt
        super().showEvent(event)
        self._sync_rtl_fill()


# ─────────────────────────────────────────────────────────────────────────────
# Interrupteur : goutte liquide, traînée et fusion, à l'échelle d'un réglage
# ─────────────────────────────────────────────────────────────────────────────
class Switch(QAbstractButton):
    """Interrupteur liquide : bouton étiré, gouttes en retard et fusion « gooey ».

    C'est un vrai ``QAbstractButton`` : ``setChecked``, ``toggled``, la barre d'espace et
    l'anneau de focus se comportent comme pour une case à cocher.

    ``animate_always`` laisse l'interrupteur montrer son propre mouvement même quand
    « Réduire les animations » est actif : l'accueil s'en sert pour le réglage qui coupe
    les animations, lequel étouffait sinon sa propre démonstration.
    """

    def __init__(self, parent: QWidget | None = None, *,
                 animate_always: bool = False) -> None:
        super().__init__(parent)
        self._animate_always = bool(animate_always)
        self.setCheckable(True)
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        self.setSizePolicy(QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Fixed)
        self._p = 0.0
        self._from = 0.0
        self._target = 0.0
        self._clock = QElapsedTimer()
        self._timer = QTimer(self)
        self._timer.setInterval(FRAME_MS)
        self._timer.timeout.connect(self._tick)
        self._apply_metrics()
        self.toggled.connect(self._on_toggled)
        connect_theme(self, self._on_theme)
        connect_theme(self, self.update, "accessibility_changed")

    # ── Géométrie ───────────────────────────────────────────────────────────
    def _apply_metrics(self) -> None:
        self._height = float(scaled(24))
        self._width = float(scaled(44))
        self._pad = max(2.0, round(self._height * 0.10))
        self._radius = self._height / 2.0 - self._pad
        self.setFixedSize(int(self._width), int(self._height))

    def _on_theme(self, _name: str = "") -> None:
        self._apply_metrics()
        self.update()

    # ── Animation ───────────────────────────────────────────────────────────
    def _on_toggled(self, checked: bool) -> None:
        reduced = (ThemeManager.instance().reduce_motion()
                   and not self._animate_always)
        if not self.isVisible() or reduced:
            self._timer.stop()
            self._p = self._target = 1.0 if checked else 0.0
            self.update()
            return
        self._from = self._p
        self._target = 1.0 if checked else 0.0
        self._clock.restart()
        self._timer.start()

    def _value_at(self, seconds: float) -> float:
        if seconds <= 0.0:
            return self._from
        return self._from + (self._target - self._from) * spring(16.0, 0.58, seconds)

    def _tick(self) -> None:
        t = self._clock.elapsed() / 1000.0
        self._p = self._value_at(t)
        if t > SETTLE_S and abs(self._p - self._target) < 0.002:
            self._p = self._target
            self._timer.stop()
        self.update()

    def _delayed(self, delay: float) -> float:
        """Position du ressort en retard de ``delay`` secondes (traînée liquide)."""
        if not self._timer.isActive():
            return self._p
        return self._value_at(self._clock.elapsed() / 1000.0 - delay)

    def hideEvent(self, event) -> None:  # noqa: N802
        super().hideEvent(event)
        self._timer.stop()
        self._p = self._target
        self.update()

    def _rtl(self) -> bool:
        return self.layoutDirection() == Qt.LayoutDirection.RightToLeft

    def _position(self, value: float) -> float:
        travel = self._width - 2.0 * self._pad - 2.0 * self._radius
        position = self._pad + self._radius + travel * clamp01(value)
        return self._width - position if self._rtl() else position

    @staticmethod
    def _theme_color(name: str, alpha: float | None = None) -> QColor:
        return color(token(name), alpha)

    # ── Peinture ────────────────────────────────────────────────────────────
    def paintEvent(self, event) -> None:  # noqa: N802
        del event
        p = self._p
        q = clamp01(p)
        height, width = self._height, self._width
        radius = height / 2.0
        centre_y = height / 2.0

        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        if not self.isEnabled():
            painter.setOpacity(0.45)
        track = QRectF(0.5, 0.5, width - 1.0, height - 1.0)
        painter.setClipPath(_radius(track, radius - 0.5))

        dark = ThemeManager.instance().theme() == "dark"
        neu_on = neu.is_active()
        tok = neu.tokens() if neu_on else None
        # Deux dégradés distincts : le rail éteint garde une matière sombre,
        # le rail allumé prend une teinte orange plus lumineuse en haut.
        if neu_on:
            off_top = color(tok["neu_inset_top"])
            off_bottom = color(tok["neu_inset_bottom"])
        else:
            off_top = mix(token("surface_alt"), "#ffffff", 0.10 if dark else 0.30)
            off_bottom = mix(token("surface_alt"), "#000000", 0.24 if dark else 0.04)
        on_top = QColor(token("accent_hover" if dark else "accent"))
        on_bottom = QColor(token("accent" if dark else "accent_hover"))
        track_gradient = QLinearGradient(0.0, 0.0, 0.0, height)
        track_gradient.setColorAt(0.0, mix(off_top, on_top, q))
        track_gradient.setColorAt(1.0, mix(off_bottom, on_bottom, q))
        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(QBrush(track_gradient))
        painter.drawRoundedRect(track, radius, radius)
        # Reflet vertical : donne du relief au rail même lorsqu'il est éteint.
        sheen = QLinearGradient(0.0, 0.0, 0.0, height)
        if neu_on:
            shade = int(84 * (1.0 - 0.55 * q))
            bounce = int(48 * (1.0 - 0.55 * q))
            sheen.setColorAt(0.0, QColor(0, 0, 0, shade))
            sheen.setColorAt(0.45, QColor(0, 0, 0, 0))
            sheen.setColorAt(0.62, QColor(255, 255, 255, 0))
            sheen.setColorAt(1.0, QColor(255, 255, 255, bounce))
        else:
            sheen.setColorAt(0.0, QColor(255, 255, 255, 30 if dark else 24))
            sheen.setColorAt(0.45, QColor(255, 255, 255, 0))
            sheen.setColorAt(1.0, QColor(0, 0, 0, 42 if dark else 16))
        painter.setBrush(QBrush(sheen))
        painter.drawRoundedRect(track, radius, radius)

        self._paint_knob(painter, q, centre_y)
        painter.setClipping(False)
        painter.setBrush(Qt.BrushStyle.NoBrush)
        if neu_on:
            painter.setPen(neu.edge_pen(tok, track.topLeft(), track.bottomRight(), 1.0))
        else:
            painter.setPen(QPen(self._theme_color("border", 0.85 if dark else 0.55), 1.0))
        painter.drawRoundedRect(track.adjusted(0.5, 0.5, -0.5, -0.5), radius - 1.0, radius - 1.0)
        if self.hasFocus() and self.property("keyboardFocus") is True:
            neu.paint_focus_ring(painter, QRectF(1.0, 1.0, width - 2.0, height - 2.0),
                                 radius - 1.0, ink=self._theme_color("focus"))
        painter.end()

    def _paint_knob(self, painter: QPainter, q: float, centre_y: float) -> None:
        radius = self._radius
        overshoot = abs(self._p - q)
        squash_x = 1.0 - 0.9 * overshoot
        squash_y = 1.0 + 0.6 * overshoot
        shift = radius * (1.0 - squash_x)
        centre_x = self._position(self._p)
        direction = -1.0 if self._rtl() else 1.0
        if self._p > 1.0:
            centre_x += direction * shift
        elif self._p < 0.0:
            centre_x -= direction * shift

        speed = abs(self._p - self._delayed(0.016)) / 0.016 if self._timer.isActive() else 0.0
        stretch = min(speed * 0.004, 0.42)
        scale_x = max(0.04, squash_x * (1.0 + stretch))
        scale_y = max(0.04, squash_y / math.sqrt(1.0 + stretch))
        if neu.is_active():
            tok = neu.tokens()
            dark = neu.is_dark(tok)
            light = QColor(tok["neu_light"])
            light.setAlpha(60 if dark else 220)
            soft_ellipse(painter, centre_x - 1.4, centre_y - 1.2,
                         radius * scale_x, radius * scale_y, light, 5.0, layers=5)
            shadow = QColor(tok["neu_shadow"])
            shadow.setAlpha(215 if dark else 125)
            soft_ellipse(painter, centre_x + 0.8, centre_y + 1.5,
                         radius * scale_x, radius * scale_y, shadow, 5.0, layers=6)
        else:
            soft_ellipse(painter, centre_x, centre_y + 1.5, radius * scale_x, radius * scale_y,
                         QColor(0, 0, 0, 70), 5.0, layers=6)
        self._paint_goo(painter, centre_x, centre_y, scale_x, scale_y)

    def _paint_goo(self, painter: QPainter, cx: float, cy: float, sx: float, sy: float) -> None:
        """Bouton étiré et deux gouttes en retard, fusionnés par un trait épais."""
        radius = self._radius
        shapes = [(cx, radius * sx, radius * sy)]
        for factor, delay in ((0.58, 0.045), (0.36, 0.095)):
            delayed = self._delayed(delay)
            over = max(delayed - 1.0, -delayed, 0.0)
            rx = radius * factor * max(0.10, 1.0 - 1.6 * over)
            ry = radius * factor * (1.0 + 1.1 * over)
            shapes.append((self._position(delayed), rx, ry))
        painter.save()
        pen = QPen(QColor(255, 255, 255), max(1.0, radius * 0.14),
                   Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap, Qt.PenJoinStyle.RoundJoin)
        painter.setPen(pen)
        knob = QLinearGradient(0.0, cy - radius, 0.0, cy + radius)
        knob.setColorAt(0.0, QColor("#FFFFFF"))
        knob.setColorAt(1.0, mix("#FFFFFF", token("accent"), 0.16 * clamp01(self._p)))
        painter.setBrush(QBrush(knob))
        for shape_x, rx, ry in shapes:
            painter.drawEllipse(QRectF(shape_x - rx, cy - ry, 2 * rx, 2 * ry))
        painter.restore()


class SwitchRow(QWidget):
    """Libellé et interrupteur sur une ligne ; API d'une case à cocher pour le reste."""

    toggled = Signal(bool)

    def __init__(self, text: str, parent: QWidget | None = None, *,
                 align_right: bool = False, animate_always: bool = False) -> None:
        super().__init__(parent)
        row = QHBoxLayout(self)
        row.setContentsMargins(0, 1, 0, 1)
        row.setSpacing(10)
        self.label = QLabel(text)
        self.label.setTextFormat(Qt.TextFormat.PlainText)
        self.label.setWordWrap(True)
        self.switch = Switch(animate_always=animate_always)
        self.switch.toggled.connect(self.toggled.emit)
        self.switch.setAccessibleName(text)
        # Le libellé d'un réglage aligné à droite occupe la largeur libre : sinon
        # QLabel, qui active le retour à la ligne, se rabat sur la largeur de son mot
        # le plus long et coupe « Réduire les animations » dès 80 %.
        row.addWidget(self.label, 1 if align_right else 0)
        if align_right:
            # Réglages en colonne : tous les interrupteurs s'alignent sur le bord droit.
            row.addWidget(self.switch, 0, Qt.AlignmentFlag.AlignVCenter)
        else:
            # L'interrupteur suit son libellé au lieu d'être repoussé au bord de la ligne.
            row.addWidget(self.switch, 0, Qt.AlignmentFlag.AlignVCenter)
            row.addStretch(1)
        self.setCursor(Qt.CursorShape.PointingHandCursor)

    # ── API de QCheckBox utilisée par les écrans ────────────────────────────
    def isChecked(self) -> bool:  # noqa: N802
        return self.switch.isChecked()

    def setChecked(self, checked: bool) -> None:  # noqa: N802
        self.switch.setChecked(bool(checked))

    def text(self) -> str:
        return self.label.text()

    def setText(self, text: str) -> None:  # noqa: N802
        self.label.setText(text)
        self.switch.setAccessibleName(text)

    def setEnabled(self, enabled: bool) -> None:  # noqa: N802
        super().setEnabled(enabled)
        self.label.setEnabled(enabled)
        self.switch.setEnabled(enabled)
        cursor = Qt.CursorShape.PointingHandCursor if enabled else Qt.CursorShape.ArrowCursor
        self.setCursor(cursor)
        self.switch.setCursor(cursor)

    def setToolTip(self, text: str) -> None:  # noqa: N802
        super().setToolTip(text)
        self.label.setToolTip(text)
        self.switch.setToolTip(text)

    def mouseReleaseEvent(self, event) -> None:  # noqa: N802
        if (event.button() == Qt.MouseButton.LeftButton and self.isEnabled()
                and not self.switch.geometry().contains(event.position().toPoint())):
            self.switch.toggle()
        super().mouseReleaseEvent(event)


# ─────────────────────────────────────────────────────────────────────────────
# Case à cocher : la goutte d'accent remplit le cadre pendant que la coche se trace
# ─────────────────────────────────────────────────────────────────────────────
class CheckBox(QCheckBox):
    """Case à cocher liquide : même ressort que ``Switch``, à l'échelle d'une option.

    La coche se dessine d'un trait pendant qu'une goutte d'accent gonfle depuis le centre
    du cadre ; le dépassement du ressort écrase brièvement la case, comme le pouce de
    l'interrupteur. « Réduire les animations » pose la case immédiatement.
    """

    def __init__(self, text: str = "", parent: QWidget | None = None) -> None:
        super().__init__(text, parent)
        self._p = 1.0 if self.isChecked() else 0.0
        self._from = self._p
        self._target = self._p
        self._clock = QElapsedTimer()
        self._timer = QTimer(self)
        self._timer.setInterval(FRAME_MS)
        self._timer.timeout.connect(self._tick)
        self._apply_metrics()
        self.toggled.connect(self._on_toggled)
        connect_theme(self, self._on_theme)
        connect_theme(self, self.update, "accessibility_changed")

    # ── Géométrie ───────────────────────────────────────────────────────────
    def _apply_metrics(self) -> None:
        self._side = float(scaled(16))                     # côté de la case, comme le QSS
        self._border = float(max(2, scaled(2)))
        self._gap = float(scaled(CHECK_TEXT_GAP))
        self._radius = max(3.0, round(self._side * 0.31))  # $ind_r
        self._box = self._side + 2.0 * self._border

    def _on_theme(self, _name: str = "") -> None:
        self._apply_metrics()
        self.updateGeometry()
        self.update()

    def changeEvent(self, event) -> None:  # noqa: N802
        super().changeEvent(event)
        if event.type() == QEvent.Type.FontChange:
            self.updateGeometry()
            self.update()

    def sizeHint(self) -> QSize:  # noqa: N802
        metrics = QFontMetricsF(self.font())
        text = self.text()
        width = metrics.horizontalAdvance(text) if text else 0.0
        gap = self._gap if text else 0.0
        return QSize(math.ceil(self._box + gap + width) + scaled(2),
                     math.ceil(max(self._box, metrics.height())) + scaled(2))

    def minimumSizeHint(self) -> QSize:  # noqa: N802
        return self.sizeHint()

    def _content_width(self) -> float:
        """Largeur peinte de la case et de son libellé, alignés à gauche du widget."""
        text = self.text()
        width = self._box + (self._gap if text else 0.0)
        if text:
            width += QFontMetricsF(self.font()).horizontalAdvance(text)
        return min(float(self.width()), width + scaled(2))

    def hitButton(self, pos: QPoint) -> bool:  # noqa: N802
        """Zone cliquable sur le contenu peint à gauche, y compris en RTL.

        La case et le libellé sont dessinés depuis le bord gauche dans les deux sens de
        lecture ; la zone cliquable par défaut de QCheckBox suit au contraire le sens RTL et
        se retrouve à droite, loin de la case visible.
        """
        if not self.rect().contains(pos):
            return False
        return 0.0 <= pos.x() <= self._content_width()

    def enterEvent(self, event) -> None:  # noqa: N802
        super().enterEvent(event)
        self.update()

    def leaveEvent(self, event) -> None:  # noqa: N802
        super().leaveEvent(event)
        self.update()

    # ── Animation ───────────────────────────────────────────────────────────
    def _on_toggled(self, checked: bool) -> None:
        if not self.isVisible() or ThemeManager.instance().reduce_motion():
            self._timer.stop()
            self._p = self._target = 1.0 if checked else 0.0
            self.update()
            return
        self._from = self._p
        self._target = 1.0 if checked else 0.0
        self._clock.restart()
        self._timer.start()

    def _value_at(self, seconds: float) -> float:
        if seconds <= 0.0:
            return self._from
        return self._from + (self._target - self._from) * spring(16.0, 0.58, seconds)

    def _tick(self) -> None:
        t = self._clock.elapsed() / 1000.0
        self._p = self._value_at(t)
        if t > SETTLE_S and abs(self._p - self._target) < 0.002:
            self._p = self._target
            self._timer.stop()
        self.update()

    def hideEvent(self, event) -> None:  # noqa: N802
        super().hideEvent(event)
        self._timer.stop()
        self._p = self._target
        self.update()

    # ── Peinture ────────────────────────────────────────────────────────────
    def paintEvent(self, event) -> None:  # noqa: N802
        del event
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        painter.setRenderHint(QPainter.RenderHint.TextAntialiasing)
        enabled = self.isEnabled()
        hovered = enabled and self.underMouse()
        accent = token("accent") if enabled else token("border")
        if hovered and self.isChecked():
            accent = token("accent_hover")

        box = QRectF(0.0, (self.height() - self._box) / 2.0, self._box, self._box)
        inset = box.adjusted(self._border / 2.0, self._border / 2.0,
                             -self._border / 2.0, -self._border / 2.0)
        path = rounded_path(inset, self._radius)

        # Goutte d'accent : un disque gonfle depuis le centre et remplit le cadre.
        neu_on = neu.is_active()
        tok = neu.tokens() if neu_on else None
        painter.save()
        painter.setPen(Qt.PenStyle.NoPen)
        if neu_on:
            fill = QLinearGradient(inset.topLeft(), inset.bottomRight())
            fill.setColorAt(0.0, color(tok["neu_inset_top"]))
            fill.setColorAt(0.55, color(tok["neu_inset"]))
            fill.setColorAt(1.0, color(tok["neu_inset_bottom"]))
            painter.setBrush(QBrush(fill))
        else:
            painter.setBrush(color(token("surface")))
        painter.drawPath(path)
        growth = clamp01(self._p * 1.15)
        if growth > 0.02:
            painter.setClipPath(path)
            radius = box.width() * 0.72 * growth
            painter.setBrush(color(accent))
            painter.drawEllipse(box.center(), radius, radius)
            if growth > 0.04:
                q = clamp01(self._p)
                sheen = QLinearGradient(0.0, box.top(), 0.0, box.bottom())
                sheen.setColorAt(0.0, QColor(255, 255, 255, round(46 * q)))
                sheen.setColorAt(1.0, QColor(0, 0, 0, round(26 * q)))
                painter.setBrush(QBrush(sheen))
                painter.drawPath(path)
        painter.restore()

        # Écrasement du ressort : la case s'étire un instant puis revient.
        painter.save()
        overshoot = abs(self._p - clamp01(self._p))
        if overshoot > 0.001:
            centre = box.center()
            painter.translate(centre)
            painter.scale(1.0 - 0.16 * overshoot, 1.0 + 0.12 * overshoot)
            painter.translate(-centre.x(), -centre.y())

        painter.setBrush(Qt.BrushStyle.NoBrush)
        if neu_on:
            if clamp01(self._p) > 0.4:
                edge = QLinearGradient(box.topLeft(), box.bottomRight())
                edge.setColorAt(0.0, mix(accent, "#ffffff", 0.34))
                edge.setColorAt(0.5, color(accent))
                edge.setColorAt(1.0, mix(accent, "#000000", 0.24))
                painter.setPen(QPen(QBrush(edge), self._border))
            elif hovered:
                painter.setPen(QPen(color(accent), self._border))
            else:
                reverse = False
                painter.setPen(neu.edge_pen(tok, inset.topLeft(), inset.bottomRight(),
                                            self._border, reverse=reverse))
        else:
            rest = token("border") if not enabled else (token("accent") if hovered else token("muted"))
            painter.setPen(QPen(mix(rest, accent, clamp01(self._p)), self._border))
        painter.drawPath(path)

        if clamp01(self._p) > 0.02:
            self._paint_check(painter, box, accent_ink())
        painter.restore()

        if self.hasFocus() and self.property("keyboardFocus"):
            ring = box.adjusted(-1.5, -1.5, 1.5, 1.5)
            neu.paint_focus_ring(painter, ring, self._radius + 2.0, ink=token("focus"))

        text_rect = QRectF(box.right() + self._gap, 0.0,
                           max(0.0, self.width() - box.right() - self._gap),
                           float(self.height()))
        painter.setFont(self.font())
        painter.setPen(color(token("text") if enabled else token("muted")))
        painter.drawText(text_rect, Qt.AlignmentFlag.AlignVCenter | Qt.AlignmentFlag.AlignLeft,
                         self.text())
        painter.end()

    def _paint_check(self, painter: QPainter, box: QRectF, ink: str | None = None) -> None:
        """Coche de la case, tracée progressivement et ressortie à l'échelle."""
        content = box.adjusted(self._border, self._border, -self._border, -self._border)
        scale_k = content.width() / 16.0                     # tracé défini pour une case de 16 px
        a = QPointF(content.left() + 3.6 * scale_k, content.top() + 8.6 * scale_k)
        b = QPointF(content.left() + 6.7 * scale_k, content.top() + 11.6 * scale_k)
        c = QPointF(content.left() + 12.4 * scale_k, content.top() + 4.9 * scale_k)
        draw = ease(clamp01((self._p - 0.12) / 0.78))
        first = math.hypot(b.x() - a.x(), b.y() - a.y())
        second = math.hypot(c.x() - b.x(), c.y() - b.y())
        travelled = draw * (first + second)
        if travelled <= 0.0:
            return

        pop = 0.80 + 0.20 * ease(clamp01(self._p / 0.6)) + 0.08 * bump(self._p, 0.2, 1.0)
        painter.save()
        centre = content.center()
        painter.translate(centre)
        painter.scale(pop, pop)
        painter.translate(-centre.x(), -centre.y())
        pen = QPen(QColor(ink or accent_ink()), max(1.4, 2.4 * scale_k),
                   Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap, Qt.PenJoinStyle.RoundJoin)
        painter.setPen(pen)
        painter.setBrush(Qt.BrushStyle.NoBrush)
        path = QPainterPath(a)
        if travelled <= first:
            path.lineTo(a + (b - a) * (travelled / first))
        else:
            path.lineTo(b)
            path.lineTo(b + (c - b) * ((travelled - first) / second))
        painter.drawPath(path)
        painter.restore()


# ─────────────────────────────────────────────────────────────────────────────
# Sélecteur segmenté : pouce ressorti et libellés en fondu croisé
# ─────────────────────────────────────────────────────────────────────────────
class SegmentedControl(QWidget):
    """Choix exclusif en segments, avec un pouce qui ressort vers le choix fait."""

    currentIndexChanged = Signal(int)
    WHEEL_STEP = 60.0                 # un cran de molette (120) ou un petit geste de trackpad

    def __init__(self, parent: QWidget | None = None, *, fit_width: bool = False) -> None:
        super().__init__(parent)
        self._fit_width = bool(fit_width)
        self.setProperty("focusRing", True)
        self.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        if self._fit_width:
            self.setSizePolicy(QSizePolicy.Policy.Preferred, QSizePolicy.Policy.Fixed)
        else:
            self.setSizePolicy(QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Fixed)
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setMouseTracking(True)
        self._items: list[tuple[str, object]] = []
        self._index = 0
        self._position = 0.0
        self._from = 0.0
        self._target = 0.0
        self._segment = scaled(78)
        self._preferred_segment = self._segment
        self._minimum_segment = scaled(56)
        self._height = scaled(34)
        self._clock = QElapsedTimer()
        self._timer = QTimer(self)
        self._timer.setInterval(FRAME_MS)
        self._timer.timeout.connect(self._tick)
        self._hover_index = -1
        self._hover_paint_index = -1
        self._hover_value = 0.0
        self._hover_pointer = QPointF()
        self._wheel_delta = 0.0
        self._hover_animation = QVariantAnimation(self)
        self._hover_animation.setDuration(200)
        self._hover_animation.setEasingCurve(QEasingCurve.Type.OutCubic)
        self._hover_animation.valueChanged.connect(self._on_hover_frame)
        self._hover_animation.finished.connect(self._on_hover_finished)
        connect_theme(self, self._on_theme)

    # ── Contenu et API de la liste déroulante remplacée ─────────────────────
    def addItem(self, text: str, data: object = None) -> None:  # noqa: N802
        self._items.append((text, data))
        self._apply_metrics()

    def setItemText(self, index: int, text: str) -> None:  # noqa: N802
        """Met à jour un libellé et recalcule la largeur des segments."""
        if not 0 <= index < len(self._items):
            return
        _old_text, data = self._items[index]
        self._items[index] = (text, data)
        self._apply_metrics()
        self.update()

    def itemText(self, index: int) -> str:  # noqa: N802
        return self._items[index][0] if 0 <= index < len(self._items) else ""

    def itemData(self, index: int) -> object:  # noqa: N802
        return self._items[index][1] if 0 <= index < len(self._items) else None

    def count(self) -> int:
        return len(self._items)

    def currentIndex(self) -> int:  # noqa: N802
        return self._index

    def currentData(self) -> object:  # noqa: N802
        return self._items[self._index][1] if self._items else None

    def currentText(self) -> str:  # noqa: N802
        return self._items[self._index][0] if self._items else ""

    def findData(self, data: object) -> int:  # noqa: N802
        for index, (_text, value) in enumerate(self._items):
            if value == data:
                return index
        return -1

    def setCurrentIndex(self, index: int, *, animate: bool = True) -> None:  # noqa: N802
        self._wheel_delta = 0.0
        if not 0 <= index < len(self._items) or index == self._index:
            return
        self._index = index
        if not animate or not self.isVisible() or ThemeManager.instance().reduce_motion():
            self._timer.stop()
            self._position = self._target = float(index)
            self.update()
        else:
            self._from = self._position
            self._target = float(index)
            self._clock.restart()
            self._timer.start()
        self.currentIndexChanged.emit(index)

    # ── Géométrie, horloge, peinture ────────────────────────────────────────
    def _label_font(self, weight: QFont.Weight) -> QFont:
        font = QFont(self.font())
        # Taille calculée à chaque appel : figée à la construction, elle gardait l'échelle
        # de l'ouverture (150 % → 100 %) et les libellés restaient trop grands.
        font.setPixelSize(max(11, round(scaled(13))))
        font.setWeight(weight)
        return font

    def sizeHint(self) -> QSize:  # noqa: N802 - API Qt
        count = max(1, len(self._items))
        return QSize(self._preferred_segment * count, self._height)

    def minimumSizeHint(self) -> QSize:  # noqa: N802 - API Qt
        count = max(1, len(self._items))
        return QSize(self._minimum_segment * count, self._height)

    def _slot_width(self) -> float:
        """Largeur réelle d'un segment, réduite si ``fit_width`` manque de place."""
        if not self._items:
            return float(self._segment)
        if self._fit_width and self.width() > 0:
            return self.width() / len(self._items)
        return float(self._segment)

    def _apply_metrics(self) -> None:
        # Le segment actif est un cran plus appuyé : la largeur doit être calculée avec
        # cette graisse, sinon les libellés longs touchent le bord de la capsule.
        widest = max((QFontMetricsF(self._label_font(SEGMENT_ACTIVE_WEIGHT)).horizontalAdvance(text)
                      for text, _data in self._items), default=0.0)
        preferred = max(scaled(78), round(widest + scaled(30)))
        minimum = min(preferred, max(scaled(56), round(widest + scaled(12))))
        self._preferred_segment = int(preferred)
        # En largeur flexible, le plancher reste bas (44 px à 100 %) : le contrôle peut se
        # resserrer dans une carte étroite ou à grand zoom, et un libellé trop long est
        # tronqué au dessin, au lieu d'élargir la page et d'y créer un défilement horizontal.
        self._minimum_segment = int(scaled(44) if self._fit_width else minimum)
        self._height = scaled(34)
        count = max(1, len(self._items))
        if self._fit_width:
            self.setFixedHeight(self._height)
            self.setMinimumWidth(self._minimum_segment * count)
            self.setMaximumWidth(self._preferred_segment * count)
            if self.isVisible() and self.width() > 0:
                width = max(self._minimum_segment * count,
                            min(self._preferred_segment * count, self.width()))
            else:
                width = self._preferred_segment * count
            self.resize(width, self._height)
            self._segment = max(1, round(width / count))
        else:
            self._segment = self._preferred_segment
            self.setFixedSize(self._segment * count, self._height)
        if not self._timer.isActive():
            self._position = self._target = float(self._index)
        self.updateGeometry()

    def resizeEvent(self, event) -> None:  # noqa: N802 - API Qt
        super().resizeEvent(event)
        if self._fit_width and self._items and self.width() > 0:
            self._segment = max(1, round(self.width() / len(self._items)))

    def _on_theme(self, _name: str = "") -> None:
        self._apply_metrics()
        self.update()

    def _on_hover_frame(self, value: object) -> None:
        self._hover_value = float(value)
        self.update()

    def _on_hover_finished(self) -> None:
        if self._hover_value <= 0.001:
            self._hover_paint_index = -1
            self._hover_value = 0.0
            self.update()

    def _animate_hover(self, target: float) -> None:
        if ThemeManager.instance().reduce_motion():
            self._hover_animation.stop()
            self._hover_value = float(target)
            if target <= 0.0:
                self._hover_paint_index = -1
            self.update()
            return
        self._hover_animation.stop()
        self._hover_animation.setStartValue(self._hover_value)
        self._hover_animation.setEndValue(float(target))
        self._hover_animation.start()

    def _rtl(self) -> bool:
        """Le contrôle se dessine de droite à gauche dans une interface RTL."""
        return self.layoutDirection() == Qt.LayoutDirection.RightToLeft

    def _visual_position(self, index: float) -> float:
        """Position peinte d'un index logique (0 = premier choix, à droite en RTL)."""
        return (len(self._items) - 1 - index) if self._rtl() else index

    def _index_at_slot(self, slot: int) -> int:
        """Index logique d'une case visuelle, de gauche à droite."""
        return (len(self._items) - 1 - slot) if self._rtl() else slot

    def _hover_segment_at(self, x: float) -> int:
        if not self._items or not 0.0 <= x < self.width():
            return -1
        slot = max(0, min(len(self._items) - 1, int(x // self._slot_width())))
        return self._index_at_slot(slot)

    def mouseMoveEvent(self, event) -> None:  # noqa: N802
        index = self._hover_segment_at(event.position().x())
        if index != self._hover_index:
            self._hover_index = index
            if index >= 0:
                self._hover_paint_index = index
                self._animate_hover(1.0)
            else:
                self._animate_hover(0.0)
        self._hover_pointer = event.position()
        self.update()
        super().mouseMoveEvent(event)

    def leaveEvent(self, event) -> None:  # noqa: N802
        self._hover_index = -1
        self._wheel_delta = 0.0
        self._animate_hover(0.0)
        super().leaveEvent(event)

    def hideEvent(self, event) -> None:  # noqa: N802
        self._hover_animation.stop()
        self._hover_index = -1
        self._hover_paint_index = -1
        self._hover_value = 0.0
        self._wheel_delta = 0.0
        super().hideEvent(event)

    def _tick(self) -> None:
        t = self._clock.elapsed() / 1000.0
        self._position = self._from + (self._target - self._from) * spring(16.0, 0.62, t)
        if t > SETTLE_S and abs(self._position - self._target) < 0.002:
            self._position = self._target
            self._timer.stop()
        self.update()

    def showEvent(self, event) -> None:  # noqa: N802
        super().showEvent(event)
        if not self._timer.isActive():
            self._position = self._target = float(self._index)

    def paintEvent(self, event) -> None:  # noqa: N802
        del event
        if not self._items:
            return
        dark = ThemeManager.instance().theme() == "dark"
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        painter.setRenderHint(QPainter.RenderHint.TextAntialiasing)
        neu_on = neu.is_active()
        tok = neu.tokens() if neu_on else None
        track = QRectF(0.5, 0.5, self.width() - 1.0, self.height() - 1.0)
        radius = self.height() / 2.0 - 0.5
        painter.setPen(Qt.PenStyle.NoPen)
        if neu_on:
            neu.paint_well(painter, track, radius, t=tok)
        else:
            painter.setBrush(color(token("surface_sunken")))
            painter.drawRoundedRect(track, radius, radius)

        # Pouce : écrêté dans la piste, liseré clair et ombre courte.
        segment = self._slot_width()
        position = max(0.0, min(float(len(self._items) - 1), self._position))
        visual_position = self._visual_position(position)
        thumb = QRectF(segment * visual_position + 3.0, 3.5,
                       segment - 6.0, self.height() - 7.0)
        if neu_on:
            neu.paint_pill(painter, thumb, thumb.height() / 2.0, t=tok, band=2.0)
        else:
            soft_ellipse(painter, thumb.center().x(), thumb.center().y() + 2.0,
                         thumb.width() / 2.0, thumb.height() / 3.0, QColor(0, 0, 0, 60),
                         6.0, layers=6)
            base = mix(token("surface_alt"), token("text"), 0.12 if dark else 0.04)
            painter.setBrush(mix(base, "#FFFFFF", 0.16 if dark else 0.72))
            painter.drawRoundedRect(thumb, thumb.height() / 2.0, thumb.height() / 2.0)
            painter.setBrush(Qt.BrushStyle.NoBrush)
            painter.setPen(QPen(color(token("border"), 0.45), 1.0))
            painter.drawRoundedRect(thumb.adjusted(0.5, 0.5, -0.5, -0.5),
                                    thumb.height() / 2.0, thumb.height() / 2.0)

        # Reflet de survol : le même halo que les boutons Liquide, limité au segment.
        hover_index = self._hover_paint_index
        if (self._hover_value > 0.01 and 0 <= hover_index < len(self._items)
                and not ThemeManager.instance().reduce_transparency()):
            box = QRectF(segment * self._visual_position(hover_index), 0.0,
                         float(segment), float(self.height()))
            painter.save()
            painter.setClipPath(rounded_path(box.adjusted(2.0, 2.0, -2.0, -2.0), radius - 1.0))
            tint = QColor(255, 255, 255) if dark else QColor(token("text"))
            peak = int((22 if dark else 30) * self._hover_value)
            glow = QRadialGradient(self._hover_pointer, max(box.width(), box.height()) * 0.9)
            glow.setColorAt(0.0, QColor(tint.red(), tint.green(), tint.blue(), peak))
            glow.setColorAt(0.5, QColor(tint.red(), tint.green(), tint.blue(), max(1, peak // 3)))
            glow.setColorAt(1.0, QColor(tint.red(), tint.green(), tint.blue(), 0))
            painter.fillRect(box, QBrush(glow))
            if dark:
                painter.setPen(QPen(QColor(255, 255, 255, int(34 * self._hover_value)), 1.0))
                painter.drawLine(QPointF(box.left() + radius, box.top() + 0.7),
                                 QPointF(box.right() - radius, box.top() + 0.7))
            painter.restore()

        # Libellés : gris régulier → texte un peu plus appuyé à mesure que le pouce arrive.
        for index, (text, _data) in enumerate(self._items):
            contrast = clamp01(1.0 - abs(position - index))
            box = QRectF(segment * self._visual_position(index), 0.0,
                         float(segment), float(self.height()))
            limit = max(0.0, box.width() - scaled(4))
            if contrast < 1.0:
                painter.setOpacity(1.0 - contrast)
                font = self._label_font(SEGMENT_TEXT_WEIGHT)
                painter.setFont(font)
                painter.setPen(color(token("muted")))
                painter.drawText(box, Qt.AlignmentFlag.AlignCenter,
                                 self._fitted_label(text, font, limit))
            if contrast > 0.0:
                painter.setOpacity(contrast)
                font = self._label_font(SEGMENT_ACTIVE_WEIGHT)
                painter.setFont(font)
                painter.setPen(color(token("text")))
                painter.drawText(box, Qt.AlignmentFlag.AlignCenter,
                                 self._fitted_label(text, font, limit))
            painter.setOpacity(1.0)
        if self.hasFocus() and self.property("keyboardFocus") is True:
            neu.paint_focus_ring(painter, QRectF(1.0, 1.0, self.width() - 2.0, self.height() - 2.0),
                                 radius - 1.0, ink=token("focus"))
        painter.end()

    @staticmethod
    def _fitted_label(text: str, font: QFont, limit: float) -> str:
        """Libellé entier si la place suffit, sinon tronqué avec « … »."""
        metrics = QFontMetricsF(font)
        if limit <= 0.0 or metrics.horizontalAdvance(text) <= limit:
            return text
        return metrics.elidedText(text, Qt.TextElideMode.ElideRight, limit)

    def wheelEvent(self, event) -> None:  # noqa: N802
        """Un cran de molette passe au choix suivant ou précédent, sans dépasser les bornes.

        Le geste de trackpad est cumulé avant de changer de choix, pour ne pas sauter
        plusieurs segments sur un petit mouvement. Aux extrémités, l'événement est ignoré
        pour laisser la page défiler.
        """
        delta = float(event.angleDelta().y())
        if delta == 0.0:
            delta = float(event.pixelDelta().y()) * 3.0
        if delta == 0.0 or not self.isEnabled() or len(self._items) <= 1:
            self._wheel_delta = 0.0
            event.ignore()
            return
        step = 1 if delta < 0 else -1
        target = max(0, min(len(self._items) - 1, self._index + step))
        if target == self._index:
            self._wheel_delta = 0.0
            event.ignore()
            return
        self._wheel_delta += delta
        if abs(self._wheel_delta) < self.WHEEL_STEP:
            event.accept()
            return
        self._wheel_delta = 0.0
        self.setCurrentIndex(target)
        event.accept()

    def mousePressEvent(self, event) -> None:  # noqa: N802
        if self._items and event.button() == Qt.MouseButton.LeftButton:
            slot = max(0, min(len(self._items) - 1,
                               int(event.position().x() // self._slot_width())))
            self.setCurrentIndex(self._index_at_slot(slot))
        super().mousePressEvent(event)

    def keyPressEvent(self, event) -> None:  # noqa: N802
        self._wheel_delta = 0.0
        if event.key() in (Qt.Key.Key_Left, Qt.Key.Key_Right):
            # En RTL, la flèche gauche avance dans l'ordre de lecture.
            forward = event.key() == (Qt.Key.Key_Left if self._rtl() else Qt.Key.Key_Right)
            step = 1 if forward else -1
            self.setCurrentIndex(max(0, min(len(self._items) - 1, self._index + step)))
            return
        super().keyPressEvent(event)


class AnimatedButtonStrip(QWidget):
    """Boutons existants avec un pouce qui glisse, sans changer leur forme ni leur survol.

    Le pouce reprend la course ressortie du sélecteur de thèmes ; les boutons restent
    au-dessus, avec leur feuille de style, leur rayon et leur reflet ``LiquidButton``.
    """

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._layout = QHBoxLayout(self)
        # Marge extérieure : les coins du pouce ne touchent pas le bord du widget.
        self._layout.setContentsMargins(1, 1, 1, 1)
        self._layout.setSpacing(4)
        self._buttons: list[QWidget] = []
        self._index = 0
        self._rect = QRectF()
        self._from = QRectF()
        self._to = QRectF()
        self._clock = QElapsedTimer()
        self._timer = QTimer(self)
        self._timer.setInterval(FRAME_MS)
        self._timer.timeout.connect(self._tick)
        self.setSizePolicy(QSizePolicy.Policy.Preferred, QSizePolicy.Policy.Fixed)
        connect_theme(self, self._on_theme)

    def add_button(self, button: QWidget) -> None:
        self._buttons.append(button)
        self._layout.addWidget(button)
        if not self._timer.isActive():
            self._snap()

    def current_index(self) -> int:
        return self._index

    def refresh(self) -> None:
        """Recalcule la largeur après un changement de libellé d'un bouton."""
        self.updateGeometry()
        self._layout.invalidate()
        self._layout.activate()
        if self._timer.isActive():
            target = self._button_rect(self._index)
            if not target.isNull():
                self._to = QRectF(target)
        else:
            self._sync_rect()
        self.update()

    def _button_rect(self, index: int) -> QRectF:
        if not 0 <= index < len(self._buttons):
            return QRectF()
        button = self._buttons[index]
        if button.width() <= 0 or button.height() <= 0:
            return QRectF()
        return QRectF(button.geometry())

    def _snap(self) -> None:
        self._timer.stop()
        target = self._button_rect(self._index)
        self._rect = QRectF(target)
        self._from = QRectF(target)
        self._to = QRectF(target)
        self.update()

    def set_current(self, index: int, *, animate: bool = True) -> None:
        """Déplace le pouce vers le bouton ``index`` avec le ressort des thèmes."""
        if not 0 <= index < len(self._buttons):
            return
        self._index = index
        target = self._button_rect(index)
        if target.isNull():
            self._snap()
            return
        if (not animate or not self.isVisible() or ThemeManager.instance().reduce_motion()
                or self._rect.isNull()):
            self._rect = QRectF(target)
            self._from = QRectF(target)
            self._to = QRectF(target)
            self._timer.stop()
            self.update()
            return
        self._from = QRectF(self._rect)
        self._to = QRectF(target)
        self._clock.restart()
        self._timer.start()
        self.update()

    def _tick(self) -> None:
        t = self._clock.elapsed() / 1000.0
        progress = spring(16.0, 0.62, t)
        self._rect = lerp_rect(self._from, self._to, progress)
        if t > SETTLE_S and abs(progress - 1.0) < 0.002:
            self._rect = QRectF(self._to)
            self._timer.stop()
        self.update()

    def _sync_rect(self) -> None:
        if self._timer.isActive():
            return
        target = self._button_rect(self._index)
        if not target.isNull() and target != self._rect:
            self._rect = QRectF(target)
            self._from = QRectF(target)
            self._to = QRectF(target)

    def _on_theme(self, _name: str = "") -> None:
        self.update()

    def paintEvent(self, event) -> None:  # noqa: N802
        del event
        self._sync_rect()
        if self._rect.isNull() or self._rect.width() <= 2.0:
            return
        dark = ThemeManager.instance().theme() == "dark"
        rect = QRectF(self._rect)
        radius = min(6.0, rect.height() / 2.0)
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        painter.setClipRect(self.rect())
        if neu.is_active():
            neu.paint_raised(painter, rect, radius,
                             band=min(2.2, min(rect.width(), rect.height()) * 0.22))
            painter.end()
            return
        shadow = rect.translated(0.0, 1.2).adjusted(0.2, 0.2, -0.2, 0.0)
        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(QColor(0, 0, 0, 20 if dark else 12))
        painter.drawRoundedRect(shadow, radius, radius)
        base = mix(token("surface_alt"), token("text"), 0.12 if dark else 0.04)
        painter.setBrush(mix(base, "#FFFFFF", 0.16 if dark else 0.72))
        painter.drawRoundedRect(rect, radius, radius)
        painter.setBrush(Qt.BrushStyle.NoBrush)
        painter.setPen(QPen(color(token("border"), 0.45), 1.0))
        painter.drawRoundedRect(rect.adjusted(0.5, 0.5, -0.5, -0.5), radius, radius)
        painter.end()

    def showEvent(self, event) -> None:  # noqa: N802
        super().showEvent(event)
        self._snap()

    def resizeEvent(self, event) -> None:  # noqa: N802
        super().resizeEvent(event)
        if self._timer.isActive():
            target = self._button_rect(self._index)
            if not target.isNull():
                self._to = QRectF(target)
            return
        self._sync_rect()
        self.update()

    def hideEvent(self, event) -> None:  # noqa: N802
        super().hideEvent(event)
        self._timer.stop()


# ─────────────────────────────────────────────────────────────────────────────
# Bulle de valeur : elle accompagne le curseur pendant le glissement
# ─────────────────────────────────────────────────────────────────────────────
def _accent_bubble_style(name: str, *, radius: int, pad_v: int, pad_h: int, weight: int) -> str:
    """Feuille d'une bulle d'accent : aplat accent, encre lisible, biseau neumorphe."""
    accent = token("accent")
    ink = ink_on(accent)
    if neu.is_active():
        edge_light = mix(accent, "#ffffff", 0.34).name()
        edge_dark = mix(accent, "#000000", 0.26).name()
        return (f"QLabel#{name} {{ background-color: {accent}; color: {ink};"
                f" border-radius: {radius}px;"
                f" border-top: 1px solid {edge_light}; border-left: 1px solid {edge_light};"
                f" border-right: 1px solid {edge_dark}; border-bottom: 1px solid {edge_dark};"
                f" padding: {pad_v}px {pad_h}px; font-weight: {weight}; }}")
    return (f"QLabel#{name} {{ background-color: {accent}; color: {ink};"
            f" border-radius: {radius}px; padding: {pad_v}px {pad_h}px; font-weight: {weight}; }}")


class ValueBubble(QLabel):
    """Petite bulle posée au-dessus du curseur, visible pendant le glissement."""

    def __init__(self, parent: QWidget) -> None:
        super().__init__(parent)
        self.setObjectName("ValueBubble")
        self.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents)
        self.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self._apply_theme()
        manager = ThemeManager.instance()
        connect_weak(manager.changed, self, self._apply_theme)
        connect_weak(manager.accessibility_changed, self, self._apply_theme)

    def _apply_theme(self, *_args: object) -> None:
        """Restaure la feuille de la bulle : l'encre suit le contraste de l'accent du kit."""
        self.setStyleSheet(_accent_bubble_style("ValueBubble", radius=scaled(9),
                                                pad_v=scaled(2), pad_h=scaled(8), weight=700))


class _HoldHintBubble(QLabel):
    """Rappel flottant d'un bouton à maintien : « Maintenez le bouton appuyé… »."""

    PAD_V = 5
    PAD_H = 12

    def __init__(self, parent: QWidget) -> None:
        super().__init__(parent)
        self.setObjectName("HoldHintBubble")
        self.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents)
        self.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self._apply_theme()
        manager = ThemeManager.instance()
        connect_weak(manager.changed, self, self._apply_theme)
        connect_weak(manager.accessibility_changed, self, self._apply_theme)

    def _apply_theme(self, *_args: object) -> None:
        self.setStyleSheet(_accent_bubble_style(
            "HoldHintBubble", radius=scaled(9), pad_v=scaled(self.PAD_V),
            pad_h=scaled(self.PAD_H), weight=600))

    def fit(self, max_width: int) -> None:
        """Dimensionne la bulle pour son texte, sur une ligne si la place le permet."""
        self.setMinimumSize(0, 0)
        self.setMaximumSize(QSize(16777215, 16777215))
        self.setWordWrap(False)
        hint = self.sizeHint()
        if hint.width() <= max_width:
            self.setFixedSize(hint)
            return
        self.setWordWrap(True)
        self.setFixedWidth(max_width)
        height = self.heightForWidth(max_width)
        self.setFixedHeight(height if height > 0 else self.sizeHint().height())


class _BubbleLink(QObject):
    """Crée la bulle au premier glissement et la cache quand le curseur disparaît."""

    def __init__(self, slider: QSlider, formatter) -> None:
        super().__init__(slider)
        self._slider = slider
        self._formatter = formatter
        self._bubble: ValueBubble | None = None

    def _ensure(self) -> ValueBubble:
        if self._bubble is None:
            self._bubble = ValueBubble(self._slider.window())
        return self._bubble

    def show(self) -> None:
        bubble = self._ensure()
        bubble.setText(str(self._formatter()))
        self._position(bubble)
        bubble.show()
        bubble.raise_()

    def follow(self, _value: int) -> None:
        if self._bubble is not None and self._bubble.isVisible():
            self._bubble.setText(str(self._formatter()))
            self._position(self._bubble)

    def hide(self) -> None:
        if self._bubble is not None:
            self._bubble.hide()

    def _position(self, bubble: ValueBubble) -> None:
        slider = self._slider
        window = slider.window()
        option = QStyleOptionSlider()
        slider.initStyleOption(option)
        handle = slider.style().subControlRect(
            QStyle.ComplexControl.CC_Slider, option, QStyle.SubControl.SC_SliderHandle, slider)
        hint = bubble.sizeHint()
        bubble.resize(max(hint.width(), scaled(34)), hint.height())
        centre = slider.mapTo(window, handle.center())
        top = slider.mapTo(window, QPoint(0, handle.top())).y()
        x = max(0, min(window.width() - bubble.width(), centre.x() - bubble.width() // 2))
        bubble.move(x, max(0, top - bubble.height() - scaled(3)))

    def eventFilter(self, obj, event) -> bool:  # noqa: N802
        if obj is self._slider and event.type() in (QEvent.Type.Hide, QEvent.Type.UngrabMouse):
            self.hide()
        return False


def attach_value_bubble(slider: QSlider, formatter) -> _BubbleLink:
    """Colle une bulle de valeur au curseur ; elle suit le pouce pendant le glissement."""
    link = _BubbleLink(slider, formatter)
    slider.sliderPressed.connect(link.show)
    slider.valueChanged.connect(link.follow)
    slider.sliderReleased.connect(link.hide)
    slider.installEventFilter(link)
    return link


# ─────────────────────────────────────────────────────────────────────────────
# Bouton Copier : balayage puis face « Copié », retour à l'état de repos
# ─────────────────────────────────────────────────────────────────────────────
class CopyFeedbackButton(LiquidButton):
    """Bouton d'action dont la face devient « Copié » après une copie réussie."""

    HOLD_MS = 1100

    def __init__(self, text: str, parent: QWidget | None = None, *,
                 copied_text: str | None = None) -> None:
        super().__init__(text, parent)
        self._base_text = text
        self._copied_text = copied_text or self.tr("Copié")
        self._base_icon: QIcon = self.icon()
        self._sweep = 0.0
        self._sweep_anim = QVariantAnimation(self)
        self._sweep_anim.setStartValue(0.0)
        self._sweep_anim.setEndValue(1.0)
        self._sweep_anim.setDuration(380)
        self._sweep_anim.valueChanged.connect(self._on_sweep)
        self._restore_timer = QTimer(self)
        self._restore_timer.setSingleShot(True)
        self._restore_timer.timeout.connect(self._restore)
        self.clicked.connect(self._start_feedback)

    def sizeHint(self):  # noqa: N802
        hint = super().sizeHint()
        width = max(self.fontMetrics().horizontalAdvance(self._base_text),
                    self.fontMetrics().horizontalAdvance(self._copied_text) + scaled(22))
        hint.setWidth(hint.width() + max(0, width - self.fontMetrics().horizontalAdvance(
            self._base_text)))
        return hint

    def _start_feedback(self) -> None:
        self._restore_timer.stop()
        self._restore_timer.start(self.HOLD_MS)
        if ThemeManager.instance().reduce_motion():
            self._switch_face()
            return
        self._sweep = 0.0
        self._sweep_anim.stop()
        self._sweep_anim.start()
        QTimer.singleShot(110, self._switch_face)

    def _switch_face(self) -> None:
        if not self._restore_timer.isActive():
            return
        self.setText(self._copied_text)
        if icons.available("check"):
            self.setIcon(icons.icon("check", "text", scaled(16)))

    def _on_sweep(self, value: object) -> None:
        self._sweep = float(value)
        self.update()

    def _restore(self) -> None:
        self.setText(self._base_text)
        self.setIcon(self._base_icon)
        self._sweep = 0.0
        self._sweep_anim.stop()
        self.update()

    def paintEvent(self, event) -> None:  # noqa: N802
        super().paintEvent(event)
        if not 0.0 < self._sweep < 1.0:
            return
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        painter.setClipPath(_radius(QRectF(self.rect()).adjusted(0.5, 0.5, -0.5, -0.5),
                                    scaled(8)))
        band = self.width() * 0.45
        x = -band + (self.width() + 2 * band) * ease(self._sweep)
        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(color(token("accent"), 0.35 * math.sin(math.pi * self._sweep)))
        painter.drawRect(QRectF(x - band / 2.0, 0.0, band, float(self.height())))
        painter.end()


def _button_icon_ink(kind: str) -> QColor:
    """Encre d'une icône de bouton : sur son fond plein, sinon couleur du texte."""
    if kind in FILLED_BUTTON_KINDS:
        if kind == "primary":
            manager = ThemeManager.instance()
            return QColor(ink_on(glass_style(manager.theme(), kit=manager.kit())["action"]))
        return QColor(ink_on(token(kind)))
    return QColor(token("text"))


class _HoldHint(QObject):
    """Rappel affiché après un clic trop bref sur un bouton à maintien.

    Possède la bulle, son minuteur et son placement : au-dessus du bouton, ou en dessous
    quand la fenêtre manque de place. Le rappel suit le bouton et la fenêtre tant qu'il
    reste visible ; le bouton ne garde que son état de peinture (``is_active``).
    """

    MARGIN = 6
    GAP = 8

    def __init__(self, button: HoldConfirmButton, text: str) -> None:
        super().__init__(button)
        self._button = button
        self._text = text
        self._bubble: _HoldHintBubble | None = None
        self._active = False
        self._timer = QTimer(self)
        self._timer.setSingleShot(True)
        self._timer.timeout.connect(self.dismiss)
        button.installEventFilter(self)

    def is_active(self) -> bool:
        return self._active

    def _ensure_bubble(self) -> _HoldHintBubble | None:
        """Crée la bulle dans la fenêtre du bouton (jamais rognée par sa propre boîte)."""
        host = self._button.window()
        if host is None:
            return None
        bubble = self._bubble
        if bubble is not None and not isValid(bubble):
            bubble = None
            self._bubble = None
        if bubble is not None and bubble.parentWidget() is not host:
            old_host = bubble.parentWidget()
            if old_host is not None:
                old_host.removeEventFilter(self)
            bubble.deleteLater()
            bubble = None
            self._bubble = None
        if bubble is None:
            bubble = _HoldHintBubble(host)
            host.installEventFilter(self)
            self._bubble = bubble
        return bubble

    def _fit(self, bubble: _HoldHintBubble) -> None:
        bubble.setText(self._text)
        bubble.ensurePolished()
        host = bubble.parentWidget()
        if host is None:
            return
        bubble.fit(max(scaled(80), host.width() - 2 * scaled(self.MARGIN)))

    def _place(self, bubble: _HoldHintBubble) -> None:
        host = bubble.parentWidget()
        if host is None:
            return
        margin = scaled(self.MARGIN)
        gap = scaled(self.GAP)
        origin = self._button.mapTo(host, QPoint(0, 0))
        button = QRect(origin, self._button.size())
        x = button.center().x() - bubble.width() // 2
        x = max(margin, min(host.width() - bubble.width() - margin, x))
        above = button.top() - bubble.height() - gap
        below = button.bottom() + 1 + gap
        if above >= margin:
            y = above
        elif below + bubble.height() <= host.height() - margin:
            y = below
        else:
            y = max(margin, min(host.height() - bubble.height() - margin, above))
        bubble.move(x, y)

    def show(self) -> bool:
        """Affiche le rappel ; renvoie faux si le bouton ne peut pas le montrer."""
        if not self._button.isVisible() or not self._button.isEnabled():
            return False
        bubble = self._ensure_bubble()
        if bubble is None:
            return False
        self._active = True
        self._fit(bubble)
        self._place(bubble)
        bubble.show()
        bubble.raise_()
        self._timer.start(self._button.HOLD_HINT_MS)
        self._button.update()
        return True

    def dismiss(self) -> None:
        """Retire le rappel (fin du délai, nouvel appui, masquage…)."""
        self._timer.stop()
        if self._bubble is not None and isValid(self._bubble):
            self._bubble.hide()
        if self._active:
            self._active = False
            self._button.update()

    def refresh(self) -> None:
        """Remesure et replace le rappel (thème, zoom, direction) sans relancer son minuteur."""
        bubble = self._bubble
        if not self._active or bubble is None or not isValid(bubble):
            return
        self._fit(bubble)
        self._place(bubble)
        self._button.update()

    def eventFilter(self, watched: object, event: QEvent) -> bool:  # noqa: N802
        if (self._active and event.type() in (QEvent.Type.Move, QEvent.Type.Resize)
                and (watched is self._button
                     or (self._bubble is not None and isValid(self._bubble)
                         and watched is self._bubble.parentWidget()))):
            self.refresh()
        return super().eventFilter(watched, event)


# ─────────────────────────────────────────────────────────────────────────────
# Bouton à maintien : un appui long confirme l'action, un clic bref l'annule
# ─────────────────────────────────────────────────────────────────────────────
class HoldConfirmButton(LiquidButton):
    """Bouton d'action importante : maintenir appuyé pour confirmer.

    Un clic bref ne déclenche rien : le bouton se remplit pendant ``hold_ms``
    millisecondes et émet ``clicked`` une seule fois quand le maintien est complet.
    Relâcher avant la fin annule : la progression déjà faite revient animée à zéro et
    un rappel s'affiche (contour d'accent et bulle « Maintenez le bouton appuyé pour
    confirmer. ») pour montrer qu'il faut maintenir.
    Le clavier (Espace, Entrée) suit la même règle ; ``click()`` reste immédiat pour
    les tests et les technologies d'assistance. Les signaux ``pressed`` et ``released``
    de QPushButton ne sont pas émis : seul ``clicked`` compte après un maintien complet.
    Avec « Réduire les animations », la progression avance par paliers discrets au lieu
    d'un balayage fluide, le retour est immédiat et le rappel reste fixe (sans animation).
    """

    HOLD_MS = 1000
    HOLD_HINT_MS = 2600
    REWIND_MS = 600
    MIN_REWIND_MS = 300
    ICON_SIZE = 18
    _MIRRORED_ICONS = {"arrow-left": "arrow-right", "arrow-right": "arrow-left"}

    def __init__(self, *args: object, hold_ms: int | None = None,
                 **kwargs: object) -> None:
        super().__init__(*args, **kwargs)
        self._hold_ms = max(1, int(hold_ms if hold_ms is not None else self.HOLD_MS))
        self._hold_progress = 0.0
        self._holding = False
        self._hold_origin: str | None = None
        self._hold_clock = QElapsedTimer()
        self._hold_timer = QTimer(self)
        self._hold_timer.setInterval(FRAME_MS)
        self._hold_timer.timeout.connect(self._tick_hold)
        self._rewind_timer = QTimer(self)
        self._rewind_timer.setInterval(FRAME_MS)
        self._rewind_timer.timeout.connect(self._tick_rewind)
        self._rewind_clock = QElapsedTimer()
        self._rewind_from = 0.0
        self._rewind_ms = self.MIN_REWIND_MS
        self._action_icon = ""
        self._hold_hint_text = self.tr("Maintenez le bouton appuyé pour confirmer.")
        self._hint = _HoldHint(self, self._hold_hint_text)
        connect_theme(self, self._on_hold_theme)
        connect_theme(self, self._on_hold_theme, "accessibility_changed")
        self.setToolTip(self._hold_hint_text)
        self.setAccessibleDescription(self._hold_hint_text)

    # ── Icône ──────────────────────────────────────────────────────────────
    def set_action_icon(self, name: str) -> None:
        """Pose une icône SVG assortie au bouton, reconvertie à chaque changement de thème."""
        self._action_icon = name
        self._refresh_action_icon()

    def _refresh_action_icon(self, *_args: object) -> None:
        if not self._action_icon:
            return
        name = self._action_icon
        if self.layoutDirection() == Qt.LayoutDirection.RightToLeft:
            name = self._MIRRORED_ICONS.get(name, name)
        side = scaled(self.ICON_SIZE)
        self.setIconSize(QSize(side, side))
        kind = str(self.property("kind") or "secondary")
        self.setIcon(icons.icon(name, _button_icon_ink(kind), side))

    def _on_hold_theme(self, *_args: object) -> None:
        self._refresh_action_icon()
        self._hint.refresh()

    # ── Rappel de maintien ──────────────────────────────────────────────────
    def is_hold_hint_visible(self) -> bool:
        """Vrai quand le rappel « maintenir le clic » est affiché après un clic bref."""
        return self._hint.is_active()

    # ── Maintien ────────────────────────────────────────────────────────────
    def _start_hold(self, origin: str) -> None:
        if not self.isEnabled() or self._holding:
            return
        self._rewind_timer.stop()
        self._hint.dismiss()
        if origin == "mouse" and self.focusPolicy() != Qt.FocusPolicy.NoFocus:
            self.setFocus(Qt.FocusReason.MouseFocusReason)
        self._holding = True
        self._hold_origin = origin
        self._hold_progress = 0.0
        self._hold_clock.restart()
        reduced = ThemeManager.instance().reduce_motion()
        self._hold_timer.setInterval(max(FRAME_MS, self._hold_ms // 4) if reduced else FRAME_MS)
        self._hold_timer.start()
        self.setDown(True)
        self.update()

    def _tick_hold(self) -> None:
        if not self._holding:
            self._hold_timer.stop()
            return
        elapsed = self._hold_clock.elapsed()
        if elapsed >= self._hold_ms:
            self._complete_hold()
            return
        self._hold_progress = clamp01(elapsed / self._hold_ms)
        self.update()

    def _complete_hold(self) -> None:
        if not self._holding:
            return
        self._hold_timer.stop()
        self._holding = False
        self._hold_progress = 1.0
        self.setDown(False)
        self._hint.dismiss()
        self.update()
        self.click()

    def _cancel_hold(self, *, rewind: bool = False) -> None:
        self._hold_timer.stop()
        self._rewind_timer.stop()
        self._holding = False
        self._hold_origin = None
        if self.isDown():
            self.setDown(False)
        progress = clamp01(self._hold_progress)
        if (rewind and progress > 0.001 and self.isVisible()
                and not ThemeManager.instance().reduce_motion()):
            self._rewind_from = progress
            self._rewind_ms = max(self.MIN_REWIND_MS, round(self.REWIND_MS * progress))
            self._rewind_clock.restart()
            self._rewind_timer.start()
        else:
            self._hold_progress = 0.0
        self.update()

    def _tick_rewind(self) -> None:
        elapsed = self._rewind_clock.elapsed()
        if elapsed >= self._rewind_ms:
            self._rewind_timer.stop()
            self._hold_progress = 0.0
        else:
            ratio = clamp01(elapsed / float(self._rewind_ms))
            self._hold_progress = self._rewind_from * (1.0 - ease(ratio))
        self.update()

    def _release_hold(self, origin: str) -> bool:
        """Relâchement : complète si la durée est atteinte, sinon annule et montre le rappel."""
        if self._hold_origin != origin:
            return False
        if self._holding:
            self._hold_progress = clamp01(self._hold_clock.elapsed() / self._hold_ms)
        completed = self._hold_progress >= 1.0
        if completed:
            if self._holding:
                self._complete_hold()
            self._cancel_hold()
        else:
            self._cancel_hold(rewind=True)
            if self._hint.show():
                # Les lecteurs d'écran n'ont pas de repère visuel : on annonce le rappel.
                QAccessible.updateAccessibility(
                    QAccessibleAnnouncementEvent(self, self._hold_hint_text))
        return True

    def mousePressEvent(self, event) -> None:  # noqa: N802
        if event.button() == Qt.MouseButton.LeftButton and self.isEnabled():
            self._start_hold("mouse")
            event.accept()
            return
        super().mousePressEvent(event)

    def mouseDoubleClickEvent(self, event) -> None:  # noqa: N802
        if event.button() == Qt.MouseButton.LeftButton and self.isEnabled():
            self._start_hold("mouse")
            event.accept()
            return
        super().mouseDoubleClickEvent(event)

    def mouseReleaseEvent(self, event) -> None:  # noqa: N802
        if event.button() == Qt.MouseButton.LeftButton and self._release_hold("mouse"):
            event.accept()
            return
        super().mouseReleaseEvent(event)

    def mouseMoveEvent(self, event) -> None:  # noqa: N802
        if (self._holding and self._hold_origin == "mouse"
                and not self.rect().contains(event.position().toPoint())):
            self._cancel_hold()
        super().mouseMoveEvent(event)

    def leaveEvent(self, event) -> None:  # noqa: N802
        if self._holding and self._hold_origin == "mouse":
            self._cancel_hold()
        super().leaveEvent(event)

    def keyPressEvent(self, event) -> None:  # noqa: N802
        if event.key() in (Qt.Key.Key_Space, Qt.Key.Key_Return, Qt.Key.Key_Enter):
            if not event.isAutoRepeat() and self.isEnabled():
                self._start_hold("key")
            event.accept()
            return
        super().keyPressEvent(event)

    def keyReleaseEvent(self, event) -> None:  # noqa: N802
        if event.key() in (Qt.Key.Key_Space, Qt.Key.Key_Return, Qt.Key.Key_Enter):
            if not event.isAutoRepeat():
                self._release_hold("key")
            event.accept()
            return
        super().keyReleaseEvent(event)

    def focusOutEvent(self, event) -> None:  # noqa: N802
        # Annule aussi un maintien déjà accompli : quand l'action ouvre une boîte
        # modale, le relâchement est reçu par la boîte et le bouton garderait sinon
        # son remplissage complet au retour.
        if self._holding or self._hold_progress > 0.0:
            self._cancel_hold()
        self._hint.dismiss()
        super().focusOutEvent(event)

    def hideEvent(self, event) -> None:  # noqa: N802
        self._cancel_hold()
        self._hint.dismiss()
        super().hideEvent(event)

    def changeEvent(self, event) -> None:  # noqa: N802
        if event.type() == QEvent.Type.EnabledChange and not self.isEnabled():
            self._cancel_hold()
            self._hint.dismiss()
        elif event.type() == QEvent.Type.LayoutDirectionChange:
            if self._action_icon:
                self._refresh_action_icon()
            self._hint.refresh()
        super().changeEvent(event)

    # ── Peinture ────────────────────────────────────────────────────────────
    def paintEvent(self, event) -> None:  # noqa: N802
        progress = clamp01(self._hold_progress)
        hint = self._hint.is_active()
        if progress <= 0.001 and not hint:
            super().paintEvent(event)
            return
        kind = str(self.property("kind") or "secondary")
        filled = kind in FILLED_BUTTON_KINDS
        ink = QColor(_button_icon_ink(kind)) if filled else QColor()
        # Sur un fond plein, le voile de progression et le rappel prennent le sens
        # opposé à l'encre (sombre sous une encre claire, clair sous une encre
        # sombre) : le fond s'écarte de l'encre au lieu de s'en rapprocher. Ils sont
        # peints sous le libellé, qui garde ainsi son encre pleine : un voile posé
        # par-dessus le texte ferait tomber le contraste du bouton plein rouge.
        light_ink = filled and ink.lightness() > 127
        painter = QStylePainter(self)
        option = QStyleOptionButton()
        self.initStyleOption(option)
        painter.drawControl(QStyle.ControlElement.CE_PushButtonBevel, option)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        frame = QRectF(self.rect()).adjusted(0.5, 0.5, -0.5, -0.5)
        radius = max(1.0, float(scaled(6)))
        painter.setClipPath(_radius(frame, radius))
        if progress > 0.001:
            width = frame.width() * progress
            rtl = self.layoutDirection() == Qt.LayoutDirection.RightToLeft
            fill = QRectF(frame.right() - width if rtl else frame.left(),
                          frame.top(), width, frame.height())
            painter.setPen(Qt.PenStyle.NoPen)
            if filled:
                painter.setBrush(QColor(0, 0, 0, 52) if light_ink else QColor(255, 255, 255, 52))
                edge = QColor(255, 255, 255, 165) if light_ink else QColor(0, 0, 0, 120)
            else:
                painter.setBrush(color(token("accent"), 0.30))
                edge = color(token("accent"), 0.85)
            painter.drawRect(fill)
            painter.setPen(QPen(edge, max(2.0, float(scaled(2)))))
            x = fill.left() if rtl else fill.right()
            painter.drawLine(QPointF(x, frame.top()), QPointF(x, frame.bottom()))
        if hint:
            stroke = max(2.0, float(scaled(2)))
            if filled:
                tint = (QColor(0, 0, 0, 44) if light_ink else QColor(255, 255, 255, 44))
                ring = ink
            else:
                accent = token("accent")
                tint = color(accent, 0.14)
                ring = color(accent, 1.0)
            painter.setPen(Qt.PenStyle.NoPen)
            painter.setBrush(tint)
            painter.drawRect(frame)
            inset = stroke / 2.0
            painter.setBrush(Qt.BrushStyle.NoBrush)
            painter.setPen(QPen(ring, stroke))
            painter.drawRoundedRect(frame.adjusted(inset, inset, -inset, -inset),
                                    max(1.0, radius - inset), max(1.0, radius - inset))
        painter.setClipping(False)
        painter.drawControl(QStyle.ControlElement.CE_PushButtonLabel, option)
        painter.end()
        self._paint_sheen()


class ContextCancelButton(HoldConfirmButton):
    """Bouton d'annulation contextuel rouge, révélé par une capsule qui s'ouvre.

    Utilisé à droite de la barre de progression de l'analyse du son. Le maintien
    reste nécessaire pour confirmer, comme pour le bouton Annuler de la barre
    d'actions.
    """

    REVEAL_MS = 300
    _UNBOUNDED_WIDTH = (1 << 24) - 1

    def __init__(self, text: str = "", parent: QWidget | None = None) -> None:
        super().__init__(text, parent)
        self.setProperty("kind", "danger")
        self._reveal_anim: QVariantAnimation | None = None
        self._reveal_effect: QGraphicsOpacityEffect | None = None

    def reveal(self) -> None:
        """Affiche le bouton en déployant sa largeur et son opacité."""
        self._clear_reveal()
        self.setAccessibleName(self.text())
        self.ensurePolished()
        full_width = max(1, self.sizeHint().width())
        if ThemeManager.instance().reduce_motion():
            self.show()
            return
        self.setMaximumWidth(0)
        self._reveal_effect = QGraphicsOpacityEffect(self)
        self._reveal_effect.setOpacity(0.0)
        self.setGraphicsEffect(self._reveal_effect)
        self.show()
        anim = QVariantAnimation(self)
        anim.setDuration(self.REVEAL_MS)
        anim.setStartValue(0.0)
        anim.setEndValue(1.0)
        anim.valueChanged.connect(lambda value, width=full_width: self._apply_reveal(value, width))
        anim.finished.connect(self._finish_reveal)
        self._reveal_anim = anim
        anim.start()

    def _apply_reveal(self, value: object, full_width: int) -> None:
        progress = ease(clamp01(float(value)))
        if self._reveal_effect is not None:
            self._reveal_effect.setOpacity(progress)
        self.setMaximumWidth(max(1, round(full_width * progress)))

    def _finish_reveal(self) -> None:
        self._reveal_anim = None
        self.setMaximumWidth(self._UNBOUNDED_WIDTH)
        if self._reveal_effect is not None:
            self.setGraphicsEffect(None)
            self._reveal_effect = None

    def _clear_reveal(self) -> None:
        if self._reveal_anim is not None:
            self._reveal_anim.stop()
            self._reveal_anim = None
        if self._reveal_effect is not None:
            self.setGraphicsEffect(None)
            self._reveal_effect = None
        self.setMaximumWidth(self._UNBOUNDED_WIDTH)

    def hideEvent(self, event) -> None:  # noqa: N802 - API Qt
        self._clear_reveal()
        super().hideEvent(event)


# ─────────────────────────────────────────────────────────────────────────────
# Bouton de lancement : un clic arme un compte à rebours de 10 secondes
# ─────────────────────────────────────────────────────────────────────────────
class CountdownButton(LiquidButton):
    """Bouton d'action qui attend 10 secondes avant de lancer le traitement.

    Un clic (souris, clavier, raccourci ou ``click()``) ne déclenche pas l'action
    tout de suite : une icône circulaire animée affiche le temps restant et son
    chiffre. Maintenir le bouton appuyé pendant le décompte l'annule ; un clic
    pendant le décompte l'annule aussi. À la fin, ``clicked`` est émis une fois.
    Un bouton désactivé ou masqué annule le décompte.
    """

    COUNTDOWN_MS = 10_000
    ICON_SIZE = 22
    countdownStarted = Signal()
    countdownCancelled = Signal()
    countdownFinished = Signal()

    def __init__(self, *args: object, countdown_ms: int | None = None,
                 **kwargs: object) -> None:
        super().__init__(*args, **kwargs)
        self._countdown_ms = max(1, int(countdown_ms if countdown_ms is not None
                                       else self.COUNTDOWN_MS))
        self._countdown_active = False
        self._countdown_elapsed_ms = 0
        self._countdown_clock = QElapsedTimer()
        self._before_countdown: Callable[[], bool] | None = None
        self._base_icon = QIcon()
        self._action_icon = ""
        self._fit_width: int | None = None
        self._idle_description = ""
        self._announced_seconds = -1
        self._swallow_mouse_release = False
        self._countdown_timer = QTimer(self)
        self._countdown_timer.setTimerType(Qt.TimerType.PreciseTimer)
        self._countdown_timer.timeout.connect(self._tick_countdown)
        self.setIconSize(QSize(scaled(self.ICON_SIZE), scaled(self.ICON_SIZE)))
        hint = self.tr("Cliquez pour lancer dans 10 secondes. Cliquez à nouveau ou maintenez "
                       "le bouton appuyé pour annuler le compte à rebours.")
        self.setToolTip(hint)
        self.setAccessibleDescription(hint)
        self.setIcon(self._blank_icon())
        connect_theme(self, self._on_countdown_theme)
        connect_theme(self, self._on_countdown_accessibility, "accessibility_changed")

    # ── État ────────────────────────────────────────────────────────────────
    def is_counting_down(self) -> bool:
        return self._countdown_active

    def set_before_countdown(self, callback: Callable[[], bool] | None) -> None:
        """Vérification appelée avant d'armer le décompte ; ``False`` l'annule."""
        self._before_countdown = callback

    def countdown_remaining_ms(self) -> int:
        if not self._countdown_active:
            return 0
        return max(0, self._countdown_ms - self._countdown_elapsed_ms)

    def countdown_fraction(self) -> float:
        """Part du décompte encore restante, lue à l'instant présent (0 à 1)."""
        if not self._countdown_active:
            return 0.0
        remaining = self._countdown_ms - self._countdown_clock.elapsed()
        return clamp01(remaining / float(self._countdown_ms))

    def countdown_seconds(self) -> int:
        """Secondes affichées dans le cercle du décompte, arrondies vers le haut."""
        if not self._countdown_active:
            return 0
        remaining = max(0.0, self._countdown_ms - self._countdown_clock.elapsed())
        return max(1, math.ceil(remaining / 1000.0))

    def setIcon(self, icon: QIcon) -> None:  # noqa: N802 - API Qt
        """Mémorise l'icône de repos ; le décompte garde la sienne à l'écran."""
        self._base_icon = QIcon(icon)
        if not getattr(self, "_countdown_active", False):
            super().setIcon(icon)

    def _blank_icon(self) -> QIcon:
        """Icône transparente : réserve la place de l'anneau pour éviter tout décalage."""
        side = max(16, scaled(self.ICON_SIZE))
        pixmap = QPixmap(side, side)
        pixmap.fill(Qt.GlobalColor.transparent)
        return QIcon(pixmap)

    def set_action_icon(self, name: str) -> None:
        """Pose une icône SVG assortie au bouton, reconvertie à chaque changement de thème."""
        self._action_icon = name
        self.setIcon(icons.icon(name, self._icon_ink(), scaled(self.ICON_SIZE)))

    def action_icon_name(self) -> str:
        """Nom Azimut de l'icône d'action (vide si le bouton n'en a pas)."""
        return self._action_icon

    def set_fit_width(self, width: int | None) -> None:
        """Élargit temporairement le bouton (capsule de traitement), ou ``None`` pour sa taille naturelle.

        La largeur demandée ne réduit jamais le bouton sous sa largeur de repos : elle
        sert uniquement à lui faire de la place pour un libellé plus long que le sien.
        """
        value = None if width is None else max(0, int(width))
        if value == self._fit_width:
            return
        self._fit_width = value
        self.updateGeometry()

    def fit_width(self) -> int | None:
        """Largeur imposée par ``set_fit_width`` (``None`` si le bouton suit son libellé)."""
        return self._fit_width

    def idle_width(self) -> int:
        """Largeur naturelle du bouton, hors élargissement temporaire."""
        return super().sizeHint().width()

    def sizeHint(self) -> QSize:  # noqa: N802 - API Qt
        hint = super().sizeHint()
        if self._fit_width is not None and self._fit_width > hint.width():
            hint.setWidth(self._fit_width)
        return hint

    def _theme_action_icon(self) -> QIcon | None:
        if not self._action_icon:
            return None
        return icons.icon(self._action_icon, self._icon_ink(), scaled(self.ICON_SIZE))

    def _configure_countdown_timer(self) -> None:
        reduced = ThemeManager.instance().reduce_motion()
        step = max(FRAME_MS, self._countdown_ms // 10)
        self._countdown_timer.setInterval(step if reduced else FRAME_MS)

    def start_countdown(self) -> None:
        """Arme le décompte par programme (après un choix de dossier, par exemple)."""
        self._start_countdown()

    def _start_countdown(self) -> None:
        if not self.isEnabled() or self._countdown_active:
            return
        if self._before_countdown is not None and not self._before_countdown():
            return
        self._countdown_active = True
        self._countdown_elapsed_ms = 0
        self._idle_description = self.accessibleDescription()
        self._announced_seconds = -1
        self._countdown_clock.restart()
        self._configure_countdown_timer()
        self._update_countdown_icon()
        self._countdown_timer.start()
        self.countdownStarted.emit()

    def _end_countdown(self) -> None:
        if not self._countdown_active:
            return
        self._countdown_timer.stop()
        self._countdown_active = False
        self._countdown_elapsed_ms = 0
        if self.isDown():
            self.setDown(False)
        self.setAccessibleDescription(self._idle_description)
        self._announced_seconds = -1
        super().setIcon(self._base_icon)
        self.update()

    def cancel_countdown(self) -> None:
        if not self._countdown_active:
            return
        self._end_countdown()
        self.countdownCancelled.emit()

    def _finish_countdown(self) -> None:
        if not self._countdown_active:
            return
        self._end_countdown()
        self.countdownFinished.emit()
        super().click()

    def _tick_countdown(self) -> None:
        if not self._countdown_active:
            self._countdown_timer.stop()
            return
        elapsed = int(self._countdown_clock.elapsed())
        if elapsed >= self._countdown_ms:
            self._finish_countdown()
            return
        self._countdown_elapsed_ms = elapsed
        self._update_countdown_icon()

    # ── Icône circulaire : anneau restant + chiffre ─────────────────────────
    def _icon_ink(self) -> QColor:
        return _button_icon_ink(str(self.property("kind") or "secondary"))

    def _timer_icon(self, fraction: float, seconds: int) -> QIcon:
        side = max(16, scaled(self.ICON_SIZE))
        ratio = 2
        canvas = side * ratio
        image = QImage(canvas, canvas, QImage.Format.Format_ARGB32_Premultiplied)
        image.fill(Qt.GlobalColor.transparent)
        painter = QPainter(image)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        painter.setRenderHint(QPainter.RenderHint.TextAntialiasing, True)
        painter.scale(canvas / float(side), canvas / float(side))
        stroke = max(1.5, side * 0.085)
        inset = stroke / 2.0 + 0.4
        ring = QRectF(inset, inset, side - 2.0 * inset, side - 2.0 * inset)
        ink = self._icon_ink()
        track = QColor(ink)
        track.setAlpha(78)
        painter.setPen(QPen(track, stroke))
        painter.setBrush(Qt.BrushStyle.NoBrush)
        painter.drawEllipse(ring)
        remaining = clamp01(fraction)
        if remaining > 0.002:
            arc_pen = QPen(ink, stroke)
            arc_pen.setCapStyle(Qt.PenCapStyle.RoundCap)
            painter.setPen(arc_pen)
            painter.drawArc(ring, 90 * 16, int(-360 * 16 * remaining))
        digit_px = max(6, int(round(side * (0.33 if seconds >= 10 else 0.42))))
        font = QFont()
        font.setPixelSize(digit_px)
        font.setWeight(QFont.Weight.Bold)
        painter.setFont(font)
        painter.setPen(ink)
        painter.drawText(ring, Qt.AlignmentFlag.AlignCenter, str(seconds))
        painter.end()
        pixmap = QPixmap.fromImage(image)
        pixmap.setDevicePixelRatio(float(ratio))
        return QIcon(pixmap)

    def _update_countdown_icon(self) -> None:
        if not self._countdown_active:
            return
        remaining = max(0, self._countdown_ms - self._countdown_clock.elapsed())
        fraction = clamp01(remaining / float(self._countdown_ms))
        seconds = max(1, math.ceil(remaining / 1000.0))
        super().setIcon(self._timer_icon(fraction, seconds))
        if seconds != self._announced_seconds:
            self._announced_seconds = seconds
            announcement = self.tr("Temps restant : {seconds} s").format(seconds=seconds)
            self.setAccessibleDescription(announcement)
            QAccessible.updateAccessibility(QAccessibleAnnouncementEvent(self, announcement))

    def _on_countdown_theme(self, *_args: object) -> None:
        side = scaled(self.ICON_SIZE)
        self.setIconSize(QSize(side, side))
        themed = self._theme_action_icon()
        if themed is not None:
            if self._countdown_active:
                self._base_icon = themed
            else:
                super().setIcon(themed)
                self._base_icon = QIcon(themed)
        if self._countdown_active:
            self._update_countdown_icon()

    def _on_countdown_accessibility(self) -> None:
        if not self._countdown_active:
            return
        self._configure_countdown_timer()
        self._update_countdown_icon()

    # ── Activation : clic, clavier, raccourci ───────────────────────────────
    def click(self) -> None:
        if self._countdown_active:
            self.cancel_countdown()
            return
        if self.isEnabled():
            self._start_countdown()

    def _is_activation_key(self, key: Qt.Key) -> bool:
        return key in (Qt.Key.Key_Space, Qt.Key.Key_Return, Qt.Key.Key_Enter)

    def mousePressEvent(self, event) -> None:  # noqa: N802
        if event.button() == Qt.MouseButton.LeftButton and self.isEnabled():
            if self._countdown_active:
                # Maintenir le bouton appuyé annule le décompte ; le relâchement
                # est absorbé pour ne pas relancer un nouveau décompte.
                self.cancel_countdown()
                self._swallow_mouse_release = True
                super().mousePressEvent(event)
                event.accept()
                return
            self._swallow_mouse_release = False
        super().mousePressEvent(event)

    def mouseReleaseEvent(self, event) -> None:  # noqa: N802
        if event.button() == Qt.MouseButton.LeftButton:
            if self._swallow_mouse_release:
                self._swallow_mouse_release = False
                self.setDown(False)
                event.accept()
                return
            if (self.isEnabled() and self.isDown()
                    and self.rect().contains(event.position().toPoint())):
                self.setDown(False)
                self._start_countdown()
                event.accept()
                return
        self._swallow_mouse_release = False
        super().mouseReleaseEvent(event)

    def mouseDoubleClickEvent(self, event) -> None:  # noqa: N802
        if event.button() == Qt.MouseButton.LeftButton and self.isEnabled():
            if self._countdown_active:
                self.cancel_countdown()
                self._swallow_mouse_release = True
                event.accept()
                return
            self.mousePressEvent(event)
            return
        super().mouseDoubleClickEvent(event)

    def keyPressEvent(self, event) -> None:  # noqa: N802
        if self._is_activation_key(event.key()):
            if not event.isAutoRepeat() and self.isEnabled():
                if self._countdown_active:
                    self.cancel_countdown()
                else:
                    self._start_countdown()
            event.accept()
            return
        super().keyPressEvent(event)

    def keyReleaseEvent(self, event) -> None:  # noqa: N802
        if self._is_activation_key(event.key()):
            event.accept()
            return
        super().keyReleaseEvent(event)

    def event(self, event: QEvent) -> bool:  # noqa: N802 - API Qt
        if event.type() == QEvent.Type.Shortcut and self.isEnabled():
            if self._countdown_active:
                self.cancel_countdown()
            else:
                self._start_countdown()
            event.accept()
            return True
        return super().event(event)

    def hideEvent(self, event) -> None:  # noqa: N802
        self._swallow_mouse_release = False
        self.cancel_countdown()
        super().hideEvent(event)

    def changeEvent(self, event) -> None:  # noqa: N802
        if event.type() == QEvent.Type.EnabledChange and not self.isEnabled():
            self._swallow_mouse_release = False
            self.cancel_countdown()
        super().changeEvent(event)
