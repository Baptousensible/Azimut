"""Disposition en flux : les éléments passent à la ligne quand la largeur manque.

La barre d'actions des modules s'en sert pour garder ses libellés entiers dans une
fenêtre étroite : au lieu de comprimer chaque bouton sous la largeur de son texte,
elle répartit les boutons sur plusieurs lignes.

Les éléments d'une même ligne partagent le même axe vertical : un contrôle plus
haut (liste déroulante, champ) ne décale plus le texte des cases voisines, qui
restaient alors quelques pixels plus bas que lui.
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
        self.setContentsMargins(0, 0, 0, 0)

    # ── API QLayout ─────────────────────────────────────────────────────────
    def addItem(self, item: QLayoutItem) -> None:  # noqa: N802 - API Qt
        self._items.append(item)

    def insertWidget(self, index: int, widget: QWidget) -> None:  # noqa: N802 - API Qt
        self.addChildWidget(widget)
        self._items.insert(max(0, min(index, len(self._items))), QWidgetItem(widget))
        self.invalidate()

    def count(self) -> int:
        return len(self._items)

    def itemAt(self, index: int) -> QLayoutItem | None:  # noqa: N802 - API Qt
        return self._items[index] if 0 <= index < len(self._items) else None

    def takeAt(self, index: int) -> QLayoutItem | None:  # noqa: N802 - API Qt
        if 0 <= index < len(self._items):
            return self._items.pop(index)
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
        for item in self._items:
            if not item.isEmpty():
                size = size.expandedTo(item.minimumSize())
        margins = self.contentsMargins()
        return size + QSize(margins.left() + margins.right(), margins.top() + margins.bottom())

    # ── Placement ───────────────────────────────────────────────────────────
    def _do_layout(self, rect: QRect, *, test_only: bool) -> int:
        margins = self.contentsMargins()
        area = rect.adjusted(margins.left(), margins.top(), -margins.right(), -margins.bottom())

        # 1. Répartir les éléments en lignes, sans encore les placer.
        # En lecture droite-gauche, la première action part du bord droit et les
        # suivantes avancent vers la gauche, avec le même retour à la ligne.
        parent = self.parentWidget()
        rtl = (parent is not None
               and parent.layoutDirection() == Qt.LayoutDirection.RightToLeft)
        lines: list[list[tuple[QLayoutItem, QSize, int]]] = []
        line: list[tuple[QLayoutItem, QSize, int]] = []
        x = area.x()
        right = area.right() + 1
        for item in self._items:
            if item.isEmpty():
                continue
            hint = item.sizeHint()
            if rtl:
                if line and right - hint.width() < area.left():
                    lines.append(line)
                    line = []
                    right = area.right() + 1
                item_x = right - hint.width()
                line.append((item, hint, item_x))
                right = item_x - self._h_spacing
            else:
                if line and x + hint.width() > area.right() + 1:
                    lines.append(line)
                    line = []
                    x = area.x()
                line.append((item, hint, x))
                x += hint.width() + self._h_spacing
        if line:
            lines.append(line)

        # 2. Centrer chaque élément sur la hauteur de sa ligne, puis le placer.
        y = area.y()
        for line in lines:
            line_height = max(hint.height() for _item, hint, _x in line)
            for item, hint, item_x in line:
                if not test_only:
                    top = y + (line_height - hint.height()) // 2
                    item.setGeometry(QRect(QPoint(item_x, top), hint))
            y += line_height + self._v_spacing
        if not lines:
            return 0
        return y - self._v_spacing - rect.y() + margins.bottom()
