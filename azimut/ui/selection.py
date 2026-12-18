"""Marquage commun de la ligne choisie : barre orange ou fin encadrement.

Les tableaux et les arbres de l'application partagent ce peintre. La vue garde son
délégué ; la marque est peinte après elle, sur le viewport, pour couvrir toute la
largeur de la ligne. Aucun fond orange n'est posé : le texte et les couleurs de la
ligne restent lisibles.
"""
from __future__ import annotations

from PySide6.QtCore import QObject, QPoint, QRect, QRectF, Qt
from PySide6.QtGui import QBrush, QColor, QPainter, QPen
from PySide6.QtWidgets import QAbstractItemView, QTableView

from azimut.ui.theme import ThemeManager, connect_weak, scaled, selection_color

BAR_WIDTH = 4                 # largeur de la barre orange, en pixels logiques


class _RowMarkerController(QObject):
    """Repeint les seules lignes dont la sélection ou la ligne courante change."""

    def __init__(self, view: QAbstractItemView, use_current: bool) -> None:
        super().__init__(view)
        self._view = view
        self.use_current = bool(use_current)
        self._selection = None
        self.attach()

    def attach(self) -> None:
        """Suit le modèle de sélection courant (il change quand le modèle change)."""
        selection = self._view.selectionModel()
        if selection is None or selection is self._selection:
            return
        self._selection = selection
        selection.selectionChanged.connect(self._repaint_selection)
        selection.currentChanged.connect(self._repaint_current)

    def _repaint_selection(self, selected, deselected) -> None:
        self._repaint_indexes(list(selected) + list(deselected))

    def _repaint_current(self, current, previous) -> None:
        self._repaint_indexes([current, previous])

    def _repaint_indexes(self, indexes) -> None:
        view = self._view
        viewport = view.viewport()
        for part in indexes:
            candidates = part.indexes() if hasattr(part, "indexes") else [part]
            for index in candidates:
                if not index.isValid() or index.column() != 0:
                    continue
                rect = view.visualRect(index)
                if rect.isValid():
                    viewport.update(QRect(0, rect.y(), viewport.width(), rect.height()))


def attach_row_marker(view: QAbstractItemView, *, use_current: bool = False) -> None:
    """Installe le marquage d'une vue et le tient à jour (thème, zoom, style).

    ``use_current`` marque la ligne courante quand la vue refuse la sélection
    (Scope) ; sinon, ce sont les lignes réellement sélectionnées qui sont marquées.
    """
    controller = getattr(view, "_row_marker_controller", None)
    if controller is None:
        controller = _RowMarkerController(view, use_current)
        view._row_marker_controller = controller
        manager = ThemeManager.instance()
        viewport = view.viewport()
        connect_weak(manager.changed, viewport, viewport.update)
        connect_weak(manager.accessibility_changed, viewport, viewport.update)
        connect_weak(manager.selection_style_changed, viewport, viewport.update)
    controller.use_current = bool(use_current)
    controller.attach()


def paint_row_markers(view: QAbstractItemView, event, *, fill_indent: bool = False) -> None:
    """Peint la marque des lignes visibles après le dessin normal de la vue."""
    selection = view.selectionModel()
    if selection is None:
        return
    controller = getattr(view, "_row_marker_controller", None)
    use_current = bool(controller is not None and controller.use_current)
    style = ThemeManager.instance().selection_style()
    updated = event.rect()
    rows = list(_visible_rows(view, updated))
    if not rows:
        return

    current_row = None
    if use_current and not selection.hasSelection():
        current = view.currentIndex()
        if current.isValid():
            current_row = (current.parent(), current.row())

    painter = QPainter(view.viewport())
    area = view.viewport().rect()
    width = scaled(BAR_WIDTH)
    right_to_left = view.layoutDirection() == Qt.LayoutDirection.RightToLeft
    for index in rows:                         # seules les lignes visibles sont parcourues
        rect = view.visualRect(index)
        row = QRect(0, rect.y(), area.width(), rect.height())
        marked = selection.isSelected(index)
        if not marked and current_row is not None:
            marked = (index.parent(), index.row()) == current_row
        if row.intersects(updated) and marked:
            color = QColor(selection_color(_row_background(index)))
            _draw_marker(painter, index, rect, area, right_to_left, style, width, color,
                         fill_indent)
    painter.end()


def _row_background(index) -> QColor | None:
    """Couleur de fond peinte par le modèle pour cette ligne, si elle est opaque."""
    brush = index.data(Qt.ItemDataRole.BackgroundRole)
    color = brush.color() if isinstance(brush, QBrush) else brush if isinstance(brush, QColor) else None
    if color is None or not color.isValid() or color.alpha() == 0:
        return None
    return color


def _visible_rows(view: QAbstractItemView, updated: QRect):
    """Indices des lignes visibles dans la zone repeinte, dans l'ordre d'affichage."""
    if isinstance(view, QTableView):
        model = view.model()
        if model is None:
            return
        first = view.rowAt(max(0, updated.top()))
        if first < 0:
            first = 0
        last = view.rowAt(updated.bottom())
        if last < 0:
            last = model.rowCount() - 1
        for row in range(first, last + 1):
            index = model.index(row, 0)
            if index.isValid():
                yield index
        return
    # x = 0 tombe dans la colonne des chevrons sur un arbre indenté : viser le
    # milieu de la vue touche toujours une ligne, quel que soit son niveau.
    probe_x = max(1, view.viewport().width() // 2)
    first = view.indexAt(QPoint(probe_x, max(0, updated.top())))
    if not first.isValid():
        first = view.indexAt(QPoint(probe_x, 0))
    if not first.isValid():
        return
    index = first.siblingAtColumn(0)
    while index.isValid():
        rect = view.visualRect(index)
        if rect.top() > updated.bottom():
            break
        yield index
        index = view.indexBelow(index)


def _draw_marker(painter: QPainter, index, rect: QRect, area: QRect, right_to_left: bool,
                 style: str, width: int, color: QColor, fill_indent: bool) -> None:
    """Barre au début de la ligne, ou cadre fin autour d'elle."""
    if fill_indent and style == "bar":
        # La bande d'indentation d'un fichier n'a ni chevron ni texte : on y prolonge
        # son vert ou son rouge, pour que la ligne choisie reste d'un seul tenant.
        row_brush = index.data(Qt.ItemDataRole.BackgroundRole)
        if isinstance(row_brush, QBrush) and row_brush.style() != Qt.BrushStyle.NoBrush:
            if right_to_left and rect.right() < area.right():
                painter.fillRect(QRectF(rect.right() + 1, rect.y(),
                                        area.right() - rect.right(), rect.height()), row_brush)
            elif not right_to_left and rect.left() > 0:
                painter.fillRect(QRectF(0, rect.y(), rect.left(), rect.height()), row_brush)
    if style == "outline":
        painter.save()
        painter.setBrush(Qt.BrushStyle.NoBrush)
        painter.setPen(QPen(color, max(1.0, float(scaled(1)))))
        painter.drawRect(QRectF(0.5, rect.y() + 0.5, area.width() - 1.0, rect.height() - 1.0))
        painter.restore()
        return
    x = area.width() - width if right_to_left else 0
    painter.fillRect(QRectF(x, rect.y(), width, rect.height()), color)
