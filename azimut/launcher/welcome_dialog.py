"""Écran d'accueil du premier lancement : un parcours en quatre étapes.

L'accueil apparaît avant la fenêtre principale, une seule fois : la préférence
``welcome_seen`` est posée quand le parcours se termine ou qu'il est ignoré ; fermer la
fenêtre par son bouton système, en revanche, quitte Azimut sans le démarrer. Les
réglages sont appliqués à chaud, ce qui sert de prévisualisation réelle : le thème, les
icônes et les animations changent sous les yeux de l'utilisateur, et la langue est
installée immédiatement pour que la suite d'Azimut s'ouvre déjà dans la langue choisie.

Le parcours reprend les codes d'un premier démarrage soigné : une étape par écran,
un indicateur de progression, des transitions glissées et un aperçu vivant de chaque
choix. « Retour » et « Suivant » permettent de revenir sur une étape ; « Ignorer »
ferme l'accueil sans rien bloquer.
"""
from __future__ import annotations

from enum import Enum

from PySide6.QtCore import (
    QAbstractAnimation,
    QCoreApplication,
    QEasingCurve,
    QEvent,
    QParallelAnimationGroup,
    QPoint,
    QPointF,
    QPropertyAnimation,
    QRectF,
    QSize,
    QTimer,
    QVariantAnimation,
    Qt,
    Signal,
)
from PySide6.QtGui import QColor, QFont, QPainter, QPen, QPixmap
from PySide6.QtWidgets import (
    QApplication,
    QComboBox,
    QGraphicsOpacityEffect,
    QGridLayout,
    QHBoxLayout,
    QLabel,
    QPushButton,
    QScrollArea,
    QSizePolicy,
    QVBoxLayout,
    QWidget,
)

from azimut import __version__
from azimut.core import i18n
from azimut.core.module_spec import ModuleSpec
from azimut.core.prefs import KITS, STYLES, Preferences
from azimut.launcher.registry import discover
from azimut.ui import icons
from azimut.ui import neumorphism as neu
from azimut.ui.controls import NoWheelComboBox, SegmentedControl, SelectionPreview, SwitchRow
from azimut.ui.glass import GlassDialog
from azimut.ui.icon_motion import DemoLoop
from azimut.ui.motion import mix_hex
from azimut.ui.preferences_dialog import pending_suffix
from azimut.ui.theme import (ThemeManager, connect_weak, kit_display_name, scaled,
                             style_display_name, token)
from azimut.ui.widgets import Card, DialogHeader

# Clé de préférence : l'accueil n'est proposé qu'une fois, même s'il est fermé sans
# parcourir les étapes (un utilisateur qui l'ignore ne doit pas le revoir à chaque lancement).
WELCOME_KEY = "welcome_seen"


def welcome_needed(prefs: Preferences | None = None) -> bool:
    """Vrai si l'accueil n'a pas encore été vu sur cette installation."""
    return not bool((prefs or Preferences.instance()).get(WELCOME_KEY, False))


class WelcomeOutcome(Enum):
    """Suite à donner au lancement une fois l'accueil traité."""

    START = "start"    # rien à montrer, ou parcouru / ignoré : démarrer Azimut
    QUIT = "quit"      # croix de la fenêtre : quitter sans démarrer Azimut


def show_welcome_if_needed(prefs: Preferences | None = None, *,
                           force: bool = False) -> WelcomeOutcome:
    """Affiche l'accueil modal au premier lancement et dit quoi faire ensuite.

    ``force`` permet de le revoir volontairement (option ``--welcome``) sans effacer
    le marqueur : un lancement normal ensuite reste silencieux. Fermer l'accueil par
    le bouton système de la fenêtre renvoie ``QUIT`` : Azimut ne démarre pas.
    """
    prefs = prefs or Preferences.instance()
    if not force and not welcome_needed(prefs):
        return WelcomeOutcome.START
    dialog = WelcomeDialog(prefs=prefs)
    dialog.exec()
    outcome = WelcomeOutcome.QUIT if dialog.quit_requested() else WelcomeOutcome.START
    dialog.deleteLater()
    return outcome


class _AnimatedPreviewIcon(QLabel):
    """Pictogramme de l'aperçu, animé par boucles pour montrer le thème d'icônes.

    L'utilisateur n'a pas à deviner qu'il faut survoler l'icône : une courte boucle part
    toutes les quelques secondes. « Réduire les animations » ou un pack d'icônes fixe
    (Papicons, Solar, Vadivam) fige immédiatement le dessin.
    """

    SIDE = 52
    ICON = 34

    def __init__(self, name: str, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._name = name
        self._base = QPixmap()
        self.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self._loop = DemoLoop(self, lambda: self._base, self.setPixmap,
                              lambda: self._name, reload=self._refresh)
        self._refresh()

    def _refresh(self, *_args: object) -> None:
        """Redessine l'icône dans le thème courant (couleur, jeu d'icônes, zoom)."""
        self.setFixedSize(scaled(self.SIDE), scaled(self.SIDE))
        self._base = (icons.pixmap(self._name, scaled(self.ICON), "accent")
                      if icons.available(self._name) else QPixmap())
        self.setPixmap(self._base)

    def is_animating(self) -> bool:
        """Vrai si la boucle de démonstration est active (utile aux tests et au diagnostic)."""
        return self._loop.is_animating()

    def set_name(self, name: str) -> None:
        """Change l'outil montré sans reconstruire le widget."""
        if name == self._name:
            return
        self._name = name
        self._refresh()


class _ToolTile(Card):
    """Tuile d'outil : le nom et la phrase de rôle suffisent, il n'y a rien à cliquer."""

    def __init__(self, spec: ModuleSpec, parent: QWidget | None = None) -> None:
        super().__init__("", parent, glass=True)
        self.spec = spec
        self.setAccessibleName(spec.name)


class _ThemeIcon(QLabel):
    """Petit pictogramme qui se retinte, se redimensionne et s'anime par boucles.

    Sa boucle suit le battement commun des icônes de l'accueil : toutes s'animent
    ensemble, au même rythme.
    """

    def __init__(self, name: str, side: int = 26, icon_size: int = 18,
                 parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._name = name
        self._side = side
        self._icon_size = icon_size
        self._base = QPixmap()
        self.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self._loop = DemoLoop(self, lambda: self._base, self.setPixmap,
                              lambda: self._name, reload=self.refresh)
        self.refresh()

    def refresh(self, *_args: object) -> None:
        self.setFixedSize(scaled(self._side), scaled(self._side))
        self._base = (icons.pixmap(self._name, scaled(self._icon_size), "accent")
                      if icons.available(self._name) else QPixmap())
        self.setPixmap(self._base)

    def is_animating(self) -> bool:
        """Vrai si la boucle de démonstration est active (utile aux tests)."""
        return self._loop.is_animating()

    def set_name(self, name: str) -> None:
        """Change le pictogramme sans recréer le widget."""
        if name == self._name:
            return
        self._name = name
        self.refresh()


class _StepStack(QWidget):
    """Pile de pages avec glissement horizontal et fondu à l'entrée.

    Un ``QStackedWidget`` cacherait l'ancienne page avant l'animation. Ici les deux pages
    restent visibles le temps du glissement, puis l'ancienne est masquée : la transition
    reste légère et ne dépend d'aucun effet de fenêtre.
    """

    transitionFinished = Signal()
    DURATION_MS = 280

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._pages: list[QWidget] = []
        self._index = -1
        self._pending_index = -1
        self._group: QParallelAnimationGroup | None = None
        self._heights: list[int] = []
        self._measured_width = 0
        # La pile ne doit pas s'étirer au-delà de sa page la plus haute : sinon la
        # fenêtre garde une grande zone vide et les pages se répartissent dedans.
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Maximum)
        self.setObjectName("WelcomeStepStack")

    # ── Pages ────────────────────────────────────────────────────────────────
    def add_page(self, page: QWidget) -> None:
        page.setParent(self)
        page.hide()
        self._pages.append(page)

    def current_index(self) -> int:
        return self._index

    def page_count(self) -> int:
        return len(self._pages)

    def page_at(self, index: int) -> QWidget:
        return self._pages[index]

    def is_animating(self) -> bool:
        return (self._group is not None
                and self._group.state() == QAbstractAnimation.State.Running)

    # ── Hauteur ──────────────────────────────────────────────────────────────
    @staticmethod
    def _page_height(page: QWidget, width: int) -> int:
        width = max(1, width)
        # Une page encore cachée n'a jamais reçu sa largeur finale : son sizeHint
        # surestime alors la hauteur (texte non replié, grille étroite). On lui donne
        # cette largeur avant de mesurer, sans la montrer.
        if page.width() != width:
            page.setGeometry(0, 0, width, max(1, page.height()))
            for child in page.findChildren(QWidget):
                if child.layout() is not None:
                    child.layout().invalidate()
                    child.layout().activate()
            if page.layout() is not None:
                page.layout().invalidate()
                page.layout().activate()
        try:
            height = page.heightForWidth(width)
        except (TypeError, RuntimeError):
            height = -1
        if height <= 0:
            height = page.sizeHint().height()
        # ``heightForWidth`` d'un QWidget à mise en page verticale peut sous-estimer
        # les cartes à hauteur minimale : le sizeHint sert de garde-fou.
        return max(height, page.sizeHint().height(), page.minimumSizeHint().height())

    @staticmethod
    def _natural_height(page: QWidget, width: int) -> int:
        """Somme des éléments visibles d'une page, sans les étirements.

        Le ``sizeHint`` d'une page qui n'a pas encore été affichée peut gonfler à cause
        des textes non repliés et des grilles restées étroites. La somme des éléments,
        après application de la largeur, suit mieux la hauteur réelle.
        """
        page.setGeometry(0, 0, max(1, width), max(1000, page.height()))
        layout = page.layout()
        if layout is None:
            return page.sizeHint().height()
        layout.activate()
        margins = layout.contentsMargins()
        total = margins.top() + margins.bottom()
        count = 0
        for index in range(layout.count()):
            item = layout.itemAt(index)
            if item is None:
                continue
            height = item.sizeHint().height()
            if item.spacerItem() is not None and height <= 0:
                continue
            if height <= 0 and item.widget() is not None:
                height = item.widget().sizeHint().height()
            total += max(0, height)
            count += 1
        if count > 1:
            total += layout.spacing() * (count - 1)
        return max(1, total)

    def heightForWidth(self, width: int) -> int:  # noqa: N802 - API Qt
        if not self._pages:
            return 0
        if self._heights:
            return max(self._heights)
        return max(self._page_height(page, width) for page in self._pages)

    def measure_pages(self, width: int) -> None:
        """Mesure chaque page à sa largeur réelle, puis fige la hauteur commune.

        Les pages cachées n'ont pas encore replié leurs textes ni leurs grilles. On les
        affiche un instant sous une opacité nulle pour obtenir leur vraie hauteur, puis
        on les cache de nouveau. La hauteur commune évite les sauts de fenêtre entre
        les étapes et les barres de défilement inutiles.
        """
        width = max(1, int(width))
        if not self._pages or width <= 1:
            return
        current = self._index
        heights: list[int] = []
        for page in self._pages:
            # Une page déjà affichée le reste : la cacher puis la remontrer pour la
            # mesurer coupait les animations en cours (interrupteur, icônes du thème).
            was_visible = page.isVisible()
            if not was_visible:
                effect = QGraphicsOpacityEffect(page)
                effect.setOpacity(0.0)
                page.setGraphicsEffect(effect)
                page.show()
                page.raise_()
            page.setGeometry(0, 0, width, max(1000, page.height()))
            if page.layout() is not None:
                page.layout().activate()
            heights.append(_StepStack._natural_height(page, width))
            if not was_visible:
                page.hide()
                page.setGraphicsEffect(None)
        self._heights = heights
        self._measured_width = width
        height = max(heights)
        self.setFixedHeight(height)
        for page in self._pages:
            page.setGeometry(0, 0, width, height)
        if 0 <= current < len(self._pages):
            self._index = current
            self._pages[current].show()
        self.updateGeometry()

    def hasHeightForWidth(self) -> bool:  # noqa: N802 - API Qt
        return True

    def sizeHint(self) -> QSize:  # noqa: N802 - API Qt
        width = self.width() if self.width() > 0 else 640
        return QSize(width, self.heightForWidth(width))

    def minimumSizeHint(self) -> QSize:  # noqa: N802 - API Qt
        width = self.width() if self.width() > 0 else 640
        return QSize(0, self.heightForWidth(width))

    def refresh_layout(self) -> None:
        """Recalcule la hauteur après un changement de largeur ou de répartition."""
        self.updateGeometry()
        for page in self._pages:
            page.setGeometry(0, 0, self.width(), self.height())

    def resizeEvent(self, event) -> None:  # noqa: N802 - API Qt
        super().resizeEvent(event)
        if self.is_animating():
            self._settle_transition()
        for page in self._pages:
            page.setGeometry(0, 0, self.width(), self.height())
        self.updateGeometry()

    # ── Transition ───────────────────────────────────────────────────────────
    def set_current(self, index: int, *, animate: bool = True) -> None:
        if not self._pages:
            return
        index = max(0, min(index, len(self._pages) - 1))
        if index == self._index:
            return
        if self._group is not None:
            self._settle_transition()

        if (self._index < 0 or not animate or not self.isVisible()
                or self.width() <= 0 or self.height() <= 0):
            if 0 <= self._index < len(self._pages):
                self._pages[self._index].hide()
            self._index = index
            self._pending_index = -1
            page = self._pages[index]
            page.setGeometry(0, 0, self.width(), self.height())
            page.show()
            self.updateGeometry()
            self.transitionFinished.emit()
            return

        old = self._pages[self._index]
        new = self._pages[index]
        direction = 1 if index > self._index else -1
        if self.layoutDirection() == Qt.LayoutDirection.RightToLeft:
            direction = -direction
        self._pending_index = index
        width = max(1, self.width())
        height = max(1, self.height())

        old.setGeometry(0, 0, width, height)
        old.show()
        new.setGeometry(0, 0, width, height)
        new.move(direction * width, 0)
        new.show()
        new.raise_()

        effect = QGraphicsOpacityEffect(new)
        effect.setOpacity(0.15)
        new.setGraphicsEffect(effect)

        group = QParallelAnimationGroup(self)
        new_pos = QPropertyAnimation(new, b"pos", group)
        new_pos.setStartValue(QPoint(direction * width, 0))
        new_pos.setEndValue(QPoint(0, 0))
        new_pos.setDuration(self.DURATION_MS)
        new_pos.setEasingCurve(QEasingCurve.Type.OutCubic)
        old_pos = QPropertyAnimation(old, b"pos", group)
        old_pos.setStartValue(QPoint(0, 0))
        old_pos.setEndValue(QPoint(-direction * width, 0))
        old_pos.setDuration(self.DURATION_MS)
        old_pos.setEasingCurve(QEasingCurve.Type.OutCubic)
        fade = QPropertyAnimation(effect, b"opacity", group)
        fade.setStartValue(0.15)
        fade.setEndValue(1.0)
        fade.setDuration(self.DURATION_MS)
        fade.setEasingCurve(QEasingCurve.Type.OutCubic)
        group.addAnimation(new_pos)
        group.addAnimation(old_pos)
        group.addAnimation(fade)
        group.finished.connect(
            lambda old_page=old, new_page=new, target=index: self._finish_transition(
                old_page, new_page, target))
        self._group = group
        group.start()

    def _finish_transition(self, old: QWidget, new: QWidget, index: int) -> None:
        if self._group is not None:
            self._group.deleteLater()
        self._group = None
        self._pending_index = -1
        old.hide()
        new.setGraphicsEffect(None)
        self._index = index
        new.setGeometry(0, 0, self.width(), self.height())
        self.updateGeometry()
        self.transitionFinished.emit()

    def _settle_transition(self) -> None:
        """Termine immédiatement une transition interrompue (redimensionnement)."""
        if self._group is None:
            return
        target = self._pending_index
        self._group.stop()
        self._group.deleteLater()
        self._group = None
        self._pending_index = -1
        if target < 0:
            return
        for page in self._pages:
            page.hide()
            page.setGraphicsEffect(None)
        page = self._pages[target]
        self._index = target
        page.setGeometry(0, 0, self.width(), self.height())
        page.show()
        self.updateGeometry()
        self.transitionFinished.emit()


class _ThemeSwatches(QWidget):
    """Trois pastilles de la palette : fond, surface et accent du thème courant."""

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setFixedHeight(scaled(62))
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        manager = ThemeManager.instance()
        connect_weak(manager.changed, self, self._refresh)
        connect_weak(manager.accessibility_changed, self, self._refresh)

    def sizeHint(self) -> QSize:  # noqa: N802 - API Qt
        return QSize(scaled(240), scaled(62))

    def _refresh(self, *_args: object) -> None:
        self.setFixedHeight(scaled(62))
        self.updateGeometry()
        self.update()

    def paintEvent(self, event) -> None:  # noqa: N802 - API Qt
        del event
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        gap = scaled(8)
        width = (self.width() - 2 * gap) / 3
        height = self.height() - scaled(8)
        radius = scaled(6)
        for index, color_name in enumerate(("bg", "surface", "accent")):
            rect = QRectF(index * (width + gap), scaled(4), width, height)
            painter.setPen(QPen(QColor(token("border")), 1))
            painter.setBrush(QColor(token(color_name)))
            painter.drawRoundedRect(rect, radius, radius)
            painter.setPen(Qt.PenStyle.NoPen)
            line = QColor(token("surface" if color_name == "bg" else "text"))
            line.setAlpha(110)
            painter.setBrush(line)
            painter.drawRoundedRect(
                QRectF(rect.left() + scaled(8), rect.top() + scaled(8),
                       rect.width() * 0.45, scaled(4)), scaled(2), scaled(2))


class _StepDots(QWidget):
    """Indicateur d'étapes : points et pastille active animée."""

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._count = 0
        self._current = 0
        self._position = 0.0
        self._anim = QVariantAnimation(self)
        self._anim.setDuration(260)
        self._anim.setEasingCurve(QEasingCurve.Type.OutCubic)
        self._anim.valueChanged.connect(self._on_value)
        self.setFixedHeight(scaled(22))
        self.setSizePolicy(QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Fixed)
        manager = ThemeManager.instance()
        connect_weak(manager.changed, self, self._refresh)
        connect_weak(manager.accessibility_changed, self, self._refresh)

    def set_count(self, count: int) -> None:
        self._count = max(0, int(count))
        self._current = max(0, min(self._current, self._count - 1)) if self._count else 0
        self._position = float(self._current)
        self.setFixedWidth(self._natural_width())
        self.update()

    def current(self) -> int:
        return self._current

    def set_current(self, index: int, *, animate: bool = True) -> None:
        if self._count <= 0:
            return
        index = max(0, min(int(index), self._count - 1))
        self._current = index
        target = float(index)
        self._anim.stop()
        if not animate or not self.isVisible() or ThemeManager.instance().reduce_motion():
            self._position = target
            self.update()
            return
        self._anim.setStartValue(float(self._position))
        self._anim.setEndValue(target)
        self._anim.start()

    def _on_value(self, value: object) -> None:
        try:
            self._position = float(value)
        except (TypeError, ValueError):
            return
        self.update()

    def _refresh(self, *_args: object) -> None:
        self.setFixedHeight(scaled(22))
        self.setFixedWidth(self._natural_width())
        self.update()

    def _natural_width(self) -> int:
        if self._count <= 0:
            return scaled(6)
        return (self._count - 1) * scaled(20) + scaled(24)

    def paintEvent(self, event) -> None:  # noqa: N802 - API Qt
        del event
        if self._count <= 0:
            return
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        painter.setPen(Qt.PenStyle.NoPen)
        dot = scaled(6)
        gap = scaled(20)
        active_width = scaled(24)
        total = (self._count - 1) * gap + dot
        start = (self.width() - total) / 2
        centers = [start + index * gap + dot / 2 for index in range(self._count)]
        if self.layoutDirection() == Qt.LayoutDirection.RightToLeft:
            centers.reverse()

        for index, center in enumerate(centers):
            color = QColor(token("accent") if index < self._current else token("border"))
            if index < self._current:
                color.setAlpha(175)
            painter.setBrush(color)
            painter.drawEllipse(QPoint(round(center), self.height() // 2), dot // 2, dot // 2)

        position = max(0.0, min(self._position, float(self._count - 1)))
        left = int(position)
        right = min(left + 1, self._count - 1)
        center = centers[left] + (centers[right] - centers[left]) * (position - left)
        active = QColor(token("focus"))
        painter.setBrush(active)
        half = active_width / 2
        painter.drawRoundedRect(
            QRectF(center - half, (self.height() - dot) / 2, active_width, dot),
            dot / 2, dot / 2)


class _ThemePreview(QWidget):
    """Petite fenêtre dessinée avec les jetons du thème : fond, surfaces et accent."""

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setMinimumHeight(scaled(148))
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        manager = ThemeManager.instance()
        connect_weak(manager.changed, self, self._refresh)
        connect_weak(manager.accessibility_changed, self, self._refresh)

    def _refresh(self, *_args: object) -> None:
        self.setMinimumHeight(scaled(148))
        self.updateGeometry()
        self.update()

    def sizeHint(self) -> QSize:  # noqa: N802 - API Qt
        return QSize(scaled(320), scaled(148))

    def minimumSizeHint(self) -> QSize:  # noqa: N802 - API Qt
        return QSize(scaled(220), scaled(148))

    def changeEvent(self, event) -> None:  # noqa: N802 - API Qt
        super().changeEvent(event)
        if event.type() == QEvent.Type.LayoutDirectionChange:
            self.update()

    def paintEvent(self, event) -> None:  # noqa: N802 - API Qt
        del event
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        rect = QRectF(self.rect()).adjusted(0.5, 0.5, -0.5, -0.5)
        radius = scaled(11)
        neu_on = neu.is_active()
        tok = neu.tokens() if neu_on else None
        if neu_on:
            painter.setPen(Qt.PenStyle.NoPen)
            painter.setBrush(QColor(tok["neu_base"]))
            painter.drawRoundedRect(rect, radius, radius)
            painter.setBrush(Qt.BrushStyle.NoBrush)
            painter.setPen(neu.edge_pen(tok, rect.topLeft(), rect.bottomRight(), 1.0))
            painter.drawRoundedRect(rect, radius, radius)
        else:
            painter.setPen(QPen(QColor(token("border")), 1))
            painter.setBrush(QColor(token("bg")))
            painter.drawRoundedRect(rect, radius, radius)

        rtl = self.layoutDirection() == Qt.LayoutDirection.RightToLeft
        total_width = float(self.width())

        def mirror_rect(area: QRectF) -> QRectF:
            return QRectF(total_width - area.right(), area.top(), area.width(), area.height())

        inset = scaled(12)
        inner = rect.adjusted(inset, scaled(10), -inset, -inset)
        bar_height = scaled(20)
        bar = QRectF(inner.left(), inner.top(), inner.width(), bar_height)
        painter.setPen(Qt.PenStyle.NoPen)
        if neu_on:
            neu.paint_raised(painter, bar, scaled(5), t=tok,
                             band=min(scaled(2.0), bar.height() * 0.22))
        else:
            painter.setBrush(QColor(token("surface_sunken")))
            painter.drawRoundedRect(bar, scaled(5), scaled(5))

        dot = scaled(5)
        dot_y = bar.center().y()
        for offset, color_name in enumerate(("primary", "success", "border")):
            painter.setBrush(QColor(token(color_name)))
            dot_x = bar.left() + scaled(11) + offset * scaled(12)
            if rtl:
                dot_x = total_width - dot_x
            painter.drawEllipse(QPointF(dot_x, dot_y), dot / 2, dot / 2)

        side_width = inner.width() * 0.30
        side = QRectF(inner.left(), bar.bottom() + scaled(8), side_width,
                      inner.bottom() - bar.bottom() - scaled(8))
        main_left = side.right() + scaled(9)
        main = QRectF(main_left, side.top(), inner.right() - main_left, side.height())
        if rtl:
            side = mirror_rect(side)
            main = mirror_rect(main)
        if neu_on:
            neu.paint_raised(painter, side, scaled(6), t=tok,
                             band=min(scaled(2.6), min(side.width(), side.height()) * 0.12))
        else:
            painter.setBrush(QColor(token("surface")))
            painter.drawRoundedRect(side, scaled(6), scaled(6))
        painter.setBrush(QColor(token("muted")))
        for line in range(3):
            painter.drawRoundedRect(
                QRectF(side.left() + scaled(8), side.top() + scaled(9) + line * scaled(11),
                       side.width() - scaled(16), scaled(4)), scaled(2), scaled(2))

        if neu_on:
            neu.paint_raised(painter, main, scaled(6), t=tok,
                             band=min(scaled(2.6), min(main.width(), main.height()) * 0.10))
        else:
            painter.setBrush(QColor(token("surface")))
            painter.drawRoundedRect(main, scaled(6), scaled(6))

        painter.setBrush(QColor(token("accent")))
        accent_square = QRectF(main.left() + scaled(9), main.top() + scaled(9),
                               scaled(7), scaled(7))
        if rtl:
            accent_square = mirror_rect(accent_square)
        painter.drawRoundedRect(accent_square, scaled(3), scaled(3))
        painter.setBrush(QColor(token("text")))
        title_bar = QRectF(main.left() + scaled(21), main.top() + scaled(10),
                           main.width() * 0.42, scaled(5))
        if rtl:
            title_bar = mirror_rect(title_bar)
        painter.drawRoundedRect(title_bar, scaled(2), scaled(2))
        painter.setBrush(QColor(token("muted")))
        for line in range(3):
            width = main.width() * (0.72 - line * 0.08)
            line_x = (main.right() - scaled(9) - width if rtl
                      else main.left() + scaled(9))
            painter.drawRoundedRect(
                QRectF(line_x, main.top() + scaled(25) + line * scaled(10),
                       width, scaled(4)), scaled(2), scaled(2))

        button = QRectF(main.left() + scaled(9), main.bottom() - scaled(23), scaled(54),
                        scaled(14))
        if rtl:
            button = mirror_rect(button)
        if neu_on:
            accent = token("focus")
            neu.paint_raised(painter, button, scaled(4), t=tok, band=0.0, shadows=False,
                             colors=(mix_hex(accent, "#ffffff", 0.12), accent,
                                     mix_hex(accent, "#000000", 0.10)))
        else:
            painter.setBrush(QColor(token("focus")))
            painter.drawRoundedRect(button, scaled(4), scaled(4))
        painter.setBrush(QColor(token("surface")))
        painter.drawRoundedRect(
            QRectF(button.left() + scaled(8), button.center().y() - scaled(2),
                   button.width() - scaled(16), scaled(4)), scaled(2), scaled(2))


class WelcomeDialog(GlassDialog):
    """Accueil du premier lancement : parcours en quatre étapes, appliqué en direct."""

    def __init__(self, prefs: Preferences | None = None, specs: list[ModuleSpec] | None = None,
                 parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._prefs = prefs or Preferences.instance()
        self._theme = ThemeManager.instance()
        self.specs = sorted(specs if specs is not None else discover(),
                            key=lambda spec: (spec.order, spec.id))
        self._language = (i18n.normalize_language(self._prefs.get("language", i18n.AUTO))
                          or i18n.AUTO)
        self._marked_seen = False
        self._quit_requested = False
        self._closing_window = False
        self._current_step = 0
        self._initial_focus_done = False
        self._narrow_layout: bool | None = None
        self._tool_columns = 0
        self._tool_icons: list[_ThemeIcon] = []
        self._tool_taglines: list[tuple[ModuleSpec, QLabel]] = []
        self._tool_tiles: list[_ToolTile] = []
        self._pages: list[QWidget] = []
        self._page_titles: list[QLabel] = []
        self._page_subtitles: list[QLabel] = []
        self._two_columns: list[tuple[QGridLayout, QWidget, QWidget]] = []
        self._language_timer = QTimer(self)
        self._language_timer.setSingleShot(True)
        self._language_timer.timeout.connect(self._retranslate)

        self.setWindowTitle(self.tr("Bienvenue dans Azimut"))
        self.setModal(True)
        self._build()
        self._retranslate()
        connect_weak(self._theme.changed, self, self._refresh_icons)
        connect_weak(self._theme.accessibility_changed, self, self._refresh_icons)
        self._apply_responsive_layout(force=True)
        self._fit_welcome()
        self.step_stack.refresh_layout()

    # ── Construction ─────────────────────────────────────────────────────────
    def _build(self) -> None:
        root = QVBoxLayout(self)
        root.setContentsMargins(0, 0, 0, 0)
        root.setSpacing(0)

        self.scroll = QScrollArea()
        self.scroll.setWidgetResizable(True)
        self.scroll.setFrameShape(QScrollArea.Shape.NoFrame)
        self.scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAsNeeded)
        content = QWidget()
        content.setObjectName("WelcomeContent")
        content_layout = QVBoxLayout(content)
        content_layout.setContentsMargins(28, 20, 28, 8)
        content_layout.setSpacing(14)

        header_row = QHBoxLayout()
        header_row.setSpacing(12)
        self.header = DialogHeader(
            self.tr("Bienvenue dans Azimut"),
            self.tr("Quelques réglages, puis vous êtes prêt."),
            "sparkles", animate_icon=True)
        header_row.addWidget(self.header, 1)
        self.skip_button = QPushButton("")
        self.skip_button.setProperty("kind", "secondary")
        self.skip_button.setCursor(Qt.CursorShape.PointingHandCursor)
        self.skip_button.clicked.connect(self.reject)
        header_row.addWidget(self.skip_button, 0, Qt.AlignmentFlag.AlignTop)
        content_layout.addLayout(header_row)

        self.step_stack = _StepStack()
        self._build_language_page()
        self._build_theme_page()
        self._build_icons_page()
        self._build_tools_page()
        for page in self._pages:
            self.step_stack.add_page(page)
        content_layout.addWidget(self.step_stack, 1)
        self.scroll.setWidget(content)
        root.addWidget(self.scroll, 1)

        self.footer = QWidget()
        footer = self.footer
        footer_layout = QHBoxLayout(footer)
        footer_layout.setContentsMargins(28, 8, 28, 18)
        footer_layout.setSpacing(10)
        self.step_dots = _StepDots()
        self.step_dots.set_count(len(self._pages))
        self.step_label = QLabel("")
        self.step_label.setProperty("role", "muted")
        self.version_label = QLabel("")
        self.version_label.setProperty("role", "muted")
        footer_layout.addWidget(self.step_dots)
        footer_layout.addWidget(self.step_label)
        footer_layout.addWidget(self.version_label)
        footer_layout.addStretch(1)
        self.back_button = QPushButton("")
        self.back_button.setProperty("kind", "secondary")
        self.back_button.setCursor(Qt.CursorShape.PointingHandCursor)
        self.back_button.clicked.connect(self._previous)
        self.next_button = QPushButton("")
        self.next_button.setProperty("kind", "primary")
        self.next_button.setCursor(Qt.CursorShape.PointingHandCursor)
        self.next_button.setDefault(True)
        self.next_button.clicked.connect(self._next)
        # Nom historique conservé pour les appelants qui déclenchent le parcours.
        self.start_button = self.next_button
        footer_layout.addWidget(self.back_button)
        footer_layout.addWidget(self.next_button)
        root.addWidget(footer)

        self.step_stack.transitionFinished.connect(self._on_transition_finished)
        self.step_stack.set_current(0, animate=False)
        self.step_dots.set_current(0, animate=False)
        self._update_nav()

    def _new_page(self, title: str, subtitle: str) -> tuple[QWidget, QVBoxLayout]:
        page = QWidget()
        page.setObjectName("WelcomePage")
        layout = QVBoxLayout(page)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(10)
        layout.insertStretch(0, 1)
        title_label = QLabel(title)
        title_label.setObjectName("WelcomeTitle")
        subtitle_label = QLabel(subtitle)
        subtitle_label.setObjectName("DialogSubtitle")
        subtitle_label.setWordWrap(True)
        layout.addWidget(title_label)
        layout.addWidget(subtitle_label)
        layout.addSpacing(4)
        self._page_titles.append(title_label)
        self._page_subtitles.append(subtitle_label)
        self._pages.append(page)
        return page, layout

    def _add_two_columns(self, layout: QVBoxLayout, left: QWidget, right: QWidget) -> None:
        grid = QGridLayout()
        grid.setContentsMargins(0, 0, 0, 0)
        grid.setHorizontalSpacing(14)
        grid.setVerticalSpacing(14)
        grid.addWidget(left, 0, 0)
        grid.addWidget(right, 0, 1)
        grid.setColumnStretch(0, 1)
        grid.setColumnStretch(1, 1)
        layout.addLayout(grid)
        self._two_columns.append((grid, left, right))

    def _build_language_page(self) -> None:
        page, layout = self._new_page(
            self.tr("Choisissez votre langue"),
            self.tr("Chaque choix s'applique immédiatement ; l'aperçu en tient compte."))
        self.language_page = page

        self.language_card = Card("", glass=True)
        body = self.language_card.body_layout
        body.setSpacing(6)
        self.language_label = QLabel("")
        body.addWidget(self.language_label)
        self.language_combo = NoWheelComboBox()
        self.language_combo.setSizeAdjustPolicy(
            QComboBox.SizeAdjustPolicy.AdjustToMinimumContentsLengthWithIcon)
        self.language_combo.setMinimumContentsLength(18)
        self.language_combo.setMaximumWidth(380)
        self.language_label.setBuddy(self.language_combo)
        self._fill_languages()
        self.language_combo.currentIndexChanged.connect(self._on_language_changed)
        body.addWidget(self.language_combo)
        self.sample_language = QLabel("")
        self.sample_language.setObjectName("ModuleName")
        self.sample_language.setWordWrap(True)
        body.addSpacing(4)
        body.addWidget(self.sample_language)
        body.addStretch(1)
        self.language_card.setSizePolicy(QSizePolicy.Policy.Expanding,
                                         QSizePolicy.Policy.Preferred)

        self.sample_card = Card(self.tr("Aperçu en direct"), glass=True)
        sample = self.sample_card.body_layout
        sample.setSpacing(6)
        self.sample_title = QLabel(self.tr("Bienvenue dans Azimut"))
        self.sample_title.setObjectName("DialogSubtitle")
        self.sample_subtitle = QLabel(self.tr("Quelques réglages, puis vous êtes prêt."))
        self.sample_subtitle.setObjectName("DialogSubtitle")
        self.sample_subtitle.setWordWrap(True)
        self.sample_hint = QLabel(self.tr(
            "Chaque choix s'applique immédiatement ; l'aperçu en tient compte."))
        self.sample_hint.setWordWrap(True)
        self.sample_hint.setProperty("role", "muted")
        sample.addWidget(self.sample_title)
        sample.addWidget(self.sample_subtitle)
        sample.addSpacing(4)
        sample.addWidget(self.sample_hint)
        sample.addStretch(1)
        self.sample_card.setSizePolicy(QSizePolicy.Policy.Expanding,
                                       QSizePolicy.Policy.Preferred)

        self._add_two_columns(layout, self.language_card, self.sample_card)
        layout.addStretch(1)

    def _build_theme_page(self) -> None:
        page, layout = self._new_page(
            self.tr("Apparence"),
            self.tr("Chaque choix s'applique immédiatement ; l'aperçu en tient compte."))
        self.theme_page = page

        self.theme_card = Card(QCoreApplication.translate("PreferencesPage", "Thème"),
                               glass=True)
        body = self.theme_card.body_layout
        body.setSpacing(6)
        self.theme_control = SegmentedControl()
        self.theme_control.addItem("", "system")
        self.theme_control.addItem("", "dark")
        self.theme_control.addItem("", "light")
        self.theme_control.setCurrentIndex(
            max(0, self.theme_control.findData(self._theme.appearance())), animate=False)
        self.theme_control.currentIndexChanged.connect(self._on_theme_changed)
        body.addWidget(self.theme_control)
        self.kit_label = QLabel("")
        self.kit_label.setProperty("role", "muted")
        self.kit_combo = SegmentedControl(fit_width=True)
        for kit in KITS:
            self.kit_combo.addItem("", kit)
        self.kit_combo.setCurrentIndex(
            max(0, self.kit_combo.findData(self._theme.kit())), animate=False)
        self.kit_combo.currentIndexChanged.connect(self._on_kit_changed)
        self.kit_label.setBuddy(self.kit_combo)
        body.addSpacing(4)
        body.addWidget(self.kit_label)
        body.addWidget(self.kit_combo)
        self.style_label = QLabel("")
        self.style_label.setProperty("role", "muted")
        self.style_combo = SegmentedControl(fit_width=True)
        for style in STYLES:
            self.style_combo.addItem("", style)
        self.style_combo.setCurrentIndex(
            max(0, self.style_combo.findData(self._theme.style())), animate=False)
        self.style_combo.currentIndexChanged.connect(self._on_style_changed)
        self.style_label.setBuddy(self.style_combo)
        body.addSpacing(4)
        body.addWidget(self.style_label)
        body.addWidget(self.style_combo)
        body.addSpacing(4)
        self.theme_swatches = _ThemeSwatches()
        body.addSpacing(6)
        body.addWidget(self.theme_swatches)
        body.addSpacing(8)
        self.selection_label = QLabel("")
        self.selection_label.setProperty("role", "muted")
        body.addWidget(self.selection_label)
        self.selection_control = SegmentedControl()
        self.selection_control.addItem("", "bar")
        self.selection_control.addItem("", "outline")
        self.selection_control.setCurrentIndex(
            max(0, self.selection_control.findData(self._theme.selection_style())),
            animate=False)
        self.selection_control.currentIndexChanged.connect(self._on_selection_style_changed)
        body.addWidget(self.selection_control)
        body.addStretch(1)
        self.theme_card.setSizePolicy(QSizePolicy.Policy.Expanding,
                                      QSizePolicy.Policy.Preferred)

        self.theme_preview_card = Card(self.tr("Aperçu en direct"), glass=True)
        self.theme_preview = _ThemePreview()
        self.theme_preview_card.body_layout.addWidget(self.theme_preview)
        self.selection_preview = SelectionPreview()
        self.selection_preview.set_style(str(self.selection_control.currentData()))
        self.theme_preview_card.body_layout.addSpacing(6)
        self.theme_preview_card.body_layout.addWidget(self.selection_preview)
        self.theme_preview_card.body_layout.addStretch(1)
        self.theme_preview_card.setSizePolicy(QSizePolicy.Policy.Expanding,
                                              QSizePolicy.Policy.Preferred)

        self._add_two_columns(layout, self.theme_card, self.theme_preview_card)
        layout.addStretch(1)

    def _build_icons_page(self) -> None:
        page, layout = self._new_page(
            self.tr("Icônes"),
            self.tr("Chaque choix s'applique immédiatement ; l'aperçu en tient compte."))
        self.icons_page = page

        self.icons_card = Card(QCoreApplication.translate("PreferencesPage", "Icônes"),
                               glass=True)
        body = self.icons_card.body_layout
        body.setSpacing(8)
        self.icons_control = SegmentedControl(fit_width=True)
        self.icons_control.addItem("", "papicons")
        self.icons_control.addItem("", "solar")
        self.icons_control.addItem("", "vadivam")
        self.icons_control.addItem("", "animated")
        self.icons_control.setCurrentIndex(
            max(0, self.icons_control.findData(self._theme.icon_theme())), animate=False)
        self.icons_control.currentIndexChanged.connect(self._on_icons_changed)
        body.addWidget(self.icons_control)
        # L'interrupteur montre toujours son propre glissement, même quand c'est lui
        # qui coupe les animations : sans cela, sa démonstration était étouffée.
        self.reduce_motion = SwitchRow("", align_right=True, animate_always=True)
        self.reduce_motion.setAccessibleName(self.reduce_motion.text())
        self.reduce_motion.setChecked(self._theme.reduce_motion())
        self.reduce_motion.toggled.connect(self._on_reduce_motion)
        body.addWidget(self.reduce_motion)
        self._icon_samples: list[_ThemeIcon] = []
        sample_row = QHBoxLayout()
        sample_row.setSpacing(6)
        for spec in self.specs[:3]:
            icon = _ThemeIcon(spec.icon, side=30, icon_size=20)
            icon.setToolTip(spec.name)
            self._icon_samples.append(icon)
            sample_row.addWidget(icon)
        sample_row.addStretch(1)
        body.addSpacing(4)
        body.addLayout(sample_row)
        body.addStretch(1)
        self.icons_card.setSizePolicy(QSizePolicy.Policy.Expanding,
                                      QSizePolicy.Policy.Preferred)

        self.preview_card = Card(self.tr("Aperçu en direct"), glass=True)
        self.preview_spec = self._preview_spec()
        self.preview_icon = _AnimatedPreviewIcon(self.preview_spec.icon)
        self.preview_name = QLabel("")
        name_font = QFont(self.preview_name.font())
        name_font.setBold(True)
        name_font.setPointSizeF(name_font.pointSizeF() + 1.0)
        self.preview_name.setFont(name_font)
        self.preview_tagline = QLabel("")
        self.preview_tagline.setWordWrap(True)
        self.preview_tagline.setProperty("role", "muted")
        self.preview_hint = QLabel("")
        self.preview_hint.setWordWrap(True)
        self.preview_hint.setProperty("role", "muted")
        head = QHBoxLayout()
        head.setSpacing(12)
        head.addWidget(self.preview_icon, 0, Qt.AlignmentFlag.AlignTop)
        text = QVBoxLayout()
        text.setSpacing(4)
        text.addWidget(self.preview_name)
        text.addWidget(self.preview_tagline)
        head.addLayout(text, 1)
        self.preview_card.body_layout.addLayout(head)
        self.preview_card.body_layout.addWidget(self.preview_hint)
        self.preview_card.body_layout.addStretch(1)
        self.preview_card.setSizePolicy(QSizePolicy.Policy.Expanding,
                                        QSizePolicy.Policy.Preferred)

        self._add_two_columns(layout, self.icons_card, self.preview_card)
        layout.addStretch(1)

    def _build_tools_page(self) -> None:
        page, layout = self._new_page(
            self.tr("Vos outils"),
            self.tr("Six modules pour préparer, convertir, vérifier et ranger vos médias."))
        self.tools_page = page
        self.tools_title = self._page_titles[-1]
        self.tools_subtitle = self._page_subtitles[-1]

        self._tools_host = QWidget()
        self._tools_grid = QGridLayout(self._tools_host)
        self._tools_grid.setContentsMargins(0, 0, 0, 0)
        self._tools_grid.setHorizontalSpacing(12)
        self._tools_grid.setVerticalSpacing(12)
        for spec in self.specs:
            tile = self._build_tool_tile(spec)
            self._tool_tiles.append(tile)
            self._tools_grid.addWidget(tile)
        layout.addWidget(self._tools_host)
        layout.addStretch(1)

    def _build_tool_tile(self, spec: ModuleSpec) -> _ToolTile:
        tile = _ToolTile(spec)
        tile.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Preferred)
        row = QHBoxLayout()
        row.setSpacing(10)
        icon = _ThemeIcon(spec.icon, side=26, icon_size=18)
        self._tool_icons.append(icon)
        row.addWidget(icon, 0, Qt.AlignmentFlag.AlignTop)

        text = QVBoxLayout()
        text.setSpacing(2)
        name = QLabel(spec.name)
        name_font = QFont(name.font())
        name_font.setBold(True)
        name.setFont(name_font)
        tagline = QLabel("")
        tagline.setWordWrap(True)
        tagline.setProperty("role", "muted")
        self._tool_taglines.append((spec, tagline))
        text.addWidget(name)
        text.addWidget(tagline)
        row.addLayout(text, 1)
        tile.body_layout.addLayout(row)
        return tile

    # ── Aperçu de l'étape « Icônes » ─────────────────────────────────────────
    def _preview_spec(self) -> ModuleSpec:
        """Outil montré dans l'aperçu : Convert, le plus représentatif, sinon le premier."""
        if not self.specs:
            return ModuleSpec("convert", "Convert", "Convertir audio, vidéo et images en lots, "
                              "format et qualité réglables", "gallery", "")
        return next((spec for spec in self.specs if spec.id == "convert"), self.specs[0])

    def _fit_height(self) -> None:
        """Réajuste la hauteur après un texte plus long (langue ou zoom).

        La largeur ne change pas ; les pages sont remesurées à cette largeur puis la
        boîte prend la hauteur du contenu, sans toucher à la largeur choisie.
        """
        if not self._pages or not self.isVisible():
            return
        width = self.step_stack.width()
        if width <= 1:
            return
        self.step_stack.measure_pages(width)
        content = self.scroll.widget()
        if content is None:
            return
        if content.layout() is not None:
            content.layout().activate()
        self.step_stack.refresh_layout()
        content_h = content.heightForWidth(self.width())
        if content_h <= 0:
            content_h = content.sizeHint().height()
        height = max(360, content_h + self.footer.sizeHint().height())
        available = self._available_screen()
        if available is not None:
            height = min(height, max(360, available[1] - 56))
        if abs(height - self.height()) > 1:
            self.resize(self.width(), height)

    def showEvent(self, event: QEvent) -> None:  # noqa: N802 - API Qt
        super().showEvent(event)
        # La mesure hors écran ne doit pas voler le focus à la vraie ouverture.
        if (self._initial_focus_done
                or self.testAttribute(Qt.WidgetAttribute.WA_DontShowOnScreen)):
            return
        self._initial_focus_done = True
        QTimer.singleShot(0, self._focus_initial)

    def _focus_initial(self) -> None:
        if self.isVisible():
            self.language_combo.setFocus(Qt.FocusReason.OtherFocusReason)

    def _fit_welcome(self) -> None:
        """Ouvre large, mais laisse la boîte rétrécir pour empiler les colonnes.

        La largeur est posée d'abord : la répartition en deux colonnes et la hauteur
        des textes en dépendent. Les quatre pages sont mesurées hors écran, puis la
        boîte prend la hauteur de la plus haute, bornée à l'écran ; le défilement prend
        le relais si nécessaire.
        """
        minimum = max(600, scaled(600))
        available = self._available_screen()
        target = max(minimum, scaled(1000))
        if available is not None:
            target = min(target, max(480, available[0] - 24))
        self.setMinimumWidth(min(minimum, target))
        self.resize(target, max(360, self.height()))
        # Les pages cachées ne calculent pas leur hauteur réelle. On affiche donc la
        # boîte hors écran le temps de mesurer, avant de la présenter à l'utilisateur.
        offscreen = not self.isVisible()
        if offscreen:
            self.setAttribute(Qt.WidgetAttribute.WA_DontShowOnScreen, True)
            self.show()
            QApplication.processEvents()
        try:
            self._apply_responsive_layout(force=True)
            content = self.scroll.widget()
            if content is not None and content.layout() is not None:
                content.layout().activate()
            self.step_stack.refresh_layout()
            if self.layout() is not None:
                self.layout().activate()
            self.step_stack.measure_pages(self.step_stack.width() or target)
            self.step_stack.refresh_layout()
            content_h = content.heightForWidth(max(1, target)) if content is not None else 0
            if content_h <= 0 and content is not None:
                content_h = content.sizeHint().height()
            # La barre de défilement n'a pas de cadre et le pied est le seul élément
            # hors du contenu : sa hauteur suffit à compléter celle du contenu.
            footer_h = self.footer.sizeHint().height()
            height = max(360, content_h + footer_h)
            if available is not None:
                height = min(height, max(360, available[1] - 56))
            self.resize(target, height)
            QApplication.processEvents()
        finally:
            if offscreen:
                self.hide()
                self.setAttribute(Qt.WidgetAttribute.WA_DontShowOnScreen, False)

    def _fill_languages(self) -> None:
        """« Automatique » puis le registre ; la sélection initiale vient des préférences."""
        self.language_combo.blockSignals(True)
        try:
            self.language_combo.clear()
            self.language_combo.addItem("", i18n.AUTO)
            for entry in i18n.LANGUAGES:
                ready = i18n.is_available(entry.code)
                label = entry.native_name if ready else entry.native_name + pending_suffix()
                self.language_combo.addItem(label, entry.code)
            index = self.language_combo.findData(self._language)
            self.language_combo.setCurrentIndex(max(0, index))
        finally:
            self.language_combo.blockSignals(False)

    # ── Réglages ─────────────────────────────────────────────────────────────
    def _on_language_changed(self, _index: int = 0) -> None:
        code = str(self.language_combo.currentData() or i18n.AUTO)
        if code == self._language:
            return
        self._language = code
        self._prefs.set("language", code)
        app = QApplication.instance()
        if app is not None:
            state = i18n.install(app, code)
            app.setProperty("azimut.language", state.active)
        # Retarder d'une boucle : on ne remplace pas le texte des éléments du
        # QComboBox pendant que son propre signal est en cours.
        self._language_timer.start(0)

    def _on_theme_changed(self, _index: int = 0) -> None:
        self._theme.set_theme(str(self.theme_control.currentData()))

    def _on_kit_changed(self, _index: int = 0) -> None:
        self._theme.set_kit(str(self.kit_combo.currentData()))

    def _on_style_changed(self, _index: int = 0) -> None:
        """Le style s'applique à chaud, comme le thème et le kit."""
        self._theme.set_style(str(self.style_combo.currentData()))

    def _on_selection_style_changed(self, _index: int = 0) -> None:
        """Le marquage de ligne s'applique à chaud, comme le thème."""
        style = str(self.selection_control.currentData())
        self._theme.set_selection_style(style)
        self.selection_preview.set_style(style)

    def _on_icons_changed(self, _index: int = 0) -> None:
        self._theme.set_icon_theme(str(self.icons_control.currentData()))
        self._update_preview_hint()

    def _on_reduce_motion(self, checked: bool) -> None:
        self._theme.set_reduce_motion(bool(checked))
        self._update_preview_hint()

    # ── Navigation ───────────────────────────────────────────────────────────
    def _go_to(self, index: int, *, animate: bool = True) -> None:
        if not 0 <= index < len(self._pages) or index == self._current_step:
            return
        if self.step_stack.is_animating():
            return
        self._current_step = index
        self._update_nav()
        self.back_button.setEnabled(False)
        self.next_button.setEnabled(False)
        reduced = self._theme.reduce_motion()
        self.step_dots.set_current(index, animate=animate and not reduced)
        self.step_stack.set_current(
            index, animate=animate and not reduced and self.isVisible())
        self.scroll.verticalScrollBar().setValue(0)
        if not animate or reduced or not self.step_stack.is_animating():
            self._on_transition_finished()

    def _previous(self) -> None:
        self._go_to(self._current_step - 1)

    def _next(self) -> None:
        if self._current_step >= len(self._pages) - 1:
            self._start()
            return
        self._go_to(self._current_step + 1)

    def _on_transition_finished(self) -> None:
        self.back_button.setEnabled(True)
        self.next_button.setEnabled(True)
        if self.isVisible():
            self.next_button.setFocus()

    def _update_nav(self) -> None:
        count = len(self._pages)
        index = self._current_step
        self.step_label.setText(f"{index + 1} / {count}" if count else "")
        self.back_button.setVisible(index > 0)
        self._set_nav_text()

    def _set_nav_text(self) -> None:
        """Textes et infobulles du pied, partagés par la navigation et la traduction."""
        last = self._current_step >= len(self._pages) - 1
        self.next_button.setText(self.tr("Commencer") if last else self.tr("Suivant"))
        self.next_button.setToolTip(
            self.tr("Ouvrir Azimut avec ces réglages. Vous pourrez les modifier dans "
                    "Préférences.") if last else "")
        self.next_button.setAccessibleName(self.next_button.text())
        self.back_button.setText(QCoreApplication.translate("FileDialog", "Retour"))

    def _start(self) -> None:
        self._mark_seen()
        self.accept()

    # ── Mise à jour de l'interface ───────────────────────────────────────────
    def _refresh_icons(self, *_args: object) -> None:
        """Le thème ou le zoom change : les icônes se redessinent seules, on remesure."""
        self._fit_height()

    def _retranslate(self) -> None:
        """Relit toutes les chaînes après un changement de langue."""
        self.setWindowTitle(self.tr("Bienvenue dans Azimut"))
        self.header.title_label.setText(self.tr("Bienvenue dans Azimut"))
        if self.header.subtitle_label is not None:
            self.header.subtitle_label.setText(self.tr("Quelques réglages, puis vous êtes prêt."))
        self._page_titles[0].setText(self.tr("Choisissez votre langue"))
        self._page_titles[1].setText(self.tr("Apparence"))
        self._page_titles[2].setText(self.tr("Icônes"))
        self._page_titles[3].setText(self.tr("Vos outils"))
        hint = self.tr("Chaque choix s'applique immédiatement ; l'aperçu en tient compte.")
        for subtitle in self._page_subtitles[:3]:
            subtitle.setText(hint)
        self._page_subtitles[3].setText(self.tr(
            "Six modules pour préparer, convertir, vérifier et ranger vos médias."))

        self.language_label.setText(
            QCoreApplication.translate("PreferencesPage", "Langue de l'interface"))
        self.language_combo.setAccessibleName(self.language_label.text())
        self.sample_card.title_label.setText(self.tr("Aperçu en direct"))
        self.sample_title.setText(self.tr("Bienvenue dans Azimut"))
        self.sample_subtitle.setText(self.tr("Quelques réglages, puis vous êtes prêt."))
        self.sample_hint.setText(hint)
        self._update_sample_language()

        self.theme_card.title_label.setText(QCoreApplication.translate("PreferencesPage", "Thème"))
        self.theme_control.setAccessibleName(self.theme_card.title_label.text())
        self.theme_control.setItemText(0, QCoreApplication.translate("PreferencesPage", "Système"))
        self.theme_control.setItemText(1, QCoreApplication.translate("PreferencesPage", "Sombre"))
        self.theme_control.setItemText(2, QCoreApplication.translate("PreferencesPage", "Clair"))
        self.kit_label.setText(
            QCoreApplication.translate("PreferencesPage", "Kit de couleurs"))
        self.kit_combo.setAccessibleName(self.kit_label.text())
        for index, kit in enumerate(KITS):
            self.kit_combo.setItemText(index, kit_display_name(kit))
        self.kit_combo.setToolTip(QCoreApplication.translate(
            "PreferencesPage",
            "Kit de couleurs de l'interface. Le mode clair ou sombre reste réglé par « Thème »."))
        self.style_label.setText(QCoreApplication.translate("PreferencesPage", "Style"))
        self.style_combo.setAccessibleName(self.style_label.text())
        for index, style in enumerate(STYLES):
            self.style_combo.setItemText(index, style_display_name(style))
        self.style_combo.setToolTip(QCoreApplication.translate(
            "PreferencesPage",
            "Style de l'interface : Basic garde les surfaces actuelles ; Neumorphism sculpte les "
            "contrôles dans des reliefs doux, à ombres claires et sombres."))
        self.selection_label.setText(
            QCoreApplication.translate("PreferencesPage", "Sélection de ligne"))
        self.selection_control.setAccessibleName(self.selection_label.text())
        self.selection_control.setItemText(
            0, QCoreApplication.translate("PreferencesPage", "Barre"))
        self.selection_control.setItemText(
            1, QCoreApplication.translate("PreferencesPage", "Encadré"))
        self.selection_control.setToolTip(QCoreApplication.translate(
            "PreferencesPage",
            "Marque la ligne choisie dans les tableaux et les arbres : barre orange à gauche, "
            "ou fin encadrement orange."))
        self.selection_preview.setAccessibleName(self.tr("Aperçu de la sélection de ligne"))
        self.theme_preview_card.title_label.setText(self.tr("Aperçu en direct"))
        self.theme_preview.setAccessibleName(self.theme_preview_card.title_label.text())
        self.theme_swatches.setAccessibleName(self.theme_preview_card.title_label.text())

        self.icons_card.title_label.setText(QCoreApplication.translate("PreferencesPage", "Icônes"))
        self.icons_control.setAccessibleName(self.icons_card.title_label.text())
        self.icons_control.setItemText(
            0, QCoreApplication.translate("PreferencesPage", "Papicons"))
        self.icons_control.setItemText(
            1, QCoreApplication.translate("PreferencesPage", "Solar"))
        self.icons_control.setItemText(
            2, QCoreApplication.translate("PreferencesPage", "Vadivam"))
        self.icons_control.setItemText(
            3, QCoreApplication.translate("PreferencesPage", "Lucide Animées"))
        self.reduce_motion.setText(
            QCoreApplication.translate("PreferencesPage", "Réduire les animations"))
        self.reduce_motion.setToolTip(QCoreApplication.translate(
            "PreferencesPage",
            "Coupe les animations de capsule, d'en-tête et les icônes d'onglet animées."))
        self.reduce_motion.setAccessibleName(self.reduce_motion.text())
        self.preview_card.title_label.setText(self.tr("Aperçu en direct"))
        self.preview_name.setText(self.preview_spec.name)
        self.preview_tagline.setText(
            QCoreApplication.translate("Modules", self.preview_spec.tagline))
        self._update_preview_hint()

        self.tools_title.setText(self.tr("Vos outils"))
        self.tools_subtitle.setText(self.tr(
            "Six modules pour préparer, convertir, vérifier et ranger vos médias."))
        for spec, label in self._tool_taglines:
            label.setText(QCoreApplication.translate("Modules", spec.tagline))
        for tile in self._tool_tiles:
            tile.setAccessibleDescription(
                QCoreApplication.translate("Modules", tile.spec.tagline))
        self._retranslate_languages()

        self.version_label.setText(
            QCoreApplication.translate("AtlasWindow", "Version {version}")
            .format(version=__version__))
        self.skip_button.setText(self.tr("Ignorer"))
        self.skip_button.setToolTip(self.tr(
            "Fermer l'accueil ; les réglages choisis sont conservés."))
        self._set_nav_text()
        self.step_dots.update()
        # Un premier passage remesure les textes, un second après la mise en page
        # attrape la barre de défilement qui vient d'apparaître (ou de disparaître).
        self._fit_height()
        if self.isVisible():
            QTimer.singleShot(0, self._fit_height)

    def _update_sample_language(self) -> None:
        if self._language == i18n.AUTO:
            label = QCoreApplication.translate("PreferencesPage", "Automatique (système)")
        else:
            entry = next((item for item in i18n.LANGUAGES if item.code == self._language), None)
            label = entry.native_name if entry is not None else self._language.upper()
        self.sample_language.setText(label)

    def _update_preview_hint(self) -> None:
        """Explique ce que l'aperçu montre selon le jeu d'icônes et l'accessibilité."""
        if self._theme.icon_theme() != "animated":
            text = self.tr(
                "Les icônes de ce pack restent fixes ; choisissez Lucide Animées pour les "
                "voir s'animer.")
        elif self._theme.reduce_motion():
            text = self.tr(
                "Les animations sont réduites : l'icône reste fixe. Désactivez « Réduire "
                "les animations » pour la voir bouger.")
        else:
            text = self.tr(
                "Survolez l'icône : elle s'anime lorsque les animations sont actives.")
        self.preview_hint.setText(text)

    def _retranslate_languages(self) -> None:
        """Met à jour « Automatique » et les mentions « traduction à venir » du sélecteur."""
        self.language_combo.blockSignals(True)
        try:
            if self.language_combo.count() == 0:
                self._fill_languages()
                return
            self.language_combo.setItemText(
                0, QCoreApplication.translate("PreferencesPage", "Automatique (système)"))
            self.language_combo.setItemData(
                0,
                QCoreApplication.translate("PreferencesPage",
                                           "Suit la langue de l'interface du système."),
                Qt.ItemDataRole.ToolTipRole)
            for index, entry in enumerate(i18n.LANGUAGES, start=1):
                if index >= self.language_combo.count():
                    break
                ready = i18n.is_available(entry.code)
                label = entry.native_name if ready else entry.native_name + pending_suffix()
                self.language_combo.setItemText(index, label)
                tip = entry.english_name if ready else self.tr(
                    "{language} : catalogue à venir, repli sur l'anglais puis le français."
                ).format(language=entry.english_name)
                self.language_combo.setItemData(index, tip, Qt.ItemDataRole.ToolTipRole)
        finally:
            self.language_combo.blockSignals(False)

    # ── Répartition adaptative ───────────────────────────────────────────────
    def resizeEvent(self, event) -> None:  # noqa: N802 - API Qt
        super().resizeEvent(event)
        self._apply_responsive_layout()

    def changeEvent(self, event) -> None:  # noqa: N802 - API Qt
        super().changeEvent(event)
        if event.type() == QEvent.Type.LayoutDirectionChange:
            self.step_dots.update()

    def _apply_responsive_layout(self, *, force: bool = False) -> None:
        """Empile les colonnes et passe les outils de trois à deux colonnes."""
        # Cinq libellés de kits tiennent mal dans une demi-largeur : sous 860 px,
        # les colonnes s'empilent pour que le sélecteur ne soit jamais tronqué.
        narrow = self.width() < scaled(860)
        if force or narrow != self._narrow_layout:
            self._narrow_layout = narrow
            for grid, left, right in self._two_columns:
                grid.removeWidget(left)
                grid.removeWidget(right)
                if narrow:
                    grid.addWidget(left, 0, 0)
                    grid.addWidget(right, 1, 0)
                    grid.setColumnStretch(0, 1)
                    grid.setColumnStretch(1, 0)
                else:
                    grid.addWidget(left, 0, 0)
                    grid.addWidget(right, 0, 1)
                    grid.setColumnStretch(0, 1)
                    grid.setColumnStretch(1, 1)
        columns = 3 if self.width() >= scaled(820) else 2
        if force or columns != self._tool_columns:
            self._tool_columns = columns
            for index, widget in enumerate(self._tool_tiles):
                self._tools_grid.removeWidget(widget)
                self._tools_grid.addWidget(widget, index // columns, index % columns)
            for column in range(3):
                self._tools_grid.setColumnStretch(column, 1 if column < columns else 0)
        self.version_label.setVisible(self.width() >= scaled(760))
        if (self._pages and self.step_stack.width() > 1
                and self.step_stack.width() != self.step_stack._measured_width):
            self.step_stack.measure_pages(self.step_stack.width())
        self.step_stack.refresh_layout()

    # ── Fermeture ────────────────────────────────────────────────────────────
    def _mark_seen(self) -> None:
        if not self._marked_seen:
            self._marked_seen = True
            self._prefs.set(WELCOME_KEY, True)

    def reject(self) -> None:
        if not self._closing_window:              # la croix quitte : rien n'est consommé
            self._mark_seen()
        super().reject()

    def closeEvent(self, event: QEvent) -> None:  # noqa: N802 - API Qt
        """La croix de la fenêtre quitte Azimut au lieu de passer la main.

        L'accueil n'est pas marqué comme vu : l'utilisateur ne l'a pas parcouru et le
        reverra au prochain lancement. « Ignorer » reste la façon de le clore pour de bon.
        """
        self._quit_requested = True
        self._closing_window = True
        try:
            super().closeEvent(event)
        finally:
            self._closing_window = False

    def quit_requested(self) -> bool:
        """Vrai si la fenêtre a été fermée par son bouton système de fermeture."""
        return self._quit_requested
