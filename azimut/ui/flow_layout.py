"""Disposition en flux : les éléments passent à la ligne quand la largeur manque.

La barre d'actions des modules s'en sert pour garder ses libellés entiers dans une
fenêtre étroite : au lieu de comprimer chaque bouton sous la largeur de son texte,
elle répartit les boutons sur plusieurs lignes.

Les éléments d'une même ligne partagent le même axe vertical : un contrôle plus
haut (liste déroulante, champ) ne décale plus le texte des cases voisines, qui
restaient alors quelques pixels plus bas que lui.

Un élément masqué peut être réservé au calcul des lignes (Annuler au repos) : sa
place et la hauteur de la barre restent stables, tandis que les actions suivantes
de la même ligne se replient dans l'espace réservé selon une progression animée.
"""
from __future__ import annotations

from PySide6.QtCore import QPoint, QRect, QSize, Qt
from PySide6.QtWidgets import QLayout, QLayoutItem, QWidget, QWidgetItem


class FlowLayout(QLayout):
    def __init__(self, parent=None, *, h_spacing: int = 8, v_spacing: int = 6) -> None:
        super().__init__(parent)
        self._items: list[QLayoutItem] = []
        self._h_spacing = h_spacing
        self._v_spacing = v_spacing
        self._reserved: set[QWidget] = set()
        self._reveal_progress: dict[QWidget, float] = {}
        self.setContentsMargins(0, 0, 0, 0)

    # ── API QLayout ─────────────────────────────────────────────────────────
    def addItem(self, item: QLayoutItem) -> None:  # noqa: N802 - API Qt
        self._items.append(item)

    def insertWidget(self, index: int, widget: QWidget) -> None:  # noqa: N802 - API Qt
        self.addChildWidget(widget)
        self._items.insert(max(0, min(index, len(self._items))), QWidgetItem(widget))
        self.invalidate()

    def previous_widget(self, widget: QWidget | None) -> QWidget | None:
        """Widget placé juste avant ``widget`` dans l'ordre du flux (``None`` au début)."""
        if widget is None:
            return None
        previous = None
        for item in self._items:
            current = item.widget() if hasattr(item, "widget") else None
            if current is widget:
                return previous
            previous = current
        return None

    def move_after(self, widget: QWidget | None, anchor: QWidget | None) -> None:
        """Place ``widget`` juste après ``anchor`` sans changer son état réservé.

        Sert à déplacer la place réservée d'Annuler à côté du bouton dont le
        décompte est en cours, pour que la capsule fusionnée reste adjacente.
        """
        if widget is None or widget is anchor:
            return
        current = next((index for index, item in enumerate(self._items)
                        if hasattr(item, "widget") and item.widget() is widget), None)
        if current is None:
            return
        item = self._items[current]
        others = [entry for entry in self._items if entry is not item]
        if anchor is None:
            target = 0
        else:
            target = next((index + 1 for index, entry in enumerate(others)
                           if hasattr(entry, "widget") and entry.widget() is anchor), None)
            if target is None:
                return
        order = others[:target] + [item] + others[target:]
        if order == self._items:
            return
        self._items = order
        # ``invalidate()`` remet la géométrie du layout à zéro : on replace d'abord
        # les widgets à partir de la géométrie courante, puis on laisse Qt recalculer.
        if self.geometry().width() > 0:
            self.relayout()
        else:
            self.invalidate()
        parent = self.parentWidget()
        if parent is not None:
            parent.updateGeometry()

    def count(self) -> int:
        return len(self._items)

    def itemAt(self, index: int) -> QLayoutItem | None:  # noqa: N802 - API Qt
        return self._items[index] if 0 <= index < len(self._items) else None

    def takeAt(self, index: int) -> QLayoutItem | None:  # noqa: N802 - API Qt
        if 0 <= index < len(self._items):
            item = self._items.pop(index)
            widget = item.widget() if hasattr(item, "widget") else None
            if widget is not None:
                self._reserved.discard(widget)
                self._reveal_progress.pop(widget, None)
            return item
        return None

    def expandingDirections(self) -> Qt.Orientations:  # noqa: N802 - API Qt
        return Qt.Orientation(0)

    def hasHeightForWidth(self) -> bool:  # noqa: N802 - API Qt
        return True

    def heightForWidth(self, width: int) -> int:
        return self._do_layout(QRect(0, 0, width, 0), test_only=True)

    def setGeometry(self, rect: QRect) -> None:  # noqa: N802 - API Qt
        super().setGeometry(rect)
        self._do_layout(rect, test_only=False)

    def sizeHint(self) -> QSize:
        return self.minimumSize()

    def minimumSize(self) -> QSize:
        size = QSize()
        for item in self._active_items():
            size = size.expandedTo(self._item_size(item))
        margins = self.contentsMargins()
        return size + QSize(margins.left() + margins.right(), margins.top() + margins.bottom())

    # ── Réservation et repli animé ──────────────────────────────────────────
    def set_reserved(self, widget: QWidget | None, reserved: bool = True) -> None:
        """Inclut un widget masqué dans le calcul des lignes sans l'afficher."""
        if widget is None:
            return
        if reserved:
            self._reserved.add(widget)
        else:
            self._reserved.discard(widget)
            self._reveal_progress.pop(widget, None)
        self.invalidate()

    def set_reveal_progress(self, widget: QWidget, progress: float) -> None:
        """Part de l'espace réservé occupée par ``widget`` (0 au repos, 1 ouvert)."""
        value = max(0.0, min(1.0, float(progress)))
        current = self._reveal_progress.get(widget)
        if current is not None and abs(current - value) < 0.0001:
            return
        self._reveal_progress[widget] = value
        self.relayout()

    def reveal_progress(self, widget: QWidget) -> float:
        return self._reveal_progress.get(widget, 0.0)

    def relayout(self) -> None:
        rect = self.geometry()
        if rect.width() > 0:
            self._do_layout(rect, test_only=False)

    def _active_items(self) -> list[QLayoutItem]:
        return [item for item in self._items
                if not item.isEmpty()
                or (hasattr(item, "widget") and item.widget() in self._reserved)]

    def _item_size(self, item: QLayoutItem) -> QSize:
        """Un QWidgetItem masqué annonce 0×0 : la place réservée lit le widget."""
        widget = item.widget() if hasattr(item, "widget") else None
        if (widget is not None and widget.isHidden()
                and widget in self._reserved):
            return widget.sizeHint()
        return item.sizeHint()

    # ── Placement ───────────────────────────────────────────────────────────
    @staticmethod
    def _keep_with_next(item: QLayoutItem) -> bool:
        """Un bouton peut demander à rester sur la même ligne que le suivant."""
        widget = item.widget() if hasattr(item, "widget") else None
        return bool(widget is not None and widget.property("keep_with_next"))

    def _is_reserved_item(self, item: QLayoutItem) -> bool:
        widget = item.widget() if hasattr(item, "widget") else None
        return widget is not None and widget in self._reserved

    def _group_width(self, items: list[QLayoutItem], index: int) -> int:
        """Largeur de l'élément et des suivants qu'il ne doit pas laisser seuls à la ligne.

        Un widget réservé (Annuler) reste toujours sur la ligne du bouton qui le
        précède : c'est son partenaire de capsule.
        """
        total = self._item_size(items[index]).width()
        following = index
        while (following + 1 < len(items)
               and (self._keep_with_next(items[following])
                    or self._is_reserved_item(items[following + 1]))):
            following += 1
            total += self._h_spacing + self._item_size(items[following]).width()
        return total

    def _apply_reveal_shift(self, line: list[tuple[QLayoutItem, QSize, float]],
                            rtl: bool) -> None:
        """Replie les éléments suivant un widget réservé sur la même ligne."""
        for index, (item, hint, _item_x) in enumerate(line):
            widget = item.widget() if hasattr(item, "widget") else None
            if widget is None or widget not in self._reveal_progress:
                continue
            progress = self._reveal_progress[widget]
            if progress >= 0.999:
                continue
            shift = (1.0 - progress) * (hint.width() + self._h_spacing)
            if shift <= 0.0:
                continue
            direction = 1.0 if rtl else -1.0
            for following in range(index + 1, len(line)):
                next_item, next_hint, next_x = line[following]
                line[following] = (next_item, next_hint, next_x + direction * shift)

    def _do_layout(self, rect: QRect, *, test_only: bool) -> int:
        margins = self.contentsMargins()
        area = rect.adjusted(margins.left(), margins.top(), -margins.right(), -margins.bottom())

        # 1. Répartir les éléments en lignes, sans encore les placer.
        # En lecture droite-gauche, la première action part du bord droit et les
        # suivantes avancent vers la gauche, avec le même retour à la ligne.
        parent = self.parentWidget()
        rtl = (parent is not None
               and parent.layoutDirection() == Qt.LayoutDirection.RightToLeft)
        lines: list[list[tuple[QLayoutItem, QSize, float]]] = []
        line: list[tuple[QLayoutItem, QSize, float]] = []
        x = float(area.x())
        right = float(area.right() + 1)
        items = self._active_items()
        for index, item in enumerate(items):
            hint = self._item_size(item)
            needed = self._group_width(items, index)
            if rtl:
                if line and right - needed < area.left():
                    lines.append(line)
                    line = []
                    right = float(area.right() + 1)
                item_x = right - hint.width()
                line.append((item, hint, item_x))
                right = item_x - self._h_spacing
            else:
                if line and x + needed > area.right() + 1:
                    lines.append(line)
                    line = []
                    x = float(area.x())
                line.append((item, hint, x))
                x += hint.width() + self._h_spacing
        if line:
            lines.append(line)

        # 2. Replier les actions de la ligne qui suivent un élément réservé,
        # puis centrer verticalement et placer.
        y = area.y()
        for line in lines:
            self._apply_reveal_shift(line, rtl)
            line_height = max(hint.height() for _item, hint, _x in line)
            for item, hint, item_x in line:
                if not test_only:
                    top = y + (line_height - hint.height()) // 2
                    target = QRect(QPoint(round(item_x), top), hint)
                    widget = item.widget() if hasattr(item, "widget") else None
                    if (widget is not None and widget.isHidden()
                            and widget in self._reserved):
                        # QWidgetItem ignore la géométrie d'un widget masqué ; la
                        # place réservée doit pourtant rester connue de la capsule.
                        widget.setGeometry(target)
                    else:
                        item.setGeometry(target)
            y += line_height + self._v_spacing
        if not lines:
            return 0
        return y - self._v_spacing - rect.y() + margins.bottom()
